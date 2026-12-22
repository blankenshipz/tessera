"""Quarantine for backup directories the platform will not keep but will not delete either.

Two kinds of directory under the backup root are moved aside, never removed, by the scheduled
backup pass (ADR 0285):

* a control database bundle whose content restore definitely rejects (it has a manifest, nothing
  in it changed for a day, and restore's own validation fails on its bytes);
* a staging directory (``.backup-auto-<stamp>.partial``) of our own that nothing has touched for a
  day, which is what a pass leaves behind when the service stopped in the middle of a backup.

A move is one ``os.rename`` inside the backup root (same filesystem, atomic) into
``<backup_root>/.quarantine/<name>.<run id prefix>``, with a small JSON sidecar beside it. To undo
it, move the directory back under its old name. Bundles of another schema version are never
touched: they are rollback points, not damage. Purging is separate, opt-in and guarded.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .storage_retention_backups import (
    UNRESTORABLE_QUIET,
    BackupRetentionError,
    _newest_change,
    _tree_bytes,
    _unrestorable_verdict,
    list_backups,
    require_current_restorable,
)
from .storage_retention_models import QUARANTINE_DIR, STAGING_RE, RetentionPolicy
from .storage_retention_verify_cache import FingerprintError, fingerprint

REASON_STALE_STAGING = "stale_staging"
REASON_FRESH_UNVERIFIED = "fresh_backup_unverified"
REASON_FRESH_FAILED = "fresh_backup_failed"
# A scheduled pass's own failed backup kept as evidence (ADR 0311): never restorable, never
# counted toward the restorable floor, at most FAILED_BACKUP_KEEP kept, and the first thing a
# room check or disk-pressure prune removes.
FAILED_BACKUP_REASONS = frozenset({REASON_FRESH_FAILED, REASON_FRESH_UNVERIFIED})
FAILED_BACKUP_KEEP = 1
_SIDECAR = ".json"
_RUN_PREFIX = 8
_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,200}$")


class QuarantineError(Exception):
    """A move or purge was refused; nothing was changed."""


def quarantine_root(backup_root: Path) -> Path:
    """The quarantine directory (created private); refuses a symlink or non-directory."""
    path = Path(backup_root) / QUARANTINE_DIR
    try:
        info = path.lstat()
    except FileNotFoundError:
        path.mkdir(mode=0o700)
        os.chmod(path, 0o700)
        _fsync_dir(Path(backup_root))
        return path
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise QuarantineError("the quarantine path is not a plain directory")
    return path


def _fsync_dir(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _plain_child(root: Path, name: str) -> Path:
    if not _SAFE_NAME.fullmatch(name) or name in {".", ".."}:
        raise QuarantineError("not a direct child name")
    directory = root / name
    try:
        info = directory.lstat()
    except OSError:
        raise QuarantineError("the directory is not readable") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise QuarantineError("not a plain directory")
    return directory


def _stale_staging(root: Path, name: str, now: datetime) -> bool:
    if not STAGING_RE.fullmatch(name):
        return False
    try:
        return _newest_change(root / name) <= now - UNRESTORABLE_QUIET
    except OSError:
        return False


def plan_quarantine(backup_root: Path, *, now: datetime, cache: Any = None) -> list[dict[str, Any]]:
    """What would be moved aside: stale own staging directories and content-corrupt bundles.

    Only bundles the (cached) verification already flags are re-checked in full, so a healthy
    backup root costs nothing here. Each item carries the identity fingerprint the move
    re-checks."""
    root = Path(backup_root)
    items: list[dict[str, Any]] = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    for name in names:
        if _stale_staging(root, name, now):
            try:
                directory = _plain_child(root, name)
                items.append(
                    {
                        "name": name,
                        "reason": REASON_STALE_STAGING,
                        "check": "staging",
                        "size_bytes": _tree_bytes(directory),
                        "fingerprint": fingerprint(directory),
                    }
                )
            except (QuarantineError, OSError, FingerprintError):
                continue
    _, skipped = list_backups(root, cache=cache)
    for entry in skipped:
        name = entry.get("path", "")
        if not _SAFE_NAME.fullmatch(name):
            continue
        verdict = _unrestorable_verdict(root, name, now)
        if verdict is None:
            continue
        try:
            directory = _plain_child(root, name)
            items.append(
                {
                    "name": name,
                    "reason": verdict[:200],
                    "check": "verdict",
                    "size_bytes": _tree_bytes(directory),
                    "fingerprint": fingerprint(directory),
                }
            )
        except (QuarantineError, OSError, FingerprintError):
            continue
    return items


def quarantine(
    backup_root: Path, item: dict[str, Any], *, now: datetime, run_id: str
) -> dict[str, Any]:
    """Move one planned directory into the quarantine; raise ``QuarantineError`` if it changed.

    Re-checks identity (fingerprint) and, for a bundle, that restore still definitely rejects
    it; for staging, that it is still ours and quiet. ``check == "fresh"`` is the pass's own
    just-made bundle that failed verification (no quiet period applies, the fingerprint
    does)."""
    root = Path(backup_root)
    name = str(item["name"])
    directory = _plain_child(root, name)
    check = item.get("check")
    if check == "verdict":
        if _unrestorable_verdict(root, name, now) is None:
            raise QuarantineError("the backup is no longer definitely unrestorable")
    elif check == "staging":
        if not _stale_staging(root, name, now):
            raise QuarantineError("the staging directory is no longer stale")
    elif check == "fresh":
        if not (STAGING_RE.fullmatch(name) or name.startswith("backup-auto-")):
            raise QuarantineError("not a backup made by this pass")
    else:
        raise QuarantineError("unknown quarantine check")
    try:
        if fingerprint(directory) != item.get("fingerprint"):
            raise QuarantineError("the directory changed since planning")
        size = _tree_bytes(directory)
    except (OSError, FingerprintError):
        raise QuarantineError("the directory is not readable") from None
    holding = quarantine_root(root)
    moved = f"{name.lstrip('.')}.{run_id[:_RUN_PREFIX]}"
    target = holding / moved
    if os.path.lexists(target):
        raise QuarantineError("the quarantine name is already taken")
    moment = now.astimezone(UTC).isoformat()
    os.rename(directory, target)
    # From here the directory is moved: whatever fails next, the result still says where it is.
    record: dict[str, Any] = {
        "name": name,
        "moved_to": f"{QUARANTINE_DIR}/{moved}",
        "reason": str(item.get("reason", ""))[:200],
        "size_bytes": size,
        "fingerprint": item["fingerprint"],
        "quarantined_at": moment,
    }
    if isinstance(item.get("diagnostic"), dict):
        record["diagnostic"] = item["diagnostic"]
    sidecar = holding / f"{moved}{_SIDECAR}"
    try:
        _fsync_dir(root)
        _fsync_dir(holding)
        descriptor = os.open(sidecar, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "w") as handle:
            json.dump(record, handle, sort_keys=True, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        _fsync_dir(holding)
    except Exception as error:  # noqa: BLE001 - the move happened; report it, never undo it
        record["sidecar_error"] = type(error).__name__
        try:
            sidecar.unlink(missing_ok=True)  # a half-written sidecar must not look valid
        except OSError:
            pass
    return record


def _quarantined_at(holding: Path, moved: str) -> datetime | None:
    try:
        raw = json.loads((holding / f"{moved}{_SIDECAR}").read_bytes()[:65_536])
        return datetime.fromisoformat(str(raw["quarantined_at"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _sidecar(holding: Path, moved: str) -> dict[str, Any] | None:
    try:
        raw = json.loads((holding / f"{moved}{_SIDECAR}").read_bytes()[:65_536])
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def failed_backup_entries(backup_root: Path) -> list[dict[str, Any]]:
    """Quarantined failed scheduled backups (sidecar reason in ``FAILED_BACKUP_REASONS``),
    oldest first: ``{"name", "quarantined_at", "size_bytes"}``. Never raises."""
    holding = Path(backup_root) / QUARANTINE_DIR
    try:
        if holding.is_symlink() or not holding.is_dir():
            return []
        names = sorted(os.listdir(holding))
    except OSError:
        return []
    found: list[dict[str, Any]] = []
    for name in names:
        if name.endswith(_SIDECAR) or not _SAFE_NAME.fullmatch(name):
            continue
        record = _sidecar(holding, name)
        if record is None or record.get("reason") not in FAILED_BACKUP_REASONS:
            continue
        try:
            if (holding / name).is_symlink() or not (holding / name).is_dir():
                continue
        except OSError:
            continue
        found.append(
            {
                "name": name,
                "quarantined_at": str(record.get("quarantined_at", "")),
                "size_bytes": record.get("size_bytes"),
            }
        )
    found.sort(key=lambda entry: (entry["quarantined_at"], entry["name"]))
    return found


def drop_failed_backups(
    backup_root: Path, *, keep: int, why: str, now: datetime
) -> list[dict[str, Any]]:
    """Remove quarantined failed backups beyond the newest ``keep``. They never had a valid,
    verified manifest, so no restorable-floor guard applies. Never raises."""
    holding = Path(backup_root) / QUARANTINE_DIR
    entries = failed_backup_entries(backup_root)
    dropped: list[dict[str, Any]] = []
    for entry in entries[: max(len(entries) - max(keep, 0), 0)]:
        name = entry["name"]
        try:
            shutil.rmtree(holding / name)  # does not follow symlinks
            (holding / f"{name}{_SIDECAR}").unlink(missing_ok=True)
            _fsync_dir(holding)
        except OSError as error:
            dropped.append({"status": "failed", "name": name, "reason": type(error).__name__})
            continue
        dropped.append(
            {
                "status": "dropped",
                "name": f"{QUARANTINE_DIR}/{name}",
                "size_bytes": entry["size_bytes"],
                "reason": why,
                "dropped_at": now.astimezone(UTC).isoformat(),
            }
        )
    return dropped


def purge_quarantine(
    backup_root: Path, policy: RetentionPolicy, *, now: datetime
) -> list[dict[str, Any]]:
    """Remove quarantined directories older than ``backup_quarantine_delete_after_days``.

    Does nothing unless that key is set. Before the first removal the same guard as every
    platform deletion runs: at least ``backup_min_restorable`` current-schema bundles must
    re-verify (full re-hash). A refusal returns one entry with ``status`` ``refused``. A
    directory without a readable sidecar (its write failed after the move) is as old as its
    newest change, and must also have been quiet for ``UNRESTORABLE_QUIET``."""
    days = getattr(policy, "backup_quarantine_delete_after_days", None)
    if days is None:
        return []
    root = Path(backup_root)
    holding = root / QUARANTINE_DIR
    try:
        if holding.is_symlink() or not holding.is_dir():
            return []
        names = sorted(os.listdir(holding))
    except OSError:
        return []
    due: list[tuple[str, datetime]] = []
    for name in names:
        if name.endswith(_SIDECAR):
            continue
        when = _quarantined_at(holding, name)
        try:
            plain = (holding / name).is_dir() and not (holding / name).is_symlink()
            if when is None and plain:
                changed = _newest_change(holding / name)
                when = changed if changed <= now - UNRESTORABLE_QUIET else None
        except OSError:
            plain = False
        if when is not None and plain and when <= now - timedelta(days=days):
            due.append((name, when))
    if not due:
        return []
    try:
        entries, _ = list_backups(root, verify=False)
        require_current_restorable(root, entries, policy.backup_min_restorable)
    except (BackupRetentionError, OSError) as error:
        return [{"status": "refused", "reason": str(error)[:300]}]
    purged: list[dict[str, Any]] = []
    for name, when in due:
        directory = holding / name
        try:
            size = _tree_bytes(directory)
            shutil.rmtree(directory)  # does not follow symlinks
            (holding / f"{name}{_SIDECAR}").unlink(missing_ok=True)
            _fsync_dir(holding)
        except OSError as error:
            purged.append({"status": "failed", "name": name, "reason": type(error).__name__})
            continue
        purged.append(
            {
                "status": "purged",
                "name": f"{QUARANTINE_DIR}/{name}",
                "size_bytes": size,
                "quarantined_at": when.isoformat(),
                "purged_at": now.astimezone(UTC).isoformat(),
            }
        )
    return purged


__all__ = [
    "FAILED_BACKUP_KEEP",
    "FAILED_BACKUP_REASONS",
    "QuarantineError",
    "REASON_FRESH_FAILED",
    "REASON_FRESH_UNVERIFIED",
    "REASON_STALE_STAGING",
    "drop_failed_backups",
    "failed_backup_entries",
    "plan_quarantine",
    "purge_quarantine",
    "quarantine",
    "quarantine_root",
]
