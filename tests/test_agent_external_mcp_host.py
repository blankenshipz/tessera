"""An agent host's external MCP tools over HTTP: off unless the operator turns them on, and with
them on the control plane's grants, approvals, taint and data classes hold. The control plane is the
in-process app, the MCP server is scripted, and no network or real secret is used."""

from __future__ import annotations

import json
import os
import sys
import threading
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from agent_loop_support import Harness, limits
from test_agent_external_mcp_api import RUN, Remote
from test_mcp_broker_adapter import (  # noqa: F401 - fixtures
    ALL_CLASSES,
    TEXT,
    TOKEN,
    built,
    built_ready,
    hub,
)
from test_mcp_connector_store import POST, READ

from tessera_agent import agent_credential_guard, agent_supervisor
from tessera_agent.agent_loop import AgentLoop, FakeProvider, LocalSignals, fold, replay
from tessera_agent.agent_policy import AgentPolicy, classify_outcome, settles
from tessera_agent.external_mcp_client import RemoteExternalMcpTools
from tessera_agent.external_mcp_tools import LiveRun
from tessera_agent.model_spend_client import SpendLedger
from tessera_control import cli, exit_codes
from tessera_control.api import create_app
from tessera_control.mcp_broker_client import SOCKET_TIMEOUT
from tessera_control.mcp_destination_classes import DestinationClassesRefused, load_file
from tessera_control.mcp_grant_rules import Guards

UID = os.getuid()
CLEAR = Guards(killed=False, stopped=False, paused=False, over_budget=False)
MANIFEST = Path(__file__).parents[1] / "docs" / "agent-tools" / "platform-agent-manifest.json"
MEMORY = {"name": "write_memory", "arguments": {"key": "k", "value": "v"}}


def call(name=READ):
    return {"name": name, "arguments": TEXT}


class Wire:
    """The host's transport, into the in-process control plane. ``fault`` replaces an answer."""

    def __init__(self, remote, who="caller"):
        self.remote, self.who, self.sent = remote, who, []
        self.fault = lambda method, path, answer: answer()
        self.answered = []

    def request(self, method, path, body, key, headers=None):
        self.sent.append((method, path, body, key))

        def answer():
            sent = {**self.remote.headers(self.who), **(headers or {})}
            if key is not None:
                sent["Idempotency-Key"] = key
            reply = self.remote.client.request(method, path, json=body, headers=sent)
            assert TOKEN not in reply.text
            self.answered.append((path, reply.status_code))
            return reply.status_code, dict(reply.headers), reply.json()

        return self.fault(method, path, answer)

    @property
    def external(self):
        return [sent for sent in self.sent if "agent-external-tools" in sent[1]]


class Approving(FakeProvider):
    """The owner answers what is waiting before each further turn of the model."""

    decide = staticmethod(lambda: None)

    def step(self, messages, tools):
        self.decide()
        return super().step(messages, tools)


class Host:
    def __init__(self, hub, tmp_path):  # noqa: F811
        self.hub, self.remote, self.h = hub, Remote(hub), Harness(tmp_path)
        self.wire = Wire(self.remote)
        self.bridge = self.bridge_for(self.wire)
        self.mounted = self.bridge.mount(self.h.registry)
        self.sleep = lambda _seconds: None

    def bridge_for(self, wire, agent="scout", **more):
        return RemoteExternalMcpTools(wire, self.hub.world.project, agent, **more)

    def approve(self):
        for row in self.hub.world.rows("mcp_call_approvals"):
            if row["approval_id"] not in self.done:
                self.done.add(row["approval_id"])
                self.hub.decide(row)

    def run(self, *turns, approve=False):
        self.done = set()
        provider = Approving([*({"tool_calls": [t]} for t in turns), {"text": "done"}])
        if approve:
            provider.decide = self.approve
        project = self.hub.world.project
        loop = AgentLoop(
            store=self.h.store, registry=self.h.registry, provider=provider, executor=None,
            ledger=SpendLedger(self.h.spend, project, "fake", "fake-scripted"),
            signals=LocalSignals(self.h.log, self.h.marker), project_id=project,
            clock=self.h.clock, external_tools=self.bridge, agent="scout",
            sleep=self.sleep,
        )  # fmt: skip
        out = loop.start(RUN, "Look.", allowlist=[*self.mounted, "write_memory"], limits=limits())
        assert replay(self.h.store, RUN, self.h.registry).rows > 0
        phases = {"commit", "preview", "resolve", "local"}
        rows = [e for e in self.h.events(RUN) if e["phase"] in phases]
        found = [self.h.log.body(e["body_sha256"]) for e in rows]
        return out, [body["result"] for body in found if "result" in body]

    def live(self, **facts):
        return lambda: LiveRun(RUN, RUN, CLEAR, **{"agent": "scout", **facts})

    def preview(self, tool=READ, bridge=None, **facts):
        spec = self.h.registry.spec(tool)
        return (bridge or self.bridge).preview(spec, TEXT, run_id=RUN, live=self.live(**facts))

    def commit(self, digest, tool=READ, **more):
        spec, facts = self.h.registry.spec(tool), {"live": self.live(), **more}
        return self.bridge.commit(
            spec, TEXT, preview_digest=digest, idempotency_key="k", run_id=RUN, **facts
        )

    def ready(self, tool=READ):
        self.hub.decide(self.preview(tool).refusal.as_dict())
        return self.preview(tool).preview_digest


