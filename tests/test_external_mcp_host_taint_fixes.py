"""A labelled run may list stuck campaigns but not scan for them, and a run that is started by the
owner's answer never loses the labels of the run that asked."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from agent_host_support import AGENT, CAMPAIGN, HostRig
from test_external_mcp_cross_run_taint import (  # noqa: F401 - fixtures
    PROPOSAL,
    codes,
    platform,
    world,
)
from test_external_mcp_tools import call, host, hub  # noqa: F401 - fixtures
from test_mcp_broker_adapter import built, built_ready  # noqa: F401 - fixtures

from tessera_agent import external_mcp_tools
from tessera_agent.agent_loop import replay
from tessera_agent.external_mcp_tools import STUCK_LISTING, taint_refusal
from tessera_agent.run_handoff import EXTERNAL_TAINT_TAG
from tessera_control.mcp_taint_rules import EXT_UNTRUSTED, MALFORMED_LABEL

MANIFEST = Path(__file__).parents[1] / "docs/agent-tools/platform-agent-manifest.json"
SHIPPED = {tool["name"]: tool for tool in json.loads(MANIFEST.read_text())["tools"]}
LABELS = {EXT_UNTRUSTED}
TOOLS = [STUCK_LISTING, "tessera_record_observation"]


def listing(**arguments):
    return {"name": STUCK_LISTING, "arguments": arguments}


@pytest.fixture
def stuck(platform, monkeypatch):  # noqa: F811
    """``platform`` that also serves the listing, under its shipped declaration."""
    entry, control = SHIPPED[STUCK_LISTING], platform.h.control
    platform.h.registry._served |= {(entry["method"], entry["path"])}
    platform.h.registry.register_manifest(
        {"manifest_version": 2, "module": "platform", "tools": [entry]}
    )
    answer = control.request

    def request(method, path, body, key, headers=None):
        if path.split("?")[0].endswith("/campaign-stuck"):
            control.requests.append((method, path, body, key))
            return 200, {}, {"findings": []}
        return answer(method, path, body, key, headers)

    monkeypatch.setattr(control, "request", request)
    return platform


def sent(stuck):
    return [(method, path.split("/")[-1]) for method, path in stuck.h.control.paths()]


def test_a_labelled_run_lists_stuck_campaigns(stuck):
    turns = ([listing()], [listing(status="all", limit=5)], [listing(scan=False)])
    stuck.run([call()], *turns, tools=TOOLS)
    assert codes(stuck, "run-1") == []
    assert [method for method, _ in sent(stuck)] == ["GET"] * 3


@pytest.mark.parametrize("scan", [True, 1, "true", None])
def test_a_labelled_run_does_not_scan_or_write(stuck, scan):
    stuck.run([call()], [listing(scan=scan)], [PROPOSAL], tools=TOOLS)
    assert codes(stuck, "run-1") == ["tainted_run", "tainted_run"] and sent(stuck) == []


def test_a_recorded_refusal_of_the_listing_still_replays(stuck, monkeypatch):
    with monkeypatch.context() as older:
        older.setattr(external_mcp_tools, "_only_lists_stuck", lambda *_: False)
        stuck.run([call()], [listing()], tools=TOOLS)
    assert codes(stuck, "run-1") == ["tainted_run"]
    assert replay(stuck.h.store, "run-1", stuck.h.registry).rows > 0


def test_the_exception_is_for_the_listing_alone(stuck):
    entry = stuck.h.registry.spec(STUCK_LISTING).entry
    assert taint_refusal(entry, LABELS, {}) is None
    assert taint_refusal(entry, LABELS).code == "tainted_run"  # arguments not given
    assert taint_refusal(entry, LABELS, {"detect": True}).code == "tainted_run"
    for change in ({"mutates": True}, {"method": "POST"}, {"name": "tessera_other"}):
        other = entry.model_copy(update=change)
        assert taint_refusal(other, LABELS, {}).code == "tainted_run"


# -- the owner's answer to an earlier run -----------------------------------------------------


def answered(rig, run_id) -> str:
    """The new run that the owner's answer to ``run_id`` starts."""
    item = {"run_id": run_id, "question_id": "q-1", "answer": "Take the second option."}
    rig.book.add_wake(AGENT, "owner_answer", item, rig.now)
    rig.plays({"text": "Done."})
    rig.tick()
    assert "Take the second option." in rig.provider.goals[-1]
    assert rig.runs()[-1] != run_id
    return rig.runs()[-1]


def test_an_answer_to_a_run_not_known_here_brings_the_worst_label(tmp_path):
    rig = HostRig(tmp_path)
    assert not rig.log.knows("run-elsewhere")
    assert rig.log.run_taint(answered(rig, "run-elsewhere")) == {MALFORMED_LABEL}


@pytest.mark.parametrize("tainted", [True, False])
def test_an_answer_to_a_known_run_brings_its_own_labels(tmp_path, monkeypatch, tainted):
    rig = HostRig(tmp_path)
    tags = [EXTERNAL_TAINT_TAG] if tainted else []
    rig.control.campaigns[CAMPAIGN] = {"id": CAMPAIGN, "status": "running", "tags": tags}
    look = {"name": "tessera_get_campaign", "arguments": {"campaign_id": CAMPAIGN}}
    rig.say()
    rig.plays({"tool_calls": [look]}, {"text": "Done."})
    rig.tick()
    asking = rig.runs()[-1]
    assert bool(rig.log.run_taint(asking)) is tainted
    # A label that tells the asking run's own from the worst one.
    read = type(rig.log).run_taint
    own = frozenset(LABELS) if tainted else frozenset()
    monkeypatch.setattr(
        type(rig.log), "run_taint", lambda log, run: own if run == asking else read(log, run)
    )
    assert rig.log.run_taint(answered(rig, asking)) == own
