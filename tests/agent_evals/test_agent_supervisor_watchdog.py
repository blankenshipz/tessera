"""The supervisor runs the agent's watchdog (ADR 0281) against the in-process control
plane: only while the agent has live campaigns, never a model call, through the agent's own
policy-wrapped boundary, and not at all while the agent is paused or killed."""

from __future__ import annotations

import pytest
from test_agent_supervisor import AGENT, LAYER_SCOPES, Rig, _world

from tessera_agent.agent_ops import op_records
from tessera_agent.agent_policy import PolicyToolExecutor
from tessera_agent.agent_supervisor import WATCH_FACTS_TOOL
from tessera_agent.watchdog_runner import meminfo_reader

GB = 1024**3


@pytest.fixture
def rig(tmp_path):
    # campaign:logs: the run credential may read its own campaign's watch facts.
    world = _world(tmp_path, run_scopes_extra=[*LAYER_SCOPES, "campaign:logs"])
    try:
        yield Rig(world, tmp_path)
    finally:
        world.close()


def _memory(rig, value):
    rig.hosted.watchdog.readers.memory = lambda: value


def _submit(rig):
    rig.provider.queue.append([{"tool_calls": [rig.submit()]}, {"text": "Submitted one."}])
    rig.say("Submit one cheap comparison.", "m1")
    rig.tick()
    (proposal,) = rig.hosted.budget.proposals.list(agent=AGENT)
    assert proposal["campaign_id"]
    approved = rig.world.act({"do": "owner_approve", "campaign_id": proposal["campaign_id"]}, None)
    assert approved["status"] in (200, 201), approved
    return proposal


def _records(rig):
    return [r for p in rig.hosted.budget.proposals.list(agent=AGENT) for r in op_records(p)]


def test_the_supervisor_builds_the_watchdog_on_the_agents_own_boundary(rig):
    watchdog = rig.hosted.watchdog
    assert isinstance(watchdog.gate, PolicyToolExecutor)  # the policy-wrapped boundary
    assert watchdog.gate.budget is rig.hosted.budget
    assert watchdog.readers.watch_facts is not None  # the manifest carries the facts read
    assert rig.world.registry().spec(WATCH_FACTS_TOOL).name == WATCH_FACTS_TOOL
    assert watchdog.config.poll_seconds <= 300
    # The real host reader is /proc/meminfo unless a test injects one.
    assert rig.hosted.watchdog.readers.memory is meminfo_reader


def test_no_tick_without_live_campaigns_and_never_a_model_call(rig):
    _memory(rig, (int(0.1 * GB), 0))  # would pause, if anything were live
    rig.provider.queue.append([{"text": "Checked in; nothing to do."}])  # the first check-in
    rig.tick()
    assert rig.hosted.watchdog.last_tick is None and _records(rig) == []
    assert rig.status()["watchdog"] == "Watchdog idle: no live campaigns."


def test_low_ram_pauses_an_own_campaign_through_the_boundary_audited_and_in_the_digest(rig):
    proposal = _submit(rig)
    _memory(rig, (int(0.4 * GB), 0))
    calls = rig.provider.calls
    rig.tick()
    assert rig.hosted.watchdog.last_tick is not None
    assert rig.provider.calls == calls  # the tick never called the model
    pauses = [r for r in _records(rig) if r["action"] == "pause"]
    assert len(pauses) == 1
    (record,) = pauses
    assert record["by"] == "watchdog" and record["campaign_id"] == proposal["campaign_id"]
    assert record["outcome"] == "done", record["code"]  # control paused it
    (row,) = rig.world.env.query(
        "SELECT paused, paused_reason FROM campaign_steering WHERE campaign_id=?",
        proposal["campaign_id"],
    )
    assert row["paused"] == 1 and "half a gigabyte" in row["paused_reason"]
    status = rig.status()
    assert any(line.startswith(("Paused ", "I tried to pause")) for line in status["actions"])
    assert status["watchdog"].startswith("Watchdog checked my live campaigns")
    # Cadence: the next tick in the same five minutes does nothing more.
    rig.tick()
    assert len([r for r in _records(rig) if r["action"] == "pause"]) == 1


def test_the_watchdog_resumes_its_own_pause_after_five_calm_minutes(rig, monkeypatch):
    """Review round 1: the watch-facts read answers with no lost lease, so events are known
    (empty) and the watchdog resumes the pause it made once memory is back and it is calm."""
    from datetime import timedelta

    from tessera_control import agent_campaign_ops

    proposal = _submit(rig)
    _memory(rig, (int(0.4 * GB), 0))
    rig.tick()
    assert [r["action"] for r in _records(rig) if r["by"] == "watchdog"] == ["pause"]
    _memory(rig, (8 * GB, 0))
    later = agent_campaign_ops._now() + timedelta(seconds=400)
    monkeypatch.setattr(agent_campaign_ops, "_now", lambda: later)  # the server's resume guard
    rig.now += 400
    calls = rig.provider.calls
    rig.tick()
    assert rig.provider.calls == calls
    done = [(r["action"], r["outcome"]) for r in _records(rig) if r["by"] == "watchdog"]
    assert done == [("pause", "done"), ("resume", "done")], _records(rig)
    (row,) = rig.world.env.query(
        "SELECT paused FROM campaign_steering WHERE campaign_id=?", proposal["campaign_id"]
    )
    assert row["paused"] == 0


def test_unknown_host_memory_does_nothing(rig):
    _submit(rig)
    _memory(rig, (None, None))
    calls = rig.provider.calls
    rig.tick()
    assert rig.hosted.watchdog.last_tick is not None  # it looked
    assert _records(rig) == [] and rig.provider.calls == calls


def test_a_raising_memory_reader_is_unknown_and_does_nothing(rig):
    _submit(rig)

    def broken():
        raise OSError("no /proc")

    rig.hosted.watchdog.readers.memory = broken
    rig.tick()
    assert _records(rig) == []


@pytest.mark.parametrize("how", ["paused", "killed"])
def test_a_paused_or_killed_agents_watchdog_does_nothing_and_says_so(rig, how):
    _submit(rig)
    _memory(rig, (int(0.1 * GB), 0))
    if how == "paused":
        rig.control("pause", "p1")
    else:
        rig.kill_marker.write_text("engaged")
    calls = rig.provider.calls
    assert rig.tick() == how
    assert rig.hosted.watchdog.last_tick is None
    assert _records(rig) == [] and rig.provider.calls == calls
    assert rig.status()["watchdog"] == f"Watchdog not acting: the agent is {how}."


def test_the_supervisor_still_starts_and_stops_cleanly(rig, monkeypatch):
    ticks = []
    tick = rig.supervisor.tick

    def once():
        ticks.append(tick())
        rig.supervisor.stop()

    monkeypatch.setattr(rig.supervisor, "tick", once)
    assert rig.supervisor.serve(poll_seconds=0.5) == 0
    assert len(ticks) == 1 and rig.supervisor._stopping is True
