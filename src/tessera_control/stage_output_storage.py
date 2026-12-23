"""Stage outputs placed on a storage backend as an additional verified copy (``artifact_large``).

A succeeded campaign stage attempt indexes its outputs in ``campaign_stage_io``
(``direction='output'``); the bytes stay in ``artifacts.content``, or in the chunk store
(``snapshot_chunks``) for a large output, which keeps an empty ``content``. When the operator places
``artifact_large`` on a private bucket profile (``storage-backends.json``), this module copies
each output there through the platform publisher and reads it back hashed:

1. **Configured?** No file, or no ``artifact_large`` placement: ``configured: false``, no
   backend is opened, no secret is read, nothing touches the network. A real bucket also needs
   a recorded passing preflight (``storage_preflight``) for its current settings; without one
   the run stops as ``preflight_required`` before any request.
   Then stale uploads of earlier stage-output publishes are settled.
2. **Discover** (read-only, scoped to the organization and project in the query): output rows
   of succeeded attempts with no ``active`` reference at the requested verify level. With
   ``skip_terminal_held``, rows whose recorded labels are licensed are left out in SQL and
   only counted (``held_excluded``): recorded labels are add-only, so they stay held.
3. **Classify** (G1): the recorded output labels united with the stage's licensed input
   labels through lineage. A licensed label, a missing label row or an unreadable lineage
   (``unknown-lineage``) holds the output local (``held_local``): licensed stage outputs have
   no remote lane.
4. **Local bytes**: manifest entry, artifact row and content must match the index row's
   sha256 and size (``local_missing`` / ``local_corrupt`` otherwise; nothing is uploaded).
   Chunked bytes are checked chunk by chunk and as a whole first, then streamed one chunk at
   a time and checked again as they are sent.
5. **Publish** through ``StoragePublisher`` with ``stage_output_admission`` (G2, run inside
   the reservation transaction): digest-addressed (``logical_name`` is the sha256), under an
   opaque key, ``private_derived``, no licence label. No campaign, stage or file name reaches
   the provider.
6. **Read back** (``verify='sha256'``, the default): a full hashed GET; success records
   ``verify_level='sha256'`` (``verified``), an integrity failure marks the reference
   ``degraded`` (``readback_failed``).

An upload an earlier run left open is continued after ``RESUME_LEASE_SECONDS`` without
progress; until then it is ``in_progress``, and ``in_progress_aged`` (failing) once the publish
is older than ``AGED_IN_PROGRESS_SECONDS``.

One attempt per output per run; the run stops for the profile at the first transport or
server error (no retry loop). Reports carry outcome, reference id, sha256 and the backend
error kind and code only: never a host, bucket, key or credential. ``placed`` means the
reference is ``active``; ``verified`` means a hashed readback succeeded. Nothing here runs
inside a campaign runner tick or a write transaction of the runner.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

from . import license_labels
from .data_class import OUTPUT_DATA_CLASS
from .licensed_labels import is_licensed_label
from .project_artifacts import ProjectArtifactStorageError
from .storage_backends import (
    STAGE_OUTPUT_CLASS,
    BackendRegistry,
    StorageBackendsConfig,
    load_backends_config,
)
from .storage_refs import StorageRef, StorageRefError
from .store import DATABASE_NAME, LOCAL_ORG_ID, StoreError, _connect, _parse_utc

SCOPE_PREFIX = "stage-output:"
MAX_SCOPE = 300
MAX_LIMIT = 1000
VERIFY_LEVELS = ("head", "sha256")
OUTCOMES = (
    "verified",
    "placed",
    "already_placed",
    "held_local",
    "local_missing",
    "local_corrupt",
    "in_progress",
    # The publish in the way was reserved long ago and still has not ended: not a running upload.
    "in_progress_aged",
    "refused",
    "readback_failed",
    "failed",
    "pending",  # dry run only: would be published
    # An off-box copy exists for an output that is licensed now (labels grew after placement).
    # Reported, never deleted automatically: removing a copy is an owner decision.
    "placed_licensed_violation",
)
FAILING_OUTCOMES = frozenset(
    {
        "failed",
        "in_progress_aged",
        "local_corrupt",
        "placed_licensed_violation",
        "readback_failed",
    }
)
STATUSES = (
    "local_only",
    "held_local_licensed",
    "placed",
    "verified",
    "degraded",
    "placed_licensed_violation",
)
#: Rows scanned per run are capped at this multiple of ``limit`` (held, missing and corrupt
#: rows do not count as attempts, so they cannot starve placeable rows behind them).
SCAN_FACTOR = 20
#: Off-box copies of now-licensed outputs listed per run at most.
MAX_VIOLATIONS = MAX_LIMIT
#: Placed outputs read per query while looking for violations (a page size, not a cap).
VIOLATION_PAGE = 1000
LICENSED_LOCAL_ONLY = "stage_output_licensed_local_only"
#: An open upload without progress for this long is taken over (each sent part is progress).
RESUME_LEASE_SECONDS = 15 * 60
#: A publish still unfinished this long after its reservation fails the run.
AGED_IN_PROGRESS_SECONDS = 6 * 3600
#: ``stopped.error_kind`` when a real bucket has no recorded passing preflight.
PREFLIGHT_REQUIRED = "preflight_required"
#: ``<created_at>|<campaign_stage_io id>``: a position in the output index.
CURSOR = re.compile(r"^[0-9TZ:.+-]{1,64}\|[A-Za-z0-9_.:-]{1,200}$")


class StageOutputRefused(StorageRefError):
    """The stage-output gate refused a placement (fixed text, typed code)."""


# -- scope -----------------------------------------------------------------------------------


def stage_scope(campaign_id: str, stage_key: str) -> str:
    """``stage-output:<campaign>:<stage>`` (its sha256 when longer than the column allows).
    Local only: the scope names the reference row, never the remote key."""
    scope = f"{SCOPE_PREFIX}{campaign_id}:{stage_key}"
    if len(scope) > MAX_SCOPE:
        scope = SCOPE_PREFIX + "sha256:" + hashlib.sha256(scope.encode()).hexdigest()
    return scope


def _scope_owners(
    connection: sqlite3.Connection, org_id: str, project_id: str, scope: str, sha256: str
) -> list[tuple[str, str]]:
    """The (campaign, stage) pairs whose output with this digest the scope names."""
    rows = connection.execute(
        """SELECT DISTINCT campaign_id, stage_key FROM campaign_stage_io
        WHERE org_id=? AND project_id=? AND direction='output' AND sha256=?""",
        (org_id, project_id, sha256),
    ).fetchall()
    return sorted(
        (str(row[0]), str(row[1])) for row in rows if stage_scope(row[0], row[1]) == scope
    )


# -- G1: classification ----------------------------------------------------------------------


def classify(
    connection: sqlite3.Connection,
    *,
    org_id: str,
    project_id: str,
    campaign_id: str,
    stage_key: str,
) -> list[str]:
    """The licensed labels a stage's outputs carry (empty: not licensed). Recorded output
    labels united with the stage's licensed input labels through lineage; a missing label
    row, a missing or unreadable spec, or any failure but a busy database reads as
    ``unknown-lineage`` (licensed). Never uses caller-supplied labels."""
    from .campaign_models import normalize, parse_spec_json
    from .licensed_inputs import stage_licensed_labels

    labels: set[str] = set()
    try:
        recorded = license_labels.recorded_output_labels(
            connection, campaign_id, stage_key, org_id=org_id, project_id=project_id
        )
        labels |= set(recorded) if recorded is not None else {license_labels.UNKNOWN_LINEAGE}
        row = connection.execute(
            "SELECT spec_json FROM campaigns WHERE id=? AND org_id=? AND project_id=?",
            (campaign_id, org_id, project_id),
        ).fetchone()
        if row is None:
            labels.add(license_labels.UNKNOWN_LINEAGE)
        else:
            spec = normalize(parse_spec_json(row[0]))
            labels |= set(stage_licensed_labels(connection, spec, stage_key, org_id, project_id))
    except sqlite3.OperationalError:
        raise  # busy or locked: transient, the caller retries
    except Exception:  # noqa: BLE001 - an unreadable lineage fails closed, never open
        labels.add(license_labels.UNKNOWN_LINEAGE)
    return sorted(label for label in labels if is_licensed_label(label))


# -- G2: the publisher's admission gate for stage outputs -------------------------------------


def stage_output_admission(state_dir: Path, config: StorageBackendsConfig | None = None):
    """The ``Admission`` for stage outputs, run in the publisher's reservation transaction on
    its connection (reads only, no network). For ``artifact_large`` it refuses a licensed
    data class or any licence label, a non-private profile, a scope that does not name a
    recorded stage output with this digest, and a stage whose outputs are licensed now
    (labels are add-only, so a label added after classification is seen here). Then the
    licensed-input gate runs as for every placement."""
    from .licensed_admission import admission_gate

    state = Path(state_dir)
    base = admission_gate(state, config)

    def gate(request: dict[str, Any], connection: sqlite3.Connection) -> dict[str, Any]:
        if request.get("retention_class") == STAGE_OUTPUT_CLASS:
            if request.get("data_class") == "licensed" or request.get("licence_label") is not None:
                raise StageOutputRefused(LICENSED_LOCAL_ONLY, "licensed stage outputs stay local")
            backends = config if config is not None else load_backends_config(state)
            profile = None if backends is None else backends.profiles.get(request["profile_id"])
            if profile is None or profile.audience != "private":
                raise StageOutputRefused(
                    "stage_output_profile_not_private", "stage outputs go to a private profile"
                )
            org_id = request.get("tenant_id") or LOCAL_ORG_ID
            scope = str(request.get("logical_scope") or "")
            if not scope.startswith(SCOPE_PREFIX) or request.get("logical_name") != request.get(
                "sha256"
            ):
                raise StageOutputRefused(
                    "stage_output_scope_invalid", "not a digest-addressed stage output"
                )
            owners = _scope_owners(
                connection, org_id, request["project_id"], scope, request["sha256"]
            )
            if not owners:
                raise StageOutputRefused(
                    "stage_output_lineage_unknown", "no recorded stage output has this digest"
                )
            for campaign_id, stage_key in owners:
                if classify(
                    connection,
                    org_id=org_id,
                    project_id=request["project_id"],
                    campaign_id=campaign_id,
                    stage_key=stage_key,
                ):
                    raise StageOutputRefused(
                        LICENSED_LOCAL_ONLY, "licensed stage outputs stay local"
                    )
        return base(request, connection)

    gate.stage_output_gate = True  # the publisher admits artifact_large only through this gate
    return gate


# -- discovery and local bytes -----------------------------------------------------------------


class _NullSink:
    def write(self, data: bytes) -> int:
        return len(data)


def _database(state_dir: Path) -> Path | None:
    """The control database, or None when it does not exist yet (a fresh state directory):
    read paths then report nothing instead of creating an empty database."""
    path = Path(state_dir) / DATABASE_NAME
    return path if path.is_file() else None


def _terminal_held(labels_json: str | None) -> int:
    """1 when recorded output labels include a licensed one. ``campaign_output_license_labels``
    is add-only (enforced by trigger), so such a stage can never become placeable. Anything
    unclear is 0: the row is then scanned and classified as usual."""
    try:
        labels = json.loads(labels_json or "[]")
    except ValueError:
        return 0
    if not isinstance(labels, list):
        return 0
    return int(any(isinstance(label, str) and is_licensed_label(label) for label in labels))


def _connection(state_dir: Path) -> sqlite3.Connection:
    connection = _connect(Path(state_dir) / DATABASE_NAME)
    connection.row_factory = sqlite3.Row
    connection.create_function("tessera_stage_scope", 2, stage_scope, deterministic=True)
    connection.create_function("tessera_terminal_held", 1, _terminal_held, deterministic=True)
    return connection


def _cursor_of(row: sqlite3.Row) -> str:
    return f"{row['created_at']}|{row['id']}"


#: The stage's recorded labels hold it for good (see ``_terminal_held``).
_TERMINAL_HELD = """EXISTS (SELECT 1 FROM campaign_output_license_labels l
    WHERE l.campaign_id = io.campaign_id AND l.stage_key = io.stage_key
    AND l.org_id = io.org_id AND l.project_id = io.project_id
    AND tessera_terminal_held(l.labels_json))"""


def _unplaced(
    *,
    org_id: str,
    project_id: str | None,
    campaign_id: str | None,
    profile_id: str | None,
    levels: Iterable[str],
) -> tuple[str, list[Any]]:
    """``FROM .. WHERE`` for the outputs of succeeded attempts in scope and, with a profile,
    without an active reference on it at one of ``levels``."""
    query = """ FROM campaign_stage_io io
        JOIN campaign_stage_attempts a ON a.id = io.attempt_id
        WHERE io.direction='output' AND a.status='succeeded' AND io.org_id=?"""
    params: list[Any] = [org_id]
    if project_id is not None:
        query += " AND io.project_id=?"
        params.append(project_id)
    if campaign_id is not None:
        query += " AND io.campaign_id=?"
        params.append(campaign_id)
    if profile_id is not None:
        levels = tuple(levels)
        marks = ",".join("?" for _ in levels)
        query += f""" AND NOT EXISTS (SELECT 1 FROM storage_object_refs r
            WHERE r.org_id = io.org_id AND r.project_id = io.project_id
            AND r.logical_scope = tessera_stage_scope(io.campaign_id, io.stage_key)
            AND r.logical_name = io.sha256 AND r.sha256 = io.sha256 AND r.size = io.size_bytes
            AND r.profile_id = ? AND r.state = 'active' AND r.verify_level IN ({marks}))"""
        params += [profile_id, *levels]
    return query, params


def _discover(
    connection: sqlite3.Connection,
    *,
    limit: int,
    cursor: str | None,
    skip_terminal_held: bool = False,
    **scope: Any,
) -> list[sqlite3.Row]:
    query, params = _unplaced(**scope)
    if skip_terminal_held:
        query += f" AND NOT {_TERMINAL_HELD}"
    if cursor:
        created, _, row_id = cursor.partition("|")
        query += " AND (io.created_at > ? OR (io.created_at = ? AND io.id > ?))"
        params += [created, created, row_id]
    query = f"SELECT io.*{query} ORDER BY io.created_at, io.id LIMIT ?"
    return connection.execute(query, [*params, limit]).fetchall()


def _count_terminal_held(connection: sqlite3.Connection, **scope: Any) -> int:
    query, params = _unplaced(**scope)
    return connection.execute(f"SELECT COUNT(*){query} AND {_TERMINAL_HELD}", params).fetchone()[0]


class LocalBytesCorrupt(Exception):
    """Stored chunks stopped matching while they were being sent. Not a backend error: the
    publisher aborts the upload, and the output reads as ``local_corrupt``."""


class _ChunkReader(io.RawIOBase):
    """A chunked artifact as a sequential stream. Holds one chunk at a time; each is checked
    against its size, position and sha256 before any of its bytes are handed out."""

    def __init__(self, connection: sqlite3.Connection, artifact_id: str, relative_path: str):
        super().__init__()
        self._connection, self._artifact_id, self._path = connection, artifact_id, relative_path
        self._last = connection.execute(
            "SELECT MAX(seq) FROM snapshot_chunks WHERE owner_id=?", (artifact_id,)
        ).fetchone()[0]
        self._seq = self._offset = 0
        self._pending = memoryview(b"")

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        from .snapshot_chunks import read_chunk

        if not self._pending:
            if self._last is None or self._seq > self._last:
                return 0
            try:
                meta, content = read_chunk(self._connection, self._artifact_id, self._seq)
            except StoreError:
                raise LocalBytesCorrupt("a stored chunk is missing or does not match") from None
            if meta["relative_path"] != self._path or meta["offset"] != self._offset:
                raise LocalBytesCorrupt("a stored chunk is out of place")
            self._seq += 1
            self._offset += len(content)
            self._pending = memoryview(content)
        count = min(len(buffer), len(self._pending))
        buffer[:count] = self._pending[:count]
        self._pending = self._pending[count:]
        return count


@dataclass(frozen=True)
class _LocalCopy:
    """Verified local bytes. ``open`` gives a fresh stream from the first byte."""

    artifact_id: str
    open: Callable[[], BinaryIO]


def _chunked_copy(
    connection: sqlite3.Connection, artifact: sqlite3.Row, row: sqlite3.Row
) -> _LocalCopy | None:
    """The chunk store's copy of a large output, or None when it does not hash to the index
    row: the chunk layout, every chunk and the whole are checked, one chunk in memory."""
    from .large_artifacts import verify_artifact_bytes

    artifact_id, path = artifact["id"], artifact["relative_path"]
    if artifact["size"] != row["size_bytes"] or artifact["sha256"] != row["sha256"]:
        return None
    try:
        verify_artifact_bytes(connection, artifact_id, path, row["size_bytes"], row["sha256"])
    except StoreError:
        return None
    return _LocalCopy(artifact_id, lambda: _ChunkReader(connection, artifact_id, path))


def _local_bytes(connection: sqlite3.Connection, row: sqlite3.Row) -> tuple[str, _LocalCopy | None]:
    """``("ok", copy)``, ``("local_missing", None)`` or ``("local_corrupt", None)``: the
    manifest entry and the artifact's inline or chunked bytes must match the index row."""
    if not row["manifest_id"] or not row["path"]:
        return "local_missing", None
    manifest = connection.execute(
        "SELECT artifacts_json FROM artifact_manifests WHERE id=? AND project_id=?",
        (row["manifest_id"], row["project_id"]),
    ).fetchone()
    if manifest is None:
        return "local_missing", None
    try:
        entries = json.loads(manifest["artifacts_json"])
        entry = next(
            (e for e in entries if isinstance(e, dict) and e.get("relative_path") == row["path"]),
            None,
        )
    except (TypeError, ValueError):
        return "local_corrupt", None
    if entry is None or not isinstance(entry.get("id"), str):
        return "local_missing", None
    artifact = connection.execute(
        "SELECT id, relative_path, sha256, size, content FROM artifacts "
        "WHERE id=? AND project_id=?",
        (entry["id"], row["project_id"]),
    ).fetchone()
    if artifact is None or artifact["content"] is None:
        return "local_missing", None
    content = bytes(artifact["content"])
    if not content and row["size_bytes"]:  # a large artifact: its bytes are in the chunk store
        copy = _chunked_copy(connection, artifact, row)
        return ("local_corrupt", None) if copy is None else ("ok", copy)
    if (
        len(content) != row["size_bytes"]
        or hashlib.sha256(content).hexdigest() != row["sha256"]
        or artifact["sha256"] != row["sha256"]
    ):
        return "local_corrupt", None
    return "ok", _LocalCopy(artifact["id"], lambda: io.BytesIO(content))


