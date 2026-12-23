"""Platform storage references: large objects held on a backend, recorded by reference.

Platform storage ADR draft: ``docs/decisions/0245-platform-storage.md``. A *reference row*
(``storage_object_refs``) names one object on a storage backend by ``backend_kind``,
``profile_id``, opaque namespaces and key, ``sha256`` and ``size``. The bytes never enter
SQLite, and a backup records the rows (they are inside the copied snapshot) plus one
aggregate digest per backend kind instead of copying the bytes (``remote_ref_aggregates``).

Rules:

* Keys are platform-derived and opaque: hashed tenant and project namespaces plus
  ``sha256("artifact:" + ref_id)``. No connector id, licence or file name reaches a key.
* Backup, restore and the prune gate do no network I/O. Remote checks are
  ``verify_remote_references`` (``tessera storage verify-refs``) and the scrub job.
* A restore marks every reference ``held`` and ``unverified``; serving one needs a hashed
  read first. ``require_references_restorable`` fails closed listing what is missing.
* Errors carry the backend kind, profile id and opaque key only: never a URL, endpoint,
  bucket credential or provider error text.

The schema is one additive migration (schema 100; it follows the research-module schema 99).
It does not rebuild any existing CHECK: the existing ``project_artifact_placements`` table and
its behaviour are unchanged.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from .project_artifacts import ProjectArtifactStorageError
from .store import StoreError, utc_now

REF_ID = re.compile(r"^sref_[0-9a-f]{32}$")
_SAFE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")

#: Backend kinds a reference row may name. Unknown kinds fail backup closed.
REMOTE_BACKEND_KINDS = frozenset({"s3-compatible-v1"})
#: Object roles (what the bytes are), kept in SQLite only, never in a key.
OBJECT_ROLES = frozenset(
    {"artifact", "raw", "log_segment", "journal_segment", "cut_file", "manifest"}
)
#: One retention-class enum for references (the single source of truth for this table).
RETENTION_CLASSES: Mapping[str, dict[str, bool]] = {
    # never age-selected; deletable only by an explicit human tombstone
    "dated_record": {"age_selectable": False, "licence_deletion_obligation": False},
    # as dated_record, plus deletion on licence termination within the vendor's deadline
    "dated_licensed": {"age_selectable": False, "licence_deletion_obligation": True},
    # re-materializable; deletable once unreferenced; never age-selected
    "dated_cut": {"age_selectable": False, "licence_deletion_obligation": False},
    # a large lease output referenced instead of copied into artifacts.content
    "artifact_large": {"age_selectable": False, "licence_deletion_obligation": False},
}
REF_STATES = (
    # Reservation committed before any network I/O; delete refuses it. With an ``aborted``
    # upload record: the publish failed but its object may still exist (UNCONFIRMED_ABORTS_FROM)
    "publishing",
    "active",
    "aborted",  # publication failed and nothing is left on the backend
    "tombstoned",
    "delete_intent",
    "delete_deferred",  # the backend refused a delete because of a lock (not an incident)
    "degraded",
    "deleted",
)
#: States backup accepts (every state above; an unknown state fails closed).
BACKUP_REF_STATES = frozenset(REF_STATES)
#: States whose object must exist on the backend.
LIVE_REF_STATES = frozenset({"active", "tombstoned", "delete_intent", "delete_deferred"})
#: ``FROM .. WHERE`` for unconfirmed aborts (``storage_publish``): ``r`` the reference, ``u``
#: its upload record.
UNCONFIRMED_ABORTS_FROM = (
    "FROM storage_object_refs r JOIN storage_uploads u ON u.ref_id = r.ref_id "
    "WHERE r.state = 'publishing' AND u.state = 'aborted'"
)
LOCK_MODES = ("none", "governance", "compliance")
DATA_CLASSES = ("public", "private_derived", "licensed")
VERIFY_LEVELS = ("unverified", "head", "sha256")
#: A guard against corrupt metadata only; refs never count against the copy caps.
MAX_REMOTE_REFS = 10_000_000


def _check(values: Iterable[str]) -> str:
    return ", ".join(f"'{value}'" for value in values)


STORAGE_OBJECT_REFS_SQL = f"""CREATE TABLE IF NOT EXISTS storage_object_refs (
    ref_id TEXT PRIMARY KEY CHECK (ref_id GLOB 'sref_*' AND length(ref_id) = 37),
    org_id TEXT NOT NULL DEFAULT 'org_local' CHECK (length(org_id) BETWEEN 1 AND 200),
    project_id TEXT NOT NULL CHECK (length(project_id) BETWEEN 1 AND 200),
    artifact_id TEXT REFERENCES artifacts(id),
    backend_kind TEXT NOT NULL CHECK (length(backend_kind) BETWEEN 1 AND 64),
    profile_id TEXT NOT NULL CHECK (length(profile_id) BETWEEN 1 AND 128),
    tenant_namespace TEXT NOT NULL CHECK (length(tenant_namespace) = 64),
    project_namespace TEXT NOT NULL CHECK (length(project_namespace) = 64),
    object_key TEXT NOT NULL CHECK (length(object_key) = 64),
    object_role TEXT NOT NULL CHECK (object_role IN ({_check(sorted(OBJECT_ROLES))})),
    logical_scope TEXT NOT NULL CHECK (length(logical_scope) BETWEEN 1 AND 300),
    logical_name TEXT NOT NULL CHECK (length(logical_name) BETWEEN 1 AND 300),
    segment_offset INTEGER CHECK (segment_offset IS NULL OR segment_offset >= 0),
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
    size INTEGER NOT NULL CHECK (size >= 0),
    retention_class TEXT NOT NULL CHECK (retention_class IN ({_check(RETENTION_CLASSES)})),
    state TEXT NOT NULL CHECK (state IN ({_check(REF_STATES)})),
    held INTEGER NOT NULL DEFAULT 0 CHECK (held IN (0, 1)),
    verify_level TEXT NOT NULL CHECK (verify_level IN ({_check(VERIFY_LEVELS)})),
    verified_at TEXT,
    lock_mode TEXT NOT NULL CHECK (lock_mode IN ({_check(LOCK_MODES)})),
    retain_until TEXT,
    data_class TEXT NOT NULL CHECK (data_class IN ({_check(DATA_CLASSES)})),
    licence_label TEXT CHECK (licence_label IS NULL OR length(licence_label) BETWEEN 1 AND 128),
    licence_policy_digest TEXT CHECK (
        licence_policy_digest IS NULL OR (length(licence_policy_digest) = 64
        AND licence_policy_digest NOT GLOB '*[^0-9a-f]*')),
    placement_digest TEXT NOT NULL CHECK (length(placement_digest) = 64),
    created_at TEXT NOT NULL,
    published_at TEXT,
    UNIQUE (backend_kind, profile_id, object_key),
    CHECK (retention_class != 'dated_licensed' OR (data_class = 'licensed'
        AND licence_label IS NOT NULL AND licence_policy_digest IS NOT NULL
        AND lock_mode != 'compliance'))
)"""


#: A backend-targeted upload record. It holds no bytes: part digests and state only.
#: ``expired``: an uncertain (stale) open upload that was settled by aborting it.
UPLOAD_STATES = ("open", "completed", "aborted", "expired")
STORAGE_UPLOADS_SQL = f"""CREATE TABLE IF NOT EXISTS storage_uploads (
    upload_id TEXT PRIMARY KEY CHECK (upload_id GLOB 'supl_*' AND length(upload_id) = 37),
    ref_id TEXT NOT NULL UNIQUE REFERENCES storage_object_refs(ref_id),
    org_id TEXT NOT NULL DEFAULT 'org_local' CHECK (length(org_id) BETWEEN 1 AND 200),
    project_id TEXT NOT NULL CHECK (length(project_id) BETWEEN 1 AND 200),
    backend_kind TEXT NOT NULL CHECK (length(backend_kind) BETWEEN 1 AND 64),
    profile_id TEXT NOT NULL CHECK (length(profile_id) BETWEEN 1 AND 128),
    multipart_upload_id TEXT CHECK (
        multipart_upload_id IS NULL OR length(multipart_upload_id) BETWEEN 1 AND 1024),
    part_size INTEGER NOT NULL CHECK (part_size >= 1),
    parts_json TEXT NOT NULL CHECK (length(parts_json) <= 1048576),
    declared_sha256 TEXT NOT NULL CHECK (
        length(declared_sha256) = 64 AND declared_sha256 NOT GLOB '*[^0-9a-f]*'),
    declared_size INTEGER NOT NULL CHECK (declared_size >= 0),
    state TEXT NOT NULL CHECK (state IN ({_check(UPLOAD_STATES)})),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)"""

#: Owner-approved licence policies for ``dated_licensed`` placements.
#: ``revoked``: the owner withdrew an approved policy; licensed placements stop at once.
LICENCE_POLICY_STATES = (
    "proposed",
    "approved",
    "rejected",
    "withdrawn",
    "superseded",
    "revoked",
)
LICENCE_POLICIES_SQL = f"""CREATE TABLE IF NOT EXISTS storage_licence_policies (
    policy_id TEXT PRIMARY KEY CHECK (policy_id GLOB 'lpol_*' AND length(policy_id) = 37),
    licence_label TEXT NOT NULL CHECK (length(licence_label) BETWEEN 1 AND 128),
    version INTEGER NOT NULL CHECK (version >= 1),
    policy_json TEXT NOT NULL CHECK (length(policy_json) <= 65536),
    policy_digest TEXT NOT NULL CHECK (
        length(policy_digest) = 64 AND policy_digest NOT GLOB '*[^0-9a-f]*'),
    status TEXT NOT NULL CHECK (status IN ({_check(LICENCE_POLICY_STATES)})),
    org_id TEXT NOT NULL CHECK (length(org_id) BETWEEN 1 AND 200),
    -- NULL: the policy covers every project of the organization (a licence is an org contract)
    project_id TEXT CHECK (project_id IS NULL OR length(project_id) BETWEEN 1 AND 200),
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL REFERENCES principals(id),
    created_credential_id TEXT,
    decided_at TEXT,
    decided_by TEXT REFERENCES principals(id),
    approval_class TEXT,
    rationale TEXT CHECK (rationale IS NULL OR length(rationale) <= 500),
    revoked_at TEXT,
    revoked_by TEXT REFERENCES principals(id),
    UNIQUE (org_id, licence_label, version)
)"""


def create_platform_storage_schema(connection: sqlite3.Connection) -> None:
    """Idempotent and additive (schema 100, renumbered at merge from 95): references, upload
    records and licence policies. No existing table or CHECK is rebuilt."""
    connection.execute(STORAGE_OBJECT_REFS_SQL)
    connection.execute(
        "CREATE INDEX IF NOT EXISTS storage_object_refs_by_scope "
        "ON storage_object_refs(org_id, project_id, logical_scope, logical_name, state)"
    )
    connection.execute(
        "CREATE INDEX IF NOT EXISTS storage_object_refs_by_licence "
        "ON storage_object_refs(org_id, licence_label, sha256) WHERE licence_label IS NOT NULL"
    )
    connection.execute(STORAGE_UPLOADS_SQL)
    connection.execute(LICENCE_POLICIES_SQL)
    connection.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS storage_licence_policies_one_approved "
        "ON storage_licence_policies(org_id, licence_label) WHERE status = 'approved'"
    )


def namespaces(tenant_id: str, project_id: str) -> tuple[str, str]:
    return (
        hashlib.sha256(("tenant:" + tenant_id).encode()).hexdigest(),
        hashlib.sha256(("project:" + project_id).encode()).hexdigest(),
    )


def opaque_key(ref_id: str) -> str:
    if not REF_ID.match(ref_id):
        raise StoreError("Storage reference id is invalid.")
    return hashlib.sha256(("artifact:" + ref_id).encode()).hexdigest()


def new_ref_id() -> str:
    return "sref_" + uuid.uuid4().hex


@dataclass(frozen=True)
class StorageRef:
    """One reference row, as backup, verify and the read path see it."""

    ref_id: str
    project_id: str
    backend_kind: str
    profile_id: str
    tenant_namespace: str
    project_namespace: str
    object_key: str
    sha256: str
    size: int
    state: str = "active"
    retention_class: str = "dated_record"
    lock_mode: str = "none"
    retain_until: str | None = None
    artifact_id: str | None = None
    object_role: str = "artifact"
    logical_scope: str = "-"
    logical_name: str = "-"
    segment_offset: int | None = None
    verify_level: str = "unverified"
    held: int = 0
    data_class: str = "private_derived"
    licence_label: str | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> StorageRef:
        names = cls.__dataclass_fields__
        return cls(**{name: row[name] for name in names if name in row.keys()})

    def tuple_for_digest(self) -> list[Any]:
        """The tuple ``refs_sha256`` covers (design §8.1)."""
        return [
            self.ref_id,
            self.artifact_id,
            self.backend_kind,
            self.profile_id,
            self.tenant_namespace,
            self.project_namespace,
            self.object_key,
            self.sha256,
            self.size,
            self.retention_class,
            self.state,
            self.lock_mode,
            self.retain_until,
        ]


class StorageRefError(StoreError):
    """A reference failed a check. Fixed text: kind, profile id and opaque key only."""

    def __init__(self, code: str, text: str):
        super().__init__(f"{code}: {text}")
        self.code = code


def _table_exists(connection: sqlite3.Connection) -> bool:
    return (
        connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='storage_object_refs'"
        ).fetchone()
        is not None
    )


def remote_ref_aggregates(connection: sqlite3.Connection, deadline=None) -> dict[str, Any]:
    """One aggregate per backend kind: ``count``, ``total_size`` and ``refs_sha256`` over the
    sorted reference tuples. Reads SQLite only (no network). Fails closed on an unknown kind,
    an unknown state or malformed identity. Empty when the table is absent or empty."""
    if not _table_exists(connection):
        return {}
    digests: dict[str, Any] = {}
    counts: dict[str, int] = {}
    sizes: dict[str, int] = {}
    cursor = connection.execute(
        """SELECT ref_id, artifact_id, backend_kind, profile_id, tenant_namespace,
        project_namespace, object_key, sha256, size, retention_class, state, lock_mode,
        retain_until FROM storage_object_refs ORDER BY backend_kind, ref_id"""
    )
    total = 0
    for row in cursor:
        total += 1
        if total > MAX_REMOTE_REFS:
            raise StoreError("Backup storage reference count exceeds its metadata ceiling.")
        if deadline is not None and total % 4096 == 0:
            deadline()
        (
            ref_id,
            _artifact,
            kind,
            profile,
            tenant,
            project,
            key,
            sha,
            size,
            cls,
            state,
            lock,
            _retain,
        ) = row
        if (
            kind not in REMOTE_BACKEND_KINDS
            or state not in BACKUP_REF_STATES
            or cls not in RETENTION_CLASSES
            or lock not in LOCK_MODES
            or not isinstance(ref_id, str)
            or not REF_ID.match(ref_id)
            or not isinstance(profile, str)
            or not _SAFE.match(profile)
            or not all(isinstance(v, str) and _HEX64.match(v) for v in (tenant, project, key, sha))
            or key != opaque_key(ref_id)
            or type(size) is not int
            or size < 0
        ):
            raise StoreError("Backup storage reference metadata is unsupported.")
        digest = digests.get(kind)
        if digest is None:
            digest = digests[kind] = hashlib.sha256()
        digest.update(json.dumps(list(row), separators=(",", ":")).encode() + b"\n")
        counts[kind] = counts.get(kind, 0) + 1
        sizes[kind] = sizes.get(kind, 0) + size
    return {
        kind: {
            "count": counts[kind],
            "refs_sha256": digests[kind].hexdigest(),
            "total_size": sizes[kind],
        }
        for kind in sorted(digests)
    }


def validate_aggregate_declaration(declared: Any) -> bool:
    """Shape check for a manifest's ``remote_refs`` (before the snapshot is read)."""
    if not isinstance(declared, dict) or not declared or len(declared) > len(REMOTE_BACKEND_KINDS):
        return False
    for kind, entry in declared.items():
        if (
            kind not in REMOTE_BACKEND_KINDS
            or not isinstance(entry, dict)
            or set(entry) != {"count", "refs_sha256", "total_size"}
            or type(entry["count"]) is not int
            or not 1 <= entry["count"] <= MAX_REMOTE_REFS
            or type(entry["total_size"]) is not int
            or entry["total_size"] < 0
            or not isinstance(entry["refs_sha256"], str)
            or not _HEX64.match(entry["refs_sha256"])
        ):
            return False
    return True


