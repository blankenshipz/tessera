"""Scheduled control database backup, run from the storage retention timer (ADR 0285).

One pass: decide whether a backup is due, take the maintenance lock SHARED (never probe for
exclusive: a running service holds the lock shared, so a probe would always fail against it),
move damaged and abandoned directories into the quarantine, compare the live event watermark
with the newest verified backup, check disk room, write the backup into a staging directory,
verify it with restore's own validation, rename it into place, then prune and purge under the
retention floor. Every pass that does something leaves one receipt; the pass never raises.

Receipts are ``<stamp>Z-<run id>.backup.json`` in the storage retention receipt directory, the
newest ``SCHEDULE_KEEP`` kept. A pass that is merely not due, or disabled, leaves none.

The control backup holds neither the research data root nor the sidecar state files. When the
operator lists where their own backups go in ``backup-monitors.json`` (``MONITORS_FILE``) in the
state directory, each receipt also says whether those are recent (``research_data``,
``sidecar_state``). That only reports: it takes no backup and never changes the pass's outcome.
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

from . import (
    deploy_state,
    disk_guard,
    maintenance_lock,
    recovery,
    research_data_backup,
    sidecar_state_backup,
    sqlite_diagnostics,
    storage_retention,
    storage_retention_pacing,
)
from .storage_retention_abandoned import quarantine_bytes, relieve
from .storage_retention_backups import (
    MAIN_SERIES,
    SNAPSHOT_DEFERRED_LIVE,
    SNAPSHOT_DEFERRED_LIVE_REASON,
    _tree_bytes,
    is_current_bundle,
    list_backups,
    newest_verified_current,
    prune_checkpoints,
    series_of,
    snapshot_kept,
    snapshot_released,
    transition_blocked,
)
from .storage_retention_models import (
    AUTO_PREFIX,
    RetentionPolicy,
    disk_pressure_enabled,
    prune_enabled,
    receipt_dir,
    scheduled_enabled,
)
from .storage_retention_quarantine import (
    FAILED_BACKUP_KEEP,
    REASON_FRESH_FAILED,
    REASON_FRESH_UNVERIFIED,
    drop_failed_backups,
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
# ADR 0311: a database error of the kind ``sqlite_diagnostics.defers_backup`` counts, noted in
# this process within DEFER_WINDOW, defers a scheduled backup; continuous deferral longer than
# DEFER_ALERT_AFTER (or with no good backup within DEFER_STALE_AFTER) raises an alert.
DEFER_WINDOW = timedelta(minutes=5)
DEFER_ALERT_AFTER = timedelta(hours=6)
DEFER_STALE_AFTER = timedelta(hours=24)
REASON_DEFERRED = "control_db_errors_recent"
# ADR 0313: the newest verified backup (a deploy's or a scheduled one) is recent enough that a
# timer pass does not take another. Counted as an up-to-date check, never as a failure.
REASON_RECENT = "recent_verified_backup"
# The room prune deferred releasing the pre-migration snapshot because work is live: the backup
# is refused for that reason (retried like any refusal), not as a bare disk_insufficient.
REASON_ROOM_DEFERRED_LIVE = "room_prune_deferred_live"
_UP_TO_DATE = frozenset({"up_to_date", REASON_RECENT})
# A backup stamped later than this ahead of the pass clock is not trusted as recent.
_CLOCK_SKEW = timedelta(minutes=5)
# Skips that only mean another pass was busy: they do not end a deferral streak.
_BUSY_REASONS = frozenset({"maintenance_busy", "pass_busy"})
_DEFER_LOCK = threading.Lock()
# A backup over its size or count bound fails the same way again: never retried (ADR 0311).
_SIZE_LIMIT_PREFIX = "Backup exceeds"
# Optional, operator-written: {"research_data": {"path": ..., "max_age_hours": 48}, ...}. ``path``
# is one backup directory or a directory of them (the newest counts).
MONITORS_FILE = "backup-monitors.json"
MONITOR_MAX_AGE_HOURS = 48
_MONITORS = {
    "research_data": research_data_backup.status,
    "sidecar_state": sidecar_state_backup.status,
}
_DETAIL_ROWS = 20
_DETAIL_TEXT = 200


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


def _recent_db_errors() -> list[str]:
    """Database errors this process noted within ``DEFER_WINDOW`` (empty in another process,
    such as the CLI: the recorder lives in the serve process's memory)."""
    return sqlite_diagnostics.recent_database_errors(DEFER_WINDOW.total_seconds())


def _backup_unrecorded(state_dir: Path, output: Path, *, max_bytes: int) -> dict[str, Any]:
    """An online backup that leaves the health record to the pass (after verification)."""
    return recovery.backup_state(
        state_dir,
        output,
        max_bytes=max_bytes,
        record_health=False,
        in_place=True,  # ``output`` is the pass's own staging directory, kept as evidence
    )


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
    # Names of recent database errors in this process; any defers the backup (ADR 0311).
    recent_db_errors: Callable[[], list[str]] = _recent_db_errors
    # Whether campaign work is live; None reads the control database (v0.149.0). A timer pass
    # defers while it is, for at most ``scheduled_backup_defer_live_hours``.
    live: Callable[[], bool] | None = None


def _monitor(name: str, entry: Any, now: datetime) -> dict[str, Any]:
    """One receipt section; anything that goes wrong is ``absent`` with an ``error``."""
    absent = {"state": "absent", "manifest_sha256": None, "age_seconds": None}
    try:
        path = entry.get("path") if isinstance(entry, dict) else None
        hours = entry.get("max_age_hours", MONITOR_MAX_AGE_HOURS) if path else None
        if (
            not isinstance(path, str)
            or not os.path.isabs(path)
            or isinstance(hours, bool)
            or not isinstance(hours, int | float)
            or not hours > 0
        ):
            return {**absent, "error": "config_invalid"}
        return _MONITORS[name](Path(path), max_age_seconds=hours * 3600, now=now)
    except Exception as error:  # noqa: BLE001 - reporting never fails the control backup
        return {**absent, "error": type(error).__name__}


def backup_monitors(state_dir: Path, now: datetime) -> dict[str, dict[str, Any]]:
    """The receipt sections for the backups ``MONITORS_FILE`` lists: empty without that file, and
    only the listed ones with it. An unreadable file reports both as ``config_invalid``, since
    either may have been meant. Never raises and never names a path."""
    try:
        raw = (Path(state_dir) / MONITORS_FILE).read_bytes()
    except FileNotFoundError:
        return {}
    except OSError:
        raw = b""
    try:
        config = json.loads(raw)
    except (ValueError, RecursionError):
        config = None
    if not isinstance(config, dict):
        return {name: _monitor(name, None, now) for name in _MONITORS}
    return {name: _monitor(name, config[name], now) for name in _MONITORS if name in config}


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
    return status == "skipped" and reason in _UP_TO_DATE


def last_attempt(state_dir: Path) -> dict[str, Any] | None:
    """The newest receipt of an actual attempt (a backup, a failure, a refusal or an
    up-to-date check); skips for busy maintenance, dry runs and unreadable files do not count."""
    for receipt in latest_receipts(state_dir, _SCAN_LIMIT):
        if _is_attempt(receipt):
            return receipt
    return None


def _no_current_backup(policy: RetentionPolicy) -> bool:
    """True when no control database bundle on disk is at this release's schema (manifests
    only, nothing hashed): right after a migrating deploy every backup is a schema behind.
    False when the backup root cannot be read (the normal schedule then applies)."""
    if policy.backup_root is None:
        return False
    try:
        entries, skipped = list_backups(Path(policy.backup_root), verify=False)
        if any(item.get("path") == "." for item in skipped):
            return False
        root = Path(policy.backup_root)
        return not any(
            series_of(c.path) == MAIN_SERIES and is_current_bundle(root, c) for c in entries
        )
    except Exception:  # noqa: BLE001 - a scheduling hint only: never raises
        return False


def due(state_dir: Path, policy: RetentionPolicy, now: datetime) -> tuple[bool, str]:
    """``(True, "due")`` once the interval has passed since the last attempt, ``(True, "retry")``
    an hour after a failure or refusal, ``(True, "no_current_backup")`` an hour after any other
    attempt while no current-schema backup exists (after a migrating deploy the first one is
    not left waiting a whole interval), else ``(False, "not_due")``."""
    last = last_attempt(state_dir)
    if last is None:
        return True, "due"
    at = _parse(last.get("finished_at")) or _parse(last.get("started_at"))
    if last.get("reason") == REASON_RECENT:
        # The recent backup stood in for this one: the interval runs from when it was taken,
        # so the skip never pushes the next backup later than the interval promises.
        taken = _parse((last.get("recent_backup") or {}).get("created_at"))
        if taken is not None and at is not None and taken <= at:
            at = taken
    if at is None:
        return True, "due"
    elapsed = now - at
    failed = last.get("status") == "failed" or (
        last.get("status") == "refused" and last.get("reason") != "over_cap"
    )
    if failed and elapsed >= RETRY_AFTER:
        return True, "retry"
    if (
        not failed
        and last.get("reason") != "over_cap"
        and elapsed >= RETRY_AFTER
        and _no_current_backup(policy)
    ):
        return True, "no_current_backup"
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
            "room_prune": None,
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
            ("scheduled_backup_retried", bool((self.receipt["backup"] or {}).get("retried"))),
        ):
            if wanted and code not in alerts:
                alerts.append(code)
        try:
            self.receipt.update(backup_monitors(self.state_dir, self.now))
        except Exception as error:  # noqa: BLE001 - reporting never fails the control backup
            log.error("backup monitors not read: %s", type(error).__name__)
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
    transition_free_bytes: Callable[[], int] | None = None,
    release_room_pin: bool = False,
) -> dict[str, Any]:
    """Prune backups under the retention floor; a refusal is reported, never raised.

    ``transition_free_bytes`` replaces the free-space reading the plan's disk-pressure rule
    compares with ``disk_free_min_bytes``, only when the plan is a migration transition plan
    (the room prune passes one that reads "below" until the new backup fits); any other plan
    reads real free space as before. ``release_room_pin`` is set by the room prune of a timer
    pass alone (a manual pass never releases): a transition plan may then release the pin of an
    older full bundle older than the floor, before any current-schema backup exists a
    superseded older full bundle (a schema older than every floor bundle's) and, as a last
    resort for room while nothing is live (``Deps.live``), the newest pre-migration snapshot;
    after the transition the older-schema full bundles kept as rollback points and, oldest
    first, current-schema backups older than the strict floor (ADR 0311 amendment; two
    verified full bundles always stay). While work is live a plan that releases the snapshot
    is refused here, before any retention receipt is written (``snapshot_release_deferred``).

    The summary carries ``transition_blocked`` whenever the plan noted it, including a plan
    that deletes nothing."""
    minimum = policy.backup_min_restorable
    release_room_pin = release_room_pin and run.receipt["trigger"] == "timer"
    live = run.deps.live or (lambda: storage_retention_pacing.live_work(state_dir))
    try:
        plan = storage_retention.build_plan(
            state_dir,
            policy,
            now=run.now,
            backups_only=True,
            min_current_main=minimum,
            transition_free_bytes=transition_free_bytes,
            release_room_pin=release_room_pin,
        )
        count = len(plan.deletions())
        blocked = transition_blocked(plan.skipped)
        extra: dict[str, Any] = {"transition_blocked": blocked} if blocked else {}
        kept = snapshot_kept(plan.skipped)
        if kept and release_room_pin:
            extra["snapshot_release_refused"] = kept
        if apply and release_room_pin and snapshot_released(plan.candidates) is not None:
            try:
                busy = bool(live())
            except Exception:  # noqa: BLE001 - unreadable counts as live
                busy = True
            if busy:
                # The apply would refuse for the same reason before deleting anything; deciding
                # here writes no retention receipt on every hourly retry (n11).
                return {
                    "run_id": None,
                    "status": "refused",
                    "deleted": 0,
                    "bytes_freed": 0,
                    "reason": SNAPSHOT_DEFERRED_LIVE,
                    "snapshot_release_deferred": SNAPSHOT_DEFERRED_LIVE_REASON,
                    **extra,
                }
        if not apply:
            return {
                "run_id": None,
                "status": "dry_run",
                "deleted": 0,
                "bytes_freed": 0,
                "reason": None,
                "would_delete": count,
                **extra,
            }
        if count == 0:
            return {
                "run_id": None,
                "status": "complete",
                "deleted": 0,
                "bytes_freed": 0,
                "reason": None,
                **extra,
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
            transition_free_bytes=transition_free_bytes,
            release_room_pin=release_room_pin,
            live=live,
        )
    except Exception as error:  # noqa: BLE001 - a refused or failed prune must not end the pass
        refused: dict[str, Any] = {
            "run_id": None,
            "status": "refused",
            "deleted": 0,
            "bytes_freed": 0,
            "reason": storage_retention._reason(error),
        }
        if refused["reason"] == SNAPSHOT_DEFERRED_LIVE:
            refused["snapshot_release_deferred"] = SNAPSHOT_DEFERRED_LIVE_REASON
        return refused
    summary = {
        "run_id": result.get("run_id"),
        "status": result.get("status"),
        "deleted": len(result.get("deleted", [])),
        "bytes_freed": result.get("bytes_freed", 0),
        "reason": result.get("reason"),
    }
    if result.get("floor_mode") == "transition":
        summary["floor_mode"] = "transition"
        summary["transition_floor"] = result.get("transition_floor")
        if result.get("transition_unchecked"):
            summary["transition_unchecked"] = result["transition_unchecked"]
    if result.get("pin_released"):
        summary["pin_released"] = result["pin_released"]
        summary["pin_released_reason"] = result.get("pin_released_reason")
    for key in (
        "kept_full",
        "released_snapshot",
        "released_current",
        "released_superseded",
        "snapshot_release_refused",
        "kept_snapshot_after_failure",
    ):
        if result.get(key):
            summary[key] = result[key]
    failed = [f for f in result.get("failed", []) if f.get("reason") == SNAPSHOT_DEFERRED_LIVE]
    if failed:
        summary["snapshot_release_deferred"] = SNAPSHOT_DEFERRED_LIVE_REASON
    if result.get("transition_blocked"):
        summary["transition_blocked"] = result["transition_blocked"]
    return summary


