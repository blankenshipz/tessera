"""A lineage edge that would close a cycle never costs a stage that already ran.

Real stores, runner and a fake worker on temporary state. Nodes are content-addressed, so an
output that passes one input through unchanged is that input's node; its edge to a second input
derived from the first would close a loop. The runner skips that edge, records one
``campaign.lineage_cycle_skipped`` event and lets the stage succeed. A person posting the same
edge is still refused.
"""

from __future__ import annotations

import hashlib
import json

import pytest
from campaign_runner_harness import World, dump, stage_spec

from tessera_control import campaign_bookkeeping_hold as bookkeeping
from tessera_control import campaign_runner
from tessera_control.artifact_lineage import ArtifactLineageStore
from tessera_control.campaign_delegation import CAMPAIGN_DELEGATION_KEY
from tessera_control.campaign_receipt_read import load_verified_receipt
from tessera_control.campaign_runner import CampaignRunner
from tessera_control.receipt_agent_view import agent_receipt
from tessera_control.store import Conflict

SKIPPED = "campaign.lineage_cycle_skipped"
X, Y, Z, W = (json.dumps({"score": n}) for n in (1, 2, 3, 4))


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _up(stage: str, *paths: str) -> dict:
    return {"kind": "stage", "name": stage, "stage": stage, "paths": list(paths or ["data.json"])}


def _start(world: World, stages: list[dict], scenarios: list[dict[str, str]]) -> str:
    spec = world.env.spec()
    spec["stages"] = stages
    world.scenarios = [(0, outputs) for outputs in scenarios]
    return world.campaign(spec)["id"]


def _cycle_campaign(world: World) -> str:
    """raw writes X; derive reads X and writes Y; prep reads both, passes X through and writes
    Z; train depends on prep. The refused edge is X -> Y, prep's first edge."""
    env = world.env
    return _start(
        world,
        [
            stage_spec(env, "raw"),
            stage_spec(env, "derive", inputs=[_up("raw")]),
            stage_spec(
                env,
                "prep",
                inputs=[_up("raw"), _up("derive")],
                output_paths=["data.json", "extra.json"],
            ),
            stage_spec(env, "train", inputs=[_up("prep", "data.json", "extra.json")]),
        ],
        [{"data.json": X}, {"data.json": Y}, {"data.json": X, "extra.json": Z}, {"data.json": W}],
    )


def _race_campaign(world: World) -> str:
    """raw writes unrelated X and Y; prep reads both and passes X through. Its edge X -> Y is
    legal until another writer records Y -> X."""
    env = world.env
    return _start(
        world,
        [
            stage_spec(env, "raw", output_paths=["a.json", "b.json"]),
            stage_spec(env, "prep", inputs=[_up("raw", "a.json", "b.json")]),
            stage_spec(env, "train", inputs=[_up("prep")]),
        ],
        [{"a.json": X, "b.json": Y}, {"data.json": X}, {"data.json": W}],
    )


def _nodes(world: World) -> dict[str, str]:
    return {r["id"]: r["sha256"] for r in world.env.query("SELECT * FROM artifact_lineage_nodes")}


def _edges(world: World) -> list[tuple[str, str]]:
    """Every stored edge as (child sha256, parent sha256)."""
    nodes = _nodes(world)
    return [
        (nodes[r["child_node_id"]], nodes[r["parent_node_id"]])
        for r in world.env.query("SELECT * FROM artifact_lineage_edges")
    ]


def _assert_acyclic(edges: list[tuple[str, str]]) -> None:
    remaining = set(edges)
    while remaining:
        children = {child for child, _ in remaining}
        leaves = {edge for edge in remaining if edge[1] not in children}
        assert leaves, f"cycle in {remaining}"
        remaining -= leaves


def _edge_intents(world: World, cid: str, stage: str) -> list[tuple[int, str]]:
    return [
        (r["ordinal"], r["status"])
        for r in world.env.query(
            "SELECT ordinal, status FROM campaign_step_intents WHERE campaign_id=? "
            "AND stage_key=? AND step='record_lineage_edge' ORDER BY ordinal",
            cid,
            stage,
        )
    ]


def _assert_succeeded(world: World, cid: str) -> None:
    assert world.status(cid) == "succeeded", dump(world, cid)
    assert set(world.stages(cid).values()) == {"succeeded"}
    assert {a["status"] for a in world.attempts(cid)} == {"succeeded"}


