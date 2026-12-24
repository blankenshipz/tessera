"""Backup bundle selection and deletion for the storage retention policy.

Backups are the `tessera backup` bundle (manifest.json) and the deploy-upgrade command's
pre-migration snapshot (snapshot-manifest.json, an older schema that `restore` refuses; its
config copies in a sibling `<name>-configs` directory are listed and removed with it).

Only backups that are restorable count: a `tessera backup` bundle `tessera restore` would
accept (its own validation, including object digests and the declared layout), or a
pre-migration snapshot whose size, digest and schema check out. An unrestorable backup is
skipped and reported, so it never uses up the keep-last floor nor protects itself at the cost of
a restorable one. Only complete, verified backups that are direct, non-symlink children of the
backup root are ever listed as candidates. Deletion re-verifies the
bundle immediately before removing it and never follows symlinks.

The keep-last floor counts each series on its own: the deploy-upgrade command's backups of
extra state directories (``backup-extra<N>-<stamp>``) are a series per index, and everything
else is the control database's series. A small extra backup therefore never takes a slot that
a control database backup needs.

An unrestorable backup is removed only through the explicit ``remove_unrestorable`` path
(``plan_unrestorable`` and ``delete_unrestorable``): a control database series bundle that has a
manifest file, has been quiet for a day and that restore's validation definitely rejects. The
caller refuses that path unless at least two restorable control database backups remain.

Migration transition (ADR 0311 amendment, Unreleased): right after a release migrates the
control database every bundle on disk is a schema behind, so no current-schema backup exists and
the platform floor (``min_current_main``) could never be met; the scheduled backup could not
make room for the first current-schema backup and the disk-pressure prune could not run. While
fewer than ``max(min_current_main, 2)`` current-schema backups verify, an older-schema control
database bundle exists, and NO current-schema control database bundle on disk fails its check
(a rotted current backup keeps the strict floor: the plan notes ``TRANSITION_BLOCKED``), the
floor is instead met by the newest ``TRANSITION_FLOOR`` (at least 2) distinct verified FULL
``tessera backup`` bundles, current-schema first, then older-schema ones newest first (a bundle
counts only after a full integrity check, ``storage_retention_rollback`` for an older schema; a
newer schema never counts). A pre-migration snapshot holds the database only: it never counts
toward, satisfies or fills the floor, so with fewer than that many verified full bundles the
transition does not apply and the strict floor keeps everything older-schema. The floor is kept
with reason ``transition_floor``. Kept beside it as ``rollback_point`` (each the newest that
verifies), as extras: the newest pre-migration snapshot, separately the newest full ``tessera
backup`` bundle of each older schema, and every control database bundle as new as or newer than
the oldest floor bundle (copies of one backup included). Apply re-hashes the floor (never from
the cache) and refuses unless enough distinct full bundles verify (a snapshot in it is not
counted) and every deletion is strictly older than all of them (the same comparison as the
plan, ``_older_than_floor``). Only
control database series bundles get the older-schema check; an extra series keeps the strict
check, so its older-schema bundles fail it and are never deleted (as before).

A ``content`` failure (corruption) of a current-schema bundle, or a missing or unreadable
database file in one (incomplete), blocks the transition; a read or time-limit failure of a
bundle whose files are there is noted (``TRANSITION_UNCHECKED``), the bundle is kept and not
counted.

The scheduled backup pass's room prune alone (``release_room_pin``; never the disk-pressure
pass, which may release only the snapshot, see below, nor a manual apply) may release the
pins of older full bundles strictly older than the
floor (``PIN_RELEASED``: the newest full bundle of another, older schema) when the floor holds a
verified current-schema bundle: the floor's two full bundles, current plus one older (or a
second current), remain and apply re-hashes them. Never a floor bundle, so never below two
verified full bundles, and never to keep a snapshot in its place.

Before any current-schema backup exists (a second migrating deploy arrived before the first
transition ended), that room prune alone may also take, oldest first and only when it makes
room, an older full bundle that is superseded (``SUPERSEDED_RELEASED``): pinned only as the
newest full bundle of its schema, strictly older than every floor bundle, and of a schema older
than every floor bundle's, so at least two verified full bundles of a newer schema (newer
rollback points) remain. It is selected before the pre-migration snapshot and, being another
deletion, keeps the snapshot out of that pass. Apply re-hashes the floor and refuses unless
both hold.

That room prune alone may also release, only as a last resort, the newest pre-migration
snapshot (``SNAPSHOT_RELEASED``), the current release's rollback point, which is kept whenever
possible: only in a plan that deletes nothing else (no other room release is on offer and no
other deletion is planned; when there is one, it goes this pass and the snapshot stays, see
``_snapshot_alone``), only when taking it alone makes room for the backup (its requirement plus
the room prune's headroom), only in the transition with at least two distinct verified full
bundles in the floor, one of them a verified full bundle of this release's schema (GB-74
round 3: never before a current-schema backup verifies), every current-schema bundle on disk
verifying, and only while nothing is live. Should a plan ever list it beside other
deletions, apply deletes it last and skips it when any other deletion failed. Apply re-hashes the
floor and every current-schema bundle (never from the cache) and reads live work again right
before the snapshot goes (``SNAPSHOT_DEFERRED_LIVE`` otherwise). Once the strict floor holds
(``min_current_main`` current-schema bundles verify), it may take for room, oldest first and
only as much as the new backup needs: older-schema full bundles kept as rollback points
(``PIN_RELEASED``, rollback integrity check), then current-schema backups strictly older than
every floor bundle (``CURRENT_RELEASED``), only while every current-schema bundle on disk
verifies. Apply re-hashes the floor (never from the cache) and refuses if any of the newest
``min_current_main`` kept current-schema bundles fails. Neither release waits for live work.

The disk-pressure pass (``pressure_snapshot_release``; a flag of its own, never together with
``release_room_pin``) may also release that newest pre-migration snapshot, and nothing else a
room prune may release, under the same conditions: the transition floor holds at least two
distinct verified full bundles, one of them of this release's schema, every current-schema
bundle on disk verifies, the plan deletes nothing else, nothing is live, and apply re-hashes
all of it. The one difference: like any disk-pressure deletion it may give partial relief
(``room_partial``), so it goes whenever real free space is below ``disk_free_min_bytes``, even
if freeing it does not reach that threshold.

Checkpoints: a deploy that changes no schema leaves ``backup-<stamp>/checkpoint-manifest.json``
(ADR 0297), a record of the database's shape and not a copy of it. It is listed with kind
``checkpoint``, never as a backup: it fills no floor, counts toward no minimum and is never
verified as restorable. The newest ``checkpoint_keep`` stay; ``prune_checkpoints`` removes older
ones with their config copies. The scheduled backup pass calls it, under the same permission as
its backup prune. A plan only reports checkpoints (always ``keep``).
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.recovery import MAX_MANIFEST_BYTES as _MAX_BUNDLE_MANIFEST_BYTES
from tessera_control.recovery import bundle_hold
from tessera_control.storage_retention_models import (
    MIN_KEEP,
    Candidate,
    RetentionPolicy,
    is_reserved_backup_name,
)
from tessera_control.storage_retention_pacing import (
    current_memo,
    deleting_marker,
    hide,
    live_now,
    paced_chunks,
    remove_tree,
)
from tessera_control.storage_retention_verify_cache import (
    FingerprintError,
    VerifyCache,
    fingerprint,
)

log = logging.getLogger(__name__)
MANIFEST_NAME = "manifest.json"
SNAPSHOT_NAME = "snapshot.sqlite3"
# The deploy-upgrade command's pre-migration snapshot (an older schema `tessera backup` refuses):
# snapshot.sqlite3 plus this manifest, restored by putting the database back, not by `restore`.
SNAPSHOT_MANIFEST_NAME = "snapshot-manifest.json"
SNAPSHOT_KIND = "pre-migration-snapshot"
# The deploy-upgrade command's schema-unchanged checkpoint: a record, never a copy (ADR 0297).
CHECKPOINT_MANIFEST_NAME = "checkpoint-manifest.json"
CHECKPOINT_MANIFEST_KIND = "schema-unchanged-checkpoint"
CHECKPOINT_KIND = "checkpoint"  # the listed candidate's kind; never "backup"
KEEP_CHECKPOINTS = 5  # newest kept, unless the policy has a ``backup_keep_checkpoints``
CHECKPOINT_KEPT = "keep_checkpoints"
CHECKPOINT_BEYOND = "beyond_keep_checkpoints"
COMPANION_SUFFIX = "-configs"  # config copies the deploy-upgrade command keeps beside a backup
_SNAPSHOT_STAMP = re.compile(r"^backup-(\d{8}T\d{6}Z)$")
_MAX_MANIFEST_BYTES = 1 << 20
# Sentinel "path" of the one skipped entry reported when the backup root itself is unreadable.
ROOT_UNREADABLE_PATH = "."
_HEX64 = re.compile(r"[0-9a-f]{64}")
_BACKUP_ID = re.compile(r"[0-9a-f]{32}")
_EXTRA_SERIES = re.compile(r"^backup-extra(\d{1,4})-\d{8}T\d{6}Z$")
MAIN_SERIES = "control"
ROLLBACK_KEEP_PER_SCHEMA = 3  # newest verified rollback points kept per schema version
UNRESTORABLE_KIND = "unrestorable_backup"
UNRESTORABLE_QUIET = timedelta(hours=24)  # never touch a directory something may still be writing
MIN_RESTORABLE_FOR_REMOVAL = 2  # the operator's standing rule for removing unrestorable backups
TRANSITION_FLOOR = 2  # distinct verified bundles the migration transition keeps, at least
TRANSITION = "transition_floor"  # the keep reason of a bundle the transition floor relies on
STRICT, ROLLBACK = "strict", "rollback"  # kinds of verification (cache and pass memo keys)
TRANSITION_BLOCKED = (  # the plan note while a current-schema backup on disk is corrupt
    "migration transition not used: a current-schema backup fails verification (corrupt, "
    "incomplete or its database file unreadable), so the strict floor applies; replace or "
    "remove that backup"
)
TRANSITION_UNCHECKED = (  # the plan note when a current-schema backup could not be checked
    "a current-schema backup could not be fully checked (a read or time-limit failure while "
    "its files are present and readable); it is kept and not counted, and the migration "
    "transition continues"
)
# The scheduled room prune's release of an older full bundle's pin (receipt value, and
# the extra reason on the deletion that used it).
PIN_RELEASED = "older_full_for_room"
PIN_RELEASED_REASON = (  # in the migration transition
    "an older-schema full backup older than the floor was removed to make room for a "
    "current-schema backup; a verified current-schema backup and another verified full backup "
    "remain (a pre-migration snapshot never counts for either)"
)
PIN_RELEASED_STRICT_REASON = (  # after the transition: the strict floor holds
    "an older-schema full backup kept as a rollback point was removed to make room for a "
    "current-schema backup; the strict floor holds: at least two verified current-schema "
    "backups remain"
)
# The disk-pressure prune's deletion, once the strict floor holds, of an older-schema full bundle
# beyond the rollback points kept per schema (the extra reason on each such deletion; ADR 0352).
OLDER_BEYOND_PINS = "older_full_beyond_rollback_points"
# The scheduled room prune's release, in the transition before any current-schema backup, of an
# older full bundle whose schema is older than every floor bundle's (receipt value, and the
# extra reason on the deletion that used it).
SUPERSEDED_RELEASED = "superseded_rollback_for_room"
SUPERSEDED_RELEASED_REASON = (
    "an older-schema full backup kept as the rollback point of an earlier release was removed "
    "to make room for a current-schema backup: at least two verified full backups of a newer "
    "schema remain, and it was older than all of them"
)
# The scheduled room prune's release, once the strict floor holds, of current-schema backups
# older than that floor (receipt value, and the extra reason on each deletion that used it).
CURRENT_RELEASED = "current_beyond_floor_for_room"
CURRENT_RELEASED_REASON = (
    "current-schema backups older than the floor were removed, oldest first, to make room for "
    "a new backup: the floor's verified current-schema backups (at least two, re-checked right "
    "before deletion) and the newest backup remain"
)
# The scheduled room prune's, or the disk-pressure pass's, release of the newest pre-migration
# snapshot (receipt value, and the extra reason on the deletion that used it), and its plain
# reasons.
SNAPSHOT_RELEASED = "snapshot_for_room"
SNAPSHOT_RELEASED_REASON = (
    "the deploy's pre-migration snapshot was removed to make room for a current-schema backup: "
    "at least two verified full backups remain and no campaign work was live; rollback to the "
    "state before the migration is now only to those full backups"
)
SNAPSHOT_RELEASED_PRESSURE_REASON = (  # the disk-pressure pass's release of the same snapshot
    "the deploy's pre-migration snapshot was removed under disk pressure: "
    "at least two verified full backups remain and no campaign work was live; rollback to the "
    "state before the migration is now only to those full backups"
)
SNAPSHOT_DEFERRED_LIVE = "snapshot_release_deferred_live"
SNAPSHOT_DEFERRED_LIVE_REASON = (
    "the pre-migration snapshot is kept: campaign work or an execution lease is live (or could "
    "not be read); a later pass releases it when nothing is live"
)
SNAPSHOT_KEPT = "snapshot_release_refused"
SNAPSHOT_KEPT_REASON = (
    "the pre-migration snapshot is kept: fewer than two verified full backups would remain"
)
SNAPSHOT_KEPT_NO_CURRENT_REASON = (
    "the pre-migration snapshot is kept: no verified full backup of this release's schema "
    "exists yet"
)


class BackupRetentionError(Exception):
    """A backup bundle failed verification; nothing was deleted.

    ``category`` says what kind of failure it was, which only the explicit unrestorable removal
    reads: ``content`` (the bytes are wrong: a digest, integrity, metadata or missing-object
    failure, or a manifest that does not parse), ``schema`` (an intact backup of another
    schema version, which an older or newer release could restore) or ``unknown`` (anything
    else, including every read, permission, lock, size-bound or time-limit error). Only a
    ``content`` failure is ever a reason to remove a backup."""

    def __init__(self, message: str, category: str = "unknown") -> None:
        super().__init__(message)
        self.category = category


CONTENT, SCHEMA, UNKNOWN = "content", "schema", "unknown"
# Restore's own fixed refusal texts (recovery.py) that mean the bundle's bytes are wrong.
_CONTENT_REFUSALS = {
    "Backup changed while it was being verified.",  # snapshot digest or size mismatch
    "Backup metadata does not match its manifest.",
    "Backup database integrity validation failed.",
    "Backup checksum or metadata is invalid.",  # schema version is checked before restore runs
    "Recovery artifact object size does not match its declaration.",
    "Recovery artifact object checksum does not match its declaration.",
}
# Texts that are content failures only when caused by the right underlying error.
_MISSING_OBJECT = "Recovery artifact object is missing or unsafe."
_MANIFEST_INVALID = "Backup manifest is invalid."
_DATABASE_INVALID = "Backup database validation failed."
# An intact backup of a schema this release does not hold.
_SCHEMA_REFUSALS = {
    "Backup schema does not match supported control tables.",
    "Backup database schema or recovery state is unsupported.",
}


def _restore_refusal(error: Exception) -> BackupRetentionError:
    """Classify restore's refusal; the reason names restore's own fixed text, never a path."""
    message = str(error)
    cause = error.__cause__
    if message in _CONTENT_REFUSALS:
        category = CONTENT
    elif message == _MISSING_OBJECT:
        category = CONTENT if isinstance(cause, FileNotFoundError) else UNKNOWN
    elif message == _MANIFEST_INVALID:
        # Only bytes that do not parse (JSON or UTF-8) are wrong content. Without a cause restore
        # is refusing a format or key set it does not know, which a newer release may write.
        category = CONTENT if isinstance(cause, ValueError) else UNKNOWN
    elif message == _DATABASE_INVALID:
        content = isinstance(cause, sqlite3.DatabaseError) and not isinstance(
            cause, sqlite3.OperationalError
        )
        category = CONTENT if content else UNKNOWN
    elif message in _SCHEMA_REFUSALS:
        category = SCHEMA
    else:
        category = UNKNOWN  # time limit, size bound, unsafe or unexpected layout, ...
    if category == SCHEMA:
        return BackupRetentionError(f"schema mismatch (not corruption): {message[:160]}", SCHEMA)
    return BackupRetentionError(f"restore would reject it: {message[:200]}", category)


def series_of(name: str) -> str:
    """Which keep-last series a backup directory belongs to (see the module docstring)."""
    match = _EXTRA_SERIES.fullmatch(name)
    return f"extra{int(match.group(1))}" if match else MAIN_SERIES


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)


def _read_regular(path: Path, limit: int | None = None) -> bytes:
    """Read a regular file without following a symlink at the final component."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise BackupRetentionError("not a regular file")
        return handle.read() if limit is None else handle.read(limit + 1)