# Fixed slack the room prune aims for beyond the backup's requirement (GB-74 review N1).
ROOM_HEADROOM_BYTES = 512 * 1024 * 1024


def _room_reader(
    policy: RetentionPolicy, root: Path, required: Any, usage: disk_guard.Usage
) -> Callable[[], int] | None:
    """For the room prune: free space as the disk-pressure rule should see it, below
    ``disk_free_min_bytes`` exactly while the new backup's ``required`` bytes do not fit. The
    plan reads it when it is a migration transition plan (``transition_free_bytes``) and for
    the room prune's releases (the snapshot, older full bundles, current-schema backups older
    than the strict floor), and then selects the oldest removable bundles until there is room,
    and no more; ordinary disk pressure in a strict plan reads real free space. ``None``
    without a threshold or a known requirement (the plan's own rules then apply, as before).

    While the backup does not fit, the reading is real free space shifted so that it reaches
    the threshold exactly when ``required`` bytes are free, also when ``disk_free_min_bytes``
    is larger than ``required`` (GB-74: it used to read real free space then, so the room
    prune aimed at the whole threshold, took more than the backup needed and released nothing
    when its releases could not reach it). Relieving real disk pressure beyond the backup's
    room stays with the post-backup prune and the disk-pressure pass.

    The target carries ``ROOM_HEADROOM_BYTES`` on top of ``required`` (a deletion may free a
    little less than its recorded size), and the reading is the shifted value at every free
    space, so a plan built after free space rose between the room check and the plan aims at
    the same target (GB-74 review N1, N2)."""
    threshold = policy.disk_free_min_bytes
    if threshold is None or type(required) is not int or required <= 0:
        return None
    target = required + ROOM_HEADROOM_BYTES

    def reader() -> int:
        free = int(disk_guard._measure(root, usage)[1])
        return free - target + threshold

    return reader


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


