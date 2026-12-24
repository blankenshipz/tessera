"""P2-C: giving up on an unreadable price is a retryable outage, never a budget stop.

The driver names its own cancel class for ``rate_unreadable`` (ADR 0298: a transient price read;
the guardian fenced nothing), and control retries such an attempt (in a stage that opted in) only
once its own records prove that nothing was started. Fakes only: no provider, no network."""

from __future__ import annotations

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_salad_live_check import drive_clocked
from test_salad_prestart_read_retry import RefusedReady
from test_stop_retry_platform_cancel_causes import (  # noqa: F401
    FINAL,
    MOVED,
    PRESTART_TIMEOUT,
    _attempts,
    _refusal,
    _route_effects,
    _world,
    prestart,
    ran,
)

from tessera_control.campaign_infra_retry import INFRA_SALAD_STOPPED_NO_OUTPUT
from tessera_control.campaign_models import SALAD_NOT_PASSED_CLASSES
from tessera_control.campaign_salad_stop_retry import (
    CONTROL_FENCE_CANCEL_CAUSES,
    RETRYABLE_CANCEL_CAUSES,
)
from tessera_control.salad_live_check import CANCEL_CAUSE_CLASSES, RUNNING_CANCEL_PREFIX

GIVEUP = dict(
    PRESTART_TIMEOUT,
    prestart_failure={"class": "start_failed", "exception": "GuardianRefused"},
    cancel_cause={
        "class": "rate_unreadable",
        "exception": "PrestartStepError",
        "guardian_refusal": "rate_unreadable",
    },
)


# -- the driver --------------------------------------------------------------------------------


def test_the_driver_names_an_unreadable_price_and_starts_nothing():
    session = RefusedReady(99, reason="rate_unreadable")
    receipt = drive_clocked(session)
    assert receipt["status"] != "passed"
    assert "create" in session.actions and "start" not in session.actions
    assert receipt["cancel_cause"]["class"] == "rate_unreadable" in CANCEL_CAUSE_CLASSES
    assert receipt["cancel_cause"]["guardian_refusal"] == "rate_unreadable"
    assert receipt["prestart_failure"]["class"] == "start_failed"
    assert session.cancelled
    assert not str(receipt["reason"]).startswith(RUNNING_CANCEL_PREFIX)


@pytest.mark.parametrize("code", ["rate_unknown", "budget_exceeded"])
def test_a_budget_refusal_keeps_the_budget_class(code):
    session = RefusedReady(99, reason=code)
    receipt = drive_clocked(session)
    assert receipt["cancel_cause"]["class"] == "budget"
    assert session.start_attempts == 1 and "start" not in session.actions


# -- control -----------------------------------------------------------------------------------


def test_the_decision_is_explicit():
    assert "rate_unreadable" in RETRYABLE_CANCEL_CAUSES
    assert "budget" not in RETRYABLE_CANCEL_CAUSES
    # The rule that needs no opt-in is about control's own fence only.
    assert "rate_unreadable" not in CONTROL_FENCE_CANCEL_CAUSES


def test_a_give_up_after_a_sent_create_is_retryable(prestart):  # noqa: F811
    world, attempt = prestart
    assert _refusal(world, attempt, GIVEUP) is None
    for step in ("group_unsettled", "ticket_mint_failed", "input_delivery_unconfirmed"):
        receipt = dict(GIVEUP, prestart_failure={"class": step, "exception": "GuardianRefused"})
        assert _refusal(world, attempt, receipt) is None, step


@pytest.mark.parametrize(
    "change",
    [
        {"cancel_cause": {"class": "budget", "guardian_refusal": "budget_exceeded"}},
        {"cancel_cause": {"class": "budget", "guardian_refusal": "rate_unknown"}},
        {"cancel_cause": {"class": "guardian_unavailable"}},  # start_failed needs the price class
        {"cancel_recorded_by_driver": False},
        {"create_rejection": {"reason": "provider_rejected_request"}},
        {"prestart_failure": {"class": "create_failed", "exception": "GuardianRefused"}},
        {"prestart_failure": None},
    ],
)
def test_a_budget_stop_or_an_unproven_receipt_is_refused(prestart, change):  # noqa: F811
    world, attempt = prestart
    assert _refusal(world, attempt, dict(GIVEUP, **change)) == "stop_cause_not_retryable"


def test_a_start_effect_or_claim_refuses(prestart, ran):  # noqa: F811
    world, attempt = prestart
    try:
        _route_effects(world, "create", "start")
        assert _refusal(world, attempt, GIVEUP) == "route_start_unproven"
    finally:
        _route_effects(world, "create")
    world, attempt = ran  # this route claimed its start
    assert _refusal(world, attempt, GIVEUP) == "route_start_unproven"


def test_a_moved_run_admits_the_price_class_but_not_the_budget(ran):  # noqa: F811
    world, attempt = ran
    assert _refusal(world, attempt, dict(MOVED, cancel_cause={"class": "rate_unreadable"})) is None
    receipt = dict(MOVED, cancel_cause={"class": "budget"})
    assert _refusal(world, attempt, receipt) == "cancel_cause_not_retryable"


def _finish(world, receipt):
    """The executor's report of a route whose create was sent and whose start never was."""
    world.to_route_started()
    row = world.salad()
    world.env.store.mark_salad_executing(world.worker, row["attempt_id"], world.key("executing"))
    world.claim("create")
    _route_effects(world, "create")
    world.terminate_route()
    world.observe_exit()
    world.env.store.record_salad_outcome(
        world.worker,
        row["attempt_id"],
        world.key("outcome"),
        dict(
            route_id=row["route_id"],
            live_receipt=dict(receipt, schema="tessera.salad.live-check.v1"),
            guardian_final=FINAL,
        ),
    )
    world.tick_until(lambda: _attempts(world)[0]["failure_class"] is not None)
    return _attempts(world)[0]


def test_an_opted_in_stage_retries_the_give_up_as_infrastructure(tmp_path):
    world = _world(tmp_path)
    first = _finish(world, GIVEUP)
    assert (first["status"], first["failure_class"]) == (
        "failed_transient",
        INFRA_SALAD_STOPPED_NO_OUTPUT,
    )
    world.tick_until(lambda: len(_attempts(world)) >= 2)


def test_the_same_stage_does_not_retry_a_budget_stop(tmp_path):
    world = _world(tmp_path)
    budget = dict(GIVEUP, cancel_cause={"class": "budget", "guardian_refusal": "budget_exceeded"})
    first = _finish(world, budget)
    assert (
        first["status"] == "failed_permanent" and first["failure_class"] in SALAD_NOT_PASSED_CLASSES
    )
    world.tick(3)
    assert len(_attempts(world)) == 1