# -- placement ---------------------------------------------------------------------------------


def _outcome(row: sqlite3.Row, outcome: str, **extra: Any) -> dict[str, Any]:
    entry = {
        "campaign_id": row["campaign_id"],
        "name": row["name"],
        "outcome": outcome,
        "project_id": row["project_id"],
        "ref_id": None,
        "sha256": row["sha256"],
        "size": row["size_bytes"],
        "stage_key": row["stage_key"],
    }
    entry.update(extra)
    return entry


def _error_fields(error: Exception) -> dict[str, Any]:
    """Closed vocabulary only: the backend's error kind, its S3 code and the refusal code."""
    fields: dict[str, Any] = {"error_kind": getattr(error, "kind", None) or "refused"}
    code = getattr(error, "code", None)
    if isinstance(code, str):
        fields["code"] = code.split(":", 1)[0][:80]
    s3_code = getattr(error, "s3_code", None)
    if s3_code:
        fields["s3_code"] = s3_code
    return fields


def _live_ref(publisher, scope: str, row: sqlite3.Row, profile_id: str) -> StorageRef | None:
    for ref in publisher.find(
        scope, row["sha256"], states=frozenset({"active"}), project_id=row["project_id"]
    ):
        if ref.profile_id == profile_id and ref.sha256 == row["sha256"]:
            if ref.size == row["size_bytes"]:
                return ref
    return None