def _hash_regular(path: Path) -> tuple[int, str]:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    digest = hashlib.sha256()
    size = 0
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise BackupRetentionError("not a regular file")
        for chunk in paced_chunks(handle):
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def _snapshot_manifest(directory: Path) -> dict[str, Any]:
    """The pre-migration snapshot format, normalized to the fields a bundle manifest has.

    It records no id or time, so the id is the digest's first 32 hex digits and the time is the
    stamp in the directory name (``backup-YYYYmmddTHHMMSSZ``), else the manifest file's mtime."""
    encoded = _read_regular(directory / SNAPSHOT_MANIFEST_NAME, _MAX_MANIFEST_BYTES)
    if len(encoded) > _MAX_MANIFEST_BYTES:
        raise BackupRetentionError("manifest too large")
    raw = json.loads(encoded)
    if not isinstance(raw, dict) or raw.get("kind") != SNAPSHOT_KIND:
        raise BackupRetentionError("snapshot manifest is not a pre-migration snapshot")
    digest, size, schema = raw.get("sha256"), raw.get("bytes"), raw.get("schema_version")
    if (
        not isinstance(digest, str)
        or not _HEX64.fullmatch(digest)
        or type(size) is not int
        or size < 1
        or type(schema) is not int
        or schema < 1
    ):
        raise BackupRetentionError("snapshot manifest fields are invalid")
    match = _SNAPSHOT_STAMP.fullmatch(directory.name)
    if match:
        created = datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    else:
        created = datetime.fromtimestamp((directory / SNAPSHOT_MANIFEST_NAME).lstat().st_mtime, UTC)
    return {
        "format": "pre_migration_snapshot",
        "backup_id": digest[:32],
        "sha256": digest,
        "size": size,
        "schema_version": schema,
        "created_at": created.isoformat().replace("+00:00", "Z"),
    }


def _manifest(directory: Path) -> dict[str, Any]:
    try:
        return _bundle_manifest(directory)
    except FileNotFoundError:
        if (directory / SNAPSHOT_MANIFEST_NAME).exists():
            return _snapshot_manifest(directory)
        raise


def _bundle_manifest(directory: Path) -> dict[str, Any]:
    # A bundle manifest is the one recovery writes, so it has recovery's bound (ADR 0265).
    encoded = _read_regular(directory / MANIFEST_NAME, _MAX_BUNDLE_MANIFEST_BYTES)
    if len(encoded) > _MAX_BUNDLE_MANIFEST_BYTES:
        raise BackupRetentionError("manifest too large")
    manifest = json.loads(encoded)
    if not isinstance(manifest, dict):
        raise BackupRetentionError("manifest is not an object")
    backup_id, digest, size = (
        manifest.get("backup_id"),
        manifest.get("sha256"),
        manifest.get("size"),
    )
    created = manifest.get("created_at")
    if (
        not isinstance(backup_id, str)
        or not _BACKUP_ID.fullmatch(backup_id)
        or not isinstance(digest, str)
        or not _HEX64.fullmatch(digest)
        or type(size) is not int
        or size < 1
        or not isinstance(created, str)
        or not 1 <= len(created) <= 64
    ):
        raise BackupRetentionError("manifest fields are invalid")
    _parse_time(created)
    return manifest


def _verify_restorable(directory: Path, manifest: dict[str, Any]) -> None:
    """Pass only what `tessera restore` would accept (its own validation, object digests too).

    Never cached: the content is hashed on every call. Planning and the sweep may go through
    ``_verify_cached`` instead; every check that guards a deletion calls this directly, so a
    bundle that rotted (even keeping its size and modification time) can never cause the last
    restorable backup to be deleted."""
    from tessera_control import recovery

    if manifest.get("format") == "pre_migration_snapshot":
        _verify_snapshot(directory, manifest)
        return
    format_version = manifest.get("format_version")
    if format_version not in readable_formats():
        raise _unknown_format(format_version)
    if set(manifest) != _manifest_keys(format_version):
        raise BackupRetentionError(
            "schema mismatch (not corruption): manifest fields differ from this release's "
            f"format {format_version}",
            SCHEMA,
        )
    schema = manifest.get("schema_version")
    if type(schema) is int and schema != LATEST_SCHEMA_VERSION:
        raise BackupRetentionError(
            f"schema mismatch (not corruption): backup schema {schema}, "
            f"this release {LATEST_SCHEMA_VERSION}",
            SCHEMA,
        )
    try:
        checked = recovery.verify_restorable(directory)
    except recovery.StoreError as error:
        raise _restore_refusal(error) from error
    except sqlite3.OperationalError as error:  # locked, unopenable, interrupted: no verdict
        raise BackupRetentionError(f"restore would reject it: {_why(error)}") from error
    except sqlite3.DatabaseError as error:  # malformed database file
        raise BackupRetentionError(f"restore would reject it: {_why(error)}", CONTENT) from error
    except (sqlite3.Error, OSError, ValueError, KeyError) as error:
        raise BackupRetentionError(f"restore would reject it: {_why(error)}") from error
    if checked["backup_id"] != manifest["backup_id"] or checked["sha256"] != manifest["sha256"]:
        raise BackupRetentionError("manifest changed during verification")


_LEGACY_MANIFEST_KEYS = frozenset(
    {
        "backup_id",
        "created_at",
        "event_watermark",
        "format_version",
        "schema_version",
        "sha256",
        "size",
    }
)


def readable_formats() -> tuple[int, ...]:
    """Every ``tessera backup`` format this release restores (recovery's ``_read_manifest``)."""
    from tessera_control import recovery

    return (
        recovery.LEGACY_BACKUP_FORMAT_VERSION,
        recovery.BACKUP_FORMAT_VERSION,
        recovery.BACKUP_REFS_FORMAT_VERSION,
    )


def _unknown_format(format_version: Any) -> BackupRetentionError:
    shown = format_version if type(format_version) is int else type(format_version).__name__
    *first, last = readable_formats()
    return BackupRetentionError(
        f"schema mismatch (not corruption): backup format {shown}, this release reads "
        f"{', '.join(map(str, first))} and {last}",
        SCHEMA,
    )


def _manifest_keys(format_version: int) -> frozenset[str]:
    """The manifest keys restore requires for this format (recovery's ``_read_manifest``)."""
    from tessera_control import recovery

    if format_version == recovery.BACKUP_REFS_FORMAT_VERSION:
        return _LEGACY_MANIFEST_KEYS | {"objects", "legacy_artifact_ids", "remote_refs"}
    if format_version == recovery.BACKUP_FORMAT_VERSION:
        return _LEGACY_MANIFEST_KEYS | {"objects", "legacy_artifact_ids"}
    return _LEGACY_MANIFEST_KEYS


def _verify_mode(manifest: dict[str, Any], rollback: bool) -> str:
    """``ROLLBACK`` for an older-schema ``tessera backup`` bundle when the caller accepts
    rollback points (the migration transition), else ``STRICT`` (restore's own validation; a
    pre-migration snapshot's check already accepts an older schema)."""
    from tessera_control.storage_retention_rollback import is_older_bundle

    return ROLLBACK if rollback and is_older_bundle(manifest, LATEST_SCHEMA_VERSION) else STRICT


def _verify_by_mode(directory: Path, manifest: dict[str, Any], mode: str) -> None:
    if mode == ROLLBACK:
        from tessera_control.storage_retention_rollback import verify_older_schema

        verify_older_schema(directory, manifest, LATEST_SCHEMA_VERSION)
        return
    _verify_restorable(directory, manifest)


