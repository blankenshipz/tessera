"""Backup directories that never became a backup, and quarantine content under pressure (ADR 0352).

Two kinds of directory directly under the backup root hold no backup and never will:

* ``abandoned_incomplete``: a final-looking name (``backup-<stamp>``, ``backup-extra<N>-<stamp>``
  or ``backup-auto-<stamp>``) with none of the three manifests, holding only a database snapshot
  (with its SQLite sidecars) and/or an ``objects`` tree, unmodified for ``UNRESTORABLE_QUIET``.
  Releases before ADR 0352 left one when a deploy backup stopped half way;
* ``stale_staging``: a platform staging directory (``STAGING_RE``) quiet for as long, which a
  killed writer leaves.

Neither ever had its manifest under a final name, so no restorable-floor guard applies and they
go before any real bundle. A directory with anything unexpected in it is never removed. Each
removal re-checks the class and the identity fingerprint first; callers hold the pass lock, and
the timer passes the maintenance lock too.

``relieve`` is the step the disk-pressure prune and the scheduled backup's room checks run before
they plan a real bundle's deletion. It also drops ``.quarantine`` content, never-restorable
entries first.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .storage_retention_backups import (
    MAIN_SERIES,
    MANIFEST_NAME,
    SNAPSHOT_MANIFEST_NAME,
    SNAPSHOT_NAME,
    UNRESTORABLE_QUIET,
    BackupRetentionError,
    _newest_change,
    _tree_bytes,
    _why,
    is_current_bundle,
    list_backups,
    require_current_restorable,
    series_of,
)
from .storage_retention_models import QUARANTINE_DIR, STAGING_RE, Candidate, RetentionPolicy
from .storage_retention_pacing import live_now, remove_tree
from .storage_retention_quarantine import (
    _SAFE_NAME,
    _SIDECAR,
    FAILED_BACKUP_REASONS,
    REASON_STALE_STAGING,
    _fsync_dir,
    _quarantined_at,
    _sidecar,
    _stale_staging,
)
from .storage_retention_verify_cache import FingerprintError, fingerprint

ABANDONED_KIND = "abandoned_incomplete"
ABANDONED_RE = re.compile(r"^backup-(extra\d+-|auto-)?\d{8}T\d{6}Z$")
# The three commit markers a finished deploy, scheduled or operator backup directory may have.
MANIFESTS = (MANIFEST_NAME, SNAPSHOT_MANIFEST_NAME, "checkpoint-manifest.json")
OBJECTS_DIR = "objects"
_DATABASE_FILES = frozenset(SNAPSHOT_NAME + suffix for suffix in ("", "-journal", "-wal", "-shm"))
_OBJECT_DEPTH = 3  # objects/<tenant namespace>/<project namespace>/<object key>


def _plain_objects(directory: Path, depth: int = 1) -> bool:
    """Only directories above, and regular files at, the depth the backup writer uses."""
    with os.scandir(directory) as entries:
        for entry in entries:
            mode = entry.stat(follow_symlinks=False).st_mode
            if depth < _OBJECT_DEPTH:
                if not stat.S_ISDIR(mode) or not _plain_objects(Path(entry.path), depth + 1):
                    return False
            elif not stat.S_ISREG(mode):
                return False
    return True


def bare_layout(directory: Path) -> bool:
    """A backup writer's unfinished output and nothing else: no manifest, a snapshot and/or
    objects. An empty directory, or any other name or file type, is not one. Raises
    ``OSError`` when it cannot be read."""
    if not stat.S_ISDIR(directory.lstat().st_mode):
        return False
    names: set[str] = set()
    with os.scandir(directory) as entries:
        for entry in entries:
            mode = entry.stat(follow_symlinks=False).st_mode
            if entry.name in _DATABASE_FILES:
                if not stat.S_ISREG(mode):
                    return False
            elif entry.name == OBJECTS_DIR:
                if not stat.S_ISDIR(mode) or not _plain_objects(Path(entry.path)):
                    return False
            else:
                return False  # a manifest, or anything a backup writer does not make
            names.add(entry.name)
    return SNAPSHOT_NAME in names or OBJECTS_DIR in names


def _newest_mtime(directory: Path) -> datetime:
    newest = directory.lstat().st_mtime_ns
    for current, dirs, files in os.walk(directory, followlinks=False):
        for name in (*dirs, *files):
            newest = max(newest, os.lstat(os.path.join(current, name)).st_mtime_ns)
    return datetime.fromtimestamp(newest / 1e9, UTC)


def _class_of(root: Path, name: str, now: datetime) -> str | None:
    """``abandoned_incomplete``, ``stale_staging`` or ``None`` (leave it alone)."""
    directory = root / name
    try:
        if not stat.S_ISDIR(directory.lstat().st_mode):
            return None
        if STAGING_RE.fullmatch(name):
            return REASON_STALE_STAGING if _stale_staging(root, name, now) else None
        if not ABANDONED_RE.fullmatch(name) or not bare_layout(directory):
            return None
        return ABANDONED_KIND if _newest_mtime(directory) <= now - UNRESTORABLE_QUIET else None
    except OSError:
        return None


def plan_abandoned(root: Path, *, now: datetime) -> list[Candidate]:
    """Every directory of the two classes, as deletions; the fingerprint stands in for a digest."""
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    found: list[Candidate] = []
    for name in names:
        reason = _class_of(root, name, now)
        if reason is None:
            continue
        directory = root / name
        try:
            found.append(
                Candidate(
                    kind=ABANDONED_KIND,
                    ref=name,
                    path=name,
                    size_bytes=_tree_bytes(directory),
                    sha256=fingerprint(directory),
                    created_at=_newest_mtime(directory).isoformat(),
                    decision="delete",
                    reasons=[reason],
                )
            )
        except (OSError, FingerprintError):
            continue
    return found


def delete_abandoned(root: Path, candidate: Candidate, *, now: datetime) -> dict[str, Any]:
    """Remove one planned directory; raises and deletes nothing if it changed since planning."""
    name = candidate.path
    if candidate.kind != ABANDONED_KIND or candidate.decision != "delete":
        raise BackupRetentionError("not an abandoned backup candidate")
    if not (ABANDONED_RE.fullmatch(name) or STAGING_RE.fullmatch(name)):
        raise BackupRetentionError("not an abandoned backup name")
    directory = root / name
    if _class_of(root, name, now) is None:
        raise BackupRetentionError("the directory is no longer an abandoned backup")
    try:
        if fingerprint(directory) != candidate.sha256:
            raise BackupRetentionError("the directory changed since planning")
    except FingerprintError as error:
        raise BackupRetentionError(f"the directory is unreadable: {error}") from error
    remove_tree(directory, live=live_now())  # does not follow symlinks
    return {
        "ref": candidate.ref,
        "path": name,
        "size_bytes": candidate.size_bytes,
        "sha256": candidate.sha256,
    }


# -- quarantine content under pressure --------------------------------------------------------


@dataclass(frozen=True)
class _Held:
    name: str
    size_bytes: int
    since: datetime
    never_restorable: bool


def _held(root: Path, now: datetime) -> list[_Held]:
    """Quarantined directories pressure may drop, oldest first. Failed scheduled backups are left
    to ``drop_failed_backups``. One without a readable note (its write failed after the move) is
    dated by its newest change and must be quiet; it counts as never restorable only when its
    content is an unfinished backup's."""
    holding = root / QUARANTINE_DIR
    found: list[_Held] = []
    try:
        if holding.is_symlink() or not holding.is_dir():
            return []
        names = sorted(os.listdir(holding))
    except OSError:
        return []
    for name in names:
        directory = holding / name
        if name.endswith(_SIDECAR) or not _SAFE_NAME.fullmatch(name):
            continue
        try:
            if directory.is_symlink() or not directory.is_dir():
                continue
            note, since = _sidecar(holding, name), _quarantined_at(holding, name)
            if note is not None and since is not None:
                if note.get("reason") in FAILED_BACKUP_REASONS:
                    continue
                never = note.get("reason") == REASON_STALE_STAGING
                if since.tzinfo is None:
                    since = since.replace(tzinfo=UTC)
            else:
                since = _newest_change(directory)
                if since > now - UNRESTORABLE_QUIET:
                    continue
                never = bare_layout(directory)
            found.append(_Held(name, _tree_bytes(directory), since, never))
        except OSError:
            continue
    return sorted(found, key=lambda held: (held.since, held.name))


