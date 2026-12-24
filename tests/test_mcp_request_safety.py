"""Every MCP call reaches the route its tool names, with the arguments it was given, and a write
whose answer is lost says how to replay it."""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from pathlib import Path

import httpx
import pytest
from mcp_required import require_mcp

require_mcp()

from fastapi import FastAPI, Request  # noqa: E402
from mcp.server.fastmcp import FastMCP  # noqa: E402
from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402

from tessera_control.tool_registry import MCP_SIDE_EFFECTS, full_mcp_server  # noqa: E402
from tessera_control.tool_registry_mcp_table import MCP_TOOLS  # noqa: E402
from tessera_mcp import server as srv  # noqa: E402
from tessera_mcp.client import (  # noqa: E402
    ControlClient,
    ControlError,
    ControlNotSent,
    ControlOutcomeUnknown,
    query_value,
    segment,
)
from tessera_mcp.config import Config  # noqa: E402

DIGEST = "d" * 64
TOKEN = "synthetic-agent-token"


def _client(tmp_path, transport):
    reference = tmp_path / "token"
    reference.write_text(TOKEN)
    reference.chmod(0o600)
    if not isinstance(transport, httpx.AsyncBaseTransport):
        transport = httpx.MockTransport(transport)
    return ControlClient(Config("http://127.0.0.1:8765", reference, "proj1", "dest"), transport)


def _call(server, name, arguments):
    result = asyncio.run(server.call_tool(name, arguments))
    return result[1] if isinstance(result, tuple) else result


# -- path segments (P1-1) --------------------------------------------------------------------

UNSAFE = ["", ".", "..", "a/b", "../x", "/", "a\\b", "a\nb", "a\x00b", "a\x7fb", "x" * 257]


@pytest.mark.parametrize("value", UNSAFE)
def test_an_unsafe_path_segment_is_refused(value):
    with pytest.raises(ControlError, match="Invalid record identifier"):
        segment(value)


def test_ordinary_ids_and_query_values_still_encode():
    assert segment("cmp_1") == "cmp_1"
    assert segment("sha256:ab.c-d") == "sha256%3Aab.c-d"
    assert segment("a..b") == "a..b" and segment("a?b#c") == "a%3Fb%23c"
    assert query_value("other/proj") == "other%2Fproj"


PATH_PARAMETERS = {
    "campaign_id",
    "stage_key",
    "finding_id",
    "snapshot_id",
    "context_id",
    "proposal_id",
    "approval_id",
    "delegation_id",
    "release_id",
    "call_id",
    "module_id",
    "version_id",
    "experiment_id",
    "lock_id",
    "attempt_id",
    "program_id",
    "entry_id",
    "score_id",
    "request_id",
    "connector_id",
    "plan_digest",
    "policy_id",
}
# These send the named value in the body, not the path.
BODY_ONLY = {
    ("delegated_approve_campaign", "delegation_id"),
    ("delegated_gate_decision", "delegation_id"),
    ("module_delegated_decision", "delegation_id"),
    ("experiment_delegated_decision", "delegation_id"),
    ("experiment_lock_commit", "delegation_id"),
    ("steer_campaign_placement", "stage_key"),
    ("storage_retention_apply", "plan_digest"),
    ("compute_attempt_score", "campaign_id"),
    ("propose_attempt_score", "campaign_id"),
    ("propose_attempt_enrollment", "experiment_id"),
    ("data_propose_ingest", "connector_id"),
}
PATH_CASES = [
    (method, parameter)
    for method, function in inspect.getmembers(ControlClient, inspect.iscoroutinefunction)
    if not method.startswith("_")
    for parameter in inspect.signature(function).parameters
    if parameter in PATH_PARAMETERS and (method, parameter) not in BODY_ONLY
]
VALUES = {
    "days": 7,
    "offset": 0,
    "limit": 5,
    "view": "logs",
    "outcome": "not_sent",
    "actual_cents": None,
    "reason": "r",
    "note": "n",
    "exclude": [],
}


def test_the_path_cases_cover_the_client():
    assert len(PATH_CASES) > 50
    assert {parameter for _, parameter in PATH_CASES} == PATH_PARAMETERS