def _cache_tag(mode: str) -> str:
    """What a remembered verification stands for: its kind, and this release's schema and
    backup format versions. Another release (a migration) or kind never reads the entry."""
    formats = ",".join(map(str, readable_formats()))
    return f"{mode}:schema={LATEST_SCHEMA_VERSION}:formats={formats}"


def _verify_fresh(directory: Path, manifest: dict[str, Any], mode: str = STRICT) -> None:
    """``_verify_restorable`` (or the rollback check), at most once per retention pass for an
    unchanged bundle.

    Inside ``storage_retention_pacing.verification_pass`` a bundle this pass already hashed in
    full (same name, manifest digest, on-disk identity and kind of check) is not hashed again;
    the verify cache is never consulted, so every answer is a verification made in this pass."""
    memo = current_memo()
    if memo is None:
        _verify_by_mode(directory, manifest, mode)
        return
    memo.verify(directory, manifest, lambda: _verify_by_mode(directory, manifest, mode), mode)


def _verify_cached(
    directory: Path, manifest: dict[str, Any], cache: VerifyCache | None, mode: str = STRICT
) -> None:
    """``_verify_fresh``, answered from the cache when this exact bundle verified recently by
    the same kind of check under this release's schema and formats.

    A success is remembered only when the bundle's identity was the same before and after the
    hash, so a bundle changed while it was read is never remembered."""
    if cache is None:
        _verify_fresh(directory, manifest, mode)
        return
    try:
        before = fingerprint(directory)
    except FingerprintError:
        _verify_fresh(directory, manifest, mode)
        return
    tag = _cache_tag(mode)
    if cache.hit(directory.name, before, manifest, tag=tag):
        return
    _verify_fresh(directory, manifest, mode)
    try:
        after = fingerprint(directory)
    except FingerprintError:
        return
    if after == before:
        cache.record(directory.name, before, manifest, tag=tag)


def _verify_snapshot(directory: Path, manifest: dict[str, Any]) -> None:
    """A pre-migration snapshot is restorable when it is exactly the two recorded files, the
    database matches its recorded size and digest, and SQLite reads it (read-only, in place)
    at the schema version the manifest names."""
    with os.scandir(directory) as entries:
        names = {entry.name for entry in entries}
    if names != {SNAPSHOT_NAME, SNAPSHOT_MANIFEST_NAME}:
        raise BackupRetentionError("snapshot directory holds unexpected files")
    size, digest = _hash_regular(directory / SNAPSHOT_NAME)
    if size != manifest["size"] or digest != manifest["sha256"]:
        raise BackupRetentionError("snapshot does not match its manifest", CONTENT)
    try:
        connection = sqlite3.connect(
            # immutable: a snapshot taken from a WAL-mode database keeps the WAL header, and a
            # plain read-only open would create -wal/-shm files inside the backup (breaking it).
            (directory / SNAPSHOT_NAME).absolute().as_uri() + "?mode=ro&immutable=1",
            uri=True,
            timeout=1,
        )
        try:
            if connection.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise BackupRetentionError("snapshot database failed its integrity check", CONTENT)
            rows = connection.execute("SELECT schema_version FROM schema_meta").fetchall()
        finally:
            connection.close()
    except sqlite3.Error as error:
        malformed = isinstance(error, sqlite3.DatabaseError) and not isinstance(
            error, sqlite3.OperationalError
        )
        raise BackupRetentionError(
            f"snapshot database unreadable: {type(error).__name__}",
            CONTENT if malformed else UNKNOWN,
        ) from error
    if rows != [(manifest["schema_version"],)]:
        raise BackupRetentionError("snapshot schema version does not match its manifest", CONTENT)
    if manifest["schema_version"] > LATEST_SCHEMA_VERSION:
        raise BackupRetentionError(
            "schema mismatch (not corruption): snapshot schema is newer than this release",
            SCHEMA,
        )


_COMPANION_CONTENT = re.compile(r"^config-\d+\.json$")


def _plain_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)


def _companion(root: Path, name: str) -> Path | None:
    """The config-copies directory the deploy-upgrade command keeps beside a backup, else None.

    Only for a backup named ``backup-<stamp>``, and only a plain directory (no symlink) that holds
    nothing but regular ``config-<n>.json`` files: anything else is not touched with the backup."""
    if not _SNAPSHOT_STAMP.fullmatch(name):
        return None
    path = root / (name + COMPANION_SUFFIX)
    try:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode):
            return None
        with os.scandir(path) as entries:
            for entry in entries:
                item = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(item.st_mode) or not _COMPANION_CONTENT.fullmatch(entry.name):
                    return None
    except OSError:
        return None
    return path


def _checkpoint(root: Path, name: str) -> Candidate:
    """One checkpoint directory as a ``checkpoint`` candidate (decision "keep"): exactly the
    manifest ``deploy_upgrade.take_checkpoint`` writes, and nothing else. Its digest is the
    manifest file's. Raises ``FileNotFoundError`` when it has no such manifest."""
    directory = root / name
    path = directory / CHECKPOINT_MANIFEST_NAME
    encoded = _read_regular(path, _MAX_MANIFEST_BYTES)
    if len(encoded) > _MAX_MANIFEST_BYTES:
        raise BackupRetentionError("manifest too large")
    raw = json.loads(encoded)
    if (
        not isinstance(raw, dict)
        or raw.get("kind") != CHECKPOINT_MANIFEST_KIND
        or type(raw.get("schema_version")) is not int
    ):
        raise BackupRetentionError("checkpoint manifest is not a deploy checkpoint")
    with os.scandir(directory) as entries:
        if {entry.name for entry in entries} != {CHECKPOINT_MANIFEST_NAME}:
            raise BackupRetentionError("checkpoint directory holds unexpected files")
    match = _SNAPSHOT_STAMP.fullmatch(name)
    if match:
        created = datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    else:
        created = datetime.fromtimestamp(path.lstat().st_mtime, UTC)
    size = _tree_bytes(directory)
    companion = _companion(root, name)
    if companion is not None:
        size += _tree_bytes(companion)
    digest = hashlib.sha256(encoded).hexdigest()
    return Candidate(
        kind=CHECKPOINT_KIND,  # type: ignore[arg-type]
        ref=digest[:32],
        path=name,
        size_bytes=size,
        sha256=digest,
        created_at=created.isoformat().replace("+00:00", "Z"),
        decision="keep",
    )


def checkpoint_keep(policy: Any) -> int:
    """How many of the newest checkpoints stay (never fewer than one)."""
    value = getattr(policy, "backup_keep_checkpoints", None)
    return max(value, 1) if type(value) is int else KEEP_CHECKPOINTS


def select_checkpoints(entries: list[Candidate], keep: int) -> list[Candidate]:
    """The checkpoints among ``entries``, newest first: the newest ``keep`` kept, the rest
    selected. Only a deploy's own ``backup-<stamp>`` name counts or is ever selected; one a
    person renamed is kept."""
    ordered = sorted(
        (c for c in entries if c.kind == CHECKPOINT_KIND),
        key=lambda c: (_parse_time(c.created_at), c.path),
        reverse=True,
    )
    out: list[Candidate] = []
    kept = 0
    for entry in ordered:
        if not _SNAPSHOT_STAMP.fullmatch(entry.path):
            out.append(replace(entry, decision="keep", reasons=["renamed"]))
        elif kept < keep:
            kept += 1
            out.append(replace(entry, decision="keep", reasons=[CHECKPOINT_KEPT]))
        else:
            out.append(replace(entry, decision="delete", reasons=[CHECKPOINT_BEYOND]))
    return out


def delete_checkpoint(root: Path, candidate: Candidate) -> dict[str, Any]:
    """Remove one selected checkpoint and its config copies. Raises and deletes nothing unless
    it is a plain direct child, unchanged since it was listed, and whatever is beside it under
    the companion name is only config copies."""
    name = candidate.path
    if candidate.kind != CHECKPOINT_KIND or candidate.decision != "delete":
        raise BackupRetentionError("not a checkpoint selected for deletion")
    if not _SNAPSHOT_STAMP.fullmatch(name):
        raise BackupRetentionError("not a deploy checkpoint name")
    directory = root / name
    if not _plain_dir(directory) or directory.resolve().parent != root.resolve():
        raise BackupRetentionError("checkpoint is not a plain direct child of the backup root")
    try:
        found = _checkpoint(root, name)
    except (OSError, ValueError) as error:
        raise BackupRetentionError(f"checkpoint is unreadable: {_why(error)}") from error
    if found.sha256 != candidate.sha256:
        raise BackupRetentionError("checkpoint changed since it was listed")
    companion = _companion(root, name)
    if companion is None and os.path.lexists(root / (name + COMPANION_SUFFIX)):
        raise BackupRetentionError("the config copies beside the checkpoint hold other files")
    # Config copies first: if this stops half way the checkpoint is still listed, so the next
    # pass finishes, and no config copies are left without an owner.
    if companion is not None:
        shutil.rmtree(companion)
    shutil.rmtree(directory)  # does not follow symlinks
    return {"path": name, "size_bytes": found.size_bytes, "sha256": found.sha256}


def prune_checkpoints(root: Path, policy: Any, *, apply: bool) -> dict[str, Any] | None:
    """Remove the checkpoints beyond the newest ``checkpoint_keep``; ``None`` when there is none
    to remove. ``apply=False`` only counts them. The caller holds the retention pass lock and
    has decided that the policy lets it prune. One refusal never stops the rest."""
    entries, _ = list_backups(root, verify=False)
    keep = checkpoint_keep(policy)
    doomed = [c for c in select_checkpoints(entries, keep) if c.decision == "delete"]
    if not doomed:
        return None
    result: dict[str, Any] = {"keep": keep, "deleted": [], "failed": [], "bytes_freed": 0}
    if not apply:
        return {**result, "would_delete": len(doomed)}
    for candidate in doomed:
        try:
            removed = delete_checkpoint(root, candidate)
        except (OSError, BackupRetentionError) as error:
            result["failed"].append({"path": candidate.path, "reason": _why(error)})
            continue
        result["deleted"].append(removed)
        result["bytes_freed"] += removed["size_bytes"]
    return result


def _tree_bytes(directory: Path) -> int:
    total = 0
    stack = [directory]
    while stack:
        with os.scandir(stack.pop()) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    stack.append(Path(entry.path))
                elif stat.S_ISREG(info.st_mode):
                    total += info.st_size
    return total


def _size_note(directory: Path) -> dict[str, int]:
    """``size_bytes`` of a directory no rule tracks, or nothing when it cannot be read."""
    try:
        return {"size_bytes": _tree_bytes(directory)}
    except OSError:
        return {}


def list_backups(
    root: Path, *, verify: bool = True, cache: VerifyCache | None = None
) -> tuple[list[Candidate], list[dict[str, Any]]]:
    """Return bundles (decision "keep") and skipped children with a reason.

    With ``verify`` (the default) every bundle is checked with restore's own validation,
    reading all its bytes unless ``cache`` remembers it unchanged; without it only the manifest
    is read (cheap, for ``plan_backups``, which verifies just the bundles whose verdict
    matters). A child with no manifest also carries its ``size_bytes``. A deploy's checkpoint is
    listed with kind ``checkpoint``, so anything that counts backups must look at ``kind``."""
    candidates: list[Candidate] = []
    skipped: list[dict[str, Any]] = []
    try:
        names = sorted(os.listdir(root))
    except OSError as error:
        return [], [
            {
                "path": ROOT_UNREADABLE_PATH,
                "reason": f"backup root unreadable: {type(error).__name__}",
            }
        ]
    for name in names:
        if is_reserved_backup_name(name):
            continue  # the platform's own quarantine and in-progress staging directories
        child = root / name
        try:
            info = child.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode):
            skipped.append({"path": name, "reason": "symlink"})
            continue
        if not stat.S_ISDIR(info.st_mode):
            continue
        if deleting_marker(child) is not None:
            continue  # a deletion in progress: never a backup (finished by the next pass)
        base = name[: -len(COMPANION_SUFFIX)]
        if name.endswith(COMPANION_SUFFIX) and _companion(root, base) and _plain_dir(root / base):
            continue  # config copies kept beside a backup: listed and removed with it
        try:
            manifest = _manifest(child)
        except FileNotFoundError:
            try:
                candidates.append(_checkpoint(root, name))
            except FileNotFoundError:
                skipped.append({"path": name, "reason": "no manifest", **_size_note(child)})
            except (OSError, ValueError, BackupRetentionError) as error:
                skipped.append(
                    {
                        "path": name,
                        "reason": f"manifest unreadable: {_why(error)}",
                        **_size_note(child),
                    }
                )
            continue
        except (OSError, ValueError, BackupRetentionError) as error:
            skipped.append({"path": name, "reason": f"manifest unreadable: {_why(error)}"})
            continue
        try:
            if verify:
                _verify_cached(child, manifest, cache)
            size = _tree_bytes(child)
            companion = _companion(root, name)
            if companion is not None:
                size += _tree_bytes(companion)
        except (OSError, BackupRetentionError) as error:
            skipped.append({"path": name, "reason": f"incomplete or unverified: {_why(error)}"})
            continue
        candidates.append(
            Candidate(
                kind="backup",
                ref=manifest["backup_id"],
                path=name,
                size_bytes=size,
                sha256=manifest["sha256"],
                created_at=manifest["created_at"],
                decision="keep",
            )
        )
    return candidates, skipped