def _text(value: Any) -> str | None:
    return None if value is None else str(value)[:_DETAIL_TEXT]


def _code(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _failure_detail(stage: str, error: BaseException) -> dict[str, Any]:
    """Bounded, path-free detail of a failed backup or fresh verification (ADR 0311): the error
    class, the SQLite error name and code when one is in the chain, and the integrity_check /
    foreign_key_check summary ``recovery._validate_snapshot`` attaches. Never a message text."""
    detail: dict[str, Any] = {
        "stage": stage,
        "error_type": type(error).__name__,
        "cause_type": None,
        "sqlite_errorname": None,
        "sqlite_errorcode": None,
    }
    extra = getattr(error, "details", None)
    extra = extra if isinstance(extra, dict) else {}
    fields = {**sqlite_diagnostics.sqlite_error_fields(error), **extra}
    if fields.get("error_type") is not None:
        detail["cause_type"] = _text(fields["error_type"])
    detail["sqlite_errorname"] = _text(fields.get("sqlite_errorname"))
    detail["sqlite_errorcode"] = _code(fields.get("sqlite_errorcode"))
    integrity = extra.get("integrity")
    if isinstance(integrity, list):
        detail["integrity"] = [str(row)[:_DETAIL_TEXT] for row in integrity[:_DETAIL_ROWS]]
    foreign = extra.get("foreign_key")
    if isinstance(foreign, dict):
        first = foreign.get("first")
        detail["foreign_key"] = {
            "count": _code(foreign.get("count")),
            "truncated": bool(foreign.get("truncated")),
            "first": [
                [_text(pair[0]), _text(pair[1])]
                for pair in (first if isinstance(first, list) else [])[:5]
                if isinstance(pair, list | tuple) and len(pair) == 2
            ],
        }
    return detail


def _size_limited(reason: Any) -> bool:
    """Whether a failure was the backup outgrowing its size or count bound."""
    return isinstance(reason, str) and reason.startswith(_SIZE_LIMIT_PREFIX)


def _keep_evidence(
    run: _Pass, root: Path, staging: Path, reason: str, failure: dict[str, Any]
) -> dict[str, Any] | None:
    """Move a failed staging directory into the quarantine as evidence and keep only the newest
    ``FAILED_BACKUP_KEEP`` such entries. ``None`` when it could not be moved."""
    try:
        item = {
            "name": staging.name,
            "reason": reason,
            "check": "fresh",
            "fingerprint": fingerprint(staging),
            "diagnostic": failure,
        }
        moved = quarantine(root, item, now=run.now, run_id=run.run_id)
    except (Exception, FingerprintError) as error:  # noqa: BLE001 - evidence is best effort
        log.error("failed backup evidence not kept: %s", type(error).__name__)
        return None
    run.receipt["quarantined"].append(moved)
    dropped = drop_failed_backups(root, keep=FAILED_BACKUP_KEEP, why="superseded", now=run.now)
    if dropped:
        run.receipt.setdefault("evidence_dropped", []).extend(dropped)
    return moved


def _attempt(
    state_dir: Path, run: _Pass, root: Path, max_bytes: int, stamp: str
) -> tuple[str, str | None]:
    """One backup into staging, verify, rename into place. Returns ``(status, reason)``."""
    deps = run.deps
    staging, final = root / f".backup-auto-{stamp}.partial", root / f"{AUTO_PREFIX}{stamp}"
    if os.path.lexists(final) or os.path.lexists(staging):
        return "failed", "backup_name_in_use"
    try:
        manifest = deps.backup(state_dir, staging, max_bytes=max_bytes)
    except Exception as error:  # noqa: BLE001 - recorded, the pass ends as failed
        reason = storage_retention._reason(error)
        failure = _failure_detail("backup_state", error)
        deps.health(state_dir, manifest=None, failure=True)
        removed, evidence = False, None
        too_big = _size_limited(reason)
        if os.path.lexists(staging) and not (staging / "manifest.json").exists():
            if not too_big and (staging / recovery.BACKUP_DATABASE).exists():
                # A snapshot was written: keep it, bounded, for an operator to inspect.
                evidence = _keep_evidence(run, root, staging, REASON_FRESH_FAILED, failure)
            if evidence is None:
                # Nothing to inspect (or it could not be moved): do not leak the space.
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
            "failure": failure,
            "evidence": None if evidence is None else evidence.get("moved_to"),
        }
        if too_big:
            # A snapshot as large as the bound is not kept as evidence: the detail is enough.
            run.receipt["backup"]["evidence_dropped"] = "size_limit"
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
        failure = _failure_detail("fresh_verify", error)
        deps.health(state_dir, manifest=None, failure=True)
        run.receipt["backup"]["verify_error"] = reason
        run.receipt["backup"]["failure"] = failure
        if _size_limited(reason):
            # Over the restore size bound: not kept as evidence (and not retried).
            shutil.rmtree(staging, ignore_errors=True)
            run.receipt["backup"]["evidence"] = None
            run.receipt["backup"]["evidence_dropped"] = "size_limit"
            return "failed", f"fresh_backup_unverified: {reason}"
        evidence = _keep_evidence(run, root, staging, REASON_FRESH_UNVERIFIED, failure)
        run.receipt["backup"]["evidence"] = None if evidence is None else evidence.get("moved_to")
        if evidence is None:
            run.receipt["backup"]["quarantine_error"] = "QuarantineError"
        return "failed", f"fresh_backup_unverified: {reason}"
    os.rename(staging, final)
    _fsync_dir(root)
    run.receipt["backup"]["size_bytes"] = _tree_bytes(final)
    run.receipt["backup"]["verified"] = True
    deps.health(state_dir, manifest=manifest, failure=False)
    return "complete", None


