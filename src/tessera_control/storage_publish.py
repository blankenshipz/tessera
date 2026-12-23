"""Publishing large objects to a storage backend through a reference row (platform storage).

The path never holds a SQLite write transaction during network I/O:

1. **Admit and reserve** (one ``BEGIN IMMEDIATE`` transaction on one connection): the
   idempotency check, the admission gate (licence policy and copy count) and the
   ``storage_object_refs`` row in state ``publishing`` (delete refuses it) with its
   ``storage_uploads`` record (``open``). Two concurrent publishes serialize here.
2. **Stream** (no transaction): the bytes go to the backend one part at a time; each
   multipart id and part digest is recorded in its own short transaction between network
   calls, so an interrupted upload can resume. No bytes ever enter SQLite.
3. **Commit** (one short transaction): the declared sha256 and size matched what was sent
   and a HEAD confirmed both the size and the recorded sha256 metadata, so the reference
   becomes ``active`` and the upload ``completed``. Only a retryable failure (transport or
   5xx, classified once by the backend) leaves a multipart upload ``open`` for ``resume``; an
   open upload that goes stale is settled (``completed`` if a HEAD proves size and sha256,
   else ``expired``; left open while the backend cannot answer) by ``settle_stale_uploads``.
   A publish with ``resume_after`` continues an open upload of the same object once nothing
   was recorded on it for that long (a lease: each recorded part renews it).
   Any other failure is checked with one HEAD: an object the provider did write (a lost
   reply) is finished ``ok``; otherwise it is deleted if present and both rows say ``aborted``.

**Unconfirmed aborts.** A reference says ``aborted`` only when nothing can be left on the
backend: the provider refused the write, a HEAD found no object, or a DELETE was accepted.
When neither HEAD nor DELETE can prove that, the reference stays ``publishing`` while its
upload says ``aborted``. No other path writes that pair, and it needs no new state: a
``publishing`` reference already counts as a licensed copy, is never served or listed as live,
and is not an orphan to reconcile. ``delete``, ``settle_stale_uploads`` and a publish of the
same object each resolve it.

**Two senders.** After a takeover (``resume_after``) the first sender may still be running. A
failed sender therefore claims the upload before it deletes anything: in one transaction, only
while the reference is ``publishing`` and the upload not ``completed``, the upload becomes
``aborted``. A completed publish is never undone, and a claimed one is never activated by the
sender that lost it (``storage_upload_closed``).

The admission gate runs for every placement. The default gate admits unlicensed placements
and refuses every licensed one; the licensed-input gate (``licensed_admission``) checks the
owner-approved licence policy. Reads always hash: ``read_to`` streams into a sink and fails
closed on a mismatch, and after a restore that hashed read is what clears ``unverified``.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

from .project_artifacts import ProjectArtifactStorageError
from .storage_backends import STAGE_OUTPUT_CLASS, BackendRegistry
from .storage_refs import (
    DATA_CLASSES,
    LIVE_REF_STATES,
    OBJECT_ROLES,
    RETENTION_CLASSES,
    UNCONFIRMED_ABORTS_FROM,
    StorageRef,
    StorageRefError,
    check_reference,
    namespaces,
    new_ref_id,
    opaque_key,
)
from .store import DATABASE_NAME, _connect, utc_now
from .store import _parse_utc as parse_utc

#: ``admission(request, connection) -> dict`` is called for **every** placement, inside the
#: reservation's ``BEGIN IMMEDIATE`` transaction on the same connection, so its policy and
#: copy-count reads and the reservation it admits are one atomic step. It returns
#: ``{"licence_policy_digest", "retain_until_cap", ...}`` or raises a typed refusal
#: (``licensed_admission``). It must not write and must not touch the network.
Admission = Callable[[dict[str, Any], sqlite3.Connection], dict[str, Any]]

#: An ``open`` upload not updated for this long is *uncertain*: the process that owned it is
#: gone. ``settle_stale_uploads`` (and a publish of the same object) resolves it: a HEAD that
#: proves the object complete activates it, otherwise the upload is aborted (``expired``).
DEFAULT_STALE_UPLOAD_SECONDS = 6 * 3600


class PublishInProgress(StorageRefError):
    """``storage_publish_in_progress``. ``reserved_at`` is when the publish that is in the way
    reserved its reference, so a caller can tell a running upload from one
    that never ends."""

    def __init__(self, text: str, reserved_at: str | None = None):
        super().__init__("storage_publish_in_progress", text)
        self.reserved_at = reserved_at


#: Reference columns that make up an admission request (``tenant_id`` is the row's ``org_id``).
_REQUEST_COLUMNS = (
    "data_class",
    "licence_label",
    "lock_mode",
    "logical_name",
    "logical_scope",
    "profile_id",
    "project_id",
    "retention_class",
    "sha256",
    "size",
)

#: No HEAD was answered: the object may or may not exist (``None`` means a clean 404).
_UNKNOWN: Any = object()


def _never_written(error: ProjectArtifactStorageError) -> bool:
    """The failure itself proves this reference's object was not written: creating a multipart
    upload (which writes no object) failed, or a single PUT was refused before it was sent
    (bad digest or size) or by a definite 4xx reply."""
    op, kind = getattr(error, "op", None), getattr(error, "kind", None)
    if op == "create_multipart":
        return True
    refused = kind == "client" and getattr(error, "status", None) is not None
    return op == "put" and (kind == "integrity" or refused)


def _continuable(upload: sqlite3.Row, backend: Any) -> bool:
    """An open upload has a multipart upload whose parts still fit the profile's part size."""
    return upload["multipart_upload_id"] is not None and upload["part_size"] == backend.part_size


