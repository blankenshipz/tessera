"""Every Trading MCP tool refuses live-execution argument names, declared or not, with
``live_execution_refused`` instead of answering as paper, on the SDK's ``FastMCP`` and on the
MCP server's strict argument check."""

from __future__ import annotations

import asyncio

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from tessera_trading.inspection_surfaces import VIEWS
from tessera_trading.preview_surfaces import PREVIEW_TOOL
from tessera_trading.safety import LIVE_FLAGS
from tessera_trading.summary_surfaces import SUMMARY_TOOL
from test_trading_summary import _agent, _instance, _Through, trading

from tessera_control import trading_plugins
from tessera_mcp.server import StrictArgumentsMCP

__all__ = ["trading"]  # the shared fixture

TOOLS = [SUMMARY_TOOL, *(view.tool for view in VIEWS), PREVIEW_TOOL]
RANKINGS = next(view.tool for view in VIEWS if view.season)


def _server(cls, client):
    server = cls("trading")
    names = trading_plugins.register_trading_mcp_tools(server, client, frozenset({"data:read"}))
    assert set(TOOLS) <= set(names)
    return server


def _call(server, tool, arguments):
    given = {"season_id": "s1"} if tool == RANKINGS else {}
    return asyncio.run(server.call_tool(tool, {**given, **arguments}))


LIVE_ARGUMENTS = [{flag: True} for flag in sorted(LIVE_FLAGS)]
# Spellings a tool does not declare: the SDK's FastMCP would drop them, the strict server refuses
# them as unknown arguments, and the raw-argument check refuses them as live execution.
UNDECLARED_LIVE_ARGUMENTS = [
    {"submit-order": True},
    {"Live_Execution": "on"},
    {"PLACE-ORDERS": 1},
    {"allow-live": "yes"},
]


@pytest.mark.parametrize("cls", [FastMCP, StrictArgumentsMCP], ids=["fastmcp", "strict"])
@pytest.mark.parametrize("arguments", LIVE_ARGUMENTS)
def test_every_tool_refuses_every_live_execution_argument(cls, arguments, trading, tmp_path):
    env, http = _instance(tmp_path)
    client = _Through(http, _agent(env))
    server = _server(cls, client)
    for tool in TOOLS:
        result = _call(server, tool, arguments)
        assert not isinstance(result, tuple), (tool, arguments)
        assert result.isError and result.structuredContent["code"] == "live_execution_refused", (
            tool,
            arguments,
        )
    assert client.sent == []


@pytest.mark.parametrize("arguments", UNDECLARED_LIVE_ARGUMENTS)
def test_an_undeclared_live_spelling_is_refused_not_answered_as_paper(arguments, trading, tmp_path):
    env, http = _instance(tmp_path)
    client = _Through(http, _agent(env))
    for tool in TOOLS:
        result = _call(_server(FastMCP, client), tool, arguments)
        assert not isinstance(result, tuple), (tool, arguments)
        assert result.isError and result.structuredContent["code"] == "live_execution_refused", (
            tool,
            arguments,
        )
        with pytest.raises(ToolError, match="Unknown arguments"):
            _call(_server(StrictArgumentsMCP, client), tool, arguments)
    assert client.sent == []


@pytest.mark.parametrize("cls", [FastMCP, StrictArgumentsMCP], ids=["fastmcp", "strict"])
def test_false_live_arguments_are_answered_as_paper(cls, trading, tmp_path, monkeypatch):
    from tessera_trading import inspection as views

    for name in [n for n in vars(views) if n.endswith("_study")]:
        monkeypatch.setattr(views, name, getattr(views, name).__wrapped__, raising=False)
    env, http = _instance(tmp_path)
    client = _Through(http, _agent(env))
    server = _server(cls, client)
    for tool in TOOLS:
        result = _call(server, tool, {flag: False for flag in LIVE_FLAGS})
        assert isinstance(result, tuple), (tool, result)


def test_an_undeclared_argument_that_is_not_live_is_refused_by_the_strict_server(trading, tmp_path):
    env, http = _instance(tmp_path)
    client = _Through(http, _agent(env))
    server = _server(StrictArgumentsMCP, client)
    for tool in TOOLS:
        with pytest.raises(ToolError, match="Unknown arguments"):
            _call(server, tool, {"unexpected": 1})
    assert client.sent == []
