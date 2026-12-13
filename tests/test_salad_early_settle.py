"""A charge wait ends early when the guardian's own closed frame bounds the cost, and the charge
deadline is configurable.

Fakes only (the Salad campaign world, its guardian reader and executor doubles; no network).
The executor recorded no terminal guardian final (``armed``); control's own read of the guardian
later returns a clean closed one and its frame-record read says ``stopped``. Every other shape keeps
waiting for a charge or the deadline, exactly as before.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from salad_campaign_fixture import HOLD, SaladWorld, salad_provider_reset, salad_stage  # noqa: F401

from tessera_control import campaign_salad
from tessera_control.campaign_provider_salad import (
    register_from_config,
    register_provider_instance,
)
from tessera_control.campaign_providers import get_provider
from tessera_control.salad_guardian_bound import (
    CHARGE_DEADLINE_SECONDS,
    CHARGE_DEADLINE_SETTLED_EVENT,
)

CLEAN_STOPPED = dict(
    status="stopped",
    reason="cost_cap",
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
STOPPING = dict(CLEAN_STOPPED, status="armed")
EARLY = campaign_salad.CHARGE_EARLY_SETTLED_EVENT


def _later(world: SaladWorld, seconds: int) -> None:
    world.runner.now = lambda: datetime.now(UTC) + timedelta(seconds=seconds)


def _first(world):
    return world.row("SELECT * FROM campaign_stage_attempts WHERE attempt=1")


def _waiting_world(tmp_path, *, deadline: int | None = None) -> SaladWorld:
    """Awaiting a charge, the executor's final ``armed``, control's own read not yet closed."""
    world = SaladWorld(tmp_path)
    if deadline is not None:
        register_provider_instance(
            world.profiles, guardian_reader=world.guardian, charge_deadline_seconds=deadline
        )
    world.guardian.read_final = lambda r: dict(STOPPING)
    world.to_route_started()
    world.run_to_outcome(guardian_final=STOPPING)
    world.tick_until_phase("awaiting_charge")
    return world


def test_a_closed_frame_settles_at_the_hold_before_the_deadline(tmp_path):
    world = _waiting_world(tmp_path)
    world.tick(2)
    assert _first(world)["settled_cents"] is None and world.events(EARLY) == []
    world.guardian.read_final = lambda r: dict(CLEAN_STOPPED)
    _later(world, 120)
    world.tick_until(lambda: world.status() == "succeeded")
    first = _first(world)
    assert (first["settled_cents"], first["settlement_basis"]) == (HOLD, "guardian_bounded_hold")
    (event,) = world.events(EARLY)
    assert event["settlement_cents"] == HOLD and event["settlement_is_estimate"] is True
    assert event["deadline_seconds"] == CHARGE_DEADLINE_SECONDS
    assert world.events(CHARGE_DEADLINE_SETTLED_EVENT) == []
    assert len(world.events(campaign_salad.GUARDIAN_FINAL_REFRESHED_EVENT)) == 1
    world.tick(3)
    assert len(world.events(EARLY)) == 1 and _first(world)["settled_cents"] == HOLD
    # Provisional like every bounded hold: a recorded charge confirms it.
    world.record_charge(13)
    world.runner.tick()
    assert world.salad()["settlement_confirmed_at"] is not None


def _unconfirm_termination(world: SaladWorld) -> None:
    state = world.route_state()
    state.update(termination_confirmed=False)
    state["revision"] += 1
    world._append("remote_execution.state", state, state["revision"])


def _unreadable(world: SaladWorld) -> None:
    world.guardian.read_final = lambda r: None


def _open_verdict(world: SaladWorld) -> None:
    world.guardian.verdict = "open"


def _final(**change):
    return lambda world: setattr(
        world.guardian, "read_final", lambda r, c=dict(CLEAN_STOPPED, **change): dict(c)
    )


estimate_above_hold = _final(estimated_exposure_cents="9999")


@pytest.mark.parametrize(
    "arrange",
    [
        _final(orphan=True),
        _final(escalation_pending=True),
        estimate_above_hold,
        _final(actual_billed_cost_cents=HOLD + 1),
        _final(status="reconciled", reason="operator_attested"),
        _open_verdict,
        _unconfirm_termination,
        _unreadable,
    ],
    ids=[
        "orphan",
        "escalation_pending",
        "estimate_above_hold",
        "billed_above_hold",
        "attested_reconcile",
        "verdict_open",
        "termination_unconfirmed",
        "read_final_none",
    ],
)
def test_anything_unclean_or_unread_keeps_waiting_for_a_charge(tmp_path, arrange, request):
    world = _waiting_world(tmp_path)
    arrange(world)
    if arrange is _unconfirm_termination:
        world.guardian.read_final = lambda r: dict(CLEAN_STOPPED)
    elif arrange is _open_verdict:
        world.guardian.read_final = lambda r: dict(CLEAN_STOPPED)
    _later(world, 120)
    world.tick(4)
    assert _first(world)["settled_cents"] is None and world.events(EARLY) == []
    if arrange is not estimate_above_hold and "billed_above" not in request.node.name:
        # Inside the deadline nothing else changes either. (An estimate above the hold is the
        # guardian's overrun, which blocks the attempt for a person exactly as it always did.)
        assert world.phase() == "awaiting_charge" and world.events("campaign.blocked") == []


# -- ADR 0294 part b: a closed final the clean-guardian check refuses ---------------------------


@pytest.mark.parametrize(
    "change",
    [
        dict(rate_unknown=True),
        dict(budget_fenced=True),
        dict(published_hourly_rate_usd=None),
        dict(actual_billed_cost_cents=1),
        dict(actual_billed_cost_cents=HOLD),
        dict(
            reason="rate_unknown",
            budget_fenced=True,
            rate_unknown=True,
            published_hourly_rate_usd=None,
            estimated_exposure_cents=None,
        ),
    ],
    ids=["rate_unknown", "budget_fenced", "rate_none", "billed", "billed_at_hold", "fenced"],
)
def test_a_closed_final_settles_at_the_hold_before_the_deadline(tmp_path, change):
    """The deadline would settle these at the hold after an hour on the same evidence; control's
    own closed read and the route's confirmed termination settle them at once, at the hold
    (never below the final's estimate or bill)."""
    world = _waiting_world(tmp_path)
    world.guardian.read_final = lambda r, c=dict(CLEAN_STOPPED, **change): dict(c)
    _later(world, 120)
    world.tick_until(lambda: world.status() == "succeeded")
    first = _first(world)
    assert (first["settled_cents"], first["settlement_basis"]) == (HOLD, "guardian_bounded_hold")
    (event,) = world.events(EARLY)
    assert event["settlement_cents"] == HOLD and event["rule"] == campaign_salad.CLOSED_FINAL_RULE
    assert world.events(CHARGE_DEADLINE_SETTLED_EVENT) == []


def test_an_executor_recorded_closed_final_settles_without_a_refresh(tmp_path):
    """The executor stored the terminal final itself (no refresh needed): the same rule."""
    world = SaladWorld(tmp_path)
    world.guardian.read_final = lambda r: dict(FENCED)
    world.to_route_started()
    world.run_to_outcome(guardian_final=FENCED)
    world.tick_until(lambda: world.status() == "succeeded")
    first = _first(world)
    assert (first["settled_cents"], first["settlement_basis"]) == (HOLD, "guardian_bounded_hold")
    (event,) = world.events(EARLY)
    assert event["rule"] == campaign_salad.CLOSED_FINAL_RULE
    assert world.events(campaign_salad.GUARDIAN_FINAL_REFRESHED_EVENT) == []


def test_a_closed_final_with_unconfirmed_termination_waits_for_the_deadline(tmp_path):
    world = SaladWorld(tmp_path)
    world.guardian.read_final = lambda r: dict(FENCED)
    world.guardian.verdict = "open"  # held until the attempt waits for its charge
    world.to_route_started()
    world.run_to_outcome(guardian_final=FENCED)
    world.tick_until_phase("awaiting_charge")
    _unconfirm_termination(world)
    world.guardian.verdict = "stopped"
    _later(world, 120)
    world.tick(4)
    assert _first(world)["settled_cents"] is None and world.events(EARLY) == []
    assert world.phase() == "awaiting_charge"


def test_a_recorded_charge_still_wins(tmp_path):
    world = _waiting_world(tmp_path)
    world.guardian.read_final = lambda r: dict(CLEAN_STOPPED)
    world.record_charge(5)
    _later(world, 120)
    world.tick_until(lambda: world.status() == "succeeded")
    first = _first(world)
    assert first["settlement_basis"] == "human_charge" and first["settled_cents"] == 5
    assert world.events(EARLY) == []


# -- the configurable deadline ----------------------------------------------------------------


FENCED = dict(
    CLEAN_STOPPED,
    reason="rate_unknown",
    budget_fenced=True,
    rate_unknown=True,
    published_hourly_rate_usd=None,
    estimated_exposure_cents=None,
)


def test_the_configured_deadline_applies(tmp_path):
    world = SaladWorld(tmp_path)
    register_provider_instance(
        world.profiles, guardian_reader=world.guardian, charge_deadline_seconds=600
    )
    assert world.driver.charge_deadline_seconds == 600
    world.guardian.verdict = "open"  # held until the attempt waits for its charge
    world.to_route_started()
    world.run_to_outcome(guardian_final=FENCED)
    world.tick_until_phase("awaiting_charge")
    # The route's termination is unconfirmed, so only the deadline can settle it (ADR 0294 b).
    _unconfirm_termination(world)
    world.guardian.verdict = "stopped"
    _later(world, 540)
    world.tick(3)
    assert world.phase() == "awaiting_charge" and world.events(CHARGE_DEADLINE_SETTLED_EVENT) == []
    _later(world, 660)
    world.tick_until(lambda: world.status() == "succeeded")
    (event,) = world.events(CHARGE_DEADLINE_SETTLED_EVENT)
    assert event["deadline_seconds"] == 600 and event["settlement_cents"] == HOLD


def test_the_default_deadline_is_unchanged(tmp_path):
    register_from_config({})
    assert get_provider("salad").charge_deadline_seconds == CHARGE_DEADLINE_SECONDS
    register_from_config({"salad_charge_deadline_seconds": None})
    assert get_provider("salad").charge_deadline_seconds == CHARGE_DEADLINE_SECONDS


def test_a_valid_value_is_read_from_the_config():
    register_from_config({"salad_charge_deadline_seconds": 600})
    assert get_provider("salad").charge_deadline_seconds == 600
    register_from_config({"salad_charge_deadline_seconds": 300})
    register_from_config({"salad_charge_deadline_seconds": 86400})


@pytest.mark.parametrize("value", [True, False, 299, 86401, 0, -1, "600", 600.0, [600]])
def test_an_invalid_value_is_refused(value):
    with pytest.raises(ValueError, match="salad_charge_deadline_seconds"):
        register_from_config({"salad_charge_deadline_seconds": value})
