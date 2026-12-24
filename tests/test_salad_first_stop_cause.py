"""Control's recorded guardian final keeps the guardian's first stop cause, and the opt-in
stopped-no-output retry reads it before the live receipt's last-read cause.

A live receipt keeps only the last stop cause its run read, which may be a read from before the
stop; the guardian's own database keeps the first. The executor now projects that first cause
(one closed token, left out when malformed or when the bounded stored final has no room) and the
retry prefers it, falling back to the receipt only for a final without one. The admitted cause
set is unchanged. The refusal is read again in the transaction that writes the attempt.

Fakes only: the Salad campaign world (no provider, no network, no credentials)."""

from __future__ import annotations

import json

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_campaign_salad_settlement import CLEAN
from test_salad_stopped_no_output_retry import FINAL, UNRESOLVED, _attempts, _run, _world

from tessera_control import campaign_runner, campaign_salad_executor
from tessera_control.campaign_infra_retry import INFRA_SALAD_STOPPED_NO_OUTPUT, closed_stop_cause
from tessera_control.campaign_models import SALAD_NOT_PASSED_CLASSES
from tessera_control.campaign_salad_commands import _GuardianFinal, _stored_final
from tessera_control.campaign_salad_executor import project_guardian_final
from tessera_control.campaign_salad_stop_retry import (
    RETRYABLE_STOP_CAUSES,
    _receipt_refusal,
    recorded_stop_cause,
)

# -- the recorded final --------------------------------------------------------------------


@pytest.mark.parametrize(
    "cause", ["allocation_changed", "deadline", "workload_failed:entry", "stop_only_recovery"]
)
def test_the_projection_keeps_the_guardian_first_cause(cause):
    projected = project_guardian_final(dict(CLEAN, stop_cause=cause))
    assert projected["stop_cause"] == cause
    stored = json.loads(_stored_final(_GuardianFinal.model_validate(projected)))
    assert stored["stop_cause"] == cause


@pytest.mark.parametrize("cause", [None, "Bad Cause", "x" * 60, 5, "a:b:c", "", "cause;drop"])
def test_a_missing_or_malformed_cause_is_left_out_and_the_final_kept(cause):
    projected = project_guardian_final(dict(CLEAN, stop_cause=cause))
    assert projected is not None and "stop_cause" not in projected
    assert closed_stop_cause(cause) is None
    stored = json.loads(_stored_final(_GuardianFinal.model_validate(projected)))
    assert "stop_cause" not in stored  # an old-shape final keeps its stored bytes


def test_a_final_recorded_before_the_field_still_parses():
    old = json.dumps(dict(CLEAN))
    assert _GuardianFinal.model_validate_json(old).stop_cause is None
    assert recorded_stop_cause(old) is None
    assert recorded_stop_cause(None) is None
    assert recorded_stop_cause("not json") is None
    assert recorded_stop_cause(json.dumps(dict(CLEAN, stop_cause="cost_cap"))) == "cost_cap"
    with pytest.raises(ValueError):
        _GuardianFinal.model_validate(dict(CLEAN, stop_cause="Not A Token"))


def test_the_cause_never_costs_the_bounded_final_its_record(monkeypatch):
    monkeypatch.setattr(campaign_salad_executor, "_FINAL_STORE_LIMIT", 50)
    projected = project_guardian_final(dict(CLEAN, stop_cause="allocation_changed"))
    assert projected is not None and "stop_cause" not in projected
    assert projected["status"] == "stopped"


# -- the retry reads the recorded cause first ----------------------------------------------


def test_the_recorded_cause_wins_over_the_receipt():
    no_cause = json.dumps(dict(UNRESOLVED, guardian_stop_cause=None))
    assert _receipt_refusal(no_cause) == "stop_cause_unrecorded"
    assert _receipt_refusal(no_cause, "allocation_changed") is None
    moved = json.dumps(UNRESOLVED)
    assert _receipt_refusal(moved) is None
    assert _receipt_refusal(moved, "cost_cap") == "stop_cause_not_retryable"
    assert _receipt_refusal(moved, "stop_only_recovery") == "stop_cause_not_retryable"


def test_the_admitted_cause_set_is_not_widened():
    assert "stop_only_recovery" not in RETRYABLE_STOP_CAUSES
    assert "deadline" not in RETRYABLE_STOP_CAUSES


def test_a_receipt_without_a_cause_is_retried_on_the_recorded_first_cause(tmp_path):
    world = _world(tmp_path)
    _run(
        world,
        receipt=dict(UNRESOLVED, guardian_stop_cause=None),
        final=dict(FINAL, stop_cause="allocation_changed"),
    )
    world.tick_until(lambda: len(_attempts(world)) >= 2)
    first = _attempts(world)[0]
    assert (first["status"], first["failure_class"]) == (
        "failed_transient",
        INFRA_SALAD_STOPPED_NO_OUTPUT,
    )


@pytest.mark.parametrize("cause", [None, "stop_only_recovery", "cost_cap"])
def test_without_an_admitted_recorded_cause_it_stays_not_passed(tmp_path, cause):
    world = _world(tmp_path)
    final = dict(FINAL) if cause is None else dict(FINAL, stop_cause=cause)
    _run(world, receipt=dict(UNRESOLVED, guardian_stop_cause=None), final=final)
    world.tick_until(lambda: world.status() == "failed")
    assert world.attempt()["failure_class"] in SALAD_NOT_PASSED_CLASSES
    assert len(_attempts(world)) == 1


# -- the refusal is re-read where the attempt is written ------------------------------------


def test_a_refusal_found_at_the_write_keeps_the_permanent_failure(tmp_path, monkeypatch):
    calls = []
    real = campaign_runner.stopped_no_output_refusal

    def flips(connection, attempt, detail):
        calls.append(connection)
        found = real(connection, attempt, detail)
        return found if len(calls) == 1 else "output_collected"

    monkeypatch.setattr(campaign_runner, "stopped_no_output_refusal", flips)
    world = _world(tmp_path)
    _run(world)
    world.tick_until(lambda: world.status() == "failed")
    attempt = world.attempt()
    assert (
        attempt["status"] == "failed_permanent"
        and attempt["failure_class"] in SALAD_NOT_PASSED_CLASSES
    )
    assert "live receipt not passed" in attempt["failure_detail"]
    assert len(calls) == 2 and len(_attempts(world)) == 1
