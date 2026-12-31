"""End to end: the on-platform agent runtimes, the real MCP server and the real control app.

Every part is the production one except the model. The control app is served over loopback HTTP
(the MCP server is a child process that knows control only by ``TESSERA_CONTROL_URL``), the
credentials are minted by the owner through ``POST /credentials``, and ``McpToolBridge`` launches
``python -m tessera_mcp.server`` itself. There are two on-platform runtimes, and by design only
one of them speaks MCP:

* ``AgentLoop`` (ADR 0203) never uses MCP. Its tools are the control plane's tool registry
  (ADR 0201), run by ``ControlToolExecutor`` over ``HttpControlTransport``, the live agent
  host's own transport. Its stop, kill and owner answers come from the control plane
  (``ControlSignals``). MCP meets it at one point: ``tessera_pause_agent_loop`` engages the
  kill-switch marker that every run reads.
* the reasoning runtime (``remote_reasoning_runtime.main``) drives the Messages API tool loop
  through ``McpToolBridge``. Its tests run ``main`` itself: credential guard, catalog and registry
  pins, grant fence, spend ledger, tool loop and provenance delivery. Only the HTTPS transport to
  the model is replaced, by ``ScriptedModel``.

"Pause" differs too. A recorded ``agent-loop/pause`` is a record and stops nothing by itself; the
marker does. A run waiting for the owner, and a reasoning loop parked by a rate limit, resume; a
stopped or killed run is over.

No network beyond loopback: the autouse ``guard`` fixture fails a test that connects anywhere
else, from this process or from an MCP server child (``mcp_child_guard/sitecustomize.py``), or
opens the real model transport, and one that leaves an MCP child or bridge thread behind.
"""

# ruff: noqa: F811
from __future__ import annotations

import copy
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp_required import require_mcp

require_mcp()

import reasoning_grant_world  # noqa: E402
import uvicorn  # noqa: E402
from campaign_fixture import Env, declare_snapshot_public  # noqa: E402
from provider_trust_fixture import DERIVED, install_trust  # noqa: E402
from reasoning_grant_world import DESTINATION, ReasoningGrant  # noqa: E402
from test_agent_authority import post, prepared  # noqa: E402, F401
from test_anthropic_runtime_integration import MODEL, make_profile, private  # noqa: E402
from test_research_experiments import content as experiment_content  # noqa: E402

import tessera_agent.remote_reasoning_runtime as rr  # noqa: E402
from tessera_agent import anthropic_messages  # noqa: E402
from tessera_agent.agent_loop import (  # noqa: E402
    AgentLoop,
    CombinedSignals,
    ControlSignals,
    ControlToolExecutor,
    FakeProvider,
    LocalSignals,
    RunLimits,
    SyntheticSpendControl,
    mount_loop_tools,
    replay,
)
from tessera_agent.agent_run_log import RunLog  # noqa: E402
from tessera_agent.agent_supervisor import HttpControlTransport  # noqa: E402
from tessera_agent.anthropic_messages import COUNT_URL  # noqa: E402
from tessera_agent.mcp_tool_bridge import (  # noqa: E402
    McpToolBridge,
    ToolBridgeBlocked,
    catalog_sha256,
)
from tessera_agent.model_spend_client import SpendLedger  # noqa: E402
from tessera_agent.provenance_client import ProvenanceClient  # noqa: E402
from tessera_agent.remote_reasoning_store import ReasoningStore  # noqa: E402
from tessera_control.api import create_app  # noqa: E402
from tessera_control.migrations import LATEST_SCHEMA_VERSION  # noqa: E402
from tessera_control.tool_registry import platform_registry  # noqa: E402

SRC = Path(__file__).resolve().parents[1] / "src"
CHILD_GUARD = Path(__file__).resolve().parent / "mcp_child_guard"
MODEL_KEY = "sk-ant-SYNTHETIC-e2e-key-never-sent"
PROMPT = "Compare the two basis sets and propose one cheap campaign."
ACTIONS = [
    "context:read",
    "authority:consume",
    "campaign:submit",
    "campaign:read",
    "experiments:read",
    "experiments:propose",
    "loop:pause",
    "model_spend:record",
    "notebook:read",
    "provenance:append",
]
READ_TOOLS = ["tessera_status", "tessera_list_campaigns", "tessera_experiments_list"]
LOOP_TOOLS = [
    "tessera_status",
    "tessera_list_campaigns",
    "tessera_validate_campaign_spec",
    "tessera_submit_campaign",
    "tessera_get_campaign",
    "ask_owner",
    "stop",
]


