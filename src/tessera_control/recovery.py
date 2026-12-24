"""Online backup and held history-recovery primitives for consistent local control-plane backups."""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import secrets
import sqlite3
import stat
import time
import uuid
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Any

from . import control_stall, db_compact_recovery
from .backup_staging import staged_backup
from .migrations import LATEST_SCHEMA_VERSION
from .storage_refs import (
    hold_references_after_restore,
    remote_ref_aggregates,
    validate_aggregate_declaration,
)
from .storage_retention_pacing import paced_chunks
from .store import (
    DATABASE_NAME,
    OWNER_HEADER_NAME,
    StoreError,
    _connect,
    _token_hash,
    require_sqlite_runtime,
    utc_now,
)

BACKUP_MANIFEST = "manifest.json"
BACKUP_DATABASE = "snapshot.sqlite3"
RESTORE_MARKER = ".restore-complete"
BACKUP_OBJECTS_DIRECTORY = "objects"
# Default size bound for one backup (database snapshot plus project objects). An operator
# may raise it per command (``tessera backup|restore --max-backup-bytes``) up to the
# configurable maximum; it is never raised silently. The time bound scales with it.
MAX_BACKUP_BYTES = 1 << 30
MAX_CONFIGURABLE_BACKUP_BYTES = 64 << 30
MAX_BACKUP_SECONDS = 30
_BYTE_LIMIT: ContextVar[int] = ContextVar("recovery_byte_limit", default=MAX_BACKUP_BYTES)
# A manifest entry is at most ~590 bytes of compact JSON (a 200-character artifact id, four
# 64-hex fields, a size and an availability) and a legacy id at most ~203, so the worst case
# for both lists at the object cap is 4096 * (590 + 203) ~= 3.25 MB, under the 4 MiB
# manifest bound (ADR 0265). Raise them together, never one without the other.
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_BACKUP_OBJECTS = 4096
MAX_PROJECT_OBJECT_BYTES = 16 * 1024 * 1024
LEGACY_BACKUP_FORMAT_VERSION = 1
BACKUP_FORMAT_VERSION = 2
# A bundle whose snapshot holds storage reference rows records them by
# reference: one aggregate per backend kind (count, total size, refs_sha256), never the
# bytes and never per-object entries. Bundles without references keep format 1 or 2.
BACKUP_REFS_FORMAT_VERSION = 3
_OBJECT_FORMATS = frozenset({BACKUP_FORMAT_VERSION, BACKUP_REFS_FORMAT_VERSION})
_LOG = logging.getLogger(__name__)


def backup_byte_limit(value: int | None) -> int:
    """Validate an operator's backup size bound; None keeps the 1 GiB default."""
    if value is None:
        return MAX_BACKUP_BYTES
    if type(value) is not int or not MAX_BACKUP_BYTES <= value <= MAX_CONFIGURABLE_BACKUP_BYTES:
        raise StoreError(
            f"--max-backup-bytes must be between {MAX_BACKUP_BYTES} and "
            f"{MAX_CONFIGURABLE_BACKUP_BYTES}."
        )
    return value


def _limit() -> int:
    return _BYTE_LIMIT.get()


