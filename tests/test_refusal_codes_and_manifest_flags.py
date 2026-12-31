"""Refusals carry a stable code at every layer and repeat no submitted value, and the agent view of
the tool manifest says what an agent can really use."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from test_api_mcp_error_contract import _error, _mcp
from test_research_experiments import _agent, _world

from tessera_control.tool_registry_mcp_table import MCP_TOOLS
from tessera_control.tool_registry_platform import (
    HOSTED_AGENT_FORBIDDEN_TOOLS,
    operator_flag_tools,
)

COMMITTED = Path(__file__).resolve().parents[1] / "docs/agent-tools/platform-agent-manifest.json"
CANARY = "echo-canary-value"


# -- the control API --------------------------------------------------------------------------


def test_a_401_and_an_unknown_project_have_a_code(tmp_path):
    _env, client, owner, _human = _world(tmp_path)
    for headers in ({}, {"Authorization": "Bearer wrong"}):
        reply = client.get("/me", headers=headers)
        assert reply.status_code == 401
        assert reply.json() == {"detail": "Unauthorized", "code": "unauthorized"}
        assert reply.headers["www-authenticate"] == "Bearer"
    doubled = httpx.Headers([("Authorization", "Bearer a"), ("Authorization", "Bearer b")])
    reply = client.get("/me", headers=doubled)
    assert (reply.status_code, reply.json()["code"]) == (401, "unauthorized")
    for path in ("/projects/none/agents", "/projects/none/tasks", "/campaigns/none"):
        reply = client.get(path, headers=owner)
        assert (reply.status_code, reply.json()["code"]) == (404, "not_found"), path
        assert "none" not in reply.text
    # A path no route serves is not a refused record: it keeps the framework's body.
    assert client.get("/no-such-route", headers=owner).json() == {"detail": "Not Found"}


# -- MCP --------------------------------------------------------------------------------------


def _answer(server, tool, arguments):
    """The CallToolResult a client receives, through the server's own request handler."""
    from mcp import types

    handler = server._mcp_server.request_handlers[types.CallToolRequest]
    params = types.CallToolRequestParams(name=tool, arguments=arguments)
    request = types.CallToolRequest(method="tools/call", params=params)
    return asyncio.run(handler(request)).root


@pytest.mark.parametrize(
    "status,code",
    [
        (400, "invalid"),
        (401, "unauthorized"),
        (403, "forbidden"),
        (404, "not_found"),
        (409, "conflict"),
        (422, "invalid_request"),
        (503, "control_unavailable"),
    ],
)
def test_a_denied_call_is_answered_with_detail_and_code(tmp_path, status, code):
    server = _mcp(
        tmp_path, lambda r: httpx.Response(status, json={"detail": CANARY, "code": CANARY})
    )
    answer = _answer(server, "tessera_status", {})
    assert answer.isError is True
    [text] = answer.content
    found = answer.structuredContent
    assert set(found) == {"detail", "code", "status", "retryable", "next_step"}
    assert (found["detail"], found["code"], found["status"]) == (text.text, code, status)
    assert f"(HTTP {status})" in text.text and CANARY not in text.text


def test_other_failures_and_successes_keep_their_shape(tmp_path):
    server = _mcp(tmp_path, lambda r: httpx.Response(200, json={"status": "ok"}))
    good = _answer(server, "tessera_status", {})
    assert not good.isError and "code" not in good.structuredContent
    for tool, arguments, code in (
        ("tessera_status", {"extra": 1}, "invalid_request"),
        ("tessera_no_such_tool", {}, "tool_unknown"),
        ("tessera_list_contexts", {}, "adapter_fault"),
    ):
        answer = _answer(server, tool, arguments)
        assert answer.isError and answer.structuredContent["code"] == code


