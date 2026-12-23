"""Read-only summary of the storage retention policy and its recent receipts.

Returns a small closed dict: no refs, no secrets and no paths (the one name shown is the largest
skipped entry's directory name inside the backup root). Malformed receipts are skipped and
counted, never raised, so a damaged file cannot hide the rest of the status.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .storage_retention_models import POLICY_FILE, RetentionPolicy, receipt_dir

RECEIPT_WINDOW = 30
SCHEDULE_SUFFIX = ".backup.json"  # scheduled-backup receipts share the receipt directory
SCHEDULE_WINDOW = 100
PRESSURE_SUFFIX = ".pressure.json"  # disk-pressure prune receipts (ADR 0289), same directory
PRESSURE_WINDOW = 5
QUARANTINE_WINDOW = timedelta(days=7)
_MAX_BYTES = 16 * 1024 * 1024


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _policy(state_dir: Path) -> RetentionPolicy | None:
    try:
        raw = (state_dir / POLICY_FILE).read_bytes()
        return RetentionPolicy.model_validate(json.loads(raw))
    except (OSError, ValueError):
        return None


def _summary(receipt: dict[str, Any]) -> dict[str, Any]:
    plan = receipt.get("plan")
    candidates = plan.get("candidates", []) if isinstance(plan, dict) else []
    planned = [c for c in candidates if isinstance(c, dict) and c.get("decision") == "delete"]
    deleted = receipt.get("deleted")
    failed = receipt.get("failed")
    return {
        "run_id": str(receipt["run_id"]),
        "finished_at": receipt.get("finished_at"),
        "mode": receipt["mode"],
        "trigger": receipt.get("trigger"),
        "deletions_planned": len(planned),
        "deleted_count": len(deleted) if isinstance(deleted, list) else 0,
        "bytes_freed": _int(receipt.get("bytes_freed")),
        "failed_count": len(failed) if isinstance(failed, list) else 0,
        "_reclaimable": sum(_int(c.get("size_bytes")) for c in planned),
        "_plan_digest": receipt.get("plan_digest"),
    }


def _read(path: Path) -> dict[str, Any] | None:
    try:
        if path.stat().st_size > _MAX_BYTES:
            return None
        receipt = json.loads(path.read_bytes())
        if not isinstance(receipt, dict) or receipt.get("mode") not in {
            "dry_run",
            "apply",
            "verify",
        }:
            return None
        if receipt["mode"] == "verify":
            unrestorable = receipt.get("unrestorable")
            mismatch = receipt.get("schema_mismatch")
            return {
                "mode": "verify",
                "finished_at": receipt.get("finished_at"),
                "status": str(receipt.get("status"))[:20],
                "restorable": _int(receipt.get("restorable")),
                "unrestorable_count": len(unrestorable) if isinstance(unrestorable, list) else 0,
                "schema_mismatch_count": len(mismatch) if isinstance(mismatch, list) else 0,
            }
        summary = _summary(receipt)
        plan = receipt.get("plan")
        skipped = plan.get("skipped") if isinstance(plan, dict) else None
        summary["_skipped"] = len(skipped) if isinstance(skipped, list) else 0
        return summary
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _text(value: Any, limit: int = 64) -> str | None:
    return value[:limit] if isinstance(value, str) else None


def _when(value: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _schedule_receipt(path: Path) -> dict[str, Any] | None:
    try:
        if path.stat().st_size > _MAX_BYTES:
            return None
        receipt = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(receipt, dict) or receipt.get("kind") != "scheduled_backup":
        return None
    if not isinstance(receipt.get("status"), str):
        return None
    return receipt


def _watermark(receipt: dict[str, Any]) -> int | None:
    for key in ("backup", "newest_verified"):
        entry = receipt.get(key)
        mark = entry.get("event_watermark") if isinstance(entry, dict) else None
        if isinstance(mark, int) and not isinstance(mark, bool) and mark >= 0:
            return mark
    return None


def _quarantine_bytes(policy: RetentionPolicy | None) -> int | None:
    """Bytes now in the quarantine under the backup root: 0 when there is none (or no backup
    root), ``None`` when it cannot be read."""
    if policy is None or policy.backup_root is None:
        return 0
    try:
        from .storage_retention_abandoned import quarantine_bytes

        return quarantine_bytes(Path(policy.backup_root))
    except Exception:  # noqa: BLE001 - a status read never raises
        return None


def schedule_status(state_dir: Path, *, now: datetime | None = None) -> dict[str, Any]:
    """Closed summary of the scheduled-backup receipts (newest first); never raises."""
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    try:
        policy = _policy(state_dir)
    except Exception:
        policy = None
    enabled = prune = rule_set = False
    if policy is not None:
        try:
            from .storage_retention_models import (
                prune_enabled,
                retention_rule_set,
                scheduled_enabled,
            )

            enabled = bool(scheduled_enabled(policy))
            prune = bool(prune_enabled(policy))
            rule_set = bool(retention_rule_set(policy))
        except Exception:
            enabled = prune = rule_set = False
    try:
        paths = sorted(
            (p for p in receipt_dir(state_dir).glob(f"*{SCHEDULE_SUFFIX}") if p.is_file()),
            key=lambda p: p.name,
            reverse=True,
        )[:SCHEDULE_WINDOW]
    except OSError:
        paths = []
    receipts: list[dict[str, Any]] = []
    unreadable = 0
    for path in paths:
        receipt = _schedule_receipt(path)
        if receipt is None:
            unreadable += 1
        else:
            receipts.append(receipt)
    quarantined = 0
    for receipt in receipts:
        finished = _when(receipt.get("finished_at")) or _when(receipt.get("started_at"))
        items = receipt.get("quarantined")
        if finished is not None and moment - finished <= QUARANTINE_WINDOW:
            quarantined += len(items) if isinstance(items, list) else 0
    newest = receipts[0] if receipts else None
    deferred = None
    if newest is not None and newest.get("reason") == "control_db_errors_recent":
        # A deferral (ADR 0311) is not an attempt: report the last real outcome, plus the
        # deferral, so it neither hides an earlier failure nor raises one by itself.
        info = newest.get("deferred") if isinstance(newest.get("deferred"), dict) else {}
        deferred = {
            "since": _text(info.get("since"), 40),
            "last_seen_at": _text(info.get("last_seen_at"), 40),
            "alert": info.get("alert") is True,
        }
        newest = next(
            (r for r in receipts[1:] if r.get("reason") != "control_db_errors_recent"), None
        )
    status = None
    reason = None
    recent_at = None
    if newest is not None:
        recent = newest.get("recent_backup")
        if isinstance(recent, dict):
            recent_at = _text(recent.get("created_at"), 40)
        status = _text(newest["status"], 20)
        reason = _text(newest.get("reason"))
        if status == "skipped" and reason in {"up_to_date", "recent_verified_backup"}:
            status = "up_to_date"
    live = newest.get("live_watermark") if newest else None
    return {
        "enabled": enabled,
        "prune_enabled": prune,
        "retention_rule_set": rule_set,
        "status": status if newest is not None else "none",
        "reason": reason,
        "finished_at": _text(newest.get("finished_at"), 40) if newest else None,
        # Time of the verified backup that stood in for a pass (ADR 0313), else None.
        "recent_backup_at": recent_at if reason == "recent_verified_backup" else None,
        "live_watermark": live if isinstance(live, int) and not isinstance(live, bool) else None,
        "newest_backup_event_watermark": _watermark(newest) if newest else None,
        "quarantined_count_7d": quarantined,
        "quarantine_bytes": _quarantine_bytes(policy),
        "deferred": deferred,
        "unreadable_receipts": unreadable,
    }


def _pressure_receipt(path: Path) -> dict[str, Any] | None:
    try:
        if path.stat().st_size > _MAX_BYTES:
            return None
        receipt = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(receipt, dict) or receipt.get("kind") != "disk_pressure_prune":
        return None
    if not isinstance(receipt.get("status"), str):
        return None
    return receipt


def _largest_skipped(receipt: dict[str, Any]) -> dict[str, Any] | None:
    """The biggest directory a refused prune found that no rule tracks, else ``None``.
    ``size_bytes`` is ``None`` when the receipt does not say."""
    skipped = receipt.get("skipped")
    rows = [r for r in skipped if isinstance(r, dict)] if isinstance(skipped, list) else []
    if not rows:
        return None
    row = max(rows, key=lambda item: _int(item.get("size_bytes")))
    size = row.get("size_bytes")
    return {
        "path": _text(row.get("path"), 200),
        "reason": _text(row.get("reason"), 200),
        "size_bytes": _int(size) if size is not None else None,
    }


def pressure_status(state_dir: Path) -> dict[str, Any]:
    """Closed summary of the newest disk-pressure prune receipt (ADR 0289); never raises.

    ``largest_skipped`` (``path``, ``reason``, ``size_bytes``) and ``untracked_bytes`` are present
    only when that receipt has them: a refused prune's does. Read them with ``.get()``.
    ``status`` is ``none`` when no tick ever found the backup filesystem under pressure."""
    enabled = False
    try:
        policy = _policy(state_dir)
        if policy is not None:
            from .storage_retention_models import disk_pressure_enabled

            enabled = bool(disk_pressure_enabled(policy)) and not policy.auto_apply
    except Exception:
        enabled = False
    try:
        paths = sorted(
            (p for p in receipt_dir(state_dir).glob(f"*{PRESSURE_SUFFIX}") if p.is_file()),
            key=lambda p: p.name,
            reverse=True,
        )[:PRESSURE_WINDOW]
    except OSError:
        paths = []
    newest = None
    unreadable = 0
    for path in paths:
        newest = _pressure_receipt(path)
        if newest is not None:
            break
        unreadable += 1
    if newest is None:
        return {
            "enabled": enabled,
            "status": "none",
            "reason": None,
            "finished_at": None,
            "last_seen_at": None,
            "repeat_count": 0,
            "deleted_count": 0,
            "bytes_freed": 0,
            "unreadable_receipts": unreadable,
        }
    deleted = newest.get("deleted")
    detail: dict[str, Any] = {}
    largest = _largest_skipped(newest)
    if largest is not None:
        detail["largest_skipped"] = largest
    if "untracked_bytes" in newest:
        detail["untracked_bytes"] = _int(newest["untracked_bytes"])
    return {
        **detail,
        "enabled": enabled,
        "status": _text(newest["status"], 20),
        "reason": _text(newest.get("reason"), 120),
        "finished_at": _text(newest.get("finished_at"), 40),
        "last_seen_at": _text(newest.get("last_seen_at"), 40),
        "repeat_count": _int(newest.get("repeat_count")),
        "deleted_count": len(deleted) if isinstance(deleted, list) else 0,
        "bytes_freed": _int(newest.get("bytes_freed")),
        "unreadable_receipts": unreadable,
    }


def retention_status(state_dir: Path) -> dict[str, Any]:
    policy = _policy(state_dir)
    try:
        names = sorted(
            (
                p
                for p in receipt_dir(state_dir).glob("*.json")
                if p.is_file()
                and not p.name.endswith(SCHEDULE_SUFFIX)
                and not p.name.endswith(PRESSURE_SUFFIX)
            ),
            key=lambda p: p.name,
            reverse=True,
        )[:RECEIPT_WINDOW]
    except OSError:
        names = []
    runs: list[dict[str, Any]] = []  # newest first
    unreadable = 0
    for path in names:
        summary = _read(path)
        if summary is None:
            unreadable += 1
        else:
            runs.append(summary)
    sweeps = [r for r in runs if r["mode"] == "verify"]
    runs = [r for r in runs if r["mode"] != "verify"]
    backups = {
        "last_verified_at": sweeps[0]["finished_at"] if sweeps else None,
        "restorable": sweeps[0]["restorable"] if sweeps else None,
        "unrestorable": sweeps[0]["unrestorable_count"] if sweeps else None,
        # intact backups of another schema version (an older or newer release restores them)
        "schema_mismatch": sweeps[0]["schema_mismatch_count"] if sweeps else None,
        "last_sweep_status": sweeps[0]["status"] if sweeps else None,
        "skipped_in_last_plan": runs[0]["_skipped"] if runs else None,
    }
    pending = None
    for run in runs:  # the newest dry run counts only if no apply is newer
        if run["mode"] == "apply":
            break
        pending = {
            "plan_digest": run["_plan_digest"],
            "deletions_planned": run["deletions_planned"],
            "bytes_reclaimable": run["_reclaimable"],
        }
        break
    last_run = {k: v for k, v in runs[0].items() if not k.startswith("_")} if runs else None
    return {
        "configured": policy is not None,
        "auto_apply": policy.auto_apply if policy else False,
        "timer_interval_seconds": policy.timer_interval_seconds if policy else None,
        "last_run": last_run,
        "backups": backups,
        "test_scratch": {
            "enabled": bool(policy and policy.reclaim_test_scratch),
            "max_age_hours": policy.test_scratch_max_age_hours if policy else None,
        },
        "pending_dry_run": pending,
        "totals": {
            "receipts": len(runs),
            "apply_runs": sum(r["mode"] == "apply" for r in runs),
            "dry_runs": sum(r["mode"] == "dry_run" for r in runs),
            "deleted_count": sum(r["deleted_count"] for r in runs),
            "bytes_freed": sum(r["bytes_freed"] for r in runs),
            "failed_count": sum(r["failed_count"] for r in runs),
        },
        "unreadable_receipts": unreadable,
        "scheduled": schedule_status(state_dir),
        "disk_pressure": pressure_status(state_dir),
    }