def quarantine_bytes(root: Path) -> int | None:
    """Bytes now held in the quarantine (0 when there is none), ``None`` when unreadable."""
    holding = Path(root) / QUARANTINE_DIR
    try:
        if holding.is_symlink() or not holding.is_dir():
            return 0
        return _tree_bytes(holding)
    except OSError:
        return None


def _floor_refusal(root: Path, policy: RetentionPolicy) -> str | None:
    """Why quarantined content must stay: the guard of ``purge_quarantine``, decided from
    manifests alone when too few current-schema bundles are even listed."""
    minimum = policy.backup_min_restorable
    entries, _ = list_backups(root, verify=False)
    current = {
        e.ref for e in entries if series_of(e.path) == MAIN_SERIES and is_current_bundle(root, e)
    }
    if len(current) < minimum:
        return (
            f"fewer than {minimum} restorable current-schema control database backups would remain"
        )
    try:
        require_current_restorable(root, entries, minimum)
    except (BackupRetentionError, OSError) as error:
        return _why(error)[:300]
    return None


@dataclass
class Relief:
    """What ``relieve`` removed (``path``, ``size_bytes``, ``reasons``) and what it could not."""

    removed: list[dict[str, Any]] = field(default_factory=list)
    failed: list[dict[str, Any]] = field(default_factory=list)
    quarantine_refused: str | None = None

    @property
    def bytes_freed(self) -> int:
        return sum(item["size_bytes"] for item in self.removed)


