"""The deadline watchdog over synthetic vendors: no network and no real wait."""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest
from compute_vendor_payloads import AMPLE, LambdaHarness, RunPodHarness, VastHarness

import tessera_control
from tessera_control import compute_vendor_cli as cli
from tessera_control import compute_vendor_ops as ops
from tessera_control import compute_vendor_watchdog as watchdogs
from tessera_control.compute_vendor_errors import ComputeVendorError
from tessera_control.compute_vendor_fixture import ScriptedFailure
from tessera_control.compute_vendor_ledger import LaunchLedger, LedgerError
from tessera_control.compute_vendor_receipts import FileReceiptSink
from tessera_control.compute_vendors import CleanupResult, VendorUnavailable
from tessera_worker.service_loop import StopFlag

ROOT = Path(__file__).resolve().parents[1]
DEADLINE_SECONDS = 4500  # 900 to provision and 3600 to run
BROKEN = ScriptedFailure(500)


class Bench:
    """One synthetic vendor, a ledger and a watchdog on one hand-driven clock."""

    def __init__(self, path, harness=None, **options):
        self.path = path
        self.world = (harness or VastHarness()).world()
        self.clock = self.world.clock
        self.timing = {
            "now": self.clock.now,
            "sleep": self.clock.sleep,
            "clock": self.clock.monotonic,
        }
        self.ledger = LaunchLedger(path / "launches.sqlite", **self.timing)
        self.sink = FileReceiptSink(path / "receipts")
        self.opened = []
        self.watchdog = self.build(**options)

    def build(self, **options):
        return watchdogs.VendorWatchdog(self.ledger, self.open, self.sink, **self.timing, **options)

    def open(self, vendor_id):
        self.opened.append(vendor_id)
        if vendor_id != self.vendor_id:
            raise VendorUnavailable("the vendor is not configured")
        return self.world.adapter

    @property
    def vendor_id(self):
        return self.world.adapter.manifest.vendor_id

    def bind(self, reference="attempt", vendor=None):
        return ops.bind_launch(
            vendor or self.vendor_id, reference, 0, self.world.spec(), now=self.clock.now()
        )

    def create(self, binding):
        return ops.launch_workload(
            self.world.adapter,
            self.world.spec(),
            binding,
            AMPLE,
            self.world.limits,
            self.sink,
            **self.timing,
        )

    def launched(self, reference="attempt", quoted="quote"):
        """A workload as a launcher leaves it: recorded, created and confirmed."""
        binding = self.bind(reference)
        self.ledger.record_binding(binding)
        result = self.create(binding)
        rate = result.quote.hourly_rate_usd if quoted == "quote" else quoted
        self.ledger.update(binding.token, "launched", result.external_id, quoted_rate_usd=rate)
        return binding, result.external_id

    def lost(self, reference="attempt"):
        """Recorded and created, but the launcher died before it learned the id."""
        binding = self.bind(reference)
        self.ledger.record_binding(binding)
        self.world.lose_next_create_reply()
        with pytest.raises(ComputeVendorError):
            self.create(binding)
        return binding

    def row(self, binding):
        return self.ledger.get(binding.token)

    def operations(self, since=0):
        return [item.operation for item in self.world.requests[since:] if item.mutating]


@pytest.fixture
def bench(tmp_path):
    return Bench(tmp_path)


# -- the deadline ------------------------------------------------------------------------------


def test_before_the_deadline_nothing_is_touched(bench):
    binding, _ = bench.launched()
    before, row = len(bench.world.requests), bench.row(binding)
    bench.clock.advance(DEADLINE_SECONDS - 1)
    report = bench.watchdog.run_once()
    assert report.clean and report.open_bindings == 1
    assert report.deadlines_enforced == 0
    assert bench.opened == [] and len(bench.world.requests) == before
    assert bench.row(binding) == row


