"""ADR 0241: the lease starts when the executor admits the route.

Fakes only (real stores and runner on synthetic state through ``SaladWorld``; a fake control
port with a simulated clock for the executor). No network, no live Salad.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: F401
from test_campaign_salad_executor import OPERATION, item
from test_salad_executor_concurrent_routes import (
    ConcurrentControl,
    GatedRunner,
    actions,
    executor_for,
)
from test_salad_runtime_window_capacity import (
    NEED,
    _age_lease,
    _first,
)

from tessera_control.campaign_autoreconcile import MAX_AUTO_REQUEUES, NOT_STARTED
from tessera_control.campaign_salad_commands import DEFERRED_EVENT
from tessera_control.campaign_salad_lease_lapse import (
    EXECUTOR_DEFERRED_PREFIX,
    PRE_ROUTE_WAIT_TOLERANCE_SECONDS,
    REQUEUE_EVENT,
    window_shortfall,
)
from tessera_control.store import Conflict, NotFound, StoreError, canonical_digest
from tessera_control.workers import WorkerRegistryStore

NOW = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
ROUTE_SECONDS = 13 * 60


class LedgerControl(ConcurrentControl):
    """A fake control with a simulated clock: a lease is issued when asked for, a packaged
    attempt moves straight to ``route_started`` (reviews take no time), and every launch records
    the lease's age and what control's own window rule would say."""

    def __init__(self, count, *, limit=4):
        super().__init__(limit=limit)
        self.clock = 0.0
        self.pending = {f"grant_{i}" for i in range(1, count + 1)}
        self.items = [
            item(
                "awaiting_lease",
                attempt_id=f"att_{i}",
                grant_id=f"grant_{i}",
                admitted_attempt_id=f"adm_{i}",
                route_id=None,
                operation_id=None,
            )
            for i in range(1, count + 1)
        ]
        self.issued = {}
        self.deferrals = []
        self.deferral_details = []
        self.launches = []

    def now(self):
        return NOW + timedelta(seconds=self.clock)

    def work(self):
        for entry in self.items:
            if entry["phase"] == "leased":
                entry.update(
                    phase="route_started",
                    route_id="route_" + entry["attempt_id"][4:],
                    operation_id=OPERATION,
                )
        return list(self.items)

    def acquire_lease(self, grant_id, key):
        lease = super().acquire_lease(grant_id, key)
        lease_id = "lease_" + grant_id[6:]
        self.issued[lease_id] = self.now()
        return dict(lease, id=lease_id)

    def operation(self, operation_id):
        return None

    def lease_bounds(self, lease_id):
        issued = self.issued[lease_id]
        return issued, issued + timedelta(hours=3)

    def record_deferral(self, attempt_id, reason, detail=None):
        self.deferrals.append((attempt_id, reason))
        self.deferral_details.append(detail)

    def mark_executing(self, attempt_id):
        lease_id = "lease_" + attempt_id[4:]
        issued, hard = self.lease_bounds(lease_id)
        self.launches.append(
            (
                attempt_id,
                (self.now() - issued).total_seconds(),
                window_shortfall(issued, hard, self.now(), NEED),
            )
        )
        super().mark_executing(attempt_id)


def _executor(tmp_path, control, runner, routes):
    executor = executor_for(tmp_path, control, runner, routes=routes)
    executor.wall_clock = control.now
    return executor


def _leases(control):
    return [c for c in control.calls if c[0] == "acquire"]


# -- (a) the executor's own slot ledger ---------------------------------------------------------


def test_width_two_leases_two_of_four_and_reports_the_rest_deferred(tmp_path):
    control = LedgerControl(4)
    executor = _executor(tmp_path, control, GatedRunner(), 2)
    log = executor.run_once()
    assert [c[1] for c in _leases(control)] == ["grant_1", "grant_2"]
    for attempt in ("att_3", "att_4"):
        assert ("route_deferred", "executor_route_limit") in actions(log, attempt)
        assert ("packaged", OPERATION) not in actions(log, attempt)
    assert control.deferrals == [
        ("att_3", "executor_route_limit"),
        ("att_4", "executor_route_limit"),
    ]
    # Not a failure, and not reported again on the next pass.
    assert not control.rejections and not any(a == "error" for a, _ in actions(log))
    executor.run_once()
    assert len(control.deferrals) == 2 and len(_leases(control)) == 2


def test_a_lone_route_is_always_admitted_and_the_serial_executor_is_unchanged(tmp_path):
    control = LedgerControl(1, limit=1)
    executor = _executor(tmp_path, control, GatedRunner(), None)
    executor.run_once()
    assert len(_leases(control)) == 1 and control.deferrals == []


def test_the_guardian_frame_limit_defers_a_lease(tmp_path):
    control = LedgerControl(3, limit=1)
    executor = _executor(tmp_path, control, GatedRunner(), 3)
    executor._guardian_limit_seen = 1
    executor._guardian_sampled_at = control.now()
    log = executor.run_once()
    assert len(_leases(control)) == 1
    assert ("route_deferred", "guardian_frame_limit:open=1,limit=1") in actions(log, "att_2")
    assert control.deferrals[0] == ("att_2", "guardian_frame_limit")
    assert control.deferral_details[0] == {"open": 1, "limit": 1}


def test_a_stale_guardian_reading_does_not_defer_a_lease(tmp_path):
    control = LedgerControl(2, limit=1)
    executor = _executor(tmp_path, control, GatedRunner(), 3)
    executor._guardian_limit_seen = 1
    executor._guardian_sampled_at = control.now() - timedelta(seconds=61)
    executor.run_once()
    assert len(_leases(control)) == 2 and control.deferrals == []


def test_a_failed_or_missing_deferral_report_never_fails_the_pass(tmp_path):
    control = LedgerControl(2)

    def broken(attempt_id, reason, detail=None):
        raise NotFound("older control")

    control.record_deferral = broken
    executor = _executor(tmp_path, control, GatedRunner(), 1)
    log = executor.run_once()
    assert len(_leases(control)) == 1
    assert ("deferral_report_failed", "NotFound") in actions(log, "att_2")
    # An adapter without the command at all.
    control2 = LedgerControl(2)
    control2.record_deferral = None
    executor = _executor(tmp_path / "b", control2, GatedRunner(), 1)
    executor.run_once()
    assert len(_leases(control2)) == 1


# -- (d) 13-minute routes behind a width-two executor -------------------------------------------


def test_thirteen_minute_routes_never_age_a_lease_past_the_tolerance(tmp_path):
    control = LedgerControl(4)
    runner = GatedRunner()
    executor = _executor(tmp_path, control, runner, 2)
    executor.run_once()  # leases 1 and 2, defers 3 and 4
    executor.run_once()  # launches 1 and 2
    runner.wait_started("route_1")
    runner.wait_started("route_2")
    control.clock += ROUTE_SECONDS
    runner.finish(executor, "route_1")
    runner.finish(executor, "route_2")
    executor.run_once()  # harvests, then admits 3 and 4 with fresh leases
    executor.run_once()  # launches 3 and 4
    runner.wait_started("route_3")
    runner.wait_started("route_4")
    control.clock += ROUTE_SECONDS
    runner.finish(executor, "route_3")
    runner.finish(executor, "route_4")
    executor.run_once()
    assert [a for a, _, _ in control.launches] == ["att_1", "att_2", "att_3", "att_4"]
    for attempt, age, shortfall in control.launches:
        assert age <= PRE_ROUTE_WAIT_TOLERANCE_SECONDS, attempt
        assert shortfall is None, attempt
    assert control.items == []


# -- (e) a restart that delays admission --------------------------------------------------------


def test_a_delayed_executor_admits_with_a_fresh_lease(tmp_path):
    control = LedgerControl(2)
    control.clock = 12 * 60  # the executor was down: the attempts waited, unleased
    runner = GatedRunner()
    executor = _executor(tmp_path, control, runner, 2)
    executor.run_once()
    executor.run_once()
    runner.wait_started("route_1")
    runner.wait_started("route_2")
    assert [(a, s) for a, _, s in control.launches] == [("att_1", None), ("att_2", None)]
    assert all(age == 0 for _, age, _ in control.launches)
    runner.finish(executor, "route_1")
    runner.finish(executor, "route_2")
    executor.run_once()


def test_a_world_attempt_that_waited_unleased_is_not_requeued_once_admitted(tmp_path):
    world = SaladWorld(tmp_path)
    world.start()
    world.tick_until(lambda: world.row("SELECT 1 FROM campaign_salad_stages") is not None)
    world.tick_until(
        lambda: (
            world.row("SELECT source_id FROM campaign_salad_stages WHERE source_id IS NOT NULL")
            is not None
        )
    )
    world.assess_source()
    world.tick_until_phase("awaiting_lease")
    world.tick(5)  # still unleased: nothing for control to requeue
    assert not world.events(REQUEUE_EVENT)
    world.lease_and_package()
    world.tick_until_phase("awaiting_review")
    world.resolve_decisions()
    world.tick_until_phase("route_started")
    world.tick(5)
    assert not world.events(REQUEUE_EVENT)
    assert _first(world)["status"] not in {"failed_transient", "failed_permanent"}


# -- (b) the control command --------------------------------------------------------------------


def _to_phase(world, phase):
    world.to_awaiting_review()
    if phase != "awaiting_review":
        world.resolve_decisions()
        world.tick_until_phase(phase)


def _defer(world, reason, *, key=None, worker=None, attempt=None, detail=None):
    payload = {"reason": reason} if detail is None else {"reason": reason, "detail": detail}
    return world.env.store.record_salad_deferral(
        worker or world.worker,
        attempt or world.salad()["attempt_id"],
        key or world.key("defer-" + reason),
        payload,
    )


def test_the_deferral_command_sets_the_prefixed_reason_and_one_event(tmp_path):
    world = SaladWorld(tmp_path)
    _to_phase(world, "awaiting_review")
    before = world.salad()["revision"]
    assert _defer(world, "executor_route_limit")[0] == 200
    row = world.salad()
    assert row["waiting_reason"] == EXECUTOR_DEFERRED_PREFIX + "executor_route_limit"
    assert row["revision"] == before + 1
    events = world.events(DEFERRED_EVENT)
    assert len(events) == 1
    assert {"attempt_id", "stage_key", "attempt", "phase", "reason", "detail"} <= set(events[0])
    assert events[0]["reason"] == "executor_route_limit" and events[0]["phase"] == "awaiting_review"
    # An idempotent replay and a repeat under a new key change nothing.
    _defer(world, "executor_route_limit")
    _defer(world, "executor_route_limit", key=world.key("again"))
    assert world.salad()["revision"] == before + 1 and len(world.events(DEFERRED_EVENT)) == 1
    # A new reason replaces it; going back to the first records no second event for it.
    _defer(world, "guardian_frame_limit")
    _defer(world, "executor_route_limit", key=world.key("back"))
    assert world.salad()["waiting_reason"] == EXECUTOR_DEFERRED_PREFIX + "executor_route_limit"
    assert len(world.events(DEFERRED_EVENT)) == 2


def test_the_deferral_command_refuses_other_workers_late_phases_and_open_text(tmp_path):
    world = SaladWorld(tmp_path)
    _to_phase(world, "route_started")
    attempt = world.salad()["attempt_id"]
    from test_execution import _worker

    other = _worker(world.env.state, world.env.owner, world.env.project["id"], "other-worker")
    with pytest.raises(NotFound):
        _defer(world, "executor_route_limit", worker=other)
    for bad in ("", "Has Upper", "x" * 41, "a:b", "a b", "../x", "lease_window_short:900s"):
        with pytest.raises(StoreError):
            _defer(world, bad, key=world.key("bad" + bad))
    too_many = {f"k{chr(97 + i)}": i for i in range(7)}
    for bad_detail in (too_many, {"Bad": 1}, {"k": "x" * 41}, {"k": 1.5}, {"k": [1]}):
        with pytest.raises(StoreError):
            _defer(world, "lease_window_short", detail=bad_detail, key=world.key(str(bad_detail)))
    # route_started still allowed
    assert _defer(world, "lease_window_short", detail={"short_seconds": 900})[0] == 200
    world.env.store.mark_salad_executing(world.worker, attempt, world.key("executing"))
    with pytest.raises(Conflict):
        _defer(world, "executor_route_limit", key=world.key("late"))
    assert world.salad()["waiting_reason"] == EXECUTOR_DEFERRED_PREFIX + "lease_window_short"


def test_a_deferral_never_overwrites_an_executor_refusal(tmp_path):
    world = SaladWorld(tmp_path)
    _to_phase(world, "awaiting_review")
    attempt = world.salad()["attempt_id"]
    world.env.store.record_salad_refusal(
        world.worker, attempt, world.key("refuse"), {"code": "step_breaker_open", "step": "renew"}
    )
    refused = world.salad()["waiting_reason"]
    _defer(world, "executor_route_limit")
    assert world.salad()["waiting_reason"] == refused


# -- (c) the capacity report on the heartbeat ---------------------------------------------------

CAPACITY = dict(
    max_concurrent_paid_routes=2,
    in_flight=1,
    leased_pending=1,
    guardian_open_frames=1,
    guardian_max_open_frames=2,
    guardian_sampled_at="2026-11-28T12:00:00Z",
    lease_at_admission=True,
)


def _heartbeat(world, payload, key):
    return WorkerRegistryStore(world.env.state).heartbeat(
        world.worker, key, canonical_digest(payload), payload
    )


def test_a_capacity_report_lands_in_the_heartbeat_event(tmp_path):
    world = SaladWorld(tmp_path)
    assert _heartbeat(world, {"salad_route_capacity": CAPACITY}, "hb-1")[0] == 200
    assert _heartbeat(world, {}, "hb-2")[0] == 200
    events = world.events("worker.heartbeat")
    assert events[-2]["salad_route_capacity"] == CAPACITY
    assert "salad_route_capacity" not in events[-1]


@pytest.mark.parametrize(
    "bad",
    [
        dict(CAPACITY, max_concurrent_paid_routes=0),
        dict(CAPACITY, max_concurrent_paid_routes=65),
        dict(CAPACITY, in_flight=-1),
        dict(CAPACITY, in_flight=65),
        dict(CAPACITY, leased_pending=65),
        dict(CAPACITY, in_flight=True),
        dict(CAPACITY, lease_at_admission="yes"),
        dict(CAPACITY, extra=1),
        dict(CAPACITY, guardian_sampled_at=None),
        dict(CAPACITY, guardian_sampled_at="yesterday"),
        dict(CAPACITY, guardian_sampled_at="2026-13-28T12:00:00Z"),
        dict(CAPACITY, guardian_open_frames=None, guardian_max_open_frames=None),
        {k: v for k, v in CAPACITY.items() if k != "lease_at_admission"},
    ],
)
def test_an_invalid_capacity_report_is_refused(tmp_path, bad):
    world = SaladWorld(tmp_path)
    with pytest.raises(StoreError):
        _heartbeat(world, {"salad_route_capacity": bad}, "hb-bad")


def test_the_executor_sends_its_capacity_with_the_heartbeat(tmp_path):
    control = LedgerControl(3)
    seen = []
    control.set_route_capacity = seen.append
    executor = _executor(tmp_path, control, GatedRunner(), 2)
    executor.run_once()
    executor.run_once()
    assert seen and seen[0]["max_concurrent_paid_routes"] == 2
    assert seen[0]["lease_at_admission"] is True
    assert seen[0]["guardian_open_frames"] is None
    assert any(c["leased_pending"] == 2 and c["in_flight"] == 0 for c in seen)
    assert seen[-1]["in_flight"] == 1 and seen[-1]["leased_pending"] == 1


# -- (f) lapses in a row stay not_started -------------------------------------------------------


def test_three_lapses_in_a_row_stay_not_started_and_quote_the_deferral(tmp_path):
    from salad_campaign_fixture import salad_stage

    world = SaladWorld(
        tmp_path,
        stages=lambda env: [salad_stage(env, attempts=MAX_AUTO_REQUEUES + 3)],
        max_task_cents=1000,
    )
    reasons = []
    for number in range(1, MAX_AUTO_REQUEUES + 2):
        if number == 1:
            world.to_awaiting_review()
        else:
            world.tick_until(lambda n=number: world.attempt()["attempt"] == n, limit=120)
            world.tick_until(lambda: world.salad() is not None and world.phase() is not None)
            world.tick_until_phase("awaiting_lease", limit=120)
            world.lease_and_package()
            world.tick_until(
                lambda: (
                    world.phase()
                    in {"awaiting_review", "reviewed", "capability_ready", "route_proposed"}
                ),
                limit=120,
            )
        if world.phase() == "awaiting_review":
            world.resolve_decisions()
        world.tick_until_phase("route_proposed", limit=120)
        if number == 1:
            _defer(world, "executor_route_limit")
        _age_lease(world, remaining_vs_window=-100)
        current = world.attempt()["id"]
        world.tick_until(
            lambda c=current: (
                world.row("SELECT status FROM campaign_stage_attempts WHERE id=?", c)["status"]
                in {"failed_transient", "failed_permanent"}
            ),
            limit=120,
        )
        reasons.append(
            world.row("SELECT * FROM campaign_stage_attempts WHERE id=?", current)["failure_class"]
        )
    assert reasons == [NOT_STARTED] * (MAX_AUTO_REQUEUES + 1)
    assert "t1_salad_unclaimed" not in reasons
    events = world.events(REQUEUE_EVENT)
    assert len(events) == MAX_AUTO_REQUEUES + 1
    assert events[0]["deferral_reason"] == "executor_route_limit"
    assert all("deferral_reason" in event for event in events)
    stage = world.row(
        "SELECT status FROM campaign_stages WHERE campaign_id=? AND stage_key='g1'",
        world.campaign_id,
    )
    assert stage["status"] not in {"failed", "skipped"}