# -- isolation ---------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def guard(monkeypatch, tmp_path):
    """No connection leaves loopback, here or in an MCP child, the real model transport
    is never opened, and every MCP child and bridge thread a test started is gone when it ends."""
    escaped, bridges = [], []
    for name in ("connect", "connect_ex"):
        real = getattr(socket.socket, name)

        def checked(sock, address, _real=real):
            if sock.family != socket.AF_UNIX and address[0] not in ("127.0.0.1", "::1"):
                escaped.append(address)
                raise AssertionError(f"non-loopback connection to {address}")
            return _real(sock, address)

        monkeypatch.setattr(socket.socket, name, checked)

    def no_model_http(self, url, *args, **kwargs):
        escaped.append(url)
        raise AssertionError("a real model call was attempted")

    monkeypatch.setattr(anthropic_messages.AllowlistedTransport, "_open", no_model_http)

    # The child must run this checkout, whatever the interpreter has installed. The bridge gives
    # it no PYTHONPATH by design. The test's only changes to the launch are that variable, led by
    # the directory whose ``sitecustomize`` applies the loopback rule in the child, and the log
    # that module writes.
    child_log = tmp_path / "mcp-child-guard.log"
    child_log.touch()
    injected = {
        "PYTHONPATH": os.pathsep.join([str(CHILD_GUARD), str(SRC)]),
        "TESSERA_TEST_CHILD_GUARD_LOG": str(child_log),
    }
    production_environment = McpToolBridge.environment
    monkeypatch.setattr(
        McpToolBridge, "environment", lambda self: {**production_environment(self), **injected}
    )
    start = McpToolBridge.start

    def tracked(self):
        bridges.append(self)
        start(self)

    monkeypatch.setattr(McpToolBridge, "start", tracked)
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_TESSERA_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    yield SimpleNamespace(
        bridges=bridges, production_environment=production_environment, child_log=child_log
    )
    for sig, handler in handlers.items():
        signal.signal(sig, handler)
    leaked = [
        b for b in bridges if b._process is None or b._process.returncode is None
        or b._thread.is_alive()
    ]  # fmt: skip
    for bridge in bridges:
        bridge.close()
    assert not leaked, "an MCP server child or its bridge thread outlived the test"
    assert not escaped
    child_lines = child_log.read_text().splitlines()
    assert [line for line in child_lines if not line.startswith("loaded ")] == []
    unguarded = {f"loaded {b._process.pid}" for b in bridges} - set(child_lines)
    assert not unguarded, "an MCP server child ran without the loopback rule"


# -- the world ---------------------------------------------------------------------------------


class Served:
    """The control app on real loopback HTTP, recording ``(method, path, status)``."""

    def __init__(self, app):
        self.requests: list[tuple[str, str, int]] = []

        async def recording(scope, receive, send):
            async def seen(message):
                if message["type"] == "http.response.start":
                    self.requests.append((scope["method"], scope["path"], message["status"]))
                await send(message)

            await app(scope, receive, seen if scope["type"] == "http" else send)

        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        self.origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        self.server = uvicorn.Server(
            uvicorn.Config(recording, log_level="critical", access_log=False)
        )
        self.thread = threading.Thread(target=self.server.run, kwargs={"sockets": [sock]})
        self.thread.daemon = True
        self.thread.start()
        deadline = time.monotonic() + 30
        while not self.server.started:
            assert self.thread.is_alive() and time.monotonic() < deadline, "control did not start"
            time.sleep(0.01)

    def close(self):
        self.server.should_exit = True
        self.thread.join(timeout=15)
        assert not self.thread.is_alive()