def hold_references_after_restore(connection: sqlite3.Connection) -> None:
    """Restore: every reference becomes held and unverified (no network I/O)."""
    if _table_exists(connection):
        connection.execute(
            "UPDATE storage_object_refs SET held=1, verify_level='unverified', verified_at=NULL"
        )


# -- remote verification (never inside backup, restore or the prune gate) --------------------


@dataclass(frozen=True)
class ObjectHead:
    """What a cheap metadata check proves: existence, size and lock state, never content."""

    size: int
    sha256: str | None = None
    lock_mode: str | None = None
    retain_until: str | None = None


class ReferenceBackend(Protocol):
    """What verify needs from a backend for one profile (the S3 backend implements it)."""

    kind: str

    def head_ref(self, ref: StorageRef) -> ObjectHead | None: ...

    def verify_ref(self, ref: StorageRef) -> bool: ...


class ReferenceBackends(Protocol):
    def for_ref(self, ref: StorageRef) -> ReferenceBackend: ...


@dataclass
class VerifyReport:
    level: str
    checked: int = 0
    verified: int = 0
    findings: list[dict[str, Any]] = field(default_factory=list)
    passed: list[str] = field(default_factory=list)  # ref ids that reached ``level``
    released: int = 0  # held references released (``release_held``)

    @property
    def ok(self) -> bool:
        return not self.findings

    def to_json(self) -> dict[str, Any]:
        return {
            "checked": self.checked,
            "findings": list(self.findings),
            "level": self.level,
            "ok": self.ok,
            "released": self.released,
            "verified": self.verified,
        }