def _why(error: Exception) -> str:
    """A reason safe to receipt: our own text, else the error type (and the errno name for an OS
    error, so a full disk reads ENOSPC rather than a bare OSError); never a path or message."""
    if isinstance(error, BackupRetentionError):
        return str(error)
    if isinstance(error, OSError) and error.errno in errno.errorcode:
        return f"{type(error).__name__} {errno.errorcode[error.errno]}"
    return type(error).__name__


def select_backups(
    entries: list[Candidate],
    policy: RetentionPolicy,
    *,
    now: datetime,
    free_bytes: Callable[[], int] | int,
    protected: frozenset[str] = frozenset(),
    rollback_points: frozenset[str] = frozenset(),
    transition: frozenset[str] = frozenset(),
    room_releasable: dict[str, str] | None = None,
    room_free: Callable[[], int] | int | None = None,
    room_partial: bool = False,
) -> list[Candidate]:
    """Return the entries, newest first, with decision and reasons set.

    ``room_releasable`` (the scheduled room prune, and for the snapshot alone the disk-pressure
    pass: name -> the release token) names kept
    bundles that are taken, oldest first, when everything else disk pressure took (reading
    ``free_bytes``) still leaves ``room_free`` below ``disk_free_min_bytes``, and only when
    taking them reaches it (otherwise none is taken). With ``room_partial`` (the disk-pressure
    pass) they are taken even when they do not reach it, as ordinary disk pressure does. Such
    a deletion carries the reasons
    ``disk_pressure`` and its token. They come after disk pressure only: in a strict plan
    ``free_bytes`` reads real free space, usually above the threshold, so disk pressure takes
    nothing and these releases (older full bundles, then current-schema backups older than the
    floor, oldest first) are what makes room.

    ``transition`` names (the migration transition's floor, see the module docstring) are kept
    with reason ``transition_floor`` and never taken by age, thinning or disk pressure.

    ``rollback_points`` names (verified pre-migration or old-schema bundles of the control
    database series) are kept with reason ``rollback_point`` and never taken by age, thinning
    or disk pressure.

    ``protected`` names (directory names) are kept with reason ``min_restorable`` and are never
    taken by disk pressure. With ``backup_keep_daily`` the control database series is thinned:
    the newest bundle of each of the newest N UTC days is kept, and anything else older than a
    day is selected as ``beyond_daily``."""
    ordered = sorted(
        (c for c in entries if c.kind == "backup"),
        key=lambda c: (_parse_time(c.created_at), c.ref),
        reverse=True,
    )
    floor = max(policy.backup_keep_last or 0, MIN_KEEP)
    floor_reason = ["keep_last"] if policy.backup_keep_last else ["min_keep"]
    daily = policy.backup_keep_daily
    day_seen: set[str] = set()
    decisions: list[tuple[str, list[str]]] = []
    pinned: set[int] = set()  # indexes disk pressure may never take
    seen: dict[str, int] = {}

    def day_of(entry: Candidate) -> str:
        return _parse_time(entry.created_at).date().isoformat()

    for index, entry in enumerate(ordered):
        series = series_of(entry.path)
        rank = seen.get(series, 0)
        seen[series] = rank + 1
        thin = daily is not None and series == MAIN_SERIES
        if entry.path in transition:
            decisions.append(("keep", [TRANSITION]))
            pinned.add(index)
        elif entry.path in rollback_points:
            decisions.append(("keep", ["rollback_point"]))
            pinned.add(index)
        elif rank < floor:  # the floor is per series: an extra backup never takes a main slot
            decisions.append(("keep", list(floor_reason)))
            pinned.add(index)
        elif entry.path in protected:
            decisions.append(("keep", ["min_restorable"]))
            pinned.add(index)
        elif policy.backup_max_age_days is not None and _parse_time(entry.created_at) < (
            now - timedelta(days=policy.backup_max_age_days)
        ):
            decisions.append(("delete", ["max_age"]))
            continue
        elif thin:
            day = day_of(entry)
            if day not in day_seen and len(day_seen) < (daily or 0):
                day_seen.add(day)
                decisions.append(("keep", ["keep_daily"]))
            elif _parse_time(entry.created_at) < now - timedelta(hours=24):
                decisions.append(("delete", ["beyond_daily"]))
            else:
                decisions.append(("keep", []))
            continue
        else:
            decisions.append(("keep", []))
            continue
        if thin and len(day_seen) < (daily or 0):
            day_seen.add(day_of(entry))  # a kept floor or protected bundle stands for its day
    threshold = policy.disk_free_min_bytes
    if threshold is not None:
        free = free_bytes() if callable(free_bytes) else free_bytes
        if free < threshold:
            freed = sum(
                ordered[i].size_bytes for i, (d, _) in enumerate(decisions) if d == "delete"
            )
            for index in range(len(ordered) - 1, -1, -1):
                if free + freed >= threshold:
                    break
                if decisions[index][0] == "keep" and index not in pinned:
                    decisions[index] = ("delete", ["disk_pressure"])
                    freed += ordered[index].size_bytes
    if threshold is not None and room_releasable and room_free is not None:
        room = room_free() if callable(room_free) else room_free
        freed = sum(ordered[i].size_bytes for i, (d, _) in enumerate(decisions) if d == "delete")
        picks: list[int] = []
        extra = 0
        for index in range(len(ordered) - 1, -1, -1):  # oldest first, only while still short
            if room + freed + extra >= threshold:
                break
            if ordered[index].path in room_releasable and decisions[index][0] == "keep":
                picks.append(index)
                extra += ordered[index].size_bytes
        # A room prune never releases what cannot make the backup fit; pressure takes any relief.
        if picks and (room_partial or room + freed + extra >= threshold):
            tokens = [room_releasable[ordered[i].path] for i in picks]
            planned = any(d == "delete" for d, _ in decisions)  # by count, not bytes
            taken = _snapshot_alone(tokens, planned)
            picks = [i for i, keep in zip(picks, taken, strict=True) if keep]
            for index in picks:
                token = room_releasable[ordered[index].path]
                decisions[index] = ("delete", ["disk_pressure", token])
    return [
        replace(entry, decision=decision, reasons=reasons)  # type: ignore[arg-type]
        for entry, (decision, reasons) in zip(ordered, decisions, strict=True)
    ]


def _snapshot_alone(tokens: list[str], others: bool) -> list[bool]:
    """Which room picks (their release tokens, oldest first) are taken. The current release's
    rollback point is kept whenever possible: the pre-migration snapshot is never released in
    a pass that deletes anything else (``others``: the plan already deletes something; or
    another room pick). Those deletions go this tick; a later tick may take the snapshot only
    if it alone is still needed and nothing else is releasable (GB-74 review S2)."""
    alone = not others and all(token == SNAPSHOT_RELEASED for token in tokens)
    return [alone or token != SNAPSHOT_RELEASED for token in tokens]


def delete_backup(root: Path, candidate: Candidate, *, rollback: bool = False) -> dict[str, Any]:
    """Re-verify the bundle, then remove it. Raises and deletes nothing on any mismatch.

    ``rollback`` (set by the caller only for a migration transition plan) lets an older-schema
    control database ``tessera backup`` bundle pass with the rollback integrity check; without
    it every bundle gets restore's own validation, which refuses an older schema.

    The manifest id and digest are always checked again. The full re-hash is skipped only when
    this retention pass already verified this exact bundle (same manifest digest and on-disk
    identity). Removal is stepwise: the manifest is renamed first (the bundle is no longer
    listed or restorable), then large files shrink in steps before the tree goes."""
    if candidate.kind != "backup":
        raise BackupRetentionError("not a backup candidate")
    name = candidate.path
    if not name or name in {".", ".."} or "/" in name or "\\" in name or os.sep in name:
        raise BackupRetentionError("backup path must be a direct child name")
    directory = root / name
    try:
        info = directory.lstat()
    except OSError as error:
        raise BackupRetentionError("backup directory is missing") from error
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise BackupRetentionError("backup is not a plain directory")
    if directory.resolve().parent != root.resolve():
        raise BackupRetentionError("backup is not a direct child of the backup root")
    with ExitStack() as stack:
        try:
            # A restore holds the bundle shared; it is never removed from under one.
            stack.enter_context(bundle_hold(directory, exclusive=True))
        except BlockingIOError:
            raise BackupRetentionError("backup is in use by a restore") from None
        try:
            manifest = _manifest(directory)
            if manifest["backup_id"] != candidate.ref or manifest["sha256"] != candidate.sha256:
                raise BackupRetentionError("manifest changed since planning")
            # An older-schema bundle is deleted only from a transition plan (the caller says
            # so); it must still pass its full integrity check.
            mode = _verify_mode(manifest, rollback and series_of(name) == MAIN_SERIES)
            memo = current_memo()
            if memo is None or not memo.verified(directory, manifest, mode):
                _verify_by_mode(directory, manifest, mode)
        except (OSError, ValueError) as error:
            raise BackupRetentionError(f"backup no longer verifies: {_why(error)}") from error
        companion = _companion(root, name)
        companion_bytes = _tree_bytes(companion) if companion is not None else 0
        live = live_now()
        hide(directory)  # under the exclusive hold: unlistable and unrestorable from here on
        remove_tree(directory, live=live)  # does not follow symlinks
    result = {
        "ref": candidate.ref,
        "path": name,
        "size_bytes": candidate.size_bytes,
        "sha256": candidate.sha256,
    }
    if companion is not None:
        # The backup is gone whatever happens next: say so, and say what happened to the copies.
        try:
            # The config copies kept beside this backup go with it (a few small files).
            shutil.rmtree(companion)
            result["companion"] = "removed"
        except OSError as error:
            result["companion"] = f"not removed: {_why(error)}"
            result["size_bytes"] = max(0, candidate.size_bytes - companion_bytes)
    return result


def finish_deleting(root: Path) -> list[str]:
    """Finish deletions a stopped pass left (a manifest renamed to ``*.deleting``); returns the
    names removed. Such a directory is never listed as a backup, so it holds no restore."""
    finished: list[str] = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return finished
    for name in names:
        if is_reserved_backup_name(name):
            continue
        directory = root / name
        if not _plain_dir(directory) or deleting_marker(directory) is None:
            continue
        companion = _companion(root, name)
        try:
            remove_tree(directory, live=live_now())
            if companion is not None:
                shutil.rmtree(companion)  # a few small config copies
        except OSError as error:
            log.warning("unfinished backup deletion not removed: %s", _why(error))
            continue
        finished.append(name)
    return finished


def verify_candidate(
    root: Path, candidate: Candidate, cache: VerifyCache | None = None, *, rollback: bool = False
) -> None:
    """Re-hash one listed bundle with restore's validation (or, with ``cache``, accept a recent
    verification of the unchanged bundle); raises if restore would reject it or if it is no
    longer the bundle that was listed. Deletion guards never pass a cache. With ``rollback`` an
    older-schema ``tessera backup`` bundle of the control database series gets the rollback
    integrity check instead (an extra series always gets restore's own validation)."""
    directory = root / candidate.path
    if candidate.path in {"", ".", ".."} or os.sep in candidate.path or directory.is_symlink():
        raise BackupRetentionError("backup is not a plain direct child")
    try:
        manifest = _manifest(directory)
        if manifest["backup_id"] != candidate.ref or manifest["sha256"] != candidate.sha256:
            raise BackupRetentionError("manifest changed since planning")
        rollback = rollback and series_of(candidate.path) == MAIN_SERIES
        _verify_cached(directory, manifest, cache, _verify_mode(manifest, rollback))
    except (OSError, ValueError) as error:
        raise BackupRetentionError(f"backup no longer verifies: {_why(error)}") from error