def _assert_one_warning(world: World, cid: str, stage: str) -> None:
    (event,) = world.events_of(SKIPPED)
    nodes = {sha: node for node, sha in _nodes(world).items()}
    assert event["payload"] == {
        "campaign_id": cid,
        "stage_key": stage,
        "attempt": 1,
        "child_node_id": nodes[_sha(X)],
        "parent_node_id": nodes[_sha(Y)],
        "relation": "derived_from",
        "code": "lineage_cycle_skipped",
        "child_sha256": _sha(X),
        "parent_sha256": _sha(Y),
    }


def _receipt(world: World, cid: str) -> dict:
    """The stored terminal receipt, read as every reader does (its digest is verified)."""
    with world.env.store.runner_read() as connection:
        verified = load_verified_receipt(connection, cid)
    assert verified is not None
    return verified.receipt


def _receipt_warnings(receipt: dict) -> dict[tuple[str, int], list[dict]]:
    """``lineage_warnings`` of every attempt entry that has the key."""
    attempts = [(s["stage_key"], a) for s in receipt["stages"] for a in s["attempts"]]
    assert attempts
    return {
        (stage, a["attempt"]): a["lineage_warnings"]
        for stage, a in attempts
        if "lineage_warnings" in a
    }


def _human_edge(world: World, child: str, parent: str, key: str) -> tuple[int, dict]:
    nodes = {sha: node for node, sha in _nodes(world).items()}
    return ArtifactLineageStore(world.env.state).record_edge(
        world.env.human(),
        world.row("SELECT project_id FROM campaigns")["project_id"],
        key,
        {
            "child_node_id": nodes[child],
            "parent_node_id": nodes[parent],
            "relation": "derived_from",
            "rationale": "recorded by a person",
        },
    )


def _race(monkeypatch, world: World) -> list[str]:
    """Another writer records Y -> X between the runner's check and its X -> Y write."""
    original = ArtifactLineageStore.record_edge
    raced: list[str] = []

    def racing(self, principal, project_id, key, payload):
        if CAMPAIGN_DELEGATION_KEY in principal:
            nodes = _nodes(world)
            pair = (nodes[payload["child_node_id"]], nodes[payload["parent_node_id"]])
            if pair == (_sha(X), _sha(Y)):
                if not raced:
                    _human_edge(world, _sha(Y), _sha(X), "race-edge")
                raced.append(key)
        return original(self, principal, project_id, key, payload)

    monkeypatch.setattr(ArtifactLineageStore, "record_edge", racing)
    return raced


def test_a_pass_through_with_a_derived_second_input_succeeds_with_one_warning(tmp_path):
    world = World(tmp_path)
    cid = _cycle_campaign(world)
    world.tick_all(cid)
    _assert_succeeded(world, cid)
    assert len(world.worker_runs) == 4  # every stage ran once, train included
    edges = _edges(world)
    assert (_sha(Y), _sha(X)) in edges and (_sha(X), _sha(Y)) not in edges
    assert {(_sha(Z), _sha(X)), (_sha(Z), _sha(Y))} <= set(edges)
    assert (_sha(X), _sha(X)) not in edges  # the pass-through is the same artifact
    _assert_acyclic(edges)
    _assert_one_warning(world, cid, "prep")
    # The receipt carries it on prep's attempt only, for a person and for an agent.
    nodes = {sha: node for node, sha in _nodes(world).items()}
    receipt = _receipt(world, cid)
    expected = {
        ("prep", 1): [
            {
                "code": "lineage_cycle_skipped",
                "relation": "derived_from",
                "child_node_id": nodes[_sha(X)],
                "parent_node_id": nodes[_sha(Y)],
                "child_sha256": _sha(X),
                "parent_sha256": _sha(Y),
            }
        ]
    }
    assert _receipt_warnings(receipt) == expected
    assert _receipt_warnings(agent_receipt(receipt)[0]) == expected
    # The skipped edge keeps its slot (0) and writes no intent; the others keep theirs.
    assert _edge_intents(world, cid, "prep") == [(1, "done"), (2, "done")]
    # Success and the output index committed together.
    outputs = world.env.query(
        "SELECT sha256 FROM campaign_stage_io WHERE campaign_id=? AND stage_key='prep' "
        "AND direction='output'",
        cid,
    )
    assert {r["sha256"] for r in outputs} == {_sha(X), _sha(Z)}
    assert world.events_of(bookkeeping.HELD_EVENT) == []
    assert world.events_of("campaign.step_failed") == []


