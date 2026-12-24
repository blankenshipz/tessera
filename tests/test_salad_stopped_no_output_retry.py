"""A not-passed Salad run the provider confirmed stopped, that kept nothing and whose stop was not
the stage's own, is retried as infrastructure (``infra_salad_stopped_no_output``) only in a stage
that opted in with ``retry.retry_salad_stopped_no_output``; otherwise it stays
``salad_not_passed`` and fails the stage exactly as before. Any unmet condition keeps today's
permanent failure, and the failed attempt settles exactly as it did.

Fakes only: the Salad campaign world (no provider, no network, no credentials)."""

from __future__ import annotations

import json

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset, salad_stage  # noqa: F401
from test_salad_runtime_settle_classify import CLEAN_STOPPED

from tessera_control.campaign_infra_retry import (
    INFRA_SALAD_STOPPED_NO_OUTPUT,
    PLACEMENT_RETRY_CLASSES,
    infra_attempts,
    is_infra_class,
)
from tessera_control.campaign_models import FAILURE_CLASSES, SALAD_NOT_PASSED_CLASSES, RetryPolicy
from tessera_control.campaign_salad_stop_retry import (
    RETRYABLE_REASONS,
    not_passed_reason,
    stopped_no_output_refusal,
)

UNRESOLVED = dict(
    status="inconclusive",
    reason="custody_stop_or_reconnect_unresolved",
    stop_confirmed=False,
    # The guardian's first stop cause was a provider move, and the run could not say whether
    # custody work had begun (so neither the pre-custody nor the interruption rule applies).
    guardian_stop_cause="allocation_changed",
    custody_work_begun=None,
    outputs=[],  # a run that did not pass names no output (the fixture's default names one)
)
FINAL = dict(CLEAN_STOPPED, reason="exact_terminal_and_sealed")


def _world(tmp_path, *, opt_in=True, infra=1):
    retry = {"max_attempts": 1, "infra_retries": infra}
    if opt_in:
        retry["retry_salad_stopped_no_output"] = True
    return SaladWorld(tmp_path, stages=lambda env: [salad_stage(env, retry=retry)])


def _run(world, *, receipt=UNRESOLVED, final=FINAL, outputs=False):
    world.to_route_started()
    world.run_to_outcome(passed=False, outputs=outputs, guardian_final=final, receipt_extra=receipt)


def _attempts(world):
    return world.env.query("SELECT * FROM campaign_stage_attempts ORDER BY attempt")


# -- the spec field -------------------------------------------------------------------------


def test_the_field_is_off_by_default_and_absent_from_the_digest():
    assert RetryPolicy().retry_salad_stopped_no_output is False
    assert "retry_salad_stopped_no_output" not in RetryPolicy().model_dump()
    on = RetryPolicy(retry_salad_stopped_no_output=True)
    assert on.model_dump()["retry_salad_stopped_no_output"] is True
    # It adds no attempts: the worst case the approver sees is unchanged.
    assert on.worst_case_attempts == RetryPolicy().worst_case_attempts
    with pytest.raises(ValueError):
        RetryPolicy(retry_salad_stopped_no_output="yes")


def test_the_class_is_infrastructure_and_a_known_failure_class():
    assert INFRA_SALAD_STOPPED_NO_OUTPUT in FAILURE_CLASSES
    assert INFRA_SALAD_STOPPED_NO_OUTPUT in PLACEMENT_RETRY_CLASSES
    assert is_infra_class(INFRA_SALAD_STOPPED_NO_OUTPUT)


def test_only_control_verify_detail_names_a_reason():
    assert not_passed_reason("salad:live receipt not passed: stop_unresolved") == "stop_unresolved"
    assert not_passed_reason("live receipt not passed: x; more") == "x"
    assert not_passed_reason("salad:stop_unresolved") is None
    assert not_passed_reason(None) is None
    assert "workload_failed:entry" not in RETRYABLE_REASONS
    assert "container_exited_nonzero" not in RETRYABLE_REASONS


# -- end to end -----------------------------------------------------------------------------


