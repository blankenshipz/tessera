"""The documents, the served API, the MCP registry and the smoke check name the same things."""

from __future__ import annotations

import asyncio
import json
import re
import warnings
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from mcp_required import require_mcp

from tessera_control.api import create_app
from tessera_control.cli import main
from tessera_control.store import initialize_state
from tessera_control.tool_registry import full_mcp_server, served_routes

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
MANIFEST = DOCS / "agent-tools" / "platform-agent-manifest.json"
# Each document with the fewest routes (or tools) it must yield, so a changed format or a broken
# pattern fails here instead of checking nothing.
ROUTE_DOCS = {
    "api-mcp-quickstart.md": 6,
    "control-api-errors.md": 1,
    "local-api-workflow.md": 7,
    "records-api.md": 24,
    "mcp-campaign-client-path.md": 30,
    "mcp-review-jobs.md": 8,
    "offplatform-agent-interop.md": 4,
    "agent-authority-interface.md": 10,
}
TOOL_DOCS = {
    "mcp-client-contract.md": 6,
    "mcp-campaign-client-path.md": 35,
    "mcp-steering.md": 25,
    "mcp-review-jobs.md": 9,
    "mcp-full-workflow.md": 7,
}
# Documented, but not routes of the control API.
NOT_CONTROL = {
    ("GET", "/openapi.json"),  # documented as not served by default
    ("GET", "/.well-known/agent-card.json"),  # the A2A peer, its own server
}
ROUTE = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE)\s+(/[^\s`\"'|),;]*)")
TOOL = re.compile(r"\btessera_[a-z0-9]+(?:_[a-z0-9]+)*\b")  # not a prefix such as tessera_x_*


def _shape(path):
    """A path without its query, end punctuation and parameter names."""
    return re.sub(r"\{[^}]*\}", "{}", re.split(r"[?\[]", path)[0].rstrip(".:*"))


def _routes(text):
    return {(method, _shape(path)) for method, path in ROUTE.findall(text)}


def _tools(text, known):
    packages = {path.name for path in (ROOT / "src").iterdir() if path.is_dir()}
    # An MCP host may show a tool with the server's name in front.
    prefixed = {f"tessera_{name}" for name in known}
    return set(TOOL.findall(text)) - packages - prefixed


@pytest.fixture(scope="module")
def app(tmp_path_factory):
    state = tmp_path_factory.mktemp("parity") / "state"
    initialize_state(state)
    return create_app(state)


@pytest.fixture(scope="module")
def described(app):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        paths = app.openapi()["paths"]
    return {(method.upper(), path) for path, item in paths.items() for method in item}


@pytest.fixture(scope="module")
def live_tools():
    require_mcp()
    return {tool.name: tool.inputSchema for tool in asyncio.run(full_mcp_server().list_tools())}


@pytest.fixture(scope="module")
def manifest_tools():
    tools = json.loads(MANIFEST.read_text(encoding="utf-8"))["tools"]
    return {tool["mcp_tool"] for tool in tools if tool["mcp_tool"]}


def test_the_patterns_read_the_forms_the_documents_use():
    text = (
        "`GET /a/{id}`, POST /b/{x}/c. | `GET /d?limit=1` | GET /e[?q=] TARGET /no "
        "`tessera_one_two`, tessera_three_* and tessera_four."
    )
    assert _routes(text) == {("GET", "/a/{}"), ("POST", "/b/{}/c"), ("GET", "/d"), ("GET", "/e")}
    assert _tools(text, set()) == {"tessera_one_two", "tessera_four"}


# -- the API ---------------------------------------------------------------------------------


@pytest.mark.parametrize("name", ROUTE_DOCS)
def test_documented_routes_exist(described, name):
    documented = _routes((DOCS / name).read_text(encoding="utf-8")) - NOT_CONTROL
    assert len(documented) >= ROUTE_DOCS[name], "too few routes were read from the document"
    assert documented - {(method, _shape(path)) for method, path in described} == set()


def test_every_described_route_is_served(app, described):
    assert len(described) > 400
    assert described <= {(method, path) for method, path, _ in served_routes(app)}
    http = TestClient(app, raise_server_exceptions=False)
    # Without a credential nothing is read or changed, but an unrouted request is told apart.
    unrouted = []
    for method, path in sorted(described):
        reply = http.request(method, re.sub(r"\{[^}]*\}", "x", path))
        if reply.status_code == 405 or (
            reply.status_code == 404 and reply.json() == {"detail": "Not Found"}
        ):
            unrouted.append((method, path))
    assert unrouted == []
    assert http.get("/no-such-route").json() == {"detail": "Not Found"}  # what the loop looks for


def test_health_routes_are_described_and_openapi_is_not_served(app, described):
    assert {("GET", path) for path in ("/health", "/health/live", "/health/ready")} <= described
    http = TestClient(app)
    for path, status in (("/health", "ok"), ("/health/live", "live"), ("/health/ready", "ready")):
        reply = http.get(path)
        assert (reply.status_code, reply.json()["status"]) == (200, status)
    assert http.get("/openapi.json").status_code == 404


# -- MCP -------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", TOOL_DOCS)
def test_documented_tools_exist(live_tools, manifest_tools, name):
    documented = _tools((DOCS / name).read_text(encoding="utf-8"), manifest_tools)
    assert len(documented) >= TOOL_DOCS[name], "too few tools were read from the document"
    assert documented - manifest_tools == set()
    assert documented - live_tools.keys() == set()


def test_the_documented_manifest_is_what_the_command_writes(tmp_path):
    require_mcp()
    out = tmp_path / "manifest.json"
    assert main(["mcp", "manifest", "--agent-view", "--out", str(out)]) == 0
    assert out.read_bytes() == MANIFEST.read_bytes()


def test_the_check_expects_exactly_the_live_registry(live_tools):
    from tessera_control.live_check_mcp import (
        compare,
        manifest_schemas,
        registered_tools,
        shipped_manifest,
    )

    assert shipped_manifest() == MANIFEST
    expected = manifest_schemas(json.loads(MANIFEST.read_text(encoding="utf-8")))
    assert len(expected) > 100
    registered, plugins = registered_tools()
    assert registered == live_tools
    own = {name: schema for name, schema in live_tools.items() if name not in plugins}
    assert compare(own, expected) == ([], [], [])