@pytest.mark.parametrize("method,parameter", PATH_CASES)
def test_no_client_method_sends_a_slash_in_a_path_id(tmp_path, method, parameter):
    seen: list = []
    client = _client(tmp_path, lambda r: seen.append(r) or httpx.Response(200, json={}))
    function = getattr(client, method)
    arguments = {
        name: VALUES.get(name, "x")
        for name, spec in inspect.signature(function).parameters.items()
        if spec.default is inspect.Parameter.empty
    }
    arguments[parameter] = "a/b"
    with pytest.raises(ControlError, match="Invalid record identifier"):
        asyncio.run(function(**arguments))
    assert seen == []


def _routes(matched):
    app = FastAPI()

    @app.get("/campaigns/{campaign_id}")
    @app.get("/campaigns/{campaign_id}/receipt")
    @app.post("/campaigns/{campaign_id}/cancel")
    @app.post("/campaigns/{campaign_id}/stages/{stage_key}/cancel")
    def record(request: Request):
        matched.append(request.scope["route"].path)
        return {}

    return app


def test_an_id_cannot_choose_another_control_route(tmp_path):
    matched: list = []
    # ASGITransport hands the app the unquoted path, as uvicorn does.
    client = _client(tmp_path, httpx.ASGITransport(app=_routes(matched)))

    # The hazard itself: an encoded slash is a separator again once the server routes.
    asyncio.run(client._request("GET", "/campaigns/x%2Freceipt"))
    assert matched == ["/campaigns/{campaign_id}/receipt"]
    matched.clear()

    server = srv.create_server(client, campaign_tools=True)
    with pytest.raises(ToolError, match="Invalid record identifier"):
        _call(server, "tessera_get_campaign", {"campaign_id": "x/receipt"})
    cancel = {"expected_revision": 1, "reason": "r", "idempotency_key": "k"}
    with pytest.raises(ToolError, match="Invalid record identifier"):
        _call(server, "tessera_cancel_campaign", {"campaign_id": "C/stages/S", **cancel})
    assert matched == []
    _call(server, "tessera_get_campaign", {"campaign_id": "x"})
    _call(server, "tessera_cancel_campaign", {"campaign_id": "C", **cancel})
    assert matched == ["/campaigns/{campaign_id}", "/campaigns/{campaign_id}/cancel"]


# -- unknown arguments (P1-2) ----------------------------------------------------------------


@pytest.mark.parametrize(
    "flags,tool,arguments,unknown,accepted",
    [
        (
            {"campaign_tools": True},
            "tessera_rerun_campaign",
            {"campaign_id": "c", "idempotency_key": "k", "budget_cap": 5},
            "budget_cap",
            "budget_cap_cents",
        ),
        (
            {"approval_tool": True},
            "tessera_approve_campaign",
            {"campaign_id": "c", "expected_spec_digest": DIGEST, "review_delegation": "x-value"},
            "review_delegation",
            "review_delegation_id",
        ),
    ],
)
def test_a_misspelled_argument_is_refused_before_any_request(
    tmp_path, flags, tool, arguments, unknown, accepted
):
    seen: list = []
    client = _client(tmp_path, lambda r: seen.append(r) or httpx.Response(200, json={}))
    with pytest.raises(ToolError) as caught:
        _call(srv.create_server(client, **flags), tool, arguments)
    text = str(caught.value)
    assert f'Unknown arguments: ["{unknown}"]' in text and f'"{accepted}"' in text
    assert "x-value" not in text  # names only, never a value
    assert seen == []


@pytest.fixture(scope="module")
def full():
    return full_mcp_server()


ALL_TOOLS = sorted(tool.name for tool in asyncio.run(full_mcp_server().list_tools()))


@pytest.mark.parametrize("name", ALL_TOOLS)
def test_every_registered_tool_refuses_an_unknown_argument(full, name):
    # The stub client of ``full`` cannot send: reaching it would be another error.
    with pytest.raises(ToolError, match=r'Unknown arguments: \["__unknown__"\]'):
        asyncio.run(full.call_tool(name, {"__unknown__": 1}))


def test_an_unknown_tool_keeps_the_sdk_error(full):
    with pytest.raises(ToolError, match="Unknown tool: nope"):
        asyncio.run(full.call_tool("nope", {"a": 1}))