def test_opted_in_it_spends_one_infra_retry_and_settles_as_before(tmp_path):
    world = _world(tmp_path)
    _run(world)
    world.tick_until(lambda: len(_attempts(world)) >= 2)
    first, second = _attempts(world)[:2]
    assert (first["status"], first["failure_class"]) == (
        "failed_transient",
        INFRA_SALAD_STOPPED_NO_OUTPUT,
    )
    assert "custody_stop_or_reconnect_unresolved" in first["failure_detail"]
    assert "retry 1 of 1 allowed" in first["failure_detail"]
    assert first["salad_verdict"] == "failed" and first["manifest_id"] is None
    assert infra_attempts(_attempts(world)) == 1
    assert second["attempt"] == 2 and second["grant_id"] != first["grant_id"]


def _settled_not_passed(tmp_path, **kwargs):
    world = _world(tmp_path, **kwargs)
    _run(world)
    world.tick_until(lambda: world.status() == "failed")
    return world, world.attempt()


def test_without_the_opt_in_it_stays_a_permanent_not_passed_failure(tmp_path):
    world, attempt = _settled_not_passed(tmp_path, opt_in=False)
    assert (
        attempt["status"] == "failed_permanent"
        and attempt["failure_class"] in SALAD_NOT_PASSED_CLASSES
    )
    assert len(_attempts(world)) == 1


def test_settlement_is_unchanged_by_the_opt_in(tmp_path_factory):
    _, before = _settled_not_passed(tmp_path_factory.mktemp("off"), opt_in=False)
    world = _world(tmp_path_factory.mktemp("on"), infra=0)
    _run(world)
    world.tick_until(lambda: world.status() == "failed")
    after = world.attempt()
    assert (after["status"], after["failure_class"]) == (
        "failed_permanent",
        INFRA_SALAD_STOPPED_NO_OUTPUT,
    )
    assert "no infrastructure retry left" in after["failure_detail"]
    assert after["settled_cents"] == before["settled_cents"]
    assert after["hold_cents"] == before["hold_cents"]


@pytest.mark.parametrize(
    "receipt, final",
    [
        # The stage's own stop or a money stop, as the guardian recorded it first.
        (dict(UNRESOLVED, guardian_stop_cause="deadline"), FINAL),
        (dict(UNRESOLVED, guardian_stop_cause="cost_cap"), FINAL),
        (dict(UNRESOLVED, guardian_stop_cause="control_cancel"), FINAL),
        (dict(UNRESOLVED, guardian_stop_cause="output_retained"), FINAL),
        # Nobody read whose stop it was, or the last read came before the stop.
        ({k: v for k, v in UNRESOLVED.items() if k != "guardian_stop_cause"}, FINAL),
        (dict(UNRESOLVED, guardian_stop_cause=None), FINAL),
        # The driver's cancel was completion, the deadline, a budget or control's own stop.
        (dict(UNRESOLVED, cancel_cause={"class": "execution_complete"}), FINAL),
        (dict(UNRESOLVED, cancel_cause={"class": "budget"}), FINAL),
        (dict(UNRESOLVED, cancel_cause={"class": "control_cancel_requested"}), FINAL),
        # A cancel that retained an output, or a receipt naming an output.
        (dict(UNRESOLVED, control_cancel={"output_retained": True}), FINAL),
        (dict(UNRESOLVED, output_sha256="a" * 64), FINAL),
        (dict(UNRESOLVED, outputs=[{"name": "output.json"}]), FINAL),
        # A reason outside the closed table.
        (dict(UNRESOLVED, reason="cancel_unrecorded"), FINAL),
        (dict(UNRESOLVED, reason="running_route_cancelled_deadline"), FINAL),
    ],
)
def test_any_unmet_condition_keeps_the_permanent_failure(tmp_path, receipt, final):
    world = _world(tmp_path)
    _run(world, receipt=receipt, final=final)
    world.tick_until(lambda: world.attempt()["failure_class"] is not None)
    world.tick(2)
    assert len(_attempts(world)) == 1
    attempt = world.attempt()
    assert attempt["failure_class"] != INFRA_SALAD_STOPPED_NO_OUTPUT