def plan_backups(
    root: Path,
    policy: RetentionPolicy,
    *,
    now: datetime,
    free_bytes: Callable[[], int] | int,
    cache: VerifyCache | None = None,
    verify_all_bundles: bool = False,
    min_restorable_main: int = 0,
    min_current_main: int = 0,
    disk_pressure: bool = False,
    transition_free_bytes: Callable[[], int] | None = None,
    release_room_pin: bool = False,
    pressure_snapshot_release: bool = False,
) -> tuple[list[Candidate], list[dict[str, str]]]:
    """Plan with bounded hashing: only bundles whose verdict matters are read in full.

    Those are the newest restorable bundles that fill each series' keep floor (they are what
    must survive) and every bundle selected for deletion (an unrestorable one is reported, never
    deleted). A bundle kept only because it is young or inside the keep window is not hashed.
    With ``cache``, a bundle that verified recently and has not changed is not hashed again.

    ``verify_all_bundles`` verifies every bundle (needed to find every unrestorable one), and
    ``min_restorable_main`` keeps verifying kept control database bundles, newest first, until
    that many kept ones are known to restore (or none is left to check).

    ``disk_pressure`` (the disk-pressure prunes only) also lets a strict plan whose floor holds
    see older-schema full bundles, checked with the rollback integrity check: the newest stay
    rollback points (``_pressure_pins``) and the rest are ordinary candidates, each deletion
    carrying the extra reason ``OLDER_BEYOND_PINS``. Without it they fail restore's check and
    are only reported (ADR 0352).

    ``min_current_main`` (the platform's own floor) walks the control database series newest
    first, verifying, and protects the newest that many current-schema ``tessera backup``
    bundles are kept with reason ``min_restorable``; every verified control database entry that
    is not a current-schema bundle is kept with reason ``rollback_point`` (never aged out,
    thinned or taken by disk pressure), the newest ``ROLLBACK_KEEP_PER_SCHEMA`` per schema version.

    In the migration transition (module docstring) the transition floor replaces that walk:
    older-schema bundles are checked with the rollback integrity check, the floor is kept with
    reason ``transition_floor`` and the extra rollback points with ``rollback_point``. This
    holds for every ``min_current_main``, 0 (a manual run) included. ``transition_free_bytes``
    (the scheduled pass's room reader) replaces ``free_bytes`` only in such a plan.
    ``release_room_pin`` (the scheduled pass's room prune only) lets such a plan release the
    pin of an older full bundle older than the floor (module docstring); a deletion that uses
    it carries the extra reason ``PIN_RELEASED``. It also lets the room prune take, as a last
    resort and only when nothing else makes room (``select_backups``' ``room_releasable``):
    in the transition the newest pre-migration snapshot (``SNAPSHOT_RELEASED``) while at least
    two verified full bundles form the floor and every current-schema bundle on disk verifies;
    outside it, once ``min_current_main`` current-schema bundles verify (the strict floor), the
    older-schema full bundles kept as rollback points (``PIN_RELEASED``; checked with the
    rollback integrity check) and then the current-schema bundles strictly older than the
    floor (``CURRENT_RELEASED``, only while every current-schema bundle on disk verifies). Read
    against ``transition_free_bytes`` when given; ordinary disk pressure still reads
    ``free_bytes`` (real free space).

    ``pressure_snapshot_release`` (the disk-pressure pass only) offers only the newest
    pre-migration snapshot of a transition plan (``SNAPSHOT_RELEASED``), under those same
    conditions, against ``free_bytes`` and with partial relief allowed (``room_partial``). It
    changes nothing outside the transition.
    """
    listed, skipped = list_backups(root, verify=verify_all_bundles, cache=cache)
    cheap = [c for c in listed if c.kind == "backup"]
    # Reported, never planned for deletion here: an apply has no step for a checkpoint, and the
    # scheduled pass removes the ones beyond the newest (``prune_checkpoints``).
    checkpoints = [
        replace(c, decision="keep") for c in select_checkpoints(listed, checkpoint_keep(policy))
    ]
    ordered = sorted(cheap, key=lambda c: (_parse_time(c.created_at), c.ref), reverse=True)
    floor = max(policy.backup_keep_last or 0, MIN_KEEP)
    # by directory name: copies of one bundle share a backup id
    verified: set[str] = {c.path for c in ordered} if verify_all_bundles else set()

    failed: set[str] = set()
    categories: dict[str, str] = {}  # why a bundle failed: content, schema or unknown
    rollback_ok = False  # set in the migration transition: older-schema bundles may count

    def probe(
        entry: Candidate, rollback: bool, ok: set[str], bad: set[str], notes: list[dict[str, str]]
    ) -> bool:
        if entry.path in ok:
            return True
        if entry.path in bad:
            return False
        try:
            verify_candidate(root, entry, cache, rollback=rollback)
        except (OSError, BackupRetentionError) as error:
            notes.append({"path": entry.path, "reason": f"restore would reject it: {_why(error)}"})
            bad.add(entry.path)
            categories[entry.path] = getattr(error, "category", UNKNOWN)
            return False
        ok.add(entry.path)
        return True

    older_ok: set[str] = set()  # older full bundles a strict disk-pressure plan may consider

    def check(entry: Candidate) -> bool:
        return probe(entry, rollback_ok or entry.path in older_ok, verified, failed, skipped)

    protected: set[str] = set()
    rollback: set[str] = set()
    rollback_count: dict[str, int] = {}
    transition_floor: set[str] = set()
    released: set[str] = set()
    room: dict[str, str] = {}  # last-resort releases for room (select_backups)
    room_free: Callable[[], int] | int | None = None
    found = _plan_transition(
        root,
        ordered,
        max(min_current_main, TRANSITION_FLOOR),
        verified,
        failed,
        probe,
        skipped,
        categories,
        release=release_room_pin,
        snapshot_release=pressure_snapshot_release,
    )
    if found is not None and transition_free_bytes is not None:
        free_bytes = transition_free_bytes
    if found is not None:
        rollback_ok = True
        transition_floor, rollback, checked, released, room = found
        skipped += checked
        room_free = free_bytes
    elif min_current_main > 0:
        counted: set[str] = set()
        older_full: list[Candidate] = []  # released for room only once the strict floor holds
        for entry in ordered:
            if series_of(entry.path) != MAIN_SERIES:
                continue
            current = is_current_bundle(root, entry)
            if not current and (release_room_pin or disk_pressure) and _older_full(root, entry):
                older_full.append(entry)
                continue
            if not current:
                # a verified pre-migration or old-schema bundle is a rollback point: the
                # platform never deletes it, up to the newest ROLLBACK_KEEP_PER_SCHEMA per
                # schema version (older ones are ordinary candidates)
                key = _rollback_schema_key(root, entry)
                if rollback_count.get(key, 0) < ROLLBACK_KEEP_PER_SCHEMA and check(entry):
                    rollback.add(entry.path)
                    rollback_count[key] = rollback_count.get(key, 0) + 1
                continue
            if len(counted) >= min_current_main:
                continue
            if not check(entry):
                continue
            protected.add(entry.path)
            counted.add(entry.ref)
        floor_met = len(counted) >= min_current_main
        if floor_met and disk_pressure and not release_room_pin:
            older_ok.update(e.path for e in older_full)
            rollback |= _pressure_pins(root, older_full, rollback_count, check)
            older_full = []  # the pins are kept; the rest are ordinary candidates below
        for entry in older_full:
            if floor_met:
                # The strict floor holds: the pins end for room. An older full bundle is kept as
                # a rollback point but may go, oldest first, when nothing else makes room.
                if probe(entry, True, verified, failed, skipped):
                    rollback.add(entry.path)
                    room[entry.path] = PIN_RELEASED
                continue
            key = _rollback_schema_key(root, entry)  # as without the room prune
            if rollback_count.get(key, 0) < ROLLBACK_KEEP_PER_SCHEMA and check(entry):
                rollback.add(entry.path)
                rollback_count[key] = rollback_count.get(key, 0) + 1
        if floor_met and release_room_pin and protected:
            # The strict floor holds: current-schema backups older than it may go for room too,
            # oldest first, only as much as the new backup needs, and only while every
            # current-schema backup on disk verifies (a rotted one blocks, as before).
            room.update(_current_beyond_floor(root, ordered, protected, check))
        if room:
            room_free = transition_free_bytes if transition_free_bytes is not None else free_bytes

    groups: dict[str, list[Candidate]] = {}
    for entry in ordered:
        groups.setdefault(series_of(entry.path), []).append(entry)
    pool: list[Candidate] = []
    for entries in groups.values():
        restorable: list[Candidate] = []
        stop = len(entries)
        for index, entry in enumerate(entries):  # newest first until the floor is filled
            if len(restorable) >= floor:
                stop = index
                break
            if check(entry):
                restorable.append(entry)
        pool += restorable + entries[stop:]
    pool = [c for c in pool if c.path not in failed]
    frozen = frozenset(protected)
    frozen_rollback = frozenset(rollback)
    frozen_transition = frozenset(transition_floor)
    while True:
        result = select_backups(
            pool,
            policy,
            now=now,
            free_bytes=free_bytes,
            protected=frozen,
            rollback_points=frozen_rollback,
            transition=frozen_transition,
            room_releasable={
                p: t for p, t in room.items() if p in frozen_rollback or t == CURRENT_RELEASED
            },
            room_free=room_free,
            room_partial=pressure_snapshot_release,
        )
        unverified = [c for c in result if c.decision == "delete" and c.path not in verified]
        if not unverified and min_restorable_main:
            kept_main = [
                c for c in result if c.decision == "keep" and series_of(c.path) == MAIN_SERIES
            ]
            if distinct_backups([c for c in kept_main if c.path in verified]) < min_restorable_main:
                unverified = [c for c in kept_main if c.path not in verified][:1]
        if not unverified:
            # Bundles kept without being read in full say so; the timer's sweep checks them.
            return [
                replace(c, reasons=["unverified"])
                if c.decision == "keep" and not c.reasons and c.path not in verified
                else replace(c, reasons=[*c.reasons, PIN_RELEASED])
                if c.decision == "delete" and c.path in released
                else replace(c, reasons=[*c.reasons, OLDER_BEYOND_PINS])
                if c.decision == "delete" and c.path in older_ok
                else c
                for c in result
            ] + checkpoints, skipped
        for entry in unverified:
            if not check(entry):
                pool = [c for c in pool if c.path != entry.path]


def _pressure_pins(
    root: Path,
    older_full: list[Candidate],
    counts: dict[str, int],
    check: Callable[[Candidate], bool],
) -> set[str]:
    """The older full bundles (newest first) a strict disk-pressure plan keeps as rollback
    points: each schema's newest that verify, until the schema has ``ROLLBACK_KEEP_PER_SCHEMA``
    points (``counts`` holds the snapshots already kept), and always its newest full bundle, for
    which a database-only snapshot never stands in."""
    pins: set[str] = set()
    full: set[str] = set()  # schemas whose newest full bundle is kept
    for entry in older_full:
        key = _rollback_schema_key(root, entry)
        if key in full and counts.get(key, 0) >= ROLLBACK_KEEP_PER_SCHEMA:
            continue
        if check(entry):
            pins.add(entry.path)
            full.add(key)
            counts[key] = counts.get(key, 0) + 1
    return pins