def test_a_validation_error_names_the_argument_and_not_its_value(tmp_path):
    def unsent(request):
        pytest.fail("nothing may be sent")

    server = _mcp(tmp_path, unsent, campaign_tools=True)
    for arguments, field in (
        ({"limit": CANARY}, "limit"),
        ({"limit": [CANARY]}, "limit"),
        ({"offset": {"deep": CANARY}}, "offset"),
    ):
        text = str(_error(server, "tessera_list_campaigns", arguments))
        assert CANARY not in text and "input_value" not in text
        assert f"{field}: Input should be a valid integer" in text
        found = _answer(server, "tessera_list_campaigns", arguments).structuredContent
        assert (found["detail"], found["code"]) == (text, "invalid_request")
    missing = str(_error(server, "tessera_get_campaign", {}))
    assert "campaign_id: Field required [missing]" in missing


def test_a_value_quoted_by_a_validator_is_redacted():
    from pydantic import BaseModel, ValidationError, field_validator

    from tessera_control.campaign_problems import argument_problems

    class Model(BaseModel):
        label: str

        @field_validator("label")
        @classmethod
        def _check(cls, value):
            raise ValueError(f"{value} is not a label")

    with pytest.raises(ValidationError) as caught:
        Model(label=CANARY)
    [line] = argument_problems(caught.value.errors(), {"label": CANARY})
    assert line == "label: <redacted> is not a label [value_error]"


# -- the experiments list ---------------------------------------------------------------------


def _agents_server(tmp_path, client, sent):
    from tessera_mcp.client import ControlClient
    from tessera_mcp.config import Config
    from tessera_mcp.server import create_server

    class Recording(httpx.ASGITransport):
        async def handle_async_request(self, request):
            sent.append(dict(request.url.params))
            return await super().handle_async_request(request)

    def connect(project, headers):
        reference = tmp_path / "agent.token"
        reference.write_text(headers["Authorization"].removeprefix("Bearer "))
        reference.chmod(0o600)
        config = Config("http://127.0.0.1:8765", reference, project, headers["X-Agent-Destination"])
        return create_server(
            ControlClient(config, Recording(app=client.app)),
            experiment_actions=frozenset({"experiments:read"}),
        )

    return connect


def test_the_default_experiments_list_gives_an_agent_what_it_may_see(tmp_path):
    from test_research_experiments import _created

    env, client, _owner, human = _world(tmp_path)
    assert isinstance(client, TestClient)
    plan = _created(client, human, "p1")
    agent = _agent(env, ["experiments:read"], "lister")
    project, sent = env.project["id"], []
    server = _agents_server(tmp_path, client, sent)(project, agent)

    body = asyncio.run(server.call_tool("tessera_experiments_list", {}))[1]
    assert [row["id"] for row in body["experiments"]] == [plan["id"]]
    assert body["project_id"] is None and body["cursor"]
    assert sent == [{"type": "all", "project_id": project}, {"type": "all"}]

    sent.clear()
    # What was asked for by name is never narrowed.
    for arguments in ({"type": "all"}, {"type": "run"}, {"project_id": project}):
        text = str(_error(server, "tessera_experiments_list", arguments))
        assert "HTTP 403" in text and "tessera_status shows its scopes" in text
    assert len(sent) == 3


# -- the agent view of the manifest -----------------------------------------------------------


def test_the_agent_view_flags_are_what_an_agent_can_use():
    from tessera_agent.agent_supervisor import FORBIDDEN_TOOLS

    tools = {tool["name"]: tool for tool in json.loads(COMMITTED.read_text())["tools"]}
    assert operator_flag_tools() == {
        "tessera_deploy_report",
        "tessera_deploy_requests",
        "tessera_list_providers",
        "tessera_agent_loop_status",
        "tessera_pause_agent_loop",
    }
    assert not any(tools[name]["available"] for name in operator_flag_tools())
    assert FORBIDDEN_TOOLS == HOSTED_AGENT_FORBIDDEN_TOOLS
    assert not any(tools[name]["loop_callable"] for name in FORBIDDEN_TOOLS)
    # Whatever is still available without a scope is on every server, or says it is the owner's.
    for name, decl in MCP_TOOLS.items():
        if decl.scope is None and tools[name]["available"] and decl.permission != "owner":
            assert decl.group == "default", name
