"""B3 (liveness): the executor never resends an old guardian reading as if it were current.

Fakes only, in the patterns of test_lease_at_executor_admission.py.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_campaign_salad_executor import item
from test_lease_at_executor_admission import NOW, LedgerControl, _executor, _leases
from test_salad_executor_concurrent_routes import ConcurrentControl, GatedRunner
from test_salad_guardian import case  # noqa: F401

from tessera_control.campaign_salad_executor import GUARDIAN_SAMPLE_MAX_AGE_SECONDS
from tessera_control.salad_guardian import SaladGuardian
from tessera_control.salad_safety_service import liveness_bounds


class GuardianControl(LedgerControl):
    def __init__(self, count, capacity):
        super().__init__(count)
        self.capacity = capacity
        self.reports = []
        self.set_route_capacity = lambda report: self.reports.append(dict(report))

    def guardian_capacity(self, route_id):
        return self.capacity

    def mark_executing(self, attempt_id):  # no lease was taken by this fake's own ledger
        ConcurrentControl.mark_executing(self, attempt_id)


def _stamp(clock_seconds):
    return (NOW + timedelta(seconds=clock_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_a_stale_full_reading_is_never_resent_and_a_fresh_item_is_leased(tmp_path):
    control = GuardianControl(0, capacity=(1, 1))
    control.items = [item("route_started", attempt_id="att_1", route_id="route_1")]
    executor = _executor(tmp_path, control, GatedRunner(), 2)
    executor.run_once()  # the launch check reads the guardian: full, so the route is deferred
    assert executor._guardian_seen == (1, 1)
    executor._send_heartbeat()
    assert control.reports[-1]["guardian_open_frames"] == 1
    assert control.reports[-1]["guardian_sampled_at"] == _stamp(0)

    control.items = []  # the attempt was requeued: no route is listed or in flight any more
    control.clock = 30
    executor._send_heartbeat()
    assert control.reports[-1]["guardian_sampled_at"] == _stamp(0)  # honest age, not "now"

    control.clock = GUARDIAN_SAMPLE_MAX_AGE_SECONDS + 1
    executor._send_heartbeat()
    last = control.reports[-1]
    assert last["guardian_open_frames"] is None
    assert last["guardian_max_open_frames"] is None
    assert last["guardian_sampled_at"] is None

    # A fresh item is leased: the stale full reading does not gate anything.
    control.items = [
        item(
            "awaiting_lease",
            attempt_id="att_9",
            grant_id="grant_9",
            admitted_attempt_id="adm_9",
            route_id=None,
            operation_id=None,
        )
    ]
    control.pending = {"grant_9"}
    executor.run_once()
    assert [c[1] for c in _leases(control)] == ["grant_9"]


def test_an_in_flight_route_gives_a_fresh_sample_with_room(tmp_path):
    control = GuardianControl(0, capacity=(0, 2))
    control.items = [item("route_started", attempt_id="att_1", route_id="route_1")]
    runner = GatedRunner()
    executor = _executor(tmp_path, control, runner, 2)
    executor.run_once()  # launches route_1
    runner.wait_started("route_1")
    control.capacity = (1, 2)
    control.clock = 500
    executor._send_heartbeat()
    last = control.reports[-1]
    assert (last["guardian_open_frames"], last["guardian_max_open_frames"]) == (1, 2)
    assert last["guardian_sampled_at"] == _stamp(500)
    runner.finish(executor, "route_1")
    executor.run_once()


def test_a_fresh_limit_never_keeps_an_old_open_frame_count_alive(tmp_path):
    control = GuardianControl(0, capacity=None)
    executor = _executor(tmp_path, control, GatedRunner(), 2)
    executor._guardian_seen, executor._guardian_sampled_at = (2, 2), control.now()
    control.clock = GUARDIAN_SAMPLE_MAX_AGE_SECONDS + 1
    executor._guardian_limit_seen, executor._guardian_limit_at = 2, control.now()
    assert executor._fresh_guardian() == (None, 2)
    report = executor.capacity_report()
    # The limit alone is no figure control can use: neither is reported, so no sample time is.
    assert report["guardian_open_frames"] is None
    assert report["guardian_max_open_frames"] is None
    assert report["guardian_sampled_at"] is None


# -- P2-G: a frame resumed under more frames is judged at the slower pace --------------------------


def _bounds(assignment, frames):
    """The assignment as the safety service writes it for ``frames`` open billable frames."""
    silence, missed_poll = liveness_bounds(frames, None, None)
    return replace(assignment, heartbeat_seconds=silence, poll_seconds=missed_poll / 2)


def _stored(guardian):
    return json.loads(guardian.db.execute("SELECT assignment FROM assignments").fetchone()[0])


@pytest.fixture
def restart(case):  # noqa: F811
    """``restart(before, after)``: a frame armed under ``before`` frames, then a guardian restart
    five seconds later that resumes it and re-arms it under ``after`` frames."""
    first, assignment, custody, clock, _, stops, kw, tmp = case
    first.close()
    opened = []

    def run(before, after, *, resume=True, stop_only=False):
        operation = assignment.binding.operation
        old = _bounds(replace(assignment, deadline=100_000), before)
        path = tmp / "resumed.db"
        guardian = SaladGuardian(path, **kw)
        guardian.arm(old)
        guardian.close()
        clock[0] += 5
        guardian = SaladGuardian(
            path, resume_operations=frozenset({operation} if resume else ()), **kw
        )
        opened.append(guardian)
        assert guardian.resumed == ({operation} if resume else frozenset())
        new = _bounds(old, after)
        guardian.arm(new, stop_only=stop_only)
        return guardian, operation, old, new, clock, stops

    yield run
    for guardian in opened:
        guardian.close()


@pytest.mark.parametrize("before,after", [(1, 4), (2, 6)])
def test_a_frame_resumed_under_more_frames_survives_the_slower_pace(restart, before, after):
    guardian, operation, old, new, clock, stops = restart(before, after)
    assert new.poll_seconds > old.poll_seconds and new.heartbeat_seconds > old.heartbeat_seconds
    stored = _stored(guardian)
    assert stored["heartbeat_seconds"] == new.heartbeat_seconds
    assert stored["poll_seconds"] == new.poll_seconds
    # Only the liveness bounds moved: the deadline, the running cap and the binding are as armed.
    assert stored == {
        **json.loads(old.serialized()),
        "heartbeat_seconds": new.heartbeat_seconds,
        "poll_seconds": new.poll_seconds,
    }

    armed_at = clock[0] - 5  # no clock was moved by the resume or the re-arm
    clock[0] = armed_at + old.poll_seconds + new.poll_seconds  # past the old missed-poll bound
    guardian.heartbeat(operation)
    guardian.tick(operation)
    assert guardian.status(operation)["status"] == "armed" and stops == []

    # The new bound still holds: a poll later than it stops the frame.
    clock[0] += 2 * new.poll_seconds + 1
    guardian.heartbeat(operation)
    assert guardian.tick(operation)["reason"] == "missed_poll"
    assert len(stops) == 1


@pytest.mark.parametrize("before,after", [(4, 1), (6, 2), (4, 4)])
def test_a_resumed_frame_never_gets_shorter_bounds(restart, before, after):
    guardian, _, old, _, _, _ = restart(before, after)
    assert _stored(guardian) == json.loads(old.serialized())


def test_a_stop_only_or_unresumed_frame_keeps_its_bounds(restart):
    guardian, operation, old, new, _, _ = restart(1, 4, stop_only=True)
    assert _stored(guardian) == json.loads(old.serialized())
    guardian.arm(new)  # already stopping: nothing changes it either
    assert _stored(guardian) == json.loads(old.serialized())
    assert guardian.status(operation)["reason"] == "stop_only_recovery"


def test_a_frame_that_was_not_resumed_keeps_its_bounds(restart):
    guardian, operation, old, _, _, _ = restart(1, 4, resume=False)
    assert _stored(guardian) == json.loads(old.serialized())
    assert guardian.status(operation)["reason"] == "guardian_restart"


def test_an_outage_past_the_old_bound_is_not_resumed(case):  # noqa: F811
    """The restart is judged by the bounds the frame was armed under, not by the new ones."""
    first, assignment, _, clock, _, _, kw, tmp = case
    first.close()
    old = _bounds(replace(assignment, deadline=100_000), 1)
    guardian = SaladGuardian(tmp / "resumed.db", **kw)
    guardian.arm(old)
    guardian.close()
    clock[0] += old.heartbeat_seconds
    operation = assignment.binding.operation
    guardian = SaladGuardian(tmp / "resumed.db", resume_operations=frozenset({operation}), **kw)
    try:
        assert guardian.resumed == frozenset()
        guardian.arm(_bounds(old, 4))
        assert _stored(guardian) == json.loads(old.serialized())
    finally:
        guardian.close()
