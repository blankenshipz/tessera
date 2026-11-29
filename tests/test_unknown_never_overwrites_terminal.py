"""ADR 0233 (H-21): marking a Salad attempt ``unknown`` never overwrites a terminal status.

An unsettled terminal attempt whose claimed route end goes unconfirmed keeps its status but is
held in the ``unknown`` phase: it keeps its route slot, admission is refused at the width, the
sweep names it after the bound while its grant stays unreconciled, and its slot frees (its hold
settling) once the grant is reconciled or the route end is confirmed.

Fakes only (the Salad campaign world, its guardian reader and executor doubles; no network)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from salad_campaign_fixture import HOLD, SaladWorld, salad_provider_reset  # noqa: F401

from tessera_control import campaign_reconciled_unknown as sweep_module
from tessera_control.campaign_provider_salad import (
    SLOT_HELD_UNKNOWN,
    register_provider_instance,
)
from tessera_control.campaign_providers import get_provider
from tessera_control.campaign_reconciled_unknown import (
    KEPT_STATUSES,
    NEEDS_OPERATOR_EVENT,
    NEEDS_OPERATOR_SECONDS,
    SETTLED_EVENT,
    TERMINAL_HELD_EVENT,
    UNRECONCILED,
    SweepState,
)
from tessera_control.campaign_runner import TERMINAL_ATTEMPT
from tessera_control.store import _parse_utc

WIDTH = 1
CHARGED = 3


def _claimed_failed(tmp_path) -> SaladWorld:
    """A claimed attempt with an unsettled grant whose status is already ``failed_permanent``."""
    world = SaladWorld(tmp_path)
    register_provider_instance(world.profiles, guardian_reader=world.guardian, route_width=WIDTH)
    world.to_route_started()
    row = world.salad()
    world.env.store.mark_salad_executing(world.worker, row["attempt_id"], world.key("executing"))
    world.claim("create")
    world.env.execute(
        "UPDATE campaign_stage_attempts SET status='failed_permanent' WHERE id=?",
        row["attempt_id"],
    )
    return world


def _unwind(world: SaladWorld) -> bool:
    attempt = dict(world.attempt())
    ctx = world.runner._load(world.campaign_id)
    spec_stage = world.runner._spec_stage(ctx, "g1")
    return world.driver._unwind_claimed(
        ctx, "g1", spec_stage, attempt, dict(world.salad()), {"reconciliation": None}, None
    )


def _held(tmp_path) -> SaladWorld:
    """The F1 world past the route window: held in the ``unknown`` phase."""
    world = _claimed_failed(tmp_path)
    world.runner.now = lambda: datetime.now(UTC) + timedelta(days=2)
    assert _unwind(world) is False
    return world


def _provider():
    return get_provider("salad")


def _campaign(world: SaladWorld):
    return world.row("SELECT * FROM campaigns WHERE id=?", world.campaign_id)


def _sweep(world: SaladWorld, at: datetime, state: SweepState | None = None) -> list[str]:
    world.runner.now = lambda: at
    return sweep_module.sweep(world.runner, state or SweepState())


def test_the_kept_statuses_are_the_terminal_ones_less_unknown():
    assert set(KEPT_STATUSES) == TERMINAL_ATTEMPT - {"unknown"}


def test_unwind_claimed_past_the_window_keeps_failed_permanent_and_holds_the_slot(tmp_path):
    world = _claimed_failed(tmp_path)
    attempt = dict(world.attempt())
    assert attempt["grant_id"] is not None and attempt["settled_cents"] is None
    # The gap: a terminal status alone frees the slot of a claimed, possibly live route.
    assert _provider().free_slots(world.runner, None, None) == WIDTH
    world.runner.now = lambda: datetime.now(UTC) + timedelta(days=2)
    assert world.salad()["phase"] != "unknown"
    for _ in range(3):  # idempotent: one transition, one event
        assert _unwind(world) is False
    after = world.attempt()
    assert after["status"] == "failed_permanent"
    assert after["failure_class"] == attempt["failure_class"]
    assert after["settled_cents"] is None
    assert world.salad()["phase"] == "unknown"
    (event,) = world.events(TERMINAL_HELD_EVENT)
    assert event["attempt_id"] == attempt["id"] and event["status"] == "failed_permanent"
    assert event["slot_held"] is True
    # The slot is held and named; admission at the width is refused; the hold stays held.
    provider = _provider()
    assert provider.free_slots(world.runner, None, None) == 0
    assert provider.slot_free(world.runner, None, None) is False
    (holder,) = provider.slot_holders(world.runner)
    assert holder["attempt_id"] == attempt["id"] and holder["reason"] == SLOT_HELD_UNKNOWN
    assert provider.slot_hold_summary(world.runner) == f"1 {SLOT_HELD_UNKNOWN}"
    assert _campaign(world)["held_cents"] == HOLD


def test_the_held_attempt_is_named_after_the_bound_and_keeps_slot_and_hold(tmp_path):
    from tessera_control import campaign_stuck

    world = _held(tmp_path)
    (event,) = world.events(TERMINAL_HELD_EVENT)
    held_at = _parse_utc(
        world.row("SELECT created_at FROM events WHERE event_type=?", TERMINAL_HELD_EVENT)[
            "created_at"
        ]
    )
    state = SweepState()
    assert _sweep(world, held_at + timedelta(hours=1), state) == []
    assert world.events(NEEDS_OPERATOR_EVENT) == []
    actions = _sweep(world, held_at + timedelta(seconds=NEEDS_OPERATOR_SECONDS + 60), state)
    attempt = world.attempt()
    assert actions == [f"unknown_needs_operator:{attempt['id']}"]
    (named,) = world.events(NEEDS_OPERATOR_EVENT)
    assert named["code"] == UNRECONCILED and named["slot_held"] is True
    assert named["attempt_id"] == attempt["id"]
    _sweep(world, held_at + timedelta(seconds=NEEDS_OPERATOR_SECONDS + 600))
    assert len(world.events(NEEDS_OPERATOR_EVENT)) == 1
    assert attempt["status"] == "failed_permanent" and attempt["settled_cents"] is None
    assert _provider().free_slots(world.runner, None, None) == 0
    assert _campaign(world)["held_cents"] == HOLD
    campaign = _campaign(world)
    with world.env.store.runner_connection() as connection:
        settings = campaign_stuck.get_settings(
            connection, campaign["org_id"], campaign["project_id"]
        )
        found = campaign_stuck.detect(
            connection, campaign["org_id"], campaign["project_id"], settings, datetime.now(UTC)
        )
    (finding,) = [f for f in found if f["subject"] == attempt["id"]]
    assert finding["evidence"]["needs_operator"] == UNRECONCILED


def test_a_reconciled_grant_frees_the_slot_and_settles_with_the_status_kept(tmp_path):
    world = _held(tmp_path)
    attempt = world.attempt()
    assert _provider().free_slots(world.runner, None, None) == 0
    reconciled_at = datetime.now(UTC)
    # A person's reconcile at a recorded amount (test double of the reconcile route's grant
    # write; a claimed create reconciled at 0 would keep waiting for a charge).
    world.env.execute(
        """UPDATE execution_grants SET status='reconciled', settlement_cents=?, reconciled_at=?
        WHERE id=?""",
        CHARGED,
        reconciled_at.isoformat(),
        attempt["grant_id"],
    )
    # The slot frees on the reconcile; the hold stays held until the settlement.
    assert _provider().free_slots(world.runner, None, None) == WIDTH
    assert _campaign(world)["held_cents"] == HOLD
    # Within the campaign pass's grace the sweep leaves it alone.
    assert _sweep(world, reconciled_at + timedelta(seconds=60)) == []
    later = reconciled_at + timedelta(seconds=sweep_module.OWNER_GRACE_SECONDS + 60)
    assert _sweep(world, later) == [f"reconciled_unknown_settled:{attempt['id']}"]
    after = world.attempt()
    assert after["status"] == "failed_permanent"
    assert after["failure_class"] == attempt["failure_class"]
    assert (after["settled_cents"], after["settlement_basis"]) == (CHARGED, "human_reconcile")
    assert _campaign(world)["held_cents"] == 0
    (settled,) = world.events(SETTLED_EVENT)
    assert settled["status_kept"] == "failed_permanent" and settled["hold_released_cents"] == HOLD
    assert _sweep(world, later + timedelta(hours=5)) == []
    assert len(world.events(SETTLED_EVENT)) == 1
    assert world.events(NEEDS_OPERATOR_EVENT) == []


def test_a_confirmed_route_end_frees_the_slot_and_the_hold_stays_held(tmp_path):
    world = _held(tmp_path)
    world.terminate_route()
    assert _provider().free_slots(world.runner, None, None) == WIDTH
    attempt = world.attempt()
    assert attempt["status"] == "failed_permanent" and attempt["settled_cents"] is None
    assert _campaign(world)["held_cents"] == HOLD


def test_a_settled_terminal_attempt_keeps_its_phase(tmp_path):
    world = _claimed_failed(tmp_path)
    world.env.execute(
        "UPDATE campaign_stage_attempts SET settled_cents=0 WHERE id=?", world.attempt()["id"]
    )
    phase = world.salad()["phase"]
    world.driver._unknown(dict(world.attempt()), "claimed provider effect without confirmed end")
    assert world.salad()["phase"] == phase and world.events(TERMINAL_HELD_EVENT) == []


def test_a_live_attempt_still_becomes_unknown(tmp_path):
    world = _claimed_failed(tmp_path)
    world.env.execute(
        "UPDATE campaign_stage_attempts SET status='running' WHERE id=?", world.attempt()["id"]
    )
    world.driver._unknown(dict(world.attempt()), "claimed provider effect without confirmed end")
    assert world.attempt()["status"] == "unknown"
    assert world.salad()["phase"] == "unknown"
    assert world.events(TERMINAL_HELD_EVENT) == []