@pytest.fixture
def host(hub, tmp_path):  # noqa: F811
    return Host(hub, tmp_path)


# -- through the control plane ----------------------------------------------------------------


def test_only_granted_tools_are_mounted_and_a_revoked_grant_refuses(host):
    world = host.hub.world
    assert host.mounted == (POST, READ) and set(host.bridge.descriptions) == {POST, READ}
    spec = host.h.registry.spec(READ)
    for answer in (host.bridge.read(spec, TEXT), host.bridge.direct(spec, TEXT)):
        assert answer.refusal.code == "preview_required"

    world.env.agent(["mcp_tools", "loop:pause"], "stranger")
    stranger = Wire(host.remote, "stranger")
    # The tool is still in the registry, but the caller holds no grant for it.
    found = host.preview(bridge=host.bridge_for(stranger))
    assert found.refusal.code == "forbidden" and found.http_status == 403
    assert host.bridge_for(stranger).mount(host.h.registry) == ()
    assert READ not in host.h.registry.names()

    host.bridge.mount(host.h.registry)
    world.store.revoke_grant(world.owner, world.project, world.granted["grant_id"], "r",
                             {"reason": "done"})  # fmt: skip
    _, (refused,) = host.run(call())
    assert refused["refusal"]["code"] == "grant_revoked" and host.hub.server.calls == []


def test_an_approved_read_taints_the_run_and_stops_its_platform_writes(host):
    out, (asked, read, memory) = host.run(call(), call(), MEMORY, approve=True)
    assert out.state == "completed" and asked["refusal"]["code"] == "approval_required"
    assert read["untrusted"] is True and read["output"]["result"]["outcome"] == "succeeded"
    assert memory["refusal"]["code"] == "memory_write_tainted"
    world = host.hub.world
    assert "ext_untrusted" in world.store.run_taint(world.agent, world.project, RUN)
    assert len(host.hub.server.calls) == 1


def test_a_write_waits_for_the_owner(host):
    _, (refused,) = host.run(call(POST))
    refusal = refused["refusal"]
    assert refusal["code"] == "approval_required" and refusal["escalation"] is True
    assert refusal["approval_id"] and refusal["expires_at"]
    assert host.hub.server.calls == []
    host.hub.decide(refusal)
    done = host.commit(host.preview(POST).preview_digest, POST)
    assert done.output["outcome"] == "succeeded" and "ext_untrusted" in done.taint_labels
    assert len(host.hub.server.calls) == 1


def test_the_live_facts_reach_the_control_plane(host):
    killed = lambda: LiveRun(RUN, RUN, Guards(True, False, False, False), "scout")  # noqa: E731
    spec = host.h.registry.spec(READ)
    assert host.bridge.preview(spec, TEXT, run_id=RUN, live=killed).refusal.code == "killed"
    host.preview(involvement_level="unheard_of")
    host.bridge.preview(spec, TEXT, run_id=RUN, live=host.live(), taint_labels={"ext_untrusted"})
    facts = [sent[2]["run"] for sent in host.wire.external[-2:]]
    assert facts[0]["involvement_level"] == "hands_on"
    assert facts[1]["taint_labels"] == ["ext_untrusted"] and not any(facts[1]["guards"].values())

    before = len(host.wire.sent)
    assert host.bridge.preview(spec, TEXT, run_id=RUN).refusal.code == "tool_unavailable"
    other = host.bridge.preview(spec, TEXT, run_id="scout.2.w2", live=host.live())
    assert other.refusal.code == "tool_unavailable" and len(host.wire.sent) == before


