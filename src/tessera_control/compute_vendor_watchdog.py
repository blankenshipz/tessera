"""The process that ends compute vendor workloads when their launcher does not.

``python -m tessera_control.compute_vendor_watchdog`` reads the open rows of the launch ledger
(``compute_vendor_ledger``) and, one pass at a time:

- removes every workload at or past its deadline. It is deleted, never merely stopped: a stopped
  Vast.ai instance still pays for its disk and a Lambda Cloud machine bills until terminated;
- sweeps by workload name for launches whose create has no confirmed result;
- with ``--vast-rate-check``, removes a Vast.ai instance whose rate rose above the quoted one.

A row is closed only when the vendor's own reads prove that the workload is gone. Anything less
leaves it open and it is tried again on the next pass. The watchdog launches nothing. It only
removes what the ledger names, so a workload launched without a ledger row is not protected.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tessera_worker.service_loop import HEALTH_SCHEMA, StopFlag, log_line, write_health

from .compute_vendor_errors import ComputeVendorError
from .compute_vendor_ledger import (
    CLEANUP_PENDING,
    LAUNCHED,
    LaunchLedger,
    LedgerEntry,
    LedgerError,
    open_private_file,
)
from .compute_vendor_money import parse_rate_usd
from .compute_vendor_ops import (
    PROVISIONING_ALLOWANCE_SECONDS,
    cleanup_by_token,
    cleanup_workload,
    deadline_passed,
    enforce_deadline_watchdog,
    observe_workload,
    read_with_retry,
)
from .compute_vendor_receipts import FileReceiptSink, ReceiptSink
from .compute_vendors import (
    CleanupResult,
    ComputeVendorAdapter,
    CostObservation,
    VendorsFile,
    VendorUnavailable,
    load_vendors_file,
    open_vendor,
    parse_utc,
    parse_vendors,
)

SERVICE_NAME = "compute-vendor-watchdog"
EXIT_FAILED = 1
EXIT_REFUSED = 2  # the operator's own configuration: a restart does not fix it
POLL_SECONDS = 30.0
SWEEP_SECONDS = 300.0
RATE_CHECK_SECONDS = 300.0
# A launcher may still be busy with a launch it has just recorded. Leave it this long.
ORPHAN_GRACE_SECONDS = float(PROVISIONING_ALLOWANCE_SECONDS)

# Why a workload was removed, and what the health file's ``alert`` may say.
DEADLINE = "deadline"
ORPHAN = "orphan"
RATE_DRIFT = "vast_rate_drift"
ALERT_LEDGER = "ledger_unavailable"
ALERT_ROW = "ledger_row_corrupt"
ALERT_VENDOR = "vendor_unavailable"
ALERT_CLEANUP = "cleanup_incomplete"
ALERT_READ = "rate_check_failed"
ALERT_PASS = "watchdog_pass_failed"
_ALERT_ORDER = (ALERT_LEDGER, ALERT_PASS, ALERT_ROW, ALERT_VENDOR, ALERT_CLEANUP, ALERT_READ)


def _log_line(event: dict[str, Any]) -> None:
    """To stderr: stdout holds only the JSON document of ``--once`` or of a live script."""
    log_line(event, stream=sys.stderr)


@dataclass
class PassReport:
    """What one pass did. ``open_bindings`` counts the rows still open at its end."""

    open_bindings: int = 0
    deadlines_enforced: int = 0  # workloads proved gone at their deadline
    orphans_swept: int = 0  # leftovers of an unconfirmed launch, proved gone
    rate_drift_cleanups: int = 0
    cleanup_errors: int = 0  # removals that failed or were not proved
    rate_check_errors: int = 0
    vendor_errors: int = 0  # rows whose vendor could not be opened
    corrupt_rows: int = 0
    alerts: set[str] = field(default_factory=set)
    last_error_class: str | None = None

    @property
    def clean(self) -> bool:
        return not self.alerts

    @property
    def alert(self) -> str | None:
        return next((code for code in _ALERT_ORDER if code in self.alerts), None)

    def failed(self, alert: str, error: BaseException | None = None) -> None:
        self.alerts.add(alert)
        if error is not None:
            self.last_error_class = type(error).__name__

    def counts(self) -> dict[str, int]:
        skipped = ("alerts", "last_error_class")
        return {f.name: getattr(self, f.name) for f in fields(self) if f.name not in skipped}


class VendorWatchdog:
    """One pass over the ledger per ``run_once``. ``open_adapter`` opens a vendor by id; it is
    called at most once per vendor and pass, so a rotated credential is picked up."""

    def __init__(
        self,
        ledger: LaunchLedger,
        open_adapter: Callable[[str], ComputeVendorAdapter],
        sink: ReceiptSink,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        sweep_interval_seconds: float = SWEEP_SECONDS,
        orphan_grace_seconds: float = ORPHAN_GRACE_SECONDS,
        vast_rate_check: bool = False,
        rate_check_interval_seconds: float = RATE_CHECK_SECONDS,
        rate_ceiling_cents: Callable[[str], int | None] = lambda vendor_id: None,
        progress: Callable[[], None] = lambda: None,
        should_stop: Callable[[], bool] = lambda: False,
    ):
        self._ledger, self._open, self._sink = ledger, open_adapter, sink
        self._timing: dict[str, Any] = {"now": now, "sleep": sleep, "clock": clock}
        self._now, self._sleep, self._clock = now, sleep, clock
        self._sweep_interval = sweep_interval_seconds
        self._grace = orphan_grace_seconds
        self._rate_check = vast_rate_check
        self._rate_interval = rate_check_interval_seconds
        self._rate_ceiling_cents = rate_ceiling_cents
        self._progress, self._should_stop = progress, should_stop
        self._swept: dict[str, float] = {}
        self._rate_read: dict[str, float] = {}

    def run_once(self) -> PassReport:
        """Never raises for one row: a workload that cannot be removed must not shield another."""
        report = PassReport()

        def corrupt(token: str) -> None:
            report.corrupt_rows += 1
            report.failed(ALERT_ROW)
            _log_line({"service": SERVICE_NAME, "action": "row_corrupt", "token": token[:32]})

        entries = self._ledger.list_open(on_corrupt=corrupt)
        adapters: dict[str, ComputeVendorAdapter | None] = {}
        for entry in entries:  # the earliest deadline first
            if self._should_stop():
                break
            try:
                self._handle(entry, adapters, report)
            except Exception as error:  # noqa: BLE001 - reported; the row stays open
                report.failed(ALERT_PASS, error)
                self._log(entry, "row_failed", error=error)
            self._progress()
        report.open_bindings = len(self._ledger.list_open(on_corrupt=lambda token: None))
        report.open_bindings += report.corrupt_rows
        self._forget({entry.token for entry in entries})
        return report

    def _forget(self, seen: set[str]) -> None:
        for marks in (self._swept, self._rate_read):
            for token in set(marks) - seen:
                del marks[token]

    def _log(self, entry: LedgerEntry, action: str, *, error: Exception | None = None, **more: Any):
        line = {
            "service": SERVICE_NAME,
            "action": action,
            "vendor": entry.vendor_id,
            "workload": entry.binding.workload_name,
            **more,
        }
        if error is not None:
            line["error_class"] = type(error).__name__
            if isinstance(error, ComputeVendorError):
                line["error_code"] = error.code
        _log_line(line)

    # -- what a row needs ------------------------------------------------------------------

    def _handle(
        self,
        entry: LedgerEntry,
        adapters: dict[str, ComputeVendorAdapter | None],
        report: PassReport,
    ) -> None:
        reason = self._due(entry)
        checks_rate = reason is None and self._rate_due(entry)
        if reason is None and not checks_rate:
            return
        adapter = self._adapter(entry, adapters, report)
        if adapter is None:
            return
        extra: dict[str, Any] = {}
        if checks_rate:
            drift = self._drift(adapter, entry, report)
            if drift is None:
                return
            reason, extra = RATE_DRIFT, drift
            # Kept first: if the removal fails or this process dies, the next pass goes on.
            entry = self._ledger.update(entry.token, CLEANUP_PENDING, reason=RATE_DRIFT)
        assert reason is not None
        self._remove(adapter, entry, reason, extra, report)

    def _due(self, entry: LedgerEntry) -> str | None:
        """Why this row's workload must go now, or None."""
        if deadline_passed(entry.binding, self._now()):
            return DEADLINE
        if entry.state == CLEANUP_PENDING and entry.external_id is not None:
            return entry.reason or ORPHAN
        if entry.state == LAUNCHED and entry.external_id is not None:
            return None
        known = parse_utc(entry.updated_at)
        waited = None if known is None else (self._now() - known).total_seconds()
        if entry.state != CLEANUP_PENDING and waited is not None and waited < self._grace:
            return None
        if not self._elapsed(self._swept, entry.token, self._sweep_interval):
            return None
        return entry.reason or ORPHAN

    def _elapsed(self, marks: dict[str, float], token: str, interval: float) -> bool:
        last, moment = marks.get(token), self._clock()
        if last is not None and moment - last < interval:
            return False
        marks[token] = moment
        return True

    def _adapter(
        self,
        entry: LedgerEntry,
        adapters: dict[str, ComputeVendorAdapter | None],
        report: PassReport,
    ) -> ComputeVendorAdapter | None:
        vendor_id = entry.vendor_id
        if vendor_id not in adapters:
            adapters[vendor_id] = None
            try:
                adapters[vendor_id] = self._open(vendor_id)
            except Exception as error:  # noqa: BLE001 - reported below for every row
                report.failed(ALERT_VENDOR, error)
                self._log(entry, "vendor_unavailable", error=error)
        if adapters[vendor_id] is None:
            report.vendor_errors += 1
        return adapters[vendor_id]

    # -- the Vast.ai rate ------------------------------------------------------------------

    def _rate_due(self, entry: LedgerEntry) -> bool:
        return (
            self._rate_check
            and entry.vendor_id == "vast"
            and entry.state == LAUNCHED
            and entry.external_id is not None
            and self._elapsed(self._rate_read, entry.token, self._rate_interval)
        )

    def _drift(
        self, adapter: ComputeVendorAdapter, entry: LedgerEntry, report: PassReport
    ) -> dict[str, Any] | None:
        """The two rates when the instance costs more than it may. The ceiling is the quoted
        rate, or without one the operator's hourly limit. A rate that cannot be read is reported
        and proves no drift."""
        external_id = entry.external_id
        assert external_id is not None
        ceiling = parse_rate_usd(entry.quoted_rate_usd)
        if ceiling is None and (cents := self._rate_ceiling_cents(entry.vendor_id)) is not None:
            ceiling = parse_rate_usd(f"{cents // 100}.{cents % 100:02d}")
        failure: Exception | None = None
        observed = None
        try:
            found = read_with_retry(
                lambda: adapter.observe(external_id), sleep=self._sleep, clock=self._clock
            )
            if found.vendor_state == "absent":
                return None  # nothing to price; the deadline pass closes the row
            observed = parse_rate_usd(found.cost.hourly_rate_usd)
        except ComputeVendorError as error:
            failure = error
        if observed is None or ceiling is None:
            report.rate_check_errors += 1
            report.failed(ALERT_READ, failure)
            self._log(entry, "rate_check_failed", error=failure)
            return None
        if observed <= ceiling:
            return None
        rates = {"observed_rate_usd": format(observed, "f"), "ceiling_rate_usd": f"{ceiling:f}"}
        self._log(entry, "rate_drift", **rates)
        return rates

    # -- removal ---------------------------------------------------------------------------

    def _remove(
        self,
        adapter: ComputeVendorAdapter,
        entry: LedgerEntry,
        reason: str,
        extra: Mapping[str, Any],
        report: PassReport,
    ) -> None:
        cost = self._last_cost(adapter, entry)
        settled, removed, failure = self._clean(adapter, entry, reason)
        digest = self._last_digest(entry)
        if not settled:
            report.cleanup_errors += 1
            report.failed(ALERT_CLEANUP, failure)
            self._ledger.update(
                entry.token, CLEANUP_PENDING, receipt_digest=digest, reason=entry.reason or reason
            )
            self._log(entry, "cleanup_incomplete", error=failure, reason=reason)
            return
        overdue = deadline_passed(entry.binding, self._now())
        if entry.external_id is None and not removed and not overdue:
            # Nothing found is not nothing created. Look again until the deadline has passed. The
            # row is not touched: ``updated_at`` starts the grace period.
            return
        if digest is not None:
            self._ledger.update(entry.token, entry.state, receipt_digest=digest)
        self._ledger.mark_settled(
            entry.token, _settlement(cost, entry.reason or reason, removed, extra)
        )
        if reason == DEADLINE:
            report.deadlines_enforced += 1
        elif reason == RATE_DRIFT:
            report.rate_drift_cleanups += 1
        else:
            report.orphans_swept += 1
        self._log(entry, "settled", reason=reason, removed=len(removed))

    def _last_cost(
        self, adapter: ComputeVendorAdapter, entry: LedgerEntry
    ) -> CostObservation | None:
        """What it cost so far: after the removal most vendors no longer say."""
        if entry.external_id is None:
            return None
        try:
            found = observe_workload(
                adapter, entry.binding, entry.external_id, self._sink, **self._timing
            )
        except Exception:  # noqa: BLE001 - a missing estimate must not delay the removal
            return None
        return found.cost

    def _clean(
        self, adapter: ComputeVendorAdapter, entry: LedgerEntry, reason: str
    ) -> tuple[bool, tuple[str, ...], Exception | None]:
        """Remove by id, and if that is not possible or not proved, sweep by name. Whether it is
        settled, what was deleted, and the last failure."""
        binding, external_id = entry.binding, entry.external_id
        failure: Exception | None = None
        if external_id is not None:
            try:
                if reason == DEADLINE:
                    result: CleanupResult | None = enforce_deadline_watchdog(
                        adapter, binding, external_id, self._sink, **self._timing
                    )
                else:
                    result = cleanup_workload(
                        adapter, binding, external_id, self._sink, **self._timing
                    )
                if result is not None and result.settled:
                    removed = result.external_ids if result.basis == "deleted" else ()
                    return True, removed, None
            except Exception as error:  # noqa: BLE001 - the sweep below is the second try
                failure = error
        try:
            swept = cleanup_by_token(adapter, binding, self._sink, **self._timing)
            settled = swept.settled
            if settled and external_id is not None:
                # The name may not find what the id names.
                settled = adapter.confirm_settled(external_id, binding.workload_name).settled
        except Exception as error:  # noqa: BLE001 - reported; the row stays open
            return False, (), error
        return settled, swept.external_ids, None if settled else failure

    def _last_digest(self, entry: LedgerEntry) -> str | None:
        try:
            return self._sink.last_digest(entry.token)
        except Exception:  # noqa: BLE001 - the ledger row matters more than its pointer
            return None


