"""ADR 0315: start-up failures before any custody call are retryable whatever order the stops
landed in.

1. A runtime ``failed / custody / identity_timeout`` exit before custody work is
   ``infra_salad_exit_before_custody`` even when control's lease fence (``control_cancel``)
   reached the guardian first and its events read named no machine or could not be made.
2. A ``deadline`` stop of a placed machine that never made a custody call is a provisioning
   overrun when the guardian's status word (in the receipt) says so, even if its route-limit
   record lacks the word. (The guardian itself uses the configured first-call deadline
   unchanged; the v0.148.0 clamp to the run limit was withdrawn.)

Fakes only: the provider's ``observe`` over a stub row."""

from __future__ import annotations

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_campaign_salad_settlement import CLEAN
from test_salad_moved_runtime_exit import observe, status_line, tail

from tessera_control.campaign_infra_retry import (
    INFRA_SALAD_EXIT_BEFORE_CUSTODY,
    INFRA_SALAD_PROVISIONING_OVERRUN,
    INFRA_SALAD_REALLOCATED,
    INFRA_SALAD_STARTUP_NO_WORK,
    deadline_stop_before_first_call,
)
from tessera_control.campaign_provider_salad import _identity_timeout_before_custody
from tessera_control.salad_guardian import RECONCILE_PROVIDER

IDENTITY = tail(status_line("custody", detail="identity_timeout"))
NOT_BEGUN = {
    "status": "inconclusive",
    "reason": "journey_incomplete",
    "stop_confirmed": True,
    "custody_work_begun": False,
    "outputs": [],
}
READ_NO_MACHINE = {"outcome": "read", "events": ["instance_exited"], "exit_codes": [1],
                   "machines": 0}  # fmt: skip
UNAVAILABLE = {"outcome": "unavailable", "events": [], "exit_codes": [], "machines": 0}
# Tonight's 4a shape: the fence first, the guardian's container-log read holds the status line.
FENCED = dict(CLEAN, reason="control_cancel", stop_cause="control_cancel", container_log=IDENTITY)


def startup(observation):
    return (observation.outcome, observation.failure_class) == (
        "failed_transient",
        INFRA_SALAD_EXIT_BEFORE_CUSTODY,
    )


# -- 1. identity_timeout before custody --------------------------------------------------------


@pytest.mark.parametrize(
    "final",
    [
        FENCED,
        dict(FENCED, start_events=READ_NO_MACHINE),
        dict(FENCED, start_events=UNAVAILABLE),
        dict(FENCED, start_events=dict(READ_NO_MACHINE, machines=1, exit_codes=[1, 143])),
        dict(FENCED, reason="container_exited_nonzero", stop_cause="container_exited_nonzero"),
        dict(FENCED, reason="allocation_changed", stop_cause="allocation_changed"),
        dict(FENCED, status="reconciled"),
    ],
    ids=[
        "no_events",
        "zero_machines",
        "events_unavailable",
        "one_machine",
        "exit_first",
        "restart_first",
        "reconciled",
    ],  # fmt: skip
)
def test_identity_timeout_before_custody_is_a_startup_failure_in_any_stop_order(final):
    observation = observe(final, NOT_BEGUN)
    assert startup(observation), observation
    assert "signal=identity_timeout" in observation.detail


@pytest.mark.parametrize(
    ("final", "receipt"),
    [
        (FENCED, dict(NOT_BEGUN, custody_work_begun=None)),  # custody unknown
        (FENCED, dict(NOT_BEGUN, custody_work_begun=True)),
        (FENCED, dict(NOT_BEGUN, outputs=[{"name": "x"}])),
        (FENCED, dict(NOT_BEGUN, output_bytes=5)),
        (dict(FENCED, status="stopping"), NOT_BEGUN),  # frame not closed
        (dict(FENCED, reason="cost_cap", stop_cause="cost_cap"), NOT_BEGUN),
        (dict(FENCED, workload_exit_code=1), NOT_BEGUN),
        (dict(FENCED, output_retained=True), NOT_BEGUN),
        (dict(FENCED, retained_before_move=True), NOT_BEGUN),
        (dict(FENCED, container_log=tail(status_line("custody"))), NOT_BEGUN),  # no detail
        (
            dict(FENCED, container_log=tail(status_line("custody", detail="identity_refused"))),
            NOT_BEGUN,
        ),  # fmt: skip
        (
            dict(
                FENCED,
                container_log=tail(
                    status_line("custody", detail="identity_timeout"), status_line("entry")
                ),
            ),
            NOT_BEGUN,
        ),  # fmt: skip
        (dict(FENCED, start_events=dict(READ_NO_MACHINE, exit_codes=[2])), NOT_BEGUN),
        (dict(FENCED, start_events={"outcome": "read"}), NOT_BEGUN),  # malformed
    ],
)
def test_identity_rule_fails_closed(final, receipt):
    assert _identity_timeout_before_custody(final, receipt) is None