def _seconds() -> int:
    """The recovery deadline: 30 seconds per started GiB of the operator's size bound."""
    return MAX_BACKUP_SECONDS * -(-_limit() // MAX_BACKUP_BYTES)


def _size_error(message: str = "Backup exceeds its size limit") -> StoreError:
    return StoreError(
        f"{message} of {_limit()} bytes; an operator can raise it with --max-backup-bytes."
    )


def create_recovery_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS control_recovery (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        state TEXT NOT NULL CHECK (state IN ('active', 'held_restore')),
        incarnation TEXT NOT NULL,
        restore_id TEXT,
        source_backup_digest TEXT,
        event_watermark INTEGER,
        restored_at TEXT
        )"""
    )
    connection.execute(
        """INSERT OR IGNORE INTO control_recovery
        (singleton, state, incarnation, restore_id, source_backup_digest,
         event_watermark, restored_at)
        VALUES (1, 'active', ?, NULL, NULL, NULL, NULL)""",
        (uuid.uuid4().hex,),
    )


def _require_regular(path: Path, limit: int) -> None:
    """``_open_regular``'s checks without a descriptor, for a live SQLite database.

    Never ``open()`` a database that this process may have open in SQLite: SQLite's locks
    are POSIX ``fcntl`` locks owned by the process, and closing *any* descriptor of the file
    cancels every one of them, so another process can then commit under this process's
    read and write transactions (ADR 0314). ``lstat`` reports a symlink as a symlink, so the
    ``O_NOFOLLOW`` refusal still holds, and a missing file still raises ``OSError``."""
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise StoreError("Recovery input must be a bounded regular file with one link.")
    if info.st_size > limit:
        raise _size_error("Recovery input exceeds the backup size limit")


@contextmanager
def _open_regular(path: Path, limit: int):
    """Open a bounded, single-link regular file read-only (manifests, objects, finished
    snapshots). Not for a database this process may have open: use ``_require_regular``."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    descriptor = os.open(path, flags)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise StoreError("Recovery input must be a bounded regular file with one link.")
        if info.st_size > limit:
            raise _size_error("Recovery input exceeds the backup size limit")
        with os.fdopen(descriptor, "rb", closefd=False) as file:
            yield file
    finally:
        os.close(descriptor)


def _sha256(path: Path, start: float) -> str:
    digest = hashlib.sha256()
    size = 0
    with _open_regular(path, _limit()) as file:
        for chunk in paced_chunks(file):
            _deadline(start)
            size += len(chunk)
            if size > _limit():
                raise _size_error()
            digest.update(chunk)
    return digest.hexdigest()


def _deadline(start: float) -> None:
    if time.monotonic() - start > _seconds():
        raise StoreError("Recovery operation exceeded its time limit.")


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _safe_directory(path: Path, message: str) -> None:
    try:
        info = path.lstat()
    except OSError as error:
        raise StoreError(message) from error
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise StoreError(message)


def _safe_component(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _private_mkdir(path: Path) -> None:
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    _safe_directory(path, "Recovery artifact directory is unsafe.")
    os.chmod(path, 0o700)


def _copy_regular(source: Path, destination: Path, size: int, start: float) -> str:
    """Copy one declared object without following links or accepting replacement bytes."""
    digest = hashlib.sha256()
    copied = 0
    with _open_regular(source, min(size, MAX_PROJECT_OBJECT_BYTES)) as input_file:
        descriptor = os.open(
            destination,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
        try:
            for chunk in paced_chunks(input_file):
                _deadline(start)
                copied += len(chunk)
                if copied > size:
                    raise StoreError("Recovery artifact object exceeds its declared size.")
                digest.update(chunk)
                written = 0
                while written < len(chunk):
                    count = os.write(descriptor, chunk[written:])
                    if count <= 0:
                        raise OSError("Could not completely write recovery artifact object.")
                    written += count
            if copied != size:
                raise StoreError("Recovery artifact object size does not match its declaration.")
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    os.chmod(destination, 0o600)
    return digest.hexdigest()


def _write_exclusive(path: Path, data: bytes, mode: int = 0o600) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags, mode)
    try:
        os.fchmod(descriptor, mode)
        written = 0
        while written < len(data):
            count = os.write(descriptor, data[written:])
            if count <= 0:
                raise OSError("Could not completely write recovery file.")
            written += count
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _table_shapes(
    connection: sqlite3.Connection,
    allowed_schema_objects: frozenset[tuple[str, str, str]] | None = None,
) -> tuple[dict, list[tuple[str, str, str]], frozenset[tuple[str, str, str]]]:
    statement = "SELECT type,name,tbl_name,sql FROM sqlite_schema"
    parameters: tuple[int, ...] = ()
    if allowed_schema_objects is not None:
        # Read at most the complete trusted allowlist plus one disallowed object.
        # The bound follows the bootstrap schema instead of being a version-specific
        # numeric ceiling that must be weakened whenever a trusted object is added.
        statement += " LIMIT ?"
        parameters = (len(allowed_schema_objects) + 1,)
    rows = connection.execute(statement, parameters).fetchall()
    schema_objects = frozenset((row[0], row[1], row[2]) for row in rows)
    if (
        allowed_schema_objects is not None and not schema_objects.issubset(allowed_schema_objects)
    ) or any(row[0] not in {"table", "index", "trigger"} for row in rows):
        raise StoreError("Backup has unsupported executable schema.")
    result = {}
    triggers = []
    for kind, name, _table, sql in rows:
        if kind == "trigger":
            if sql is None:
                raise StoreError("Backup has unsupported executable schema.")
            triggers.append((name, _table, sql))
            continue
        if kind != "table":
            continue
        if sql is None or not sql.upper().startswith("CREATE TABLE "):
            raise StoreError("Backup has unsupported virtual or executable schema.")
        quoted = '"' + name.replace('"', '""') + '"'
        columns = connection.execute(f"PRAGMA table_xinfo({quoted})").fetchall()
        if any(column[6] != 0 for column in columns):
            raise StoreError("Backup has unsupported generated columns.")
        # Column order and nullable legacy ALTER TABLE additions may differ after
        # supported migrations. Names, types, primary keys and ordinary storage
        # must match the trusted bootstrap; CHECK expressions confer no authority.
        foreign_keys = sorted(
            tuple(row[1:]) for row in connection.execute(f"PRAGMA foreign_key_list({quoted})")
        )
        indexes = []
        for index in connection.execute(f"PRAGMA index_list({quoted})"):
            index_name = '"' + index[1].replace('"', '""') + '"'
            details = connection.execute(f"PRAGMA index_xinfo({index_name})").fetchall()
            index_sql = connection.execute(
                "SELECT sql FROM sqlite_schema WHERE type='index' AND name=?", (index[1],)
            ).fetchone()[0]
            indexes.append(
                (
                    index[1],
                    index[2],
                    index[3],
                    index[4],
                    index_sql,
                    tuple(tuple(d[2:]) for d in details),
                )
            )
        result[name] = (
            sorted((c[1], c[2].upper(), c[5]) for c in columns),
            foreign_keys,
            sorted(indexes),
        )
    # Triggers are executable, unlike indexes. Keep no general trigger allowance:
    # callers compare this complete definition list with bootstrap's trusted list.
    return result, sorted(triggers), schema_objects


@lru_cache(maxsize=1)
def _expected_tables() -> tuple[
    dict,
    list[tuple[str, str, str]],
    frozenset[tuple[str, str, str]],
]:
    from .store import _create_schema

    connection = sqlite3.connect(":memory:")
    try:
        _create_schema(connection)
        return _table_shapes(connection)
    finally:
        connection.close()


def _defensive(connection: sqlite3.Connection, start: float) -> None:
    require_sqlite_runtime()
    connection.execute("PRAGMA trusted_schema=OFF")
    if hasattr(connection, "enable_load_extension"):
        connection.enable_load_extension(False)
    connection.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 128 * 1024)
    connection.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 32 * 1024 * 1024)
    connection.set_progress_handler(lambda: int(time.monotonic() - start > _seconds()), 1000)


def _read_only_uri(path: Path, immutable: bool) -> str:
    """``immutable`` is for in-place verification of a finished backup only: it stops SQLite
    creating ``-wal``/``-shm`` files beside a legacy WAL-header database, which restore would
    then reject for its exact file list."""
    return path.absolute().as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")


# Bounds on the diagnostic detail a failed snapshot validation carries (ADR 0311).
_INTEGRITY_ROWS = 20
_FOREIGN_KEY_ROWS = 1000
_FOREIGN_KEY_SHOWN = 5
_DETAIL_TEXT = 200


