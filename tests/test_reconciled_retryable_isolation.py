"""A held stage reconciled as retryable, the concurrency limit and the stuck remedy (ADR 0234)."""

# ruff: noqa: F811
from __future__ import annotations

from campaign_runner_harness import World, dump
from test_stage_failure_isolation import _spec, _stage, make_world  # noqa: F401

from tessera_control.campaign_infra_retry import (
    INFRA_RECONCILED_RETRYABLE,
    RETRYABLE_RECONCILE_EVENT,
)
from tessera_control.campaign_stage_isolation import STAGE_FAILED_EVENT
from tessera_control.campaign_stuck import CODES


def _granted(world: World, cid: str, key: str) -> dict:
    world.tick_until(
        lambda: any(
            a["stage_key"] == key and a["grant_id"] is not None for a in world.attempts(cid)
        ),
        worker=False,
    )
    return next(a for a in world.attempts(cid) if a["stage_key"] == key)


def _hold_attempt(world: World, cid: str, attempt: dict) -> None:
    """The attempt's outcome became unknown and its stage is held (the runner's entry point)."""
    world.env.execute(
        "UPDATE campaign_stage_attempts SET status='unknown' WHERE id=?", attempt["id"]
    )
    with world.runner.store.runner_connection() as connection:
        assert world.runner._lease(connection)
    world.runner._stage_unknown(world.runner._load(cid), attempt["stage_key"], "test")


def _reconcile_retryable(world: World, cid: str, attempt: dict) -> None:
    """A person reconciled the grant as retryable infrastructure, at zero."""
    world.env.execute(
        "UPDATE execution_grants SET status='reconciled', settlement_cents=0 WHERE id=?",
        attempt["grant_id"],
    )
    campaign = world.runner._load(cid).campaign
    with world.runner.store.runner_connection() as connection:
        world.runner.store.record_runner_event(
            connection,
            campaign,
            RETRYABLE_RECONCILE_EVENT,
            {"grant_id": attempt["grant_id"]},
        )


def _three(world: World, **top) -> str:
    stages = [
        _stage(world, "a", retry={"infra_retries": 0}),
        _stage(world, "b"),
        _stage(world, "c"),
    ]
    return world.campaign(_spec(world, stages, **top))["id"]


def _stop_reason(world: World, cid: str) -> str | None:
    return world.row("SELECT stop_reason FROM campaigns WHERE id=?", cid)["stop_reason"]


def test_under_continue_a_held_stage_reconciled_retryable_fails_only_itself(make_world):
    world = make_world()
    cid = _three(world)
    attempt = _granted(world, cid, "a")
    _hold_attempt(world, cid, attempt)
    assert world.status(cid) == "running"
    _reconcile_retryable(world, cid, attempt)
    world.tick_all(cid)
    assert world.stages(cid) == {"a": "failed", "b": "succeeded", "c": "succeeded"}, dump(
        world, cid
    )
    assert world.status(cid) == "failed"
    (settled,) = [a for a in world.attempts(cid) if a["stage_key"] == "a"]
    assert settled["status"] == "failed_permanent"
    assert settled["failure_class"] == INFRA_RECONCILED_RETRYABLE
    failed = [e["payload"] for e in world.events_of(STAGE_FAILED_EVENT)]
    assert [(e["stage_key"], e["reason"]) for e in failed] == [("a", INFRA_RECONCILED_RETRYABLE)]
    # The terminal reason is the stage failure, set when the campaign ended, not a fail-fast stop
    # that skipped the siblings.
    assert _stop_reason(world, cid) == f"stage_failed:a:{INFRA_RECONCILED_RETRYABLE}"


def test_under_stop_a_reconciled_retryable_failure_keeps_the_fail_fast_stop(make_world):
    world = make_world()
    cid = _three(world, on_stage_failure="stop")
    attempt = _granted(world, cid, "a")
    _hold_attempt(world, cid, attempt)
    assert world.status(cid) == "blocked"
    _reconcile_retryable(world, cid, attempt)
    world.tick_until(lambda: world.stages(cid)["a"] == "failed")
    assert _stop_reason(world, cid) == f"stage_failed:a:{INFRA_RECONCILED_RETRYABLE}"
    assert not world.events_of(STAGE_FAILED_EVENT)


def test_a_held_unknown_attempt_counts_toward_max_concurrent_stages(make_world):
    world = make_world()
    stages = [_stage(world, "a"), _stage(world, "b")]
    cid = world.campaign(_spec(world, stages))["id"]
    world.env.execute(
        "INSERT INTO campaign_steering (campaign_id, org_id, project_id, max_concurrent_stages,"
        " updated_at) SELECT id, org_id, project_id, 1, created_at FROM campaigns WHERE id=?",
        cid,
    )
    attempt = _granted(world, cid, "a")
    _hold_attempt(world, cid, attempt)
    for _ in range(5):
        world.runner.tick()
        world.poller.run(max_cycles=1)
    assert {a["stage_key"] for a in world.attempts(cid)} == {"a"}, dump(world, cid)
    waits = [e["payload"] for e in world.events_of("campaign.stage_waiting_concurrency")]
    assert any(e["stage_key"] == "b" for e in waits)
    # Once the held attempt settles, B reserves.
    world.env.execute(
        "UPDATE execution_grants SET status='reconciled', settlement_cents=0 WHERE id=?",
        attempt["grant_id"],
    )
    world.tick_until(lambda: any(a["stage_key"] == "b" for a in world.attempts(cid)))


def test_blocked_past_bound_suggests_reconcile_or_campaign_cancel_not_stage_cancel():
    action = CODES["blocked_past_bound"]
    assert action == "reconcile_the_named_unknown_attempt_or_cancel_the_campaign"
    assert "stage" not in action