@pytest.mark.parametrize(
    ("harness", "delete"),
    [
        (VastHarness(), "destroy_instance"),
        (LambdaHarness(), "terminate_instance"),
        (RunPodHarness(), "delete_pod"),
    ],
    ids=lambda value: getattr(value, "vendor_id", ""),
)
def test_at_the_deadline_the_workload_is_removed_and_not_only_stopped(tmp_path, harness, delete):
    bench = Bench(tmp_path, harness)
    binding, external_id = bench.launched()
    before = len(bench.world.requests)
    bench.clock.advance(DEADLINE_SECONDS)
    report = bench.watchdog.run_once()
    assert delete in bench.operations(before)
    assert not [row for row in bench.world.workloads.values() if row.get("status") != "terminated"]
    assert report.clean and (report.deadlines_enforced, report.open_bindings) == (1, 0)
    row = bench.row(binding)
    assert (row.state, row.external_id) == ("settled", external_id)
    assert row.receipt_digest == bench.sink.last_digest(binding.token) is not None
    assert row.settlement["reason"] == "deadline"
    assert row.settlement["settled_by"] == "compute-vendor-watchdog"
    assert row.settlement["removed"] == [external_id]
    # An estimate, never a bill.
    assert (row.settlement["basis"], row.settlement["final"]) == ("human_reconcile", False)
    assert row.settlement["cents"] == row.settlement["estimate_cents"] > 0


def test_a_settled_row_is_left_alone(bench):
    bench.launched()
    bench.clock.advance(DEADLINE_SECONDS)
    bench.watchdog.run_once()
    before = len(bench.world.requests)
    report = bench.watchdog.run_once()
    assert report.counts() == watchdogs.PassReport().counts()
    assert len(bench.world.requests) == before


def test_a_failed_removal_keeps_the_row_open_until_a_later_pass(bench):
    binding, external_id = bench.launched()
    bench.clock.advance(DEADLINE_SECONDS)
    bench.world.fail_next("delete", BROKEN, times=2)  # by id, and then by name
    report = bench.watchdog.run_once()
    assert (report.alert, report.cleanup_errors) == ("cleanup_incomplete", 1)
    assert report.last_error_class == "ComputeVendorError"
    assert (report.deadlines_enforced, report.open_bindings) == (0, 1)
    row = bench.row(binding)
    assert (row.state, row.reason, row.settlement) == ("cleanup_pending", "deadline", None)
    assert row.receipt_digest == bench.sink.last_digest(binding.token)
    assert external_id in bench.world.workloads

    assert bench.watchdog.run_once().deadlines_enforced == 1
    assert bench.world.workloads == {} and bench.row(binding).state == "settled"


def test_a_delete_that_fails_by_id_is_tried_by_name_in_the_same_pass(bench):
    binding, _ = bench.launched()
    bench.clock.advance(DEADLINE_SECONDS)
    bench.world.fail_next("delete", BROKEN)
    assert bench.watchdog.run_once().clean
    assert bench.world.workloads == {} and bench.row(binding).state == "settled"


def test_a_removal_that_is_not_proved_keeps_the_row_open(bench, monkeypatch):
    binding, external_id = bench.launched()
    bench.clock.advance(DEADLINE_SECONDS)
    unproved = CleanupResult((external_id,), False, "already_absent")
    with monkeypatch.context() as patch:
        patch.setattr(bench.world.adapter, "confirm_settled", lambda *_: unproved)
        report = bench.watchdog.run_once()
    # The vendor accepted the delete and lists nothing. That is still not proof.
    assert bench.world.workloads == {}
    assert (report.alert, report.deadlines_enforced) == ("cleanup_incomplete", 0)
    assert bench.row(binding).state == "cleanup_pending"
    assert bench.watchdog.run_once().clean and bench.row(binding).state == "settled"