def _validate_snapshot(
    path: Path, start: float | None = None, *, immutable: bool = False
) -> tuple[int, int]:
    start = time.monotonic() if start is None else start
    connection = sqlite3.connect(_read_only_uri(path, immutable), uri=True, timeout=1)
    try:
        _defensive(connection, start)
        _deadline(start)
        expected, expected_triggers, allowed_schema_objects = _expected_tables()
        actual, actual_triggers, _actual_schema_objects = _table_shapes(
            connection, allowed_schema_objects
        )
        if actual.keys() != expected.keys():
            raise StoreError("Backup schema does not match supported control tables.")
        for name, (columns, foreign_keys, indexes) in actual.items():
            expected_columns, expected_keys, expected_indexes = expected[name]
            # Early supported databases omitted some nonunique indexes and
            # foreign keys. Missing those cannot introduce cascading writes;
            # additional definitions or changed actions are never accepted.
            if (
                columns != expected_columns
                or any(key not in expected_keys for key in foreign_keys)
                or any(index not in expected_indexes for index in indexes)
                or any(index[1] and index not in indexes for index in expected_indexes)
            ):
                raise StoreError("Backup schema does not match supported control tables.")
        if actual_triggers != expected_triggers:
            raise StoreError("Backup schema does not match supported control tables.")
        # Bounded: at most _INTEGRITY_ROWS problems are reported, each truncated.
        integrity = [
            str(row[0])[:_DETAIL_TEXT]
            for row in connection.execute(f"PRAGMA integrity_check({_INTEGRITY_ROWS})")
        ]
        foreign = connection.execute("PRAGMA foreign_key_check").fetchmany(_FOREIGN_KEY_ROWS)
        if integrity != ["ok"] or foreign:
            failure = StoreError("Backup database integrity validation failed.")
            # Diagnostic detail for the scheduled pass's receipt (ADR 0311); the message stays
            # fixed text. integrity_check's own words and table names only: no paths, no rows.
            failure.details = {  # type: ignore[attr-defined]
                "integrity": [] if integrity == ["ok"] else integrity,
                "foreign_key": {
                    "count": len(foreign),
                    "truncated": len(foreign) >= _FOREIGN_KEY_ROWS,
                    "first": [
                        [str(row[0])[:_DETAIL_TEXT], str(row[2])[:_DETAIL_TEXT]]
                        for row in foreign[:_FOREIGN_KEY_SHOWN]
                    ],
                },
            }
            raise failure
        schema = connection.execute("SELECT schema_version FROM schema_meta").fetchall()
        recovery = connection.execute("SELECT singleton,state FROM control_recovery").fetchall()
        if (
            schema != [(LATEST_SCHEMA_VERSION,)]
            or len(recovery) != 1
            or recovery[0] not in {(1, "active"), (1, "held_restore")}
        ):
            raise StoreError("Backup database schema or recovery state is unsupported.")
        watermark = connection.execute("SELECT COALESCE(MAX(cursor), 0) FROM events").fetchone()[0]
        _deadline(start)
        return schema[0][0], watermark
    except sqlite3.Error as error:
        _deadline(start)
        failure = StoreError("Backup database validation failed.")
        failure.details = {  # type: ignore[attr-defined]
            "error_type": type(error).__name__,
            "sqlite_errorname": getattr(error, "sqlite_errorname", None),
            "sqlite_errorcode": getattr(error, "sqlite_errorcode", None),
        }
        raise failure from error
    finally:
        connection.close()


def _bundle_entries(
    database: Path, start: float, *, immutable: bool = False
) -> tuple[list[dict[str, Any]], list[str]]:
    """Return the complete external-object declaration for one copied SQLite snapshot."""
    connection = sqlite3.connect(_read_only_uri(database, immutable), uri=True, timeout=1)
    connection.row_factory = sqlite3.Row
    try:
        _defensive(connection, start)
        rows = connection.execute(
            """SELECT p.artifact_id,p.project_id,p.backend_kind,p.tenant_namespace,
            p.project_namespace,p.object_key,p.sha256,p.size,r.project_id AS retention_project_id,
            r.state,project.org_id FROM project_artifact_placements p
            JOIN projects project ON project.id=p.project_id
            LEFT JOIN project_artifact_retention r ON r.artifact_id=p.artifact_id
            ORDER BY p.tenant_namespace,p.project_namespace,p.object_key,p.artifact_id
            LIMIT ?""",
            (MAX_BACKUP_OBJECTS + 1,),  # one past the cap: enough to refuse, never the whole table
        ).fetchall()
        if len(rows) > MAX_BACKUP_OBJECTS:
            raise StoreError("Backup exceeds its project artifact object count limit.")
        entries: list[dict[str, Any]] = []
        for row in rows:
            _deadline(start)
            if (
                row["backend_kind"] != "filesystem-local-v1"
                or row["retention_project_id"] != row["project_id"]
                or row["state"]
                not in {"active", "tombstoned", "delete_intent", "degraded", "deleted"}
                or type(row["size"]) is not int
                or not 0 <= row["size"] <= MAX_PROJECT_OBJECT_BYTES
                or not all(
                    _safe_component(row[name])
                    for name in ("tenant_namespace", "project_namespace", "object_key", "sha256")
                )
            ):
                raise StoreError("Backup project artifact placement metadata is unsupported.")
            if (
                row["tenant_namespace"]
                != hashlib.sha256(("tenant:" + row["org_id"]).encode()).hexdigest()
                or row["project_namespace"]
                != hashlib.sha256(("project:" + row["project_id"]).encode()).hexdigest()
                or row["object_key"]
                != hashlib.sha256(("artifact:" + row["artifact_id"]).encode()).hexdigest()
            ):
                raise StoreError("Backup project artifact placement identity is unsupported.")
            entries.append(
                {
                    "artifact_id": row["artifact_id"],
                    "tenant_namespace": row["tenant_namespace"],
                    "project_namespace": row["project_namespace"],
                    "object_key": row["object_key"],
                    "sha256": row["sha256"],
                    "size": row["size"],
                    "availability": "deleted" if row["state"] == "deleted" else "present",
                }
            )
        legacy = [
            row[0]
            for row in connection.execute(
                """SELECT a.id FROM artifacts a LEFT JOIN project_artifact_placements p
                ON p.artifact_id=a.id WHERE p.artifact_id IS NULL ORDER BY a.id LIMIT ?""",
                (MAX_BACKUP_OBJECTS + 1,),
            )
        ]
        if len(legacy) > MAX_BACKUP_OBJECTS or any(
            not isinstance(artifact_id, str) or not artifact_id for artifact_id in legacy
        ):
            raise StoreError("Backup legacy artifact metadata exceeds recovery limits.")
        object_paths = {
            (entry["tenant_namespace"], entry["project_namespace"], entry["object_key"])
            for entry in entries
        }
        if len(object_paths) != len(entries):
            raise StoreError("Backup project artifact placement keys are not unique.")
        return entries, legacy
    except sqlite3.Error as error:
        raise StoreError("Backup project artifact metadata validation failed.") from error
    finally:
        connection.close()