def _retry_stamp(run: _Pass, root: Path, first: str) -> str:
    """A second staging/final name for the retry, later than the first attempt's."""
    moment = max(run.clock(), run.now + timedelta(seconds=1)).astimezone(UTC)
    for _ in range(10):
        stamp = moment.strftime(_STAMP)
        if stamp != first and not (
            os.path.lexists(root / f".backup-auto-{stamp}.partial")
            or os.path.lexists(root / f"{AUTO_PREFIX}{stamp}")
        ):
            return stamp
        moment += timedelta(seconds=1)
    return moment.strftime(_STAMP)


def _make_backup(
    state_dir: Path,
    run: _Pass,
    root: Path,
    max_bytes: int,
    room: Callable[[], dict[str, Any]],
    stop: threading.Event | None,
) -> tuple[str, str | None]:
    """Back up, and after a failed backup or fresh verification try exactly once more in a new
    staging name (ADR 0311). The pass fails only when the retry fails or cannot run."""
    stamp = run.now.astimezone(UTC).strftime(_STAMP)
    status, reason = _attempt(state_dir, run, root, max_bytes, stamp)
    if status == "complete" or reason == "backup_name_in_use":
        return status, reason
    first = run.receipt["backup"]
    if _size_limited(first.get("verify_error")):
        # Like over_cap: the database outgrew the bound, so a second copy would fail the same
        # way after copying as much again.
        first["retry"] = {"status": "skipped", "reason": "size_limit"}
        run.save()
        return status, reason
    run.save()
    if stop is not None and stop.is_set():
        first["retry"] = {"status": "skipped", "reason": "stopping"}
        return status, reason
    check = room()
    if not check.get("ok"):
        # A good backup beats evidence: free the quarantined failed backup, then look again.
        dropped = drop_failed_backups(root, keep=0, why="evidence_dropped_for_room", now=run.now)
        if dropped:
            run.receipt.setdefault("evidence_dropped", []).extend(dropped)
            first["evidence_dropped_for_room"] = True
            check = room()
    if not check.get("ok"):
        first["retry"] = {"status": "refused", "reason": str(check.get("reason"))}
        return status, reason
    second, why = _attempt(state_dir, run, root, max_bytes, _retry_stamp(run, root, stamp))
    record = run.receipt["backup"] if run.receipt["backup"] is not first else None
    if record is None:  # the retry never started (its name was taken)
        first["retry"] = {"status": "failed", "reason": why}
        return status, reason
    record["first_attempt"] = {"reason": reason, **first}
    record["retried"] = True
    return second, why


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
    if apply:
        recent = deps.recent_db_errors()
        if recent:
            return _defer(state_dir, run, recent)
    if apply and trigger == "timer" and not force:
        deferred = _defer_live(state_dir, policy, run)
        if deferred is not None:
            return deferred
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