# -- answers that are lost --------------------------------------------------------------------


def lost(*_):
    raise OSError(f"Bearer {TOKEN}")


def test_a_lost_preview_is_definite_and_a_lost_commit_is_unknown(host):
    digest = host.ready()
    for fault in (lost, lambda *_: (502, {}, {"detail": "x", "code": "response_bound"})):
        host.wire.fault = fault
        shown = host.preview()
        assert classify_outcome(shown) == "definitely_not_sent"
        assert shown.refusal.code == "tool_unavailable" and TOKEN not in repr(shown)
        before = len(host.wire.sent)
        found = host.commit(digest)
        assert classify_outcome(found) == "unknown" and TOKEN not in repr(found)
        assert found.taint_labels == ("ext_malformed",)
        assert len(host.wire.sent) == before + 1  # the bridge itself never asks again


def test_a_commit_whose_answer_was_lost_is_settled_from_the_ledger(host):
    digest = host.ready()
    # Not recorded yet: a run that has ended can neither make the call nor settle it.
    early = host.commit(digest, live=None)
    assert not settles(early) and host.hub.server.calls == []

    host.wire.fault = lambda method, path, answer: (answer(), lost())
    assert classify_outcome(host.commit(digest)) == "unknown"
    host.wire.fault = lambda method, path, answer: answer()
    for again in (host.commit(digest), host.commit(digest, live=None)):
        assert settles(again) and again.output["outcome"] == "succeeded"
    assert len(host.hub.server.calls) == 1


@pytest.mark.parametrize("tool", [READ, POST])
def test_a_resend_while_the_first_call_runs_is_unknown(host, tool):
    digest, again = host.ready(tool), []

    def answer(_message):
        again.extend([host.commit(digest, tool), host.commit(digest, tool, live=None)])
        return {"content": [{"type": "text", "text": "ok"}]}

    host.hub.server.answer = answer
    first = host.commit(digest, tool)
    assert first.output["outcome"] == "succeeded" and len(again) == 2
    for found in again:
        assert classify_outcome(found) == "unknown" and not settles(found)
        assert found.refusal.code == "tool_call_uncertain"
        assert "ext_malformed" in found.taint_labels
    statuses = [status for path, status in host.wire.answered if path.endswith("/commit")]
    assert statuses == [503, 503, 200]
    assert settles(host.commit(digest, tool)) and len(host.hub.server.calls) == 1


def test_the_loop_waits_for_a_slow_call_and_keeps_the_labels_of_each_unknown_answer(host):
    release, running, threads, slept = threading.Event(), threading.Event(), [], []

    def slow(_message):
        running.set()
        assert release.wait(30)
        return {"content": [{"type": "text", "text": "ok"}]}

    def fault(_method, path, answer):
        if path.endswith("/commit") and not threads:
            threads.append(threading.Thread(target=answer))
            threads[0].start()
            assert running.wait(30)
            lost()  # the host gives up while the control plane still waits
        return answer()

    def sleep(_seconds):
        slept.append(fold(host.h.log, RUN).taint_labels)
        if len(slept) == 2:  # the resend was answered while the call was still running
            release.set()
            threads[0].join(30)

    host.hub.server.answer, host.wire.fault, host.sleep = slow, fault, sleep
    try:
        out, (_, read) = host.run(call(), call(), approve=True)
    finally:
        release.set()
    assert out.state == "completed" and read["output"]["result"]["outcome"] == "succeeded"
    assert len(slept) == 2 and all("ext_malformed" in labels for labels in slept)
    assert {"ext_malformed", "ext_untrusted"} <= fold(host.h.log, RUN).taint_labels
    assert len(host.hub.server.calls) == 1


def test_only_commits_use_the_transport_that_outwaits_the_broker(host):
    slow = Wire(host.remote)
    host.bridge = host.bridge_for(host.wire, commit_transport=slow)
    host.commit(host.ready())
    assert [path.rsplit("/", 1)[-1] for _, path, _, _ in slow.sent] == ["commit"]
    assert not any(path.endswith("/commit") for _, path, _, _ in host.wire.sent)
    assert agent_supervisor.EXTERNAL_COMMIT_TIMEOUT > SOCKET_TIMEOUT