class World:
    """One project with an owner, a person, a worker, a released snapshot and one enrolled agent
    holding a human-issued authority grant; all of it behind the served control app."""

    def __init__(self, prepared, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(reasoning_grant_world, "AGENT_ACTIONS", ACTIONS)
        self.tmp, self.monkeypatch, self.capsys = tmp_path, monkeypatch, capsys
        self.stores = []
        self.grant = ReasoningGrant(prepared, MODEL)
        self.client, self.project, self.owner = prepared[1], prepared[4], prepared[2]
        self.token = self.grant.token
        (snapshot,) = self.rows("SELECT id, digest FROM source_snapshots")
        declare_snapshot_public(prepared[0], snapshot["id"])
        worker = prepared[6]["id"]
        install_trust({"local-docker": (DERIVED, [worker])})
        self.seed = SimpleNamespace(
            snapshot_id=snapshot["id"], snapshot_digest=snapshot["digest"], worker={"id": worker}
        )
        # ``prepared`` holds the whole first limit for its execution grant.
        limits = {
            "expected_revision": 1,
            "currency": "USD",
            "monetary_limit_cents": 1000,
            "max_concurrency": 4,
        }
        raised = self.client.put(
            f"{self.base}/execution-limits",
            json=limits,
            headers={**self.owner, "Idempotency-Key": "e2e-limits"},
        )
        assert raised.status_code == 200, raised.text
        self.grant.limits(per_call=5, daily=50)
        self.person = self._person()
        self.app = create_app(prepared[0])
        self.served = Served(self.app)
        self.token_file = private(tmp_path / "agent-token", self.token)
        self.credentials = tmp_path / "credentials"
        self.credentials.mkdir(mode=0o700)
        private(self.credentials / "agent-token", self.token)
        private(self.credentials / "anthropic-api-key", MODEL_KEY + "\n")

    @property
    def base(self):
        return f"/projects/{self.project}"

    def _credential(self, **body):
        token = "synthetic-e2e-" + os.urandom(16).hex()
        expires = (datetime.now(UTC) + timedelta(hours=2)).isoformat()
        found = {"token": token, "audience": "control", "expires_at": expires, **body}
        post(self.client, self.owner, "/credentials", found)
        return token

    def _person(self):
        return {"Authorization": "Bearer " + self._credential(kind="human_session")}

    def enroll(self, *actions):
        """Another agent credential of this project; its token."""
        external = {"destination": DESTINATION, "actions": list(actions)}
        return self._credential(kind="agent", project_id=self.project, external_agent=external)

    def rows(self, sql, *args):
        return self.grant.rows(sql, *args)

    def spec(self, **overrides):
        """A one-stage local campaign; nothing here runs it."""
        spec = Env.spec(self.seed, **overrides)
        spec["stages"] = spec["stages"][:1]
        return spec

    def campaigns(self):
        return [dict(r) for r in self.rows("SELECT id, status, spec_digest FROM campaigns")]

    def approve(self, campaign, headers=None):
        """The approve route over loopback, by the person unless ``headers`` says otherwise."""
        body = {
            "expected_revision": campaign["revision"],
            "expected_spec_digest": campaign["spec_digest"],
        }
        return self.http("POST", f"/campaigns/{campaign['id']}/approve", body, headers)

    def http(self, method, path, body=None, headers=None):
        headers = headers or self.person
        token = headers["Authorization"].removeprefix("Bearer ")
        transport = HttpControlTransport(
            self.served.origin, token, headers.get("X-Agent-Destination")
        )
        key = None if method == "GET" else "e2e-" + os.urandom(8).hex()
        status, _, answer = transport.request(method, path, body, key)
        return status, answer

    # -- MCP -----------------------------------------------------------------------------------
    def bridge(self, allowed, *, token=None, options=()):
        """The real bridge to the real server; ``options`` are server command-line options."""
        token_file = self.token_file
        if token is not None:
            token_file = private(self.tmp / f"token-{os.urandom(4).hex()}", token)
        command = [sys.executable, "-m", "tessera_mcp.server", *options] if options else None
        return McpToolBridge(
            allowed=frozenset(allowed),
            control_url=self.served.origin,
            project_id=self.project,
            destination=DESTINATION,
            token_file=token_file,
            server_command=command,
        )

    # -- the reasoning runtime -----------------------------------------------------------------
    def reason(self, model, tools, *, run_id="run1", command="run", **over):
        """``remote_reasoning_runtime.main``; ``(exit code, printed receipt)``."""
        root = self.tmp / "reasoning" / run_id
        if not root.exists():
            root.mkdir(parents=True)
            permissions = [{"action": "*", "resource": "*", "effect": "deny"}]
            permissions += [{"action": t, "resource": "*", "effect": "allow"} for t in tools]
            profile = make_profile(
                run_id=run_id,
                prompt_sha256=hashlib.sha256(PROMPT.encode()).hexdigest(),
                control_url=self.served.origin,
                agent_token_env="T_AGENT",
                max_steps=8,
                max_tokens=32768,
                permissions=permissions,
                **(
                    {"tool_catalog_sha256": self.catalog_pin(tools)}
                    | self.grant.profile_fields()
                    | over
                ),
            )
            profile["limits"] |= {
                "daily_token_cap": 100_000,
                "max_tool_calls": 12,
                "max_tool_result_bytes": 65536,
            }
            private(root / "profile.json", json.dumps(profile))
            private(root / "prompt.txt", PROMPT)
        self.monkeypatch.setenv("T_AGENT", self.token)
        self.monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(self.credentials))
        # The adapter builds its own transport; the scripted model takes that one place.
        self.monkeypatch.setattr(anthropic_messages, "AllowlistedTransport", lambda _: model)
        argv = [command, "--profile", str(root / "profile.json"), "--state-dir"]
        argv.append(str(root / "state"))
        if command == "run":
            argv += ["--prompt-file", str(root / "prompt.txt")]
        self.capsys.readouterr()
        code = rr.main(argv)
        printed = self.capsys.readouterr().out.strip().splitlines()
        return code, json.loads(printed[-1]) if printed else None

    def catalog_pin(self, tools):
        """What ``catalog`` prints for an operator to pin, from the live server."""
        with self.bridge(tools) as bridge:
            return catalog_sha256(bridge.tools())

    # -- the agent loop ------------------------------------------------------------------------
    def loop(self, provider, *, token=None):
        """``AgentLoop`` wired as the live host wires it: HTTP to control with the agent's own
        token, and both the local marker and the control plane as signals."""
        state = self.tmp / "loop-state"
        self.marker = self.tmp / "kill" / "agent-loop.kill"
        self.marker.parent.mkdir(mode=0o700, exist_ok=True)
        store = ReasoningStore(state)
        log = RunLog(store)
        transport = HttpControlTransport(self.served.origin, token or self.token, DESTINATION)
        registry = platform_registry(self.app)
        mount_loop_tools(registry)
        loop = AgentLoop(
            store=store,
            registry=registry,
            provider=provider,
            executor=ControlToolExecutor(transport, self.project),
            ledger=SpendLedger(SyntheticSpendControl(), self.project, "fake", "fake-scripted"),
            signals=CombinedSignals(
                LocalSignals(log, self.marker), ControlSignals(transport, self.project)
            ),
            project_id=self.project,
        )
        self.stores.append(store)
        return loop

    def close(self):
        for store in self.stores:
            store.close()
        self.served.close()
        self.client.close()


@pytest.fixture
def world(prepared, tmp_path, monkeypatch, capsys):
    found = World(prepared, tmp_path, monkeypatch, capsys)
    yield found
    found.close()


# -- the scripted models -----------------------------------------------------------------------


class ScriptedModel:
    """The Messages API stand-in. Each reply is a list of ``(tool, arguments)`` calls, a final
    text, a whole ``(status, headers, body)`` answer, or a function of the request's messages
    that returns one (so a turn can use what a tool answered, or act mid-run)."""

    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []

    def post_json(self, url, headers, body, *, timeout=None):
        assert headers["x-api-key"] == MODEL_KEY
        if url == COUNT_URL:
            return 200, {}, {"input_tokens": 100}
        assert self.replies, "the model was called more often than scripted"
        body = copy.deepcopy(body)
        self.requests.append(body)
        reply = self.replies.pop(0)
        if callable(reply):
            reply = reply(body["messages"])
        if isinstance(reply, tuple):
            return reply
        content, stop = [{"type": "text", "text": "working"}], "tool_use"
        if isinstance(reply, str):
            content, stop = [{"type": "text", "text": reply}], "end_turn"
        else:
            turn = len(self.requests)
            content += [
                {"type": "tool_use", "id": f"toolu_{turn}_{i}", "name": name, "input": arguments}
                for i, (name, arguments) in enumerate(reply)
            ]
        usage = {"input_tokens": 100, "output_tokens": 50}
        return 200, {}, {"model": MODEL, "stop_reason": stop, "content": content, "usage": usage}