def test_an_attempt_with_a_collected_manifest_is_never_retried_here(tmp_path):
    world = _world(tmp_path)
    _run(world, outputs=True)
    world.tick_until(lambda: world.attempt()["failure_class"] is not None)
    world.tick(2)
    assert len(_attempts(world)) == 1
    assert world.attempt()["failure_class"] != INFRA_SALAD_STOPPED_NO_OUTPUT


def test_the_refusal_reads_the_attempts_own_records(tmp_path):
    world = _world(tmp_path)
    _run(world)
    world.tick_until(lambda: len(_attempts(world)) >= 2)
    first = dict(_attempts(world)[0])
    detail = "salad:live receipt not passed: custody_stop_or_reconnect_unresolved"
    with world.env.store.runner_connection() as connection:
        assert stopped_no_output_refusal(connection, first, detail) is None
        assert (
            stopped_no_output_refusal(connection, dict(first, salad_verdict="ok"), detail)
            == "verdict_not_failed"
        )
        assert (
            stopped_no_output_refusal(connection, dict(first, manifest_id="m"), detail)
            == "output_collected"
        )
        assert (
            stopped_no_output_refusal(connection, dict(first, grant_id=None), detail) == "no_grant"
        )
        assert (
            stopped_no_output_refusal(connection, dict(first, id="missing"), detail)
            == "no_salad_record"
        )
        assert stopped_no_output_refusal(connection, first, "salad:x") == (
            "not_a_confirmed_stop_detail"
        )


@pytest.mark.parametrize(
    "cause",
    ["workload_failed:entry", "container_exited_nonzero", "total_cap", "stop_only_recovery"],
)
def test_a_stop_cause_that_is_not_provider_side_is_refused(tmp_path, cause):
    world = _world(tmp_path)
    _run(world)
    world.tick_until(lambda: len(_attempts(world)) >= 2)
    first = dict(_attempts(world)[0])
    detail = "salad:live receipt not passed: custody_stop_or_reconnect_unresolved"
    receipt = json.dumps(dict(UNRESOLVED, guardian_stop_cause=cause))
    with world.env.store.runner_connection() as connection:
        connection.execute(
            "UPDATE campaign_salad_attempts SET live_receipt_json=? WHERE attempt_id=?",
            (receipt, first["id"]),
        )
        assert stopped_no_output_refusal(connection, first, detail) == "stop_cause_not_retryable"


@pytest.mark.parametrize(
    "final, code",
    [
        (dict(FINAL, status="unknown"), "guardian_stop_not_confirmed"),
        (
            dict(FINAL, status="reconciled", reason="operator_reconciled_exact_group_stopped"),
            "guardian_stop_not_confirmed",
        ),
        (dict(FINAL, orphan=True), "guardian_final_not_clean"),
        (dict(FINAL, budget_fenced=True), "guardian_final_not_clean"),
        (dict(FINAL, retained_before_move=True), "guardian_final_names_other_class"),
        (None, "no_guardian_final"),
    ],
)
def test_a_final_that_is_not_a_clean_confirmed_stop_is_refused(tmp_path, final, code):
    world = _world(tmp_path)
    _run(world)
    world.tick_until(lambda: len(_attempts(world)) >= 2)
    first = dict(_attempts(world)[0])
    detail = "salad:live receipt not passed: custody_stop_or_reconnect_unresolved"
    with world.env.store.runner_connection() as connection:
        connection.execute(
            "UPDATE campaign_salad_attempts SET guardian_final_json=? WHERE attempt_id=?",
            (None if final is None else json.dumps(final), first["id"]),
        )
        assert stopped_no_output_refusal(connection, first, detail) == code


def test_a_provider_reconciled_final_is_a_confirmed_stop(tmp_path):
    world = _world(tmp_path)
    _run(world)
    world.tick_until(lambda: len(_attempts(world)) >= 2)
    first = dict(_attempts(world)[0])
    final = dict(FINAL, status="reconciled", reason="provider_confirmed_exact_group_stopped")
    detail = "salad:live receipt not passed: stop_unresolved"
    with world.env.store.runner_connection() as connection:
        connection.execute(
            "UPDATE campaign_salad_attempts SET guardian_final_json=? WHERE attempt_id=?",
            (json.dumps(final), first["id"]),
        )
        assert stopped_no_output_refusal(connection, first, detail) is None
