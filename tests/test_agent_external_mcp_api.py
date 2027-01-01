"""Agent routes to the external MCP tools: who may use them, what the host's facts can do, and that
grants, approval, taint and the ledger apply as in process. The broker's server is scripted."""

from __future__ import annotations

import pytest
from test_mcp_broker_adapter import (  # noqa: F401 - fixtures
    ALL_CLASSES,
    TEXT,
    TOKEN,
    built,
    built_ready,
    hub,
)
from test_mcp_connector_store import HOST, POST, READ

from tessera_agent.external_mcp_tools import ExternalMcpTools
from tessera_control.agent_talk import AgentTalkStore
from tessera_control.api import create_app
from tessera_control.mcp_broker_adapter import connector_manifest
from tessera_control.mcp_broker_client import McpBrokerWire
from tessera_control.mcp_connector_hub import no_broker

RUN = "scout.1.w1"
CLEAR = {"killed": False, "stopped": False, "paused": False, "over_budget": False}


def facts(**changes):
    return {"run_id": RUN, "root_run_id": RUN, "agent": "scout", "guards": CLEAR,
            "involvement_level": None, "taint_labels": [], **changes}  # fmt: skip


class Remote:
    def __init__(self, hub):  # noqa: F811
        from fastapi.testclient import TestClient

        self.hub, self.world = hub, hub.world
        state = self.world.env.state
        self.app = create_app(state, mcp_broker=hub.wire)
        self.app.state.mcp_destination_data_classes = {"planner.local": ALL_CLASSES}
        self.client = TestClient(self.app, raise_server_exceptions=False)
        self.base = f"/projects/{self.world.project}/agent-external-tools"
        self.talk = AgentTalkStore(state)
        self.report(self.world.agent, "scout", RUN)
        offered = self.get().json()["offered"]
        self.pins = {p["exposed_name"]: p["tool_sha256"] for o in offered for p in o["policies"]}

    def report(self, who, agent, run):
        body = {"status": {"open_runs": [run]}}
        self.talk.report(who, self.world.project, agent, f"report-{agent}", body)

    def headers(self, who):
        if who == "owner":
            line = (self.world.env.state / "owner.header").read_text().strip()
            return {"Authorization": line.split(": ", 1)[1]}
        return {"Authorization": f"Bearer synthetic-{who}-token-" + "x" * 30,
                "X-Agent-Destination": "planner.local"}  # fmt: skip

    def get(self, who="caller"):
        return self.client.get(self.base, headers=self.headers(who))

    def post(self, phase, tool=READ, who="caller", key="k", run=None, **more):
        body = {"arguments": TEXT, "tool_sha256": self.pins[tool],
                "run": facts() if run is None else run, **more}  # fmt: skip
        headers = {**self.headers(who), "Idempotency-Key": key}
        reply = self.client.post(f"{self.base}/{tool}/{phase}", headers=headers, json=body)
        assert TOKEN not in reply.text and HOST not in reply.text
        return reply

    def refused(self, status, code, *args, **kwargs):
        reply = self.post(*args, **kwargs)
        assert (reply.status_code, reply.json().get("code")) == (status, code), reply.text
        assert isinstance(reply.json()["detail"], str)
        return reply.json()


@pytest.fixture
def remote(hub):  # noqa: F811
    return Remote(hub)


def test_only_an_agent_is_served_and_only_what_it_was_granted(remote):
    world = remote.world
    for who in ("owner", "alice"):
        assert (remote.get(who).status_code, remote.get(who).json()["code"]) == (403, "agent_only")
        for phase in ("preview", "commit"):
            remote.refused(403, "agent_only", phase, who=who)

    reply = remote.get()
    assert HOST not in reply.text and TOKEN not in reply.text
    (offer,) = reply.json()["offered"]
    mine = ExternalMcpTools(world.store, None, world.agent, world.project)
    (local,) = mine.store.granted_tools(world.agent, world.project)
    # The host mounts the very entries that an in-process bridge mounts.
    assert connector_manifest(offer).tools == connector_manifest(local).tools
    assert set(reply.json()["descriptions"]) == {POST, READ}

    stranger = world.env.agent(["mcp_tools", "loop:pause"], "stranger")
    assert remote.get("stranger").json()["offered"] == []
    remote.refused(403, "forbidden", "preview", who="stranger")  # it does not host the agent
    remote.report(stranger, "other", "other.1.w1")
    its = facts(agent="other", run_id="other.1.w1", root_run_id="other.1.w1")
    remote.refused(409, "no_grant", "preview", who="stranger", run=its)
    assert (READ, "refused", "no_grant") in remote.hub.ledger()