def tool_results(messages):
    """The latest turn's tool results: ``[(is_error, text)]``."""
    return [(block["is_error"], block["content"]) for block in messages[-1]["content"]]


class LiveProvider:
    """``FakeProvider`` whose entries may be functions of the conversation, run mid-step."""

    synthetic, provider_id, model = True, "fake", "fake-scripted"

    def __init__(self, *script):
        self.script, self.steps = script, 0

    def worst_case_cents(self, messages, tools):
        return 1

    def step(self, messages, tools):
        self.steps += 1
        turn = sum(1 for m in messages if m.get("role") == "assistant")
        entry = self.script[turn]
        entry = entry(messages) if callable(entry) else entry
        return FakeProvider([{"text": ""}] * turn + [entry]).step(messages, tools)

    def for_child(self, child_run_id, goal):
        raise AssertionError("no subtasks here")


def calls(*named):
    return {
        "tool_calls": [
            {"id": f"{name}-{i}", "name": name, "arguments": arguments}
            for i, (name, arguments) in enumerate(named)
        ]
    }


def ok(bridge, name, **arguments):
    text, is_error = bridge.call(name, arguments)
    assert not is_error, text
    return json.loads(text)


# -- the MCP bridge, server and control app ----------------------------------------------------


def test_bridge_environment_is_references_only_and_runs_this_checkout(world, guard):
    bridge = world.bridge(["tessera_status"])
    production = guard.production_environment(bridge)
    assert set(production) == {
        "TESSERA_CONTROL_URL",
        "TESSERA_AGENT_TOKEN_FILE",
        "TESSERA_PROJECT_ID",
        "TESSERA_AGENT_DESTINATION",
        "PATH",
        "PYTHONNOUSERSITE",
    }
    assert production["TESSERA_CONTROL_URL"].startswith("http://127.0.0.1:")
    assert world.token not in json.dumps(production)
    assert bridge.command() == [sys.executable, "-m", "tessera_mcp.server"]
    # The child imports the code under test, not another installed checkout.
    loaded = subprocess.run(
        [sys.executable, "-c", "import tessera_mcp.server as s; print(s.__file__)"],
        env=bridge.environment(), cwd="/", capture_output=True, text=True, check=True,
    )  # fmt: skip
    assert Path(loaded.stdout.strip()) == SRC / "tessera_mcp" / "server.py"


def test_the_mcp_child_is_held_to_loopback_too(tmp_path, guard):
    """The rule ``guard`` relies on works in a child launched with the bridge's environment."""
    bridge = McpToolBridge(
        allowed=frozenset(["tessera_status"]),
        control_url="http://127.0.0.1:1",
        project_id="p",
        destination=DESTINATION,
        token_file=private(tmp_path / "token", "synthetic-token"),
    )
    # 192.0.2.1 is reserved for documentation; the rule refuses it before any packet is sent.
    probe = """
import socket
with socket.create_server(("127.0.0.1", 0)) as server:
    socket.create_connection(server.getsockname()).close()
for name in ("connect", "connect_ex"):
    with socket.socket() as sock:
        sock.settimeout(1)
        try:
            getattr(sock, name)(("192.0.2.1", 9))
        except AssertionError:
            print("refused")
"""
    ran = subprocess.run(
        [sys.executable, "-c", probe],
        env=bridge.environment(), cwd="/", capture_output=True, text=True, check=True,
    )  # fmt: skip
    assert ran.stdout.split() == ["refused", "refused"]
    loaded, *escaped = guard.child_log.read_text().splitlines()
    assert loaded.startswith("loaded ")
    assert len(escaped) == 2 and all("192.0.2.1" in line for line in escaped)
    guard.child_log.write_text("")  # these violations were the point


def test_agent_authenticates_discovers_and_only_reaches_allowed_tools(world):
    (version,) = world.rows("SELECT schema_version FROM schema_meta")
    assert version["schema_version"] == LATEST_SCHEMA_VERSION
    with world.bridge([*READ_TOOLS, "tessera_submit_campaign"]) as bridge:
        offered = bridge.tools()
        assert [t["name"] for t in offered] == sorted([*READ_TOOLS, "tessera_submit_campaign"])
        assert all(t["description"] and t["input_schema"]["type"] == "object" for t in offered)
        assert bridge.read_only_tools() == frozenset(READ_TOOLS)

        status = ok(bridge, "tessera_status")
        assert status["project_id"] == world.project
        assert status["destination"] == DESTINATION
        assert sorted(status["actions"]) == sorted(ACTIONS)

        # A tool the server has but the allowlist does not: refused in the bridge.
        before = len(world.served.requests)
        assert bridge.call("tessera_get_campaign", {"campaign_id": "c"}) == (
            "tool not permitted",
            True,
        )
        assert len(world.served.requests) == before