def test_two_machines_stay_a_provider_move():
    moved = dict(
        FENCED,
        reason="allocation_changed",
        stop_cause="allocation_changed",
        allocation_uncertain=True,
        start_events=dict(READ_NO_MACHINE, machines=2),
    )
    assert _identity_timeout_before_custody(moved, NOT_BEGUN) is None
    assert observe(moved, NOT_BEGUN).failure_class == INFRA_SALAD_REALLOCATED


@pytest.mark.parametrize(
    "events", [None, UNAVAILABLE, READ_NO_MACHINE], ids=["none", "unread", "0"]
)
@pytest.mark.parametrize(
    "moved",
    [
        dict(reason="allocation_changed", stop_cause="allocation_changed"),
        dict(status="reconciled", reason=RECONCILE_PROVIDER),
    ],
    ids=["allocation_changed", "provider_reconciled"],
)
def test_a_guardian_move_record_is_never_taken_by_the_identity_rule(request, moved, events):
    # The guardian's own move record outranks the identity line even when the events read that
    # would count machines is missing, unanswered or names none.
    moved_id, events_id = request.node.callspec.id.split("-")
    final = dict(FENCED, allocation_uncertain=True, **moved)
    if events is not None:
        final["start_events"] = events
    assert _identity_timeout_before_custody(final, NOT_BEGUN) is None
    observation = observe(final, NOT_BEGUN)
    assert "signal=identity_timeout" not in (observation.detail or "")
    # The rules before ADR 0315 decide, as in v0.147.1: a provider-reconciled close whose events
    # read shows the exit is a provider move, ADR 0300 keeps an exit on no machine, and without
    # an events read no exit rule applies. The not-passed class then names the guardian's first
    # stop cause: a provider reconcile changes how the run closed, not the recorded cause.
    unexplained = {
        "allocation_changed": "salad_allocation_changed",
        "provider_reconciled": "salad_control_cancelled",
    }[moved_id]
    expected = {
        ("provider_reconciled", "0"): INFRA_SALAD_REALLOCATED,
        ("allocation_changed", "0"): INFRA_SALAD_EXIT_BEFORE_CUSTODY,
    }.get((moved_id, events_id), unexplained)
    assert observation.failure_class == expected


# The runtime's identity-fetch timings (diagnostic only) ride along in the detail.
TIMED_LINE = status_line(
    "custody", detail="identity_timeout", identity_tries=23, identity_seconds=240,
    identity_last="conn_refused", imds="ok",
)  # fmt: skip


def test_the_identity_timings_are_appended_to_the_detail_not_used_to_classify():
    final = dict(FENCED, container_log=tail(TIMED_LINE))
    observation = observe(final, NOT_BEGUN)
    assert startup(observation)
    assert observation.detail.endswith(
        "; diagnostic only: runtime identity fetch tries=23 seconds=240 last=conn_refused imds=ok"
    )
    plain = observe(FENCED, NOT_BEGUN)
    assert (plain.outcome, plain.failure_class) == (observation.outcome, observation.failure_class)
    assert "diagnostic only" not in plain.detail


def test_the_guardian_lead_sits_next_to_the_runtime_timings():
    final = dict(
        FENCED,
        container_log=tail(TIMED_LINE),
        workload_connections={"first_bound_after_running_seconds": 7},
    )
    detail = _identity_timeout_before_custody(final, NOT_BEGUN)
    assert detail.endswith(
        "; diagnostic only: runtime identity fetch tries=23 seconds=240 last=conn_refused imds=ok; "
        "guardian first bound call 7 s after running"
    )
    assert len(detail) <= 500