def _defer(state_dir: Path, run: _Pass, recent: list[str]) -> dict[str, Any]:
    """End the pass skipped because this process saw database errors recently (ADR 0311).

    Not an attempt: the next tick is still due. A run of deferrals folds into one receipt
    (``repeat_count``), and the ``scheduled_backup_deferred`` alert is raised once it has lasted
    ``DEFER_ALERT_AFTER`` or the last good pass is older than ``DEFER_STALE_AFTER``."""
    with _DEFER_LOCK:
        return _defer_locked(state_dir, run, recent)


def _defer_live(state_dir: Path, policy: RetentionPolicy, run: _Pass) -> dict[str, Any] | None:
    """Defer a timer backup while campaign work is live, for at most the policy's
    ``scheduled_backup_defer_live_hours`` (0: never), counted from the first deferral of the
    current streak; then the backup runs. Folds repeats into one receipt; ``None`` to run.
    The copy holds a read transaction on the live database, which parks every writer in
    rollback-journal mode, so it is kept off live work where it can be."""
    hours = storage_retention_pacing.backup_defer_live_hours(policy)
    if hours <= 0:
        return None
    try:
        busy = bool((run.deps.live or (lambda: storage_retention_pacing.live_work(state_dir)))())
    except Exception:  # noqa: BLE001 - unreadable counts as live
        busy = True
    if not busy:
        return None
    reason = storage_retention_pacing.REASON_DEFERRED_LIVE
    with _DEFER_LOCK:
        path, folded, carried = _streak_start(state_dir, run.receipt["mode"], reason)
        since = carried or run.now
        if run.now - since >= timedelta(hours=hours):
            return None
        deferred = {"since": since.isoformat(), "last_seen_at": run.now.isoformat()}
        if folded is not None and path is not None:
            count = folded.get("repeat_count")
            folded["repeat_count"] = (count if isinstance(count, int) else 1) + 1
            folded["deferred"] = deferred
            folded["finished_at"] = run.clock().isoformat()
            try:
                storage_retention._write_receipt(receipt_dir(state_dir), path.name, folded)
            except Exception as error:  # noqa: BLE001 - a receipt problem must not raise out
                log.error("scheduled backup receipt not written: %s", type(error).__name__)
            return folded
        log.info("scheduled backup deferred: campaign work is live")
        run.receipt["deferred"] = deferred
        run.receipt["repeat_count"] = 1
        return run.finish("skipped", reason)