def test_a_listing_that_fails_or_cannot_be_read_mounts_nothing(host):
    good = host.wire.request("GET", host.bridge._base, None, None)[2]
    for fault, code in (
        (lost, "external_tools_unlisted"),
        (lambda *_: (500, {}, {}), "external_tools_unlisted"),
        (lambda *_: (200, {}, {**good, "project_id": "other"}), "external_tools_malformed"),
        (lambda *_: (200, {}, {**good, "offered": [*good["offered"], 1]}),
         "external_tools_malformed"),
    ):  # fmt: skip
        host.wire.fault, warned = fault, []
        bridge = host.bridge_for(host.wire, warn=warned.append)
        assert bridge.mount(host.h.registry) == () and warned == [code]
        assert READ not in host.h.registry.names() and bridge.descriptions == {}


# -- the agent host's flag --------------------------------------------------------------------


@pytest.fixture
def service(host, tmp_path, monkeypatch):
    """``tessera-agents serve`` up to its first pass; returns the exit code and hosted agents."""

    def transport(*_args, timeout=30):
        host.timeouts.append(timeout)
        return host.wire

    host.timeouts = []
    startup = types.ModuleType("tessera_agent.service_startup")
    startup.ADMISSION_FILE, startup.StartupBlocked = "admission", ValueError
    startup.refuse_forbidden_environment = lambda env: None
    startup.credential_root = lambda env: tmp_path
    startup.token_reference = lambda root, name: "unused"
    startup.require_model_credential = startup.require_api_key_file = None
    monkeypatch.setitem(sys.modules, "tessera_agent.service_startup", startup)
    monkeypatch.setattr(agent_credential_guard, "check_agent_credential", lambda t: None)
    monkeypatch.setattr(agent_supervisor, "HttpControlTransport", transport)
    monkeypatch.setattr(agent_supervisor, "report_ready", lambda: None)
    read, policy = agent_supervisor._owner_only_file, agent_supervisor.load_policy
    monkeypatch.setattr(
        agent_supervisor, "_owner_only_file",
        lambda path, trusted, *a, **k: read(path, frozenset({UID}), *a, **k),
    )  # fmt: skip
    monkeypatch.setattr(
        agent_supervisor, "load_policy",
        lambda path, trusted_uids=(0,): policy(path, trusted_uids=(UID,)),
    )  # fmt: skip
    seen = {}

    def supervisor(store, hosted, refused, load):
        seen.update(hosted=hosted, refused=refused)
        return SimpleNamespace(serve=lambda _poll: 0)

    monkeypatch.setattr(agent_supervisor, "AgentSupervisor", supervisor)
    agents = tmp_path / "agents"
    agents.mkdir(mode=0o700)

    def private(path, text):
        path.write_text(text)
        path.chmod(0o600)

    private(tmp_path / "manifest.json", MANIFEST.read_text())

    def start(*flags, tools=("stop",)):
        project = host.hub.world.project
        private(agents / "scout.json", json.dumps(
            {"version": 1, "agent": "scout", "project_id": project, "goal": "g",
             "tools": list(tools)}))  # fmt: skip
        private(agents / "scout.policy.json", json.dumps(
            AgentPolicy(agent="scout", project_id=project).as_dict()))  # fmt: skip
        host.wire.sent.clear()
        code = agent_supervisor.main(
            ["serve", "--agents-dir", str(agents), "--state-dir", str(tmp_path / "svc"),
             "--control-url", "http://127.0.0.1:9", "--destination", "planner.local",
             "--manifest", str(tmp_path / "manifest.json"), *flags]
        )  # fmt: skip
        return code, seen["hosted"], seen["refused"]

    return start


def test_without_the_flag_no_bridge_is_attached_and_nothing_is_asked(host, service, capsys):
    code, (hosted,), refused = service()
    assert (code, refused) == (0, []), capsys.readouterr().err
    assert hosted.loop.router.external is None and host.wire.external == []
    assert "warning: external_tools" not in capsys.readouterr().err
    _, hosted, _ = service(tools=("stop", READ))
    assert hosted == [] and host.wire.external == []