def _settlement(
    cost: CostObservation | None, reason: str, removed: tuple[str, ...], extra: Mapping[str, Any]
) -> dict[str, Any]:
    """The fields of a campaign settlement, and why the watchdog wrote it. It is never final:
    the watchdog sees an estimate at most, and an unknown cost is null, never zero."""
    cents = None
    if cost is not None:
        amounts = [n for n in (cost.estimated_cents, cost.billed_cents) if n is not None]
        cents = max(amounts, default=None)
    return {
        "cents": cents,
        "basis": "unknown" if cents is None else "human_reconcile",
        "final": False,
        **({} if cents is None else {"estimate_cents": cents}),
        "settled_by": SERVICE_NAME,
        "reason": reason,
        "removed": list(removed),
        **extra,
    }


# -- health --------------------------------------------------------------------------------------


class WatchdogHealth:
    """The ``tessera.service-health.v1`` file, in the guardian's shape: the shared probes read
    it as it is. The watchdog's own numbers are in ``watchdog_passes``; ``alert`` is there only
    while something needs attention. A failed write never stops the watchdog."""

    def __init__(
        self,
        path: Path | None,
        *,
        wall: Callable[[], float] = time.time,
        write: Callable[[Path, dict[str, Any]], None] = write_health,
    ):
        self.path, self._wall, self._write = path, wall, write
        self.started_at = self.last_loop_at = wall()
        self.loops = self.consecutive_errors = 0
        self.last_error_class: str | None = None
        self.alert: str | None = None
        self.passes: dict[str, int] = PassReport().counts()

    def document(self, state: str) -> dict[str, Any]:
        return {
            "schema": HEALTH_SCHEMA,
            "name": SERVICE_NAME,
            "pid": os.getpid(),
            "state": state,
            "started_at": self.started_at,
            "last_loop_at": self.last_loop_at,
            "loops": self.loops,
            "consecutive_errors": self.consecutive_errors,
            "last_error_class": self.last_error_class,
            "watchdog_passes": dict(self.passes),
            **({} if self.alert is None else {"alert": self.alert}),
        }

    def write(self, state: str = "running") -> None:
        if self.path is None:
            return
        try:
            self._write(self.path, self.document(state))
        except Exception:  # noqa: BLE001 - see the class
            _log_line({"service": SERVICE_NAME, "action": "health_write_failed"})

    def progress(self) -> None:
        """Between two rows: a removal can take minutes, and the pass is still alive."""
        self.last_loop_at = self._wall()
        self.write()

    def finished(self, report: PassReport) -> None:
        """``open_bindings`` is the current number; the others count since the process started."""
        self.loops += 1
        self.last_loop_at = self._wall()
        for name, value in report.counts().items():
            self.passes[name] = value if name == "open_bindings" else self.passes[name] + value
        self.consecutive_errors = 0 if report.clean else self.consecutive_errors + 1
        self.last_error_class = report.last_error_class
        self.alert = report.alert
        self.write()


