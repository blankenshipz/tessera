"""Platform cancel causes and pre-start liveness cancels in the stopped-no-output retry.

* A driver cancel caused by a control refusal (``control_refused``) or a guardian refusal
  (``guardian_refusal``) no longer refuses by itself: the attempt is retried only when every
  other gate holds, in particular a recorded first stop cause that is a provider move or a
  safety-plane cause. Without such a cause it stays ``salad_not_passed``.
* A route that failed before start because the guardian did not answer ends with the stop cause
  ``control_cancel`` (the driver's own cancel). That is admitted only when the driver's cancel
  class is a liveness bound of ours, this driver recorded the cancel, the receipt names a
  settle/input pre-start failure and control's own latest route record carries no ``start``
  effect and no reallocation. Anything else, or anything unknown, refuses.
* A container that exited non-zero is never admitted.

Fakes only: the Salad campaign world (no provider, no network, no credentials)."""

from __future__ import annotations

import json

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset, salad_stage  # noqa: F401
from test_salad_begun_provider_unavailable import status_line, tail
from test_salad_runtime_settle_classify import CLEAN_STOPPED

from tessera_control.campaign_infra_retry import INFRA_SALAD_STOPPED_NO_OUTPUT
from tessera_control.campaign_salad_stop_retry import (
    PRESTART_LIVENESS_CANCEL_CAUSES,
    RETRYABLE_CANCEL_CAUSES,
    stopped_no_output_refusal,
)

DETAIL = "salad:live receipt not passed: execution_or_output_unresolved"
FINAL = dict(CLEAN_STOPPED, reason="exact_terminal_and_sealed")
MOVED = dict(
    status="inconclusive",
    reason="execution_or_output_unresolved",
    stop_confirmed=False,
    guardian_stop_cause="allocation_changed",
    custody_work_begun=None,
    outputs=[],
)
# A route whose input delivery failed before start because the guardian's exchange timed out:
# the driver cancelled it (guardian stop cause ``control_cancel``) and recorded that cancel.
PRESTART_TIMEOUT = dict(
    status="failed",
    reason="execution_or_output_unresolved",
    stop_confirmed=True,
    guardian_stop_cause="control_cancel",
    outputs=[],
    create_rejection=None,
    prestart_failure={"class": "input_delivery_unconfirmed", "exception": "ServiceUnavailable"},
    cancel_cause={"class": "guardian_unavailable", "exception": "PrestartStepError"},
    cancel_recorded_by_driver=True,
)


def _world(tmp_path):
    retry = {"max_attempts": 1, "infra_retries": 1, "retry_salad_stopped_no_output": True}
    return SaladWorld(tmp_path, stages=lambda env: [salad_stage(env, retry=retry)])


def _attempts(world):
    return world.env.query("SELECT * FROM campaign_stage_attempts ORDER BY attempt")


def _route_effects(world, *actions, **extra):
    state = world.route_state()
    state["effects"] = [
        {"id": f"e{i}", "action": action, "requested_at": "2026-01-01T00:00:00Z", "epoch": 1}
        for i, action in enumerate(actions)
    ]
    state["reallocated"] = False
    state.update(extra)
    state["revision"] += 1
    world._append("remote_execution.state", state, state["revision"])


@pytest.fixture(scope="module")
def ran(tmp_path_factory):
    """A not-passed attempt of a route that ran (create and start claimed): each test rewrites
    its records (the receipt and the final) before reading the refusal."""
    world = _world(tmp_path_factory.mktemp("ran"))
    world.to_route_started()
    world.run_to_outcome(passed=False, outputs=False, guardian_final=FINAL, receipt_extra=MOVED)
    world.tick_until(lambda: len(_attempts(world)) >= 2)
    attempt = dict(_attempts(world)[0])
    _route_effects(world, "create", "start")
    return world, attempt


@pytest.fixture(scope="module")
def prestart(tmp_path_factory):
    """Executor double for a route that failed before start: only the create was claimed, the
    group was confirmed stopped, and the receipt says the guardian's exchange timed out."""
    world = _world(tmp_path_factory.mktemp("prestart"))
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
            live_receipt=dict(PRESTART_TIMEOUT, schema="tessera.salad.live-check.v1"),
            guardian_final=FINAL,
        ),
    )
    attempt = dict(_attempts(world)[0], salad_verdict="failed")
    assert attempt["grant_id"] is not None
    return world, attempt


