"""The live receipt's startup milestones after the start: when the route was first read running
and when the guardian first reported custody work begun. With the pre-start step times they split
a stage's startup; a run that never reached one has no ``startup_timestamps`` key at all.

Fakes only: the local live-check session double (no provider, no network, no credentials)."""

from __future__ import annotations

from test_salad_live_check import LocalSession
from test_salad_live_check_running_cancel import RunningSession

from tessera_control.salad_live_check import PRESTART_STEPS, STARTUP_MARKS


def _drive(session, wall_clock):
    from tessera_control.salad_live_check import _drive as drive

    return drive(
        session,
        route_id="exact-route",
        source_revision="a" * 40,
        max_seconds=10,
        max_polls=2,
        sleep=lambda _: None,
        clock=lambda: 0,
        wall_clock=wall_clock,
    )


def _ticks():
    ticks = iter(f"2030-01-01T00:{n // 60:02d}:{n % 60:02d}Z" for n in range(600))
    return lambda: next(ticks)


def _running(**kwargs):
    from tessera_control.salad_live_check import _drive as drive

    session = RunningSession(retain_after=2)
    session.proof.update(custody_work_begun=True)

    def sleep(seconds):
        session.now += seconds

    return drive(
        session,
        route_id="exact-route",
        source_revision="a" * 40,
        max_seconds=400,
        max_polls=40,
        sleep=sleep,
        clock=lambda: session.now,
        **kwargs,
    )


def test_a_run_that_ran_stamps_each_milestone_once_after_the_start():
    receipt = _running(wall_clock=_ticks())
    assert receipt["status"] == "passed", receipt
    marks = receipt["startup_timestamps"]
    assert set(marks) == set(STARTUP_MARKS)
    start = receipt["prestart_timestamps"]["start"]
    assert start <= marks["running_seen"] and start <= marks["custody_begun"]


def test_a_run_never_read_running_has_no_startup_key():
    # The local double's provider jumps straight to stopped and reports no custody work.
    session = LocalSession()
    session.expects_input = True
    session.record["provider_id"] = "synthetic-group"
    receipt = _drive(session, _ticks())
    assert receipt["status"] == "passed"
    assert "startup_timestamps" not in receipt


def test_a_run_that_never_started_has_no_startup_key():
    session = LocalSession()
    session.fail = "create"
    receipt = _drive(session, _ticks())
    assert "startup_timestamps" not in receipt
    assert set(receipt["prestart_timestamps"]) == set(PRESTART_STEPS)


def test_a_failing_wall_clock_never_changes_the_journey():
    good = _running(wall_clock=_ticks())

    def broken():
        raise OSError("clock")

    bad = _running(wall_clock=broken)
    assert (bad["status"], bad["reason"]) == (good["status"], good["reason"])
    assert "startup_timestamps" not in bad
