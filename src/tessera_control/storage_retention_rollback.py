"""Integrity check of an older-schema ``tessera backup`` bundle (a rollback point).

After a release migrates the control database, every bundle on disk is a schema behind: this
release's ``tessera restore`` refuses it (a schema mismatch, not corruption), yet it is exactly
what the previous release would restore after a rollback. The storage retention migration
transition (ADR 0311 amendment, Unreleased) may count such a bundle toward the keep floor while
no current-schema backup exists yet, so it needs a verdict on the bundle's integrity that does
not depend on this release's table layout.

``verify_older_schema`` is that verdict. It is a separate function from the strict
current-schema check (``storage_retention_backups._verify_restorable``), which keeps its exact
semantics. It passes only a bundle that:

* is in a backup format this release reads (an ``int``, never a ``bool``), with exactly that
  format's manifest keys, and manifest numbers, digest and id shaped as restore requires;
* names a schema version OLDER than this release's (equal goes through the strict check; a
  newer one is never counted);
* holds exactly the files its format declares, a database whose size and SHA-256 match the
  manifest, which SQLite opens read-only (immutable) under restore's defensive settings
  (``recovery._defensive``: no trusted schema, no extensions, bounded lengths, the deadline)
  with ``PRAGMA integrity_check`` "ok" and no ``PRAGMA foreign_key_check`` row, whose
  ``schema_meta`` and event watermark match the manifest;
* in formats 2 and 3, every present project artifact object matches its declared size and digest;
* and, in format 3, the ``remote_refs`` declaration has restore's shape and equals the
  aggregates of the snapshot's own storage references (read from SQLite only, no network).

What it cannot check is the older release's own table shape, nor that the manifest's
``objects`` list matches the database's artifact placements (restore derives that query from
this release's tables). A failure is classified like
restore's own refusals (``content`` for wrong bytes), so a corrupt older bundle is reported as
corruption, never as a schema mismatch. Every byte is read; nothing here consults a cache.
"""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from tessera_control import recovery
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.storage_refs import validate_aggregate_declaration


def is_older_bundle(manifest: dict[str, Any], latest: int | None = None) -> bool:
    """A ``tessera backup`` manifest (not a pre-migration snapshot) of an older schema."""
    latest = LATEST_SCHEMA_VERSION if latest is None else latest
    schema = manifest.get("schema_version")
    return (
        manifest.get("format") != "pre_migration_snapshot"
        and type(schema) is int
        and 1 <= schema < latest
    )


def verify_older_schema(directory: Path, manifest: dict[str, Any], latest: int) -> None:
    """Raise ``BackupRetentionError`` unless the bundle is an intact older-schema backup."""
    from tessera_control.storage_retention_backups import (
        SCHEMA,
        UNKNOWN,
        BackupRetentionError,
        _manifest_keys,
        _restore_refusal,
        _unknown_format,
        _why,
        readable_formats,
    )

    format_version = manifest.get("format_version")
    # ``True == 1``: no bool
    if type(format_version) is not int or format_version not in readable_formats():
        raise _unknown_format(format_version)
    if set(manifest) != _manifest_keys(format_version):
        raise BackupRetentionError(
            "schema mismatch (not corruption): manifest fields differ from this release's "
            f"format {format_version}",
            SCHEMA,
        )
    schema = manifest.get("schema_version")
    if type(schema) is not int or not 1 <= schema < latest:
        raise BackupRetentionError(
            f"not an older-schema backup: backup schema {schema if type(schema) is int else '?'}"
            f", this release {latest}",
            SCHEMA,
        )
    if any(
        type(manifest.get(key)) is not int or manifest[key] < 0
        for key in ("event_watermark", "format_version", "schema_version", "size")
    ):
        raise BackupRetentionError(
            "restore would reject it: Backup manifest numbers must be nonnegative integers.",
            UNKNOWN,
        )
    watermark = manifest["event_watermark"]
    backup_id, digest = manifest.get("backup_id"), manifest.get("sha256")
    if (
        not 1 <= manifest["size"] <= recovery.MAX_CONFIGURABLE_BACKUP_BYTES
        or not isinstance(backup_id, str)
        or len(backup_id) != 32
        or not isinstance(digest, str)
        or len(digest) != 64
        or any(c not in "0123456789abcdef" for c in digest + backup_id)
    ):
        raise BackupRetentionError(
            "restore would reject it: Backup checksum or metadata is invalid.", UNKNOWN
        )
    token = recovery._BYTE_LIMIT.set(recovery.MAX_CONFIGURABLE_BACKUP_BYTES)
    try:
        _check(directory, manifest, schema, watermark)
    except recovery.StoreError as error:
        raise _restore_refusal(error) from error
    except sqlite3.OperationalError as error:  # locked, unopenable, interrupted: no verdict
        raise BackupRetentionError(f"restore would reject it: {_why(error)}") from error
    except sqlite3.DatabaseError as error:  # malformed database file
        from tessera_control.storage_retention_backups import CONTENT

        raise BackupRetentionError(f"restore would reject it: {_why(error)}", CONTENT) from error
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError) as error:
        raise BackupRetentionError(f"restore would reject it: {_why(error)}") from error
    finally:
        recovery._BYTE_LIMIT.reset(token)


