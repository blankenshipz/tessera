"""The owner's involvement level reaches a hosted run: from the setting, through the signals route,
to what ``describe_capabilities`` tells the run. The real control app and the real agent loop."""

from __future__ import annotations

import json
import secrets
from pathlib import Path

import pytest
from agent_loop_support import Harness, limits
from test_involvement_levels import Involved

from tessera_agent.agent_loop import AgentLoop, ControlSignals, FakeProvider
from tessera_agent.agent_supervisor import registry_from_manifest
from tessera_agent.model_spend_client import SpendLedger
from tessera_control import involvement

MANIFEST = Path(__file__).parents[1] / "docs/agent-tools/platform-agent-manifest.json"
HOST = {
    "Authorization": "Bearer synthetic-host-token-" + "x" * 30,
    "X-Agent-Destination": "planner.local",
}


class Hosted(Involved):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.env.agent(["loop:pause"], "host")
        self.delegation = self.create()  # usable: a level above hands_on counts

    def request(self, method, path, body, key, headers=None):
        headers = {**HOST, **({"Idempotency-Key": key} if key else {})}
        found = self.client.request(method, path, json=body, headers=headers)
        return found.status_code, {}, found.json()

    def post(self, path, body, who=None):
        headers = {"Authorization": f"Bearer synthetic-{who}-token-" + "x" * 30} if who else HOST
        headers = {**headers, "Idempotency-Key": secrets.token_hex(8)}
        found = self.client.post(f"/projects/{self.project}{path}", json=body, headers=headers)
        assert found.status_code == 201, found.text

    def report(self, agent, *open_runs):
        status = {"state": "running", "open_runs": list(open_runs)}
        self.post(f"/agents/{agent}/reports", {"status": status})

    def signals(self, run_id="a-one.20261223T000000Z.w1"):
        status, _, body = self.request(
            "GET", f"/projects/{self.project}/agent-runs/{run_id}/signals", None, None
        )
        assert status == 200, body
        return body


@pytest.fixture
def w(tmp_path):
    return Hosted(tmp_path)


def test_the_signals_give_the_lowest_level_set_for_the_run(w):
    run = "a-one.20261223T000000Z.w1"
    assert w.signals(run)["involvement_level"] == "escalation"  # unset, with a delegation
    w.level("autonomous")
    w.report("a-one", run)
    assert w.signals(run)["involvement_level"] == "autonomous"
    w.level("escalation", "agent", "a-one")
    assert w.signals(run)["involvement_level"] == "escalation"
    w.level("hands_on")
    assert w.signals(run)["involvement_level"] == "hands_on"


def test_an_agent_setting_follows_the_reports_and_the_shared_credential(w):
    w.level("autonomous")
    w.report("a-one", "opaque-1")
    w.level("escalation", "agent", "a-one")
    assert w.signals("opaque-1")["involvement_level"] == "escalation"
    # Decisions of two agents under one credential take the lowest of both: so do their runs.
    w.report("b-two", "opaque-2")
    assert w.signals("opaque-2")["involvement_level"] == "escalation"
    # The setting of an agent that another credential hosts is not theirs.
    w.env.agent(["loop:pause"], "elsewhere")
    found = w.client.get(
        f"/projects/{w.project}/agent-runs/opaque-3/signals",
        headers={**HOST, "Authorization": "Bearer synthetic-elsewhere-token-" + "x" * 30},
    )
    assert found.json()["involvement_level"] == "autonomous"


def test_a_level_without_a_usable_delegation_is_hands_on(w):
    w.level("autonomous")
    w.revoke(w.delegation)
    assert w.signals()["involvement_level"] == "hands_on"


def test_a_level_that_cannot_be_read_never_hides_a_stop_or_an_answer(w, monkeypatch):
    run = "a-one.20261223T000000Z.w1"
    w.level("autonomous")
    w.post(f"/agent-runs/{run}/questions", {"question_id": "q1", "question": "Which?"})
    w.post(f"/agent-runs/{run}/questions/q1/answer", {"answer": "This."}, "person")
    w.post(f"/agent-runs/{run}/stop", {"reason": "enough"}, "person")
    w.post("/agent-loop/kill", {"reason": "all"}, "person")

    def broken(*_args, **_kwargs):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(involvement, "resolve_involvement", broken)
    found = w.signals(run)
    assert found["involvement_level"] == "hands_on"
    assert found["stop"] and found["kill"] and found["answers"][0]["answer"] == "This."


@pytest.mark.parametrize("level", ["hands_on", "escalation", "autonomous"])
def test_a_hosted_run_is_told_the_level_the_owner_set(w, tmp_path, level):
    w.level(level)
    (tmp_path / "host").mkdir()
    h = Harness(tmp_path / "host")
    script = [{"tool_calls": [{"name": "describe_capabilities", "arguments": {}}]}, {"text": "ok"}]
    loop = AgentLoop(
        store=h.store,
        registry=registry_from_manifest(json.loads(MANIFEST.read_text())),
        provider=FakeProvider(script),
        executor=None,
        ledger=SpendLedger(h.spend, w.project, "fake", "fake-scripted"),
        signals=ControlSignals(w, w.project),
        project_id=w.project,
        agent="a-one",
        clock=h.clock,
    )
    out = loop.start("r1", "Goal.", allowlist={"describe_capabilities"}, limits=limits())
    assert out.state == "completed"
    [row] = [e for e in h.log.events("r1") if e["kind"] == "tool_call"]
    told = h.log.body(row["body_sha256"])["result"]["output"]["involvement"]
    assert (told["effective_level"], told["reported"]) == (level, True)