#: Added to a ``head`` pass's update: leave a reference a hashed read already verified alone.
_NOT_HASHED = " AND verify_level != 'sha256'"
_LOCK_STRENGTH = {"none": 0, "governance": 1, "compliance": 2}


def _finding(ref: StorageRef, finding: str, level: str) -> dict[str, Any]:
    return {
        "backend_kind": ref.backend_kind,
        "finding": finding,
        "level": level,
        "object_key": ref.object_key,
        "profile_id": ref.profile_id,
        "ref_id": ref.ref_id,
    }


def live_references(connection: sqlite3.Connection) -> list[StorageRef]:
    if not _table_exists(connection):
        return []
    cursor = connection.cursor()
    cursor.row_factory = sqlite3.Row  # per cursor: never change the caller's connection
    rows = cursor.execute(
        f"SELECT * FROM storage_object_refs WHERE state IN ({_check(sorted(LIVE_REF_STATES))}) "
        "ORDER BY ref_id"
    ).fetchall()
    return [StorageRef.from_row(row) for row in rows]


def check_reference(
    ref: StorageRef, backends: ReferenceBackends, level: str
) -> dict[str, Any] | None:
    """One reference against its backend (network only, no database): the finding, or None
    when the checks of ``level`` passed."""
    return _check_with_digest(ref, backends, level)[0]