def _refusal(world, attempt, receipt, final=FINAL):
    with world.env.store.runner_connection() as connection:
        connection.execute(
            "UPDATE campaign_salad_attempts SET live_receipt_json=?, guardian_final_json=? "
            "WHERE attempt_id=?",
            (json.dumps(receipt), json.dumps(final), attempt["id"]),
        )
        return stopped_no_output_refusal(connection, attempt, DETAIL)


def test_the_sets():
    assert {"control_refused", "guardian_refusal"} <= RETRYABLE_CANCEL_CAUSES
    assert PRESTART_LIVENESS_CANCEL_CAUSES == {
        "guardian_unavailable",
        "silence_bound",
        "control_stall",
        "observe_timeout",
    }
    for kind in ("execution_complete", "deadline", "budget", "control_cancel_requested"):
        assert kind not in RETRYABLE_CANCEL_CAUSES
    assert "prestart" not in RETRYABLE_CANCEL_CAUSES


# -- control_refused / guardian_refusal -------------------------------------------------------


def test_a_platform_refusal_is_admitted_with_a_provider_or_safety_stop_cause(ran):
    world, attempt = ran
    for kind in ("control_refused", "guardian_refusal"):
        for cause in ("allocation_changed", "guardian_restart", "heartbeat_silence"):
            receipt = dict(MOVED, guardian_stop_cause=cause, cancel_cause={"class": kind})
            assert _refusal(world, attempt, receipt) is None, (kind, cause)
            # The guardian's first cause recorded on control's final decides the same way.
            receipt = {k: v for k, v in receipt.items() if k != "guardian_stop_cause"}
            assert _refusal(world, attempt, receipt, dict(FINAL, stop_cause=cause)) is None


def test_a_platform_refusal_without_such_a_stop_cause_is_refused(ran):
    world, attempt = ran
    for kind in ("control_refused", "guardian_refusal"):
        for cause in ("control_cancel", "deadline", "total_cap", "workload_failed:custody"):
            receipt = dict(MOVED, guardian_stop_cause=cause, cancel_cause={"class": kind})
            assert _refusal(world, attempt, receipt) == "stop_cause_not_retryable", (kind, cause)
        receipt = dict(MOVED, guardian_stop_cause=None, cancel_cause={"class": kind})
        assert _refusal(world, attempt, receipt) == "stop_cause_unrecorded"


def test_a_platform_refusal_still_meets_the_final_and_output_gates(ran):
    world, attempt = ran
    receipt = dict(MOVED, cancel_cause={"class": "control_refused"})
    assert _refusal(world, attempt, receipt, dict(FINAL, orphan=True)) == "guardian_final_not_clean"
    unsealed = dict(FINAL, status="unknown")
    assert _refusal(world, attempt, receipt, unsealed) == "guardian_stop_not_confirmed"
    kept = dict(receipt, output_sha256="a" * 64)
    assert _refusal(world, attempt, kept) == "output_retained"


def test_a_platform_refusal_end_to_end_spends_one_infra_retry(tmp_path):
    world = _world(tmp_path)
    world.to_route_started()
    receipt = dict(MOVED, cancel_cause={"class": "guardian_refusal"})
    world.run_to_outcome(passed=False, outputs=False, guardian_final=FINAL, receipt_extra=receipt)
    world.tick_until(lambda: len(_attempts(world)) >= 2)
    first = _attempts(world)[0]
    assert (first["status"], first["failure_class"]) == (
        "failed_transient",
        INFRA_SALAD_STOPPED_NO_OUTPUT,
    )


# -- a route that never started (pre-start guardian timeout) -----------------------------------


def test_a_prestart_guardian_timeout_that_never_started_is_admitted(prestart):
    world, attempt = prestart
    assert _refusal(world, attempt, PRESTART_TIMEOUT) is None
    # The guardian's own recorded first cause on the final decides the same way.
    final = dict(FINAL, stop_cause="control_cancel")
    receipt = {k: v for k, v in PRESTART_TIMEOUT.items() if k != "guardian_stop_cause"}
    assert _refusal(world, attempt, receipt, final) is None
    for kind in sorted(PRESTART_LIVENESS_CANCEL_CAUSES):
        receipt = dict(PRESTART_TIMEOUT, cancel_cause={"class": kind})
        assert _refusal(world, attempt, receipt) is None, kind
    for step in ("group_unsettled", "ticket_mint_failed"):
        receipt = dict(PRESTART_TIMEOUT, prestart_failure={"class": step, "exception": "X"})
        assert _refusal(world, attempt, receipt) is None, step