def _confirms(head: Any, ref: StorageRef) -> bool:
    """A HEAD confirms a publish only when the object exists with the reference's size and
    its recorded sha256 metadata equals the reference's sha256 (size alone is not proof)."""
    return head not in (None, _UNKNOWN) and head.size == ref.size and head.sha256 == ref.sha256


def is_licensed_request(request: dict[str, Any]) -> bool:
    return (
        request.get("retention_class") == "dated_licensed"
        or request.get("data_class") == "licensed"
        or request.get("licence_label") is not None
    )


def public_only_admission(request: dict[str, Any], connection: sqlite3.Connection) -> dict:
    """The publisher's default gate: admits unlicensed placements, refuses every licensed one
    and every ``artifact_large`` (stage output) placement, which only the stage-output gate
    (``stage_output_storage.stage_output_admission``) may admit."""
    if request.get("retention_class") == STAGE_OUTPUT_CLASS:
        raise StorageRefError(
            "stage_output_gate_required", "artifact_large is placed only by the stage-output gate"
        )
    if is_licensed_request(request):
        raise StorageRefError(
            "licence_gate_required", "a licensed placement needs the licensed-input gate"
        )
    return {"licence_policy_digest": None}


_refuse_without_gate = public_only_admission


@contextmanager
def write_transaction(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """``BEGIN IMMEDIATE`` .. ``COMMIT`` (``ROLLBACK`` on error). The store's connections are
    autocommit, so ``with connection:`` alone would not group statements."""
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield connection
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    connection.execute("COMMIT")


class StoragePublisher:
    def __init__(
        self,
        state_dir: Path,
        registry: BackendRegistry,
        *,
        admission: Admission | None = None,
        tenant_id: str = "org_local",
        stale_upload_seconds: int = DEFAULT_STALE_UPLOAD_SECONDS,
    ):
        self.state_dir = Path(state_dir)
        self.registry = registry
        self.admission = admission or public_only_admission
        self.tenant_id = tenant_id
        self.stale_upload_seconds = stale_upload_seconds

    def _connect(self) -> sqlite3.Connection:
        connection = _connect(self.state_dir / DATABASE_NAME)
        connection.row_factory = sqlite3.Row
        return connection

    # -- reads of the index ------------------------------------------------------------------

    def find(
        self,
        logical_scope: str,
        logical_name: str | None = None,
        *,
        states=LIVE_REF_STATES,
        project_id: str | None = None,
    ) -> list[StorageRef]:
        """Live references in this publisher's organization (and ``project_id`` if given)."""
        marks = ",".join("?" for _ in states)
        query = (
            "SELECT * FROM storage_object_refs WHERE org_id=? AND logical_scope=? "
            f"AND state IN ({marks})"
        )
        params: list[Any] = [self.tenant_id, logical_scope, *sorted(states)]
        if project_id is not None:
            query += " AND project_id=?"
            params.append(project_id)
        if logical_name is not None:
            query += " AND logical_name=?"
            params.append(logical_name)
        query += " ORDER BY segment_offset, logical_name, ref_id"
        connection = self._connect()
        try:
            return [StorageRef.from_row(row) for row in connection.execute(query, params)]
        finally:
            connection.close()

    def get(self, ref_id: str) -> StorageRef:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT * FROM storage_object_refs WHERE ref_id=?", (ref_id,)
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            raise StorageRefError("storage_ref_unknown", f"no reference {ref_id}")
        return StorageRef.from_row(row)

    # -- publish -----------------------------------------------------------------------------

    def publish(
        self,
        source: BinaryIO,
        *,
        sha256: str,
        size: int,
        project_id: str,
        retention_class: str,
        object_role: str,
        logical_scope: str,
        logical_name: str,
        data_class: str,
        segment_offset: int | None = None,
        licence_label: str | None = None,
        profile_id: str | None = None,
        artifact_id: str | None = None,
        resume_after: float | None = None,
    ) -> StorageRef:
        """Place one object. Idempotent: the same object (scope, name, offset, sha256, size,
        profile) already live returns its existing reference and sends nothing; one still
        publishing refuses ``storage_publish_in_progress`` unless it is stale, when it is
        settled first. The admission gate runs for every placement in the reservation's
        transaction (see ``Admission``).

        ``resume_after`` (seconds, off by default): an open upload of the same object on which
        nothing was recorded for that long is taken over instead of refused. Its multipart
        upload is continued from the recorded parts, after the admission gate ran again; one
        with nothing to continue is settled and sent anew."""
        if retention_class not in RETENTION_CLASSES:
            raise StorageRefError("storage_class_unknown", f"unknown class {retention_class}")
        if object_role not in OBJECT_ROLES or data_class not in DATA_CLASSES:
            raise StorageRefError("storage_ref_invalid", "unknown object role or data class")
        if retention_class == STAGE_OUTPUT_CLASS and not getattr(
            self.admission, "stage_output_gate", False
        ):
            # The class itself is gated: only the stage-output gate (lineage classification,
            # recorded digest, private profile) may admit it, whatever admission was passed.
            raise StorageRefError(
                "stage_output_gate_required",
                "artifact_large is placed only by the stage-output gate",
            )
        profile_id = profile_id or self.registry.placement_profile(retention_class)
        profile = self.registry.profile(profile_id)
        backend = self.registry.backend(profile_id)
        request = {
            "data_class": data_class,
            "licence_label": licence_label,
            "lock_mode": profile.lock.mode,
            "logical_name": logical_name,
            "logical_scope": logical_scope,
            "profile_id": profile_id,
            "project_id": project_id,
            "retention_class": retention_class,
            "sha256": sha256,
            "size": size,
            "tenant_id": self.tenant_id,
        }
        identity = (project_id, logical_scope, logical_name, segment_offset, sha256, size)
        reserved_at = None
        for _attempt in range(2):
            outcome = self._admit_and_reserve(
                request,
                identity,
                backend,
                profile.lock.mode,
                artifact_id,
                object_role,
                resume_after,
            )
            if isinstance(outcome, StorageRef):
                return outcome  # already placed: nothing is sent
            if outcome[0] == "resume":
                return self.resume(outcome[1], source)
            if outcome[0] == "stale":
                reserved_at = self._upload(outcome[1])["created_at"]
                if self._settle(outcome[1], adopt=True) == "uncertain":
                    # Never send a second copy beside one that may already be there.
                    raise PublishInProgress(
                        "an earlier upload of the same object may still be on the backend, "
                        "which could not confirm or remove it",
                        reserved_at,
                    )
                continue
            ref, upload_id = outcome
            return self._stream(ref, upload_id, backend, source, resume=None)
        raise PublishInProgress("the same object is still being published", reserved_at)

    def _admit_and_reserve(
        self, request, identity, backend, lock_mode, artifact_id, role, resume_after=None
    ):
        """One ``BEGIN IMMEDIATE`` transaction on one connection: the idempotency check, the
        admission gate (policy, copy count) and the reservation rows. Two concurrent
        publishes serialize here, so both can never pass a copy limit."""
        project_id, scope, name, offset, sha256, size = identity
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = connection.execute(
                    """SELECT r.*, u.upload_id, u.state AS upload_state,
                    u.updated_at AS upload_updated, u.created_at AS upload_created,
                    u.multipart_upload_id, u.part_size
                    FROM storage_object_refs r LEFT JOIN storage_uploads u
                    ON u.ref_id = r.ref_id
                    WHERE r.org_id=? AND r.project_id=? AND r.logical_scope=? AND r.logical_name=?
                    AND r.segment_offset IS ? AND r.sha256=? AND r.size=? AND r.profile_id=?
                    AND r.state IN ('publishing', 'active') ORDER BY r.created_at LIMIT 1""",
                    (
                        self.tenant_id,
                        project_id,
                        scope,
                        name,
                        offset,
                        sha256,
                        size,
                        request["profile_id"],
                    ),
                ).fetchone()
                if existing is not None and existing["state"] == "active":
                    connection.execute("COMMIT")
                    return StorageRef.from_row(existing)
                if existing is not None:
                    is_open = existing["upload_state"] == "open"
                    takeover = (
                        is_open
                        and resume_after is not None
                        and self._idle_for(existing["upload_updated"], resume_after)
                    )
                    if (
                        existing["upload_state"] == "aborted"
                        or (is_open and self._is_stale(existing["upload_updated"]))
                        or (takeover and not _continuable(existing, backend))
                    ):
                        connection.execute("COMMIT")
                        return ("stale", existing["upload_id"])
                    if takeover:
                        # More bytes leave the box, so the gate decides again. The new
                        # updated_at is the lease: no second publish takes over meanwhile.
                        self.admission(dict(request), connection)
                        connection.execute(
                            "UPDATE storage_uploads SET updated_at=? WHERE upload_id=?",
                            (utc_now(), existing["upload_id"]),
                        )
                        connection.execute("COMMIT")
                        return ("resume", existing["upload_id"])
                    connection.execute("COMMIT")
                    raise PublishInProgress(
                        f"{existing['ref_id']} is still being published",
                        existing["upload_created"] or existing["created_at"],
                    )
                decision = self.admission(dict(request), connection)
                cap = decision.get("retain_until_cap")
                lock_mode = decision.get("lock_mode", lock_mode)
                retain_until = backend.retain_until(cap=cap) if lock_mode != "none" else None
                tenant, project = namespaces(self.tenant_id, project_id)
                ref_id = new_ref_id()
                ref = StorageRef(
                    ref_id=ref_id,
                    project_id=project_id,
                    backend_kind=backend.kind,
                    profile_id=request["profile_id"],
                    tenant_namespace=tenant,
                    project_namespace=project,
                    object_key=opaque_key(ref_id),
                    sha256=sha256,
                    size=size,
                    state="publishing",
                    retention_class=request["retention_class"],
                    lock_mode=lock_mode if retain_until else "none",
                    retain_until=retain_until,
                    artifact_id=artifact_id,
                    object_role=role,
                    logical_scope=scope,
                    logical_name=name,
                    segment_offset=offset,
                    data_class=request["data_class"],
                    licence_label=request["licence_label"],
                )
                upload_id = "supl_" + uuid.uuid4().hex
                self._insert_reservation(connection, ref, upload_id, backend.part_size, decision)
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        except sqlite3.IntegrityError as error:
            raise StorageRefError("storage_ref_invalid", "the reference was refused") from error
        finally:
            connection.close()
        return ref, upload_id

    def _stream(self, ref: StorageRef, upload_id: str, backend, source, *, resume) -> StorageRef:
        try:
            backend.put_ref_stream(
                ref,
                source,
                on_create=lambda multipart_id: self._record_multipart(upload_id, multipart_id),
                on_part=lambda part: self._record_part(upload_id, part),
                resume=resume,
                keep_on_error=True,
            )
            head = backend.head_ref(ref)
        except ProjectArtifactStorageError as error:
            if not self._written_anyway(ref, upload_id, backend, error):
                raise
        except BaseException:
            self._abort(ref, upload_id, backend, self._look(backend, ref))
            raise
        else:
            if not _confirms(head, ref):
                self._abort(ref, upload_id, backend, head)
                raise StorageRefError(
                    "storage_publish_unconfirmed", f"{ref.object_key} missing or mismatched"
                )
            if not self._finish(ref.ref_id, upload_id, ok=True):
                raise StorageRefError(
                    "storage_upload_closed", f"{upload_id} was ended while it was being sent"
                )
        return self.get(ref.ref_id)

    def _written_anyway(self, ref: StorageRef, upload_id: str, backend, error) -> bool:
        """After a failed send: True when one HEAD proves the object landed (its reply was
        lost) and the reference is now ``active``. Otherwise the upload is left ``open`` for
        ``resume`` (``S3BackendError.retryable``, classified once by the backend, with a
        multipart upload to continue) or aborted."""
        if _never_written(error):
            self._finish(ref.ref_id, upload_id, ok=False)
            return False
        resumable = getattr(error, "retryable", False) and self._resumable(upload_id)
        if resumable and getattr(error, "op", None) == "upload_part":
            return False  # not completed yet, so no object to look for
        head = self._look(backend, ref)
        # An integrity failure means the source is not the declared object, whatever is there.
        if getattr(error, "kind", None) != "integrity" and _confirms(head, ref):
            return self._finish(ref.ref_id, upload_id, ok=True)
        if not resumable:
            self._abort(ref, upload_id, backend, head)
        return False

    @staticmethod
    def _look(backend, ref: StorageRef) -> Any:
        """One HEAD: what is there, None when absent, ``_UNKNOWN`` when it cannot be told."""
        try:
            return backend.head_ref(ref)
        except ProjectArtifactStorageError:
            return _UNKNOWN

    @staticmethod
    def _removed(backend, ref: StorageRef, head: Any) -> bool:
        """Whether the backend provably holds no object for ``ref``: the HEAD said so, or the
        DELETE of what is (or may be) there was accepted. A lock, a failure, or a hold after a
        restore (never deleted) is no."""
        if head is None:
            return True
        if ref.held:
            return False
        try:
            return backend.delete_ref(ref) in ("deleted", "absent")
        except (ProjectArtifactStorageError, StorageRefError):
            return False

    def _abort(
        self, ref: StorageRef, upload_id: str, backend, head: Any, *, state: str = "aborted"
    ) -> bool | None:
        """Close a failed publish: ``aborted`` once nothing is left on the backend (True), else
        an unconfirmed abort (False; see the module docstring), which keeps the reference
        tracked. None: another sender completed or closed it meanwhile, so nothing was
        deleted or changed."""
        if not self._claim_abort(ref.ref_id, upload_id):
            return None
        if self._removed(backend, ref, head):
            self._finish(ref.ref_id, upload_id, ok=False, upload_state=state)
            return True
        return False

    def _claim_abort(self, ref_id: str, upload_id: str) -> bool:
        """Before any delete: mark the upload ``aborted`` if its publish has not ended, in one
        statement. From then on only ``_settle(adopt=True)`` may still activate it."""
        connection = self._connect()
        try:
            with write_transaction(connection):
                cursor = connection.execute(
                    """UPDATE storage_uploads SET state='aborted', updated_at=?
                    WHERE upload_id=? AND state != 'completed' AND EXISTS (
                        SELECT 1 FROM storage_object_refs WHERE ref_id=? AND state='publishing')""",
                    (utc_now(), upload_id, ref_id),
                )
        finally:
            connection.close()
        return cursor.rowcount > 0

    def _upload(self, upload_id: str) -> sqlite3.Row:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT * FROM storage_uploads WHERE upload_id=?", (upload_id,)
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            raise StorageRefError("storage_upload_unknown", f"no upload {upload_id}")
        return row

    def _resumable(self, upload_id: str) -> bool:
        return self._upload(upload_id)["multipart_upload_id"] is not None

    def uploads(self, state: str = "open") -> list[dict[str, Any]]:
        """Upload records in ``state`` (no bytes; part digests only)."""
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT * FROM storage_uploads WHERE state=? ORDER BY created_at, upload_id",
                (state,),
            ).fetchall()
        finally:
            connection.close()
        return [dict(row) for row in rows]

    def resume(self, upload_id: str, source: BinaryIO) -> StorageRef:
        """Continue an interrupted multipart upload from its recorded parts. ``source`` must
        give the same bytes from the start: every recorded part is re-read and must hash to
        its recorded sha256, or the upload is aborted (fails closed)."""
        from .s3_compatible import UploadProgress

        row = self._upload(upload_id)
        ref = self.get(row["ref_id"])
        if row["state"] != "open" or ref.state != "publishing":
            raise StorageRefError("storage_upload_closed", f"{upload_id} is {row['state']}")
        progress = UploadProgress(row["multipart_upload_id"], json.loads(row["parts_json"]))
        return self._stream(ref, upload_id, self.registry.for_ref(ref), source, resume=progress)

    def abandon(self, upload_id: str) -> None:
        """Abort an open upload on the backend, delete the object if it was written after all,
        then mark the upload and its reference aborted (unconfirmed when that is not proved)."""
        row = self._upload(upload_id)
        if row["state"] != "open":
            raise StorageRefError("storage_upload_closed", f"{upload_id} is {row['state']}")
        ref = self.get(row["ref_id"])
        backend = self.registry.for_ref(ref)
        if row["multipart_upload_id"]:
            backend.abort_upload(ref, row["multipart_upload_id"])
        self._abort(ref, upload_id, backend, self._look(backend, ref))

    def _insert_reservation(
        self,
        connection: sqlite3.Connection,
        ref: StorageRef,
        upload_id: str,
        part_size: int,
        decision: dict[str, Any],
    ) -> None:
        """The reservation rows, in the caller's transaction, before any network I/O."""
        now = utc_now()
        placement = hashlib.sha256(
            json.dumps(
                [ref.backend_kind, ref.profile_id, ref.retention_class, ref.lock_mode],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        connection.execute(
            """INSERT INTO storage_object_refs (ref_id, org_id, project_id, artifact_id,
            backend_kind, profile_id, tenant_namespace, project_namespace, object_key,
            object_role, logical_scope, logical_name, segment_offset, sha256, size,
            retention_class, state, held, verify_level, verified_at, lock_mode,
            retain_until, data_class, licence_label, licence_policy_digest,
            placement_digest, created_at, published_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'publishing',0,'unverified',NULL,?,?,?,
            ?,?,?,?,NULL)""",
            (
                ref.ref_id,
                self.tenant_id,
                ref.project_id,
                ref.artifact_id,
                ref.backend_kind,
                ref.profile_id,
                ref.tenant_namespace,
                ref.project_namespace,
                ref.object_key,
                ref.object_role,
                ref.logical_scope,
                ref.logical_name,
                ref.segment_offset,
                ref.sha256,
                ref.size,
                ref.retention_class,
                ref.lock_mode,
                ref.retain_until,
                ref.data_class,
                ref.licence_label,
                decision.get("licence_policy_digest"),
                placement,
                now,
            ),
        )
        connection.execute(
            """INSERT INTO storage_uploads (upload_id, ref_id, org_id, project_id, backend_kind,
            profile_id, multipart_upload_id, part_size, parts_json, declared_sha256,
            declared_size, state, created_at, updated_at)
            VALUES (?,?,?,?,?,?,NULL,?,'[]',?,?,'open',?,?)""",
            (
                upload_id,
                ref.ref_id,
                self.tenant_id,
                ref.project_id,
                ref.backend_kind,
                ref.profile_id,
                part_size,
                ref.sha256,
                ref.size,
                now,
                now,
            ),
        )

    # -- uncertain uploads -------------------------------------------------------------------

    @staticmethod
    def _idle_for(updated_at: str | None, seconds: float, now: datetime | None = None) -> bool:
        if updated_at is None:
            return True
        now = now or datetime.now(UTC)
        return (now - parse_utc(updated_at)).total_seconds() >= seconds

    def _is_stale(self, updated_at: str | None, now: datetime | None = None) -> bool:
        return self._idle_for(updated_at, self.stale_upload_seconds, now)

    def unconfirmed_aborts(self) -> list[dict[str, Any]]:
        """Upload records of failed publishes whose object may still be on the backend."""
        connection = self._connect()
        try:
            rows = connection.execute(
                f"SELECT u.* {UNCONFIRMED_ABORTS_FROM} ORDER BY u.created_at, u.upload_id"
            ).fetchall()
        finally:
            connection.close()
        return [dict(row) for row in rows]

    def settle_stale_uploads(
        self,
        *,
        now: datetime | None = None,
        profile_id: str | None = None,
        org_id: str | None = None,
        retention_class: str | None = None,
    ) -> list[dict[str, str]]:
        """Resolve every ``open`` upload older than ``stale_upload_seconds`` (an uncertain
        state: its process is gone) and every unconfirmed abort, of all or only of one
        profile, organization and retention class.

        For a stale upload, a HEAD that proves the object complete (size and sha256) activates
        the reference; otherwise what is there is removed and the upload is ``expired``. An
        unconfirmed abort was already reported as failed, so its object is removed, never
        activated here. Returns ``[{"upload_id", "outcome"}]``; ``uncertain`` means the backend
        could not prove either, and the rows stay tracked for the next run."""
        due = [row for row in self.uploads("open") if self._is_stale(row["updated_at"], now)]
        return [
            {"upload_id": row["upload_id"], "outcome": self._settle(row)}
            for row in [*due, *self.unconfirmed_aborts()]
            if profile_id in (None, row["profile_id"])
            and org_id in (None, row["org_id"])
            and (
                retention_class is None
                or self.get(row["ref_id"]).retention_class == retention_class
            )
        ]

    def _settle(self, upload: dict[str, Any] | str, *, adopt: bool = False) -> str:
        """``completed``, ``expired``, ``aborted`` (an unconfirmed abort, now confirmed),
        ``uncertain`` or ``closed``. ``adopt``: the caller is publishing this very object, so
        an unconfirmed abort whose object did land complete is activated too."""
        row = dict(self._upload(upload)) if isinstance(upload, str) else upload
        ref = self.get(row["ref_id"])
        if row["state"] not in ("open", "aborted") or ref.state != "publishing":
            return "closed"
        backend = self.registry.for_ref(ref)
        head = self._look(backend, ref)
        if head is _UNKNOWN:
            return "uncertain"  # an outage proves nothing: the rows stay as they are
        if (adopt or row["state"] == "open") and _confirms(head, ref):
            done = self._finish(ref.ref_id, row["upload_id"], ok=True, adopt=adopt)
            return "completed" if done else "uncertain"  # lost to a concurrent abort
        if row["multipart_upload_id"]:
            try:
                backend.abort_upload(ref, row["multipart_upload_id"])
            except ProjectArtifactStorageError:
                pass  # the backend's own multipart expiry removes it; the row is closed here
        state = "expired" if row["state"] == "open" else "aborted"
        removed = self._abort(ref, row["upload_id"], backend, head, state=state)
        if removed is None:
            return "closed"  # another sender completed or closed it since the rows were read
        return state if removed else "uncertain"

    def _update_upload(self, upload_id: str, **values: Any) -> None:
        sets = ", ".join(f"{name}=?" for name in values)
        connection = self._connect()
        try:
            with write_transaction(connection):
                connection.execute(
                    f"UPDATE storage_uploads SET {sets}, updated_at=? WHERE upload_id=?",
                    (*values.values(), utc_now(), upload_id),
                )
        finally:
            connection.close()

    def _record_multipart(self, upload_id: str, multipart_id: str) -> None:
        self._update_upload(upload_id, multipart_upload_id=multipart_id)

    def _record_part(self, upload_id: str, part: dict[str, Any]) -> None:
        connection = self._connect()
        try:
            with write_transaction(connection):
                row = connection.execute(
                    "SELECT parts_json FROM storage_uploads WHERE upload_id=?", (upload_id,)
                ).fetchone()
                parts = json.loads(row["parts_json"])
                parts.append({key: part[key] for key in ("etag", "number", "sha256", "size")})
                connection.execute(
                    "UPDATE storage_uploads SET parts_json=?, updated_at=? WHERE upload_id=?",
                    (json.dumps(parts, separators=(",", ":")), utc_now(), upload_id),
                )
        finally:
            connection.close()

    def _finish(
        self,
        ref_id: str,
        upload_id: str,
        *,
        ok: bool,
        upload_state: str | None = None,
        adopt: bool = False,
    ) -> bool:
        """End a publish in one transaction. A completed upload stays completed. ``ok``
        activates the reference only while its upload is ``open`` (or, with ``adopt``, an
        unconfirmed abort). Returns whether the publish is now in the asked-for state."""
        now = utc_now()
        connection = self._connect()
        try:
            with write_transaction(connection):
                row = connection.execute(
                    """SELECT u.state AS upload_state, r.state AS ref_state FROM storage_uploads u
                    JOIN storage_object_refs r ON r.ref_id = u.ref_id WHERE u.upload_id=?""",
                    (upload_id,),
                ).fetchone()
                if row["upload_state"] == "completed":
                    return ok
                if ok:
                    endable = ("open", "aborted") if adopt else ("open",)
                    if row["ref_state"] != "publishing" or row["upload_state"] not in endable:
                        return False
                    connection.execute(
                        """UPDATE storage_object_refs SET state='active', verify_level='head',
                        verified_at=?, published_at=? WHERE ref_id=? AND state='publishing'""",
                        (now, now, ref_id),
                    )
                else:
                    connection.execute(
                        "UPDATE storage_object_refs SET state='aborted' "
                        "WHERE ref_id=? AND state='publishing'",
                        (ref_id,),
                    )
                connection.execute(
                    "UPDATE storage_uploads SET state=?, updated_at=? WHERE upload_id=?",
                    (upload_state or ("completed" if ok else "aborted"), now, upload_id),
                )
        finally:
            connection.close()
        return True

    # -- read --------------------------------------------------------------------------------

    def read_to(self, ref: StorageRef, sink: BinaryIO) -> int:
        """A hashed, streamed read (the only way a reference is served). Fails closed on a
        mismatch and marks an ``active`` reference ``degraded`` (a tombstone or a pending
        delete stays what it is); on success records ``sha256``."""
        if ref.state not in LIVE_REF_STATES:
            raise StorageRefError("storage_ref_not_live", f"{ref.ref_id} is {ref.state}")
        backend = self.registry.for_ref(ref)
        try:
            count = backend.read_ref_to(ref, sink)
        except ProjectArtifactStorageError as error:
            if getattr(error, "kind", None) == "integrity":
                self._mark(ref.ref_id, only_from=("active",), state="degraded")
            raise
        self._mark(ref.ref_id, verify_level="sha256", verified_at=utc_now())
        return count

    def read_range(self, ref: StorageRef, start: int, length: int) -> bytes:
        """A ranged read, allowed only after a hashed read verified the object."""
        if ref.state not in LIVE_REF_STATES or ref.verify_level != "sha256":
            raise StorageRefError(
                "storage_ref_unverified", f"{ref.ref_id} needs a hashed read before a range"
            )
        return self.registry.for_ref(ref).range_ref(ref, start, length)

    def _mark(self, ref_id: str, *, only_from: tuple[str, ...] = (), **values: Any) -> bool:
        """Update one reference; with ``only_from``, only while its state is one of those (in
        the same statement, so a concurrent change of state is never overwritten). Returns
        whether it was updated."""
        sets = ", ".join(f"{name}=?" for name in values)
        guard = f" AND state IN ({','.join('?' for _ in only_from)})" if only_from else ""
        connection = self._connect()
        try:
            with write_transaction(connection):
                cursor = connection.execute(
                    f"UPDATE storage_object_refs SET {sets} WHERE ref_id=?{guard}",
                    (*values.values(), ref_id, *only_from),
                )
        finally:
            connection.close()
        return cursor.rowcount > 0

    def reverify(self, ref_id: str) -> str:
        """Check a ``degraded`` reference again and make it ``active`` when its object proves
        good: HEAD (existence, size, recorded sha256, lock) and a full hashed read. Returns
        ``restored`` or what is wrong (``missing``, ``size_mismatch``, ``sha256_mismatch``,
        ``lock_downgrade``, ``unavailable``); then the reference stays ``degraded``.

        Degraded copies do not count against a licence's copy limit, so restoring one is a
        placement: the admission gate runs in the transaction that restores it, and a refusal
        is raised and changes nothing."""
        ref = self.get(ref_id)
        if ref.state != "degraded":
            raise StorageRefError("storage_ref_not_degraded", f"{ref_id} is {ref.state}")
        finding = check_reference(ref, self.registry, "sha256")
        if finding is not None:
            return finding["finding"]
        connection = self._connect()
        try:
            with write_transaction(connection):
                row = connection.execute(
                    "SELECT * FROM storage_object_refs WHERE ref_id=? AND state='degraded'",
                    (ref_id,),
                ).fetchone()
                if row is None:
                    raise StorageRefError(
                        "storage_ref_not_degraded", f"{ref_id} changed while it was read"
                    )
                request = {name: row[name] for name in _REQUEST_COLUMNS}
                self.admission({**request, "tenant_id": row["org_id"]}, connection)
                connection.execute(
                    "UPDATE storage_object_refs SET state='active', verify_level='sha256', "
                    "verified_at=? WHERE ref_id=?",
                    (utc_now(), ref_id),
                )
        finally:
            connection.close()
        return "restored"

    # -- delete ------------------------------------------------------------------------------

    def delete(self, ref_id: str) -> str:
        """Delete a ``tombstoned`` (or retry a ``delete_intent``/``delete_deferred``)
        reference: intent first, then the backend call outside any transaction. A lock
        refusal leaves ``delete_deferred`` (expected, not an incident). An unconfirmed abort
        needs no tombstone (it was never live) and stays one until its delete is accepted."""
        ref = self.get(ref_id)
        unconfirmed = ref.state == "publishing" and any(
            row["ref_id"] == ref_id for row in self.unconfirmed_aborts()
        )
        if not unconfirmed and ref.state not in ("tombstoned", "delete_intent", "delete_deferred"):
            raise StorageRefError(
                "storage_ref_not_tombstoned", f"{ref_id} is {ref.state}; tombstone it first"
            )
        if ref.held:
            raise StorageRefError("storage_ref_held", f"{ref_id} is held after a restore")
        if unconfirmed:
            outcome = self.registry.for_ref(ref).delete_ref(ref)
            if outcome != "deferred":
                self._mark(ref_id, state="deleted")
            return outcome
        self._mark(ref_id, state="delete_intent")
        outcome = self.registry.for_ref(ref).delete_ref(ref)
        self._mark(ref_id, state="delete_deferred" if outcome == "deferred" else "deleted")
        return outcome

    def tombstone(self, ref_id: str) -> None:
        """Mark an ``active`` or ``degraded`` reference for deletion. A damaged copy must be
        removable too; ``delete`` then removes its object."""
        if not self._mark(ref_id, only_from=("active", "degraded"), state="tombstoned"):
            raise StorageRefError("storage_ref_not_live", f"{ref_id} is {self.get(ref_id).state}")
