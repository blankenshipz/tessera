"""ADR 0233: a reconciled ``unknown`` attempt settles on the next runner pass in a campaign of any
status (cancelled and failed included), gives back its campaign hold and its route slot; an
unreconciled one keeps its slot and, past the bound, is named once as needing an operator.

Fakes only (the Salad campaign world, its guardian reader and executor doubles; no network)."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from salad_campaign_fixture import HOLD, SaladWorld, salad_provider_reset, salad_stage  # noqa: F401

from tessera_control import runner_faults as faults
from tessera_control.campaign_infra_retry import (
    INFRA_RECONCILED_RETRYABLE,
    RETRYABLE_RECONCILE_EVENT,
)
from tessera_control.campaign_provider_salad import register_provider_instance
from tessera_control.campaign_providers import get_provider
from tessera_control.campaign_reconciled_unknown import (
    NEEDS_OPERATOR_EVENT,
    NEEDS_OPERATOR_SECONDS,
    SETTLED_EVENT,
    UNRECONCILED,
)
from tessera_control.campaign_slot_reclaim import SLOT_FREED_EVENT
from tessera_control.salad_retryable_reconcile import SaladRetryableReconcileStore
from tessera_control.store import canonical_digest

WIDTH = 4
# The guardian's stop of a frame that never accrued anything.
NEVER = dict(
    status="stopped",
    reason="cost_cap",
    orphan=False,
    allocation_uncertain=False,
    escalation_pending=False,
    budget_fenced=False,
    rate_unknown=False,
    published_hourly_rate_usd="0.5",
    estimated_exposure_cents="0",
    actual_billed_cost_cents=0,
    observed_at=datetime.now(UTC).isoformat(),
)
RECEIPT = {
    "schema": "tessera.salad.live-check.v1",
    "status": "inconclusive",
    "reason": "execution_or_output_unresolved",
    "stop_confirmed": False,
    "custody_work_begun": False,
}


def _unknown(tmp_path, *, claim: bool = True, final: dict | None = NEVER) -> SaladWorld:
    """A blocked campaign whose one attempt is ``unknown`` with no provider resource recorded
    anywhere in control; ``claim`` adds the executor's create claim."""
    stage = lambda env: salad_stage(env, retry={"max_attempts": 1, "infra_retries": 1})  # noqa: E731
    world = SaladWorld(tmp_path, stages=lambda env: [stage(env)])
    register_provider_instance(world.profiles, guardian_reader=world.guardian, route_width=WIDTH)
    world.to_route_started()
    row = world.salad()
    world.env.store.mark_salad_executing(world.worker, row["attempt_id"], world.key("executing"))
    if claim:
        world.claim("create")
    world.env.store.record_salad_outcome(
        world.worker,
        row["attempt_id"],
        world.key("outcome"),
        dict(
            route_id=row["route_id"],
            live_receipt=RECEIPT,
            provider_id=None,
            **({} if final is None else {"guardian_final": final}),
        ),
    )
    world.tick_until(lambda: world.attempt()["status"] == "unknown")
    return world


def _first(world: SaladWorld):
    return world.row("SELECT * FROM campaign_stage_attempts WHERE attempt=1")


def _free(world: SaladWorld) -> int:
    return get_provider("salad").free_slots(world.runner, None, None)


def _campaign(world: SaladWorld):
    return world.row("SELECT * FROM campaigns WHERE id=?", world.campaign_id)


def _cancelled(world: SaladWorld) -> None:
    world.cancel()
    world.tick_until(lambda: world.status() == "cancelled")
    assert _first(world)["status"] == "unknown" and _first(world)["settled_cents"] is None


def _reconcile_absent(world: SaladWorld):
    world.guardian.verdict = "absent"
    grant = world.row("SELECT * FROM execution_grants WHERE id=?", _first(world)["grant_id"])
    body = {"expected_revision": grant["revision"]}
    return SaladRetryableReconcileStore(world.env.state).reconcile_retryable(
        world.human, grant["id"], world.key("retryable"), canonical_digest(body), body
    )


def _assert_settled_zero(
    world: SaladWorld, held_before: int, free_before: int, basis: str = "human_reconcile"
) -> None:
    attempt = _first(world)
    assert (attempt["status"], attempt["failure_class"]) == (
        "failed_permanent",
        INFRA_RECONCILED_RETRYABLE,
    )
    assert (attempt["settled_cents"], attempt["settlement_basis"]) == (0, basis)
    assert _campaign(world)["held_cents"] == held_before - HOLD
    assert _free(world) == free_before + 1
    (settled,) = world.events(SETTLED_EVENT)
    assert settled["attempt_id"] == attempt["id"] and settled["grant_id"] == attempt["grant_id"]
    assert settled["settlement_cents"] == 0 and settled["hold_released_cents"] == HOLD
    freed = [e for e in world.events(SLOT_FREED_EVENT) if e["reason"] == "grant_reconciled"]
    assert len(freed) == 1


def _hold_slot_before_reconcile(world: SaladWorld) -> tuple[int, int]:
    held, free = _campaign(world)["held_cents"], _free(world)
    assert held == HOLD and free == WIDTH - 1
    return held, free