def test_a_started_route_is_refused(ran):
    world, attempt = ran
    # The route claimed its start (and its record carries the start effect).
    assert _refusal(world, attempt, PRESTART_TIMEOUT) == "route_start_unproven"
    # The start claim alone refuses, whatever the latest route record says.
    _route_effects(world, "create")
    try:
        assert _refusal(world, attempt, PRESTART_TIMEOUT) == "route_start_unproven"
    finally:
        _route_effects(world, "create", "start")


def test_a_start_effect_reallocation_or_unreadable_record_is_refused(prestart):
    world, attempt = prestart
    try:
        _route_effects(world, "create", "start")
        assert _refusal(world, attempt, PRESTART_TIMEOUT) == "route_start_unproven"
        _route_effects(world, "create", reallocated=True)
        assert _refusal(world, attempt, PRESTART_TIMEOUT) == "route_start_unproven"
    finally:
        _route_effects(world, "create")
    assert _refusal(world, attempt, PRESTART_TIMEOUT) is None
    with world.env.store.runner_connection() as connection:
        for campaign_id in ("nope", None):
            assert (
                stopped_no_output_refusal(
                    connection, dict(attempt, campaign_id=campaign_id), DETAIL
                )
                == "route_start_unproven"
            )


CONTROL_CANCEL_REFUSED = [
    # Not a liveness bound of ours: a refusal, the step itself, completion, the deadline.
    {"cancel_cause": {"class": "control_refused"}},
    {"cancel_cause": {"class": "guardian_refusal"}},
    {"cancel_cause": {"class": "prestart"}},
    {"cancel_cause": {"class": "deadline"}},
    {"cancel_cause": {"class": "control_cancel_requested"}},
    {"cancel_cause": None},
    # Not this driver's own recorded cancel (an operator or a campaign stopped it).
    {"cancel_recorded_by_driver": False},
    {"cancel_recorded_by_driver": None},
    # Not a settle or input step: the create or the start dispatch, or nothing named.
    {"prestart_failure": {"class": "start_failed", "exception": "ServiceUnavailable"}},
    {"prestart_failure": {"class": "create_failed", "exception": "ServiceUnavailable"}},
    {"prestart_failure": {"class": "wall_bound_exceeded", "exception": "TimeoutError"}},
    {"prestart_failure": None},
    {"create_rejection": {"reason": "provider_rejected_request"}},
]


def test_any_other_control_cancel_is_refused(prestart):
    world, attempt = prestart
    for change in CONTROL_CANCEL_REFUSED:
        receipt = dict(PRESTART_TIMEOUT, **change)
        assert _refusal(world, attempt, receipt) in {
            "stop_cause_not_retryable",
            "cancel_cause_not_retryable",
        }, change


# -- a container that exited non-zero stays the workload's failure -----------------------------


def test_a_container_exit_is_never_admitted(ran, prestart):
    world, attempt = ran
    final = dict(FINAL, container_log=tail(status_line("custody", exit_code=1)))
    for kind in ("control_refused", "guardian_refusal", "guardian_unavailable"):
        receipt = dict(MOVED, cancel_cause={"class": kind}, route_ended="container_exited_nonzero")
        assert _refusal(world, attempt, receipt) == "container_exited_nonzero"
        receipt = dict(MOVED, cancel_cause={"class": kind}, reason="container_exited_nonzero")
        assert _refusal(world, attempt, receipt) is not None
        # The guardian's recorded container log (custody failure, exit 1) keeps its own class.
        receipt = dict(MOVED, cancel_cause={"class": kind})
        assert _refusal(world, attempt, receipt, final) == "guardian_final_names_other_class"
    world, attempt = prestart
    assert _refusal(world, attempt, PRESTART_TIMEOUT, final) == "guardian_final_names_other_class"
    exited = dict(PRESTART_TIMEOUT, route_ended="container_exited_nonzero")
    assert _refusal(world, attempt, exited) == "container_exited_nonzero"