# -- the process --------------------------------------------------------------------------------


def _seconds(low: float, high: float) -> Callable[[str], float]:
    def parse(text: str) -> float:
        value = float(text)
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"must be {low:g} to {high:g} seconds")
        return value

    return parse


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", required=True, help="absolute compute vendors file")
    parser.add_argument("--ledger", required=True, help="absolute path of the launch ledger")
    parser.add_argument("--receipts", required=True, help="absolute owner-only directory")
    parser.add_argument("--health-file", type=Path, help="where to write the health document")
    parser.add_argument("--once", action="store_true", help="one pass, then exit")
    for name, default, low, text in (
        ("--interval-seconds", POLL_SECONDS, 1, "pause between two passes"),
        ("--sweep-interval-seconds", SWEEP_SECONDS, 30, "between two sweeps for one launch"),
        ("--orphan-grace-seconds", ORPHAN_GRACE_SECONDS, 60, "left to a launcher to confirm"),
        ("--rate-check-interval-seconds", RATE_CHECK_SECONDS, 30, "between two rate checks"),
    ):
        parser.add_argument(name, type=_seconds(low, 86400), default=default, help=text)
    parser.add_argument(
        "--vast-rate-check",
        action="store_true",
        help="also remove a Vast.ai instance whose rate rose above the quoted one",
    )