def _streak_start(
    state_dir: Path, mode: str, reason: str = REASON_DEFERRED
) -> tuple[Path | None, dict[str, Any] | None, Any]:
    """The receipt to fold into (the newest, when it is a deferral) and the streak's ``since``.

    ``maintenance_busy``/``pass_busy`` skips in the middle of a streak are passed over, so they
    neither end the streak nor reset ``since``; any other receipt ends it. The two kinds of
    deferral (database errors, live work) pass over each other, so alternating them restarts
    neither streak."""
    deferrals = {REASON_DEFERRED, storage_retention_pacing.REASON_DEFERRED_LIVE}
    passed = _BUSY_REASONS | (deferrals - {reason})
    paths = _receipts(state_dir)
    for index, path in enumerate(paths[:_SCAN_LIMIT]):
        receipt = _read_receipt(path)
        if receipt is None or receipt.get("mode") != mode:
            continue
        if receipt.get("status") == "skipped" and receipt.get("reason") in passed:
            continue
        if receipt.get("status") == "skipped" and receipt.get("reason") == reason:
            since = _parse((receipt.get("deferred") or {}).get("since"))
            return (path, receipt, since) if index == 0 else (None, None, since)
        break
    return None, None, None


def _defer_locked(state_dir: Path, run: _Pass, recent: list[str]) -> dict[str, Any]:
    # The read-modify-write of the folded receipt runs under _DEFER_LOCK, so two passes in this
    # process (timer and a manual API pass) cannot interleave it. Only the serve process can
    # defer (the recorder is in-process), so no other process folds the same receipt. Should a
    # write still race, the cost is one lost ``repeat_count`` increment: ``since`` is always
    # carried forward from the streak's receipt, never recomputed from a count.
    names = [str(name)[:40] for name in recent]
    path, folded, carried = _streak_start(state_dir, run.receipt["mode"])
    since = carried or run.now
    last_good = None
    for receipt in latest_receipts(state_dir, _SCAN_LIMIT):
        if receipt.get("status") == "complete" or receipt.get("reason") in _UP_TO_DATE:
            last_good = _parse(receipt.get("finished_at")) or _parse(receipt.get("started_at"))
            break
    alert = run.now - since >= DEFER_ALERT_AFTER or (
        last_good is not None and run.now - last_good >= DEFER_STALE_AFTER
    )
    deferred = {
        "since": since.isoformat(),
        "last_seen_at": run.now.isoformat(),
        "window_seconds": int(DEFER_WINDOW.total_seconds()),
        "errors": len(names),
        "error_names": sorted(set(names))[:5],
        "alert": alert,
    }
    log.warning(
        "scheduled backup deferred: %d recent control database errors (%s)",
        len(names),
        " ".join(deferred["error_names"]),
    )
    if folded is not None and path is not None and run.persist:
        count = folded.get("repeat_count")
        folded["repeat_count"] = (count if isinstance(count, int) else 1) + 1
        folded["deferred"] = deferred
        folded["finished_at"] = run.clock().isoformat()
        alerts = [a for a in folded.get("alerts") or [] if a != "scheduled_backup_deferred"]
        folded["alerts"] = alerts + (["scheduled_backup_deferred"] if alert else [])
        try:
            storage_retention._write_receipt(receipt_dir(state_dir), path.name, folded)
        except Exception as error:  # noqa: BLE001 - a receipt problem must not raise out
            log.error("scheduled backup receipt not written: %s", type(error).__name__)
        return folded
    run.receipt["deferred"] = deferred
    run.receipt["repeat_count"] = 1
    if alert:
        run.receipt["alerts"].append("scheduled_backup_deferred")
    return run.finish("skipped", REASON_DEFERRED)


def _drop_incomplete(
    run: _Pass,
    root: Path,
    policy: RetentionPolicy,
    *,
    why: str,
    enough: Callable[[], bool],
    content: bool,
) -> tuple[int, int]:
    """Remove directories that never became a backup, and with ``content`` other quarantined ones
    under the restorable floor, before any real bundle is planned (ADR 0352). Recorded on the
    pass receipt; returns how many went and their bytes. Never raises."""
    try:
        relief = relieve(root, policy, now=run.now, why=why, enough=enough, content=content)
    except Exception as error:  # noqa: BLE001 - the guarded prune still runs
        log.error("incomplete backup directories not removed: %s", type(error).__name__)
        return 0, 0
    if relief.removed:
        run.receipt.setdefault("incomplete_removed", []).extend(relief.removed)
    if relief.failed:
        run.receipt.setdefault("incomplete_failed", []).extend(relief.failed)
    if relief.quarantine_refused:
        run.receipt["quarantine_drop_refused"] = relief.quarantine_refused
    return len(relief.removed), relief.bytes_freed