@pytest.mark.parametrize("tool", [READ, POST])
def test_a_call_waits_for_the_owner_then_runs_once_and_taints_the_run(remote, tool):
    # Nothing set another involvement level, so a person approves a read as well as a write.
    asked = remote.refused(409, "approval_required", "preview", tool)
    assert asked["escalation"] is True and asked["approval_id"] and asked["expires_at"]
    assert remote.hub.server.calls == []
    remote.hub.decide(asked)

    shown = remote.post("preview", tool)
    assert shown.status_code == 200, shown.text
    digest = {"preview_digest": shown.json()["preview_digest"]}
    done = remote.post("commit", tool, **digest)
    assert done.status_code == 200, done.text
    assert done.json()["result"]["outcome"] == "succeeded"
    assert "ext_untrusted" in done.json()["taint_labels"]
    # Asked again, even without a broker, the ledger answers and nothing is sent.
    remote.app.state.mcp_connectors.broker = McpBrokerWire(no_broker)
    again = remote.post("commit", tool, **digest)
    assert again.json()["result"] == done.json()["result"]
    assert len(remote.hub.server.calls) == 1
    assert (tool, "succeeded", None) in remote.hub.ledger()


def test_without_a_broker_every_call_is_refused(remote):
    remote.app.state.mcp_connectors.broker = McpBrokerWire(no_broker)
    remote.refused(409, "broker_unavailable", "preview")
    remote.refused(409, "broker_unavailable", "commit", preview_digest="a" * 64)


def test_facts_that_are_malformed_or_not_borne_out_refuse(remote):
    missing = facts()
    del missing["guards"]
    sub = f"{RUN}.sub-{'a' * 12}"
    for bad in (
        "run", {}, missing, facts(guards={**CLEAR, "killed": 0}), facts(taint_labels=None),
        facts(involvement_level="unheard_of"), facts(principal="someone"),
        facts(run_id="other.1.w1"), facts(run_id=sub, root_run_id=sub),
    ):  # fmt: skip
        remote.refused(409, "invalid_request", "preview", run=bad)
        remote.refused(409, "invalid_request", "commit", run=bad, preview_digest="a" * 64)
    unknown = facts(run_id="scout.9.w9", root_run_id="scout.9.w9")
    remote.refused(409, "tool_unavailable", "preview", run=unknown)
    remote.refused(403, "forbidden", "preview", run=facts(agent="other"))
    base, remote.base = remote.base, "/projects/no-such-project/agent-external-tools"
    remote.refused(409, "tool_unavailable", "commit", preview_digest="a" * 64)
    remote.base = base
    assert remote.hub.server.calls == [] and remote.world.rows("mcp_call_ledger") == []


def test_the_stricter_of_the_hosts_and_the_recorded_guards_counts(remote):
    remote.refused(409, "killed", "preview", run=facts(guards={**CLEAR, "killed": True}))
    remote.refused(409, "run_paused", "preview", run=facts(guards={**CLEAR, "paused": True}))
    world = remote.world
    remote.talk.stop_run(world.owner, world.project, RUN, "stop", {"reason": "enough"})
    remote.refused(409, "run_stopped", "preview")
    # A subtask of a stopped root is stopped too, whatever its host says.
    remote.refused(409, "run_stopped", "preview", run=facts(run_id=f"{RUN}.sub-{'a' * 12}"))