def test_a_scope_the_credential_lacks_is_refused_at_every_layer(world):
    reader = world.enroll("context:read", "campaign:read")
    # The server never registers the tool, so an allowlist that names it does not start a run.
    with world.bridge(["tessera_submit_campaign"], token=reader) as bridge:
        with pytest.raises(ToolBridgeBlocked, match="tool_catalog_changed"):
            bridge.tools()
    # Even with the tool forced on, control refuses the write itself.
    with world.bridge(
        ["tessera_submit_campaign"], token=reader, options=["--campaign-tools"]
    ) as bridge:
        text, is_error = bridge.call(
            "tessera_submit_campaign", {"spec": world.spec(), "idempotency_key": "no-scope"}
        )
    assert is_error and "HTTP 403" in text
    assert ("POST", f"{world.base}/campaigns", 403) in world.served.requests
    assert world.campaigns() == []
    # An unknown token learns nothing: control refuses to say who it is.
    world.served.requests.clear()
    with world.bridge(["tessera_status"], token="synthetic-unknown-" + "x" * 30) as bridge:
        text, is_error = bridge.call("tessera_status", {})
    assert is_error and "HTTP 401" in text and world.project not in text
    assert ("GET", "/external-agent/status", 401) in world.served.requests


def test_campaign_proposal_waits_for_the_owner_and_the_agent_cannot_approve_it(world):
    allowed = [*READ_TOOLS, "tessera_submit_campaign", "tessera_get_campaign"]
    with world.bridge(allowed) as bridge:
        assert ok(bridge, "tessera_list_campaigns")["campaigns"] == []
        arguments = {"spec": world.spec(), "idempotency_key": "propose-1"}
        proposed = ok(bridge, "tessera_submit_campaign", **arguments)
        # The same request again is a replay, not a second proposal.
        assert ok(bridge, "tessera_submit_campaign", **arguments)["id"] == proposed["id"]
        (listed,) = ok(bridge, "tessera_list_campaigns")["campaigns"]
        assert listed["id"] == proposed["id"]

        view = ok(bridge, "tessera_get_campaign", campaign_id=proposed["id"])
        assert view["status"] == "submitted" and view["pending_human_approval"]
        status, _ = world.approve(view, world.grant.agent)
        assert status == 403
        assert world.rows("SELECT 1 FROM campaign_approvals") == []

        status, answer = world.approve(view)
        assert status == 200, answer
        view = ok(bridge, "tessera_get_campaign", campaign_id=proposed["id"])
        # Approval admits the campaign to the runner (none runs here).
        assert view["status"] == "running" and view["pending_human_approval"] == []


def test_experiment_proposal_is_locked_by_the_owner_not_the_agent(world):
    allowed = [
        "tessera_experiments_list",
        "tessera_experiment_status",
        "tessera_experiment_propose",
        "tessera_experiment_lock_preview",
        "tessera_experiment_lock_commit",
    ]
    with world.bridge(allowed) as bridge:
        made = ok(
            bridge,
            "tessera_experiment_propose",
            content=experiment_content(),
            idempotency_key="plan-1",
        )
        version = made["version"]
        # Regression: control hides run experiments from agents, and the un-narrowed list asked
        # for them too, so an enrolled agent's default read was always refused (HTTP 403).
        listed = ok(bridge, "tessera_experiments_list")
        assert listed["project_id"] is None  # no runs in this answer
        (found,) = listed["experiments"]
        assert (found["id"], found["state"]) == (made["id"], "draft")
        # Paging covers runs only, so it neither narrows the default read nor hides the plan.
        paged = ok(bridge, "tessera_experiments_list", offset=1, limit=1)
        assert (paged["project_id"], paged["experiments"]) == (None, [found])
        assert ok(bridge, "tessera_experiments_list", type="plan")["experiments"] == [found]
        # Asking for runs by name is still refused, never answered with something else.
        for narrowed in (
            {"type": "run"},
            {"type": "all"},
            {"project_id": world.project},
            {"project_id": "another-project"},
            {"project_id": world.project, "offset": 0, "limit": 1},
        ):
            text, is_error = bridge.call("tessera_experiments_list", narrowed)
            assert is_error and "HTTP 403" in text

        preview = ok(bridge, "tessera_experiment_lock_preview", version_id=version["id"])
        assert preview["self_approval"] is True
        text, is_error = bridge.call(
            "tessera_experiment_lock_commit",
            {
                "version_id": version["id"],
                "preview_digest": preview["preview_digest"],
                "expected_content_digest": version["content_digest"],
                "idempotency_key": "self-lock",
            },
        )
        assert is_error and "lock_escalated" in text
        found = ok(bridge, "tessera_experiment_status", experiment_id=made["id"])
        assert found["state"] == "draft"

        status, answer = world.http(
            "POST",
            f"/experiments/versions/{version['id']}/lock",
            {"expected_content_digest": version["content_digest"]},
        )
        assert status == 200, answer
        found = ok(bridge, "tessera_experiment_status", experiment_id=made["id"])
        assert found["state"] == "locked"
        assert found["current_content_digest"] == version["content_digest"]


# -- the reasoning runtime over MCP ------------------------------------------------------------