def _check_with_digest(
    ref: StorageRef, backends: ReferenceBackends, level: str
) -> tuple[dict[str, Any] | None, bool]:
    """``check_reference`` as ``(finding, confirmed)``. ``confirmed`` says the HEAD returned
    a sha256 and it is the reference's (a HEAD without one proves only existence, size and
    lock)."""
    try:
        backend = backends.for_ref(ref)
        head = backend.head_ref(ref)
    except (StoreError, ProjectArtifactStorageError):
        return _finding(ref, "unavailable", "head"), False
    if head is None:
        return _finding(ref, "missing", "head"), False
    if head.size != ref.size:
        return _finding(ref, "size_mismatch", "head"), False
    if head.sha256 is not None and head.sha256 != ref.sha256:
        return _finding(ref, "sha256_mismatch", "head"), False
    held = _LOCK_STRENGTH.get(head.lock_mode or "none", 0)
    if ref.lock_mode != "none" and held < _LOCK_STRENGTH[ref.lock_mode]:
        return _finding(ref, "lock_downgrade", "head"), False
    if level == "sha256":
        try:
            good = backend.verify_ref(ref)
        except (StoreError, ProjectArtifactStorageError):
            return _finding(ref, "unavailable", "sha256"), False
        if not good:
            return _finding(ref, "sha256_mismatch", "sha256"), False
    return None, head.sha256 is not None


