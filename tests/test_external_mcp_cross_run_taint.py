"""What one run read from an external MCP server labels every later run that reads its words."""

from __future__ import annotations

import agent_loop_support
import pytest
from agent_host_support import CAMPAIGN, TOOLS, HostRig
from agent_loop_support import submit
from test_external_mcp_tools import Host, call, host, hub  # noqa: F401 - fixtures
from test_mcp_broker_adapter import (  # noqa: F401 - fixtures
    SLACK_POST,
    _relaxed_connector,
    built,
    built_ready,
)

from tessera_agent.agent_loop import ControlToolExecutor, fold
from tessera_agent.agent_run_log import output_id
from tessera_agent.agent_supervisor import REDELIVERY_SECONDS
from tessera_agent.run_handoff import EXTERNAL_TAINT_TAG, HANDOFF, RUN_SUMMARY, build_run_records
from tessera_agent.startup_brief import StartupBriefInputs
from tessera_control.mcp_taint_rules import MALFORMED_LABEL

MEMORY = {"name": "write_memory", "arguments": {"key": "k", "value": "v"}}
NOTE = {"name": "write_note", "arguments": {"text": "Seen outside.", "scope": "program"}}
OBSERVE = "tessera_record_observation"
PROPOSAL = {"name": OBSERVE, "arguments": {"text": "Seen outside."}}
PLATFORM_WRITES = [OBSERVE, "tessera_submit_campaign"]
BLOCKED = ["memory_write_tainted", "approval_required"]


@pytest.fixture
def world(host):  # noqa: F811
    _relaxed_connector(host.world)
    host.mounted = host.bridge.mount(host.h.registry)
    assert SLACK_POST in host.mounted
    return host


def labels(host, run):  # noqa: F811
    return fold(host.h.log, run).taint_labels


def codes(host, run):  # noqa: F811
    return [refusal["code"] for refusal in host.refusals(run)]


def posts(host):  # noqa: F811
    return [c["name"] for c in host.hub.server.calls if c["name"] != "read"]


def read_output(host, run="run-1"):  # noqa: F811
    row = next(e for e in host.h.events(run) if e["phase"] == "commit" and e["output_sha256"])
    return {
        "name": "read_run_output",
        "arguments": {"output_id": output_id(row["output_sha256"])},
    }


def test_a_program_note_carries_the_labels_of_its_run(world):
    world.run([call()], [NOTE])
    world.run([MEMORY], [call(SLACK_POST)], run="run-2")
    assert labels(world, "run-2") == labels(world, "run-1") != frozenset()
    assert codes(world, "run-2") == BLOCKED and posts(world) == []


def test_labels_pass_on_through_a_run_that_only_read_the_note(world):
    world.run([call()], [NOTE])
    world.run([NOTE], run="run-2")
    assert world.h.log.run_taint("run-2") == labels(world, "run-1")


def test_a_logged_output_carries_the_labels_of_its_run(world):
    world.run([call()])
    turns = ([read_output(world)], [MEMORY], [call(SLACK_POST)])
    world.run(*turns, run="run-2", tools=["read_run_output"])
    assert labels(world, "run-2") == labels(world, "run-1") != frozenset()
    assert codes(world, "run-2") == BLOCKED and posts(world) == []
    kinds = [e["code"] or e["tool_name"] for e in world.h.events("run-2") if e["call_id"]]
    assert kinds.index("run_taint") < kinds.index("read_run_output")


@pytest.mark.parametrize("kind", [RUN_SUMMARY, HANDOFF])
@pytest.mark.parametrize("local", [True, False])
def test_a_summary_or_handoff_in_the_brief_carries_the_labels(world, monkeypatch, kind, local):
    world.run([call()])
    outcome = type("End", (), {"state": "completed", "code": None, "final_text": "Learned: x."})
    records = build_run_records(world.h.log, "run-1", outcome=outcome)
    record = records.get(kind) or {**records[RUN_SUMMARY], "kind": HANDOFF}
    assert EXTERNAL_TAINT_TAG in record["tags"]
    project = world.world.project
    record = {**record, "memory_id": "m-1", "project_id": project, "status": "active"}
    if not local:
        record["run_id"] = "run-of-another-host"
    field = "handoffs" if kind == HANDOFF else "run_summaries"
    inputs = StartupBriefInputs(project, **{field: [record]})
    made = world.loop

    def loop(*args):
        found = made(*args)
        found.brief_inputs = inputs
        return found

    monkeypatch.setattr(world, "loop", loop)
    world.run([MEMORY], [call(SLACK_POST)], run="run-2")
    wanted = labels(world, "run-1") if local else {MALFORMED_LABEL}
    assert labels(world, "run-2") == wanted
    assert codes(world, "run-2") == BLOCKED and posts(world) == []


def test_a_found_record_without_its_run_is_known_by_its_tag(world):
    loop, st = world.loop([]), None
    world.run()
    st = fold(world.h.log, "run-1")
    hit = {"source_kind": "memory", "source_id": "m-1", "tags": [EXTERNAL_TAINT_TAG]}
    assert loop._source_labels(st, {"items": [hit]}) == {MALFORMED_LABEL}
    assert loop._source_labels(st, {"items": [{**hit, "tags": ["completed"]}]}) == frozenset()