def _object_path(root: Path, entry: dict[str, Any]) -> Path:
    return root / entry["tenant_namespace"] / entry["project_namespace"] / entry["object_key"]


def _copy_bundle_object(
    source_root: Path, destination_root: Path, entry: dict[str, Any], start: float
) -> None:
    try:
        source_namespace = source_root / entry["tenant_namespace"] / entry["project_namespace"]
        _safe_directory(source_root, "Source project artifact root is unsafe.")
        _safe_directory(source_namespace.parent, "Source project artifact namespace is unsafe.")
        _safe_directory(source_namespace, "Source project artifact namespace is unsafe.")
        destination_namespace = (
            destination_root / entry["tenant_namespace"] / entry["project_namespace"]
        )
        _private_mkdir(destination_root)
        _private_mkdir(destination_namespace.parent)
        _private_mkdir(destination_namespace)
        digest = _copy_regular(
            _object_path(source_root, entry),
            _object_path(destination_root, entry),
            entry["size"],
            start,
        )
    except OSError as error:
        raise StoreError("Recovery artifact object is missing or unsafe.") from error
    if digest != entry["sha256"]:
        raise StoreError("Recovery artifact object checksum does not match its declaration.")
    _fsync_directory(destination_namespace)


def _validate_entry(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and set(entry)
        == {
            "artifact_id",
            "tenant_namespace",
            "project_namespace",
            "object_key",
            "sha256",
            "size",
            "availability",
        }
        and isinstance(entry["artifact_id"], str)
        and 1 <= len(entry["artifact_id"]) <= 200
        and all(
            _safe_component(entry[name])
            for name in ("tenant_namespace", "project_namespace", "object_key", "sha256")
        )
        and type(entry["size"]) is int
        and 0 <= entry["size"] <= MAX_PROJECT_OBJECT_BYTES
        and entry["availability"] in {"present", "deleted"}
    )


def _present_bytes(entries: list[dict[str, Any]]) -> int:
    return sum(entry["size"] for entry in entries if entry["availability"] == "present")


def _validate_bundle_layout(backup: Path, manifest: dict[str, Any]) -> None:
    """Reject all unlisted bundle nodes without recursively following supplied paths."""
    entries = manifest.get("objects", [])
    expected: dict[str, dict[str, set[str]]] = {}
    for entry in entries:
        if entry["availability"] != "present":
            continue
        expected.setdefault(entry["tenant_namespace"], {}).setdefault(
            entry["project_namespace"], set()
        ).add(entry["object_key"])
    objects = backup / BACKUP_OBJECTS_DIRECTORY
    if not expected:
        if objects.exists() or objects.is_symlink():
            raise StoreError("Backup contains unexpected project artifact objects.")
        return
    _safe_directory(objects, "Backup project artifact directory is unsafe.")
    with os.scandir(objects) as tenants:
        if {entry.name for entry in tenants} != set(expected):
            raise StoreError("Backup project artifact layout does not match its manifest.")
    for tenant, projects in expected.items():
        tenant_path = objects / tenant
        _safe_directory(tenant_path, "Backup project artifact namespace is unsafe.")
        with os.scandir(tenant_path) as project_entries:
            if {entry.name for entry in project_entries} != set(projects):
                raise StoreError("Backup project artifact layout does not match its manifest.")
        for project, keys in projects.items():
            namespace = tenant_path / project
            _safe_directory(namespace, "Backup project artifact namespace is unsafe.")
            with os.scandir(namespace) as objects_in_namespace:
                if {entry.name for entry in objects_in_namespace} != keys:
                    raise StoreError("Backup project artifact layout does not match its manifest.")
            for key in keys:
                with _open_regular(namespace / key, MAX_PROJECT_OBJECT_BYTES):
                    pass


def _validate_bundle_declaration(
    snapshot: Path, manifest: dict[str, Any], start: float, *, immutable: bool = False
) -> None:
    entries, legacy = _bundle_entries(snapshot, start, immutable=immutable)
    if manifest.get("objects", []) != entries or manifest.get("legacy_artifact_ids", []) != legacy:
        raise StoreError("Backup project artifact declaration does not match its control snapshot.")
    _validate_remote_refs(snapshot, manifest, start, immutable=immutable)


def _remote_refs(database: Path, start: float, *, immutable: bool = False) -> dict[str, Any]:
    """Per-kind reference aggregates from a copied snapshot (SQLite only, no network)."""
    connection = sqlite3.connect(_read_only_uri(database, immutable), uri=True, timeout=1)
    try:
        _defensive(connection, start)
        return remote_ref_aggregates(connection, deadline=lambda: _deadline(start))
    except sqlite3.Error as error:
        raise StoreError("Backup storage reference metadata validation failed.") from error
    finally:
        connection.close()


def _validate_remote_refs(
    snapshot: Path, manifest: dict[str, Any], start: float, *, immutable: bool = False
) -> None:
    """The snapshot's reference aggregates must equal the manifest's (absent means none)."""
    if _remote_refs(snapshot, start, immutable=immutable) != manifest.get("remote_refs", {}):
        raise StoreError("Backup storage references do not match their declaration.")


