"""End-to-end smoke of the control API and the MCP server on it: a real app over an initialized
store, real credentials, no fake answers. The campaigns are submitted, approved and cancelled;
nothing runs them (no runner, worker or provider)."""

from __future__ import annotations

import asyncio
import json
import warnings
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient

from tessera_control.api import create_app
from tessera_control.cli import main
from tessera_control.tool_registry import full_mcp_server, served_routes

COMMITTED = Path(__file__).resolve().parents[1] / "docs/agent-tools/platform-agent-manifest.json"
ACTIONS = ["campaign:submit", "campaign:read", "campaign:cancel"]
UNAUTHORIZED = {"detail": "Unauthorized", "code": "unauthorized"}
INVALID = "Invalid request."


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    """One store for the module (creating it is the slow part); each test makes its own records."""
    env = Env(tmp_path_factory.mktemp("e2e"))
    env.human()
    env.agent(ACTIONS, "agent")
    env.agent(["campaign:read"], "reader")
    app = create_app(env.state)
    http = TestClient(app, raise_server_exceptions=False)

    def call(who, method, path, body=None, key=None):
        headers = {"Authorization": f"Bearer {_token(who)}"} if who else {}
        if who in {"agent", "reader"}:  # an external agent names the destination it is bound to
            headers["X-Agent-Destination"] = "planner.local"
        if key is not None:
            headers["Idempotency-Key"] = key
        return http.request(method, path, json=body, headers=headers)

    return SimpleNamespace(env=env, app=app, http=http, call=call, project=env.project["id"])


@pytest.fixture(autouse=True)
def _provider_trust(world):
    world.env.trust()  # process-wide state another module's teardown may have reset


def _token(name):
    return f"synthetic-{name}-token-" + "x" * 30  # as campaign_fixture.Env issues them


# -- REST ------------------------------------------------------------------------------------


def test_health_routes_need_no_credential(world):
    assert world.call(None, "GET", "/health").json() == {"status": "ok"}
    assert world.call(None, "GET", "/health/live").json() == {"status": "live"}
    ready = world.call(None, "GET", "/health/ready")
    assert ready.status_code == 200 and ready.json()["status"] == "ready"


@pytest.mark.parametrize("method,path", [("GET", "/me"), ("GET", "/projects"), ("POST", "/tasks")])
@pytest.mark.parametrize("header", [None, "Bearer wrong-token", "Basic x", "Bearer"])
def test_no_usable_token_is_401_with_the_scheme(world, method, path, header):
    if path == "/tasks":
        path = f"/projects/{world.project}/tasks"
    headers = {} if header is None else {"Authorization": header}
    reply = world.http.request(method, path, json={} if method == "POST" else None, headers=headers)
    assert reply.status_code == 401 and reply.json() == UNAUTHORIZED
    assert reply.headers["www-authenticate"] == "Bearer"


def test_a_credential_without_the_scope_is_403(world):
    path = f"/projects/{world.project}/campaigns"
    assert world.call("reader", "GET", path).status_code == 200
    reply = world.call("reader", "POST", path, {"spec": world.env.spec()}, "no-scope")
    assert reply.status_code == 403 and isinstance(reply.json()["detail"], str)
    reply = world.call("agent", "POST", "/projects", {"name": "x"}, "agent-project")
    assert reply.status_code == 403 and isinstance(reply.json()["detail"], str)


def test_unknown_routes_and_records_are_404(world):
    for path in ("/no-such-route", "/projects/none", "/tasks/none", "/campaigns/none"):
        reply = world.call("human", "GET", path)
        assert reply.status_code == 404 and isinstance(reply.json()["detail"], str), path


def test_invalid_input_is_422_and_a_missing_key_400(world):
    for method, path, body in (
        ("GET", "/projects?limit=0", None),
        ("GET", "/projects?offset=x", None),
        ("POST", "/projects", {"nme": "p"}),
        ("POST", f"/projects/{world.project}/campaigns", {"spec": {"version": 1}}),
    ):
        reply = world.call("human", method, path, body, "invalid")
        assert reply.status_code == 422 and reply.json()["detail"] == INVALID, path
    reply = world.call("human", "POST", "/projects", {"name": "p"})
    assert reply.status_code == 400 and "Idempotency-Key" in reply.json()["detail"]


