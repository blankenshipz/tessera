"""Free-space levels for the state and backup filesystems (read-only advice and a small guard).

Three byte thresholds come from the operator's retention policy (all optional):
``disk_warn_free_bytes``, ``disk_floor_free_bytes`` and ``disk_backup_margin_bytes``. A
filesystem with less free space than the floor is at the ``floor`` level, less than the warn
threshold is ``warn``, anything else is ``ok``. Free space is always read through an injectable
``usage`` callable (``shutil.disk_usage`` compatible) so tests never depend on the real disk.
Nothing here prints a filesystem path.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .deploy_check import Finding
from .store import DATABASE_NAME, StoreError

Usage = Callable[[Path], tuple[int, int, int]]
Level = Literal["ok", "warn", "floor"]

DEFAULT_WARN = 5 << 30
DEFAULT_FLOOR = 1 << 30
DEFAULT_MARGIN = 1 << 30
_COMPACT_COMMAND = "tessera db compact"

# Tests of other modules may replace this hook; it is used whenever ``usage`` is None.
_usage: Usage = shutil.disk_usage


class DiskFloor(StoreError):
    """A nonessential write was refused because the filesystem is below the disk floor."""


@dataclass(frozen=True)
class DiskThresholds:
    warn_free_bytes: int = DEFAULT_WARN
    floor_free_bytes: int = DEFAULT_FLOOR
    backup_margin_bytes: int = DEFAULT_MARGIN

    def as_dict(self) -> dict[str, int]:
        return {
            "warn_free_bytes": self.warn_free_bytes,
            "floor_free_bytes": self.floor_free_bytes,
            "backup_margin_bytes": self.backup_margin_bytes,
        }


def _int_or(value: Any, default: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return default
    return value


def thresholds_from(policy: Any | None) -> DiskThresholds:
    """Thresholds from a policy object; absent attributes and a missing policy use defaults."""
    return DiskThresholds(
        warn_free_bytes=_int_or(getattr(policy, "disk_warn_free_bytes", None), DEFAULT_WARN),
        floor_free_bytes=_int_or(getattr(policy, "disk_floor_free_bytes", None), DEFAULT_FLOOR),
        backup_margin_bytes=_int_or(
            getattr(policy, "disk_backup_margin_bytes", None), DEFAULT_MARGIN
        ),
    )


def level(free: int, t: DiskThresholds) -> Level:
    if free < t.floor_free_bytes:
        return "floor"
    if free < t.warn_free_bytes:
        return "warn"
    return "ok"


def backup_requirement(estimate: int, t: DiskThresholds) -> int:
    """Free bytes a backup of ``estimate`` bytes needs: 10% plus the margin, and enough that the
    backup filesystem still has the warn threshold free afterwards (the warn threshold is never
    below the floor, so this also covers the floor)."""
    return max(estimate + estimate // 10 + t.backup_margin_bytes, estimate + t.warn_free_bytes)


def _measure(path: Path, usage: Usage | None) -> tuple[int, int]:
    """(total, free) for the filesystem holding ``path`` (its nearest existing ancestor)."""
    reader = usage if usage is not None else _usage
    probe = Path(path)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    total, _used, free = reader(probe)
    return int(total), int(free)


def check_backup_room(
    backup_root: Path, estimate: int, t: DiskThresholds, *, usage: Usage | None = None
) -> dict[str, Any]:
    """Whether a backup of ``estimate`` bytes fits on the backup filesystem."""
    required = backup_requirement(estimate, t)
    _total, free = _measure(backup_root, usage)
    current = level(free, t)
    reason: str | None = None
    if current == "floor":
        reason = "disk_floor"
    elif free < required:
        reason = "disk_insufficient"
    return {
        "ok": reason is None,
        "reason": reason,
        "free_bytes": free,
        "required_bytes": required,
        "level": current,
    }


def require_room(
    path: Path, purpose: str, policy: Any | None = None, *, usage: Usage | None = None
) -> None:
    """Raise ``DiskFloor`` when the filesystem holding ``path`` is below the disk floor."""
    t = thresholds_from(policy)
    _total, free = _measure(path, usage)
    if free < t.floor_free_bytes:
        raise DiskFloor(
            f"{purpose} refused: {free} bytes free is below the disk floor "
            f"{t.floor_free_bytes} bytes"
        )


def _device(path: Path) -> int | None:
    probe = Path(path)
    while True:
        try:
            return os.stat(probe).st_dev
        except OSError:
            if probe.parent == probe:
                return None
            probe = probe.parent


def disk_state(
    state_dir: Path,
    policy: Any | None = None,
    *,
    usage: Usage | None = None,
    compaction: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Free-space report for the state and backup filesystems. Never raises; no paths."""
    t = thresholds_from(policy)
    targets: list[tuple[str, Path]] = [("state", Path(state_dir))]
    backup_root = getattr(policy, "backup_root", None)
    if isinstance(backup_root, str) and backup_root:
        targets.append(("backup_root", Path(backup_root)))
    groups: list[tuple[int | None, list[str], Path]] = []
    for role, path in targets:
        device = _device(path)
        for entry in groups:
            if device is not None and entry[0] == device:
                entry[1].append(role)
                break
        else:
            groups.append((device, [role], path))
    filesystems: list[dict[str, Any]] = []
    levels: list[str] = []
    for _device_id, roles, path in groups:
        try:
            total, free = _measure(path, usage)
        except Exception:
            levels.append("unknown")
            filesystems.append(
                {"roles": roles, "total_bytes": None, "free_bytes": None, "level": "unknown"}
            )
            continue
        current = level(free, t)
        levels.append(current)
        filesystems.append(
            {"roles": roles, "total_bytes": total, "free_bytes": free, "level": current}
        )
    if "floor" in levels:
        overall = "floor"
    elif "unknown" in levels:
        overall = "unknown"
    elif "warn" in levels:
        overall = "warn"
    else:
        overall = "ok"
    alerts: list[dict[str, str]] = []
    if overall == "floor":
        alerts.append({"code": "disk_space_floor", "severity": "critical"})
    elif overall == "warn":
        alerts.append({"code": "disk_space_low", "severity": "warning"})
    elif overall == "unknown":
        alerts.append({"code": "disk_state_unknown", "severity": "warning"})
    suggestions: list[dict[str, str]] = []
    if compaction and compaction.get("recommended") is True:
        suggestions.append(
            {
                "code": "db_compact",
                "command": _COMPACT_COMMAND,
                "note": "stop the service first",
            }
        )
    return {
        "level": overall,
        "filesystems": filesystems,
        "thresholds": t.as_dict(),
        "alerts": alerts,
        "suggestions": suggestions,
    }