def _current_beyond_floor(
    root: Path,
    ordered: list[Candidate],
    floor: set[str],
    check: Callable[[Candidate], bool],
) -> dict[str, str]:
    """Once the strict floor holds (``floor``: the newest verified current-schema bundles), the
    current-schema control database bundles strictly older than every floor bundle (never a
    copy of one), each mapped to ``CURRENT_RELEASED``. Every current-schema control database
    bundle on disk is checked; if any fails (corrupt, incomplete or unreadable) none is
    released."""
    main = [e for e in ordered if series_of(e.path) == MAIN_SERIES]
    kept = [e for e in main if e.path in floor]
    oldest = min(_parse_time(e.created_at) for e in kept)
    refs = {e.ref for e in kept}
    beyond = [e for e in main if e.path not in floor and is_current_bundle(root, e)]
    checked = [check(e) for e in beyond]  # every one checked: no short circuit
    if not all(checked):
        return {}
    return {
        e.path: CURRENT_RELEASED
        for e in beyond
        if e.ref not in refs and _older_than_floor(e.created_at, oldest)
    }


def _older_full(root: Path, entry: Candidate) -> bool:
    """An older-schema ``tessera backup`` bundle of the control database series (manifest
    only; never a pre-migration snapshot, never a newer or unstated schema)."""
    from tessera_control.storage_retention_rollback import is_older_bundle

    if series_of(entry.path) != MAIN_SERIES:
        return False
    try:
        return is_older_bundle(_manifest(root / entry.path), LATEST_SCHEMA_VERSION)
    except (OSError, ValueError, BackupRetentionError):
        return False


def _transition_view(
    root: Path, ordered: list[Candidate]
) -> tuple[list[Candidate], list[Candidate], dict[str, tuple[int | None, bool]]]:
    """The control database series split into current-schema and older-schema entries (newest
    first, from manifests alone), with each entry's (schema, is pre-migration snapshot). A
    newer schema, or one no manifest states, is in neither list: it never counts."""
    main = [e for e in ordered if series_of(e.path) == MAIN_SERIES]
    info: dict[str, tuple[int | None, bool]] = {}
    for entry in main:
        try:
            manifest = _manifest(root / entry.path)
            schema = manifest.get("schema_version")
            info[entry.path] = (
                schema if type(schema) is int else None,
                manifest.get("format") == "pre_migration_snapshot",
            )
        except (OSError, ValueError, BackupRetentionError):
            info[entry.path] = (None, False)
    current = [e for e in main if is_current_bundle(root, e)]
    older = [
        e
        for e in main
        if (schema := info[e.path][0]) is not None and 1 <= schema < LATEST_SCHEMA_VERSION
    ]
    return current, older, info


def _older_than_floor(created_at: str, oldest: datetime) -> bool:
    """The one comparison the transition plan and its apply guard share: only a bundle strictly
    older than every floor bundle may go. A tie (or a copy of a floor bundle) stays."""
    return _parse_time(created_at) < oldest


def _transition_pins(
    older: list[Candidate],
    floor: list[Candidate],
    info: dict[str, tuple[int | None, bool]],
    keep: Callable[[Candidate], bool],
) -> set[str]:
    """The rollback points kept beside the transition floor (full bundles only), each the
    newest that ``keep`` accepts (verifies): the newest pre-migration snapshot, an extra that
    never counts toward the floor; separately, the newest full ``tessera backup`` bundle of
    each older schema (a snapshot of that schema never stands in for it: it holds the database
    only); and every bundle not older than the oldest floor one (so every deletion is strictly
    older than the whole floor, ties and copies included)."""
    paths = {e.path for e in floor}
    oldest = min(_parse_time(e.created_at) for e in floor)
    pins: set[str] = set()
    snapshot_pinned = False
    full_schemas: set[int | None] = set()
    for entry in older:
        schema, snapshot = info[entry.path]
        wanted = (
            entry.path in paths
            or not _older_than_floor(entry.created_at, oldest)
            or (snapshot and not snapshot_pinned)
            or (not snapshot and schema not in full_schemas)
        )
        if not wanted or not keep(entry):
            continue
        if entry.path not in paths:
            pins.add(entry.path)
        if snapshot:
            snapshot_pinned = True
        else:
            full_schemas.add(schema)
    return pins


def _plan_transition(
    root: Path,
    ordered: list[Candidate],
    need: int,
    verified: set[str],
    failed: set[str],
    probe: Callable[..., bool],
    skipped: list[dict[str, str]],
    categories: dict[str, str],
    *,
    release: bool = False,
    snapshot_release: bool = False,
) -> tuple[set[str], set[str], list[dict[str, str]], set[str], dict[str, str]] | None:
    """The migration transition's (floor, rollback points, skip notes, released pins, last-resort
    room releases), or
    ``None`` when it does not apply: no older-schema control database bundle, ``need``
    current-schema bundles verify (the normal floor), a current-schema bundle on disk is corrupt
    (a ``content`` failure in ``categories``: the strict floor stays; ``TRANSITION_BLOCKED`` is
    noted in ``skipped``), or not even ``need`` distinct full bundles verify at all (the normal
    floor then refuses any deletion). The floor holds full ``tessera backup`` bundles only: a
    pre-migration snapshot never counts toward it (it may only be kept as a rollback point).
    A current-schema bundle that fails for another reason (a read or time-limit failure) is
    noted with ``TRANSITION_UNCHECKED`` and not counted.

    With ``release`` (the scheduled room prune), when the floor holds a verified current-schema
    bundle, the pins of older full bundles strictly older than the floor are released (returned
    as the fourth item); the floor's full bundles always remain. Also with ``release``, a
    pinned full bundle strictly older than the floor and of a schema older than every floor
    bundle's is returned as a room release (``SUPERSEDED_RELEASED``, fifth item; taken oldest
    first, so before the snapshot). Also with ``release``, the
    newest pre-migration snapshot kept as a rollback point is returned as a last-resort room
    release (``SNAPSHOT_RELEASED``, fifth item) when the floor holds at least ``need`` (2)
    distinct verified full bundles and every current-schema bundle on disk verified; with
    fewer verified full bundles ``SNAPSHOT_KEPT`` is noted instead. The snapshot is offered only
    while the floor holds a verified current-schema full bundle; without one
    ``SNAPSHOT_KEPT_NO_CURRENT_REASON`` is noted and it is never released. ``snapshot_release``
    (the disk-pressure pass) offers that snapshot under the same conditions and nothing else.

    A current-schema bundle whose files are incomplete or whose database file is missing or
    unreadable counts as corrupt here (it blocks), like a ``content`` failure.

    On ``None`` the verdicts made by restore's own validation (current-schema bundles and
    pre-migration snapshots) go into ``verified`` / ``failed`` and their notes into
    ``skipped``, so the strict walk never hashes them again; only the older-schema rollback
    verdicts, which the strict walk does not use, are dropped."""
    current, older, info = _transition_view(root, ordered)
    if not older:
        return None
    ok, bad = set(verified), set(failed)
    notes: list[dict[str, str]] = []
    floor: list[Candidate] = []
    refs: set[str] = set()
    rotten: list[str] = []
    unchecked: list[str] = []
    for entry in current:  # current-schema first; all of them, unless ``need`` verify
        if len(refs) >= need:
            break
        if probe(entry, True, ok, bad, notes):
            floor.append(entry)
            refs.add(entry.ref)
        elif categories.get(entry.path) == CONTENT or _incomplete(root / entry.path):
            rotten.append(entry.path)
        else:
            unchecked.append(entry.path)
    if len(refs) < need and not rotten:
        for entry in older:  # then older-schema full bundles, newest first; never a snapshot
            if len(refs) >= need:
                break
            if info[entry.path][1]:
                continue
            if probe(entry, True, ok, bad, notes):
                floor.append(entry)
                refs.add(entry.ref)
    if len(refs) >= need and not rotten and any(e not in current for e in floor):
        pins = _transition_pins(older, floor, info, lambda e: probe(e, True, ok, bad, notes))
        released: set[str] = set()
        if release and any(e in current for e in floor):  # current + one more full remain
            oldest = min(_parse_time(e.created_at) for e in floor)
            released = {
                path
                for path in pins
                if not info[path][1]
                and _older_than_floor(next(e for e in older if e.path == path).created_at, oldest)
            }
            pins -= released
        room: dict[str, str] = {}
        if release:
            # A full bundle pinned only as the newest of a schema older than every floor
            # bundle's is superseded: two verified full bundles of a newer schema remain. It
            # stays pinned (kept as a rollback point) unless the room needs it.
            room.update(_superseded(older, floor, info, pins))
        if (release or snapshot_release) and not unchecked:
            # The newest verified snapshot (the deploy's rollback point) may go for room as a
            # last resort: the floor's verified full bundles stay (ADR 0311 amendment). Only
            # once the floor holds a verified full bundle of this release's schema (the gate
            # ``PIN_RELEASED`` uses; GB-74 round 3): before that it is never released.
            snapshot = next((e for e in older if e.path in pins and info[e.path][1]), None)
            if snapshot is not None and any(e in current for e in floor):
                room[snapshot.path] = SNAPSHOT_RELEASED
            elif snapshot is not None:
                notes.append({"path": snapshot.path, "reason": SNAPSHOT_KEPT_NO_CURRENT_REASON})
        notes += [{"path": path, "reason": TRANSITION_UNCHECKED} for path in unchecked]
        verified |= ok
        failed |= bad
        return {e.path for e in floor}, pins, notes, released, room
    # Not a transition: keep restore's own verdicts for the strict walk.
    rollback_only = {e.path for e in older if not info[e.path][1]}
    verified |= ok - rollback_only
    failed |= bad - rollback_only
    skipped += [n for n in notes if n["path"] not in rollback_only]
    if rotten and len(refs) < need:
        skipped.append({"path": rotten[0], "reason": TRANSITION_BLOCKED})
    elif (release or snapshot_release) and len(refs) < need:
        snapshot = next((e for e in older if info[e.path][1]), None)
        if snapshot is not None:
            skipped.append({"path": snapshot.path, "reason": SNAPSHOT_KEPT_REASON})
    return None


def _superseded(
    older: list[Candidate],
    floor: list[Candidate],
    info: dict[str, tuple[int | None, bool]],
    pins: set[str],
) -> dict[str, str]:
    """The pinned older full bundles the room prune may take as superseded rollback points,
    each mapped to ``SUPERSEDED_RELEASED``: never a snapshot, strictly older than every floor
    bundle, and of a schema older than every floor bundle's (so the floor's verified full
    bundles are all newer rollback points). Empty when any floor schema is unknown."""
    schemas = [info[e.path][0] for e in floor]
    if not floor or any(schema is None for schema in schemas):
        return {}
    lowest = min(schema for schema in schemas if schema is not None)
    oldest = min(_parse_time(e.created_at) for e in floor)
    out: dict[str, str] = {}
    for entry in older:
        schema, snapshot = info[entry.path]
        if (
            entry.path in pins
            and not snapshot
            and schema is not None
            and schema < lowest
            and _older_than_floor(entry.created_at, oldest)
        ):
            out[entry.path] = SUPERSEDED_RELEASED
    return out


def _incomplete(directory: Path) -> bool:
    """A ``tessera backup`` bundle whose database file is missing, not a regular file or not
    readable (restore's "incomplete" or an unreadable file): treated as corrupt when it is a
    current-schema bundle in the transition (it blocks, never merely "unchecked")."""
    try:
        info = (directory / SNAPSHOT_NAME).lstat()
        if not stat.S_ISREG(info.st_mode):
            return True
        with open(directory / SNAPSHOT_NAME, "rb") as handle:
            handle.read(1)
    except OSError:
        return True
    return False


def transition_blocked(skipped: list[dict[str, Any]]) -> str | None:
    """The plain reason a plan kept the strict floor although the transition would otherwise
    have applied (a current-schema backup on disk fails verification), else ``None``."""
    for note in skipped:
        if note.get("reason") == TRANSITION_BLOCKED:
            return TRANSITION_BLOCKED
    return None


def transition_unchecked(skipped: list[dict[str, Any]]) -> str | None:
    """The plain note that a current-schema backup could not be fully checked (a read or
    time-limit failure, its files present and readable) and the transition went on without
    it, else ``None``."""
    for note in skipped:
        if note.get("reason") == TRANSITION_UNCHECKED:
            return TRANSITION_UNCHECKED
    return None