def test_project_and_task_lifecycle(world):
    created = world.call("human", "POST", "/projects", {"name": "smoke"}, "project-1")
    assert created.status_code == 201
    project = created.json()
    again = world.call("human", "POST", "/projects", {"name": "smoke"}, "project-1")
    assert again.json() == project  # an exact replay creates nothing
    assert world.call("human", "POST", "/projects", {"name": "z"}, "project-1").status_code == 409
    listed = world.call("human", "GET", "/projects").json()["projects"]
    assert [p["id"] for p in listed].count(project["id"]) == 1
    assert world.call("human", "GET", f"/projects/{project['id']}").json()["name"] == "smoke"

    body = {"title": "t", "purpose": "p", "budget_cents": 0, "max_duration_seconds": 60}
    made = world.call("human", "POST", f"/projects/{project['id']}/tasks", body, "task-1")
    assert made.status_code == 201
    task = made.json()
    assert (task["status"], task["revision"], task["execution_granted"]) == ("draft", 1, False)
    read = world.call("human", "GET", f"/tasks/{task['id']}").json()
    assert read["title"] == "t" and read["current_plan_digest"] == task["plan_digest"]
    (row,) = world.call("human", "GET", f"/projects/{project['id']}/tasks").json()["tasks"]
    assert row["id"] == task["id"]
    # An external agent reads only through the external-agent routes, never another project.
    assert world.call("agent", "GET", f"/projects/{project['id']}").status_code == 403


def test_campaign_lifecycle(world):
    base = f"/projects/{world.project}/campaigns"
    body = {"spec": world.env.spec(name="rest")}
    submitted = world.call("agent", "POST", base, body, "rest-submit")
    assert submitted.status_code == 201
    campaign = submitted.json()
    path = f"/campaigns/{campaign['id']}"
    assert world.call("agent", "POST", base, body, "rest-submit").json()["id"] == campaign["id"]
    listed = world.call("agent", "GET", base).json()["campaigns"]
    assert [c["id"] for c in listed].count(campaign["id"]) == 1

    approval = {
        "expected_revision": campaign["revision"],
        "expected_spec_digest": campaign["spec_digest"],
    }
    # Only a person approves, and only the digest they were shown.
    refused = world.call("agent", "POST", f"{path}/approve", approval, "agent-approve")
    assert refused.status_code == 403
    stale = {**approval, "expected_spec_digest": "0" * 64}
    assert world.call("human", "POST", f"{path}/approve", stale, "stale").status_code == 409
    approved = world.call("human", "POST", f"{path}/approve", approval, "approve")
    assert approved.status_code == 200 and approved.json()["status"] == "running"

    now = world.call("agent", "GET", path).json()
    cancel = {"expected_revision": now["revision"], "reason": "smoke"}
    done = world.call("agent", "POST", f"{path}/cancel", cancel, "cancel")
    assert done.status_code == 200
    after = world.call("agent", "GET", path).json()
    assert after["status"] == done.json()["status"]
    assert after["status"] in {"cancel_requested", "cancelled"}
    # "running" is the campaign's state, not evidence of work: no runner ever started a stage.
    assert not world.env.query(
        "SELECT 1 FROM campaign_stage_attempts WHERE campaign_id=?", campaign["id"]
    )


def _refs(node):
    if isinstance(node, dict):
        if isinstance(node.get("$ref"), str):
            yield node["$ref"]
        for value in node.values():
            yield from _refs(value)
    elif isinstance(node, list):
        for value in node:
            yield from _refs(value)


def test_openapi_covers_every_route_once_and_every_schema_is_valid(world):
    routes = Counter((method, path) for method, path, _ in served_routes(world.app))
    assert len(routes) > 400 and [key for key, count in routes.items() if count > 1] == []
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # FastAPI only warns about a duplicate operation id
        world.app.openapi_schema = None
        spec = world.app.openapi()
    json.dumps(spec, allow_nan=False)
    described = {(m.upper(), path) for path, item in spec["paths"].items() for m in item}
    shown = {(m, path) for m, path, route in served_routes(world.app) if route.include_in_schema}
    assert described == shown
    schemas = spec["components"]["schemas"]
    prefix = "#/components/schemas/"
    assert {ref for ref in _refs(spec) if ref.removeprefix(prefix) not in schemas} == set()


def test_every_openapi_component_is_valid_json_schema(world):
    validator = pytest.importorskip("jsonschema").Draft202012Validator
    for schema in world.app.openapi()["components"]["schemas"].values():
        validator.check_schema(schema)


# -- MCP over the same app -------------------------------------------------------------------


@pytest.fixture
def mcp(world, tmp_path):
    pytest.importorskip("mcp")
    from tessera_mcp.client import ControlClient
    from tessera_mcp.config import Config
    from tessera_mcp.server import create_server

    sent = []

    class Counting(httpx.ASGITransport):
        async def handle_async_request(self, request):
            sent.append((request.method, request.url.path))
            return await super().handle_async_request(request)

    def connect(name, token=None):
        reference = tmp_path / f"{name}.token"
        reference.write_text(token or _token(name))
        reference.chmod(0o600)
        config = Config("http://127.0.0.1:8765", reference, world.project, "planner.local")
        server = create_server(
            ControlClient(config, Counting(app=world.app)),
            campaign_tools=True,
            campaign_actions=frozenset(ACTIONS),  # the tools exist; control decides each call
        )

        def call(tool, **arguments):
            result = asyncio.run(server.call_tool(tool, arguments))
            return result[1] if isinstance(result, tuple) else result

        return call

    return SimpleNamespace(connect=connect, sent=sent)


