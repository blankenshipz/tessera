"""ADR 0329: the stop tail of a run that did not complete has an absolute cap, and the live
check's own hard watchdog always leaves a receipt.

Fakes on a fake clock for the cap; a fake timer and exit for the watchdog; one real child process
for the executor's wind-up signal (no network, no provider, no control database).
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time

import pytest
from test_salad_live_check_fenced_stop import WINDOW, FencedSession, drive
from test_salad_live_check_precustody_tail import PrecustodySession

from tessera_control import salad_live_check as live
from tessera_control import salad_live_child
from tessera_control.campaign_salad_executor import (
    SUBPROCESS_GRACE_SECONDS,
    LiveCheckRunner,
    RouteTimeout,
)
from tessera_control.salad_live_check import (
    HARD_STOP_RUN,
    HARD_STOP_TAIL,
    HARD_STOP_WINDUP,
    RUN_HARD_GRACE_SECONDS,
    STOP_TAIL_CAP_SECONDS,
    TAIL_ENDED_CAP,
    TAIL_HARD_MARGIN_SECONDS,
    HardStop,
)

SCHEMA = "tessera.salad.live-check.v1"


def cancelled_at(session):
    return session.started_at + session.fenced_at


@pytest.mark.parametrize("counts", ["unknown", "running"])
def test_a_silent_guardian_no_longer_holds_the_route_to_its_window(counts):
    # Fenced, custody begun, the guardian never confirms and control never reads the counts
    # zero: nothing else ends the tail. Stopped or still running, the cap is absolute.
    session = PrecustodySession(begun=True, log=None, counts=counts)
    receipt = drive(session)
    assert receipt["stop_tail_ended"] == TAIL_ENDED_CAP == "stop_tail_cap"
    assert receipt["stop_tail_bounded"] is True  # the executor holds for the guardian
    assert receipt["stop_confirmed"] is False and receipt["provider_stop_confirmed"] is False
    assert receipt["status"] != "passed"
    left = session.now - cancelled_at(session)
    assert STOP_TAIL_CAP_SECONDS <= left <= STOP_TAIL_CAP_SECONDS + 60, left
    assert session.actions.count("stop") == 1 and "delete" not in session.actions


def test_a_completed_run_is_never_capped():
    session = PrecustodySession(begun=True, log=None)
    session.proof["output_retained"] = True
    receipt = drive(session)
    assert session.now >= WINDOW
    assert "stop_tail_ended" not in receipt and "stop_tail_bounded" not in receipt


def test_a_run_that_reached_its_window_keeps_its_short_tail():
    session = FencedSession(fenced=False, counts="unknown")
    receipt = drive(session)
    assert WINDOW <= session.now <= WINDOW + live.STOP_CONFIRM_SECONDS + 60
    assert "stop_tail_ended" not in receipt and "stop_tail_bounded" not in receipt


class Timers:
    def __init__(self):
        self.made = []

    def __call__(self, seconds, call, args):
        timer = type("T", (), {})()
        timer.seconds, timer.call, timer.args = seconds, call, args
        timer.started = timer.cancelled = False
        timer.start = lambda: setattr(timer, "started", True)
        timer.cancel = lambda: setattr(timer, "cancelled", True)
        self.made.append(timer)
        return timer


def private(tmp_path):
    directory = tmp_path.resolve() / "receipts"
    directory.mkdir(mode=0o700)
    return directory


def watchdog(tmp_path, max_seconds=4800):
    timers, left = Timers(), []
    hard = HardStop(private(tmp_path), max_seconds, timer=timers, leave=left.append)
    return hard, timers, left


def written(tmp_path):
    return json.loads((tmp_path.resolve() / "receipts" / "salad-live-receipt.json").read_text())


def test_the_watchdog_bounds_the_run_and_the_non_complete_tail(tmp_path):
    hard, timers, _ = watchdog(tmp_path)
    assert [(t.seconds, t.args, t.started) for t in timers.made] == [
        (4800 + RUN_HARD_GRACE_SECONDS, (HARD_STOP_RUN,), True)
    ]
    hard.tail(True)  # a completed run's tail keeps its own bounds
    assert len(timers.made) == 1
    hard.tail(False)
    hard.tail(False)
    assert [(t.seconds, t.args) for t in timers.made[1:]] == [
        (STOP_TAIL_CAP_SECONDS + TAIL_HARD_MARGIN_SECONDS, (HARD_STOP_TAIL,))
    ]
    # It fires before the executor's own bound, which is counted from the same launch.
    assert RUN_HARD_GRACE_SECONDS < SUBPROCESS_GRACE_SECONDS


@pytest.mark.parametrize("cause", [HARD_STOP_TAIL, HARD_STOP_RUN, HARD_STOP_WINDUP])
def test_a_hard_stop_writes_the_receipt_as_it_stands_and_leaves(tmp_path, cause):
    hard, timers, left = watchdog(tmp_path)
    receipt = {
        "schema": SCHEMA,
        "status": "inconclusive",
        "reason": "execution_or_output_unresolved",
        "stop_confirmed": False,
        "provider_stop_confirmed": False,
        "cancel_recorded": True,
    }
    hard.bind(receipt)
    timers.made[0].call(cause) if cause == HARD_STOP_RUN else hard.fire(cause)
    assert left == [2]
    saved = written(tmp_path)
    assert saved["hard_stop"] == cause
    assert saved["stop_tail_bounded"] is True and saved["reason"] == "stop_unresolved"
    assert saved["status"] == "inconclusive" and saved["cancel_recorded"] is True
    assert saved["stop_confirmed"] is False and saved["provider_stop_confirmed"] is False
    # Exactly one writer: the normal path is told not to write, a second fire does nothing.
    assert hard.finish() is False
    hard.fire(cause)
    assert left == [2]
    assert receipt["reason"] == "execution_or_output_unresolved"  # the live one is not changed


def test_a_raising_log_line_never_costs_the_receipt_or_the_exit(tmp_path, monkeypatch):
    """Review A-S1: the wind-up signal can land while the main thread is mid-write to stderr,
    so the hard-stop log line raises (a reentrant write); the receipt is still written and the
    process still leaves with code 2."""

    class Raising:
        def warning(self, *_args, **_kwargs):
            raise RuntimeError("reentrant call inside <_io.BufferedWriter name='<stderr>'>")

    monkeypatch.setattr(live, "_LOG", Raising())
    hard, _, left = watchdog(tmp_path)
    hard.bind({"schema": SCHEMA, "status": "inconclusive", "reason": "journey_incomplete"})
    hard.fire(HARD_STOP_WINDUP)
    assert left == [2]
    saved = written(tmp_path)
    assert saved["hard_stop"] == HARD_STOP_WINDUP and saved["stop_tail_bounded"] is True


def test_a_finished_run_cancels_the_timers_and_a_late_fire_does_nothing(tmp_path):
    hard, timers, left = watchdog(tmp_path)
    hard.bind({"schema": SCHEMA, "status": "inconclusive", "reason": "journey_incomplete"})
    hard.tail(False)
    assert hard.finish() is True
    assert all(timer.cancelled for timer in timers.made)
    hard.fire(HARD_STOP_TAIL)
    assert left == [] and not os.listdir(tmp_path.resolve() / "receipts")


def test_a_final_reason_and_a_pass_are_kept(tmp_path):
    final = {"schema": SCHEMA, "status": "inconclusive", "reason": "container_exited_nonzero"}
    saved = live._hard_stop_receipt(final, HARD_STOP_TAIL)
    assert saved["reason"] == "container_exited_nonzero" and saved["stop_tail_bounded"] is True
    passed = {"schema": SCHEMA, "status": "passed", "reason": "verified_journey"}
    saved = live._hard_stop_receipt(passed, HARD_STOP_RUN)
    assert saved["status"] == "passed" and "stop_tail_bounded" not in saved
    assert saved["hard_stop"] == HARD_STOP_RUN


@pytest.mark.parametrize("receipt", [None, {"status": "passed"}, {"schema": SCHEMA, "x": {1, 2}}])
def test_a_receipt_that_cannot_be_copied_becomes_a_bare_held_one(receipt):
    saved = live._hard_stop_receipt(receipt, "not-a-cause")
    assert saved == {
        "schema": SCHEMA,
        "status": "inconclusive",
        "reason": "stop_unresolved",
        "stop_confirmed": False,
        "provider_stop_confirmed": False,
        "stop_tail_bounded": True,
        "hard_stop": None,
    }


def test_the_drive_tells_the_watchdog_the_receipt_and_the_tail():
    seen = []

    class Monitor:
        def bind(self, receipt):
            seen.append(("bind", receipt["schema"]))

        def tail(self, complete):
            seen.append(("tail", complete))
            raise RuntimeError("a failing monitor never changes the journey")

    session = PrecustodySession()

    def sleep(seconds):
        session.now += seconds

    receipt = live._drive(
        session,
        route_id="exact-route",
        source_revision="a" * 40,
        max_seconds=WINDOW,
        max_polls=690,
        sleep=sleep,
        clock=lambda: session.now,
        monitor=Monitor(),
    )
    assert seen == [("bind", SCHEMA), ("tail", False)]
    assert receipt["stop_tail_ended"] == live.ROUTE_ENDED_FAILED_BEFORE_CUSTODY


WINDS_UP = """
import sys, time
from tessera_control import salad_live_check as live
directory = sys.argv[sys.argv.index("--receipt-directory") + 1]
live._defer_sigterm()
live._ignore_windup()
hard = live.HardStop(directory, 1000)
hard.bind({"schema": "tessera.salad.live-check.v1", "status": "inconclusive",
           "reason": "journey_incomplete", "stop_confirmed": False})