def test_ordinary_lineage_still_records_every_edge_without_a_warning(tmp_path):
    world = World(tmp_path)
    env = world.env
    cid = _start(
        world,
        [
            stage_spec(env, "raw", output_paths=["a.json", "b.json"]),
            stage_spec(
                env,
                "prep",
                inputs=[_up("raw", "a.json", "b.json")],
                output_paths=["data.json", "extra.json"],
            ),
        ],
        [{"a.json": X, "b.json": Y}, {"data.json": Z, "extra.json": W}],
    )
    world.tick_all(cid)
    _assert_succeeded(world, cid)
    expected = {(_sha(c), _sha(p)) for c in (Z, W) for p in (X, Y)}
    code = env.snapshot_digest
    assert sorted(_edges(world)) == sorted(expected | {(_sha(X), code), (_sha(Y), code)})
    assert _edge_intents(world, cid, "prep") == [(n, "done") for n in range(4)]
    assert world.events_of(SKIPPED) == []
    assert _receipt_warnings(_receipt(world, cid)) == {}


def test_a_plain_pass_through_records_no_edge_and_no_warning(tmp_path):
    world = World(tmp_path)
    env = world.env
    cid = _start(
        world,
        [stage_spec(env, "raw"), stage_spec(env, "copy", inputs=[_up("raw")])],
        [{"data.json": X}, {"data.json": X}],
    )
    world.tick_all(cid)
    _assert_succeeded(world, cid)
    assert _edges(world) == [(_sha(X), env.snapshot_digest)]
    assert _edge_intents(world, cid, "copy") == []
    assert world.events_of(SKIPPED) == []
    assert _receipt_warnings(_receipt(world, cid)) == {}


def test_a_crash_between_the_skip_and_success_replays_without_a_second_warning(
    tmp_path, monkeypatch
):
    class Crash(BaseException):
        """The process dies; nothing in the runner may handle it."""

    world = World(tmp_path)
    cid = _cycle_campaign(world)
    original = campaign_runner.write_io
    crashes: list[str] = []

    def crashing(connection, campaign, key, attempt_id, direction, *args):
        if (key, direction) == ("prep", "output") and len(crashes) < 2:
            crashes.append(key)
            raise Crash
        return original(connection, campaign, key, attempt_id, direction, *args)

    monkeypatch.setattr(campaign_runner, "write_io", crashing)
    for _ in range(2):
        with pytest.raises(Crash):
            world.tick_all(cid)
        # The warning is durable, the success rolled back with the output index.
        _assert_one_warning(world, cid, "prep")
        assert world.stages(cid)["prep"] == "running"
        assert _edge_intents(world, cid, "prep") == [(1, "done"), (2, "done")]
        edges = _edges(world)
        world.restart_runner()
    world.tick_all(cid)
    _assert_succeeded(world, cid)
    _assert_one_warning(world, cid, "prep")
    assert _edge_intents(world, cid, "prep") == [(1, "done"), (2, "done")]
    assert set(edges) <= set(_edges(world))
    assert len(_edges(world)) == len(set(_edges(world)))


@pytest.mark.parametrize("verified", [True, False])
def test_an_edge_that_becomes_cyclic_after_the_check_does_not_fail_the_stage(
    tmp_path, monkeypatch, verified
):
    """Verified runs would hold the refused step (ADR 0237), others fail it: both are skipped."""
    world = World(tmp_path)
    cid = _race_campaign(world)
    if not verified:
        monkeypatch.setattr(CampaignRunner, "_verified_hold", lambda *_: lambda: False)
    raced = _race(monkeypatch, world)
    world.tick_all(cid)
    _assert_succeeded(world, cid)
    assert raced
    edges = _edges(world)
    assert (_sha(Y), _sha(X)) in edges and (_sha(X), _sha(Y)) not in edges
    _assert_acyclic(edges)
    _assert_one_warning(world, cid, "prep")
    # No pending intent is left to be replayed, reported as held or waited for.
    assert {status for _, status in _edge_intents(world, cid, "prep")} == {
        "abandoned" if verified else "failed"
    }
    assert world.events_of(bookkeeping.HELD_EVENT) == []