def place_stage_outputs(
    state_dir: Path,
    *,
    org_id: str = LOCAL_ORG_ID,
    project_id: str | None = None,
    campaign_id: str | None = None,
    limit: int = 50,
    verify: str = "sha256",
    registry: BackendRegistry | None = None,
    dry_run: bool = False,
    cursor: str | None = None,
    skip_terminal_held: bool = False,
    require_preflight: bool | None = None,
) -> dict[str, Any]:
    """Place up to ``limit`` stage outputs (see the module docstring). Unconfigured is
    ``{"configured": False, "outcomes": []}`` with no backend opened. ``cursor`` continues
    after the last row a previous batch looked at (``next_cursor``). When a row stopped the
    batch, ``next_cursor`` is before that row and ``stopped_cursor`` is the row itself.
    ``violations_truncated`` (``True``) is present only when more than ``MAX_VIOLATIONS``
    violations exist than are listed. So are ``starved`` (the scan cap was reached with
    nothing attempted and rows left behind it: ``report_failed``), ``settled``
    (earlier uploads resolved first) and ``preflight_required`` (a dry run where a real one
    would stop).

    ``skip_terminal_held`` (the operator commands set it) leaves outputs that recorded labels
    hold for good out of the scan and reports their number as ``held_excluded``.
    ``require_preflight`` None asks for a recorded passing preflight unless the registry
    points at a stand-in, which a configuration file cannot select."""
    from .licensed_admission import LicensedAdmissionRefused
    from .storage_preflight import preflight_recorded, targets_stand_in
    from .storage_publish import StoragePublisher

    if verify not in VERIFY_LEVELS:
        raise ValueError("verify must be head or sha256")
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be 1 to {MAX_LIMIT}")
    state = Path(state_dir)
    config = registry.config if registry is not None else load_backends_config(state)
    if config is None or STAGE_OUTPUT_CLASS not in config.placement:
        return {"configured": False, "dry_run": dry_run, "next_cursor": None, "outcomes": []}
    profile_id = config.placement[STAGE_OUTPUT_CLASS]
    levels = ("sha256",) if verify == "sha256" else ("head", "sha256")
    report: dict[str, Any] = {
        "configured": True,
        "dry_run": dry_run,
        "profile_id": profile_id,
        "verify": verify,
        "stopped": None,
        "stopped_cursor": None,
        "next_cursor": None,
        "scanned": 0,
        "outcomes": [],
    }
    if _database(state) is None:
        report["counts"] = {}
        return report
    registry = registry or BackendRegistry(state, config)
    if require_preflight is None:
        require_preflight = not targets_stand_in(registry, profile_id)
    if require_preflight and not preflight_recorded(registry, profile_id):
        if not dry_run:
            report["stopped"] = {"profile_id": profile_id, "error_kind": PREFLIGHT_REQUIRED}
            report["counts"] = {}
            return report
        report[PREFLIGHT_REQUIRED] = True
    publisher = None
    if not dry_run:
        publisher = StoragePublisher(
            state, registry, admission=stage_output_admission(state, config), tenant_id=org_id
        )
    connection = _connection(state)  # autocommit reads; the publisher writes on its own
    try:
        try:
            if publisher is not None:
                settled = publisher.settle_stale_uploads(
                    profile_id=profile_id, org_id=org_id, retention_class=STAGE_OUTPUT_CLASS
                )
                if settled:
                    report["settled"] = settled
            if skip_terminal_held:
                report["held_excluded"] = _count_terminal_held(
                    connection,
                    org_id=org_id,
                    project_id=project_id,
                    campaign_id=campaign_id,
                    profile_id=profile_id,
                    levels=levels,
                )
            _place_batch(
                connection,
                publisher,
                report,
                org_id=org_id,
                project_id=project_id,
                campaign_id=campaign_id,
                profile_id=profile_id,
                levels=levels,
                verify=verify,
                limit=limit,
                cursor=cursor,
                skip_terminal_held=skip_terminal_held,
                licensed_refused=LicensedAdmissionRefused,
            )
            violations, truncated = _licensed_violations(
                connection, org_id=org_id, project_id=project_id, campaign_id=campaign_id
            )
            report["outcomes"] += violations
            if truncated:
                report["violations_truncated"] = True
        except sqlite3.OperationalError:
            # Busy or locked: stop with what was collected (no traceback, no lost report).
            report["stopped"] = {"profile_id": profile_id, "error_kind": "busy"}
    finally:
        connection.close()
    report["counts"] = _counts(report["outcomes"])
    report["held_local"] = report["counts"].get("held_local", 0)
    return report


