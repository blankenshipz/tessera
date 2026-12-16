"""Disk-pressure backup prune, checked on every storage retention timer tick (ADR 0289).

The scheduled backup pass prunes only on the passes that take a backup (about once a day), so
when free space on the backup filesystem fell below the policy's ``disk_free_min_bytes`` between
those passes, an operator had to list a backups-only plan and apply it by hand. This step does
the same on every tick, through the same code path:

1. Cheap check: read free space on the backup filesystem. At or above the threshold the tick
   does nothing else and writes nothing (unless the last pressure receipt was a refusal or a
   failure: then one ``cleared`` receipt ends the alert). A report-only policy (the step not
   enabled) still reads free space when it has a threshold: below it, the step leaves a
   ``skipped`` receipt with reason ``disabled: <why>`` and a warning, and deletes nothing.
2. Below it: take the maintenance lock shared (a restore, compaction or other exclusive
   maintenance makes the step wait for the next tick) and the retention pass lock (a manual or
   agent apply, or the scheduled pass, makes it wait too), build the backups-only plan under
   the ``backup_min_restorable`` floor, and apply exactly that plan with its digest through
   ``storage_retention.run`` (re-verification right before the first deletion, per-backup
   reasons such as ``disk_pressure`` and a retention receipt).
3. Fail closed: free space that cannot be read, a plan that cannot be built, a floor that
   cannot be proven or nothing left to remove ends in a ``refused`` pressure receipt, which
   operator health reports. Nothing is deleted.
4. Migration transition: while too few current-schema backups verify (a migrating deploy),
   the floor is met by the newest verified older-schema bundles (``storage_retention_backups``);
   the receipt then carries ``floor_mode: "transition"`` and the kept bundles' schemas. A
   current-schema backup on disk that fails verification keeps the strict floor instead; the
   receipt then carries ``transition_blocked`` (a plain reason).

At most one prune runs per tick: the step does not run when the scheduled pass already deleted
a backup in this tick (a ``skipped`` / ``pruned_this_tick`` receipt), nor when ``auto_apply`` is
set (the tick's own apply already covers disk pressure). These stay-out receipts are not written
while the newest pressure receipt is a refusal or failure, so that alert is not hidden.
A repeated identical refusal or skip updates the newest pressure receipt instead of adding one.
The step never raises.

Receipts are ``<stamp>Z-<run id>.pressure.json`` in the retention receipt directory; the newest
``PRESSURE_KEEP`` are kept.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from collections.abc import Callable
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from . import maintenance_lock, storage_retention
from . import storage_retention_pacing as pacing
from .storage_retention_models import (
    RetentionPolicy,
    disk_pressure_enabled,
    receipt_dir,
)
from .storage_retention_quarantine import drop_failed_backups

log = logging.getLogger(__name__)

PRESSURE_SUFFIX = ".pressure.json"
PRESSURE_KEEP = 90
KIND = "disk_pressure_prune"
# A repeated refusal or skip refreshes the newest receipt for this long, then a new one is written.
REPEAT_WINDOW = timedelta(hours=24)
_RECEIPT_BYTES = 1 << 20
ALERTING = frozenset({"refused", "failed"})


def _now() -> datetime:
    return datetime.now(UTC)


def _receipts(state_dir: Path) -> list[Path]:
    try:
        return sorted(
            (p for p in receipt_dir(state_dir).glob(f"*{PRESSURE_SUFFIX}") if p.is_file()),
            key=lambda p: p.name,
            reverse=True,
        )
    except OSError:
        return []


def _read(path: Path) -> dict[str, Any] | None:
    try:
        if path.stat().st_size > _RECEIPT_BYTES:
            return None
        value = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("kind") != KIND:
        return None
    if not isinstance(value.get("status"), str):
        return None
    return value


def latest(state_dir: Path) -> tuple[Path, dict[str, Any]] | None:
    """The newest readable pressure receipt and its path, or ``None``."""
    for path in _receipts(state_dir)[:5]:
        value = _read(path)
        if value is not None:
            return path, value
    return None


def _parse(value: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


class _Step:
    def __init__(self, state_dir: Path, policy: RetentionPolicy, now: datetime) -> None:
        self.state_dir, self.now = state_dir, now
        self.run_id = uuid.uuid4().hex
        stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%S%f")
        self.name = f"{stamp}Z-{self.run_id}{PRESSURE_SUFFIX}"
        self.receipt: dict[str, Any] = {
            "run_id": self.run_id,
            "kind": KIND,
            "trigger": "timer",
            "started_at": now.isoformat(),
            "finished_at": None,
            "last_seen_at": now.isoformat(),
            "repeat_count": 1,
            "status": "started",
            "reason": None,
            "policy_digest": storage_retention.policy_digest(policy),
            "threshold_bytes": policy.disk_free_min_bytes,
            "min_restorable": policy.backup_min_restorable,
            "free_bytes": None,
            "free_after_bytes": None,
            "plan_digest": None,
            "retention_run_id": None,
            "deleted": [],
            "failed": [],
            "bytes_freed": 0,
            "alerts": [],
        }

    def finish(self, status: str, reason: str | None = None) -> dict[str, Any]:
        self.receipt.update(status=status, reason=reason, finished_at=_now().isoformat())
        if status in ALERTING:
            self.receipt["alerts"] = [f"disk_pressure_prune_{status}"]
        try:
            if status in {"refused", "skipped"} and self._refresh_repeat():
                return self.receipt
            storage_retention._write_receipt(receipt_dir(self.state_dir), self.name, self.receipt)
            for old in _receipts(self.state_dir)[PRESSURE_KEEP:]:
                old.unlink(missing_ok=True)
        except Exception as error:  # noqa: BLE001 - a receipt problem must not raise out
            log.error("disk pressure receipt not written: %s", type(error).__name__)
        return self.receipt

    def _refresh_repeat(self) -> bool:
        """Fold a repeat of the newest receipt's refusal or skip into it (no receipt spam)."""
        found = latest(self.state_dir)
        if found is None:
            return False
        path, previous = found
        same = all(
            previous.get(key) == self.receipt.get(key)
            for key in ("status", "reason", "plan_digest", "policy_digest")
        )
        started = _parse(previous.get("started_at"))
        if not same or started is None or self.now - started > REPEAT_WINDOW:
            return False
        count = previous.get("repeat_count")
        previous["repeat_count"] = (count if isinstance(count, int) else 1) + 1
        previous["last_seen_at"] = self.now.isoformat()
        previous["free_bytes"] = self.receipt["free_bytes"]
        storage_retention._write_receipt(receipt_dir(self.state_dir), path.name, previous)
        self.receipt = previous
        return True


