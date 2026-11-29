"""A reservation beside an unknown attempt waits; it is never a budget refusal (ADR 0234)."""

# ruff: noqa: F811
from __future__ import annotations

from test_stage_failure_isolation import _spec, _stage, make_world  # noqa: F401

from tessera_control.campaign_stage_isolation import RESERVATION_WAITING_EVENT


def _setup(world, **top):
    stages = [_stage(world, "a", max_exposure_cents=2), _stage(world, "b", max_exposure_cents=2)]
    cid = world.campaign(_spec(world, stages, **top))["id"]
    ctx = world.runner._load(cid)
    with world.runner.store.runner_connection() as connection:
        assert world.runner._lease(connection)  # state transitions require the lease
    return cid, ctx


def _unknown_a(world, cid, *, held: bool) -> None:
    """Stage a has an attempt whose outcome is unknown; ``held`` is the runner having marked the
    stage ``blocked_unknown`` (what a pass does next under ``continue``)."""
    assert world.runner._reserve(world.runner._load(cid), "a") is True
    world.env.execute(
        "UPDATE campaign_stage_attempts SET status='unknown' WHERE campaign_id=? AND stage_key='a'",
        cid,
    )
    if held:
        world.env.execute(
            "UPDATE campaign_stages SET status='blocked_unknown' "
            "WHERE campaign_id=? AND stage_key='a'",
            cid,
        )


def _waiting(world, cid) -> list[dict]:
    return [
        e["payload"]
        for e in world.events_of(RESERVATION_WAITING_EVENT)
        if e["payload"]["campaign_id"] == cid
    ]


def _assert_waited(world, cid) -> None:
    assert [a["stage_key"] for a in world.attempts(cid)] == ["a"]  # no attempt for b
    assert world.stages(cid)["b"] == "pending"
    assert world.status(cid) == "running"
    assert world.row("SELECT stop_reason FROM campaigns WHERE id=?", cid)["stop_reason"] is None
    assert not world.events_of("campaign.stage_refused")
    (event,) = _waiting(world, cid)
    assert event["stage_key"] == "b" and event["reason"] == "unknown_attempt"
    assert any(a.startswith("reserve_waiting:b:unknown_attempt") for a in world.runner._actions)


def test_a_reservation_waits_while_the_unknown_stage_is_not_yet_held(make_world):
    world = make_world()
    cid, ctx = _setup(world)
    _unknown_a(world, cid, held=False)
    assert world.runner._reserve(ctx, "b") is False
    _assert_waited(world, cid)
    # Reconciled (the attempt is settled), the reservation goes through.
    world.env.execute(
        "UPDATE campaign_stage_attempts SET status='failed_permanent', settled_cents=0 "
        "WHERE campaign_id=? AND stage_key='a'",
        cid,
    )
    assert world.runner._reserve(ctx, "b") is True
    assert {a["stage_key"] for a in world.attempts(cid)} == {"a", "b"}


def test_under_stop_a_held_unknown_still_makes_the_reservation_wait(make_world):
    world = make_world()
    cid, ctx = _setup(world, on_stage_failure="stop")
    _unknown_a(world, cid, held=True)
    assert world.runner._reserve(ctx, "b") is False
    _assert_waited(world, cid)


def test_under_continue_a_stage_held_alone_lets_the_sibling_reserve(make_world):
    world = make_world()
    cid, ctx = _setup(world)
    _unknown_a(world, cid, held=True)
    assert world.runner._reserve(ctx, "b") is True
    assert {a["stage_key"] for a in world.attempts(cid)} == {"a", "b"}
    assert not _waiting(world, cid)
    assert not world.events_of("campaign.stage_refused")


def test_an_unknown_attempt_with_the_cap_over_waits_for_its_settlement(make_world):
    world = make_world()
    stages = [_stage(world, "a", max_exposure_cents=6), _stage(world, "b", max_exposure_cents=6)]
    cid = world.campaign(_spec(world, stages))["id"]
    ctx = world.runner._load(cid)
    with world.runner.store.runner_connection() as connection:
        assert world.runner._lease(connection)
    assert world.runner._reserve(ctx, "a") is True
    world.env.execute(
        "UPDATE campaign_stage_attempts SET status='unknown' WHERE campaign_id=?", cid
    )
    world.env.execute("UPDATE campaign_stages SET status='blocked_unknown' WHERE stage_key='a'")
    assert world.runner._reserve(ctx, "b") is False  # 6 + 6 > 10 while a's outcome is unknown
    (event,) = _waiting(world, cid)
    assert event["reason"] == "unknown_attempt_cap"
    assert not world.events_of("campaign.stage_refused")
    assert world.row("SELECT stop_reason FROM campaigns WHERE id=?", cid)["stop_reason"] is None


def test_a_real_cap_overrun_with_every_outcome_known_is_still_refused_budget(make_world):
    world = make_world()
    stages = [_stage(world, "a", max_exposure_cents=6), _stage(world, "b", max_exposure_cents=6)]
    cid = world.campaign(_spec(world, stages))["id"]
    ctx = world.runner._load(cid)
    with world.runner.store.runner_connection() as connection:
        assert world.runner._lease(connection)
    assert world.runner._reserve(ctx, "a") is True
    assert world.runner._reserve(ctx, "b") is False
    refused = [a for a in world.attempts(cid) if a["stage_key"] == "b"]
    assert [a["status"] for a in refused] == ["refused_budget"]
    assert refused[0]["failure_class"] == "budget_refused"
    assert world.stages(cid)["b"] == "refused_budget"
    assert world.row("SELECT stop_reason FROM campaigns WHERE id=?", cid)["stop_reason"] == (
        "budget_refused:b"
    )
    assert not _waiting(world, cid)