def _place_batch(
    connection: sqlite3.Connection,
    publisher,
    report: dict[str, Any],
    *,
    org_id: str,
    project_id: str | None,
    campaign_id: str | None,
    profile_id: str,
    levels: tuple[str, ...],
    verify: str,
    limit: int,
    cursor: str | None,
    skip_terminal_held: bool,
    licensed_refused,
) -> None:
    """Scan from ``cursor`` until ``limit`` outputs were attempted (or would be, in a dry run),
    the index is exhausted, or ``SCAN_FACTOR * limit`` rows were scanned. Rows that cannot be
    placed (held, missing, corrupt) are reported but do not count against ``limit``. Bytes
    are loaded for one output at a time, right before its publish, and dropped after."""
    scan_cap = SCAN_FACTOR * limit
    attempts = 0
    previous = cursor
    licensed_by_stage: dict[tuple[str, str, str], list[str]] = {}
    while True:
        rows = _discover(
            connection,
            org_id=org_id,
            project_id=project_id,
            campaign_id=campaign_id,
            profile_id=profile_id,
            levels=levels,
            limit=min(limit, scan_cap - report["scanned"]),
            cursor=previous,
            skip_terminal_held=skip_terminal_held,
        )
        for index, row in enumerate(rows):
            report["scanned"] += 1
            key = (row["project_id"], row["campaign_id"], row["stage_key"])
            if key not in licensed_by_stage:
                licensed_by_stage[key] = classify(
                    connection,
                    org_id=org_id,
                    project_id=row["project_id"],
                    campaign_id=row["campaign_id"],
                    stage_key=row["stage_key"],
                )
            if licensed_by_stage[key]:
                report["outcomes"].append(_outcome(row, "held_local", code=LICENSED_LOCAL_ONLY))
                previous = _cursor_of(row)
                continue
            state_name, local = _local_bytes(connection, row)
            if state_name != "ok":
                report["outcomes"].append(_outcome(row, state_name))
            elif publisher is None:
                report["outcomes"].append(_outcome(row, "pending"))
            else:
                report["outcomes"].append(
                    _place_one(publisher, row, local, profile_id, verify, report, licensed_refused)
                )
            del local  # one output's bytes at a time
            if state_name == "ok":
                attempts += 1
            if report["stopped"]:
                # A transport, server or busy error: no further request this run; the next
                # batch starts again at this output. Rows already fetched are not attempted.
                report["next_cursor"] = previous
                report["stopped_cursor"] = _cursor_of(row)
                report["not_attempted"] = len(rows) - index - 1
                return
            previous = _cursor_of(row)
            if attempts >= limit:
                break
        if attempts >= limit or report["scanned"] >= scan_cap:
            report["next_cursor"] = previous if rows else None
            if not attempts:
                # Starved only when rows remain behind the scanned ones: the index may end
                # exactly at the cap, and then nothing was left unlooked at.
                if _discover(
                    connection,
                    org_id=org_id,
                    project_id=project_id,
                    campaign_id=campaign_id,
                    profile_id=profile_id,
                    levels=levels,
                    limit=1,
                    cursor=previous,
                    skip_terminal_held=skip_terminal_held,
                ):
                    report["starved"] = True
                else:
                    report["next_cursor"] = None
            return
        if len(rows) < min(limit, scan_cap):
            return  # the index is exhausted


