"""The delegation reads over MCP (G3): unattended authority and an approver's work list.

The transport tests use a mock; the last ones use the real control app with synthetic
credentials. Approving stays the control plane's decision and is tested elsewhere.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest
from mcp_required import require_mcp

require_mcp()

from campaign_fixture import Env  # noqa: E402
from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402

from tessera_control.api import create_app  # noqa: E402
from tessera_control.tool_registry_mcp_table import MCP_TOOLS  # noqa: E402
from tessera_mcp.client import ControlClient  # noqa: E402
from tessera_mcp.config import Config  # noqa: E402
from tessera_mcp.server import CAMPAIGN_ACTIONS, create_server  # noqa: E402

AUTHORITY = "tessera_unattended_authority"
PENDING = "tessera_delegation_pending_campaigns"
READ, DECIDE = "campaign:read", "campaign:decide_delegated"


def _server(tmp_path, transport, *, token="synthetic-agent-token", project="proj/1", **flags):
    reference = tmp_path / "token"
    reference.write_text(token)
    reference.chmod(0o600)
    client = ControlClient(
        Config("http://127.0.0.1:8765", reference, project, "planner.local"), transport
    )
    return create_server(client, campaign_tools=True, **flags)


def _call(server, tool, **arguments):
    result = asyncio.run(server.call_tool(tool, arguments))
    return result[1] if isinstance(result, tuple) else result


def _names(server):
    return {tool.name: tool for tool in asyncio.run(server.list_tools())}


@pytest.fixture
def mocked(tmp_path):
    seen: list[httpx.Request] = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    project = "proj1"
    return _server(tmp_path, httpx.MockTransport(handler), project=project), seen


def test_each_tool_sends_one_get_to_its_route(mocked):
    server, seen = mocked
    assert _call(server, AUTHORITY) == {"ok": True}
    assert _call(server, PENDING, delegation_id="d 1") == {"ok": True}
    _call(server, PENDING, delegation_id="d", offset=200, limit=200)
    assert [(r.method, r.url.raw_path.decode()) for r in seen] == [
        ("GET", "/projects/proj1/unattended-authority"),
        ("GET", "/approval-delegations/d%201/pending-campaigns?offset=0&limit=50"),
        ("GET", "/approval-delegations/d/pending-campaigns?offset=200&limit=200"),
    ]
    assert all("idempotency-key" not in r.headers for r in seen)


@pytest.mark.parametrize("page", [{"offset": -1}, {"limit": 0}, {"limit": 201}])
def test_a_page_outside_the_routes_bounds_is_refused_before_any_request(mocked, page):
    server, seen = mocked
    with pytest.raises(ToolError, match="Pagination"):
        _call(server, PENDING, delegation_id="d", **page)
    assert seen == []


@pytest.mark.parametrize("value", ["", "..", "d/decisions"])
def test_an_unsafe_delegation_id_is_refused_before_any_request(mocked, value):
    server, seen = mocked
    with pytest.raises(ToolError, match="Invalid record identifier"):
        _call(server, PENDING, delegation_id=value)
    assert seen == []


def test_unknown_arguments_are_refused_before_any_request(mocked):
    server, seen = mocked
    with pytest.raises(ToolError, match="Unknown arguments"):
        _call(server, AUTHORITY, project_id="other")
    assert seen == []


@pytest.mark.parametrize(
    "scopes,listed",
    [
        ({READ}, {AUTHORITY}),
        ({DECIDE}, {PENDING}),
        ({READ, DECIDE}, {AUTHORITY, PENDING}),
        ({"campaign:submit"}, set()),
    ],
)
def test_each_tool_is_listed_only_with_its_scope(tmp_path, scopes, listed):
    server = _server(tmp_path, None, campaign_actions=frozenset(scopes))
    found = _names(server)
    assert {AUTHORITY, PENDING} & set(found) == listed
    assert all(found[name].annotations.readOnlyHint is True for name in listed)


def test_the_registry_declares_both_as_scope_gated_reads():
    assert [(MCP_TOOLS[n].scope, MCP_TOOLS[n].permission) for n in (AUTHORITY, PENDING)] == [
        (READ, "read"),
        (DECIDE, "read"),
    ]
    assert {READ, DECIDE} <= CAMPAIGN_ACTIONS


def test_a_denial_is_reported_without_its_body(tmp_path):
    def handler(request):
        return httpx.Response(403, json={"detail": "protected-secret-marker"})

    server = _server(tmp_path, httpx.MockTransport(handler), project="proj1")
    for tool, arguments in ((AUTHORITY, {}), (PENDING, {"delegation_id": "d"})):
        with pytest.raises(ToolError, match="HTTP 403") as caught:
            _call(server, tool, **arguments)
        assert "protected-secret-marker" not in str(caught.value)


@pytest.mark.parametrize(
    "flag,asked",
    [({}, True), ({"escalation_recorded": True}, True), ({"escalation_recorded": False}, False)],
)
def test_a_refusal_says_the_owner_was_asked_only_when_that_was_recorded(tmp_path, flag, asked):
    def handler(request):
        body = {"detail": "protected-secret-marker", "outside_delegation": True}
        return httpx.Response(409, json=body | {"reasons": ["cap_exceeded"]} | flag)

    server = _server(tmp_path, httpx.MockTransport(handler), project="proj1")
    with pytest.raises(ToolError) as caught:
        _call(
            server,
            "tessera_delegated_gate_decision",
            campaign_id="c",
            delegation_id="d",
            rule="r1",
            expected_revision=1,
            idempotency_key="k",
        )
    text = str(caught.value)
    assert ("The owner has been asked; do not retry in a loop." in text) is asked
    assert ("the owner was not asked" in text) is not asked
    assert "cap_exceeded" in text and "do not retry in a loop" in text
    assert "protected-secret-marker" not in text


# -- the real control app ----------------------------------------------------------------------


@pytest.fixture
def real(tmp_path):
    env = Env(tmp_path)
    app = create_app(env.state)

    def seat(name, scopes):
        env.agent(sorted(scopes), name=name)
        directory = tmp_path / name
        directory.mkdir()
        return _server(  # every tool listed, so the refusals below are the control plane's own
            directory,
            httpx.ASGITransport(app=app),
            token=f"synthetic-{name}-token-" + "x" * 30,
            project=env.project["id"],
        )

    return env, seat


def test_control_answers_the_authority_read_with_nothing_unattended(real):
    env, seat = real
    answer = _call(seat("reader", {READ}), AUTHORITY)
    assert answer["project_id"] == env.project["id"]
    assert answer["delegations"] == [] and answer["may_run_unattended"] == []
    assert "no_effective_delegation" in {item["code"] for item in answer["requires_human"]}


def test_control_enforces_each_scope_and_hides_an_unknown_delegation(real):
    _, seat = real
    reader, submitter = seat("reader", {READ}), seat("submitter", {"campaign:submit"})
    with pytest.raises(ToolError, match="HTTP 403"):
        _call(submitter, AUTHORITY)
    with pytest.raises(ToolError, match="HTTP 403"):
        _call(reader, PENDING, delegation_id="missing")
    with pytest.raises(ToolError, match="HTTP 404"):
        _call(seat("decider", {DECIDE}), PENDING, delegation_id="missing")