def _compaction_hint(state_dir: Path) -> dict[str, Any] | None:
    database = Path(state_dir) / DATABASE_NAME
    try:
        if not database.is_file():
            return None
        from . import db_compaction_health

        uri = f"{database.resolve().as_uri()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            return db_compaction_health.recommendation(connection)
        finally:
            connection.close()
    except Exception:
        return None


def check_disk(state_dir: Path, *, usage: Usage | None = None) -> Finding:
    """Deploy-check finding ``disk.state``: ok or warn, never blocks a deploy."""
    notes: list[str] = []
    policy: Any | None = None
    try:
        from .storage_retention import load_policy

        policy = load_policy(Path(state_dir))
    except Exception:
        notes.append("The retention policy file is invalid; default thresholds were used.")
    try:
        state = disk_state(
            state_dir, policy, usage=usage, compaction=_compaction_hint(Path(state_dir))
        )
    except Exception:
        state = {"level": "unknown", "filesystems": [], "thresholds": {}, "alerts": []}
    detail: dict[str, Any] = dict(state)
    if notes:
        detail["notes"] = notes
    overall = state["level"]
    if overall == "ok":
        return Finding(
            "disk.state", "disk", "ok", "Free disk space is above the warn threshold.", detail
        )
    if overall == "floor":
        summary = "Free disk space is below the disk floor; free space before growing state."
    elif overall == "warn":
        summary = "Free disk space is below the warn threshold."
    else:
        summary = "Free disk space could not be measured."
    return Finding("disk.state", "disk", "warn", summary, detail)