def nothing_removable(
    root: Path,
    policy: RetentionPolicy,
    *,
    now: datetime,
    free_bytes: Callable[[], int] | int,
    min_current_main: int = 0,
    pressure_snapshot_release: bool = False,
) -> bool:
    """True when no plan could delete a backup, decided from manifests alone (nothing hashed).

    Selection as if every listed bundle restored, protecting only the newest
    ``min_current_main`` current-schema control database bundles and no rollback point. A real
    plan can only delete less: a bundle that fails verification leaves the pool, which moves
    older bundles into the keep floor and frees no bytes, and the real plan protects at least
    as much. So when this selects nothing, ``plan_backups`` would select nothing either.

    In the migration transition the same floor and rollback points as ``plan_backups`` are
    protected, as if every bundle in them verified. With ``pressure_snapshot_release`` (as given
    to ``plan_backups``) and a current-schema bundle in that floor, every pre-migration snapshot
    is offered for release: which one verifies is not known here, so this errs toward building
    the verified plan."""
    listed, _ = list_backups(root, verify=False)
    entries = [c for c in listed if c.kind == "backup"]
    protected: set[str] = set()
    ordered_all = sorted(entries, key=lambda c: (_parse_time(c.created_at), c.ref), reverse=True)
    current, older, info = _transition_view(root, ordered_all)
    need = max(min_current_main, TRANSITION_FLOOR)
    if older and len({e.ref for e in current}) < need:
        floor: list[Candidate] = []
        refs: set[str] = set()
        for entry in [*current, *(e for e in older if not info[e.path][1])]:  # full only
            if len(refs) >= need:
                break
            floor.append(entry)
            refs.add(entry.ref)
        if len(refs) >= need:
            protected = {e.path for e in floor} | _transition_pins(
                older, floor, info, lambda _e: True
            )
            offered: dict[str, str] = {}
            if pressure_snapshot_release and any(e in current for e in floor):
                offered = {e.path: SNAPSHOT_RELEASED for e in older if info[e.path][1]}
            result = select_backups(
                entries,
                policy,
                now=now,
                free_bytes=free_bytes,
                protected=frozenset(protected),
                room_releasable=offered,
                room_free=free_bytes,
                room_partial=True,
            )
            return not any(c.decision == "delete" for c in result)
        protected = set()
    if min_current_main > 0:
        ordered = sorted(
            (c for c in entries if series_of(c.path) == MAIN_SERIES),
            key=lambda c: (_parse_time(c.created_at), c.ref),
            reverse=True,
        )
        counted: set[str] = set()
        for entry in ordered:
            if len(counted) >= min_current_main:
                break
            if is_current_bundle(root, entry):
                protected.add(entry.path)
                counted.add(entry.ref)
    result = select_backups(
        entries, policy, now=now, free_bytes=free_bytes, protected=frozenset(protected)
    )
    return not any(c.decision == "delete" for c in result)


def snapshot_waits_for_current(root: Path) -> str | None:
    """``SNAPSHOT_KEPT_NO_CURRENT_REASON`` when a pre-migration snapshot is listed and no
    current-schema bundle is, from manifests alone (nothing hashed), else ``None``: the note
    for a disk-pressure pass that ``nothing_removable`` ended before a plan was built."""
    entries, _ = list_backups(root, verify=False)
    current, older, info = _transition_view(root, entries)
    if current or not any(info[e.path][1] for e in older):
        return None
    return SNAPSHOT_KEPT_NO_CURRENT_REASON


def _rollback_schema_key(root: Path, candidate: Candidate) -> str:
    """The schema version a non-current bundle was written at, read from whichever manifest it
    has (a bundle's ``manifest.json`` or a pre-migration snapshot's ``snapshot-manifest.json``);
    "unknown" when neither says."""
    directory = root / candidate.path
    for read in (_bundle_manifest, _snapshot_manifest):
        try:
            schema = read(directory).get("schema_version")
        except (OSError, ValueError, BackupRetentionError):
            continue
        if type(schema) is int:
            return str(schema)
    return "unknown"


def is_current_bundle(root: Path, candidate: Candidate) -> bool:
    """A `tessera backup` bundle (manifest.json, not a pre-migration snapshot) at this release's
    schema version. Reads the manifest only; whether it restores is a separate verdict."""
    try:
        manifest = _bundle_manifest(root / candidate.path)
    except (OSError, ValueError, BackupRetentionError):
        return False
    return manifest.get("schema_version") == LATEST_SCHEMA_VERSION


def newest_verified_current(
    root: Path, cache: VerifyCache | None = None
) -> tuple[Candidate, dict[str, Any]] | None:
    """The newest control database bundle that is current-schema and restores, with its
    manifest; ``None`` when there is none. A recent verification may come from ``cache``."""
    entries, _ = list_backups(root, verify=False)
    ordered = sorted(
        (c for c in entries if series_of(c.path) == MAIN_SERIES),
        key=lambda c: (_parse_time(c.created_at), c.ref),
        reverse=True,
    )
    for entry in ordered:
        if not is_current_bundle(root, entry):
            continue
        try:
            verify_candidate(root, entry, cache)
            manifest = _bundle_manifest(root / entry.path)
        except (OSError, ValueError, BackupRetentionError):
            continue
        return entry, manifest
    return None


def require_current_restorable(root: Path, candidates: list[Candidate], minimum: int) -> int:
    """Before a platform deletion of backups: re-hash (never from the cache) the kept control
    database current-schema bundles, newest first, until ``minimum`` different backups restore.

    Raises when fewer remain, or when a backup selected for deletion is as new as the newest
    surviving verified one. Returns how many distinct backups were confirmed."""
    return len(current_floor(root, candidates, minimum))


def current_floor(root: Path, candidates: list[Candidate], minimum: int) -> list[Candidate]:
    """``require_current_restorable``'s check, returning the confirmed floor (newest first).

    When the plan releases current-schema backups for room (``CURRENT_RELEASED``) it is
    stricter: the newest ``minimum`` kept current-schema bundles must all verify (any failure
    among them refuses), and each such deletion must be strictly older than every floor bundle
    and not a copy of one."""
    releases = [
        c
        for c in candidates
        if c.kind == "backup" and c.decision == "delete" and CURRENT_RELEASED in c.reasons
    ]
    kept = sorted(
        (
            c
            for c in candidates
            if c.kind == "backup"
            and c.decision == "keep"
            and series_of(c.path) == MAIN_SERIES
            and is_current_bundle(root, c)
        ),
        key=lambda c: (_parse_time(c.created_at), c.ref),
        reverse=True,
    )
    passed: dict[str, Candidate] = {}
    for entry in kept:
        if entry.ref in passed:
            continue
        try:
            verify_candidate(root, entry)
        except (OSError, BackupRetentionError):
            if releases:
                raise BackupRetentionError(
                    "a current-schema backup newer than those released for room no longer "
                    "verifies; nothing is released"
                ) from None
            continue
        passed[entry.ref] = entry
        if len(passed) >= minimum:
            break
    if len(passed) < minimum:
        raise BackupRetentionError(
            f"fewer than {minimum} restorable current-schema control database backups would remain"
        )
    newest = max(_parse_time(c.created_at) for c in passed.values())
    for doomed in candidates:
        if (
            doomed.kind == "backup"
            and doomed.decision == "delete"
            and series_of(doomed.path) == MAIN_SERIES
            and _parse_time(doomed.created_at) >= newest
        ):
            raise BackupRetentionError("the newest verified backup would be deleted")
    oldest = min(_parse_time(c.created_at) for c in passed.values())
    for doomed in releases:
        if doomed.ref in passed or not _older_than_floor(doomed.created_at, oldest):
            raise BackupRetentionError("a backup released for room is not older than the floor")
    return list(passed.values())


def restorable_main_kept(candidates: list[Candidate]) -> list[Candidate]:
    """Kept control database bundles that this plan verified (newest first)."""
    return [
        c
        for c in candidates
        if c.kind == "backup"
        and c.decision == "keep"
        and series_of(c.path) == MAIN_SERIES
        and "unverified" not in c.reasons
    ]


def _newest_change(directory: Path) -> datetime:
    """The latest modification or change time of the directory or anything under it."""
    stack = [directory]
    info = directory.lstat()
    newest = max(info.st_mtime_ns, info.st_ctime_ns)
    while stack:
        with os.scandir(stack.pop()) as entries:
            for entry in entries:
                item = entry.stat(follow_symlinks=False)
                newest = max(newest, item.st_mtime_ns, item.st_ctime_ns)
                if stat.S_ISDIR(item.st_mode):
                    stack.append(Path(entry.path))
    return datetime.fromtimestamp(newest / 1e9, UTC)


def _unrestorable_verdict(root: Path, name: str, now: datetime) -> str | None:
    """Why restore definitely rejects this backup, or None when it is not removable.

    Removable only when: a plain direct child of the root in the control database series, with a
    regular manifest file (so its writer finished or gave up), nothing in it changed for
    ``UNRESTORABLE_QUIET``, and restore's own validation rejects it for its content (a
    ``content`` failure, see ``BackupRetentionError``). A backup of another schema version, any
    read, permission, lock, size-bound or time-limit error, and a bundle that verifies are
    never removable."""
    if series_of(name) != MAIN_SERIES or name in {"", ".", ".."} or "/" in name:
        return None
    directory = root / name
    try:
        info = directory.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return None
        if directory.resolve().parent != root.resolve():
            return None
        has_manifest = False
        for manifest_name in (MANIFEST_NAME, SNAPSHOT_MANIFEST_NAME):
            try:
                manifest_info = (directory / manifest_name).lstat()
            except FileNotFoundError:
                continue
            has_manifest = has_manifest or stat.S_ISREG(manifest_info.st_mode)
        if not has_manifest:
            return None
        if _newest_change(directory) > now - UNRESTORABLE_QUIET:
            return None
    except OSError:
        return None
    try:
        manifest = _manifest(directory)
    except BackupRetentionError as error:
        return f"manifest unreadable: {error}" if error.category == CONTENT else None
    except (json.JSONDecodeError, UnicodeDecodeError) as error:  # bytes that do not parse
        return f"manifest unreadable: {_why(error)}"
    except (OSError, ValueError):  # unreadable, or fields a newer release may write: no verdict
        return None
    try:
        _verify_restorable(directory, manifest)  # never from the cache
    except BackupRetentionError as error:
        # Only wrong bytes are a verdict: another schema version, or any read, permission,
        # lock or time-limit error, leaves the backup alone.
        return str(error)[:200] if error.category == CONTENT else None
    except (OSError, sqlite3.Error, ValueError, KeyError):
        return None
    return None


def plan_unrestorable(
    root: Path, skipped: list[dict[str, Any]], *, now: datetime
) -> tuple[list[Candidate], list[dict[str, Any]]]:
    """Turn the skipped control database backups restore definitely rejects into deletions.

    The identity fingerprint stands in for the digest, so apply refuses if the directory
    changed after it was listed. Everything else stays in ``skipped`` as before."""
    candidates: list[Candidate] = []
    remaining: list[dict[str, Any]] = []
    for item in skipped:
        name = item.get("path", "")
        verdict = None if name == ROOT_UNREADABLE_PATH else _unrestorable_verdict(root, name, now)
        if verdict is None:
            remaining.append(item)
            continue
        directory = root / name
        try:
            print_ = fingerprint(directory)
            size = _tree_bytes(directory)
            changed = _newest_change(directory)
        except (OSError, FingerprintError):
            remaining.append(item)
            continue
        candidates.append(
            Candidate(
                kind=UNRESTORABLE_KIND,
                ref=name,
                path=name,
                size_bytes=size,
                sha256=print_,
                created_at=changed.isoformat(),
                decision="delete",
                reasons=["unrestorable", verdict],
            )
        )
    return candidates, remaining


def delete_unrestorable(root: Path, candidate: Candidate, *, now: datetime) -> dict[str, Any]:
    """Remove one listed unrestorable backup. Raises and deletes nothing unless it is still the
    same directory (identity fingerprint) and restore still definitely rejects it. Config copies
    kept beside it are left in place."""
    if candidate.kind != UNRESTORABLE_KIND or candidate.decision != "delete":
        raise BackupRetentionError("not an unrestorable backup candidate")
    name = candidate.path
    if not name or name in {".", ".."} or "/" in name or "\\" in name or os.sep in name:
        raise BackupRetentionError("backup path must be a direct child name")
    directory = root / name
    try:
        if fingerprint(directory) != candidate.sha256:
            raise BackupRetentionError("backup changed since planning")
    except FingerprintError as error:
        raise BackupRetentionError(f"backup is unreadable: {error}") from error
    if _unrestorable_verdict(root, name, now) is None:
        raise BackupRetentionError("backup is no longer definitely unrestorable")
    try:
        if fingerprint(directory) != candidate.sha256:
            raise BackupRetentionError("backup changed since planning")
    except FingerprintError as error:
        raise BackupRetentionError(f"backup is unreadable: {error}") from error
    size = _tree_bytes(directory)
    shutil.rmtree(directory)  # does not follow symlinks
    return {"ref": candidate.ref, "path": name, "size_bytes": size, "sha256": candidate.sha256}