def _licensed_violations(
    connection: sqlite3.Connection,
    *,
    org_id: str,
    project_id: str | None,
    campaign_id: str | None,
) -> tuple[list[dict[str, Any]], bool]:
    """Outputs that have a live off-box copy (``artifact_large``, any profile) but whose stage
    classifies as licensed now: labels can grow after placement (a re-run merges output
    labels; snapshot labels are revisable). Reported as ``placed_licensed_violation`` with
    the reference id; nothing is deleted (an owner decision).
    ``degraded`` references are reported too, not only ``active`` ones.

    Every placed output is examined, page by page: the cap counts violations, not placed
    rows. Returns at most ``MAX_VIOLATIONS`` of them, and whether the cap left any out."""
    query = """SELECT io.*, r.ref_id AS placed_ref_id FROM campaign_stage_io io
        JOIN campaign_stage_attempts a ON a.id = io.attempt_id
        JOIN storage_object_refs r ON r.org_id = io.org_id AND r.project_id = io.project_id
            AND r.retention_class = ? AND r.logical_name = io.sha256 AND r.sha256 = io.sha256
            AND r.state IN ('active', 'degraded')
            AND r.logical_scope = tessera_stage_scope(io.campaign_id, io.stage_key)
        WHERE io.direction='output' AND a.status='succeeded' AND io.org_id=?"""
    params: list[Any] = [STAGE_OUTPUT_CLASS, org_id]
    if project_id is not None:
        query += " AND io.project_id=?"
        params.append(project_id)
    if campaign_id is not None:
        query += " AND io.campaign_id=?"
        params.append(campaign_id)
    order = " ORDER BY io.created_at, io.id, r.ref_id LIMIT ?"
    after = " AND (io.created_at, io.id, r.ref_id) > (?, ?, ?)"
    licensed: dict[tuple[str, str, str], list[str]] = {}
    found: list[dict[str, Any]] = []
    rows = connection.execute(query + order, [*params, VIOLATION_PAGE]).fetchall()
    while rows:
        for row in rows:
            key = (row["project_id"], row["campaign_id"], row["stage_key"])
            if key not in licensed:
                licensed[key] = classify(
                    connection,
                    org_id=org_id,
                    project_id=row["project_id"],
                    campaign_id=row["campaign_id"],
                    stage_key=row["stage_key"],
                )
            if not licensed[key]:
                continue
            if len(found) >= MAX_VIOLATIONS:
                return found, True
            found.append(
                _outcome(
                    row,
                    "placed_licensed_violation",
                    ref_id=row["placed_ref_id"],
                    code=LICENSED_LOCAL_ONLY,
                )
            )
        if len(rows) < VIOLATION_PAGE:
            break
        last = (rows[-1]["created_at"], rows[-1]["id"], rows[-1]["placed_ref_id"])
        rows = connection.execute(
            query + after + order, [*params, *last, VIOLATION_PAGE]
        ).fetchall()
    return found, False


