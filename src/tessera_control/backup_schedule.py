"""Scheduled control database backup, run from the storage retention timer (ADR 0285).

One pass: decide whether a backup is due, take the maintenance lock SHARED (never probe for
exclusive: a running service holds the lock shared, so a probe would always fail against it),
move damaged and abandoned directories into the quarantine, compare the live event watermark
with the newest verified backup, check disk room, write the backup into a staging directory,
verify it with restore's own validation, rename it into place, then prune and purge under the
retention floor. Every pass that does something leaves one receipt; the pass never raises.

Receipts are ``<stamp>Z-<run id>.backup.json`` in the storage retention receipt directory, the
newest ``SCHEDULE_KEEP`` kept. A pass that is merely not due, or disabled, leaves none.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import threading
import uuid
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import deploy_state, disk_guard, maintenance_lock, recovery, storage_retention
from .storage_retention_backups import (
    _tree_bytes,
    newest_verified_current,
)
from .storage_retention_models import (
    AUTO_PREFIX,
    RetentionPolicy,
    prune_enabled,
    receipt_dir,
    scheduled_enabled,
)
from .storage_retention_quarantine import (
    REASON_FRESH_UNVERIFIED,
    plan_quarantine,
    purge_quarantine,
    quarantine,
)
from .storage_retention_verify_cache import FingerprintError, fingerprint

log = logging.getLogger(__name__)

SCHEDULE_SUFFIX = ".backup.json"
SCHEDULE_KEEP = 90
PASS_LOCK = storage_retention.PASS_LOCK
RETRY_AFTER = timedelta(hours=1)
_SCAN_LIMIT = 20  # receipts read when looking for the last attempt
_RECEIPT_BYTES = 1 << 20
_STAMP = "%Y%m%dT%H%M%SZ"


def _now() -> datetime:
    return datetime.now(UTC)


def live_watermark(state_dir: Path) -> int:
    """The highest event cursor now in the control database (read-only connection)."""
    database = (Path(state_dir) / "tessera.sqlite3").absolute()
    connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        return int(connection.execute("SELECT COALESCE(MAX(cursor), 0) FROM events").fetchone()[0])
    finally:
        connection.close()


def _backup_unrecorded(state_dir: Path, output: Path, *, max_bytes: int) -> dict[str, Any]:
    """An online backup that leaves the health record to the pass (after verification)."""
    return recovery.backup_state(state_dir, output, max_bytes=max_bytes, record_health=False)


@dataclass
class Deps:
    """The effects of a pass, replaceable in tests."""

    backup: Callable[..., dict[str, Any]] = _backup_unrecorded
    verify: Callable[[Path], dict[str, Any]] = recovery.verify_restorable
    estimate: Callable[[Path], int] = deploy_state._estimate_backup_bytes
    watermark: Callable[[Path], int] = live_watermark
    usage: disk_guard.Usage | None = None
    clock: Callable[[], datetime] = field(default=_now)
    # Operator backup health is written only once the outcome is known: success after the
    # fresh bundle verifies, failure when the backup or its verification fails.
    health: Callable[..., None] = recovery.record_backup_health


def _parse(value: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _receipts(state_dir: Path) -> list[Path]:
    try:
        return sorted(
            (p for p in receipt_dir(state_dir).glob(f"*{SCHEDULE_SUFFIX}") if p.is_file()),
            key=lambda p: p.name,
            reverse=True,
        )
    except OSError:
        return []


def _read_receipt(path: Path) -> dict[str, Any] | None:
    try:
        if path.stat().st_size > _RECEIPT_BYTES:
            return None
        value = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("kind") != "scheduled_backup":
        return None
    return value


def latest_receipts(state_dir: Path, limit: int = 5) -> list[dict[str, Any]]:
    """The newest readable receipts, newest first."""
    found: list[dict[str, Any]] = []
    for path in _receipts(state_dir)[: max(limit, 0) + _SCAN_LIMIT]:
        value = _read_receipt(path)
        if value is not None:
            found.append(value)
        if len(found) >= limit:
            break
    return found


def _is_attempt(receipt: dict[str, Any]) -> bool:
    status, reason = receipt.get("status"), receipt.get("reason")
    if receipt.get("mode") != "apply":
        return False
    if status in {"complete", "failed", "refused"}:
        return True
    return status == "skipped" and reason == "up_to_date"


def last_attempt(state_dir: Path) -> dict[str, Any] | None:
    """The newest receipt of an actual attempt (a backup, a failure, a refusal or an
    up-to-date check); skips for busy maintenance, dry runs and unreadable files do not count."""
    for receipt in latest_receipts(state_dir, _SCAN_LIMIT):
        if _is_attempt(receipt):
            return receipt
    return None


def due(state_dir: Path, policy: RetentionPolicy, now: datetime) -> tuple[bool, str]:
    """``(True, "due")`` once the interval has passed since the last attempt, ``(True, "retry")``
    an hour after a failure or refusal, else ``(False, "not_due")``."""
    last = last_attempt(state_dir)
    if last is None:
        return True, "due"
    at = _parse(last.get("finished_at")) or _parse(last.get("started_at"))
    if at is None:
        return True, "due"
    elapsed = now - at
    failed = last.get("status") == "failed" or (
        last.get("status") == "refused" and last.get("reason") != "over_cap"
    )
    if failed and elapsed >= RETRY_AFTER:
        return True, "retry"
    if not failed and elapsed >= timedelta(hours=policy.scheduled_backup_interval_hours):
        return True, "due"
    return False, "not_due"


class _Pass:
    """One pass's receipt, rewritten after every step."""

    def __init__(
        self, state_dir: Path, deps: Deps, now: datetime | None, trigger: str, apply: bool
    ):
        self.state_dir, self.deps, self.fixed_now = state_dir, deps, now
        self.run_id = uuid.uuid4().hex
        self.now = now or deps.clock()
        stamp = self.now.astimezone(UTC).strftime("%Y%m%dT%H%M%S%f")
        self.name = f"{stamp}Z-{self.run_id}{SCHEDULE_SUFFIX}"
        self.persist = apply
        self.receipt: dict[str, Any] = {
            "run_id": self.run_id,
            "kind": "scheduled_backup",
            "trigger": trigger,
            "mode": "apply" if apply else "dry_run",
            "started_at": self.now.isoformat(),
            "finished_at": None,
            "status": "started",
            "reason": None,
            "policy_digest": None,
            "live_watermark": None,
            "watermark_regressed": False,
            "newest_verified": None,
            "backup": None,
            "disk": {
                "before": None,
                "after": None,
                "estimate_bytes": None,
                "required_bytes": None,
            },
            "quarantined": [],
            "quarantine_purged": [],
            "retention": None,
            "alerts": [],
        }

    def clock(self) -> datetime:
        return self.fixed_now or self.deps.clock()

    def save(self) -> None:
        if not self.persist:
            return
        storage_retention._write_receipt(receipt_dir(self.state_dir), self.name, self.receipt)

    def finish(self, status: str, reason: str | None = None) -> dict[str, Any]:
        self.receipt.update(status=status, reason=reason, finished_at=self.clock().isoformat())
        alerts: list[str] = self.receipt["alerts"]
        for code, wanted in (
            ("scheduled_backup_failed", status == "failed"),
            ("scheduled_backup_refused", status == "refused"),
            ("backup_quarantined", bool(self.receipt["quarantined"])),
        ):
            if wanted and code not in alerts:
                alerts.append(code)
        try:
            self.save()
            if self.persist:
                self.rotate()
        except Exception as error:  # noqa: BLE001 - a receipt problem must not raise out
            log.error("scheduled backup receipt not written: %s", type(error).__name__)
        return self.receipt

    def skip(self, reason: str) -> dict[str, Any]:
        """End a pass that did nothing worth a receipt (disabled, not due): no file is written."""
        self.receipt.update(status="skipped", reason=reason, finished_at=self.clock().isoformat())
        return self.receipt

    def rotate(self) -> None:
        for old in _receipts(self.state_dir)[SCHEDULE_KEEP:]:
            old.unlink(missing_ok=True)