def _prune_checkpoints(run: _Pass, root: Path, policy: RetentionPolicy, *, apply: bool) -> None:
    """Remove deploy checkpoints beyond the newest few. They hold no backup, so no restorable
    floor applies. On the receipt only when there was one to remove. Never raises."""
    try:
        pruned = prune_checkpoints(root, policy, apply=apply)
    except Exception as error:  # noqa: BLE001 - a leftover record must not end the pass
        log.error("deploy checkpoints not pruned: %s", type(error).__name__)
        return
    if pruned is not None:
        run.receipt["checkpoints_pruned"] = pruned


def _pre_prune(
    state_dir: Path,
    policy: RetentionPolicy,
    run: _Pass,
    root: Path,
    estimate: int,
    thresholds: Any,
    usage: disk_guard.Usage,
    *,
    apply: bool,
) -> dict[str, Any] | None:
    """Prune backups once BEFORE writing when the new backup would land below the disk-pressure
    threshold (ADR 0311), under a floor of ``max(2, backup_min_restorable)`` verified
    current-schema backups that hold before the new one exists. Quarantined failed backups go
    first. Never raises; a refusal leaves the pass to proceed as before."""
    threshold = policy.disk_free_min_bytes
    if threshold is None or not disk_pressure_enabled(policy):
        return None
    margin = int(thresholds.backup_margin_bytes)

    def projected() -> int:
        return int(disk_guard._measure(root, usage)[1]) - estimate - margin

    try:
        before = projected()
    except OSError:
        return {"status": "refused", "reason": "disk_unreadable"}
    result: dict[str, Any] = {
        "status": "not_needed",
        "reason": None,
        "threshold_bytes": threshold,
        "projected_free_bytes": before,
        "floor": max(2, policy.backup_min_restorable),
        "evidence_dropped": 0,
        "deleted": 0,
        "bytes_freed": 0,
        "run_id": None,
    }
    if before >= threshold:
        return result
    if not apply:
        return {**result, "status": "dry_run"}
    if run.receipt["trigger"] != "timer":
        # A disk-pressure apply is a timer action (ADR 0289); the later pressure pass covers it.
        return {**result, "status": "skipped", "reason": "not_timer"}
    dropped = drop_failed_backups(root, keep=0, why="disk_pressure", now=run.now)
    if dropped:
        run.receipt.setdefault("evidence_dropped", []).extend(dropped)
        result["evidence_dropped"] = sum(1 for item in dropped if item["status"] == "dropped")
        try:
            if projected() >= threshold:
                return {**result, "status": "complete"}
        except OSError:
            return {**result, "status": "refused", "reason": "disk_unreadable"}

    def enough() -> bool:
        try:
            return projected() >= threshold
        except OSError:
            return False

    count, freed = _drop_incomplete(
        run, root, policy, why="disk_pressure", enough=enough, content=True
    )
    if count:
        result.update(incomplete_removed=count, incomplete_bytes_freed=freed)
        if enough():
            return {**result, "status": "complete"}
    floor = result["floor"]
    try:
        plan = storage_retention.build_plan(
            state_dir,
            policy,
            now=run.now,
            backups_only=True,
            min_current_main=floor,
            free_bytes=projected,
            disk_pressure=True,
        )
        if not plan.deletions() and count:
            return {**result, "status": "complete"}  # nothing more, but space was freed
        if not plan.deletions():
            return {**result, "status": "refused", "reason": "nothing_removable_above_floor"}
        applied = storage_retention.run(
            state_dir,
            mode="apply",
            trigger="timer",
            expect_plan_digest=plan.digest(),
            now=run.now,
            backups_only=True,
            min_current_main=floor,
            holding_pass_lock=True,  # the pass holds it for its whole writing part
            disk_pressure=True,
            free_bytes=projected,
        )
    except Exception as error:  # noqa: BLE001 - a refused pre-prune must not end the pass
        return {**result, "status": "refused", "reason": storage_retention._reason(error)}
    return {
        **result,
        "status": applied.get("status"),
        "reason": applied.get("reason"),
        "deleted": len(applied.get("deleted", [])),
        "bytes_freed": applied.get("bytes_freed", 0),
        "run_id": applied.get("run_id"),
    }