def _check(directory: Path, manifest: dict[str, Any], schema: int, watermark: int) -> None:
    start = time.monotonic()
    objects: list[dict[str, Any]] = []
    refs = manifest["format_version"] == recovery.BACKUP_REFS_FORMAT_VERSION
    if refs and not validate_aggregate_declaration(manifest["remote_refs"]):
        raise recovery.StoreError("Backup storage reference declaration is invalid.")
    if manifest["format_version"] in recovery._OBJECT_FORMATS:
        objects = manifest["objects"]
        if (
            not isinstance(objects, list)
            or len(objects) > recovery.MAX_BACKUP_OBJECTS
            or not all(recovery._validate_entry(entry) for entry in objects)
        ):
            raise recovery.StoreError("Backup project artifact manifest is invalid.")
    expected = {recovery.BACKUP_DATABASE, recovery.BACKUP_MANIFEST}
    if any(entry["availability"] == "present" for entry in objects):
        expected.add(recovery.BACKUP_OBJECTS_DIRECTORY)
    with os.scandir(directory) as entries:
        names = {entry.name for entry in entries}
    if names != expected:
        raise recovery.StoreError("Backup directory is incomplete.")
    database = directory / recovery.BACKUP_DATABASE
    digest, size = recovery._hash_in_place(database, start)
    if size != manifest["size"] or digest != manifest["sha256"]:
        raise recovery.StoreError("Backup changed while it was being verified.")
    connection = sqlite3.connect(
        database.absolute().as_uri() + "?mode=ro&immutable=1", uri=True, timeout=1
    )
    try:
        recovery._defensive(connection, start)  # restore's own guards, deadline included
        integrity = [row[0] for row in connection.execute("PRAGMA integrity_check(1)")]
        foreign = connection.execute("PRAGMA foreign_key_check").fetchmany(1)
        if integrity != ["ok"] or foreign:
            raise recovery.StoreError("Backup database integrity validation failed.")
        recovery._deadline(start)
        rows = connection.execute("SELECT schema_version FROM schema_meta").fetchall()
        mark = connection.execute("SELECT COALESCE(MAX(cursor), 0) FROM events").fetchone()[0]
    finally:
        connection.close()
    if rows != [(schema,)] or mark != watermark:
        raise recovery.StoreError("Backup metadata does not match its manifest.")
    if refs:
        recovery._validate_remote_refs(database, manifest, start, immutable=True)
    source = directory / recovery.BACKUP_OBJECTS_DIRECTORY
    for entry in objects:
        recovery._deadline(start)
        if entry["availability"] != "present":
            continue
        try:
            namespace = source / entry["tenant_namespace"] / entry["project_namespace"]
            recovery._safe_directory(source, "Source project artifact root is unsafe.")
            recovery._safe_directory(
                namespace.parent, "Source project artifact namespace is unsafe."
            )
            recovery._safe_directory(namespace, "Source project artifact namespace is unsafe.")
            object_digest, object_size = recovery._hash_in_place(
                recovery._object_path(source, entry), start
            )
        except OSError as error:
            raise recovery.StoreError("Recovery artifact object is missing or unsafe.") from error
        if object_size != entry["size"]:
            raise recovery.StoreError(
                "Recovery artifact object size does not match its declaration."
            )
        if object_digest != entry["sha256"]:
            raise recovery.StoreError(
                "Recovery artifact object checksum does not match its declaration."
            )


__all__ = ["is_older_bundle", "verify_older_schema"]