def verify_remote_references(
    connection: sqlite3.Connection,
    backends: ReferenceBackends,
    *,
    level: str = "sha256",
    refs: Iterable[StorageRef] | None = None,
    release_held: bool = False,
) -> VerifyReport:
    """Check every live reference: ``head`` (existence, size, lock) or ``sha256`` (a full
    hashed read; also does the head checks). Records the level reached on success in one
    short transaction after all network I/O. Never raises for a finding; see the report.

    A ``head`` pass keeps a reference already at ``sha256`` at that level, with the time of
    its hashed read, only when the HEAD returned the matching sha256 (``verified_at`` always
    dates the check its level names). A HEAD that returns no sha256 cannot vouch for the
    content, so the level becomes ``head``. Any other reference that passes becomes ``head``;
    a sha256 that does not match is a finding, and a finding changes no row.

    ``release_held`` (only with ``sha256``, and only when **every** checked reference passed)
    clears ``held`` on the references this run verified: the post-restore gate. A partial
    pass releases nothing, so ``require_references_restorable`` still lists what failed."""
    if level not in ("head", "sha256"):
        raise ValueError("level must be head or sha256")
    if release_held and level != "sha256":
        raise ValueError("release_held needs a sha256 verify")
    report = VerifyReport(level)
    passed: list[str] = []
    keep_sha256: set[str] = set()
    for ref in refs if refs is not None else live_references(connection):
        report.checked += 1
        finding, content_confirmed = _check_with_digest(ref, backends, level)
        if finding is not None:
            report.findings.append(finding)
            continue
        report.verified += 1
        passed.append(ref.ref_id)
        if level == "head" and content_confirmed:
            keep_sha256.add(ref.ref_id)
    report.passed = passed
    release = release_held and report.ok
    if passed:
        now = utc_now()
        owned = not connection.in_transaction  # inside a caller's transaction: theirs commits
        if owned:
            connection.execute("BEGIN IMMEDIATE")
        try:
            held = ", held=0" if release else ""
            for ids, guard in (
                ([ref_id for ref_id in passed if ref_id not in keep_sha256], ""),
                ([ref_id for ref_id in passed if ref_id in keep_sha256], _NOT_HASHED),
            ):
                for start in range(0, len(ids), 500):
                    chunk = ids[start : start + 500]
                    marks = ",".join("?" for _ in chunk)
                    cursor = connection.execute(
                        f"UPDATE storage_object_refs SET verify_level=?, verified_at=?{held} "
                        f"WHERE ref_id IN ({marks}){guard}",
                        (level, now, *chunk),
                    )
                    if release:
                        report.released += cursor.rowcount
            if owned:
                connection.execute("COMMIT")
        except BaseException:
            if owned and connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
    return report


def require_references_restorable(report: VerifyReport) -> None:
    """Fail closed after a restore when any reference is missing or does not match. The
    message lists the opaque reference ids (at most 50, then a count)."""
    if report.ok:
        return
    listed = [f"{item['ref_id']} ({item['finding']})" for item in report.findings[:50]]
    more = len(report.findings) - len(listed)
    suffix = f" and {more} more" if more > 0 else ""
    raise StorageRefError(
        "storage_refs_unrestorable",
        f"{len(report.findings)} referenced object(s) are missing or do not match: "
        + ", ".join(listed)
        + suffix,
    )
