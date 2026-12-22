"""Documented refusal codes reach the agent; anything else in a refusal stays opaque."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from mcp_required import require_mcp

require_mcp()

from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402
from test_tool_manifest import _dummy  # noqa: E402

from tessera_control.agent_campaign_ops import (  # noqa: E402
    HANG_FENCE_UNKNOWN,
    HANG_IN_FLIGHT,
    HANG_NOT_FENCED,
    HANG_NOT_RUNNING,
    HANG_TIMESTAMP_UNKNOWN,
    HANG_TOO_EARLY,
)
from tessera_mcp import tool_manifest as tm  # noqa: E402
from tessera_mcp.client import HANG_REFUSALS, ControlClient  # noqa: E402
from tessera_mcp.config import Config  # noqa: E402
from tessera_mcp.server import create_server  # noqa: E402

MARKER = "protected-secret-marker"
GENERIC = {"forbidden", "invalid", "invalid_request", "not_found"}
DOCUMENTED = {
    entry["mcp_tool"]: sorted(set(entry["refusal_codes"]) - GENERIC)
    for entry in tm.build_manifest()["tools"]
    if entry["mcp_tool"]
}
CASES = [(tool, code) for tool, codes in sorted(DOCUMENTED.items()) for code in codes]


def _scopes(module):
    return frozenset(
        getattr(__import__(module, fromlist=["x"]), tm.MCP_MODULES[module][0]).values()
    )


def _server(tmp_path, body, status=409):
    reference = tmp_path / "token"
    reference.write_text("synthetic-agent-token")
    reference.chmod(0o600)
    client = ControlClient(
        Config("http://127.0.0.1:8765", reference, "proj1", "dest"),
        httpx.MockTransport(lambda request: httpx.Response(status, json=body)),
    )
    return create_server(
        client,
        campaign_tools=True,
        module_actions=_scopes("tessera_mcp.module_tools"),
        experiment_actions=_scopes("tessera_mcp.experiment_tools")
        | _scopes("tessera_mcp.attempt_tools")
        | _scopes("tessera_mcp.gate_read_tools"),
        data_actions=_scopes("tessera_mcp.data_tools"),
    )


def _refusal(tmp_path, tool, body):
    server = _server(tmp_path, body)
    schema = {t.name: t for t in asyncio.run(server.list_tools())}[tool].inputSchema
    arguments = {
        name: _dummy(value)
        for name, value in schema.get("properties", {}).items()
        if name in schema.get("required", [])
    }
    with pytest.raises(ToolError) as caught:
        asyncio.run(server.call_tool(tool, arguments))
    text = str(caught.value)
    assert "HTTP 409" in text, text  # the call reached control and was refused
    assert MARKER not in text
    return text


def test_the_manifest_documents_codes_for_many_tools():
    assert len(CASES) > 80 and set(DOCUMENTED) == set(tm.TOOL_ROUTES)


@pytest.mark.parametrize("tool,code", CASES)
def test_every_documented_refusal_code_is_relayed(tmp_path, tool, code):
    body = {"detail": f"{code}: {MARKER}", "code": code}
    if code == "outside_delegation":
        body |= {"outside_delegation": True, "reasons": ["cap_exceeded"], "escalated_to": "owner"}
    text = _refusal(tmp_path, tool, body)
    assert code in text
    if code == "outside_delegation":
        assert "cap_exceeded" in text


@pytest.mark.parametrize("tool", sorted(DOCUMENTED))
def test_an_unknown_code_and_all_prose_stay_opaque(tmp_path, tool):
    for body in (
        {"detail": MARKER, "code": MARKER},
        {"detail": MARKER, "code": "undocumented_code"},
        {"detail": f"undocumented_code: {MARKER}"},
        [MARKER],
    ):
        assert "undocumented_code" not in _refusal(tmp_path, tool, body)


HANG_CODES = {
    HANG_NOT_RUNNING,
    HANG_NOT_FENCED,
    HANG_FENCE_UNKNOWN,
    HANG_TIMESTAMP_UNKNOWN,
    HANG_TOO_EARLY,
    HANG_IN_FLIGHT,
}


@pytest.mark.parametrize("code", sorted(HANG_CODES))
def test_the_hung_live_check_codes_are_relayed(tmp_path, code):
    assert code in HANG_REFUSALS
    text = _refusal(tmp_path, "tessera_end_hung_live_check", {"detail": MARKER, "code": code})
    assert code in text
    assert "other_code" not in _refusal(
        tmp_path, "tessera_end_hung_live_check", {"detail": MARKER, "code": "other_code"}
    )


@pytest.mark.parametrize(
    "detail,relayed",
    [
        (f"review_delegation_not_named: you hold {MARKER}", True),
        (f"review_delegation_not_named_{MARKER}", False),
        (f"{MARKER} review_delegation_not_named: x", False),
        (f"review_delegation_refused: {MARKER}", False),
    ],
)
def test_an_unnamed_review_delegation_is_relayed_by_exact_prefix(tmp_path, detail, relayed):
    reference = tmp_path / "token"
    reference.write_text("synthetic-person-token")
    reference.chmod(0o600)

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"revision": 1, "spec_digest": "d" * 64})
        return httpx.Response(409, json={"detail": detail})

    server = create_server(
        ControlClient(
            Config("http://127.0.0.1:8765", reference, "proj1", "dest"),
            httpx.MockTransport(handler),
        ),
        approval_tool=True,
    )
    with pytest.raises(ToolError, match="HTTP 409") as caught:
        asyncio.run(
            server.call_tool(
                "tessera_approve_campaign",
                {"campaign_id": "c", "expected_spec_digest": "d" * 64},
            )
        )
    text = str(caught.value)
    assert ("review_delegation_not_named" in text) is relayed and MARKER not in text