def _drop(relief: Relief, holding: Path, held: _Held, why: str) -> None:
    path = f"{QUARANTINE_DIR}/{held.name}"
    try:
        remove_tree(holding / held.name, live=live_now())
        (holding / f"{held.name}{_SIDECAR}").unlink(missing_ok=True)
        _fsync_dir(holding)
    except OSError as error:
        relief.failed.append({"path": path, "reason": _why(error)})
        return
    kind = REASON_STALE_STAGING if held.never_restorable else "quarantined_content"
    relief.removed.append({"path": path, "size_bytes": held.size_bytes, "reasons": [why, kind]})


def relieve(
    root: Path,
    policy: RetentionPolicy,
    *,
    now: datetime,
    why: str,
    enough: Callable[[], bool],
    content: bool = True,
) -> Relief:
    """Free space without touching a backup, in this order: abandoned and stale staging
    directories under the root, quarantined ones that never were a backup, then (``content``,
    only while ``enough`` says more is needed, oldest first, and only while the restorable floor
    re-verifies) the other quarantined directories. Never raises for one directory's failure."""
    relief = Relief()
    for candidate in plan_abandoned(root, now=now):
        try:
            delete_abandoned(root, candidate, now=now)
        except (OSError, BackupRetentionError) as error:
            relief.failed.append({"path": candidate.path, "reason": _why(error)})
            continue
        relief.removed.append(
            {
                "path": candidate.path,
                "size_bytes": candidate.size_bytes,
                "reasons": [why, *candidate.reasons],
            }
        )
    held = _held(root, now)
    for item in held:
        if item.never_restorable:
            _drop(relief, root / QUARANTINE_DIR, item, why)
    rest = [item for item in held if not item.never_restorable]
    if not content or not rest or enough():
        return relief
    relief.quarantine_refused = _floor_refusal(root, policy)
    if relief.quarantine_refused is None:
        for item in rest:
            _drop(relief, root / QUARANTINE_DIR, item, why)
            if enough():
                break
    return relief


__all__ = [
    "ABANDONED_KIND",
    "ABANDONED_RE",
    "Relief",
    "bare_layout",
    "delete_abandoned",
    "plan_abandoned",
    "quarantine_bytes",
    "relieve",
]