def _disk_view(usage: disk_guard.Usage, root: Path, thresholds: Any) -> dict[str, Any]:
    total, _used, free = usage(root)
    return {"free_bytes": free, "total_bytes": total, "level": disk_guard.level(free, thresholds)}


def _summary(candidate: Any, manifest: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": candidate.path,
        "backup_id": candidate.ref,
        "event_watermark": manifest.get("event_watermark"),
        "created_at": candidate.created_at,
    }


def _prune(
    state_dir: Path,
    policy: RetentionPolicy,
    run: _Pass,
    *,
    apply: bool,
) -> dict[str, Any]:
    """Prune backups under the retention floor; a refusal is reported, never raised."""
    minimum = policy.backup_min_restorable
    try:
        plan = storage_retention.build_plan(
            state_dir, policy, now=run.now, backups_only=True, min_current_main=minimum
        )
        count = len(plan.deletions())
        if not apply:
            return {
                "run_id": None,
                "status": "dry_run",
                "deleted": 0,
                "bytes_freed": 0,
                "reason": None,
                "would_delete": count,
            }
        if count == 0:
            return {
                "run_id": None,
                "status": "complete",
                "deleted": 0,
                "bytes_freed": 0,
                "reason": None,
            }
        result = storage_retention.run(
            state_dir,
            mode="apply",
            trigger=run.receipt["trigger"]
            if run.receipt["trigger"] in {"timer", "manual"}
            else "manual",
            expect_plan_digest=plan.digest(),
            now=run.now,
            backups_only=True,
            min_current_main=minimum,
            holding_pass_lock=True,  # an applying pass holds it for its whole writing part
        )
    except Exception as error:  # noqa: BLE001 - a refused or failed prune must not end the pass
        return {
            "run_id": None,
            "status": "refused",
            "deleted": 0,
            "bytes_freed": 0,
            "reason": storage_retention._reason(error),
        }
    return {
        "run_id": result.get("run_id"),
        "status": result.get("status"),
        "deleted": len(result.get("deleted", [])),
        "bytes_freed": result.get("bytes_freed", 0),
        "reason": result.get("reason"),
    }