def test_an_unreadable_cost_is_unknown_and_does_not_delay_the_removal(bench, monkeypatch):
    binding, _ = bench.launched()
    bench.clock.advance(DEADLINE_SECONDS)

    def unreadable(*_, **__):
        raise RuntimeError("no reading")

    monkeypatch.setattr(watchdogs, "observe_workload", unreadable)
    assert bench.watchdog.run_once().deadlines_enforced == 1
    settlement = bench.row(binding).settlement
    assert (settlement["cents"], settlement["basis"]) == (None, "unknown")


def test_a_vendor_that_cannot_be_opened_does_not_shield_another(bench):
    foreign = [bench.bind(name, "runpod") for name in ("one", "two")]
    for binding in foreign:
        bench.ledger.record_binding(binding, state="launched", external_id="pod1")
    binding, _ = bench.launched()
    bench.clock.advance(DEADLINE_SECONDS)
    report = bench.watchdog.run_once()
    assert (report.alert, report.vendor_errors) == ("vendor_unavailable", 2)
    assert (report.deadlines_enforced, report.open_bindings) == (1, 2)
    assert sorted(bench.opened) == ["runpod", "vast"]  # once per vendor and pass
    assert bench.row(binding).state == "settled"
    assert {bench.row(item).state for item in foreign} == {"launched"}


def test_a_damaged_row_is_reported_and_does_not_shield_another(bench):
    damaged, _ = bench.launched("damaged")
    binding, _ = bench.launched("good")
    db = sqlite3.connect(bench.ledger.path)
    db.execute("UPDATE launches SET binding='{}' WHERE token=?", (damaged.token,))
    db.commit()
    db.close()
    bench.clock.advance(DEADLINE_SECONDS)
    report = bench.watchdog.run_once()
    assert (report.alert, report.corrupt_rows) == ("ledger_row_corrupt", 1)
    assert (report.deadlines_enforced, report.open_bindings) == (1, 1)
    assert bench.row(binding).state == "settled"


def test_an_unexpected_error_in_one_row_does_not_shield_another(bench, monkeypatch):
    first, _ = bench.launched("first")
    second, _ = bench.launched("second")
    bench.clock.advance(DEADLINE_SECONDS)
    settle = bench.ledger.mark_settled

    def once(*arguments):
        monkeypatch.setattr(bench.ledger, "mark_settled", settle)
        raise RuntimeError("unexpected")

    monkeypatch.setattr(bench.ledger, "mark_settled", once)
    report = bench.watchdog.run_once()
    assert (report.alert, report.last_error_class) == ("watchdog_pass_failed", "RuntimeError")
    assert (report.deadlines_enforced, report.open_bindings) == (1, 1)
    assert sorted(bench.row(item).state for item in (first, second)) == ["launched", "settled"]


# -- orphans -----------------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["bound", "uncertain"])
def test_an_unconfirmed_launch_is_swept_by_name_after_the_grace_period(bench, state):
    binding = bench.lost()
    bench.world.add_duplicate(binding.workload_name)
    if state != "bound":
        bench.ledger.update(binding.token, state)
    created = len(bench.world.requests)
    bench.clock.advance(watchdogs.ORPHAN_GRACE_SECONDS - 1)
    assert bench.watchdog.run_once().clean
    assert len(bench.world.requests) == created  # a launcher may still be at work

    bench.clock.advance(1)
    report = bench.watchdog.run_once()
    assert (report.orphans_swept, report.deadlines_enforced, report.open_bindings) == (1, 0, 0)
    assert bench.world.workloads == {}  # the duplicate too
    row = bench.row(binding)
    assert (row.state, row.settlement["reason"]) == ("settled", "orphan")
    assert sorted(row.settlement["removed"]) == ["501", "888"]
    # Nobody read its price, and unknown is not zero.
    assert (row.settlement["cents"], row.settlement["basis"]) == (None, "unknown")