def test_labels_that_cannot_be_read_count_as_the_worst(world, monkeypatch):
    world.run([NOTE])
    verify = world.h.log.verify

    def broken(self, run_id):
        if run_id == "run-1":
            raise OSError("disk")
        return verify(run_id)

    monkeypatch.setattr(type(world.h.log), "verify", broken)
    assert world.h.log.run_taint("run-1") == {MALFORMED_LABEL}
    world.run([MEMORY], [call(SLACK_POST)], run="run-2")
    assert labels(world, "run-2") == {MALFORMED_LABEL}
    assert codes(world, "run-2") == BLOCKED and posts(world) == []


def test_inherited_labels_survive_a_restart(world, monkeypatch):
    world.run([call()], [NOTE])
    loop = world.loop([{"tool_calls": [MEMORY]}, {"text": "done"}])

    def crash(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(loop, "_drive", crash)
    from agent_loop_support import limits

    with pytest.raises(KeyboardInterrupt):
        loop.start("run-2", "g", allowlist=["write_memory"], limits=limits())
    assert labels(world, "run-2") == labels(world, "run-1")
    # The labels are the run's own by now: it does not look at the note's author again.
    world.loop([{"tool_calls": [MEMORY]}, {"text": "done"}]).run("run-2")
    assert codes(world, "run-2") == ["memory_write_tainted"]


def test_runs_that_read_nothing_external_stay_unlabelled(world):
    world.run([NOTE], [MEMORY])
    world.run([MEMORY], [call(SLACK_POST)], run="run-2")
    assert not set(BLOCKED) & set(codes(world, "run-2"))
    # The post passed its preview alone. (The fake server does not serve it, so the send fails.)
    phases = [(e["tool_name"], e["phase"]) for e in world.h.events("run-2")]
    assert (SLACK_POST, "commit_intent") in phases and ("write_memory", "local") in phases
    context = world.h.log.body(world.h.events("run-2")[0]["body_sha256"])
    assert "taint_labels" not in context
    assert EXTERNAL_TAINT_TAG not in build_run_records(world.h.log, "run-1")[RUN_SUMMARY]["tags"]


@pytest.fixture
def platform(world, monkeypatch):
    """``world`` whose runs also reach the (in-memory) control plane's own tools."""
    monkeypatch.setattr(agent_loop_support, "PROJECT", world.world.project)
    made = world.loop

    def loop(*args):
        found = made(*args)
        found.router.remote = ControlToolExecutor(world.h.control, world.world.project)
        return found

    monkeypatch.setattr(world, "loop", loop)
    return world


def test_a_labelled_run_writes_no_proposal_or_campaign_but_may_write_a_note(platform):
    platform.run([call()], [PROPOSAL], [submit()], [NOTE], tools=PLATFORM_WRITES)
    assert codes(platform, "run-1") == ["tainted_run", "tainted_run"]
    assert platform.h.control.requests == []  # not even a preview was asked for
    events = platform.h.events("run-1")
    assert ("write_note", "commit") in [(e["tool_name"], e["phase"]) for e in events]
    # A run that only read the note is held to the same.
    platform.run([PROPOSAL], [submit()], run="run-2", tools=PLATFORM_WRITES)
    assert codes(platform, "run-2") == ["tainted_run", "tainted_run"]
    assert platform.h.control.requests == []


def test_an_unlabelled_run_still_writes_proposals_and_campaigns(platform):
    platform.run([PROPOSAL], [submit()], tools=PLATFORM_WRITES)
    assert codes(platform, "run-1") == [] and labels(platform, "run-1") == frozenset()
    assert platform.h.control.effects == 1
    paths = [path for _, path in platform.h.control.paths()]
    assert len([path for path in paths if path.endswith("/observations")]) == 1


@pytest.mark.parametrize("tags", [[], [EXTERNAL_TAINT_TAG]])
def test_a_retry_takes_on_the_labels_of_the_attempt_its_goal_quotes(tmp_path, tags):
    rig = HostRig(tmp_path, tools=[*TOOLS, OBSERVE])
    rig.control.campaigns[CAMPAIGN] = {"id": CAMPAIGN, "status": "running", "tags": tags}
    look = {"name": "tessera_get_campaign", "arguments": {"campaign_id": CAMPAIGN}}
    rig.say()
    rig.plays({"tool_calls": [PROPOSAL]}, {"tool_calls": [look]}, {"text": ""})  # it fails
    rig.tick()
    rig.plays({"tool_calls": [PROPOSAL]}, {"text": "Done."})
    rig.tick(REDELIVERY_SECONDS)
    first, second = rig.runs()[-2:]
    assert f"run {first}" in rig.provider.goals[-1]
    wanted = {MALFORMED_LABEL} if tags else frozenset()
    assert rig.log.run_taint(first) == rig.log.run_taint(second) == wanted
    sent = [path for _, path in rig.control.paths() if path.endswith("/observations")]
    assert len(sent) == (1 if tags else 2)
