"""A platform-caused Salad stop is classified on the guardian's own word, even when the
executor recorded no guardian final (the guardian was restarting when it asked).

Fakes only (the Salad campaign world, its guardian reader and executor doubles; no network).
Control reads the guardian itself before the attempt's class is set; if it cannot, it waits a
bounded time, then classifies exactly as before. A receipt field only delays, never admits.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset, salad_stage  # noqa: F401

from tessera_control import campaign_salad
from tessera_control.agent_campaign_ops import cause_owner
from tessera_control.campaign_infra_retry import INFRA_SALAD_SAFETY_STOP, SAFETY_STOP_CAUSES
from tessera_control.campaign_models import SALAD_NOT_PASSED_CLASSES

CLEAN_STOPPED = dict(
    status="stopped",
    reason="control_cancel",
    orphan=False,
    allocation_uncertain=False,
    escalation_pending=False,
    budget_fenced=False,
    rate_unknown=False,
    published_hourly_rate_usd="0.5",
    estimated_exposure_cents="3.5",
    actual_billed_cost_cents=None,
    observed_at="2026-11-19T00:00:00Z",
)
UNRESOLVED = dict(
    reason="custody_stop_or_reconnect_unresolved",
    outputs=[],
    guardian_stop_cause="guardian_restart",
)
WAIT_EVENT = campaign_salad.FINAL_CLASSIFY_WAIT_EVENT


def _world(tmp_path, *, opt_in: bool = False, infra: int = 1) -> SaladWorld:
    retry = {"max_attempts": 1, "infra_retries": infra}
    if opt_in:
        retry["retry_salad_stopped_no_output"] = True
    world = SaladWorld(tmp_path, stages=lambda env: [salad_stage(env, retry=retry)])
    world.to_route_started()
    return world


def _later(world: SaladWorld, seconds: int) -> None:
    world.runner.now = lambda: datetime.now(UTC) + timedelta(seconds=seconds)


def _attempts(world):
    return world.env.query("SELECT * FROM campaign_stage_attempts ORDER BY attempt")


def _first(world):
    return world.row("SELECT * FROM campaign_stage_attempts WHERE attempt=1")


def _record(world, *, final=None, extra=None) -> None:
    world.run_to_outcome(
        passed=False, outputs=False, guardian_final=final, receipt_extra=extra or UNRESOLVED
    )


def _classify(world) -> dict:
    world.tick_until(lambda: _first(world)["status"] in ("failed_transient", "failed_permanent"))
    return _first(world)


def test_a_missing_executor_final_is_read_from_the_guardian_and_classified_infra(tmp_path):
    world = _world(tmp_path)
    reads: list[str] = []
    world.guardian.read_final = lambda r: (
        reads.append(r) or dict(CLEAN_STOPPED, safety_stop_cause="guardian_restart")
    )
    _record(world)
    assert world.salad()["guardian_final_json"] is None
    first = _classify(world)
    assert (first["status"], first["failure_class"]) == (
        "failed_transient",
        INFRA_SALAD_SAFETY_STOP,
    )
    assert "guardian_restart" in first["failure_detail"]
    world.tick_until(lambda: len(_attempts(world)) >= 2)
    first = _first(world)
    assert first["settlement_basis"] == "guardian_bounded_hold"
    assert first["settled_cents"] == first["hold_cents"]
    (refreshed,) = world.events(campaign_salad.GUARDIAN_FINAL_REFRESHED_EVENT)
    assert (refreshed["previous_status"], refreshed["status"]) == (None, "stopped")
    assert world.events(WAIT_EVENT) == [] and len(reads) == 1
    stored = json.loads(world.salad(attempt=1)["guardian_final_json"])
    assert stored["safety_stop_cause"] == "guardian_restart"


@pytest.mark.parametrize("opt_in", [False, True])
@pytest.mark.parametrize(
    ("where", "cause", "expected"),
    [
        ("executor", "guardian_restart", "infra"),
        ("control", "guardian_restart", "infra"),
        ("receipt", "guardian_restart", "not_passed"),
        ("control", "control_cancel", "not_passed"),
        ("control", "workload_failed:x", "not_passed"),
        ("control", None, "not_passed"),
    ],
)
def test_only_the_guardians_own_safety_cause_selects_the_class(
    tmp_path, opt_in, where, cause, expected
):
    world = _world(tmp_path, opt_in=opt_in, infra=0)
    final = dict(CLEAN_STOPPED, **({} if cause is None else {"safety_stop_cause": cause}))
    if cause == "control_cancel":
        final = dict(CLEAN_STOPPED, reason="control_cancel")
        final.pop("safety_stop_cause", None)
    if cause is not None and cause not in SAFETY_STOP_CAUSES:
        final.pop("safety_stop_cause", None)
        final["reason"] = cause
    extra = dict(UNRESOLVED, guardian_stop_cause=cause)
    if where == "executor":
        _record(world, final=final, extra=extra)
    elif where == "control":
        world.guardian.read_final = lambda r: dict(final)
        _record(world, extra=extra)
    else:
        # The receipt alone names a cause; the recorded final (clean, no cause) does not.
        _record(world, final=dict(CLEAN_STOPPED), extra=extra)
    first = _classify(world)
    if expected == "infra":
        assert first["failure_class"] == INFRA_SALAD_SAFETY_STOP
    else:
        assert first["failure_class"] != INFRA_SALAD_SAFETY_STOP
        if not opt_in:
            assert first["failure_class"] in SALAD_NOT_PASSED_CLASSES


def test_an_unreadable_guardian_waits_a_bounded_time_then_classifies_as_before(tmp_path):
    world = _world(tmp_path, infra=0)
    world.guardian.read_final = lambda r: None
    _record(world)
    world.tick(6)
    assert _first(world)["failure_class"] is None
    (wait,) = world.events(WAIT_EVENT)
    assert wait["at"]
    # Inside the bound: still waiting, still one event.
    _later(world, campaign_salad.FINAL_CLASSIFY_WAIT_SECONDS - 60)
    world.tick(3)
    assert _first(world)["failure_class"] is None and len(world.events(WAIT_EVENT)) == 1
    # Past it: exactly today's behaviour (no terminal final: it waits for a charge, and the
    # attempt keeps the stage's own class).
    _later(world, campaign_salad.FINAL_CLASSIFY_WAIT_SECONDS + 120)
    world.tick_until_phase("awaiting_charge")
    assert _first(world)["salad_verdict"] == "failed"
    assert len(world.events(WAIT_EVENT)) == 1
    world.record_charge(5)
    first = _classify(world)
    assert first["failure_class"] in SALAD_NOT_PASSED_CLASSES
    assert world.events(campaign_salad.GUARDIAN_FINAL_REFRESHED_EVENT) == []


def test_a_guardian_that_answers_during_the_wait_ends_it(tmp_path):
    world = _world(tmp_path)
    world.guardian.read_final = lambda r: None
    _record(world)
    world.tick(4)
    assert len(world.events(WAIT_EVENT)) == 1 and _first(world)["failure_class"] is None
    world.guardian.read_final = lambda r: dict(CLEAN_STOPPED, safety_stop_cause="guardian_restart")
    _later(world, 120)  # past the refresh throttle, inside the wait bound
    assert _classify(world)["failure_class"] == INFRA_SALAD_SAFETY_STOP


def test_a_passed_receipt_never_waits(tmp_path):
    world = _world(tmp_path)
    world.guardian.read_final = lambda r: None
    world.run_to_outcome()
    world.tick_until(
        lambda: world.status() in ("succeeded", "failed") or world.phase() == "awaiting_charge"
    )
    assert world.events(WAIT_EVENT) == []


def test_a_stored_terminal_final_is_never_overwritten(tmp_path):
    world = _world(tmp_path, infra=0)
    reads: list[str] = []
    world.guardian.read_final = lambda r: (
        reads.append(r) or dict(CLEAN_STOPPED, safety_stop_cause="guardian_restart")
    )
    _record(world, final=dict(CLEAN_STOPPED))
    first = _classify(world)
    assert first["failure_class"] != INFRA_SALAD_SAFETY_STOP
    assert reads == []
    stored = json.loads(world.salad(attempt=1)["guardian_final_json"])
    assert "safety_stop_cause" not in stored
    assert world.events(campaign_salad.GUARDIAN_FINAL_REFRESHED_EVENT) == []


def test_the_refresh_write_itself_refuses_a_terminal_row(tmp_path):
    """Even when a stale copy of the row says non-terminal, the write is guarded."""
    world = _world(tmp_path, infra=0)
    _record(world, final=dict(CLEAN_STOPPED))
    world.guardian.read_final = lambda r: dict(CLEAN_STOPPED, safety_stop_cause="guardian_restart")
    attempt = world.attempt()
    stale = dict(world.salad(), guardian_final_json=None)
    ctx = type("C", (), {"campaign": world.runner._campaign(world.campaign_id)})()
    driver = world.driver
    driver._refresh_guardian_final(
        ctx,
        attempt,
        stale,
        phases=("outcome_recorded", "route_started", "executing", "awaiting_charge"),
    )
    stored = json.loads(world.salad(attempt=1)["guardian_final_json"])
    assert "safety_stop_cause" not in stored
    assert world.events(campaign_salad.GUARDIAN_FINAL_REFRESHED_EVENT) == []


def test_cause_owner_comes_from_the_stored_class_only():
    assert cause_owner("failed_permanent", INFRA_SALAD_SAFETY_STOP) == "platform"
    assert cause_owner("failed_transient", INFRA_SALAD_SAFETY_STOP) == "platform"
    assert cause_owner("failed_permanent", "salad_not_passed") == "stage"
    assert cause_owner("failed_transient", "salad_not_passed") is None
    assert cause_owner("failed_permanent", None) == "stage"
    assert cause_owner("running", None) is None
    assert cause_owner("succeeded", None) is None