def test_reasoning_run_reads_proposes_and_delivers_its_provenance(world):
    """The whole journey in ``main``: the model reads through MCP, proposes a campaign, tries a
    tool it was not given, and every step reaches the control plane's provenance record."""
    tools = [*READ_TOOLS, "tessera_submit_campaign", "tessera_get_campaign"]
    seen = {}
    completion = "One campaign is proposed and waits for the owner."

    def propose(messages):
        status, campaigns, experiments = tool_results(messages)
        assert not status[0] and json.loads(status[1])["project_id"] == world.project
        assert not campaigns[0] and json.loads(campaigns[1])["campaigns"] == []
        assert not experiments[0] and json.loads(experiments[1])["experiments"] == []
        return [
            ("tessera_submit_campaign", {"spec": world.spec(), "idempotency_key": "reasoned-1"}),
            ("tessera_approve_campaign", {"campaign_id": "any"}),
        ]

    def reread(messages):
        submitted, approve = tool_results(messages)
        assert not submitted[0], submitted[1]
        assert approve == (True, "tool not permitted")
        seen["campaign"] = json.loads(submitted[1])["id"]
        return [("tessera_get_campaign", {"campaign_id": seen["campaign"]})]

    def finish(messages):
        ((is_error, text),) = tool_results(messages)
        assert not is_error and json.loads(text)["status"] == "submitted"
        return completion

    model = ScriptedModel([(name, {}) for name in READ_TOOLS], propose, reread, finish)
    code, receipt = world.reason(model, tools)
    assert (code, receipt["state"]) == (0, "completed"), receipt
    assert [(c["name"], c["status"]) for c in receipt["tool_calls"]] == [
        *((name, "succeeded") for name in READ_TOOLS),
        ("tessera_submit_campaign", "succeeded"),
        ("unlisted", "denied"),
        ("tessera_get_campaign", "succeeded"),
    ]
    assert [t["name"] for t in model.requests[0]["tools"]] == sorted(tools)
    (campaign,) = world.campaigns()
    assert (campaign["id"], campaign["status"]) == (seen["campaign"], "submitted")
    # Every billed turn is settled on the control plane's ledger.
    ledger = world.rows("SELECT status FROM model_spend_calls WHERE run_id='run1'")
    assert [row["status"] for row in ledger] == ["settled"] * 4

    # A run delivers a bounded batch; ``report`` delivers the rest.
    for _ in range(10):
        if receipt["provenance"]["delivery_complete"]:
            break
        _, receipt = world.reason(model, tools, command="report")
    coverage = receipt["provenance"]
    assert coverage["delivery_complete"] and coverage["pending"] == 0
    stored = world.rows(
        "SELECT record_id, credential_id, envelope_json FROM agent_provenance "
        "WHERE json_extract(envelope_json, '$.causation_id')='run1'"
    )
    assert len(stored) == coverage["recorded"]
    assert {row["credential_id"] for row in stored} == {world.grant.bounds["subject_credential_id"]}
    envelopes = [json.loads(row["envelope_json"]) for row in stored]
    turns = [e["tool_turn"] for e in envelopes if e.get("tool_turn")]
    assert sorted((t["turn"], t["calls"], t["denied"]) for t in turns) == [
        (1, 3, 0),
        (2, 2, 1),
        (3, 1, 0),
    ]
    # The agent reads its own record back through MCP; no prompt or completion is in it, or in
    # what control stored.
    with world.bridge(["tessera_notebook"]) as bridge:
        text, is_error = bridge.call("tessera_notebook", {})
    assert not is_error, text
    assert {row["record_id"] for row in stored} & set(text.split('"'))
    for recorded in (text, *(row["envelope_json"] for row in stored)):
        assert not [s for s in (PROMPT, completion, MODEL_KEY) if s in recorded]


def test_provenance_client_output_record_is_stored_once_and_needs_its_scope(world):
    grant = world.grant.issued
    proof = {
        "grant_id": grant["id"],
        "expected_revision": grant["revision"],
        "expected_epoch": grant["epoch"],
    }
    record = {
        "record_id": "e2e_output_1",
        "kind": "tool",
        "outcome": "succeeded",
        "correlation_id": "e2e_run_1",
        "tool_id": "tessera_submit_campaign",
        "content_digest": "sha256:" + "a" * 64,
        "references": {"grant_id": grant["id"]},
    }

    def append(token=world.token, proof=proof, **changes):
        with ProvenanceClient(world.served.origin, token, DESTINATION) as client:
            found = client.append(
                world.project, {**record, **changes}, proof, "e2e-" + os.urandom(8).hex()
            )
        return found.status, found.status_code, found.sequence

    first = append()
    assert first[0] == "accepted" and append() == first
    # The same record id never takes other content.
    assert append(outcome="failed") == ("rejected", 409, None)
    (row,) = world.rows("SELECT * FROM agent_provenance WHERE record_id='e2e_output_1'")
    assert row["sequence"] == first[2]
    assert json.loads(row["envelope_json"])["content_digest"] == record["content_digest"]

    # Nothing is recorded without a project-owned anchor, or by a credential without the scope.
    other = {"record_id": "e2e_output_2"}
    assert append(proof=None, references={}, **other) == ("rejected", 403, None)
    assert append(token=world.enroll("context:read"), **other) == ("rejected", 403, None)
    assert world.rows("SELECT 1 FROM agent_provenance WHERE record_id='e2e_output_2'") == []


def test_reasoning_grant_admits_only_read_only_mcp_tools(world):
    """A model-calls-only grant cannot narrow the credential's scopes server-side, so the runtime
    refuses any allowed tool the live server does not mark read-only, before a model call."""
    bounds = {
        "kind": "reasoning",
        "subject_credential_id": world.grant.bounds["subject_credential_id"],
        "destination": DESTINATION,
        "model": MODEL,
        "purpose": "plan critique",
        "provider_id": "anthropic",
        "actions": ["model:call"],
        "budget_cents": 50,
        "max_duration_seconds": 3600,
        "expires_at": world.grant.bounds["expires_at"],
    }
    issued = post(
        world.client, world.owner, f"{world.base}/agent-authority-grants", {"bounds": bounds}
    )
    over = {"grant_id": issued["id"], "revision": issued["revision"], "epoch": issued["epoch"]}

    model = ScriptedModel()
    code, receipt = world.reason(
        model, ["tessera_status", "tessera_submit_campaign"], run_id="writes", **over
    )
    assert (code, receipt["reason"]) == (rr.EXIT_BLOCKED, "tool_not_read_only")
    assert model.requests == [] and receipt["model_calls"] == []

    # The optional pin of the control plane's own registry view of these tools is honoured too.
    names = {"names": ["tessera_status"]}
    status, toolset = world.http("POST", "/agent-tools/toolset", names, world.grant.agent)
    assert status == 200, toolset
    over["tool_registry_digest"] = toolset["catalog_digest"]
    model = ScriptedModel([("tessera_status", {})], "Read only.")
    code, receipt = world.reason(model, ["tessera_status"], run_id="reads", **over)
    assert (code, receipt["state"]) == (0, "completed"), receipt


