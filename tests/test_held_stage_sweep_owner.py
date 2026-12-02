"""The reconciled-unknown sweep (ADR 0233) leaves a running campaign's held stage to that
campaign's own pass (ADR 0234 ``_drive_held_unknowns``), past the owner grace and the
needs-operator bound alike."""

# ruff: noqa: F811
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from campaign_runner_harness import dump
from test_reconciled_retryable_isolation import _granted, _hold_attempt, _reconcile_retryable
from test_stage_failure_isolation import _spec, _stage, make_world  # noqa: F401

from tessera_control import campaign_reconciled_unknown as sweep_module
from tessera_control.campaign_infra_retry import INFRA_RECONCILED_RETRYABLE
from tessera_control.campaign_stage_isolation import STAGE_FAILED_EVENT

LATE = sweep_module.NEEDS_OPERATOR_SECONDS + sweep_module.OWNER_GRACE_SECONDS + 60


def _held(world) -> tuple[str, dict]:
    stages = [
        _stage(world, "a", retry={"infra_retries": 0}),
        _stage(world, "b"),
        _stage(world, "c"),
    ]
    cid = world.campaign(_spec(world, stages))["id"]
    attempt = _granted(world, cid, "a")
    _hold_attempt(world, cid, attempt)
    assert world.status(cid) == "running" and world.stages(cid)["a"] == "blocked_unknown"
    return cid, attempt


def _sweep_late(world) -> list[str]:
    real = world.runner.now
    world.runner.now = lambda: datetime.now(UTC) + timedelta(seconds=LATE)
    try:
        with world.runner.store.runner_connection() as connection:
            assert world.runner._lease(connection)
        return sweep_module.sweep(world.runner, sweep_module.SweepState())
    finally:
        world.runner.now = real


def _attempt_a(world, cid: str) -> dict:
    (found,) = [a for a in world.attempts(cid) if a["stage_key"] == "a"]
    return found


def test_the_sweep_never_settles_a_running_campaigns_held_stage(make_world):
    world = make_world()
    cid, attempt = _held(world)
    _reconcile_retryable(world, cid, attempt)
    world.env.execute(
        "UPDATE execution_grants SET reconciled_at=? WHERE id=?",
        datetime.now(UTC).isoformat(),
        attempt["grant_id"],
    )
    assert _sweep_late(world) == []
    held = _attempt_a(world, cid)
    assert held["status"] == "unknown" and held["settled_cents"] is None
    assert world.events_of(sweep_module.SETTLED_EVENT) == []
    # The campaign's own pass then fails only that stage (ADR 0234), not the sweep's settle.
    world.tick_all(cid)
    assert world.stages(cid) == {"a": "failed", "b": "succeeded", "c": "succeeded"}, dump(
        world, cid
    )
    failed = [e["payload"] for e in world.events_of(STAGE_FAILED_EVENT)]
    assert [(e["stage_key"], e["reason"]) for e in failed] == [("a", INFRA_RECONCILED_RETRYABLE)]
    assert world.events_of(sweep_module.SETTLED_EVENT) == []


def test_the_sweep_never_names_a_running_campaigns_unreconciled_held_stage(make_world):
    world = make_world()
    cid, _ = _held(world)
    assert _sweep_late(world) == []
    assert world.events_of(sweep_module.NEEDS_OPERATOR_EVENT) == []
    assert _attempt_a(world, cid)["status"] == "unknown"


def test_a_cancel_requested_campaigns_held_stage_is_still_the_sweeps_after_the_grace():
    # Negative check: only a forward-legal (running/stopping) campaign's pass owns its held stage.
    row = {
        "campaign_status": "cancel_requested",
        "status": "unknown",
        "stage_status": "blocked_unknown",
        "grant_reconciled_at": datetime.now(UTC).isoformat(),
    }
    late = datetime.now(UTC) + timedelta(seconds=LATE)
    assert sweep_module._owned(None, row, late) is False
    for status in ("running", "stopping"):
        assert sweep_module._owned(None, {**row, "campaign_status": status}, late) is True
    # A finished stage of a running campaign is still taken once the grace has passed.
    assert (
        sweep_module._owned(
            None, {**row, "campaign_status": "running", "stage_status": "failed"}, late
        )
        is False
    )