def test_a_claimless_absent_reconcile_after_the_cancel_settles_on_the_next_tick(
    tmp_path, monkeypatch
):
    from tessera_control import campaign_salad

    world = _unknown(tmp_path)
    # The live record: the create was refused before its claim, so control holds no claim.
    monkeypatch.setattr(campaign_salad, "create_claimed", lambda *a, **k: False)
    _cancelled(world)
    held, free = _hold_slot_before_reconcile(world)
    assert _reconcile_absent(world)[1]["settlement_cents"] == 0
    world.tick()
    # Unclaimed: the provider's own proof of nothing sent is the basis.
    _assert_settled_zero(world, held, free, "unclaimed_zero")
    world.tick(2)
    assert len(world.events(SETTLED_EVENT)) == 1


def test_a_claimed_create_with_the_deployed_basis_settles(tmp_path):
    world = _unknown(tmp_path)
    _cancelled(world)
    held, free = _hold_slot_before_reconcile(world)
    _reconcile_absent(world)
    (event,) = world.events(RETRYABLE_RECONCILE_EVENT)
    assert event["settlement_basis"] == "guardian_absent_zero"
    world.tick()
    _assert_settled_zero(world, held, free)
    assert world.events(SETTLED_EVENT)[0]["reconcile_basis"] == "guardian_absent_zero"


def test_the_legacy_absence_basis_settles(tmp_path, monkeypatch):
    world = _unknown(tmp_path)
    _cancelled(world)
    held, free = _hold_slot_before_reconcile(world)
    original = SaladRetryableReconcileStore._event

    def legacy(connection, actor, project, task, event_type, revision, payload):
        if event_type == RETRYABLE_RECONCILE_EVENT:
            payload = dict(payload, settlement_basis="guardian_absence")
        return original(connection, actor, project, task, event_type, revision, payload)

    monkeypatch.setattr(SaladRetryableReconcileStore, "_event", staticmethod(legacy))
    _reconcile_absent(world)
    assert world.events(RETRYABLE_RECONCILE_EVENT)[0]["settlement_basis"] == "guardian_absence"
    world.tick()
    _assert_settled_zero(world, held, free)
    assert world.events(SETTLED_EVENT)[0]["reconcile_basis"] == "guardian_absence"


def test_a_failed_campaign_settles_too(tmp_path):
    world = _unknown(tmp_path)
    held, free = _hold_slot_before_reconcile(world)
    _reconcile_absent(world)
    # The campaign ended before anything settled its unknown attempt (no pass drives it now).
    world.env.execute("UPDATE campaigns SET status='failed' WHERE id=?", world.campaign_id)
    world.tick()
    _assert_settled_zero(world, held, free)
    assert world.events(SETTLED_EVENT)[0]["campaign_status"] == "failed"


def _clone(world: SaladWorld, table: str, key: str, value: str, **over) -> None:
    """Copy one row with new values (test double of another recorded attempt)."""
    columns = [r["name"] for r in world.env.query(f"PRAGMA table_info({table})")]
    row = dict(world.row(f"SELECT * FROM {table} WHERE {key}=?", value), **over)
    marks = ",".join("?" * len(columns))
    world.env.execute(
        f"INSERT INTO {table} ({','.join(columns)}) VALUES ({marks})", *[row[c] for c in columns]
    )


def test_four_reconciled_unknowns_of_a_cancelled_campaign_free_every_slot(tmp_path):
    world = _unknown(tmp_path)
    _cancelled(world)
    first = _first(world)
    grant = world.row("SELECT * FROM execution_grants WHERE id=?", first["grant_id"])
    # Three more unknown attempts of the cancelled campaign, each on its own unresolved grant.
    copies = []
    for number in (2, 3, 4):
        suffix = f"-{number}"
        _clone(world, "tasks", "id", grant["task_id"], id=grant["task_id"] + suffix)
        _clone(
            world,
            "execution_grants",
            "id",
            grant["id"],
            id=grant["id"] + suffix,
            task_id=grant["task_id"] + suffix,
        )
        _clone(
            world,
            "campaign_stage_attempts",
            "id",
            first["id"],
            id=first["id"] + suffix,
            attempt=number,
            grant_id=grant["id"] + suffix,
            operation_id=None,
        )
        _clone(
            world,
            "campaign_salad_attempts",
            "attempt_id",
            first["id"],
            attempt_id=first["id"] + suffix,
            route_id=world.salad(attempt=1)["route_id"] + suffix,
        )
        copies.append(grant["id"] + suffix)
    assert _free(world) == 0
    _reconcile_absent(world)
    for grant_id in copies:  # a person's reconcile of each copy's grant
        world.env.execute("UPDATE execution_grants SET status='reconciled' WHERE id=?", grant_id)
    assert _free(world) == WIDTH
    world.tick()
    assert _free(world) == WIDTH
    assert _first(world)["status"] == "failed_permanent"