def test_the_adr_0300_exit_rule_appends_the_timings_too():
    final = dict(
        FENCED, allocation_uncertain=True, reason="allocation_changed",
        stop_cause="allocation_changed", start_events=READ_NO_MACHINE,
        container_log=tail(TIMED_LINE),
    )  # fmt: skip
    assert _identity_timeout_before_custody(final, NOT_BEGUN) is None  # the move record wins
    observation = observe(final, NOT_BEGUN)
    assert observation.failure_class == INFRA_SALAD_EXIT_BEFORE_CUSTODY
    assert "signal=identity_timeout" not in observation.detail
    assert observation.detail.endswith(
        "runtime identity fetch tries=23 seconds=240 last=conn_refused imds=ok"
    )


@pytest.mark.parametrize(
    "extra",
    [
        {"identity_tries": 23, "identity_seconds": 240, "identity_last": "conn_refused"},
        {"identity_tries": 99999},  # out of range: dropped, nothing appended
    ],
)
def test_timings_alone_never_make_a_line_identity_evidence(extra):
    # Without ``detail`` ``identity_timeout`` the identity rule stays off whatever the timings.
    final = dict(FENCED, container_log=tail(status_line("custody", **extra)))
    assert _identity_timeout_before_custody(final, NOT_BEGUN) is None


# -- 2. a deadline stop with no custody call ever --------------------------------------------


CUT = {"running_seconds": 1200, "limit": "running_cap"}
STALLED = dict(CLEAN, stop_cause="deadline", route_deadline=CUT)  # 4b: the word missing


@pytest.mark.parametrize(
    "final",
    [
        STALLED,
        dict(STALLED, route_deadline=dict(CUT, limit="route_deadline")),
        dict(STALLED, start_events=UNAVAILABLE),
    ],
)
def test_a_deadline_stop_with_no_custody_call_is_a_provisioning_overrun(final):
    assert deadline_stop_before_first_call(final, NOT_BEGUN)
    observation = observe(final, NOT_BEGUN)
    assert (observation.outcome, observation.failure_class) == (
        "failed_transient",
        INFRA_SALAD_PROVISIONING_OVERRUN,
    )
    assert "no custody call ever made" in observation.detail


def test_an_answered_events_read_with_no_exit_keeps_the_startup_pool_class():
    # ADR 0303 precedence: ``guardian_nothing_after_claim`` holds, so the startup-pool class
    # (not the provisioning overrun of ``retry.infra_retries``) decides as before.
    empty = {"outcome": "empty", "events": [], "exit_codes": [], "machines": 0}
    observation = observe(dict(STALLED, start_events=empty), NOT_BEGUN)
    assert (observation.outcome, observation.failure_class) == (
        "failed_transient",
        INFRA_SALAD_STARTUP_NO_WORK,
    )


@pytest.mark.parametrize(
    ("final", "receipt"),
    [
        (STALLED, dict(NOT_BEGUN, custody_work_begun=None)),
        (STALLED, dict(NOT_BEGUN, exit_code=1)),
        (STALLED, dict(NOT_BEGUN, guardian_container_exit={"exit_codes": [1]})),
        (dict(STALLED, route_deadline=dict(CUT, custody_work_begun=True)), NOT_BEGUN),
        (dict(STALLED, stop_cause="control_cancel"), NOT_BEGUN),
        (dict(STALLED, route_deadline=None), NOT_BEGUN),  # no instance seen
        (dict(STALLED, container_log=IDENTITY), NOT_BEGUN),
        (dict(STALLED, workload_exit_code=3), NOT_BEGUN),
        (dict(STALLED, start_events=dict(READ_NO_MACHINE, machines=1)), NOT_BEGUN),
        (dict(STALLED, start_events={"outcome": "read"}), NOT_BEGUN),
    ],
)
def test_the_deadline_rule_fails_closed(final, receipt):
    assert not deadline_stop_before_first_call(final, receipt)
