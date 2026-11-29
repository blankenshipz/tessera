"""An unknown outcome holds its stage and dependants, not the campaign (ADR 0234)."""

# ruff: noqa: F811
from __future__ import annotations

from campaign_runner_harness import World
from salad_campaign_fixture import (  # noqa: F401
    SaladWorld,
    salad_provider_reset,
    salad_spec_v2,
    salad_stage_v2,
)
from test_route_width_blocked_campaign import _stage as _salad_stage  # noqa: F401
from test_stage_failure_isolation import _spec, _stage, make_world  # noqa: F401

from tessera_control.campaign_stage_isolation import (
    BLOCKED_BOUND_SECONDS,
    STAGE_HELD_EVENT,
    UNKNOWN_HOLDS_REST_PREFIX,
)


def _hold(world: World, cid: str, key: str) -> None:
    """The stage's outcome became unknown (the runner's own entry point for it)."""
    with world.runner.store.runner_connection() as connection:
        assert world.runner._lease(connection)  # state transitions require the lease
    world.runner._stage_unknown(world.runner._load(cid), key, "test")


def _blocked_events(world: World, cid: str) -> list[dict]:
    return [
        e["payload"]
        for e in world.events_of("campaign.blocked")
        if e["payload"]["campaign_id"] == cid
    ]


def test_a_sibling_runs_while_one_stage_is_held_unknown(make_world):
    world = make_world()
    stages = [_stage(world, "a"), _stage(world, "b"), _stage(world, "c", "a")]
    cid = world.campaign(_spec(world, stages))["id"]
    _hold(world, cid, "a")
    assert world.stages(cid)["a"] == "blocked_unknown"
    assert world.status(cid) == "running"
    # While the sibling is still in flight the campaign keeps running.
    world.tick_until(lambda: world.stages(cid)["b"] == "succeeded")
    assert world.stages(cid)["c"] == "pending"
    held = [e["payload"] for e in world.events_of(STAGE_HELD_EVENT)]
    assert [(e["campaign_id"], e["stage_key"], e["dependants"]) for e in held] == [
        (cid, "a", ["c"])
    ]
    assert {a["stage_key"] for a in world.attempts(cid)} == {"b"}


def test_the_campaign_blocks_when_every_stage_left_waits_on_the_unknown(make_world):
    world = make_world()
    stages = [_stage(world, "a"), _stage(world, "b"), _stage(world, "c", "a")]
    cid = world.campaign(_spec(world, stages))["id"]
    _hold(world, cid, "a")
    world.tick_until(lambda: world.status(cid) == "blocked")
    assert world.stages(cid) == {"a": "blocked_unknown", "b": "succeeded", "c": "pending"}
    (event,) = _blocked_events(world, cid)
    assert event["needs_operator"] == UNKNOWN_HOLDS_REST_PREFIX + "a"
    assert event["needs_operator"] == "needs_operator:unknown_holds_rest:a"
    assert event["bound_seconds"] == BLOCKED_BOUND_SECONDS == 1800
    assert "c" in event["held_stages"]


def test_an_unknown_in_a_chain_with_nothing_else_blocks_at_once(make_world):
    world = make_world()
    stages = [_stage(world, "a"), _stage(world, "c", "a")]
    cid = world.campaign(_spec(world, stages))["id"]
    _hold(world, cid, "a")
    assert world.status(cid) == "blocked"
    (event,) = _blocked_events(world, cid)
    assert event["needs_operator"] == "needs_operator:unknown_holds_rest:a"
    assert not world.events_of(STAGE_HELD_EVENT)


def test_under_stop_one_unknown_blocks_the_campaign_immediately(make_world):
    world = make_world()
    stages = [_stage(world, "a"), _stage(world, "b")]
    cid = world.campaign(_spec(world, stages, on_stage_failure="stop"))["id"]
    _hold(world, cid, "a")
    assert world.status(cid) == "blocked"
    (event,) = _blocked_events(world, cid)
    assert "needs_operator" not in event and "bound_seconds" not in event
    assert not world.events_of(STAGE_HELD_EVENT)


def test_a_v1_spec_blocks_on_one_unknown_as_before(tmp_path):
    from campaign_runner_harness import stage_spec

    world = World(tmp_path)
    spec = world.env.spec()
    spec["stages"] = [stage_spec(world.env, "a"), stage_spec(world.env, "b")]
    cid = world.campaign(spec)["id"]
    _hold(world, cid, "a")
    assert world.status(cid) == "blocked"


# -- Salad: an unknown attempt in a running campaign is never leased or launched ---------


def _salad_world(tmp_path) -> SaladWorld:
    world = SaladWorld(
        tmp_path, stages=lambda env: [_salad_stage(env, "g1"), _salad_stage(env, "g2")]
    )
    inputs = {stage["key"]: stage["inputs"] for stage in world.spec["stages"]}
    world.spec = salad_spec_v2(
        world.env,
        [
            salad_stage_v2(world.env, "g1", inputs=inputs["g1"]),
            salad_stage_v2(world.env, "g2", inputs=inputs["g2"]),
        ],
    )
    return world


def _unknown(world: SaladWorld, key: str = "g1") -> None:
    world.env.execute(
        "UPDATE campaign_stage_attempts SET status='unknown' WHERE campaign_id=? AND stage_key=?",
        world.campaign_id,
        key,
    )


def _listed(world: SaladWorld) -> list[dict]:
    return world.env.store.list_salad_work(world.worker)


def test_salad_lists_an_unknown_attempt_as_blocked_and_never_one_awaiting_a_lease(tmp_path):
    world = _salad_world(tmp_path)
    world.start()
    world.tick_until(
        lambda: (
            world.row(
                "SELECT 1 FROM campaign_salad_stages WHERE stage_key='g1' AND source_id IS NOT NULL"
            )
            is not None
        )
    )
    world.assess_source("g1")
    world.tick_until_phase("awaiting_lease")
    assert [w["phase"] for w in _listed(world)] == ["awaiting_lease"]
    _unknown(world)
    assert _listed(world) == []  # an unknown attempt is never offered for a lease
    world.env.execute(
        "UPDATE campaign_stage_attempts SET status='granted' WHERE campaign_id=?",
        world.campaign_id,
    )
    world.lease_and_package()
    world.tick_until_phase("awaiting_review")
    (item,) = _listed(world)
    assert item["campaign_status"] == "running"
    _unknown(world)
    assert world.status() == "running"
    (item,) = _listed(world)
    assert item["phase"] == "awaiting_review" and item["campaign_status"] == "blocked"