@pytest.mark.parametrize(
    ("pin", "reason"),
    [
        ("tool_catalog_sha256", "tool_catalog_changed"),
        ("tool_registry_digest", "catalog_digest_mismatch"),
    ],
)
def test_a_changed_tool_catalog_blocks_the_run_before_any_model_call(world, pin, reason):
    model = ScriptedModel()
    code, receipt = world.reason(model, ["tessera_status"], **{pin: "0" * 64})
    assert (code, receipt["reason"]) == (rr.EXIT_BLOCKED, reason)
    assert model.requests == []


def test_reasoning_stop_requested_mid_run_ends_before_the_next_tool(world):
    """A stop request, recorded the way the ``stop`` command records it, lands while a model call
    is in flight: that turn's tool is never run, and the closed run is not reopened."""
    tools = ["tessera_status", "tessera_submit_campaign"]
    write = [("tessera_submit_campaign", {"spec": world.spec(), "idempotency_key": "late"})]

    def stop_then_write(_messages):
        store = ReasoningStore(world.tmp / "reasoning" / "run1" / "state")
        store.stop("run1")
        store.close()
        return write

    model = ScriptedModel([("tessera_status", {})], stop_then_write)
    code, receipt = world.reason(model, tools)
    assert (code, receipt["state"], receipt["reason"]) == (
        rr.EXIT_BLOCKED,
        "stop_acknowledged",
        "stop_requested",
    )
    assert [c["status"] for c in receipt["tool_calls"]] == ["succeeded", "refused"]
    assert world.campaigns() == []
    code, again = world.reason(ScriptedModel(), tools)
    assert (code, again["state"]) == (rr.EXIT_BLOCKED, "stop_acknowledged")


def test_owner_revoking_the_grant_mid_run_stops_the_reasoning_loop(world):
    def revoke_then_write(_messages):
        world.grant.revoke()
        return [("tessera_submit_campaign", {"spec": world.spec(), "idempotency_key": "late"})]

    model = ScriptedModel([("tessera_status", {})], revoke_then_write)
    code, receipt = world.reason(model, ["tessera_status", "tessera_submit_campaign"])
    assert (code, receipt["reason"]) == (rr.EXIT_BLOCKED, "grant_revision_changed")
    assert world.campaigns() == []


def test_reasoning_loop_parked_by_a_rate_limit_resumes_after_an_interrupted_run(world, monkeypatch):
    """The run is interrupted while the loop is parked. The next ``main`` on the same state
    restores the conversation, runs no tool twice and finishes."""
    tools = ["tessera_submit_campaign"]
    write = [("tessera_submit_campaign", {"spec": world.spec(), "idempotency_key": "parked"})]
    limited = (429, {"retry-after": "1"}, {"error": {"type": "rate_limit_error"}})

    class Interrupted(BaseException):
        pass

    def interrupt(_seconds):
        raise Interrupted

    first = ScriptedModel(write, limited)
    with monkeypatch.context() as patched:
        patched.setattr(rr, "time", SimpleNamespace(time=time.time, sleep=interrupt))
        with pytest.raises(Interrupted):
            world.reason(first, tools)
    assert len(world.campaigns()) == 1

    second = ScriptedModel("Resumed and done.")
    code, receipt = world.reason(second, tools)
    assert (code, receipt["state"]) == (0, "completed"), receipt
    assert [r["restored_from_disk"] for r in receipt["loop_resumes"]] == [True]
    assert second.requests[0]["messages"] == first.requests[-1]["messages"]
    assert len(receipt["tool_calls"]) == 1 and len(world.campaigns()) == 1


# -- the agent loop ----------------------------------------------------------------------------


def last_output(messages, name):
    """The latest result of tool ``name`` as the model was given it."""
    return next(
        m["content"] for m in reversed(messages) if m.get("role") == "tool" and m["name"] == name
    )


def refusals(loop, run_id):
    return [
        (e["tool_name"], e["refusal_code"])
        for e in loop.log.events(run_id)
        if e["kind"] == "refusal"
    ]


def guards(loop, run_id):
    return [
        (e["code"], e["as_of_cursor_in"]) for e in loop.log.events(run_id) if e["kind"] == "guard"
    ]