def _hourly_ceiling(vendors: VendorsFile, vendor_id: str) -> int | None:
    try:
        return vendors.entry(vendor_id).limits.max_hourly_rate_cents
    except VendorUnavailable:
        return None


def run(
    args: argparse.Namespace,
    *,
    opener: Callable[..., Any] = open_vendor,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    stop: StopFlag | None = None,
    wait: Callable[[float], bool] | None = None,
) -> int:
    """0 after an orderly stop, or with ``--once`` after a pass without any alert."""
    lock_fd = None
    ledger: LaunchLedger | None = None
    health = WatchdogHealth(args.health_file, wall=lambda: now().timestamp())
    try:
        vendors = parse_vendors(load_vendors_file(args.config))
        sink = FileReceiptSink(args.receipts)
        ledger = LaunchLedger(args.ledger, now=now, sleep=sleep, clock=clock)
        lock_fd = open_private_file(Path(f"{ledger.path}.watchdog.lock"))
    except ValueError as error:  # every message of these is fixed text
        if ledger is not None:
            ledger.close()
        print(f"{SERVICE_NAME}: refused: {error}", file=sys.stderr)
        return EXIT_FAILED if str(error) == "ledger_busy" else EXIT_REFUSED
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"{SERVICE_NAME}: another one is running on this ledger", file=sys.stderr)
            return EXIT_FAILED
        if stop is None:
            stop = StopFlag()
            stop.install()
        watchdog = VendorWatchdog(
            ledger,
            lambda vendor_id: opener(vendors.entry(vendor_id), clock=now),
            sink,
            now=now,
            sleep=sleep,
            clock=clock,
            sweep_interval_seconds=args.sweep_interval_seconds,
            orphan_grace_seconds=args.orphan_grace_seconds,
            vast_rate_check=args.vast_rate_check,
            rate_check_interval_seconds=args.rate_check_interval_seconds,
            rate_ceiling_cents=lambda vendor_id: _hourly_ceiling(vendors, vendor_id),
            progress=health.progress,
            should_stop=lambda: stop.requested,
        )
        return _loop(watchdog, health, stop, wait or stop.wait, args)
    finally:
        os.close(lock_fd)
        ledger.close()


