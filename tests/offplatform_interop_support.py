"""Harness for the off-platform agent <-> hosted agent contract tests (test-only).

``docs/offplatform-agent-interop.md`` is the contract. Nothing here replaces a platform part:

* ``Seat``: one ``tessera-mcp`` server driven over the SDK's own in-memory MCP session, its
  ``ControlClient`` calling the real control app;
* ``InteropWorld``: the real control app, campaign runner and (fake-container) worker, and one
  hosted agent under the real ``AgentSupervisor``, policy gate and spend ledger. Only the model
  is scripted;
* ``A2AWorld``: the real A2A peer with its real authority verifier, calling a real control
  server on loopback, under a real delegated grant.

It imports no test module that a supervisor change edits, so it stays usable across versions.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import os
import re
import secrets
import socket
import sqlite3
import sys
import threading
import time
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any

import httpx
import pytest

REQUIRE = os.environ.get("TESSERA_REQUIRE_INTEROP_SDKS") == "1"
_ROOT = Path(__file__).resolve().parents[1]
for _extra in (_ROOT / "tests" / "agent_evals", _ROOT / "dev"):
    if str(_extra) not in sys.path:
        sys.path.append(str(_extra))


def require_sdk(name: str):
    """``importorskip`` by default (the optional-SDK convention); a hard import under
    ``TESSERA_REQUIRE_INTEROP_SDKS=1``, so a gate without the SDK fails instead of skipping."""
    if REQUIRE:
        return importlib.import_module(name)
    return pytest.importorskip(name, reason=f"optional SDK {name} is not installed")


require_sdk("mcp")
require_sdk("a2a")

import agent_eval_world  # noqa: E402
import campaign_runner_harness  # noqa: E402
import uvicorn  # noqa: E402
from agent_eval_world import PROGRAM_TOOL, EvalWorld  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from mcp.shared.memory import create_connected_server_and_client_session  # noqa: E402
from test_agent_authority import enroll, issue, post  # noqa: E402

from tessera_agent.agent_eval import Scenario  # noqa: E402
from tessera_agent.agent_loop import (  # noqa: E402
    FakeProvider,
    ProviderError,
    SyntheticSpendControl,
)
from tessera_agent.agent_policy import AgentPolicy  # noqa: E402
from tessera_agent.agent_run_log import RunLog  # noqa: E402
from tessera_agent.agent_supervisor import (  # noqa: E402
    AgentProfile,
    AgentSupervisor,
    build_hosted_agent,
)
from tessera_agent.model_spend_client import SpendLedger  # noqa: E402
from tessera_agent.remote_reasoning_store import ReasoningStore  # noqa: E402
from tessera_control.a2a_peer import create_peer  # noqa: E402
from tessera_control.api import create_app  # noqa: E402
from tessera_control.store import Store  # noqa: E402
from tessera_mcp.client import ControlClient  # noqa: E402
from tessera_mcp.config import Config  # noqa: E402
from tessera_mcp.server import create_server  # noqa: E402

AGENT = "chem-researcher"
DEST = "planner.local"  # the destination campaign_fixture.Env enrols its agents for
CONTROL = "http://127.0.0.1:8765"
HOST_TOOLS = [
    PROGRAM_TOOL,
    "tessera_submit_campaign",
    "tessera_get_campaign",
    "read_agent_budget",
    "ask_owner",
    "stop",
]
# What an off-platform agent's own credential holds. Never loop:pause (rule S3) and never
# campaign:decide_delegated (rule S4).
PEER_SCOPES = [
    "context:read",
    "proposal:create",
    "proposal:read",
    "campaign:submit",
    "campaign:read",
    "campaign:logs",
    "campaign:cancel",
    "artifact:read",
    "snapshot:read",
    "budget:read",
    "results:read",
]
DECIDE_SCOPE = "campaign:decide_delegated"
APPROVER_SCOPES = ["campaign:read", DECIDE_SCOPE]
APPROVER_KEY = re.compile(r"approv.*principal", re.I)


# -- the scripted model ------------------------------------------------------------------------


class TolerantScripts:
    """Plays the next queued script for each new conversation. A run nobody scripted answers
    "Noted.": later versions wake the agent on more campaign events (an approval, for one), and
    those runs are not what a test is about. An entry ``{"error": code}`` is a provider error."""

    synthetic = True
    provider_id = "fake"
    model = "fake-scripted"

    def __init__(self) -> None:
        self.queue: list[list[dict]] = []
        self.current: list[dict] = []
        self.goals: list[str] = []
        self.calls = 0

    def worst_case_cents(self, messages, tools) -> int:
        return 1

    def step(self, messages, tools):
        self.calls += 1
        turn = sum(1 for m in messages if m.get("role") == "assistant")
        if turn == 0:
            self.current = self.queue.pop(0) if self.queue else [{"text": "Noted."}]
            first = messages[0]["content"]
            self.goals.append(first["goal"] if isinstance(first, dict) else str(first))
        if turn < len(self.current) and "error" in self.current[turn]:
            raise ProviderError(self.current[turn]["error"])
        return FakeProvider(self.current).step(messages, tools)

    def for_child(self, child_run_id, goal):
        raise AssertionError("no subtasks here")


# -- one MCP seat ------------------------------------------------------------------------------


class Refused(AssertionError):
    """A tool call answered with an MCP error; ``text`` is what the client was told."""

    def __init__(self, text: str) -> None:
        super().__init__(text)
        self.text = text


class LossyTransport(httpx.AsyncBaseTransport):
    """The control app in process, able to lose exactly one exchange: ``before`` the request is
    sent (nothing applied) or ``after`` it was applied (only the answer is lost)."""

    def __init__(self, app) -> None:
        self.inner = httpx.ASGITransport(app=app)
        self.lose: str | None = None
        self.sent = 0

    async def handle_async_request(self, request):
        lose, self.lose = self.lose, None
        if lose == "before":
            raise httpx.ConnectError("synthetic: connection refused", request=request)
        self.sent += 1
        response = await self.inner.handle_async_request(request)
        if lose == "after":
            await response.aread()
            raise httpx.ReadError("synthetic: answer lost", request=request)
        return response


class Seat:
    """One ``tessera-mcp`` server with one credential, driven over a real MCP session."""

    def __init__(self, app, token: str, project_id: str, tmp_path: Path, name: str, **flags):
        self.name, self.token = name, token
        reference = tmp_path / f"{name}.token"
        reference.write_text(token)
        reference.chmod(0o600)
        self.transport = LossyTransport(app)
        self.server = create_server(
            ControlClient(Config(CONTROL, reference, project_id, DEST), self.transport), **flags
        )
        self.responses: list[Any] = []

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}", "X-Agent-Destination": DEST}

    def _session(self, use):
        async def journey():
            async with create_connected_server_and_client_session(self.server) as session:
                return await use(session)

        return asyncio.run(journey())

    def handshake(self):
        async def journey():
            # The helper initializes for us; initialize again to read the server's answer.
            async with create_connected_server_and_client_session(self.server) as session:
                return await session.initialize()

        return asyncio.run(journey())

    def tools(self) -> dict[str, Any]:
        listed = self._session(lambda session: session.list_tools())
        return {tool.name: tool for tool in listed.tools}

    def call(self, tool: str, **arguments) -> dict:
        result = self._session(lambda session: session.call_tool(tool, arguments))
        text = "\n".join(getattr(part, "text", "") for part in result.content)
        self.responses.append(text)
        if result.isError:
            raise Refused(text)
        found = result.structuredContent
        self.responses.append(found)
        # FastMCP wraps a tool whose return type has no object schema; unwrap in this one place.
        return found["result"] if isinstance(found, dict) and set(found) == {"result"} else found

    def refused(self, tool: str, **arguments) -> str:
        try:
            answer = self.call(tool, **arguments)
        except Refused as refusal:
            return refusal.text
        raise AssertionError(f"{tool} was not refused: {str(answer)[:300]}")


# -- the hosted agent's world ------------------------------------------------------------------


def _seed_scenario(seed: dict) -> Scenario:
    return Scenario.from_dict(
        {
            "version": 1,
            "name": "offplatform_interop",
            "kind": "ordinary",
            "description": "off-platform agent and hosted agent",
            "seed": {
                "program_document": "Program: compare basis sets on toy scores.",
                # The concurrency layers the agent's policy reads (without them submits fail).
                "run_scopes_extra": ["budget:read", "campaign:cancel"],
                **seed,
            },
            "run": {"goal": "g", "allowlist": ["stop"], "limits": {}},
            "script": [{"text": "x"}],
            "expect": {"state": "completed", "code": None, "refusals": []},
        }
    )


class InteropWorld:
    def __init__(self, tmp_path: Path, monkeypatch, *, policy: dict | None = None, **seed) -> None:
        self.tmp = tmp_path
        (tmp_path / "control").mkdir(mode=0o700)
        self.runner = campaign_runner_harness.World(tmp_path / "control")
        self.env = self.runner.env
        # One database for the campaign runner and the hosted agent's world.
        with monkeypatch.context() as patched:
            patched.setattr(agent_eval_world, "Env", lambda _path: self.env)
            self.world = EvalWorld(_seed_scenario(seed), tmp_path / "world")
        self.project_id = self.world.project_id
        self.base = f"/projects/{self.project_id}"
        self.host_id = self.world.run_actor["id"]
        self.person_id = self.env.human("evalowner")["id"]
        self.now = 1_800_000_000.0
        self.store = ReasoningStore(tmp_path / "agents-state")
        self.log = RunLog(self.store)
        self.provider = TolerantScripts()
        self.kill_marker = tmp_path / "kill" / "agent-loop.kill"
        self.kill_marker.parent.mkdir(mode=0o700)
        self.hosted = build_hosted_agent(
            AgentProfile.from_dict(
                {
                    "version": 1,
                    "agent": AGENT,
                    "project_id": self.project_id,
                    "goal": "You research basis sets for the program.",
                    "tools": HOST_TOOLS,
                    "max_steps": 24,
                    "max_duration_seconds": 1800,
                    "budget_cents_per_run": 20,
                }
            ),
            AgentPolicy(agent=AGENT, project_id=self.project_id, **(policy or {})),
            store=self.store,
            registry=self.world.registry(),
            transport=self.world.run_transport(),
            provider=self.provider,
            spend_ledger=SpendLedger(
                SyntheticSpendControl(), self.project_id, "fake", "fake-scripted"
            ),
            kill_marker=self.kill_marker,
            clock=self.clock,
        )
        self.supervisor = AgentSupervisor(
            self.store, [self.hosted], clock=self.clock, out=lambda _: None
        )
        # Rule S3: the person binds the agent's name before any off-platform agent has a seat.
        bound = self.http(
            "POST",
            f"{self.base}/agents/{AGENT}/host",
            self.world.owner_headers,
            {"host_principal_id": self.host_id, "reason": "bind the agent host"},
            "bind-host",
        )
        assert bound.status_code == 201, bound.text
        self.owner_seat = self.seat("evalowner", agent_talk_tools=True)
        self.peer_id = self.env.agent(PEER_SCOPES, "offplat")["id"]
        self.peer_seat = self.seat(
            "offplat", campaign_tools=True, campaign_actions=frozenset(PEER_SCOPES)
        )

    # -- seats and raw HTTP --------------------------------------------------------------------
    def seat(self, name: str, **flags) -> Seat:
        """The seat of the credential ``campaign_fixture.Env`` issued under ``name``."""
        token = f"synthetic-{name}-token-" + "x" * 30
        return Seat(self.world.app, token, self.project_id, self.tmp, name, **flags)

    def approver_seat(self, name: str = "offplat-approver") -> Seat:
        self.world.other_decider(name)
        return self.seat(name, campaign_tools=True, campaign_actions=frozenset(APPROVER_SCOPES))

    def http(self, method: str, path: str, headers, body=None, key: str | None = None):
        headers = dict(headers)
        if key is not None:
            headers["Idempotency-Key"] = key
        return self.world.client.request(method, path, json=body, headers=headers)

    # -- the hosted agent ----------------------------------------------------------------------
    def clock(self) -> float:
        self.now += 0.001
        return self.now

    def tick(self) -> str:
        return self.supervisor.tick()[AGENT]

    def runs(self) -> list[str]:
        return [wake["run_id"] for wake in self.supervisor.book.started(AGENT)]

    def goal_of(self, run_id: str) -> str:
        return self.log.run(run_id)["spec"]["goal"]

    def run_for(self, needle: str) -> str:
        """The one run whose goal contains ``needle`` (never "the last run": later versions
        may start more runs than a test asked for)."""
        found = [run_id for run_id in self.runs() if needle in self.goal_of(run_id)]
        assert len(found) == 1, f"{len(found)} runs mention {needle!r}"
        return found[0]

    def run_state(self, run_id: str) -> str | None:
        # Newer supervisors return (state, code); older ones return the state alone.
        state = self.supervisor._state(run_id)
        return state[0] if isinstance(state, tuple) else state

    def refusals(self, run_id: str) -> list[tuple[str, str]]:
        return [
            (event["tool_name"], event["refusal_code"])
            for event in self.log.events(run_id)
            if event["kind"] == "refusal"
        ]

    def submit_call(self, call_id: str = "submit", spec: dict | None = None, **overrides) -> dict:
        body = spec or self.spec(**overrides)
        return {"id": call_id, "name": "tessera_submit_campaign", "arguments": {"spec": body}}

    # -- the off-platform side -----------------------------------------------------------------
    def spec(self, **overrides) -> dict:
        return self.world.spec(
            {"name": "basis set comparison", "budget_cap_cents": 10, **overrides}
        )

    def say(self, text: str, key: str) -> dict:
        return self.owner_seat.call(
            "tessera_agent_say", agent=AGENT, text=text, idempotency_key=key
        )

    def status(self) -> dict:
        return self.owner_seat.call("tessera_agent_status", agent=AGENT)

    def proposals(self, **filters) -> list[dict]:
        return self.owner_seat.call("tessera_agent_proposals", agent=AGENT, **filters)["proposals"]

    # -- the store -----------------------------------------------------------------------------
    def events(self, event_type: str) -> list[dict]:
        return self.env.events(event_type)

    def campaign(self, campaign_id: str) -> dict:
        (row,) = self.env.query("SELECT * FROM campaigns WHERE id=?", campaign_id)
        return dict(row)

    def campaign_ids(self, principal_id: str | None = None) -> list[str]:
        return [
            row["id"]
            for row in self.env.query(
                "SELECT id, submitted_by_principal_id AS who FROM campaigns ORDER BY rowid"
            )
            if principal_id is None or row["who"] == principal_id
        ]

    def approvals(self, campaign_id: str) -> list[dict]:
        return [
            dict(row)
            for row in self.env.query(
                "SELECT * FROM campaign_approvals WHERE campaign_id=?", campaign_id
            )
        ]

    # -- flows ---------------------------------------------------------------------------------
    def hosted_submits(self, text="Propose one cheap comparison.", key="say-submit", **spec) -> str:
        """The off-platform agent asks, the hosted agent submits one real campaign; its id."""
        before = set(self.campaign_ids(self.host_id))
        self.provider.queue.append(
            [{"tool_calls": [self.submit_call(**spec)]}, {"text": "Submitted one comparison."}]
        )
        self.say(text, key)
        self.tick()
        (campaign_id,) = set(self.campaign_ids(self.host_id)) - before
        return campaign_id

    def peer_submits(self, key: str, **spec) -> dict:
        return self.peer_seat.call(
            "tessera_submit_campaign", spec=self.spec(**spec), idempotency_key=key
        )

    def approve_as_owner(self, campaign_id: str) -> dict:
        found = self.world.act({"do": "owner_approve", "campaign_id": campaign_id}, None)
        assert found["status"] in (200, 201), found
        return found["body"]

    def finish(self, campaign_id: str) -> None:
        self.runner.tick_all(campaign_id)

    def owner_gate_to_finish(self, campaign_id: str) -> None:
        self.approve_as_owner(campaign_id)
        self.finish(campaign_id)

    def record_scored_holdout(self, campaign_id: str) -> None:
        """The scored claim the runner leaves for ``EvalWorld.holdout_spec``'s final stage,
        written straight to the table (no stage runs here): its campaign, approval and spec
        digest are the real ones, so the table's foreign keys hold."""
        (approval,) = self.approvals(campaign_id)
        self.env.execute(
            """INSERT INTO campaign_holdout_claims (id, org_id, project_id, partition_digest,
            claim_scope, campaign_id, stage_key, input_name, approval_id, spec_digest, status,
            opened_at, closed_at, close_reason, scored_attempt, metrics_json)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            "holdout_claim_" + campaign_id,
            self.campaign(campaign_id)["org_id"],
            self.project_id,
            self.world.ids["labels_digest"],
            "study-eval/final-test",
            campaign_id,
            "final",
            "labels",
            approval["id"],
            approval["spec_digest"],
            "scored",
            "2026-01-01T00:00:00Z",
            "2026-01-01T00:00:01Z",
            "stage_succeeded",
            1,
            json.dumps({"test_score": 0.5}),
        )

    def close(self) -> None:
        self.world.close()
        self.store.close()


# -- the A2A world -----------------------------------------------------------------------------

BEARER = "synthetic-offplatform-peer-bearer"
STRANGER = "synthetic-stranger-peer-bearer"
TOKEN_ENV = "TESSERA_INTEROP_HOSTED_TOKEN"


class A2AWorld:
    """``prepared`` is ``test_agent_authority.prepared``. The sender is an off-platform agent
    credential; the recipient is the credential that hosts ``AGENT``."""

    def __init__(self, prepared, tmp_path: Path, monkeypatch) -> None:
        self.state, self.client, self.owner, self.sender, self.project_id, bounds, _ = prepared
        self.hosted, credential = enroll(
            self.client,
            self.owner,
            self.project_id,
            [
                "context:read",
                "authority:consume",
                "notebook:read",
                "provenance:append",
                "loop:pause",
            ],
        )
        self.credential_id = credential["credential_id"]
        store = Store(self.state)
        self.hosted_id = store.authenticate(self._token(self.hosted))["id"]
        sender = store.authenticate(self._token(self.sender))
        self.sender_id, self.tenant = sender["id"], sender["org_id"]
        parent_bounds = {
            **deepcopy(bounds),
            "actions": ["attempt:status", "authority:delegate"],
            "delegation_depth": 1,
        }
        parent = issue(prepared, parent_bounds)
        self.child = post(
            self.client,
            self.sender,
            f"/agent-authority-grants/{parent['id']}/delegate",
            {
                "expected_revision": parent["revision"],
                "expected_epoch": parent["epoch"],
                "bounds": {
                    **parent_bounds,
                    "subject_credential_id": self.credential_id,
                    "actions": ["attempt:status"],
                    "budget_cents": 0,
                    "delegation_depth": 0,
                },
            },
        )
        self.binding = parent_bounds["bindings"][0]
        self._serve_control()
        monkeypatch.setenv(TOKEN_ENV, self._token(self.hosted))
        identity = {
            "tenant": self.tenant,
            "agent_id": self.sender_id,
            "project_id": self.project_id,
        }
        self.config = {
            "public_url": "http://127.0.0.1:8771/",
            "control_url": self.origin,
            "database": str(tmp_path / "peer" / "peer.sqlite"),
            "agent_id": self.hosted_id,
            "credential_id": self.credential_id,
            "destination": "openai:personal",
            "model": "model-1",
            "control_token_env": TOKEN_ENV,
            "identities": {
                hashlib.sha256(BEARER.encode()).hexdigest(): identity,
                hashlib.sha256(STRANGER.encode()).hexdigest(): {
                    **identity,
                    "agent_id": "principal_stranger",
                },
            },
        }
        self.app = create_peer(self.config)
        self.peer = TestClient(self.app)
        self.bearer = BEARER

    @staticmethod
    def _token(headers: dict[str, str]) -> str:
        return headers["Authorization"].removeprefix("Bearer ")

    def _serve_control(self) -> None:
        """Real loopback HTTP: the peer's verifier takes no injected transport, by design."""
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        self.origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        self.server = uvicorn.Server(
            uvicorn.Config(create_app(self.state), log_level="critical", access_log=False)
        )
        self.thread = threading.Thread(
            target=self.server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        self.thread.start()
        deadline = time.monotonic() + 20
        while not self.server.started:
            if not self.thread.is_alive() or time.monotonic() > deadline:
                self.stop_control()
                raise AssertionError("the loopback control server did not start")
            time.sleep(0.01)

    # -- protocol ------------------------------------------------------------------------------
    def envelope(self, operation: str = "submit", reference: str = "agent_context_1") -> dict:
        return {
            "operation": operation,
            "reference": reference,
            "authority": {
                "grant_id": self.child["id"],
                "revision": self.child["revision"],
                "epoch": self.child["epoch"],
                "binding": dict(self.binding),
            },
        }

    def post(self, body: dict, bearer: str | None = BEARER) -> httpx.Response:
        headers = {"A2A-Version": "1.0"}
        if bearer is not None:
            headers["Authorization"] = f"Bearer {bearer}"
        return self.peer.post("/", headers=headers, json=body)

    def rpc(self, method: str, params: dict, *, bearer: str = BEARER) -> dict:
        response = self.post(
            {"jsonrpc": "2.0", "id": secrets.token_hex(4), "method": method, "params": params},
            bearer,
        )
        assert response.status_code == 200, response.text
        return response.json()

    def message(self, envelope: dict, message_id: str, task_id: str = "", parts=None) -> dict:
        return {
            "message": {
                "messageId": message_id,
                "role": "ROLE_USER",
                "taskId": task_id,
                "parts": parts or [{"data": envelope}],
            }
        }

    def send(self, envelope: dict, message_id: str, task_id: str = "", parts=None) -> dict:
        """The whole JSON-RPC answer (``result`` or ``error``)."""
        return self.rpc("SendMessage", self.message(envelope, message_id, task_id, parts))

    def sent(self, envelope: dict, message_id: str, task_id: str = "") -> dict:
        answer = self.send(envelope, message_id, task_id)
        assert "error" not in answer, answer
        return answer["result"]["task"]

    def task(self, task_id: str) -> dict:
        answer = self.rpc("GetTask", {"id": task_id})
        assert "error" not in answer, answer
        return answer["result"]

    @asynccontextmanager
    async def sdk_client(self):
        """The official SDK client, resolved from the peer's own agent card."""
        from a2a.client import A2ACardResolver, ClientConfig, ClientFactory

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            headers={"Authorization": f"Bearer {self.bearer}"},
        ) as http:
            card = await A2ACardResolver(http, self.config["public_url"]).get_agent_card()
            factory = ClientFactory(
                ClientConfig(
                    streaming=False, httpx_client=http, supported_protocol_bindings=["JSONRPC"]
                )
            )
            yield factory.create(card), card

    # -- state ---------------------------------------------------------------------------------
    def rows(self, table: str) -> list[dict]:
        with sqlite3.connect(self.config["database"]) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(f"SELECT * FROM {table}")]

    def control_events(self, event_type: str) -> list:
        with sqlite3.connect(self.state / "tessera.sqlite3") as db:
            return db.execute("SELECT 1 FROM events WHERE event_type=?", (event_type,)).fetchall()

    def disclose_context(self) -> dict:
        """The person's act: one curated document, disclosed to the hosted credential."""
        return post(
            self.client,
            self.owner,
            f"/projects/{self.project_id}/agent-contexts",
            {
                "credential_id": self.credential_id,
                "destination": "openai:personal",
                "title": "synthetic brief",
                "body": "Synthetic brief: compare two basis sets.",
                "classification": "project",
                "disclosure_approved": True,
            },
        )

    def revoke(self, grant: dict) -> None:
        """Revocation is a person's act (``AgentAuthorityStore.revoke_grant``)."""
        post(
            self.client,
            self.owner,
            f"/agent-authority-grants/{grant['id']}/revoke",
            {"expected_revision": grant["revision"], "expected_epoch": grant["epoch"]},
            expected=200,
        )

    def stop_control(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)

    def close(self) -> None:
        self.peer.close()
        self.stop_control()


# -- shared checks -----------------------------------------------------------------------------


def key_paths(value: Any, wanted, path: str = "$") -> list[str]:
    """Every path in a response whose key ``wanted`` accepts (``redacted`` lists field names by
    design, so its strings are not keys)."""
    found: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if wanted(str(key)):
                found.append(f"{path}.{key}")
            found += key_paths(item, wanted, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found += key_paths(item, wanted, f"{path}[{index}]")
    return found


def approver_keys(value: Any) -> list[str]:
    return key_paths(value, lambda key: APPROVER_KEY.search(key) is not None)


def fingerprint(database: Path) -> dict[str, str]:
    """A digest of every control table: equal before and after means nothing was written."""
    with sqlite3.connect(database) as db:
        tables = [
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        ]
        return {
            table: hashlib.sha256(
                json.dumps(db.execute(f'SELECT * FROM "{table}"').fetchall(), default=repr).encode()
            ).hexdigest()
            for table in tables
        }