def _aged(reserved_at: str | None) -> bool:
    if reserved_at is None:
        return False
    age = (datetime.now(UTC) - _parse_utc(reserved_at)).total_seconds()
    return age >= AGED_IN_PROGRESS_SECONDS


def _place_one(
    publisher,
    row: sqlite3.Row,
    local: _LocalCopy,
    profile_id: str,
    verify: str,
    report: dict[str, Any],
    licensed_refused: type[Exception],
) -> dict[str, Any]:
    scope = stage_scope(row["campaign_id"], row["stage_key"])
    existing = _live_ref(publisher, scope, row, profile_id)
    try:
        if existing is not None:
            ref, outcome = existing, "already_placed"
        else:
            ref = publisher.publish(
                local.open(),
                sha256=row["sha256"],
                size=row["size_bytes"],
                project_id=row["project_id"],
                retention_class=STAGE_OUTPUT_CLASS,
                object_role="artifact",
                logical_scope=scope,
                logical_name=row["sha256"],
                data_class=OUTPUT_DATA_CLASS,
                licence_label=None,
                profile_id=profile_id,
                artifact_id=local.artifact_id,
                resume_after=RESUME_LEASE_SECONDS,
            )
            outcome = "placed"
    except LocalBytesCorrupt:
        return _outcome(row, "local_corrupt")
    except (StageOutputRefused, licensed_refused) as error:
        return _outcome(row, "refused", **_error_fields(error))
    except sqlite3.OperationalError:
        # Busy or locked inside the gate or the reservation: stop the run with a report.
        report["stopped"] = {"profile_id": profile_id, "error_kind": "busy"}
        return _outcome(row, "failed", error_kind="busy")
    except StorageRefError as error:
        if error.code == "storage_publish_unconfirmed":
            # The provider did not confirm size and sha256 metadata: systematic on such a
            # provider, so stop after one object (``tessera storage preflight`` catches it).
            report["stopped"] = {"profile_id": profile_id, "error_kind": "unconfirmed"}
            return _outcome(row, "failed", **_error_fields(error))
        if error.code == "storage_publish_in_progress":
            aged = _aged(getattr(error, "reserved_at", None))
            return _outcome(row, "in_progress_aged" if aged else "in_progress", code=error.code)
        if error.code in ("licence_gate_required",):
            return _outcome(row, "refused", **_error_fields(error))
        return _outcome(row, "failed", **_error_fields(error))
    except ProjectArtifactStorageError as error:
        if getattr(error, "retryable", False):
            report["stopped"] = {"profile_id": profile_id, "error_kind": error.kind}
        return _outcome(row, "failed", **_error_fields(error))
    if verify == "sha256" and ref.verify_level != "sha256":
        try:
            publisher.read_to(ref, _NullSink())
        except ProjectArtifactStorageError as error:
            if getattr(error, "kind", None) == "integrity":
                return _outcome(row, "readback_failed", ref_id=ref.ref_id, **_error_fields(error))
            if getattr(error, "retryable", False):
                report["stopped"] = {"profile_id": profile_id, "error_kind": error.kind}
            return _outcome(row, "failed", ref_id=ref.ref_id, **_error_fields(error))
        except StorageRefError as error:
            return _outcome(row, "failed", ref_id=ref.ref_id, **_error_fields(error))
        outcome = "verified"
    return _outcome(row, outcome, ref_id=ref.ref_id)