def _loop(
    watchdog: VendorWatchdog,
    health: WatchdogHealth,
    stop: StopFlag,
    wait: Callable[[float], bool],
    args: argparse.Namespace,
) -> int:
    health.write()
    while True:
        try:
            report = watchdog.run_once()
        except Exception as error:  # noqa: BLE001 - the next pass tries again
            report = PassReport(open_bindings=health.passes["open_bindings"])
            report.failed(ALERT_LEDGER if isinstance(error, LedgerError) else ALERT_PASS, error)
            _log_line(
                {
                    "service": SERVICE_NAME,
                    "action": "pass_failed",
                    "error_class": type(error).__name__,
                }
            )
        health.finished(report)
        if args.once:
            print(json.dumps({**report.counts(), "alert": report.alert}, sort_keys=True))
        if args.once or stop.requested or wait(args.interval_seconds) or stop.requested:
            break
    health.write("stopped")
    return EXIT_FAILED if args.once and not report.clean else 0


def main(argv: list[str] | None = None, **injected: Any) -> int:
    parser = argparse.ArgumentParser(
        prog="compute_vendor_watchdog", description=(__doc__ or "").split("\n\n")[0]
    )
    add_arguments(parser)
    return run(parser.parse_args(argv), **injected)


if __name__ == "__main__":
    raise SystemExit(main())