def test_a_sweep_that_finds_nothing_is_repeated_until_the_deadline(bench):
    binding = bench.bind()
    row = bench.ledger.record_binding(binding)
    bench.clock.advance(watchdogs.ORPHAN_GRACE_SECONDS)
    report = bench.watchdog.run_once()
    assert report.clean and (report.orphans_swept, report.open_bindings) == (0, 1)
    assert bench.row(binding) == row  # nor does it start a new grace period

    swept = len(bench.world.requests)
    assert bench.watchdog.run_once().open_bindings == 1
    assert len(bench.world.requests) == swept  # not more often than the sweep interval

    bench.create(binding)  # it appears late
    bench.clock.advance(watchdogs.SWEEP_SECONDS)
    assert bench.watchdog.run_once().orphans_swept == 1
    assert bench.world.workloads == {}


def test_an_empty_sweep_after_the_deadline_closes_the_row(bench):
    binding = bench.bind()
    bench.ledger.record_binding(binding)
    bench.clock.advance(DEADLINE_SECONDS)
    assert bench.watchdog.run_once().open_bindings == 0
    settlement = bench.row(binding).settlement
    assert (settlement["removed"], settlement["cents"]) == ([], None)


def test_a_pending_cleanup_with_a_known_id_does_not_wait(bench):
    binding, _ = bench.launched()
    bench.ledger.update(binding.token, "cleanup_pending")
    assert bench.watchdog.run_once().orphans_swept == 1
    assert bench.world.workloads == {} and bench.row(binding).state == "settled"


# -- the Vast.ai rate --------------------------------------------------------------------------


def set_rate(bench, external_id, rate):
    bench.world.workloads[external_id]["dph_total"] = rate


def test_a_rate_above_the_quote_leads_to_a_removal(tmp_path):
    bench = Bench(tmp_path, vast_rate_check=True)
    binding, external_id = bench.launched()
    assert bench.row(binding).quoted_rate_usd == "0.412"
    assert bench.watchdog.run_once().clean and external_id in bench.world.workloads

    set_rate(bench, external_id, 0.5)
    assert bench.watchdog.run_once().rate_drift_cleanups == 0  # not due yet
    bench.clock.advance(watchdogs.RATE_CHECK_SECONDS)
    report = bench.watchdog.run_once()
    assert (report.rate_drift_cleanups, report.open_bindings) == (1, 0)
    assert bench.world.workloads == {}
    settlement = bench.row(binding).settlement
    assert settlement["reason"] == "vast_rate_drift"
    assert (settlement["observed_rate_usd"], settlement["ceiling_rate_usd"]) == ("0.5", "0.412")


def test_the_rate_check_is_opt_in_and_for_vast_only(tmp_path):
    for name, harness, options in (
        ("off", VastHarness(), {}),
        ("other", LambdaHarness(), {"vast_rate_check": True}),
    ):
        path = tmp_path / name
        path.mkdir(mode=0o700)
        bench = Bench(path, harness, **options)
        bench.launched()
        before = len(bench.world.requests)
        assert bench.watchdog.run_once().clean
        assert len(bench.world.requests) == before


def test_without_a_quoted_rate_the_operator_limit_is_the_ceiling(tmp_path):
    bench = Bench(tmp_path, vast_rate_check=True, rate_ceiling_cents=lambda vendor: 45)
    binding, external_id = bench.launched(quoted=None)
    assert bench.watchdog.run_once().clean
    set_rate(bench, external_id, 0.46)
    bench.clock.advance(watchdogs.RATE_CHECK_SECONDS)
    assert bench.watchdog.run_once().rate_drift_cleanups == 1
    assert bench.row(binding).settlement["ceiling_rate_usd"] == "0.45"


@pytest.mark.parametrize("problem", ["rate", "read", "ceiling"])
def test_a_rate_that_cannot_be_judged_is_reported_and_removes_nothing(tmp_path, problem):
    bench = Bench(tmp_path, vast_rate_check=True)
    _, external_id = bench.launched(quoted=None if problem == "ceiling" else "quote")
    if problem == "rate":
        set_rate(bench, external_id, None)
    elif problem == "read":
        bench.world.fail_next("read", ScriptedFailure(401))
    before = len(bench.world.requests)
    report = bench.watchdog.run_once()
    assert (report.alert, report.rate_check_errors) == ("rate_check_failed", 1)
    assert bench.operations(before) == [] and external_id in bench.world.workloads