def _record_backup_health(
    state_dir: Path, *, manifest: dict[str, Any] | None, failure: bool
) -> None:
    """Best-effort local backup status without changing backup success semantics."""
    try:
        # Never open a supplied source read/write merely to report a backup
        # outcome. In particular, a held copy and any unsafe path stay untouched.
        if state_dir.is_symlink() or not state_dir.is_dir():
            _LOG.warning(
                "Backup health was not recorded because its source state directory is unsafe."
            )
            return
        database = state_dir / DATABASE_NAME
        info = database.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            _LOG.warning("Backup health was not recorded because its source database is unsafe.")
            return
        connection = sqlite3.connect(database.absolute().as_uri() + "?mode=ro", uri=True, timeout=1)
        connection.row_factory = sqlite3.Row
        try:
            recovery = connection.execute(
                "SELECT state FROM control_recovery WHERE singleton=1"
            ).fetchone()
        finally:
            connection.close()
        if recovery is None:
            return
        if recovery[0] == "held_restore":
            # A held restore is an immutable audit copy. Retain backup health in
            # a sibling operational sink, not in the held database or directory.
            from .observability import record_held_backup_health

            record_held_backup_health(
                state_dir,
                backup_id=None if manifest is None else manifest["backup_id"],
                failure=failure,
            )
            return
        if recovery[0] != "active":
            return
        connection = _connect(database)
        try:
            connection.execute("BEGIN IMMEDIATE")
            if (
                connection.execute(
                    "SELECT state FROM control_recovery WHERE singleton=1"
                ).fetchone()["state"]
                != "active"
            ):
                connection.execute("ROLLBACK")
                return
            if failure:
                connection.execute(
                    """UPDATE operator_backup_health SET last_failure_at=?,
                    last_failure_code='backup_failed' WHERE singleton=1""",
                    (utc_now(),),
                )
            else:
                assert manifest is not None
                connection.execute(
                    """UPDATE operator_backup_health SET last_success_at=?,last_backup_id=?,
                    last_failure_at=NULL,last_failure_code=NULL WHERE singleton=1""",
                    (utc_now(), manifest["backup_id"]),
                )
            connection.execute("COMMIT")
        finally:
            connection.close()
    except (OSError, sqlite3.Error):
        # A failed/unopenable source cannot reliably retain a health record. The
        # caller still receives the original backup result and must alert externally.
        _LOG.warning("Backup health could not be recorded.", exc_info=True)


def backup_state(
    state_dir: Path,
    output: Path,
    *,
    max_bytes: int | None = None,
    record_health: bool = True,
    in_place: bool = False,
) -> dict[str, Any]:
    """Copy one SQLite-consistent snapshot and record best-effort backup health.

    ``max_bytes`` is the operator's size bound (default 1 GiB; see backup_byte_limit).
    ``record_health=False`` leaves the health record to a caller that verifies the bundle
    first (the scheduled backup pass) and then calls ``record_backup_health``.
    ``output`` appears only complete, by one rename (``backup_staging``). ``in_place=True`` writes
    into ``output`` directly, for a caller whose ``output`` is its own staging directory and who
    decides what a failed one becomes (the scheduled pass keeps it as evidence)."""
    require_sqlite_runtime()
    token = _BYTE_LIMIT.set(backup_byte_limit(max_bytes))
    try:
        if not record_health:
            return _backup_state(state_dir, output, in_place=in_place)
        return _backup_with_health(state_dir, output, in_place=in_place)
    finally:
        _BYTE_LIMIT.reset(token)


def record_backup_health(
    state_dir: Path, *, manifest: dict[str, Any] | None, failure: bool
) -> None:
    """Record a backup outcome in the best-effort operator backup health (never raises for
    an unreadable source; see ``_record_backup_health``)."""
    _record_backup_health(state_dir, manifest=manifest, failure=failure)


def _backup_with_health(state_dir: Path, output: Path, *, in_place: bool = False) -> dict[str, Any]:
    try:
        manifest = _backup_state(state_dir, output, in_place=in_place)
    except StoreError:
        _record_backup_health(state_dir, manifest=None, failure=True)
        raise
    _record_backup_health(state_dir, manifest=manifest, failure=False)
    return manifest


def _backup_state(state_dir: Path, output: Path, *, in_place: bool = False) -> dict[str, Any]:
    """Copy one SQLite-consistent snapshot; source state remains active.

    The bundle is written to a staging directory beside ``output`` and renamed once complete;
    a failure of any kind leaves neither (``in_place``: see ``backup_state``)."""
    require_sqlite_runtime()
    if state_dir.is_symlink() or not state_dir.is_dir():
        raise StoreError("Source state directory is unsafe.")
    # A compaction killed just before its swap leaves a second link, refused below.
    db_compact_recovery.release_live_links(state_dir)
    # lstat only: a descriptor on the live file would cancel this process's SQLite locks.
    _require_regular(state_dir / DATABASE_NAME, _limit())
    if (
        output.exists()
        or output.is_symlink()
        or output.parent.is_symlink()
        or not output.parent.is_dir()
    ):
        raise StoreError("Backup output must be a new directory under a regular parent.")
    if in_place:
        output.mkdir(mode=0o700)
        os.chmod(output, 0o700)
        return _write_bundle(state_dir, output)
    with staged_backup(output, kind="bundle", manifest=BACKUP_MANIFEST) as staging:
        return _write_bundle(state_dir, staging)