def _refused(call, tool, **arguments):
    from mcp.server.fastmcp.exceptions import ToolError

    with pytest.raises(ToolError) as caught:
        call(tool, **arguments)
    return str(caught.value)


def test_mcp_reads_and_writes_reach_the_store(world, mcp):
    agent = mcp.connect("agent")
    assert set(agent("tessera_status")["actions"]) == set(ACTIONS)
    spec = world.env.spec(name="mcp")
    made = agent("tessera_submit_campaign", spec=spec, idempotency_key="mcp-submit")
    again = agent("tessera_submit_campaign", spec=spec, idempotency_key="mcp-submit")
    assert again["id"] == made["id"]
    assert made["id"] in {c["id"] for c in agent("tessera_list_campaigns")["campaigns"]}
    read = agent("tessera_get_campaign", campaign_id=made["id"])
    assert read["spec_digest"] == made["spec_digest"]
    # REST shows the person the same record.
    shown = world.call("human", "GET", f"/campaigns/{made['id']}").json()
    assert (shown["revision"], shown["status"]) == (read["revision"], read["status"])

    cancel = {"campaign_id": made["id"], "reason": "smoke"}
    stale = _refused(
        agent,
        "tessera_cancel_campaign",
        **cancel,
        expected_revision=read["revision"] + 7,
        idempotency_key="mcp-stale",
    )
    assert "HTTP 409" in stale and "read the record again" in stale
    agent(
        "tessera_cancel_campaign",
        **cancel,
        expected_revision=read["revision"],
        idempotency_key="mcp-cancel",
    )
    after = agent("tessera_get_campaign", campaign_id=made["id"])
    assert after["status"] == "cancelled"


def test_mcp_denials_name_the_status_and_the_next_step(world, mcp):
    missing = _refused(mcp.connect("agent"), "tessera_get_campaign", campaign_id="none")
    assert "HTTP 404" in missing and "check the id" in missing
    denied = _refused(
        mcp.connect("reader"),
        "tessera_submit_campaign",
        spec=world.env.spec(name="denied"),
        idempotency_key="mcp-denied",
    )
    assert "HTTP 403" in denied and "Do not retry" in denied
    expired = _refused(mcp.connect("stranger", "not-a-credential"), "tessera_status")
    assert "HTTP 401" in expired and "must be renewed" in expired
    assert not world.env.query("SELECT 1 FROM campaigns WHERE spec_json LIKE '%denied%'")


def test_mcp_refuses_unknown_arguments_before_sending(mcp):
    agent = mcp.connect("agent")
    text = _refused(agent, "tessera_get_campaign", campaign_id="c", campain="c")
    assert '"campain"' in text and '"campaign_id"' in text and "Nothing was sent" in text
    assert "campaign_id" in _refused(agent, "tessera_get_campaign")  # a missing one is named
    assert mcp.sent == []


# -- manifest parity -------------------------------------------------------------------------


def test_live_tools_the_command_and_the_committed_manifest_agree(tmp_path):
    pytest.importorskip("mcp")
    from tessera_control.tool_registry_platform import PROGRAM_DOCUMENT_MANIFEST
    from tessera_mcp import tool_manifest

    out = tmp_path / "manifest.json"
    assert main(["mcp", "manifest", "--agent-view", "--out", str(out)]) == 0
    assert out.read_text(encoding="utf-8") == COMMITTED.read_text(encoding="utf-8")

    tools = json.loads(COMMITTED.read_text(encoding="utf-8"))["tools"]
    committed = {tool["mcp_tool"]: tool for tool in tools if tool["mcp_tool"]}
    # Declared as their own module, unavailable until their routes are mounted: the only
    # manifest entries no MCP server registers.
    for tool in PROGRAM_DOCUMENT_MANIFEST["tools"]:
        assert committed.pop(tool["name"])["mcp_input_schema"] is None
    schemas = {name: tool["mcp_input_schema"] for name, tool in committed.items()}
    live = {tool.name: tool.inputSchema for tool in asyncio.run(full_mcp_server().list_tools())}
    assert sorted(live) == sorted(schemas)
    assert [name for name in live if live[name] != schemas[name]] == []

    research = {t["mcp_tool"]: t for t in tool_manifest.build_manifest()["tools"] if t["mcp_tool"]}
    assert set(research) == set(tool_manifest.TOOL_ROUTES)
    for name, tool in research.items():
        # The platform registry names the path the tool calls, which may be a declared alias.
        assert committed[name]["path"] in {tool["path"], *tool["aliases"]}, name
        for field in ("method", "permission", "mcp_scope", "mcp_input_schema"):
            assert tool[field] == committed[name][field], (name, field)