def _recent_backup(
    policy: RetentionPolicy, run: _Pass, candidate: Any, manifest: dict[str, Any], delta: int
) -> dict[str, Any]:
    """Whether the newest verified backup is recent enough to stand in for this timer pass's
    backup (ADR 0313): younger than ``scheduled_backup_recent_hours`` (capped at the interval)
    and, when ``scheduled_backup_recent_max_events`` is set, at most that many events behind
    the live watermark (``delta`` is positive: a regressed watermark never reaches here). A
    backup with no readable time, or one stamped in the future, never suppresses."""
    hours = min(policy.scheduled_backup_recent_hours, policy.scheduled_backup_interval_hours)
    window = timedelta(hours=hours)
    limit = policy.scheduled_backup_recent_max_events
    created = _parse(candidate.created_at) if candidate.created_at else None
    if created is None:
        created = _parse(manifest.get("created_at"))
    age = None if created is None else run.now - created
    young = age is not None and -_CLOCK_SKEW <= age < window
    close = limit is None or delta <= limit
    return {
        "created_at": None if created is None else created.isoformat(),
        "age_seconds": None if age is None else int(age.total_seconds()),
        "window_seconds": int(window.total_seconds()),
        "event_delta": delta,
        "max_events": limit,
        "suppresses": bool(hours > 0 and young and close),
    }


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
            elif not force and run.receipt["trigger"] == "timer":
                recent = _recent_backup(policy, run, candidate, manifest, live - mark)
                run.receipt["recent_backup"] = recent
                if recent["suppresses"]:
                    status, reason, attempt_backup = "skipped", REASON_RECENT, False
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
            if not room.get("ok") and apply:
                # Quarantined failed backups are never restorable: they go before any backup.
                dropped = drop_failed_backups(root, keep=0, why="disk_room", now=run.now)
                if dropped:
                    run.receipt.setdefault("evidence_dropped", []).extend(dropped)
                    room = disk_guard.check_backup_room(root, estimate, thresholds, usage=usage)
            if not room.get("ok") and apply and prune_enabled(policy):
                # What never was a backup goes before any backup, too (ADR 0352).
                count, _freed = _drop_incomplete(
                    run, root, policy, why="disk_room", enough=lambda: False, content=False
                )
                if count:
                    room = disk_guard.check_backup_room(root, estimate, thresholds, usage=usage)
            if not room.get("ok") and apply and prune_enabled(policy):
                # Recorded apart from ``retention`` (the post-backup prune), which still runs
                # once a backup is written: this prune's floor counted only the old backups.
                # In the migration transition (after a migrating deploy, until the strict floor
                # of current-schema backups is met) the prune selects the oldest removable
                # bundles until the new backup fits: the transition floor keeps the newest
                # verified ones, and once a current-schema backup and the pre-migration snapshot
                # verify, this prune alone may also take the newest older full bundle (ADR 0311
                # amendment). As a last resort, only when nothing else makes room, it may also
                # release the newest pre-migration snapshot (two verified full bundles stay,
                # nothing live) and, once the strict floor holds, older-schema full bundles
                # and then current-schema backups older than that floor, oldest first.
                # The reader is read by a transition plan and by those releases.
                reader = _room_reader(policy, root, room.get("required_bytes"), usage)
                run.receipt["room_prune"] = _prune(
                    state_dir,
                    policy,
                    run,
                    apply=True,
                    transition_free_bytes=reader,
                    release_room_pin=True,
                )
                room = disk_guard.check_backup_room(root, estimate, thresholds, usage=usage)
                run.receipt["disk"]["required_bytes"] = room.get("required_bytes")
            if not room.get("ok"):
                reason = str(room.get("reason"))
                if (run.receipt["room_prune"] or {}).get("snapshot_release_deferred"):
                    reason = REASON_ROOM_DEFERRED_LIVE  # the real cause, not the bare shortfall
                status, attempt_backup = "refused", False
            else:
                run.receipt["pre_prune"] = _pre_prune(
                    state_dir, policy, run, root, estimate, thresholds, usage, apply=apply
                )
        run.save()

    if attempt_backup and stop is not None and stop.is_set():
        status, reason, attempt_backup = "skipped", "stopping", False

    if attempt_backup:
        if not apply:
            status, reason = "skipped", "dry_run_would_back_up"
        else:
            status, reason = _make_backup(
                state_dir,
                run,
                root,
                max_bytes,
                lambda: disk_guard.check_backup_room(root, estimate, thresholds, usage=usage),
                stop,
            )
        run.save()

    if status != "failed" and reason != "stopping":
        # A room prune before the backup does not replace the prune after it: once a new
        # verified backup exists the keep-N policy applies to it too (ADR 0311 amendment).
        wrote = status == "complete" and (run.receipt["backup"] or {}).get("verified") is True
        if (run.receipt["room_prune"] is None or wrote) and prune_enabled(policy):
            run.receipt["retention"] = _prune(state_dir, policy, run, apply=apply)
        if prune_enabled(policy):
            _prune_checkpoints(run, root, policy, apply=apply)
        run.save()
        if apply and getattr(policy, "backup_quarantine_delete_after_days", None) is not None:
            try:
                run.receipt["quarantine_purged"] = purge_quarantine(root, policy, now=run.now)
            except Exception as error:  # noqa: BLE001
                run.receipt["quarantine_purged"] = [
                    {"status": "failed", "reason": storage_retention._reason(error)}
                ]
            run.save()
    run.receipt["quarantine_bytes"] = quarantine_bytes(root)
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
    "DEFER_ALERT_AFTER",
    "DEFER_WINDOW",
    "Deps",
    "MONITORS_FILE",
    "REASON_DEFERRED",
    "REASON_RECENT",
    "REASON_ROOM_DEFERRED_LIVE",
    "RETRY_AFTER",
    "SCHEDULE_KEEP",
    "SCHEDULE_SUFFIX",
    "backup_monitors",
    "due",
    "last_attempt",
    "latest_receipts",
    "live_watermark",
    "scheduled_pass",
]
