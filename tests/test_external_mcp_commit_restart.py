"""An agent host that dies in the middle of an external commit. The restarted host asks again under
the same key, and only an answer that follows a look at the call ledger may close the call. The
control plane is the in-process app and the MCP server is scripted."""

from __future__ import annotations

import pytest
from agent_loop_support import limits
from test_agent_external_mcp_api import RUN
from test_agent_external_mcp_host import Approving, call, host  # noqa: F401 - fixture
from test_mcp_broker_adapter import built, built_ready, hub  # noqa: F401 - fixtures
from test_mcp_connector_store import POST, READ

from tessera_agent.agent_loop import AgentLoop, LocalSignals, fold, replay, unresolved_commits
from tessera_agent.model_spend_client import SpendLedger
from tessera_control.agent_talk import AgentTalkStore

LANDED = pytest.mark.parametrize("landed", [True, False], ids=["landed", "never-arrived"])


class Restarts:
    """One run on a host that can die at its commit and be started again."""

    def __init__(self, host, tool=READ):  # noqa: F811
        self.host, self.tool, self.slept = host, tool, []
        host.done = set()

    def loop(self):
        host = self.host  # noqa: F811
        project = host.hub.world.project
        # The first call asks for the owner's approval; the second one is made.
        turns = [{"tool_calls": [call(self.tool)]}] * 2
        provider = Approving([*turns, {"text": "done"}])
        provider.decide = host.approve
        return AgentLoop(
            store=host.h.store, registry=host.h.registry, provider=provider, executor=None,
            ledger=SpendLedger(host.h.spend, project, "fake", "fake-scripted"),
            signals=LocalSignals(host.h.log, host.h.marker), project_id=project,
            clock=host.h.clock, external_tools=host.bridge, agent="scout",
            sleep=self.slept.append,
        )  # fmt: skip

    def start(self):
        return self.loop().start(RUN, "Look.", allowlist=[*self.host.mounted], limits=limits())

    def dies(self, landed):
        """The host dies during the commit, after or before it reached the control plane."""

        def fault(_method, path, answer):
            if path.endswith("/commit"):
                if landed:
                    answer()
                raise SystemExit("host died")
            return answer()

        self.host.wire.fault = fault
        with pytest.raises(SystemExit):
            self.start()
        self.host.wire.fault = lambda _method, _path, answer: answer()
        state = fold(self.host.h.log, RUN)
        assert len(state.intents) == 1 and state.unknown == {}  # nothing says it was sent
        assert len(self.host.hub.server.calls) == int(landed)

    def resume(self):
        out = self.loop().run(RUN)
        assert replay(self.host.h.store, RUN, self.host.h.registry).rows == len(
            self.host.h.events(RUN)
        )
        return out

    def results(self):
        rows = [e for e in self.host.h.events(RUN) if e["phase"] == "commit"]
        return [self.host.h.log.body(e["body_sha256"])["result"] for e in rows]

    @property
    def commits(self):
        return [sent for sent in self.host.wire.external if sent[1].endswith("/commit")]

    @property
    def statuses(self):
        return [status for path, status in self.host.wire.answered if path.endswith("/commit")]


def forbidden(host, _monkeypatch):  # noqa: F811
    """403: the credential the host came back with is not the one that hosts the agent."""
    host.hub.world.env.agent(["mcp_tools", "loop:pause"], "stranger")
    host.wire.who = "stranger"


def agent_only(host, _monkeypatch):  # noqa: F811
    host.wire.who = "owner"


def unavailable(_host, monkeypatch):
    """409 ``tool_unavailable``: no report names the run, so the ledger is not read."""
    monkeypatch.setattr(AgentTalkStore, "_reported_by", lambda *_args: False)


REFUSALS = pytest.mark.parametrize(
    "refuse, status, code",
    [
        pytest.param(forbidden, 403, "forbidden", id="403-forbidden"),
        pytest.param(agent_only, 403, "agent_only", id="403-agent-only"),
        pytest.param(unavailable, 409, "tool_unavailable", id="tool-unavailable"),
    ],
)


@LANDED
@REFUSALS
@pytest.mark.parametrize("tool", [READ, POST])
def test_a_refusal_before_the_ledger_is_read_leaves_a_recovered_commit_open(
    host, monkeypatch, tool, refuse, status, code, landed  # noqa: F811
):  # fmt: skip
    r = Restarts(host, tool)
    r.dies(landed)
    with monkeypatch.context() as away:
        refuse(host, away)
        out = r.resume()
    assert (out.state, out.code) == ("waiting_outcome", "commit_outcome_unknown")
    assert set(r.statuses[int(landed) :]) == {status} and r.results() == []
    (note,) = fold(host.h.log, RUN).unknown.values()
    assert (note["refusal_code"], note["http_status"]) == (code, status)
    # Open in the run log and in the host store, under the one key it was sent with.
    (held,) = unresolved_commits(fold(host.h.log, RUN))
    (intent,) = host.h.store.open_commit_intents(run_id=RUN)
    assert {held["idempotency_key"], intent["idempotency_key"]} == {k for *_, k in r.commits}

    # Once the control plane serves the host again, its ledger settles the call.
    host.wire.who = "caller"
    assert r.resume().state == "completed"
    (done,) = r.results()
    assert done["output"]["result"]["outcome"] == "succeeded"
    assert len(host.hub.server.calls) == 1 and len({key for *_, key in r.commits}) == 1
    assert host.h.store.open_commit_intents() == []
    assert "ext_untrusted" in fold(host.h.log, RUN).taint_labels


@LANDED
def test_a_recovered_commit_is_answered_from_the_ledger(host, landed):  # noqa: F811
    r = Restarts(host)
    r.dies(landed)
    assert r.resume().state == "completed" and r.slept == []
    (done,) = r.results()
    assert done["output"]["result"]["outcome"] == "succeeded"
    assert len(host.hub.server.calls) == 1


def test_a_refusal_after_the_ledger_was_read_still_closes_a_recovered_commit(host):  # noqa: F811
    r, world = Restarts(host), host.hub.world
    r.dies(landed=False)
    world.store.revoke_grant(world.owner, world.project, world.granted["grant_id"], "r",
                             {"reason": "done"})  # fmt: skip
    assert r.resume().state == "completed" and r.slept == []
    (refused,) = r.results()
    assert refused["refusal"]["code"] == "grant_revoked" and host.hub.server.calls == []


@REFUSALS
def test_a_first_commit_that_is_refused_is_closed_at_once(
    host, monkeypatch, refuse, status, code  # noqa: F811
):  # fmt: skip
    r = Restarts(host)

    def fault(_method, path, answer):
        if path.endswith("/commit"):
            refuse(host, monkeypatch)
        return answer()

    host.wire.fault = fault
    assert r.start().state == "completed" and r.slept == []
    (refused,) = r.results()
    assert refused["refusal"]["code"] == code and r.statuses == [status]
    assert host.hub.server.calls == [] and host.h.store.open_commit_intents() == []