def test_the_argument_check_leaves_the_published_tools_unchanged(full, monkeypatch):
    def listing(server):
        tools = [t.model_dump(mode="json") for t in asyncio.run(server.list_tools())]
        return json.dumps(tools)

    monkeypatch.setattr(srv, "StrictArgumentsMCP", FastMCP)
    assert listing(full_mcp_server()) == listing(full)


# -- lost answers (P1-3) ---------------------------------------------------------------------


def _raise(kind):
    def handler(request):
        raise kind("secret-detail", request=request)

    return handler


LOST = [
    _raise(httpx.ReadTimeout),
    _raise(httpx.WriteTimeout),
    _raise(httpx.ReadError),
    _raise(httpx.RemoteProtocolError),
    lambda r: httpx.Response(500, json={"detail": "secret-detail"}),
    lambda r: httpx.Response(503, content=b"secret-detail"),
    lambda r: httpx.Response(200, content=b"secret-detail not json"),
    lambda r: httpx.Response(201, content=b'"' + b"x" * (2 * 1024 * 1024) + b'"'),
    lambda r: httpx.Response(202, json={"detail": "secret-detail"}),
]


@pytest.mark.parametrize("handler", LOST)
def test_a_keyed_write_with_no_usable_answer_names_its_key(tmp_path, handler):
    client = _client(tmp_path, handler)
    with pytest.raises(ControlOutcomeUnknown) as caught:
        asyncio.run(client.cancel_campaign("c", 1, "r", "my-key-1"))
    text = str(caught.value)
    assert caught.value.key == "my-key-1" and "my-key-1" in text and "Outcome unknown" in text
    assert "secret-detail" not in text and TOKEN not in text


@pytest.mark.parametrize("kind", [httpx.ConnectError, httpx.ConnectTimeout])
def test_a_failed_connection_says_the_write_was_not_sent(tmp_path, kind):
    client = _client(tmp_path, _raise(kind))
    with pytest.raises(ControlNotSent, match="not sent.*my-key-1") as caught:
        asyncio.run(client.cancel_campaign("c", 1, "r", "my-key-1"))
    assert "secret-detail" not in str(caught.value)


@pytest.mark.parametrize("status", [301, 400, 401, 403, 404, 409, 422])
def test_a_definite_refusal_is_not_an_unknown_outcome(tmp_path, status):
    client = _client(tmp_path, lambda r: httpx.Response(status, json={"detail": "secret-detail"}))
    with pytest.raises(ControlError, match=f"HTTP {status}") as caught:
        asyncio.run(client.cancel_campaign("c", 1, "r", "k"))
    assert type(caught.value) is ControlError and "secret-detail" not in str(caught.value)


def test_a_body_that_cannot_be_encoded_is_not_an_unknown_outcome(tmp_path):
    client = _client(tmp_path, lambda r: pytest.fail("nothing to send"))
    with pytest.raises(ControlError) as caught:
        asyncio.run(client.propose({"x": float("nan")}, {}, "k"))
    assert type(caught.value) is ControlError


def test_reads_and_unkeyed_calls_keep_the_plain_error(tmp_path):
    client = _client(tmp_path, _raise(httpx.ReadTimeout))
    for call in (client.status(), client.validate_campaign_spec({})):
        with pytest.raises(ControlError, match="unavailable or invalid response") as caught:
            asyncio.run(call)
        assert type(caught.value) is ControlError


GENERATED_KEYS = [
    (
        {"approval_tool": True},
        "tessera_approve_campaign",
        {"campaign_id": "c", "expected_spec_digest": DIGEST},
    ),
    (
        {"approval_tool": True},
        "tessera_record_gate_decision",
        {"campaign_id": "c", "decision": "go", "note": "n"},
    ),
    (
        {"provider_registration_tools": True},
        "tessera_register_provider",
        {"action": "add", "section": "self-hosted", "entry": {}},
    ),
    (
        {"model_spend_resolve_tool": True},
        "tessera_resolve_model_spend_reservation",
        {"call_id": "c", "outcome": "not_sent", "reason": "r"},
    ),
    ({"agent_talk_tools": True}, "tessera_agent_say", {"agent": "a", "text": "t"}),
    ({"agent_talk_tools": True}, "tessera_agent_stop", {"agent": "a", "reason": "r"}),
    (
        {"review_decision_tool": True},
        "tessera_resolve_review_finding",
        {
            "finding_id": "f",
            "decision": "accept",
            "rationale": "r",
            "expected_revision": 1,
            "expected_digest": DIGEST,
        },
    ),
    (
        {"review_decision_tool": True},
        "tessera_approve_review_job_tier",
        {"job_id": "j", "expected_revision": 1, "rationale": "r"},
    ),
]


