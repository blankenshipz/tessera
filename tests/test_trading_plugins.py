"""The public Trading plugin hooks in core (``tessera_control.trading_plugins``).

Entry points are faked through the module's one seam; nothing here needs an installed
distribution. Connectors appear only while the ``trading`` module is enabled; routers, tools
and commands mount when installed and the plugins themselves refuse until it is.
"""

from __future__ import annotations

import argparse
import json

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from secmaster_fixture import USER_AGENT, write_library
from tessera_trading_securitymaster import (
    EDGAR_CONNECTOR_ID,
    VENDOR_CONNECTOR_ID,
)
from tessera_trading_securitymaster.api import build_router
from tessera_trading_securitymaster.cli import add_parser
from tessera_trading_securitymaster.mcp_tools import register_secmaster_tools

from tessera_control import research_modules, trading_plugins
from tessera_control.api import create_app
from tessera_control.connector_kit import Connector
from tessera_control.research_data_commands import available_connectors
from tessera_control.research_data_config import write_private


class _Entry:
    def __init__(self, name, target, *, fail=False):
        self.name, self.value, self._target, self._fail = name, f"fake:{name}", target, fail

    def load(self):
        if self._fail:
            raise ImportError("broken plugin")
        return self._target


@pytest.fixture
def groups(monkeypatch):
    table: dict[str, list[_Entry]] = {}
    monkeypatch.setattr(trading_plugins, "_entry_points", lambda group: table.get(group, []))
    return table


@pytest.fixture
def enabled(monkeypatch):
    state = {"on": True}
    monkeypatch.setattr(
        research_modules, "module_ids", lambda: ("tessera.trading",) if state["on"] else ()
    )
    return state


class _FakeConnector(Connector):
    connector_id = "trading.fake.feed"
    connector_version = "1"
    licence_label = "fake-vendor-licence"


def test_only_the_four_trading_groups_load():
    with pytest.raises(ValueError):
        trading_plugins.load_plugins("tessera.research_connectors")
    assert set(trading_plugins.GROUPS) == {
        "tessera.trading.connectors",
        "tessera.trading.routers",
        "tessera.trading.mcp_tools",
        "tessera.trading.cli",
    }


def test_connectors_are_listed_only_while_the_trading_module_is_enabled(groups, enabled):
    groups[trading_plugins.CONNECTORS_GROUP] = [
        _Entry("fake", _FakeConnector),
        _Entry("broken", None, fail=True),
        _Entry("wrong", object),
    ]
    found = {cid: (cls, error) for cid, cls, error in trading_plugins.trading_connectors()}
    assert found["trading.fake.feed"] == (_FakeConnector, None)
    assert found["broken"] == (None, "ImportError")
    assert found["wrong"] == (None, "TypeError")
    assert "trading.fake.feed" in {cid for cid, _c, _e in available_connectors()}
    enabled["on"] = False
    assert trading_plugins.trading_connectors() == []
    assert "trading.fake.feed" not in {cid for cid, _c, _e in available_connectors()}


def test_a_trading_connector_that_declares_a_licence_is_classified_not_unknown(groups, enabled):
    """The platform-storage placement reads the declared label through this discovery, so a
    trading connector is placed under its own licence (or refused), never as unknown."""
    from tessera_control.licensed_labels import is_licensed_label
    from tessera_control.platform_artifacts_storage import declared_licence_label

    groups[trading_plugins.CONNECTORS_GROUP] = [_Entry("fake", _FakeConnector)]
    label = declared_licence_label("trading.fake.feed")
    assert label == "fake-vendor-licence" and is_licensed_label(label)
    enabled["on"] = False  # module off: the connector is not listed, so it cannot be placed
    from tessera_control.storage_providers import StorageUnavailable

    with pytest.raises(StorageUnavailable, match="licensed_connector_unknown"):
        declared_licence_label("trading.fake.feed")