@pytest.mark.parametrize("verified", [True, False])
def test_a_crash_after_a_raced_refusal_still_skips_on_replay(tmp_path, monkeypatch, verified):
    """The refusal is committed but the process dies before the skip is recorded."""

    class Crash(BaseException):
        pass

    world = World(tmp_path)
    cid = _race_campaign(world)
    if not verified:
        monkeypatch.setattr(CampaignRunner, "_verified_hold", lambda *_: lambda: False)
    _race(monkeypatch, world)
    original = CampaignRunner._skip_cyclic_edge
    crashed: list[bool] = []

    def crashing(self, *args, **kwargs):
        if not crashed and world.row(
            "SELECT 1 FROM campaign_step_intents WHERE stage_key='prep' "
            "AND step='record_lineage_edge' AND error_class IS NOT NULL"
        ):
            crashed.append(True)
            raise Crash
        return original(self, *args, **kwargs)

    monkeypatch.setattr(CampaignRunner, "_skip_cyclic_edge", crashing)
    with pytest.raises(Crash):
        world.tick_all(cid)
    assert world.events_of(SKIPPED) == []
    world.restart_runner()
    world.tick_all(cid)
    _assert_succeeded(world, cid)
    _assert_one_warning(world, cid, "prep")
    assert "pending" not in {status for _, status in _edge_intents(world, cid, "prep")}


def test_a_stage_already_held_on_a_cycle_by_an_earlier_build_completes(tmp_path, monkeypatch):
    world = World(tmp_path)
    clock = [1000.0]
    world.runner.steps.monotonic = lambda: clock[0]
    cid = _cycle_campaign(world)
    with monkeypatch.context() as earlier:
        # The earlier build had no skip: the cycle is refused and the verified run held.
        earlier.setattr(CampaignRunner, "_skip_cyclic_edge", lambda *_a, **_k: False)
        for _ in range(200):
            world.runner.tick()
            world.poller.run(max_cycles=1)
            clock[0] += bookkeeping.MAX_HELD_BACKOFF_SECONDS + 1
            if world.events_of(bookkeeping.NEEDS_OPERATOR_EVENT):
                break
        assert world.events_of(bookkeeping.NEEDS_OPERATOR_EVENT), dump(world, cid)
        assert world.stages(cid)["prep"] == "running"
        assert world.stages(cid)["train"] == "pending"
    world.restart_runner()
    world.tick_all(cid)
    _assert_succeeded(world, cid)
    _assert_one_warning(world, cid, "prep")
    assert "pending" not in {status for _, status in _edge_intents(world, cid, "prep")}


def test_an_unrelated_edge_refusal_is_still_held_and_not_skipped(tmp_path, monkeypatch):
    world = World(tmp_path)
    cid = _race_campaign(world)
    original = ArtifactLineageStore.record_edge

    def refusing(self, principal, *args):
        if CAMPAIGN_DELEGATION_KEY in principal:
            raise Conflict("synthetic refusal")
        return original(self, principal, *args)

    monkeypatch.setattr(ArtifactLineageStore, "record_edge", refusing)
    world.tick_until(lambda: world.events_of(bookkeeping.HELD_EVENT))
    assert world.stages(cid)["raw"] == "running"
    assert world.events_of(SKIPPED) == []


def test_a_person_posting_the_cyclic_edge_is_still_refused(tmp_path):
    world = World(tmp_path)
    cid = _cycle_campaign(world)
    world.tick_all(cid)
    before = _edges(world)
    with pytest.raises(Conflict, match="would create a cycle"):
        _human_edge(world, _sha(X), _sha(Y), "human-cycle")
    # Through intermediate nodes as well: train's output W reaches X through Z.
    with pytest.raises(Conflict, match="would create a cycle"):
        _human_edge(world, _sha(X), _sha(W), "human-long-cycle")
    assert _edges(world) == before
    assert len(world.events_of(SKIPPED)) == 1  # only the runner's own skip


def test_a_rerun_with_identical_bytes_repeats_no_edge_and_no_warning(tmp_path):
    world = World(tmp_path)
    env = world.env
    stages = [stage_spec(env, "raw"), stage_spec(env, "derive", inputs=[_up("raw")])]
    outputs = [{"data.json": X}, {"data.json": Y}]
    first = _start(world, stages, outputs)
    world.tick_all(first)
    edges = _edges(world)
    assert (_sha(Y), _sha(X)) in edges
    env.execute("UPDATE snapshot_releases SET status='revoked'")
    # A new campaign in the project (its submit key differs with the spec's name).
    second = _start(world, stages, outputs)
    assert second != first
    world.tick_all(second)
    _assert_succeeded(world, second)
    assert _edges(world) == edges
    assert _edge_intents(world, second, "derive") == []
    assert world.events_of(SKIPPED) == []