def test_agent_loop_proposes_waits_for_the_owner_and_resumes(world):
    spec = world.spec()

    def reread(_messages):
        (campaign,) = world.campaigns()
        return calls(("tessera_get_campaign", {"campaign_id": campaign["id"]}))

    provider = LiveProvider(
        calls(("tessera_status", {}), ("tessera_list_campaigns", {})),
        calls(("tessera_validate_campaign_spec", {"spec": spec})),
        calls(("tessera_submit_campaign", {"spec": spec})),
        calls(("ask_owner", {"question": "Approve the campaign?", "options": ["yes", "no"]})),
        reread,
        {"text": "Approved and queued."},
    )
    loop = world.loop(provider)
    limits = RunLimits(max_steps=10, budget_cents=50)
    parked = loop.start("loop-1", "Propose one comparison.", allowlist=LOOP_TOOLS, limits=limits)
    assert parked.state == "waiting_owner", (parked, refusals(loop, "loop-1"))
    # Parked means parked: without an answer the run neither calls the model nor ends.
    steps = provider.steps
    assert loop.run("loop-1").state == "waiting_owner" and provider.steps == steps

    (campaign,) = world.campaigns()
    assert campaign["status"] == "submitted"
    view = world.http("GET", f"/campaigns/{campaign['id']}")[1]
    assert world.approve(view, world.grant.agent)[0] == 403
    assert world.approve(view)[0] == 200
    answer = f"{world.base}/agent-runs/loop-1/questions/{parked.question['question_id']}/answer"
    assert world.http("POST", answer, {"answer": "yes"}, world.grant.agent)[0] == 403
    assert world.http("POST", answer, {"answer": "yes"})[0] == 201

    done = loop.run("loop-1")
    assert (done.state, done.final_text) == ("completed", "Approved and queued.")
    assert refusals(loop, "loop-1") == []
    # The submission recorded which agent run made it.
    (event,) = world.rows("SELECT payload_json FROM events WHERE event_type='campaign.submitted'")
    assert json.loads(event["payload_json"])["agent_run"]["run_id"] == "loop-1"
    assert replay(loop.store, "loop-1", loop.registry).run_ids == ("loop-1",)


def test_agent_loop_without_the_submit_scope_sees_the_refusal(world):
    def finish(messages):
        assert "forbidden" in json.dumps(last_output(messages, "tessera_submit_campaign"))
        return {"text": "I may not submit."}

    provider = LiveProvider(calls(("tessera_submit_campaign", {"spec": world.spec()})), finish)
    loop = world.loop(provider, token=world.enroll("context:read", "campaign:read", "loop:pause"))
    outcome = loop.start("loop-1", "Propose.", allowlist=LOOP_TOOLS)
    assert outcome.state == "completed"
    assert refusals(loop, "loop-1") == [("tessera_submit_campaign", "forbidden")]
    assert world.campaigns() == []


@pytest.mark.parametrize("control", ["stop", "kill"])
def test_owner_stop_or_kill_recorded_mid_run_is_observed_before_the_tool(world, control):
    path = "agent-runs/loop-1/stop" if control == "stop" else "agent-loop/kill"
    recorded = {}

    def act_then_submit(_messages):
        status, recorded["event"] = world.http(
            "POST", f"{world.base}/{path}", {"reason": "owner says no"}
        )
        assert status == 201
        return calls(("tessera_submit_campaign", {"spec": world.spec()}))

    provider = LiveProvider(calls(("tessera_status", {})), act_then_submit)
    loop = world.loop(provider)
    outcome = loop.start("loop-1", "Propose.", allowlist=LOOP_TOOLS)
    code, state = {"stop": ("run_stopped", "stopped"), "kill": ("killed", "killed")}[control]
    assert (outcome.state, outcome.code) == (state, code)
    assert guards(loop, "loop-1") == [(code, f"control:{recorded['event']['cursor']}")]
    assert world.campaigns() == []

    # A stop covers one run; a kill covers every run until the owner clears it.
    later = world.loop(LiveProvider({"text": "hello"}))
    assert later.start("loop-2", "Say hello.", allowlist=["stop"]).state == (
        "completed" if control == "stop" else "killed"
    )
    if control == "kill":
        clear = f"{world.base}/agent-loop/kill/clear"
        assert world.http("POST", clear, {"reason": "r"}, world.grant.agent)[0] == 403
        assert world.http("POST", clear, {"reason": "resume"})[0] == 201
        assert later.start("loop-3", "Say hello.", allowlist=["stop"]).state == "completed"
    assert loop.run("loop-1").state == state  # over for good


def test_mcp_pause_engages_the_marker_the_running_loop_reads(world):
    """The one place MCP meets the agent loop. The control plane's pause record alone stops
    nothing (its boundary says so); the marker the tool creates ends the run, and only the
    operator lifts it."""
    options = ["--agent-loop-marker", str(world.tmp / "kill" / "agent-loop.kill")]
    pauses = f"{world.base}/agent-loop/pauses"

    def record_only(_messages):
        path = f"{world.base}/agent-loop/pause"
        assert world.http("POST", path, {"reason": "record only"})[0] == 201
        return calls(("tessera_status", {}))

    def pause_over_mcp(messages):
        assert last_output(messages, "tessera_status")  # the record did not stop the run
        with world.bridge(
            ["tessera_pause_agent_loop", "tessera_agent_loop_status"], options=options
        ) as bridge:
            assert ok(bridge, "tessera_agent_loop_status")["engaged"] is False
            paused = ok(bridge, "tessera_pause_agent_loop", reason="hold on")
            assert paused["engaged"] and paused["recorded"]["event"] == "agent_loop.paused"
            assert ok(bridge, "tessera_agent_loop_status")["reason"] == "marker_present"
        return calls(("tessera_submit_campaign", {"spec": world.spec()}))

    loop = world.loop(LiveProvider(record_only, pause_over_mcp))
    outcome = loop.start("loop-1", "Propose.", allowlist=LOOP_TOOLS)
    assert (outcome.state, outcome.code) == ("killed", "killed")
    assert guards(loop, "loop-1") == [("killed", "marker")]
    assert world.campaigns() == []
    assert len(world.http("GET", pauses)[1]["pauses"]) == 2

    world.marker.unlink()  # the operator's act
    later = world.loop(LiveProvider({"text": "back"}))
    assert later.start("loop-2", "Continue.", allowlist=["stop"]).state == "completed"