def distinct_backups(candidates: list[Candidate]) -> int:
    """How many different backups these are: copies of one bundle share a backup id."""
    return len({c.ref for c in candidates})


def require_restorable_main(root: Path, plan: list[Candidate], minimum: int) -> None:
    """Before removing an unrestorable backup: re-hash (never from the cache) kept control
    database bundles, newest first, until ``minimum`` different backups (by backup id) restore;
    raise otherwise."""
    passed: set[str] = set()
    for entry in restorable_main_kept(plan):
        if entry.ref in passed:
            continue  # a copy of a backup already counted adds nothing
        try:
            verify_candidate(root, entry)
        except (OSError, BackupRetentionError):
            continue
        passed.add(entry.ref)
        if len(passed) >= minimum:
            return
    raise BackupRetentionError(
        f"fewer than {minimum} restorable control database backups would remain"
    )


def verify_all(root: Path, cache: VerifyCache | None = None) -> dict[str, Any]:
    """Verify every bundle (restore's validation): how many restore, and which do not.

    With ``cache``, a bundle that verified within the cache's age and has not changed since is
    counted without being hashed again. An unreadable backup root is reported as ``error`` (the
    sweep then fails), never as "nothing is wrong"."""
    listed, skipped = list_backups(root, verify=True, cache=cache)
    entries = [c for c in listed if c.kind == "backup"]  # a checkpoint restores nothing
    checkpoints = len(listed) - len(entries)
    result: dict[str, Any] = {
        "restorable": len(entries),
        "unrestorable": [
            s
            for s in skipped
            if s["path"] != "."
            and "schema mismatch" not in s["reason"]
            and any(w in s["reason"] for w in ("restore would reject", "incomplete", "manifest"))
        ],
        # intact backups of another schema version: not restorable by this release, not corrupt
        "schema_mismatch": [s for s in skipped if "schema mismatch" in s["reason"]],
        "skipped": len(skipped),
    }
    if checkpoints:
        result["checkpoints"] = checkpoints
    unreadable = [s for s in skipped if s["path"] == "."]
    if unreadable:
        result["error"] = unreadable[0]["reason"]
    return result


def reverify_kept(
    root: Path, plan: list[Candidate], *, transition: bool = False, older_ok: bool = False
) -> None:
    """Before any deletion: re-hash the bundles the plan relies on to survive (the keep floor).

    Closes the gap between planning and deleting; raises if ANY of them no longer verifies
    (stricter than "none still restores", and safe: nothing is deleted). Never reads the
    verification cache. With ``transition`` (a migration transition plan) the transition floor
    is part of the keep floor and an older-schema bundle gets the rollback integrity check.
    ``older_ok`` (a disk-pressure plan) allows that check for the ordinary keep floor too: a
    high keep-last may hold older full bundles beyond the current-schema ones."""
    reasons = [["keep_last"], ["min_keep"]] + ([[TRANSITION]] if transition else [])
    floor = [
        c for c in plan if c.kind == "backup" and c.decision == "keep" and c.reasons in reasons
    ]
    if not floor:
        raise BackupRetentionError("no restorable backup is being kept")
    for entry in floor:
        verify_candidate(root, entry, rollback=transition or older_ok)


def is_transition_plan(candidates: list[Candidate]) -> bool:
    """Whether a plan was made under the migration transition floor."""
    return any(c.kind == "backup" and TRANSITION in c.reasons for c in candidates)


def transition_floor(root: Path, candidates: list[Candidate]) -> list[dict[str, Any]]:
    """The transition floor of a plan, newest first, for receipts: name, backup id, schema
    version and kind of each kept bundle (no path beyond the directory name)."""
    out: list[dict[str, Any]] = []
    for entry in candidates:
        if entry.kind != "backup" or TRANSITION not in entry.reasons:
            continue
        try:
            manifest = _manifest(root / entry.path)
            schema = manifest.get("schema_version")
            snapshot = manifest.get("format") == "pre_migration_snapshot"
        except (OSError, ValueError, BackupRetentionError):
            schema, snapshot = None, False
        out.append(
            {
                "name": entry.path,
                "backup_id": entry.ref,
                "schema_version": schema if type(schema) is int else None,
                "kind": "pre_migration_snapshot" if snapshot else "bundle",
                "current_schema": schema == LATEST_SCHEMA_VERSION and not snapshot,
            }
        )
    return out


def pin_released(candidates: list[Candidate]) -> str | None:
    """``PIN_RELEASED`` when a plan deletes a bundle whose rollback pin the scheduled room prune
    released (module docstring), else ``SUPERSEDED_RELEASED`` when it deletes a superseded
    older full bundle, else ``CURRENT_RELEASED`` when it releases current-schema backups older
    than the strict floor, else ``None``."""
    tokens = {
        token
        for entry in candidates
        if entry.kind == "backup" and entry.decision == "delete"
        for token in (PIN_RELEASED, SUPERSEDED_RELEASED, CURRENT_RELEASED)
        if token in entry.reasons
    }
    for token in (PIN_RELEASED, SUPERSEDED_RELEASED, CURRENT_RELEASED):
        if token in tokens:
            return token
    return None


def floor_full(root: Path, floor: list[Candidate]) -> list[dict[str, Any]]:
    """Names and schemas of a confirmed floor (``current_floor``), for a release receipt."""
    out: list[dict[str, Any]] = []
    for entry in floor:
        try:
            schema = _manifest(root / entry.path).get("schema_version")
        except (OSError, ValueError, BackupRetentionError):
            schema = None
        out.append({"name": entry.path, "schema_version": schema})
    return out


def snapshot_released(candidates: list[Candidate]) -> Candidate | None:
    """The pre-migration snapshot a scheduled room prune or disk-pressure plan releases, else
    ``None``."""
    for entry in candidates:
        if (
            entry.kind == "backup"
            and entry.decision == "delete"
            and SNAPSHOT_RELEASED in entry.reasons
        ):
            return entry
    return None


def snapshot_kept(skipped: list[dict[str, Any]]) -> str | None:
    """The plain reason a room prune or disk-pressure pass kept the snapshot: fewer than
    two verified full backups, or no verified full backup of this release's schema yet."""
    for note in skipped:
        if note.get("reason") in {SNAPSHOT_KEPT_REASON, SNAPSHOT_KEPT_NO_CURRENT_REASON}:
            return str(note["reason"])
    return None


def kept_full(root: Path, candidates: list[Candidate]) -> list[dict[str, Any]]:
    """The full bundles a plan keeps in its transition floor (names and schemas), for the
    receipt of a snapshot release."""
    return [
        {"name": e["name"], "schema_version": e["schema_version"]}
        for e in transition_floor(root, candidates)
        if e["kind"] == "bundle"
    ]


def require_transition_floor(root: Path, candidates: list[Candidate], minimum: int) -> int:
    """Before a deletion from a migration transition plan: re-hash (never from the cache) the
    transition floor and refuse unless at least ``minimum`` distinct full bundles verify
    (current schema by restore's validation, older schema by the rollback integrity check, never
    a newer schema; a pre-migration snapshot never counts), every control database deletion is
    older than all of them, and none is of a schema newer than every verified survivor. When the
    plan released an older full bundle's pin (``pin_released``) the verified floor must also
    hold a current-schema bundle. A superseded older full bundle (``SUPERSEDED_RELEASED``) must
    be a full bundle of a schema older than every verified floor bundle's (and, like every
    deletion, strictly older than all of them). When it releases the pre-migration snapshot for
    room
    (``SNAPSHOT_RELEASED``), that deletion must be a snapshot of a schema not newer than this
    release, it need not be older than the floor (it is newer than an older-schema floor by
    nature), the verified floor must hold a current-schema full bundle (as for ``PIN_RELEASED``),
    and every current-schema control database bundle on disk must verify too.
    Returns how many distinct full backups were confirmed."""
    floor = [
        c
        for c in candidates
        if c.kind == "backup"
        and c.decision == "keep"
        and series_of(c.path) == MAIN_SERIES
        and TRANSITION in c.reasons
    ]
    passed: dict[str, Candidate] = {}
    schemas: list[int] = []
    current = False  # a current-schema full bundle among the verified floor
    for entry in floor:
        try:
            verify_candidate(root, entry, rollback=True)
            manifest = _manifest(root / entry.path)
            schema = manifest.get("schema_version")
        except (OSError, ValueError, BackupRetentionError):
            continue
        if type(schema) is not int or schema > LATEST_SCHEMA_VERSION:
            continue
        if manifest.get("format") == "pre_migration_snapshot":
            continue  # database only: never counts toward the floor
        passed.setdefault(entry.ref, entry)
        schemas.append(schema)
        current = current or schema == LATEST_SCHEMA_VERSION
    if len(passed) < max(minimum, TRANSITION_FLOOR):
        raise BackupRetentionError(
            f"fewer than {max(minimum, TRANSITION_FLOOR)} verified full control database "
            "backups would remain (a pre-migration snapshot does not count); nothing is removed "
            "until a fresh backup verifies"
        )
    if pin_released(candidates) == PIN_RELEASED and not current:
        raise BackupRetentionError(
            "the older full backup is kept: a verified current-schema backup must remain beside "
            "another verified full backup"
        )
    released = snapshot_released(candidates)
    if released is not None and not current:
        raise BackupRetentionError(SNAPSHOT_KEPT_NO_CURRENT_REASON)
    if released is not None:
        _require_snapshot_release(root, released, set(passed))
    oldest = min(_parse_time(c.created_at) for c in passed.values())
    for doomed in candidates:
        if not (
            doomed.kind == "backup"
            and doomed.decision == "delete"
            and series_of(doomed.path) == MAIN_SERIES
        ):
            continue
        if doomed is released:
            continue  # checked above: a snapshot, never counted, the floor verified apart
        if not _older_than_floor(doomed.created_at, oldest):
            raise BackupRetentionError("a backup as new as a kept verified one would be deleted")
        try:
            schema = _manifest(root / doomed.path).get("schema_version")
        except (OSError, ValueError, BackupRetentionError):
            schema = None
        if type(schema) is not int or schema > max(schemas):
            raise BackupRetentionError("a backup of a newer schema than every kept one would go")
        if SUPERSEDED_RELEASED in doomed.reasons and (
            schema >= min(schemas) or not _older_full(root, doomed)
        ):
            raise BackupRetentionError(
                "the older full backup is kept: it is superseded only while every kept verified "
                "full backup is of a newer schema"
            )
    return len(passed)


def _require_snapshot_release(root: Path, snapshot: Candidate, floor_refs: set[str]) -> None:
    """The snapshot release's own apply conditions, never from the cache: the deletion is a
    pre-migration snapshot (not newer than this release, not one of the verified floor) and
    every current-schema control database bundle on disk verifies."""
    try:
        manifest = _manifest(root / snapshot.path)
    except (OSError, ValueError, BackupRetentionError) as error:
        raise BackupRetentionError(
            f"the snapshot to release is unreadable: {_why(error)}"
        ) from error
    schema = manifest.get("schema_version")
    if (
        manifest.get("format") != "pre_migration_snapshot"
        or series_of(snapshot.path) != MAIN_SERIES
        or type(schema) is not int
        or schema > LATEST_SCHEMA_VERSION
        or snapshot.ref in floor_refs
    ):
        raise BackupRetentionError("only a pre-migration snapshot outside the floor is released")
    entries, _ = list_backups(root, verify=False)
    for entry in entries:
        if series_of(entry.path) != MAIN_SERIES or not is_current_bundle(root, entry):
            continue
        try:
            verify_candidate(root, entry)
        except (OSError, BackupRetentionError) as error:
            raise BackupRetentionError(
                "the pre-migration snapshot is kept: a current-schema backup on disk fails "
                "verification"
            ) from error