def test_a_failed_removal_after_a_rate_rise_goes_on_in_the_next_pass(tmp_path):
    bench = Bench(tmp_path, vast_rate_check=True)
    binding, external_id = bench.launched()
    set_rate(bench, external_id, 0.5)
    bench.world.fail_next("delete", BROKEN, times=2)
    assert bench.watchdog.run_once().alert == "cleanup_incomplete"
    row = bench.row(binding)
    assert (row.state, row.reason) == ("cleanup_pending", "vast_rate_drift")
    # Neither the interval nor a rate that fell again keeps it.
    set_rate(bench, external_id, 0.1)
    assert bench.build().run_once().rate_drift_cleanups == 1
    assert bench.row(binding).settlement["reason"] == "vast_rate_drift"


# -- the health file ---------------------------------------------------------------------------

HEALTH_KEYS = {
    "schema",
    "name",
    "pid",
    "state",
    "started_at",
    "last_loop_at",
    "loops",
    "consecutive_errors",
    "last_error_class",
    "watchdog_passes",
}


def test_the_health_document_has_the_shared_shape(tmp_path):
    moments = iter([100.0, 130.0, 160.0])
    path = tmp_path / "health.json"
    health = watchdogs.WatchdogHealth(path, wall=lambda: next(moments))
    health.write()
    first = json.loads(path.read_text())
    assert set(first) == HEALTH_KEYS  # ``alert`` only while there is one
    assert first["schema"] == "tessera.service-health.v1"
    assert (first["name"], first["pid"]) == ("compute-vendor-watchdog", os.getpid())
    assert (first["state"], first["loops"], first["started_at"]) == ("running", 0, 100.0)

    report = watchdogs.PassReport(open_bindings=3, deadlines_enforced=2, cleanup_errors=1)
    report.failed("rate_check_failed")
    report.failed("cleanup_incomplete", RuntimeError("x"))
    health.finished(report)
    second = json.loads(path.read_text())
    assert set(second) == HEALTH_KEYS | {"alert"}
    assert second["alert"] == "cleanup_incomplete"  # the more serious one
    assert (second["consecutive_errors"], second["last_error_class"]) == (1, "RuntimeError")
    assert second["last_loop_at"] == 130.0

    health.finished(watchdogs.PassReport(open_bindings=1, deadlines_enforced=1))
    third = json.loads(path.read_text())
    assert set(third) == HEALTH_KEYS
    assert (third["loops"], third["consecutive_errors"], third["last_error_class"]) == (2, 0, None)
    assert third["watchdog_passes"] == {
        "open_bindings": 1,  # the current number; the others are totals
        "deadlines_enforced": 3,
        "orphans_swept": 0,
        "rate_drift_cleanups": 0,
        "cleanup_errors": 1,
        "rate_check_errors": 0,
        "vendor_errors": 0,
        "corrupt_rows": 0,
    }


def test_the_health_file_is_replaced_whole_and_owner_only(tmp_path, monkeypatch, capsys):
    path = tmp_path / "health.json"
    health = watchdogs.WatchdogHealth(path, wall=lambda: 1.0)
    before = os.umask(0)
    try:
        health.write()
    finally:
        os.umask(before)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    old = path.read_bytes()

    def fail(*_):
        raise OSError("no space")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail)
        health.finished(watchdogs.PassReport())  # does not raise
    assert path.read_bytes() == old
    assert [item.name for item in tmp_path.iterdir()] == ["health.json"]
    captured = capsys.readouterr()
    assert "health_write_failed" in captured.err and captured.out == ""