def test_the_report_lists_load_errors_without_values(groups, enabled):
    groups[trading_plugins.ROUTERS_GROUP] = [
        _Entry("ok", build_router),
        _Entry("bad", 1, fail=True),
    ]
    report = trading_plugins.trading_plugin_report()
    assert {"group": "tessera.trading.routers", "name": "bad", "error": "ImportError"} in report
    assert all(set(row) == {"group", "name", "error"} for row in report)


def test_a_router_that_fails_to_mount_is_reported_and_logged_not_silent(groups, enabled, caplog):
    def explode():
        raise RuntimeError("secret detail that must not be echoed")

    groups[trading_plugins.ROUTERS_GROUP] = [_Entry("ok", build_router), _Entry("broken", explode)]
    mounted = trading_plugins.mount_trading_routers(create_app_stub())
    assert mounted == ["ok"]
    report = trading_plugins.trading_plugin_report()
    assert {
        "group": "tessera.trading.routers",
        "name": "broken",
        "error": "mount:RuntimeError",
    } in report
    assert "secret detail" not in json.dumps(report) + caplog.text
    assert "broken" in caplog.text
    # A later successful mount clears the failure.
    groups[trading_plugins.ROUTERS_GROUP] = [_Entry("broken", build_router)]
    assert trading_plugins.mount_trading_routers(create_app_stub()) == ["broken"]
    assert all(row["error"] is None for row in trading_plugins.trading_plugin_report())


def create_app_stub():
    from fastapi import FastAPI

    return FastAPI()


def _world(tmp_path, monkeypatch, groups):
    env = Env(tmp_path)
    lib = write_library(tmp_path / "lib")
    config = {
        "data_root": str(tmp_path / "data"),
        "connectors": {
            VENDOR_CONNECTOR_ID: {"settings": {"local_root": str(lib)}},
            EDGAR_CONNECTOR_ID: {"settings": {"user_agent": USER_AGENT}},
        },
    }
    write_private(env.state / "research-data.json", json.dumps(config))
    groups[trading_plugins.ROUTERS_GROUP] = [
        _Entry("secmaster", build_router),
        _Entry("broken", None, fail=True),
    ]
    app = create_app(env.state)  # mounts the installed plugin routers itself
    return env, TestClient(app, raise_server_exceptions=False)


def _reader(env):
    env.agent(["data:read"], name="reader")
    return {
        "Authorization": "Bearer synthetic-reader-token-" + "x" * 30,
        "X-Agent-Destination": "planner.local",
    }


def test_core_mounts_an_installed_router_and_the_plugin_refuses_until_enabled(
    tmp_path, monkeypatch, groups, enabled
):
    env, client = _world(tmp_path, monkeypatch, groups)
    reader = _reader(env)
    url = "/trading/data/secmaster/status"
    assert client.get(url, headers=reader).status_code == 200  # a broken sibling is skipped
    enabled["on"] = False
    refused = client.get(url, headers=reader)
    assert refused.status_code == 409 and refused.json()["code"] == "trading_module_disabled"


def test_no_installed_router_means_no_trading_route(tmp_path, monkeypatch, groups, enabled):
    env = Env(tmp_path)
    client = TestClient(create_app(env.state), raise_server_exceptions=False)
    assert client.get("/trading/data/secmaster/status").status_code == 404