def _counts(outcomes: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in outcomes:
        counts[item["outcome"]] = counts.get(item["outcome"], 0) + 1
    return dict(sorted(counts.items()))


def outcomes_failed(report: dict[str, Any]) -> bool:
    """A failing outcome is in the report (whether or not the batch stopped or starved)."""
    return any(item["outcome"] in FAILING_OUTCOMES for item in report.get("outcomes", []))


def report_failed(report: dict[str, Any]) -> bool:
    """The batch needs attention: a failing outcome, a stop, or a scan that starved."""
    return bool(outcomes_failed(report) or report.get("stopped") or report.get("starved"))


# -- read back by digest and status ------------------------------------------------------------


def fetch_stage_output(
    state_dir: Path,
    *,
    org_id: str,
    project_id: str,
    sha256: str,
    sink: BinaryIO,
    registry: BackendRegistry | None = None,
) -> dict[str, Any]:
    """Stream the placed copy of a stage output into ``sink`` by its digest, hashed: fails
    closed on a mismatch (the reference becomes ``degraded``; the caller discards ``sink``).
    The organization and project are part of the query. Only an ``active`` reference is read
    (a tombstoned or delete-pending one is being removed), and an output whose stage is
    licensed now is refused (``stage_output_licensed_local_only``)."""
    from .storage_publish import StoragePublisher

    if _database(Path(state_dir)) is None:
        raise StorageRefError("stage_output_not_placed", "no placed copy has this digest")
    connection = _connection(Path(state_dir))
    try:
        row = connection.execute(
            """SELECT * FROM storage_object_refs WHERE org_id=? AND project_id=?
            AND retention_class=? AND logical_scope LIKE ? AND logical_name=? AND sha256=?
            AND state='active'
            ORDER BY (verify_level = 'sha256') DESC, created_at, ref_id LIMIT 1""",
            (org_id, project_id, STAGE_OUTPUT_CLASS, SCOPE_PREFIX + "%", sha256, sha256),
        ).fetchone()
        if row is not None:
            owners = _scope_owners(connection, org_id, project_id, row["logical_scope"], sha256)
            if not owners or any(
                classify(
                    connection,
                    org_id=org_id,
                    project_id=project_id,
                    campaign_id=campaign,
                    stage_key=stage,
                )
                for campaign, stage in owners
            ):
                raise StageOutputRefused(LICENSED_LOCAL_ONLY, "licensed stage outputs stay local")
    finally:
        connection.close()
    if row is None:
        raise StorageRefError("stage_output_not_placed", "no placed copy has this digest")
    ref = StorageRef.from_row(row)
    registry = registry or BackendRegistry(Path(state_dir))
    publisher = StoragePublisher(Path(state_dir), registry, tenant_id=org_id)
    size = publisher.read_to(ref, sink)
    return {"ref_id": ref.ref_id, "sha256": ref.sha256, "size": size, "verify_level": "sha256"}


def stage_output_status(
    state_dir: Path,
    *,
    org_id: str = LOCAL_ORG_ID,
    project_id: str | None = None,
    campaign_id: str | None = None,
    limit: int = MAX_LIMIT,
    cursor: str | None = None,
) -> dict[str, Any]:
    """Read-only status of each recorded output of a succeeded attempt: ``local_only``,
    ``held_local_licensed``, ``placed`` (active, HEAD-confirmed), ``verified`` (hashed read)
    ``degraded`` or ``placed_licensed_violation`` (an off-box copy exists but the stage is
    licensed now). Opens no backend and reads no secret; on a fresh state directory (no
    database) it reports nothing and creates nothing.

    One page holds at most ``limit`` outputs, oldest first. When more follow, ``truncated`` is
    True and ``next_cursor`` (absent on the last page) is the ``cursor`` of the next page."""
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be 1 to {MAX_LIMIT}")
    if cursor is not None and not CURSOR.match(cursor):
        raise ValueError("cursor is not a next_cursor value")
    if _database(Path(state_dir)) is None:
        return {"outputs": [], "truncated": False}
    connection = _connection(Path(state_dir))
    try:
        rows = _discover(
            connection,
            org_id=org_id,
            project_id=project_id,
            campaign_id=campaign_id,
            profile_id=None,
            levels=(),
            limit=limit + 1,  # one more row tells whether another page follows
            cursor=cursor,
        )
        more, rows = len(rows) > limit, rows[:limit]
        licensed: dict[tuple[str, str, str], list[str]] = {}
        outputs = []
        for row in rows:
            key = (row["project_id"], row["campaign_id"], row["stage_key"])
            if key not in licensed:
                licensed[key] = classify(
                    connection,
                    org_id=org_id,
                    project_id=row["project_id"],
                    campaign_id=row["campaign_id"],
                    stage_key=row["stage_key"],
                )
            refs = connection.execute(
                """SELECT ref_id, state, verify_level FROM storage_object_refs
                WHERE org_id=? AND project_id=? AND logical_scope=? AND logical_name=?
                AND sha256=? AND size=? AND state IN ('active', 'degraded')
                ORDER BY created_at, ref_id""",
                (
                    org_id,
                    row["project_id"],
                    stage_scope(row["campaign_id"], row["stage_key"]),
                    row["sha256"],
                    row["sha256"],
                    row["size_bytes"],
                ),
            ).fetchall()
            status, ref_id = _status(refs, bool(licensed[key]))
            outputs.append(
                {
                    "campaign_id": row["campaign_id"],
                    "name": row["name"],
                    "ref_id": ref_id,
                    "sha256": row["sha256"],
                    "size": row["size_bytes"],
                    "stage_key": row["stage_key"],
                    "status": status,
                }
            )
    finally:
        connection.close()
    page: dict[str, Any] = {"outputs": outputs, "truncated": more}
    if more:
        page["next_cursor"] = _cursor_of(rows[-1])
    return page


def _status(refs: list[sqlite3.Row], licensed: bool) -> tuple[str, str | None]:
    if licensed:
        # Licensed now: an off-box copy is a violation, never "verified" or "placed".
        for ref in refs:
            return "placed_licensed_violation", ref["ref_id"]
        return "held_local_licensed", None
    for wanted in ("sha256", "head"):
        for ref in refs:
            if ref["state"] == "active" and ref["verify_level"] == wanted:
                return ("verified" if wanted == "sha256" else "placed"), ref["ref_id"]
    for ref in refs:
        if ref["state"] == "degraded":
            return "degraded", ref["ref_id"]
    return ("held_local_licensed" if licensed else "local_only"), None


__all__ = [
    "AGED_IN_PROGRESS_SECONDS",
    "FAILING_OUTCOMES",
    "LICENSED_LOCAL_ONLY",
    "OUTCOMES",
    "PREFLIGHT_REQUIRED",
    "RESUME_LEASE_SECONDS",
    "STATUSES",
    "StageOutputRefused",
    "classify",
    "fetch_stage_output",
    "outcomes_failed",
    "place_stage_outputs",
    "report_failed",
    "stage_output_admission",
    "stage_output_status",
    "stage_scope",
]