def test_the_shared_probe_reads_the_health_file(tmp_path, capsys):
    script = ROOT / "deploy/systemd/tessera-health-check"
    loader = SourceFileLoader("tessera_health_check", str(script))
    before, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        probe = importlib.util.module_from_spec(
            importlib.util.spec_from_loader(loader.name, loader)
        )
        loader.exec_module(probe)
    finally:
        sys.dont_write_bytecode = before
    path = tmp_path / "health.json"
    health = watchdogs.WatchdogHealth(path)
    health.write()
    assert probe.main(["probe", str(path), "900"]) == 0
    health.write("stopped")
    assert probe.main(["probe", str(path), "900"]) == 1
    watchdogs.WatchdogHealth(path, wall=lambda: time.time() - 1000).write()
    assert probe.main(["probe", str(path), "900"]) == 1
    capsys.readouterr()


# -- the process -------------------------------------------------------------------------------


class Process:
    """The command line over one synthetic vendor."""

    def __init__(self, path):
        self.bench = Bench(path)
        self.health = path / "health.json"
        self.config = path / "vendors.json"
        self.entries = []
        limits = {
            "max_hourly_rate_cents": 300,
            "max_launch_cents": 2000,
            "max_runtime_seconds": 14400,
        }
        entry = {
            "vendor": "vast",
            "enabled": True,
            "credential": {"source": "file", "path": str(path / "absent-key")},
            "limits": limits,
        }
        self.config.write_text(
            json.dumps({"schema": "tessera.compute-vendors.v1", "vendors": [entry]})
        )
        self.config.chmod(0o600)

    def arguments(self, *extra):
        return [
            *("--config", str(self.config), "--ledger", str(self.bench.ledger.path)),
            *("--receipts", str(self.bench.path / "receipts")),
            *("--health-file", str(self.health), *extra),
        ]

    def open(self, entry, *, clock):
        self.entries.append(entry.vendor)
        return self.bench.world.adapter

    def run(self, *extra, **options):
        values = {"opener": self.open, "stop": StopFlag(), **self.bench.timing, **options}
        return watchdogs.main(self.arguments(*extra), **values)

    def document(self):
        return json.loads(self.health.read_text())


@pytest.fixture
def process(tmp_path):
    return Process(tmp_path)


def printed_document(capsys):
    """All of stdout is one JSON document; the log lines are on stderr."""
    return json.loads(capsys.readouterr().out)


def test_once_makes_one_pass_and_prints_its_counts(process, capsys):
    binding, _ = process.bench.launched()
    process.bench.clock.advance(DEADLINE_SECONDS)
    assert process.run("--once") == 0
    printed = printed_document(capsys)
    assert (printed["deadlines_enforced"], printed["alert"]) == (1, None)
    assert process.bench.row(binding).state == "settled"
    document = process.document()
    assert (document["state"], document["loops"]) == ("stopped", 1)
    assert document["watchdog_passes"]["deadlines_enforced"] == 1
    assert document["last_loop_at"] == process.bench.clock.now().timestamp()


def test_once_fails_when_something_needs_attention(process, capsys):
    process.bench.launched()
    process.bench.clock.advance(DEADLINE_SECONDS)
    process.bench.world.fail_next("delete", BROKEN, times=2)
    assert process.run("--once") == watchdogs.EXIT_FAILED
    assert printed_document(capsys)["alert"] == "cleanup_incomplete"
    document = process.document()
    assert (document["alert"], document["consecutive_errors"]) == ("cleanup_incomplete", 1)