def test_mcp_registration_passes_the_held_scopes_and_skips_a_failing_plugin(groups, enabled):
    seen = []

    class _Tools:
        def tool(self, **_):
            return lambda fn: fn

    def register(server, client, actions):
        seen.append(actions)
        return ["tessera_fake_tool"]

    def explode(server, client, actions):
        raise RuntimeError("boom")

    groups[trading_plugins.MCP_TOOLS_GROUP] = [
        _Entry("a", register),
        _Entry("b", explode),
        _Entry("c", None, fail=True),
    ]
    held = frozenset({"data:read"})
    names = trading_plugins.register_trading_mcp_tools(_Tools(), object(), held)
    assert names == ["tessera_fake_tool"] and seen == [held]
    # The real security master tool set uses only the public client methods.
    groups[trading_plugins.MCP_TOOLS_GROUP] = [_Entry("secmaster", register_secmaster_tools)]
    calls = []

    class _Server:
        def tool(self, **_):
            return lambda fn: fn

    class _Client:
        async def research_get(self, path, as_of_cursor=None, query=None):
            calls.append(path)
            return {}

        async def research_post(self, path, body, key):
            calls.append(path)
            return {}

    registered = trading_plugins.register_trading_mcp_tools(_Server(), _Client(), held)
    assert registered and all("secmaster" in name for name in registered)
    enabled["on"] = False
    assert trading_plugins.register_trading_mcp_tools(_Server(), _Client(), held) == []


def test_cli_adds_a_trading_command_only_when_a_plugin_is_installed(groups, enabled):
    root = argparse.ArgumentParser()
    trading_plugins.add_trading_cli(root.add_subparsers(dest="command"))
    with pytest.raises(SystemExit):
        root.parse_args(["trading", "secmaster", "status"])  # nothing installed: no command

    ran = []

    def add_fake(areas):
        command = areas.add_parser("fake")
        command.set_defaults(handler=lambda arguments: ran.append(arguments.trading_area) or 7)
        return command

    groups[trading_plugins.CLI_GROUP] = [
        _Entry("fake", add_fake),
        _Entry("broken", None, fail=True),
    ]
    root = argparse.ArgumentParser()
    trading_plugins.add_trading_cli(root.add_subparsers(dest="command"))
    arguments = root.parse_args(["trading", "fake"])
    assert trading_plugins.run_trading_cli(arguments) == 7 and ran == ["fake"]
    groups[trading_plugins.CLI_GROUP] = [_Entry("secmaster", add_parser)]
    root = argparse.ArgumentParser()
    trading_plugins.add_trading_cli(root.add_subparsers(dest="command"))
    parsed = root.parse_args(["trading", "secmaster", "status"])
    assert parsed.secmaster_action == "status" and callable(parsed.handler)


def test_core_cli_parser_includes_the_trading_command(groups, enabled):
    from tessera_control import cli

    groups[trading_plugins.CLI_GROUP] = [_Entry("secmaster", add_parser)]
    parsed = cli.parser().parse_args(["trading", "secmaster", "status"])
    assert parsed.command == "trading" and parsed.secmaster_action == "status"


def test_a_plugin_failing_mid_registration_leaves_no_undeclared_tool(groups, enabled):
    """Tools a failing tool set registered before raising are removed, so the server still
    passes its registry check without that plugin; declarations belong to one server only."""
    fastmcp = pytest.importorskip("mcp.server.fastmcp")

    def declared_tool() -> str:
        return "ok"

    def register(server, client, actions):
        server.tool(name="tessera_fake_declared")(declared_tool)
        return ["tessera_fake_declared"]

    register.mcp_tool_declarations = {"tessera_fake_declared": object()}

    def half_then_explode(server, client, actions):
        server.tool(name="tessera_fake_partial")(declared_tool)
        raise RuntimeError("boom")

    groups[trading_plugins.MCP_TOOLS_GROUP] = [
        _Entry("a", register),
        _Entry("b", half_then_explode),
    ]
    server = fastmcp.FastMCP("t")
    names = trading_plugins.register_trading_mcp_tools(server, object(), frozenset({"data:read"}))
    assert names == ["tessera_fake_declared"]
    listed = {tool.name for tool in server._tool_manager.list_tools()}
    assert listed == {"tessera_fake_declared"}
    assert set(trading_plugins.plugin_mcp_declarations(server)) == {"tessera_fake_declared"}
    # Another server is never satisfied by the first server's declarations.
    assert trading_plugins.plugin_mcp_declarations(fastmcp.FastMCP("other")) == {}
    assert trading_plugins.plugin_mcp_declarations() == {}