def _disabled_reason(policy: RetentionPolicy | None) -> str:
    if policy is None:
        return "no_policy"
    if policy.backup_root is None or policy.disk_free_min_bytes is None:
        return "no_threshold"
    if policy.scheduled_backup_prune is False:
        return "scheduled_backup_prune_false"
    if policy.disk_pressure_auto_apply is False:
        return "disk_pressure_auto_apply_false"
    return "pruning_not_enabled"


def pressure_pass(
    state_dir: Path,
    policy: RetentionPolicy | None = None,
    *,
    now: datetime | None = None,
    free_bytes: Callable[[], int] | None = None,
    stop: threading.Event | None = None,
    pruned_this_tick: bool = False,
    live: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Check free space and, under pressure, prune backups once; returns a summary, never raises.

    ``free_bytes`` reads free space on the backup filesystem (tests inject it); the same reader
    is used to plan and, inside the apply, to confirm the pressure right before deleting.
    ``live`` says whether campaign work is live (default: ``storage_retention_pacing.live_work``);
    while it is, free space is at or above ``disk_warn_free_bytes`` and the first deferral is
    younger than ``pressure_defer_max_minutes``, the prune is deferred (``deferred_live_work``)."""
    state_dir = Path(state_dir)
    try:
        if policy is None:
            policy = storage_retention.load_policy(state_dir)
        if policy is None or not disk_pressure_enabled(policy):
            # Report-only: the tick's dry run lists the plan; nothing is deleted (ADR 0289).
            return _disabled(state_dir, policy, now or _now(), free_bytes)
        if policy.auto_apply:
            # The tick's own apply plans backups with disk pressure under the same floor.
            return {"kind": KIND, "status": "covered_by_auto_apply"}
        return _pressure(state_dir, policy, now or _now(), free_bytes, stop, pruned_this_tick, live)
    except Exception as error:  # noqa: BLE001 - the timer must survive anything
        log.error("disk pressure prune failed: %s", type(error).__name__)
        return {"kind": KIND, "status": "failed", "reason": type(error).__name__}


def _alerting(state_dir: Path) -> bool:
    found = latest(state_dir)
    return found is not None and found[1].get("status") in ALERTING


def _stay_out(step: _Step, reason: str) -> tuple[dict[str, Any], bool]:
    """A ``skipped`` receipt for a step that stays out under pressure, and whether it is new.

    Nothing is written while the newest receipt is a refusal or failure: that alert and its
    later ``cleared`` stay visible (ADR 0289). A repeat folds into the newest receipt."""
    if _alerting(step.state_dir):
        return {"kind": KIND, "status": "skipped", "reason": reason}, False
    receipt = step.finish("skipped", reason)
    return receipt, receipt.get("run_id") == step.run_id


def _disabled(
    state_dir: Path,
    policy: RetentionPolicy | None,
    now: datetime,
    free_bytes: Callable[[], int] | None,
) -> dict[str, Any]:
    reason = _disabled_reason(policy)
    summary: dict[str, Any] = {"kind": KIND, "status": "disabled", "reason": reason}
    if policy is None or policy.backup_root is None or policy.disk_free_min_bytes is None:
        return summary
    try:
        free = int((free_bytes or storage_retention.free_space_reader(policy))())
    except Exception:  # noqa: BLE001 - not enabled: an unreadable disk stays silent
        return summary
    if free >= policy.disk_free_min_bytes:
        return summary
    step = _Step(state_dir, policy, now)
    step.receipt["free_bytes"] = free
    receipt, new = _stay_out(step, f"disabled: {reason}")
    if new:
        log.warning(
            "disk pressure prune not enabled (%s): free space is below disk_free_min_bytes; "
            "nothing was deleted",
            reason,
        )
    if receipt.get("run_id"):
        summary["run_id"] = receipt["run_id"]
    return summary


def _pressure(
    state_dir: Path,
    policy: RetentionPolicy,
    now: datetime,
    free_bytes: Callable[[], int] | None,
    stop: threading.Event | None,
    pruned_this_tick: bool,
    live: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    reader = free_bytes or storage_retention.free_space_reader(policy)
    threshold = policy.disk_free_min_bytes
    assert threshold is not None
    step = _Step(state_dir, policy, now)
    try:
        free = int(reader())
    except Exception as error:  # noqa: BLE001 - fail closed: no reading, no deletion
        log.error("disk pressure check could not read free space: %s", type(error).__name__)
        return step.finish("refused", "disk_unreadable")
    step.receipt["free_bytes"] = free
    if free >= threshold:
        found = latest(state_dir)
        if found is not None and found[1].get("status") in ALERTING:
            return step.finish("cleared", "free_space_above_threshold")
        return {"kind": KIND, "status": "ok", "free_bytes": free}
    if pruned_this_tick:
        receipt, new = _stay_out(step, "pruned_this_tick")
        if new:
            log.info("disk pressure prune skipped: the scheduled pass already pruned this tick")
        return receipt
    if stop is not None and stop.is_set():
        log.info("disk pressure prune skipped: the timer is stopping")
        return {"kind": KIND, "status": "skipped", "reason": "stopping"}
    probe = live or (lambda: pacing.live_work(state_dir))
    if _defer_for_live_work(state_dir, policy, step, free, probe):
        receipt, new = _stay_out(step, pacing.REASON_DEFERRED_LIVE)
        if new:
            log.info("disk pressure prune deferred: campaign work is live")
        return receipt
    with ExitStack() as stack:
        try:
            stack.enter_context(maintenance_lock.shared(state_dir))
        except maintenance_lock.MaintenanceBusy:
            return step.finish("skipped", "maintenance_busy")
        try:
            stack.enter_context(storage_retention.pass_lock(state_dir))
        except BlockingIOError:
            return step.finish("skipped", "pass_busy")
        stack.enter_context(pacing.verification_pass())
        stack.enter_context(pacing.pacing(pacing.Pacer(pacing.read_mib_per_second(policy), probe)))
        return _locked(state_dir, policy, step, reader)


def _defer_for_live_work(
    state_dir: Path,
    policy: RetentionPolicy,
    step: _Step,
    free: int,
    live: Callable[[], bool],
) -> bool:
    """Defer this prune while work is live, within hard bounds (v0.149.0).

    Never when free space is below ``disk_warn_free_bytes``, when the policy's
    ``pressure_defer_max_minutes`` is 0, or once the first deferral of the current run of
    deferrals (the newest pressure receipt, folded) is that old. Never while the newest receipt
    is a refusal or failure either: a deferral could not be recorded then, so its age could not
    be bounded. An unreadable live state counts as live."""
    limit = pacing.pressure_defer_max_minutes(policy)
    if limit <= 0 or free < policy.disk_warn_free_bytes or _alerting(state_dir):
        return False
    try:
        busy = bool(live())
    except Exception:  # noqa: BLE001 - unreadable counts as live
        busy = True
    if not busy:
        return False
    found = latest(state_dir)
    if found is not None:
        previous = found[1]
        if (
            previous.get("status") == "skipped"
            and previous.get("reason") == pacing.REASON_DEFERRED_LIVE
        ):
            first = _parse(previous.get("started_at"))
            if first is None or step.now - first >= timedelta(minutes=limit):
                return False
    return True


def _locked(
    state_dir: Path, policy: RetentionPolicy, step: _Step, reader: Callable[[], int]
) -> dict[str, Any]:
    floor = storage_retention.timer_min_current(policy)
    assert policy.backup_root is not None and policy.disk_free_min_bytes is not None
    from .storage_retention_backups import finish_deleting, nothing_removable

    # A deletion a stopped pass left half done is finished first (never counted as a backup).
    finished = finish_deleting(Path(policy.backup_root))
    if finished:
        step.receipt["unfinished_deletions_removed"] = finished
    # Quarantined failed backups are never restorable and go before any backup (ADR 0311).
    dropped = drop_failed_backups(
        Path(policy.backup_root), keep=0, why="disk_pressure", now=step.now
    )
    if dropped:
        step.receipt["evidence_dropped"] = dropped
        try:
            if int(reader()) >= policy.disk_free_min_bytes:
                step.receipt["free_after_bytes"] = int(reader())
                return step.finish("complete", "failed_backup_evidence_removed")
        except Exception:  # noqa: BLE001 - fall through to the guarded plan
            pass
    try:
        # Decided from manifests alone: a pass with nothing to delete hashes nothing.
        if nothing_removable(
            Path(policy.backup_root),
            policy,
            now=step.now,
            free_bytes=reader,
            min_current_main=floor,
        ):
            return step.finish("refused", "nothing_removable_above_floor")
    except Exception:  # noqa: BLE001 - fall through to the verified plan
        pass
    try:
        plan = storage_retention.build_plan(
            state_dir,
            policy,
            now=step.now,
            backups_only=True,
            min_current_main=floor,
            free_bytes=reader,
        )
    except Exception as error:  # noqa: BLE001 - restorability not proven: nothing is deleted
        return step.finish("refused", f"plan_failed: {storage_retention._reason(error)}")
    step.receipt["plan_digest"] = plan.digest()
    from .storage_retention_backups import (
        is_transition_plan,
        transition_blocked,
        transition_floor,
        transition_unchecked,
    )

    blocked = transition_blocked(plan.skipped)
    if blocked:
        # A current-schema backup fails verification: the strict floor stays (ADR 0311), so
        # the older-schema bundles are not pruned; the receipt says why in plain words.
        step.receipt["transition_blocked"] = blocked
    if is_transition_plan(plan.candidates):
        # No current-schema backup yet (a migrating deploy): the floor is the newest verified
        # older-schema bundles until the scheduled pass's fresh backup verifies (ADR 0311).
        step.receipt["floor_mode"] = "transition"
        step.receipt["transition_floor"] = transition_floor(
            Path(policy.backup_root), plan.candidates
        )
        unchecked = transition_unchecked(plan.skipped)
        if unchecked:
            # A current-schema backup could not be checked (not corruption): kept, not counted.
            step.receipt["transition_unchecked"] = unchecked
    if not plan.deletions():
        return step.finish("refused", "nothing_removable_above_floor")
    try:
        result = storage_retention.run(
            state_dir,
            mode="apply",
            trigger="timer",
            expect_plan_digest=plan.digest(),
            now=step.now,
            backups_only=True,
            min_current_main=floor,
            holding_pass_lock=True,
            disk_pressure=True,
            free_bytes=reader,
        )
    except Exception as error:  # noqa: BLE001 - refused with its own retention receipt
        return step.finish("refused", storage_retention._reason(error))
    step.receipt["retention_run_id"] = result.get("run_id")
    step.receipt["deleted"] = [
        {
            "path": item.get("path"),
            "backup_id": item.get("ref"),
            "size_bytes": item.get("size_bytes"),
            "reasons": item.get("reasons"),
        }
        for item in result.get("deleted", [])
    ]
    step.receipt["failed"] = [
        {"backup_id": item.get("ref"), "reason": item.get("reason")}
        for item in result.get("failed", [])
    ]
    step.receipt["bytes_freed"] = result.get("bytes_freed", 0)
    try:
        step.receipt["free_after_bytes"] = int(reader())
    except Exception:  # noqa: BLE001 - informational only
        step.receipt["free_after_bytes"] = None
    if result.get("status") == "complete":
        return step.finish("complete")
    return step.finish("failed", "some_deletions_failed")


__all__ = ["KIND", "PRESSURE_KEEP", "PRESSURE_SUFFIX", "latest", "pressure_pass"]