def _quarantine_step(
    state_dir: Path, policy: RetentionPolicy, run: _Pass, root: Path, apply: bool
) -> None:
    cache = storage_retention.verify_cache(state_dir, policy, run.now)
    items = plan_quarantine(root, now=run.now, cache=cache)
    if apply:  # a dry run never writes the verify cache
        cache.save()
    moved: list[dict[str, Any]] = []
    for item in items:
        if not apply:
            moved.append(
                {
                    "name": item["name"],
                    "moved_to": None,
                    "reason": item["reason"],
                    "size_bytes": item["size_bytes"],
                    "fingerprint": item["fingerprint"],
                    "quarantined_at": None,
                }
            )
            continue
        try:
            moved.append(quarantine(root, item, now=run.now, run_id=run.run_id))
        except Exception as error:  # noqa: BLE001 - one directory must not stop the pass
            log.error("backup quarantine skipped one directory: %s", type(error).__name__)
            run.receipt.setdefault("quarantine_failed", []).append(
                {"name": item["name"], "reason": storage_retention._reason(error)}
            )
    run.receipt["quarantined"] = moved
    run.save()


def _fsync_dir(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _make_backup(
    state_dir: Path, policy: RetentionPolicy, run: _Pass, root: Path, max_bytes: int
) -> tuple[str, str | None]:
    """Backup into staging, verify, rename into place. Returns ``(status, reason)``."""
    deps = run.deps
    stamp = run.now.astimezone(UTC).strftime(_STAMP)
    staging, final = root / f".backup-auto-{stamp}.partial", root / f"{AUTO_PREFIX}{stamp}"
    if os.path.lexists(final) or os.path.lexists(staging):
        return "failed", "backup_name_in_use"
    try:
        manifest = deps.backup(state_dir, staging, max_bytes=max_bytes)
    except Exception as error:  # noqa: BLE001 - recorded, the pass ends as failed
        reason = storage_retention._reason(error)
        deps.health(state_dir, manifest=None, failure=True)
        removed = False
        if os.path.lexists(staging) and not (staging / "manifest.json").exists():
            # Nothing restorable was ever in it and this pass made it: do not leak the space.
            try:
                shutil.rmtree(staging)
                removed = True
            except OSError:
                pass
        run.receipt["backup"] = {
            "name": final.name,
            "backup_id": None,
            "size_bytes": 0,
            "sha256": None,
            "event_watermark": None,
            "schema_version": None,
            "verified": False,
            "verify_error": reason,
            "staging_removed": removed,
        }
        return "failed", f"backup_failed: {reason}"
    run.receipt["backup"] = {
        "name": final.name,
        "backup_id": manifest.get("backup_id"),
        "size_bytes": 0,
        "sha256": manifest.get("sha256"),
        "event_watermark": manifest.get("event_watermark"),
        "schema_version": manifest.get("schema_version"),
        "verified": False,
        "verify_error": None,
    }
    run.save()
    try:
        deps.verify(staging)
    except Exception as error:  # noqa: BLE001 - an unverified fresh bundle is set aside
        reason = storage_retention._reason(error)
        deps.health(state_dir, manifest=None, failure=True)
        run.receipt["backup"]["verify_error"] = reason
        try:
            item = {
                "name": staging.name,
                "reason": REASON_FRESH_UNVERIFIED,
                "check": "fresh",
                "fingerprint": fingerprint(staging),
            }
            run.receipt["quarantined"].append(
                quarantine(root, item, now=run.now, run_id=run.run_id)
            )
        except (Exception, FingerprintError) as moving:  # noqa: BLE001
            run.receipt["backup"]["quarantine_error"] = storage_retention._reason(moving)
        return "failed", f"fresh_backup_unverified: {reason}"
    os.rename(staging, final)
    _fsync_dir(root)
    run.receipt["backup"]["size_bytes"] = _tree_bytes(final)
    run.receipt["backup"]["verified"] = True
    deps.health(state_dir, manifest=manifest, failure=False)
    return "complete", None


def _pass_lock(state_dir: Path):
    """The retention pass lock (see ``storage_retention.pass_lock``), held for the whole writing
    part of a pass so two passes, or a pass and a manual apply, never write at once."""
    return storage_retention.pass_lock(state_dir)


def _pass(
    state_dir: Path,
    run: _Pass,
    *,
    trigger: str,
    apply: bool,
    force: bool,
    stop: threading.Event | None,
) -> dict[str, Any]:
    deps = run.deps
    policy = storage_retention.load_policy(state_dir)
    if policy is None or policy.backup_root is None:
        return run.skip("no_backup_root")
    if not scheduled_enabled(policy):
        return run.skip("disabled")
    run.receipt["policy_digest"] = storage_retention.policy_digest(policy)
    if trigger == "timer" and not force:
        is_due, why = due(state_dir, policy, run.now)
        if not is_due:
            return run.skip(why)
    if stop is not None and stop.is_set():
        return run.finish("skipped", "stopping")
    stack = ExitStack()
    try:
        stack.enter_context(maintenance_lock.shared(state_dir))
    except maintenance_lock.MaintenanceBusy:
        return run.finish("skipped", "maintenance_busy")
    with stack:
        if apply:
            try:
                stack.enter_context(_pass_lock(state_dir))
            except BlockingIOError:
                return run.finish("skipped", "pass_busy")
        return _locked_pass(state_dir, policy, run, apply=apply, force=force, stop=stop, deps=deps)


def _locked_pass(
    state_dir: Path,
    policy: RetentionPolicy,
    run: _Pass,
    *,
    apply: bool,
    force: bool,
    stop: threading.Event | None,
    deps: Deps,
) -> dict[str, Any]:
    root = Path(policy.backup_root or "")
    usage = deps.usage or shutil.disk_usage
    thresholds = disk_guard.thresholds_from(policy)
    run.save()
    status, reason = "complete", None
    attempt_backup = True
    cache = storage_retention.verify_cache(state_dir, policy, run.now)

    if policy.backup_quarantine:
        _quarantine_step(state_dir, policy, run, root, apply)

    live = deps.watermark(state_dir)
    run.receipt["live_watermark"] = live
    newest = newest_verified_current(root, cache)
    if apply:  # a dry run never writes the verify cache
        cache.save()
    if newest is not None:
        candidate, manifest = newest
        run.receipt["newest_verified"] = _summary(candidate, manifest)
        mark = manifest.get("event_watermark")
        if isinstance(mark, int):
            if live == mark and not force:
                status, reason, attempt_backup = "skipped", "up_to_date", False
            elif live < mark:
                run.receipt["watermark_regressed"] = True
    run.save()

    max_bytes = policy.scheduled_backup_max_bytes or recovery.MAX_CONFIGURABLE_BACKUP_BYTES
    if attempt_backup:
        estimate = int(deps.estimate(state_dir))
        run.receipt["disk"]["estimate_bytes"] = estimate
        run.receipt["disk"]["before"] = _disk_view(usage, root, thresholds)
        if estimate > max_bytes:
            status, reason, attempt_backup = "refused", "over_cap", False
        else:
            room = disk_guard.check_backup_room(root, estimate, thresholds, usage=usage)
            run.receipt["disk"]["required_bytes"] = room.get("required_bytes")
            if not room.get("ok") and apply and prune_enabled(policy):
                run.receipt["retention"] = _prune(state_dir, policy, run, apply=True)
                room = disk_guard.check_backup_room(root, estimate, thresholds, usage=usage)
                run.receipt["disk"]["required_bytes"] = room.get("required_bytes")
            if not room.get("ok"):
                status, reason, attempt_backup = "refused", str(room.get("reason")), False
        run.save()

    if attempt_backup and stop is not None and stop.is_set():
        status, reason, attempt_backup = "skipped", "stopping", False

    if attempt_backup:
        if not apply:
            status, reason = "skipped", "dry_run_would_back_up"
        else:
            status, reason = _make_backup(state_dir, policy, run, root, max_bytes)
        run.save()

    if status != "failed" and reason != "stopping":
        if run.receipt["retention"] is None and prune_enabled(policy):
            run.receipt["retention"] = _prune(state_dir, policy, run, apply=apply)
        run.save()
        if apply and getattr(policy, "backup_quarantine_delete_after_days", None) is not None:
            try:
                run.receipt["quarantine_purged"] = purge_quarantine(root, policy, now=run.now)
            except Exception as error:  # noqa: BLE001
                run.receipt["quarantine_purged"] = [
                    {"status": "failed", "reason": storage_retention._reason(error)}
                ]
            run.save()
    try:
        after = _disk_view(usage, root, thresholds)
        run.receipt["disk"]["after"] = after
        if after["level"] == "floor":
            run.receipt["alerts"].append("disk_space_floor")
        elif after["level"] == "warn":
            run.receipt["alerts"].append("disk_space_low")
    except OSError:
        pass
    return run.finish(status, reason)


def scheduled_pass(
    state_dir: Path,
    *,
    trigger: str = "timer",
    apply: bool = True,
    force: bool = False,
    now: datetime | None = None,
    stop: threading.Event | None = None,
    deps: Deps | None = None,
) -> dict[str, Any]:
    """Run one scheduled backup pass and return its receipt; never raises.

    ``trigger`` is ``timer`` (obeys the interval) or ``manual`` (always runs). ``apply=False``
    plans only: no backup, no move, no deletion, no receipt file. ``force`` backs up even
    though the newest verified backup already holds the live watermark."""
    state_dir = Path(state_dir)
    deps = deps or Deps()
    run: _Pass | None = None
    try:
        run = _Pass(state_dir, deps, now, trigger, apply)
        result = _pass(state_dir, run, trigger=trigger, apply=apply, force=force, stop=stop)
    except BaseException as error:  # noqa: BLE001 - the timer must survive anything
        if isinstance(error, KeyboardInterrupt | SystemExit):
            raise
        log.error("scheduled backup pass failed: %s", type(error).__name__)
        try:
            reason = (
                storage_retention._reason(error)
                if isinstance(error, Exception)
                else type(error).__name__
            )
        except Exception:  # noqa: BLE001
            reason = type(error).__name__
        if run is None:
            return {"kind": "scheduled_backup", "status": "failed", "reason": reason}
        return run.finish("failed", reason)
    return result


__all__ = [
    "Deps",
    "RETRY_AFTER",
    "SCHEDULE_KEEP",
    "SCHEDULE_SUFFIX",
    "due",
    "last_attempt",
    "latest_receipts",
    "live_watermark",
    "scheduled_pass",
]