def test_the_loop_goes_on_until_it_is_stopped(process):
    process.bench.launched()
    seen = []

    def wait(seconds):
        seen.append((seconds, process.document()))
        process.bench.clock.advance(DEADLINE_SECONDS)
        return len(seen) == 2

    assert process.run("--interval-seconds", "45", wait=wait) == 0
    assert [seconds for seconds, _ in seen] == [45, 45]
    first, second = (document for _, document in seen)
    assert (first["state"], first["watchdog_passes"]["open_bindings"]) == ("running", 1)
    assert (second["loops"], second["watchdog_passes"]["open_bindings"]) == (2, 0)
    assert second["last_loop_at"] - first["last_loop_at"] >= DEADLINE_SECONDS
    assert process.document()["state"] == "stopped"


def test_a_ledger_failure_is_an_alert_and_not_the_end(process, monkeypatch):
    calls = []
    listed = LaunchLedger.list_open

    def fails_twice(self, **options):
        calls.append(1)
        if len(calls) <= 2:
            raise LedgerError("ledger_unreadable")
        return listed(self, **options)

    monkeypatch.setattr(LaunchLedger, "list_open", fails_twice)
    seen = []

    def wait(_):
        seen.append(process.document())
        return len(seen) == 3

    assert process.run(wait=wait) == 0
    assert [item.get("alert") for item in seen] == ["ledger_unavailable"] * 2 + [None]
    assert [item["consecutive_errors"] for item in seen] == [1, 2, 0]


def test_a_stop_request_ends_the_pass_between_two_rows(process):
    process.bench.launched("first")
    process.bench.launched("second")
    process.bench.clock.advance(DEADLINE_SECONDS)
    stop = StopFlag()

    def opener(entry, *, clock):
        stop.request()
        return process.bench.world.adapter

    assert process.run(stop=stop, opener=opener) == 0
    assert process.document()["watchdog_passes"]["open_bindings"] == 1
    assert len(process.bench.world.workloads) == 1


def test_a_second_watchdog_on_the_same_ledger_is_refused(process, capsys):
    codes = []

    def wait(_):
        codes.append(process.run("--once"))
        return True

    assert process.run(wait=wait) == 0
    assert codes == [watchdogs.EXIT_FAILED]
    assert "another one is running" in capsys.readouterr().err


def test_a_configuration_that_cannot_work_is_refused_with_its_own_code(process, capsys):
    process.config.chmod(0o644)
    assert process.run("--once") == watchdogs.EXIT_REFUSED
    process.config.chmod(0o600)
    process.bench.path.chmod(0o755)
    try:
        assert process.run("--once") == watchdogs.EXIT_REFUSED
    finally:
        process.bench.path.chmod(0o700)
    assert "ledger_directory_not_private" in capsys.readouterr().err
    assert not process.health.exists() and process.entries == []


@pytest.mark.parametrize(
    "arguments",
    [
        ("--interval-seconds", "0"),
        ("--sweep-interval-seconds", "1"),
        ("--orphan-grace-seconds", "nan"),
        ("--rate-check-interval-seconds", "x"),
    ],
)
def test_an_interval_out_of_range_is_a_usage_error(process, arguments, capsys):
    with pytest.raises(SystemExit) as caught:
        process.run("--once", *arguments)
    assert caught.value.code == 2


def test_the_operator_cli_runs_the_same_watchdog(process, capsys):
    process.bench.ledger.record_binding(process.bench.bind())
    arguments = ["watchdog", *process.arguments("--once")]
    before = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}
    try:
        assert cli.main(arguments, opener=process.open, **process.bench.timing) == 0
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)
    assert printed_document(capsys)["open_bindings"] == 1


def test_the_module_runs_as_a_process(process):
    """A real process, with nothing due: it opens no vendor and reads no credential."""
    process.bench.ledger.record_binding(process.bench.bind())
    process.bench.ledger.mark_settled(process.bench.bind().token, {"cents": 0})
    source = str(Path(tessera_control.__file__).resolve().parents[1])
    done = subprocess.run(
        [sys.executable, "-m", "tessera_control.compute_vendor_watchdog"]
        + process.arguments("--once"),
        env={**os.environ, "PYTHONPATH": source},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["open_bindings"] == 0
    assert process.document()["state"] == "stopped"