class _Store:
    """Records one effect per key, as control does, and loses the first answer."""

    def __init__(self):
        self.revision, self.records, self.posts = 7, {}, []

    def __call__(self, request):
        if request.method == "GET":
            return httpx.Response(
                200, json={"revision": self.revision, "spec_digest": DIGEST, "digest": DIGEST}
            )
        key = request.headers["idempotency-key"]
        self.posts.append((key, request.content))
        if key in self.records:
            same = self.records[key] == request.content
            return httpx.Response(200 if same else 409, json={"ok": same})
        self.records[key] = request.content
        self.revision += 1  # the committed effect moves the campaign on
        raise httpx.ReadTimeout("lost", request=request)


@pytest.mark.parametrize("flags,tool,arguments", GENERATED_KEYS)
def test_a_generated_key_is_reported_and_its_replay_is_one_record(tmp_path, flags, tool, arguments):
    store = _Store()
    server = srv.create_server(_client(tmp_path, store), **flags)
    with pytest.raises(ToolError, match="Outcome unknown") as caught:
        _call(server, tool, arguments)
    text = str(caught.value)
    assert store.posts[0][0] in text
    replay = {**arguments, "idempotency_key": store.posts[0][0]}
    revision = re.search(r"expected_revision (\d+)", text)
    if revision:
        replay["expected_revision"] = int(revision[1])
    assert _call(server, tool, replay) == {"ok": True}
    assert store.posts[0] == store.posts[1] and len(store.records) == 1


def test_a_lost_scan_does_not_advise_a_key_the_tool_cannot_take(tmp_path):
    server = srv.create_server(_client(tmp_path, _raise(httpx.ReadTimeout)), campaign_tools=True)
    with pytest.raises(ToolError, match="scan=false") as caught:
        _call(server, "tessera_list_stuck_campaigns", {"scan": True})
    assert "idempotency key" not in str(caught.value)


# -- read-only annotations (P1-9) ------------------------------------------------------------

# Reviewed: declared on a write method or a non-read class, yet correctly marked read-only.
# (tessera_attempt_score_compute is class ``read`` under ADR 0344, so it needs no entry.)
READ_ONLY_EXCEPTIONS: frozenset[str] = frozenset()


def test_no_tool_that_can_write_is_marked_read_only(full):
    tools = {t.name: t.annotations for t in asyncio.run(full.list_tools())}
    wrong = set()
    for name, declared in MCP_TOOLS.items():
        if name not in tools or not tools[name].readOnlyHint:
            continue
        # An owner tool on a GET route is an owner-only read; the other classes record something
        # whatever method the table names (the stuck listing is a GET that can also scan).
        writes = declared.permission in {"propose", "decide_delegated"} or (
            declared.permission == "owner" and declared.method != "GET"
        )
        if writes:
            wrong.add(name)
    assert wrong == READ_ONLY_EXCEPTIONS
    listing = tools["tessera_list_stuck_campaigns"]
    assert listing.readOnlyHint is False and listing.idempotentHint is False


def test_every_read_tool_is_marked_read_only_unless_it_declares_a_side_effect(full):
    tools = {t.name: t.annotations for t in asyncio.run(full.list_tools())}
    reads = {n for n, d in MCP_TOOLS.items() if d.permission == "read" and n in tools}
    recording = reads & set(MCP_SIDE_EFFECTS)
    assert "tessera_attempt_score_compute" in recording
    assert {n for n in reads if tools[n].readOnlyHint is not True} == recording
    # A read that records something is not safe to repeat either (ADR 0344).
    assert {n for n in recording if tools[n].readOnlyHint is not False} == set()
    assert {n for n in recording if tools[n].idempotentHint is not False} == set()


# -- acceptance scripts (P1-8) ---------------------------------------------------------------


def test_no_mcp_check_script_hard_codes_a_macos_temp_directory():
    scripts = sorted((Path(__file__).parents[1] / "scripts").glob("check_mcp_*.py"))
    assert len(scripts) >= 5
    assert [p.name for p in scripts if "/private/tmp" in p.read_text(encoding="utf-8")] == []