def _write_bundle(state_dir: Path, output: Path) -> dict[str, Any]:
    """Fill the new, empty private directory ``output`` with a bundle, manifest last."""
    snapshot = output / BACKUP_DATABASE
    start = time.monotonic()
    source = sqlite3.connect(
        (state_dir / DATABASE_NAME).absolute().as_uri() + "?mode=ro", uri=True, timeout=1
    )
    try:
        destination = _connect(snapshot)
    except BaseException:
        source.close()
        raise
    try:
        _defensive(source, start)
        source.execute("BEGIN")
        source.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        page_size = source.execute("PRAGMA page_size").fetchone()[0]
        if source.execute("PRAGMA page_count").fetchone()[0] * page_size > _limit():
            raise _size_error()

        def progress(_status: int, _remaining: int, total_pages: int) -> None:
            _deadline(start)
            if total_pages * page_size > _limit():
                raise _size_error()

        copy_started = time.monotonic()
        try:
            source.backup(destination, pages=128, progress=progress, sleep=0.001)
        finally:
            # The online copy holds a shared lock that writers wait behind (item 2).
            control_stall.note_monotonic(copy_started)
        # A WAL source copies its journal-mode header too. Normalize only the
        # private destination so validation cannot leave sidecars in the bundle.
        if destination.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise StoreError("Backup could not produce a standalone snapshot.")
    finally:
        destination.close()
        source.close()
    os.chmod(snapshot, 0o600)
    if snapshot.stat().st_size > _limit():
        raise _size_error()
    schema, watermark = _validate_snapshot(snapshot, start)
    entries, legacy = _bundle_entries(snapshot, start)
    remote_refs = _remote_refs(snapshot, start)
    object_bytes = sum(entry["size"] for entry in entries if entry["availability"] == "present")
    if snapshot.stat().st_size + object_bytes > _limit():
        raise _size_error("Backup exceeds its total size limit")
    if any(entry["availability"] == "present" for entry in entries):
        source_objects = state_dir / "project-artifacts"
        destination_objects = output / BACKUP_OBJECTS_DIRECTORY
        for entry in entries:
            _deadline(start)
            if entry["availability"] == "present":
                _copy_bundle_object(source_objects, destination_objects, entry, start)
        _fsync_directory(destination_objects)
    with snapshot.open("rb") as file:
        os.fsync(file.fileno())
    manifest = {
        "backup_id": uuid.uuid4().hex,
        "created_at": utc_now(),
        "event_watermark": watermark,
        "format_version": (
            BACKUP_REFS_FORMAT_VERSION
            if remote_refs
            else BACKUP_FORMAT_VERSION
            if entries
            else LEGACY_BACKUP_FORMAT_VERSION
        ),
        "schema_version": schema,
        "sha256": _sha256(snapshot, start),
        "size": snapshot.stat().st_size,
    }
    if entries or remote_refs:
        manifest["objects"] = entries
        manifest["legacy_artifact_ids"] = legacy
    if remote_refs:
        manifest["remote_refs"] = remote_refs
    _fsync_directory(output)
    _write_exclusive(
        output / BACKUP_MANIFEST,
        (json.dumps(manifest, separators=(",", ":"), sort_keys=True) + "\n").encode(),
    )
    _fsync_directory(output)
    _fsync_directory(output.parent)
    _deadline(start)
    return manifest


def _read_manifest(backup: Path) -> dict[str, Any]:
    if backup.is_symlink() or not backup.is_dir():
        raise StoreError("Backup directory is not safe.")
    with os.scandir(backup) as entries:
        names = set()
        for entry in entries:
            names.add(entry.name)
            if len(names) > 3:
                raise StoreError("Backup contains unsupported files.")
    try:
        with _open_regular(backup / BACKUP_MANIFEST, MAX_MANIFEST_BYTES) as file:
            encoded = file.read(MAX_MANIFEST_BYTES + 1)
        if len(encoded) > MAX_MANIFEST_BYTES:
            raise StoreError("Backup manifest exceeds recovery limits.")
        manifest = json.loads(encoded)
    except (OSError, ValueError) as error:
        raise StoreError("Backup manifest is invalid.") from error
    legacy_required = {
        "backup_id",
        "created_at",
        "event_watermark",
        "format_version",
        "schema_version",
        "sha256",
        "size",
    }
    if not isinstance(manifest, dict) or manifest.get("format_version") not in {
        LEGACY_BACKUP_FORMAT_VERSION,
        BACKUP_FORMAT_VERSION,
        BACKUP_REFS_FORMAT_VERSION,
    }:
        raise StoreError("Backup manifest is invalid.")
    required = legacy_required
    if manifest["format_version"] == BACKUP_FORMAT_VERSION:
        required = legacy_required | {"objects", "legacy_artifact_ids"}
    if manifest["format_version"] == BACKUP_REFS_FORMAT_VERSION:
        required = legacy_required | {"objects", "legacy_artifact_ids", "remote_refs"}
    if set(manifest) != required:
        raise StoreError("Backup manifest is invalid.")
    if manifest["format_version"] == BACKUP_REFS_FORMAT_VERSION and not (
        validate_aggregate_declaration(manifest["remote_refs"])
    ):
        raise StoreError("Backup storage reference declaration is invalid.")
    expected_names = {BACKUP_DATABASE, BACKUP_MANIFEST}
    if (
        manifest["format_version"] in _OBJECT_FORMATS
        and isinstance(manifest["objects"], list)
        and any(
            isinstance(entry, dict) and entry.get("availability") == "present"
            for entry in manifest["objects"]
        )
    ):
        expected_names.add(BACKUP_OBJECTS_DIRECTORY)
    if names != expected_names:
        raise StoreError("Backup directory is incomplete.")
    for name in ("event_watermark", "format_version", "schema_version", "size"):
        if type(manifest[name]) is not int or manifest[name] < 0:
            raise StoreError("Backup manifest numbers must be nonnegative integers.")
    if manifest["size"] > _limit():
        raise _size_error("Backup is larger than the restore size limit")
    if (
        manifest["schema_version"] != LATEST_SCHEMA_VERSION
        or not 1 <= manifest["size"] <= _limit()
        or not isinstance(manifest["backup_id"], str)
        or len(manifest["backup_id"]) != 32
        or not isinstance(manifest["created_at"], str)
        or not 1 <= len(manifest["created_at"]) <= 64
        or not isinstance(manifest["sha256"], str)
        or len(manifest["sha256"]) != 64
        or any(c not in "0123456789abcdef" for c in manifest["sha256"] + manifest["backup_id"])
    ):
        raise StoreError("Backup checksum or metadata is invalid.")
    if manifest["format_version"] in _OBJECT_FORMATS:
        if (
            not isinstance(manifest["objects"], list)
            or len(manifest["objects"]) > MAX_BACKUP_OBJECTS
            or not all(_validate_entry(entry) for entry in manifest["objects"])
        ):
            raise StoreError("Backup project artifact manifest is invalid.")
        present_bytes = _present_bytes(manifest["objects"])
        if (
            manifest["objects"]
            != sorted(
                manifest["objects"],
                key=lambda entry: (
                    entry["tenant_namespace"],
                    entry["project_namespace"],
                    entry["object_key"],
                    entry["artifact_id"],
                ),
            )
            or len(
                {
                    (entry["tenant_namespace"], entry["project_namespace"], entry["object_key"])
                    for entry in manifest["objects"]
                }
            )
            != len(manifest["objects"])
            or not isinstance(manifest["legacy_artifact_ids"], list)
            or len(manifest["legacy_artifact_ids"]) > MAX_BACKUP_OBJECTS
            or manifest["legacy_artifact_ids"] != sorted(manifest["legacy_artifact_ids"])
            or len(set(manifest["legacy_artifact_ids"])) != len(manifest["legacy_artifact_ids"])
            or any(
                not isinstance(artifact_id, str) or not 1 <= len(artifact_id) <= 200
                for artifact_id in manifest["legacy_artifact_ids"]
            )
            or present_bytes + manifest["size"] > _limit()
        ):
            raise StoreError("Backup project artifact manifest is invalid.")
        _validate_bundle_layout(backup, manifest)
    # SQLite validation is intentionally deferred until bytes have been copied
    # and hash-checked in a private stage. Never query a changing supplied DB.
    return manifest


