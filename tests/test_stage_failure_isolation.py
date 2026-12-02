"""Stage-failure isolation (ADR 0234): one failed stage holds only its dependants."""

from __future__ import annotations

import pytest
from campaign_runner_harness import IMAGE, World, dump, stage_spec
from provider_trust_fixture import DERIVED, install_trust
from test_campaign_placement import NEAR, _register

from tessera_control import campaign_provider_worker as worker  # noqa: F401
from tessera_control.campaign_models import parse_spec
from tessera_control.campaign_providers import unregister_provider
from tessera_control.campaign_runner import CampaignRunner
from tessera_control.campaign_stage_isolation import STAGE_FAILED_EVENT
from tessera_control.campaign_steps import StepFailed
from tessera_control.provider_trust import record_policy
from tessera_control.store import StoreError, _connect, canonical_digest, utc_now


@pytest.fixture
def make_world(tmp_path):
    """A World whose v2 stages run on one registered provider (``NEAR``) with room for four."""
    made: list[str] = []

    def make() -> World:
        world = World(tmp_path)
        env = world.env
        _register(NEAR, env.worker["id"], 4)
        made.append(NEAR)
        policy = install_trust({NEAR: (DERIVED, [env.worker["id"]])})
        connection = _connect(env.state / "tessera.sqlite3")
        try:
            with connection:
                record_policy(connection, policy, "operator", utc_now())
        finally:
            connection.close()
        env.execute("UPDATE execution_project_limits SET max_concurrency=4")
        return world

    yield make
    for provider_id in made:
        unregister_provider(provider_id)


def _stage(world: World, key: str, *upstream: str, **extra) -> dict:
    """A v2 stage (provider and runtime, named outputs) reading the given stages' results."""
    code = stage_spec(world.env, key)["inputs"][0]
    inputs = [
        {"kind": "stage", "name": f"up_{name}", "stage": name, "outputs": ["result"]}
        for name in upstream
    ]
    return {
        "key": key,
        "provider": NEAR,
        "runtime": "docker-cpu-v1",
        "image": IMAGE,
        "argv": ["python", "-c", "print(1)"],
        "outputs": [{"name": "result", "path": "data.json", "kind": "metrics", "max_bytes": 1024}],
        "max_duration_seconds": 60,
        "inputs": [code, *inputs],
        **extra,
    }


def _spec(world: World, stages: list[dict], **top) -> dict:
    return {
        "version": 2,
        "name": "isolation",
        "budget_cap_cents": 10,
        "deadline_seconds": 3600,
        "stages": stages,
        **top,
    }


def _fail(monkeypatch, key: str) -> None:
    original = CampaignRunner._place_and_reserve

    def refusing(self, ctx, stage_key, **kwargs):
        if stage_key == key:
            raise StepFailed("issue_grant", "step_refused", "synthetic")
        return original(self, ctx, stage_key, **kwargs)

    monkeypatch.setattr(CampaignRunner, "_place_and_reserve", refusing)


def _stop_reason(world: World, cid: str):
    return world.row("SELECT stop_reason FROM campaigns WHERE id=?", cid)["stop_reason"]


def _failed_events(world: World, cid: str) -> list[dict]:
    return [
        e["payload"]
        for e in world.events_of(STAGE_FAILED_EVENT)
        if e["payload"]["campaign_id"] == cid
    ]


def test_independent_stages_run_on_when_the_first_fails(make_world, monkeypatch):
    world = make_world()
    cid = world.campaign(_spec(world, [_stage(world, k) for k in ("a", "b", "c")]))["id"]
    _fail(monkeypatch, "a")
    world.tick_all(cid)
    assert world.status(cid) == "failed", dump(world, cid)
    assert world.stages(cid) == {"a": "failed", "b": "succeeded", "c": "succeeded"}
    # No fail-fast stop while the siblings ran; the finished campaign names its first failure.
    assert _stop_reason(world, cid) == "stage_failed:a:step_failed:issue_grant:step_refused"
    events = _failed_events(world, cid)
    assert [e["stage_key"] for e in events] == ["a"]
    assert events[0]["on_stage_failure"] == "continue"


def test_a_dependant_of_the_failed_stage_is_skipped_but_siblings_run(make_world, monkeypatch):
    world = make_world()
    stages = [
        _stage(world, "s1"),
        _stage(world, "s2"),
        _stage(world, "s3", "s1", "s2"),
    ]
    cid = world.campaign(_spec(world, stages))["id"]
    _fail(monkeypatch, "s1")
    world.tick_all(cid)
    assert world.stages(cid) == {"s1": "failed", "s2": "succeeded", "s3": "skipped"}
    assert _failed_events(world, cid)[0]["dependants"] == ["s3"]


def test_campaign_level_stop_keeps_fail_fast(make_world, monkeypatch):
    world = make_world()
    stages = [_stage(world, k) for k in "abc"]
    cid = world.campaign(_spec(world, stages, on_stage_failure="stop"))["id"]
    _fail(monkeypatch, "a")
    world.tick_all(cid)
    assert _stop_reason(world, cid).startswith("stage_failed:a:")
    assert world.stages(cid) == {"a": "failed", "b": "skipped", "c": "skipped"}
    assert world.status(cid) == "failed"
    assert not _failed_events(world, cid)


def test_a_stage_override_to_stop_wins_over_a_continue_campaign(make_world, monkeypatch):
    world = make_world()
    stages = [_stage(world, "a", on_stage_failure="stop"), _stage(world, "b")]
    cid = world.campaign(_spec(world, stages, on_stage_failure="continue"))["id"]
    _fail(monkeypatch, "a")
    world.tick_all(cid)
    assert _stop_reason(world, cid).startswith("stage_failed:a:")
    assert not _failed_events(world, cid)


def test_a_v1_spec_defaults_to_stop(make_world, monkeypatch):
    world = make_world()
    env = world.env
    spec = env.spec()
    spec["stages"] = [stage_spec(env, "a"), stage_spec(env, "b")]
    cid = world.campaign(spec)["id"]
    _fail(monkeypatch, "a")
    world.tick_all(cid)
    assert _stop_reason(world, cid).startswith("stage_failed:a:")


def test_an_invalid_policy_is_refused_at_submit(make_world):
    world = make_world()
    spec = _spec(world, [_stage(world, "a")], on_stage_failure="sometimes")
    body = {"spec": spec}
    with pytest.raises(StoreError, match="Invalid campaign request"):
        world.env.store.submit_campaign(
            world.env.owner, world.env.project["id"], "bad-1", canonical_digest(body), body
        )


def test_an_absent_policy_is_absent_from_the_serialized_spec(make_world):
    world = make_world()
    spec = _spec(world, [_stage(world, "a")])
    assert "on_stage_failure" not in parse_spec(spec).model_dump(mode="json")
    stage = parse_spec(spec).model_dump(mode="json")["stages"][0]
    assert "on_stage_failure" not in stage
    spec["on_stage_failure"] = "stop"
    assert parse_spec(spec).model_dump(mode="json")["on_stage_failure"] == "stop"