def test_an_unreconciled_unknown_keeps_its_slot_and_is_named_once_past_the_bound(tmp_path):
    from tessera_control import campaign_stuck

    world = _unknown(tmp_path)
    _cancelled(world)
    world.tick(2)
    assert _free(world) == WIDTH - 1 and world.events(NEEDS_OPERATOR_EVENT) == []
    world.runner.now = lambda: datetime.now(UTC) + timedelta(seconds=NEEDS_OPERATOR_SECONDS + 60)
    world.tick(3)
    (named,) = world.events(NEEDS_OPERATOR_EVENT)
    assert named["code"] == UNRECONCILED and named["reason"].startswith("needs operator: ")
    assert named["attempt_id"] == _first(world)["id"] and named["slot_held"] is True
    attempt = _first(world)
    assert attempt["status"] == "unknown" and attempt["settled_cents"] is None
    assert _free(world) == WIDTH - 1 and _campaign(world)["held_cents"] == HOLD
    assert world.events(SETTLED_EVENT) == []
    campaign = _campaign(world)
    with world.env.store.runner_connection() as connection:
        settings = campaign_stuck.get_settings(
            connection, campaign["org_id"], campaign["project_id"]
        )
        found = campaign_stuck.detect(
            connection, campaign["org_id"], campaign["project_id"], settings, datetime.now(UTC)
        )
    (finding,) = [f for f in found if f["subject"] == attempt["id"]]
    assert finding["code"] == "attempt_outcome_unknown"
    assert finding["evidence"]["needs_operator"] == UNRECONCILED


def _with_an_earlier_unknown(world: SaladWorld, *, reconciled: bool) -> str:
    """A second unknown attempt of the cancelled campaign whose id sorts before the first, so
    the sweep reaches it first in a pass; returns its id."""
    first = _first(world)
    grant = world.row("SELECT * FROM execution_grants WHERE id=?", first["grant_id"])
    earlier = "0-" + first["id"]
    assert earlier < first["id"]
    _clone(world, "tasks", "id", grant["task_id"], id=grant["task_id"] + "-0")
    _clone(
        world,
        "execution_grants",
        "id",
        grant["id"],
        id=grant["id"] + "-0",
        task_id=grant["task_id"] + "-0",
        **({"status": "reconciled", "reconciled_at": grant["created_at"]} if reconciled else {}),
    )
    _clone(
        world,
        "campaign_stage_attempts",
        "id",
        first["id"],
        id=earlier,
        attempt=2,
        grant_id=grant["id"] + "-0",
        operation_id=None,
    )
    _clone(
        world,
        "campaign_salad_attempts",
        "attempt_id",
        first["id"],
        attempt_id=earlier,
        route_id=world.salad(attempt=1)["route_id"] + "-0",
    )
    return earlier


@pytest.mark.parametrize(
    ("where", "error"),
    [
        ("_settle", RuntimeError("boom")),
        ("_settle", sqlite3.OperationalError("database is locked")),
        ("_held_since", sqlite3.OperationalError("database is locked")),
        ("_name_needs_operator", RuntimeError("boom")),
    ],
)
def test_one_attempt_erroring_never_stops_the_next_from_settling(
    tmp_path, monkeypatch, where, error
):
    from tessera_control import campaign_reconciled_unknown as sweep_module

    world = _unknown(tmp_path)
    _cancelled(world)
    held, free = _hold_slot_before_reconcile(world)
    earlier = _with_an_earlier_unknown(world, reconciled=where == "_settle")
    original = getattr(sweep_module, where)

    def failing(runner, row, *rest):
        if row["id"] == earlier:
            raise error
        return original(runner, row, *rest)

    monkeypatch.setattr(sweep_module, where, failing)
    _reconcile_absent(world)
    # Past the needs-operator bound, so the earlier attempt reaches every step of the pass.
    world.runner.now = lambda: datetime.now(UTC) + timedelta(seconds=NEEDS_OPERATOR_SECONDS + 60)
    actions = sweep_module.sweep(world.runner, sweep_module.SweepState())
    assert f"reconciled_unknown_settled:{_first(world)['id']}" in actions
    attempt = _first(world)
    assert attempt["status"] == "failed_permanent" and attempt["settled_cents"] == 0
    assert len(world.events(SETTLED_EVENT)) == 1
    assert (
        world.row("SELECT * FROM campaign_stage_attempts WHERE id=?", earlier)["settled_cents"]
        is None
    )


@pytest.mark.parametrize(
    "error",
    [sqlite3.OperationalError("disk I/O error"), faults.HostFault("disk_full", "OSError")],
)
def test_a_host_level_error_still_reaches_the_runner(tmp_path, monkeypatch, error):
    from tessera_control import campaign_reconciled_unknown as sweep_module

    world = _unknown(tmp_path)
    _cancelled(world)
    _reconcile_absent(world)

    def failing(runner, row, *rest):
        raise error

    monkeypatch.setattr(sweep_module, "_settle", failing)
    with pytest.raises(type(error)):
        sweep_module.sweep(world.runner, sweep_module.SweepState())
    assert _first(world)["status"] == "unknown"
