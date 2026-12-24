"""The MCP tool specs: read-only, scoped, and refusing with a structured error."""

from __future__ import annotations

import asyncio
import tomllib
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest
from surface_samples import NAMES, evidence
from tessera_materials_surfaces import PREFIX, READ_SCOPE
from tessera_materials_surfaces.mcp_tools import build_tools, register

from tessera_control.tool_registry_mcp_table import MCP_TOOLS, McpToolDecl
from tessera_mcp.client import ControlError, ControlRefusal


def call(tool):
    return asyncio.run(tool.handler())


class Client:
    def __init__(self, answer):
        self.answer, self.paths = answer, []

    async def research_get(self, path):
        self.paths.append(path)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_there_is_one_read_only_tool_per_surface():
    tools = build_tools(source=evidence(), enabled=True)
    assert [tool.name for tool in tools] == [
        "tessera_materials_" + name.replace("-", "_") for name in NAMES
    ]
    for tool in tools:
        assert tool.annotations["readOnlyHint"] is True
        assert tool.annotations["destructiveHint"] is False
        assert tool.annotations["idempotentHint"] is True
        assert (tool.scope, tool.method) == (READ_SCOPE, "GET") == ("data:read", "GET")
        assert tool.input_schema["properties"] == {}


def test_a_credential_without_the_read_scope_gets_no_tool():
    assert build_tools(actions=frozenset({"campaign:read"})) == []
    assert len(build_tools(actions=frozenset({READ_SCOPE}))) == 7


@pytest.mark.parametrize("index", range(7))
def test_a_tool_reads_its_source_only_when_enabled(index):
    on = build_tools(source=evidence(), enabled=True)[index]
    assert call(on)["surface"] == NAMES[index]
    client = Client({})
    for off in (
        build_tools(source=evidence(), enabled=False)[index],
        build_tools(client, enabled=lambda: False)[index],
        build_tools()[index],  # this process has registered no module
    ):
        error = call(off)["error"]
        assert error["code"] == "materials_module_disabled"
        assert error["detail"] and not error["detail"].startswith("materials_")
    assert client.paths == []


@pytest.mark.parametrize("index", range(7))
def test_with_a_client_a_tool_calls_its_route(index):
    client = Client({"surface": NAMES[index]})
    assert call(build_tools(client)[index]) == client.answer
    assert client.paths == [f"{PREFIX}/{NAMES[index]}"]


def test_the_control_services_refusals_are_structured():
    refused = build_tools(Client(ControlRefusal("materials_module_disabled")))[0]
    assert call(refused)["error"]["code"] == "materials_module_disabled"
    denied = ControlError("denied")
    denied.denied_status = 409
    assert call(build_tools(Client(denied))[0])["error"] == {
        "code": "control_refused",
        "detail": "the control service answered HTTP 409",
    }
    with pytest.raises(ControlError):  # a failure is not a refusal
        call(build_tools(Client(ControlError("unavailable")))[0])


def test_a_missing_or_ambiguous_source_is_not_an_empty_answer():
    assert call(build_tools(enabled=True)[0])["error"]["code"] == "materials_evidence_unreadable"
    with pytest.raises(ValueError, match="not both"):
        build_tools(Client({}), source=evidence())


class Server:
    """The one method of the MCP server that ``register`` uses."""

    def __init__(self):
        self.tools = {}

    def tool(self, *, name, description, annotations):
        def add(function):
            assert name not in self.tools
            self.tools[name] = (function, description, annotations)
            return function

        return add


def test_the_entry_point_registers_exactly_the_tools_it_declares():
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())["project"]
    group = "tessera.module.mcp_tools"
    ((name, value),) = project["entry-points"][group].items()
    assert name == "materials" and EntryPoint(name, value, group).load() is register

    server, client = Server(), Client({"surface": "structures"})
    names = register(server, client, frozenset({READ_SCOPE}))
    assert names == ["tessera_materials_" + name.replace("-", "_") for name in NAMES]
    assert set(names) == set(server.tools) == set(register.mcp_tool_declarations)
    assert not set(names) & set(MCP_TOOLS)
    for surface, tool in zip(NAMES, names, strict=True):
        declared = register.mcp_tool_declarations[tool]
        assert isinstance(declared, McpToolDecl)
        assert declared[1:] == ("data:read", "GET", f"{PREFIX}/{surface}", "read")
        function, description, annotations = server.tools[tool]
        assert description.startswith("Read-only: ")
        assert annotations.readOnlyHint is True and annotations.destructiveHint is False
        # This process has registered no module: the route decides, not the local registry.
        assert asyncio.run(function()) == client.answer
    assert client.paths == [f"{PREFIX}/{surface}" for surface in NAMES]


def test_register_adds_nothing_without_the_read_scope():
    server = Server()
    assert register(server, Client({}), frozenset({"campaign:read"})) == []
    assert server.tools == {}


def test_a_registered_tool_relays_the_routes_refusal():
    server = Server()
    register(server, Client(ControlRefusal("materials_module_disabled")), frozenset({READ_SCOPE}))
    function, *_ = server.tools["tessera_materials_plugins"]
    assert asyncio.run(function())["error"]["code"] == "materials_module_disabled"


def test_the_real_mcp_server_accepts_the_tools():
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("test")
    names = register(server, Client({"surface": "plugins"}), frozenset({READ_SCOPE}))
    listed = asyncio.run(server.list_tools())
    assert [tool.name for tool in listed] == names
    assert all(tool.inputSchema["properties"] == {} for tool in listed)
    asyncio.run(server.call_tool("tessera_materials_plugins", {}))