@contextmanager
def bundle_hold(backup: Path, *, exclusive: bool):
    """Hold a backup bundle against removal while it is restored (ADR 0289).

    A restore holds its bundle's manifest shared; retention holds it exclusively from its last
    re-verification to the removal. Neither waits: whoever comes second is refused with
    ``BlockingIOError``. A bundle without a readable manifest is not held (restore then fails
    on the manifest and retention never deletes it)."""
    try:
        descriptor = os.open(
            Path(backup) / BACKUP_MANIFEST, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
        )
    except OSError:
        yield
        return
    try:
        fcntl.flock(descriptor, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)  # closing releases the lock


def restore_state(
    backup: Path, state_dir: Path, *, max_bytes: int | None = None
) -> tuple[Path, Path]:
    """Create a new held restore with all prior authority revoked.

    ``max_bytes`` must cover the backup's size (the bound it was taken with). The bundle is held
    against retention removal for the whole restore."""
    require_sqlite_runtime()
    token = _BYTE_LIMIT.set(backup_byte_limit(max_bytes))
    try:
        with ExitStack() as stack:
            try:
                stack.enter_context(bundle_hold(backup, exclusive=False))
            except BlockingIOError:
                raise StoreError("Backup is being removed by storage retention.") from None
            return _restore_state(backup, state_dir)
    finally:
        _BYTE_LIMIT.reset(token)


def _stage_verified(backup: Path, state_dir: Path, manifest: dict[str, Any], start: float) -> Path:
    """Copy and verify everything a restore needs into a private directory (no fencing).

    Shared by restore and by `verify_restorable`, so a retention policy counts a backup
    only if exactly this passes."""
    staged = state_dir / "restored.sqlite3"
    copied = 0
    digest = hashlib.sha256()
    with (
        _open_regular(backup / BACKUP_DATABASE, manifest["size"]) as source,
        staged.open("xb") as destination,
    ):
        os.fchmod(destination.fileno(), 0o600)
        while chunk := source.read(1024 * 1024):
            _deadline(start)
            copied += len(chunk)
            if copied > _limit():
                raise _size_error("Backup exceeds the restore size limit")
            digest.update(chunk)
            destination.write(chunk)
        destination.flush()
        os.fsync(destination.fileno())
    os.chmod(staged, 0o600)
    if copied != manifest["size"] or digest.hexdigest() != manifest["sha256"]:
        raise StoreError("Backup changed while it was being restored.")
    schema, watermark = _validate_snapshot(staged, start)
    if schema != manifest["schema_version"] or watermark != manifest["event_watermark"]:
        raise StoreError("Restored backup metadata does not match its manifest.")
    snapshot_entries, _legacy = _bundle_entries(staged, start)
    if manifest["format_version"] == LEGACY_BACKUP_FORMAT_VERSION:
        if snapshot_entries:
            raise StoreError("Legacy backup cannot restore project artifact placements.")
        _validate_remote_refs(staged, manifest, start)
    else:
        _validate_bundle_declaration(staged, manifest, start)
        source_objects = backup / BACKUP_OBJECTS_DIRECTORY
        destination_objects = state_dir / "project-artifacts"
        for entry in manifest["objects"]:
            _deadline(start)
            if entry["availability"] == "present":
                _copy_bundle_object(source_objects, destination_objects, entry, start)
        if any(entry["availability"] == "present" for entry in manifest["objects"]):
            _fsync_directory(destination_objects)
    return staged