def test_with_the_flag_granted_tools_are_mounted_on_the_agents_loop(host, service, capsys):
    code, hosted, _ = service("--external-mcp-tools", tools=("stop", READ))
    assert code == 0 and hosted, capsys.readouterr().err
    loop = hosted[0].loop
    assert isinstance(loop.router.external.inner, RemoteExternalMcpTools)
    assert {READ, POST} <= set(loop.registry.names())
    assert [sent[0] for sent in host.wire.external] == ["GET"]
    assert host.timeouts == [30, agent_supervisor.EXTERNAL_COMMIT_TIMEOUT]


def test_a_failed_listing_refuses_only_an_agent_that_needs_the_tools(host, service, capsys):
    host.wire.fault = lambda method, path, answer: (
        lost() if "agent-external-tools" in path else answer()
    )
    code, (hosted,), refused = service("--external-mcp-tools")
    assert (code, refused) == (0, []) and READ not in hosted.loop.registry.names()
    code, hosted, (refused,) = service("--external-mcp-tools", tools=("stop", READ))
    assert (code, hosted, refused.agent) == (0, [], "scout")
    said = capsys.readouterr().err
    assert "scout: warning: external_tools_unlisted" in said
    assert "external_tool_not_granted" in said and TOKEN not in said


# -- the control plane's data classes ---------------------------------------------------------


def classes_file(tmp_path, value, mode=0o600):
    path = tmp_path / "classes.json"
    path.write_text(value if isinstance(value, str) else json.dumps(value))
    path.chmod(mode)
    return path


def test_a_destination_receives_only_what_the_operator_set(host, tmp_path):
    from fastapi.testclient import TestClient

    state, ready = host.hub.world.env.state, host.ready()
    every = {"planner.local": sorted(ALL_CLASSES)}
    for setting, code in (
        (None, "data_class_refused"),
        ({"elsewhere.local": ["public"]}, "data_class_refused"),
        ({"planner.local": []}, "data_class_refused"),
        (every, None),
    ):
        loaded = None if setting is None else load_file(classes_file(tmp_path, setting))
        app = create_app(state, mcp_broker=host.hub.wire, mcp_destination_data_classes=loaded)
        host.remote.client = TestClient(app, raise_server_exceptions=False)
        found = host.preview().refusal
        assert (found and found.code) == code
    assert host.commit(ready).output["outcome"] == "succeeded"


@pytest.mark.parametrize(
    "bad",
    ["{", "[]", '{"a": "public"}', '{"a": ["secret"]}', '{"a": ["public", "public"]}',
     '{"a": [1]}', '{"": ["public"]}', '{"a ": ["public"]}', '{"a": [], "a": ["private"]}'],
)  # fmt: skip
def test_a_malformed_classes_file_stops_the_start(tmp_path, capsys, bad):
    path = classes_file(tmp_path, bad)
    with pytest.raises(DestinationClassesRefused) as refused:
        load_file(path)
    assert refused.value.code == "mcp_destination_classes_malformed"
    state = tmp_path / "state"
    state.mkdir()
    code = cli.main(["serve", "--check-config", "--port", "8080", "--state-dir", str(state),
                     "--mcp-destination-data-classes", str(path)])  # fmt: skip
    assert code == exit_codes.CONFIG_REFUSED
    assert "mcp_destination_classes_malformed" in capsys.readouterr().err


def test_an_unsafe_classes_file_is_refused(tmp_path):
    good = classes_file(tmp_path, {"a": ["public"]})
    assert load_file(good) == {"a": frozenset({"public"})}
    link = tmp_path / "link.json"
    link.symlink_to(good)
    writable = tmp_path / "writable.json"
    writable.write_text("{}")
    writable.chmod(0o620)
    for path in (link, writable, tmp_path, tmp_path / "missing.json"):
        with pytest.raises(DestinationClassesRefused) as refused:
            load_file(path)
        assert refused.value.code == "mcp_destination_classes_unsafe_file"


def test_serve_hands_the_setting_to_the_app(tmp_path, monkeypatch):
    given = {}

    def app(*_args, **kwargs):
        given.update(kwargs)
        raise RuntimeError("stop here")

    monkeypatch.setattr(cli, "create_app", app)
    state = tmp_path / "state"
    state.mkdir()
    for flags, expected in (
        ([], None),
        (["--mcp-destination-data-classes", str(classes_file(tmp_path, {"a": ["public"]}))],
         {"a": frozenset({"public"})}),
    ):  # fmt: skip
        with pytest.raises(RuntimeError, match="stop here"):
            cli.main(["serve", "--port", "8080", "--state-dir", str(state), *flags])
        assert given["mcp_destination_data_classes"] == expected
