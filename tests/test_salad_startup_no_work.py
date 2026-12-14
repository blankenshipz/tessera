"""ADR 0303: one label for an early exit whichever event lands first (``control_cancel`` on one
machine), a budget stop before any custody work is a slow start, and an attempt whose guardian
record shows nothing ran after the claim never ends in a permanent class.

Fakes only: the provider's ``observe`` over a stub row (guardian final and live receipt)."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from campaign_runner_harness import dump
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_precustody_reallocation_retry import KILLED, OK
from test_salad_exit_before_custody import EARLY, ONE_MACHINE, early
from test_salad_moved_runtime_exit import NOT_BEGUN, observe, status_line, tail
from test_startup_retry import _created, _drive, _ended, _world

from tessera_control import campaign_first_step_requeue as first_step
from tessera_control import campaign_salad
from tessera_control import campaign_startup_retry as startup
from tessera_control.campaign_infra_retry import (
    INFRA_SALAD_EXIT_BEFORE_CUSTODY,
    INFRA_SALAD_PROVISIONING_OVERRUN,
    INFRA_SALAD_STARTUP_NO_WORK,
    STARTUP_BACKOFF_CLASSES,
    STARTUP_POOL_CLASSES,
    cost_cap_before_first_call,
    guardian_nothing_after_claim,
    infra_attempts,
    is_infra_class,
    reallocation_attempts,
)
from tessera_control.campaign_models import FAILURE_CLASSES
from tessera_control.campaign_report import _RETRY_ENDED
from tessera_control.campaign_runner import CampaignRunner
from tessera_control.salad_exit_watch import FAILURE_CLASS

# -- M2: control's fence first --------------------------------------------------------------

FENCED_FIRST = dict(EARLY, reason="control_cancel", allocation_uncertain=False)


@pytest.mark.parametrize(
    "final",
    [
        FENCED_FIRST,
        dict(FENCED_FIRST, stop_cause="control_cancel"),
        dict(FENCED_FIRST, status="reconciled"),
        dict(FENCED_FIRST, start_events=dict(ONE_MACHINE, exit_codes=[1, 143])),
    ],
)
def test_control_cancel_first_on_one_machine_gets_the_same_label(final):
    observation = observe(final, NOT_BEGUN)
    assert early(observation), observation
    assert "guardian stop control_cancel" in observation.detail


@pytest.mark.parametrize(
    "final",
    [
        dict(FENCED_FIRST, start_events=dict(ONE_MACHINE, machines=0)),  # zero: not "one"
        dict(FENCED_FIRST, start_events=dict(ONE_MACHINE, machines=2)),  # a real move
        dict(FENCED_FIRST, start_events=dict(ONE_MACHINE, exit_codes=[2])),
        dict(FENCED_FIRST, start_events=dict(ONE_MACHINE, outcome="unavailable")),
        dict(FENCED_FIRST, status="stopping"),
        dict(FENCED_FIRST, retained_before_move=True),
        dict(FENCED_FIRST, container_log=tail(status_line("entry", exit_code=1))),
    ],
)
def test_control_cancel_fail_closed_neighbours_keep_todays_class(final):
    assert not early(observe(final, NOT_BEGUN))


@pytest.mark.parametrize(
    "receipt",
    [dict(NOT_BEGUN, custody_work_begun=True), dict(NOT_BEGUN, custody_work_begun=None), None],
)
def test_control_cancel_with_custody_begun_or_unknown_stays_the_permanent_exit(receipt):
    observation = observe(FENCED_FIRST, receipt)
    assert (observation.outcome, observation.failure_class) == ("failed_permanent", FAILURE_CLASS)


# -- M9: a budget stop before any custody work ------------------------------------------------

CLOSED = dict(
    status="stopped",
    orphan=False,
    allocation_uncertain=False,
    escalation_pending=False,
    budget_fenced=True,
    rate_unknown=False,
    published_hourly_rate_usd="0.2",
    estimated_exposure_cents="7.07",
    actual_billed_cost_cents=None,
    observed_at="2026-12-13T00:00:00Z",
)
# The guardian's post-stop events read, answered and showing no exit (ADR 0303 needs it).
NO_EXIT_EVENTS = dict(outcome="read", events=["instance_started"], exit_codes=[], machines=1)
COST_CAP = dict(CLOSED, reason="cost_cap", stop_cause="cost_cap", start_events=NO_EXIT_EVENTS)


@pytest.mark.parametrize(
    "final", [COST_CAP, dict(COST_CAP, stop_cause=None), dict(COST_CAP, status="reconciled")]
)
def test_a_cost_cap_stop_with_nothing_run_is_a_provisioning_overrun(final):
    observation = observe(final, NOT_BEGUN)
    assert (observation.outcome, observation.failure_class) == (
        "failed_transient",
        INFRA_SALAD_PROVISIONING_OVERRUN,
    )
    assert "cost_cap" in observation.detail
    assert cost_cap_before_first_call(final, NOT_BEGUN)


@pytest.mark.parametrize(
    "receipt",
    [
        dict(NOT_BEGUN, custody_work_begun=True),
        dict(NOT_BEGUN, custody_work_begun=None),
        dict(NOT_BEGUN, outputs=[{"name": "x", "bytes": 1, "sha256": "0" * 64}]),
        dict(NOT_BEGUN, output_bytes=12),
        dict(NOT_BEGUN, guardian_container_exit={"exit_code": 1}),
        dict(NOT_BEGUN, workload_exit_code=3),
        None,
    ],
)
def test_a_cost_cap_stop_with_work_or_unknown_stays_permanent(receipt):
    observation = observe(COST_CAP, receipt)
    assert observation.outcome == "failed_permanent", observation
    assert observation.failure_class == "salad_not_passed"
    assert not cost_cap_before_first_call(COST_CAP, receipt)


@pytest.mark.parametrize(
    "final",
    [
        dict(COST_CAP, status="stopping"),
        dict(COST_CAP, workload_exit_code=1),
        dict(COST_CAP, output_retained=True),
        dict(COST_CAP, retained_before_move=True),
        dict(COST_CAP, start_failure={"machines": 1}),
        dict(COST_CAP, start_events={"outcome": "read"}),  # malformed: fail closed
    ],
)
def test_a_cost_cap_stop_with_contradicting_guardian_records_is_not_reclassed(final):
    assert not cost_cap_before_first_call(final, NOT_BEGUN)
    assert observe(final, NOT_BEGUN).failure_class != INFRA_SALAD_PROVISIONING_OVERRUN


def test_settlement_reads_records_not_the_class_so_it_is_unchanged():
    # The accrued-estimate settlement reads the guardian's own records, never the class: a
    # budget stop carries none of them, so it settles exactly as before.
    for final in (COST_CAP, NOTHING_RAN):
        assert not campaign_salad._never_allocated({"guardian_final_json": json.dumps(final)})


# -- M3 part 1: nothing ran after the claim is never permanent --------------------------------

NOTHING_RAN = dict(
    CLOSED, reason="control_cancel", budget_fenced=False, start_events=NO_EXIT_EVENTS
)


@pytest.mark.parametrize(
    "final",
    [
        NOTHING_RAN,
        dict(NOTHING_RAN, stop_cause="control_cancel"),
        dict(NOTHING_RAN, reason="total_cap"),
        dict(NOTHING_RAN, status="reconciled"),
        dict(NOTHING_RAN, start_events=dict(NO_EXIT_EVENTS, outcome="empty", events=[])),
        dict(
            NOTHING_RAN,
            reason="deadline",
            route_deadline={"running_seconds": 900, "limit": "route_deadline"},
        ),
    ],
)
def test_nothing_ran_after_the_claim_falls_into_the_startup_pool(final):
    observation = observe(final, NOT_BEGUN)
    assert (observation.outcome, observation.failure_class) == (
        "failed_transient",
        INFRA_SALAD_STARTUP_NO_WORK,
    ), observation
    assert guardian_nothing_after_claim(final, NOT_BEGUN)


@pytest.mark.parametrize(
    "receipt",
    [
        dict(NOT_BEGUN, custody_work_begun=True),
        dict(NOT_BEGUN, custody_work_begun=None),
        {k: v for k, v in NOT_BEGUN.items() if k != "custody_work_begun"},
        dict(NOT_BEGUN, outputs=[{"name": "x", "bytes": 1, "sha256": "0" * 64}]),
        dict(NOT_BEGUN, guardian_container_exit={"exit_code": 1}),
        None,
    ],
)
def test_work_output_exit_or_unknown_receipt_keeps_todays_permanent_class(receipt):
    assert observe(NOTHING_RAN, receipt).failure_class == "salad_not_passed"


@pytest.mark.parametrize(
    "final",
    [
        dict(NOTHING_RAN, status="stopping"),
        dict(NOTHING_RAN, reason="workload_failed:custody"),
        dict(NOTHING_RAN, workload_exit_code=0),
        dict(NOTHING_RAN, output_retained=True),
        dict(NOTHING_RAN, container_log=tail(status_line("custody"))),
        dict(NOTHING_RAN, start_events={"outcome": "read"}),
        dict(
            NOTHING_RAN,
            start_events=dict(
                outcome="read", events=["instance_exited"], exit_codes=[], machines=1
            ),
        ),
    ],
)
def test_contradicting_guardian_records_keep_todays_class(final):
    assert not guardian_nothing_after_claim(final, NOT_BEGUN)
    assert observe(final, NOT_BEGUN).failure_class != INFRA_SALAD_STARTUP_NO_WORK


def test_a_recorded_exit_still_wins_over_the_startup_net():
    # An exit 2 is the stage's own; the net never reaches it.
    final = dict(NOTHING_RAN, start_events=dict(ONE_MACHINE, exit_codes=[2]))
    assert observe(final, NOT_BEGUN).failure_class == FAILURE_CLASS


def test_the_class_spends_the_startup_pool_with_backoff_and_no_infra_retry():
    assert INFRA_SALAD_STARTUP_NO_WORK in FAILURE_CLASSES
    assert INFRA_SALAD_STARTUP_NO_WORK in _RETRY_ENDED
    assert is_infra_class(INFRA_SALAD_STARTUP_NO_WORK)
    assert INFRA_SALAD_STARTUP_NO_WORK in STARTUP_POOL_CLASSES
    assert STARTUP_BACKOFF_CLASSES == {INFRA_SALAD_EXIT_BEFORE_CUSTODY, INFRA_SALAD_STARTUP_NO_WORK}
    rows = [{"id": "a1", "failure_class": INFRA_SALAD_STARTUP_NO_WORK}]
    assert infra_attempts(rows) == 0
    assert reallocation_attempts(rows) == 1
    assert startup.startup_used(rows, set()) == 1
    # ADR 0308 reads the same set: when an operator turns the first-step requeue on, a spent
    # pool of this class may be requeued instead of failing the stage.
    assert first_step.eligible_class(INFRA_SALAD_STARTUP_NO_WORK)


# -- review follow-ups: an unknown events read fails closed -----------------------------------


@pytest.mark.parametrize(
    "events",
    [
        None,  # no record: the post-stop read failed or has not landed
        dict(NO_EXIT_EVENTS, outcome="unavailable", events=[], machines=0),
        dict(NO_EXIT_EVENTS, outcome="log_quota_exhausted", events=[], machines=0),
    ],
)
def test_a_missing_or_unread_events_record_keeps_todays_permanent_class(events):
    # An exit (say 2) may have happened before the events were read, with no exit key in the
    # receipt: without an answered read nothing is positively known, so nothing is reclassed.
    for base, permanent in ((NOTHING_RAN, "salad_not_passed"), (COST_CAP, "salad_not_passed")):
        final = {k: v for k, v in base.items() if k != "start_events"}
        if events is not None:
            final["start_events"] = events
        assert not guardian_nothing_after_claim(final, NOT_BEGUN)
        assert not cost_cap_before_first_call(final, NOT_BEGUN)
        observation = observe(final, NOT_BEGUN)
        assert (observation.outcome, observation.failure_class) == (
            "failed_permanent",
            permanent,
        ), observation


@pytest.mark.parametrize(
    ("running_seconds", "detail"),
    [(30, "route deadline came after 30s"), (900, "budget stop (cost_cap)")],
)
def test_a_cost_cap_stop_with_a_route_deadline_record_is_a_provisioning_overrun(
    running_seconds, detail
):
    # A narrow route record (ADR 0206) decides first and keeps its accrued-estimate settlement;
    # a wide one leaves the budget stop to the ADR 0303 rule. Either way the class is the
    # provisioning overrun within ``retry.infra_retries``, never the startup pool.
    record = {
        "limit": "route_deadline",
        "running_seconds": running_seconds,
        "custody_work_begun": False,
    }
    observation = observe(dict(COST_CAP, route_deadline=record), NOT_BEGUN)
    assert (observation.outcome, observation.failure_class) == (
        "failed_transient",
        INFRA_SALAD_PROVISIONING_OVERRUN,
    ), observation
    assert detail in observation.detail


# -- review follow-ups: the runner waits the startup backoff and ends ``_exhausted`` ----------


@pytest.fixture
def no_work(monkeypatch):
    """Classify the first N killed attempts as a closed attempt with nothing run."""
    state = {"left": 99}
    original = CampaignRunner._infra_failure

    def classify(self, ctx, key, spec_stage, attempt, exit_code, status, failure_class, *a, **kw):
        if exit_code == KILLED and state["left"] > 0:
            state["left"] -= 1
            klass = INFRA_SALAD_STARTUP_NO_WORK
            return "failed_transient", klass, f"{klass}: nothing ran after the claim"
        return original(
            self, ctx, key, spec_stage, attempt, exit_code, status, failure_class, *a, **kw
        )

    monkeypatch.setattr(CampaignRunner, "_infra_failure", classify)
    return state


def test_the_runner_waits_the_startup_backoff_and_keeps_the_infra_retries(tmp_path, no_work):
    no_work["left"] = 2
    world, cid = _world(tmp_path, retry={"infra_retries": 0})
    world.scenarios = [(KILLED, OK)] * 2 + [(0, OK)]
    _drive(world, cid)
    assert world.status(cid) == "succeeded", dump(world, cid)
    attempts = world.attempts(cid)
    assert [a["failure_class"] for a in attempts] == [INFRA_SALAD_STARTUP_NO_WORK] * 2 + [None]
    assert infra_attempts(attempts) == 0
    created, recorded = _created(world, cid), _ended(world, cid)
    for n, seconds in enumerate((60, 180)):
        # Measured from the failure's recorded end: never an immediate retry.
        assert created[n + 1] - recorded[attempts[n]["id"]] >= timedelta(seconds=seconds)


def test_a_spent_startup_pool_fails_the_stage_as_exhausted(tmp_path, no_work):
    world, cid = _world(tmp_path, retry={"infra_retries": 2})  # pool: 2 reallocation retries
    world.scenarios = [(KILLED, OK)] * 6
    _drive(world, cid)
    attempts = world.attempts(cid)
    assert len(attempts) == 3, dump(world, cid)  # 1 + the pool of 2, never further
    assert infra_attempts(attempts) == 0
    stop = world.row("SELECT stop_reason FROM campaigns WHERE id=?", cid)["stop_reason"]
    assert stop == f"stage_failed:s1:{INFRA_SALAD_STARTUP_NO_WORK}_exhausted"