def _restore_state(backup: Path, state_dir: Path) -> tuple[Path, Path]:
    start = time.monotonic()
    manifest = _read_manifest(backup)
    _deadline(start)
    if (
        state_dir.exists()
        or state_dir.is_symlink()
        or state_dir.parent.is_symlink()
        or not state_dir.parent.is_dir()
    ):
        raise StoreError("Restore destination must be a new directory under a regular parent.")
    state_dir.mkdir(mode=0o700)
    os.chmod(state_dir, 0o700)
    staged = _stage_verified(backup, state_dir, manifest, start)
    token = secrets.token_urlsafe(32)
    now = utc_now()
    connection = _connect(staged)
    try:
        _defensive(connection, start)
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("UPDATE principals SET revoked_at=COALESCE(revoked_at, ?)", (now,))
        connection.execute("UPDATE credentials SET revoked_at=COALESCE(revoked_at, ?)", (now,))
        # A held copy can never reacquire storage or cleanup authority.  Preserve
        # all custody history while making its local backend metadata conservative.
        connection.execute("UPDATE project_storage_bindings SET retention_class='held'")
        connection.execute("UPDATE project_artifact_placements SET retention_class='held'")
        connection.execute("UPDATE project_artifact_retention SET retention_class='held'")
        # references stay where they are, held and unverified until a hashed read
        # (``tessera storage verify-refs``) passes. No network I/O inside restore.
        hold_references_after_restore(connection)
        principal_id, credential_id = (
            "principal_" + uuid.uuid4().hex,
            "credential_" + uuid.uuid4().hex,
        )
        connection.execute(
            """INSERT INTO principals (id, org_id, role, token_hash, revoked_at, created_at)
            VALUES (?, 'org_local', 'human', ?, NULL, ?)""",
            (principal_id, _token_hash(token), now),
        )
        connection.execute(
            """INSERT INTO credentials (id, principal_id, kind, audience, project_id, parent_id,
            expires_at, revoked_at, created_at, created_by_principal_id)
            VALUES (?, ?, 'local_owner', 'control', NULL, NULL, NULL, NULL, ?, ?)""",
            (credential_id, principal_id, now, principal_id),
        )
        connection.execute(
            """UPDATE control_recovery SET state='held_restore', incarnation=?, restore_id=?,
            source_backup_digest=?, event_watermark=?, restored_at=? WHERE singleton=1""",
            (
                uuid.uuid4().hex,
                uuid.uuid4().hex,
                manifest["sha256"],
                manifest["event_watermark"],
                now,
            ),
        )
        held = connection.execute("SELECT state FROM control_recovery").fetchall()
        live_principals = connection.execute(
            "SELECT id FROM principals WHERE revoked_at IS NULL"
        ).fetchall()
        live_credentials = connection.execute(
            "SELECT id,principal_id,kind,audience,parent_id,project_id "
            "FROM credentials WHERE revoked_at IS NULL"
        ).fetchall()
        if (
            [tuple(row) for row in held] != [("held_restore",)]
            or [tuple(row) for row in live_principals] != [(principal_id,)]
            or [tuple(row) for row in live_credentials]
            != [(credential_id, principal_id, "local_owner", "control", None, None)]
        ):
            raise StoreError("Restore fencing invariants failed.")
        _deadline(start)
        connection.execute("COMMIT")
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()
    with staged.open("rb") as file:
        os.fsync(file.fileno())
    # The last deadline check: from here on the restore is published, and a late error would
    # report a complete restore as failed (and a retry refuses the existing directory).
    _deadline(start)
    _write_exclusive(state_dir / OWNER_HEADER_NAME, f"Authorization: Bearer {token}\n".encode())
    database = state_dir / DATABASE_NAME
    try:
        os.link(staged, database)
    except FileExistsError as error:
        raise StoreError("Restore database publication raced with another writer.") from error
    staged.unlink()
    _fsync_directory(state_dir)
    _write_exclusive(state_dir / RESTORE_MARKER, b"held restore complete\n")
    _fsync_directory(state_dir)
    _fsync_directory(state_dir.parent)
    return database, state_dir / OWNER_HEADER_NAME


def _hash_in_place(path: Path, start: float) -> tuple[str, int]:
    """Digest and size of one regular single-link file, streamed (no copy, bounded)."""
    digest = hashlib.sha256()
    size = 0
    with _open_regular(path, _limit()) as file:
        for chunk in paced_chunks(file):
            _deadline(start)
            size += len(chunk)
            if size > _limit():
                raise _size_error()
            digest.update(chunk)
    return digest.hexdigest(), size


def _verify_in_place(backup: Path, manifest: dict[str, Any], start: float) -> None:
    """The same checks ``_stage_verified`` makes, but reading the bundle where it lies.

    Restore copies everything into a private stage first so it never trusts a changing input;
    a retention check of a finished backup needs no copy, and a multi-gigabyte snapshot staged
    into a temporary directory fills it (the staged copy raised OSError and the backup was
    wrongly reported as unrestorable)."""
    database = backup / BACKUP_DATABASE
    digest, size = _hash_in_place(database, start)
    if size != manifest["size"] or digest != manifest["sha256"]:
        raise StoreError("Backup changed while it was being verified.")
    schema, watermark = _validate_snapshot(database, start, immutable=True)
    if schema != manifest["schema_version"] or watermark != manifest["event_watermark"]:
        raise StoreError("Backup metadata does not match its manifest.")
    snapshot_entries, _legacy = _bundle_entries(database, start, immutable=True)
    if manifest["format_version"] == LEGACY_BACKUP_FORMAT_VERSION:
        if snapshot_entries:
            raise StoreError("Legacy backup cannot restore project artifact placements.")
        _validate_remote_refs(database, manifest, start, immutable=True)
        return
    _validate_bundle_declaration(database, manifest, start, immutable=True)
    source_objects = backup / BACKUP_OBJECTS_DIRECTORY
    for entry in manifest["objects"]:
        _deadline(start)
        if entry["availability"] != "present":
            continue
        try:
            source_namespace = (
                source_objects / entry["tenant_namespace"] / entry["project_namespace"]
            )
            _safe_directory(source_objects, "Source project artifact root is unsafe.")
            _safe_directory(source_namespace.parent, "Source project artifact namespace is unsafe.")
            _safe_directory(source_namespace, "Source project artifact namespace is unsafe.")
            object_digest, object_size = _hash_in_place(_object_path(source_objects, entry), start)
        except OSError as error:
            raise StoreError("Recovery artifact object is missing or unsafe.") from error
        if object_size != entry["size"]:
            raise StoreError("Recovery artifact object size does not match its declaration.")
        if object_digest != entry["sha256"]:
            raise StoreError("Recovery artifact object checksum does not match its declaration.")


def verify_restorable(backup: Path) -> dict[str, Any]:
    """Run restore's own validation on a backup without restoring it; return its manifest.

    Raises ``StoreError`` (or OSError/sqlite errors) when restore would reject the bundle.
    The size bound is the largest an operator may configure. The bundle is verified in place,
    with no staged copy (see ``_verify_in_place``)."""
    require_sqlite_runtime()
    token = _BYTE_LIMIT.set(MAX_CONFIGURABLE_BACKUP_BYTES)
    try:
        start = time.monotonic()
        manifest = _read_manifest(backup)
        _verify_in_place(backup, manifest, start)
        return manifest
    finally:
        _BYTE_LIMIT.reset(token)