live._on_windup(hard)
print("ready", flush=True)
time.sleep(120)
"""
DEAF = """
import signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
signal.signal(signal.SIGUSR1, signal.SIG_IGN)
print("ready", flush=True)
time.sleep(120)
"""


def ready(child):
    for _ in range(1000):
        if child.stdout_path.exists() and child.stdout_path.read_bytes().strip():
            return
        time.sleep(0.01)
    raise AssertionError("child never became ready")


def test_the_executor_winds_a_child_up_before_it_kills_it(tmp_path, monkeypatch):
    monkeypatch.setattr(salad_live_child, "TERMINATE_GRACE_SECONDS", 0.3)
    assert salad_live_child.WINDUP_SIGNAL == live.WINDUP_SIGNAL == signal.SIGUSR1
    receipts = private(tmp_path)
    runner = LiveCheckRunner((sys.executable, "-c", WINDS_UP), poll_seconds=0.05)
    child = runner.spawn(tmp_path / "c.json", receipts, 600)
    ready(child)
    child.deadline_monotonic = time.monotonic()  # its bound has passed
    began = time.monotonic()
    receipt = runner.wait(child, receipts)
    assert time.monotonic() - began < salad_live_child.WINDUP_GRACE_SECONDS
    assert receipt["hard_stop"] == HARD_STOP_WINDUP and receipt["stop_tail_bounded"] is True
    assert receipt["status"] == "inconclusive" and receipt["reason"] == "stop_unresolved"
    assert not child.alive()


def test_a_child_that_leaves_no_receipt_is_still_killed_and_times_out(tmp_path, monkeypatch):
    monkeypatch.setattr(salad_live_child, "TERMINATE_GRACE_SECONDS", 0.3)
    monkeypatch.setattr(salad_live_child, "WINDUP_GRACE_SECONDS", 0.3)
    receipts = private(tmp_path)
    runner = LiveCheckRunner((sys.executable, "-c", DEAF), poll_seconds=0.05)
    child = runner.spawn(tmp_path / "c.json", receipts, 600)
    ready(child)
    child.deadline_monotonic = time.monotonic()
    with pytest.raises(RouteTimeout):
        runner.wait(child, receipts)
    assert not child.alive()
