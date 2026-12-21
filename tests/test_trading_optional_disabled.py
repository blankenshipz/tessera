"""Core with Trading installed but not enabled, and with the plugins switched off.

Trading is optional at three levels: not installed (see test_trading_optional_absent), installed
but not enabled on the instance (the default: connectors are not listed and every route and
command refuses with ``trading_module_disabled``), and the deployment-wide off switch
``TESSERA_TRADING_PLUGINS=off`` (nothing is loaded at all).
"""

from __future__ import annotations

import argparse
import asyncio
import json

import httpx
import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from secmaster_fixture import USER_AGENT, write_library
from tessera_trading_securitymaster import EDGAR_CONNECTOR_ID, VENDOR_CONNECTOR_ID
from tessera_trading_securitymaster.api import build_router
from tessera_trading_securitymaster.cli import add_parser
from tessera_trading_securitymaster.mcp_tools import register_secmaster_tools
from trading_package import install_trading, trading

from tessera_control import cli, research_modules, trading_plugins
from tessera_control.api import create_app
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.research_data_commands import available_connectors
from tessera_control.research_data_config import write_private
from tessera_control.research_modules import register_module, reset_modules
from tessera_mcp.client import ControlClient
from tessera_mcp.config import Config
from tessera_mcp.data_tools import DATA_TOOL_SCOPES
from tessera_mcp.server import create_server

STATUS = "/trading/data/secmaster/status"


class _Entry:
    def __init__(self, name, target):
        self.name, self.value, self._target = name, f"installed:{name}", target

    def load(self):
        return self._target


@pytest.fixture
def installed(monkeypatch):
    """Trading and the security master look installed (entry points); nothing is enabled."""
    install_trading(monkeypatch)
    table = {
        trading_plugins.ROUTERS_GROUP: [_Entry("secmaster", build_router)],
        trading_plugins.MCP_TOOLS_GROUP: [_Entry("secmaster", register_secmaster_tools)],
        trading_plugins.CLI_GROUP: [_Entry("secmaster", add_parser)],
    }
    monkeypatch.setattr(trading_plugins, "_entry_points", lambda group: table.get(group, []))
    monkeypatch.delenv(trading_plugins.DISABLE_ENV, raising=False)
    return table


def _world(tmp_path):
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
    env.agent(["data:read"], name="reader")
    reader = {
        "Authorization": "Bearer synthetic-reader-token-" + "x" * 30,
        "X-Agent-Destination": "planner.local",
    }
    return env, reader


def _tools(env, app, tmp_path):
    token = tmp_path / "agent.token"
    token.write_text("synthetic-mcp-token-" + "x" * 30)
    token.chmod(0o600)
    control = ControlClient(
        Config("http://127.0.0.1:8765", token, env.project["id"], "planner.local"),
        httpx.ASGITransport(app=app),
    )
    server = create_server(control, data_actions=frozenset(DATA_TOOL_SCOPES.values()))
    return {t.name for t in asyncio.run(server.list_tools())}


def test_installed_but_not_enabled_registers_nothing_and_refuses_everything(tmp_path, installed):
    env, reader = _world(tmp_path)
    # Nothing is enabled on a fresh instance, although the entry point is visible.
    assert research_modules.configure_modules(database_path=env.state / "tessera.sqlite3") == ()
    assert research_modules.module_ids() == ()
    # Connectors are not listed, so none can be run or placed.
    assert not any(
        "secmaster" in cid or "historicaldata" in cid for cid, _c, _e in available_connectors()
    )
    assert trading_plugins.trading_connectors() == []
    app = create_app(env.state)
    client = TestClient(app, raise_server_exceptions=False)
    assert STATUS in app.openapi()["paths"]
    refused = client.get(STATUS, headers=reader)
    assert refused.status_code == 409 and refused.json()["code"] == "trading_module_disabled"
    # The tool set hides itself while the module is not enabled in the server's process.
    assert not [n for n in _tools(env, app, tmp_path) if "secmaster" in n]
    # The command exists and refuses with the same code.
    with pytest.raises(SystemExit) as exited:
        cli.main(["trading", "secmaster", "--state-dir", str(env.state), "status"])
    assert "trading_module_disabled" in str(exited.value.code)


def test_the_off_switch_removes_every_hook_even_when_the_module_is_enabled(
    tmp_path, installed, monkeypatch
):
    env, reader = _world(tmp_path)
    monkeypatch.setattr(research_modules, "module_ids", lambda: ("tessera.trading",))
    assert trading_plugins.trading_enabled()
    assert trading_plugins.load_plugins(trading_plugins.ROUTERS_GROUP)  # on: loaded
    assert [n for n in _tools(env, create_app(env.state), tmp_path) if "secmaster" in n]
    monkeypatch.setenv(trading_plugins.DISABLE_ENV, "off")
    assert trading_plugins.plugins_disabled()
    for group in trading_plugins.GROUPS:
        assert trading_plugins.load_plugins(group) == ()
    assert trading_plugins.trading_plugin_report() == []
    assert trading_plugins.trading_connectors() == []
    app = create_app(env.state)
    client = TestClient(app, raise_server_exceptions=False)
    assert client.get(STATUS, headers=reader).status_code == 404  # not mounted at all
    assert STATUS not in app.openapi()["paths"]
    assert not [n for n in _tools(env, app, tmp_path) if "secmaster" in n]
    root = argparse.ArgumentParser()
    trading_plugins.add_trading_cli(root.add_subparsers(dest="command"))
    with pytest.raises(SystemExit):
        root.parse_args(["trading", "secmaster", "status"])


@pytest.mark.parametrize("value", ["off", "OFF", "0", "false", "no", "disabled", " off "])
def test_off_switch_values(monkeypatch, value):
    monkeypatch.setenv(trading_plugins.DISABLE_ENV, value)
    assert trading_plugins.plugins_disabled()


@pytest.mark.parametrize("value", ["", "on", "1", "true", "yes", "anything"])
def test_other_values_leave_plugins_on(monkeypatch, value):
    monkeypatch.setenv(trading_plugins.DISABLE_ENV, value)
    assert not trading_plugins.plugins_disabled()


def test_the_schema_trading_rides_on_is_core_generic_and_inert_while_disabled(tmp_path, installed):
    """Schema 99 holds the generic research-module, experiment and ledger tables: none is named
    for Trading, and they stay empty until a module is enabled."""
    import sqlite3

    env, _reader = _world(tmp_path)
    connection = sqlite3.connect(env.state / "tessera.sqlite3")
    try:
        names = [
            r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ]
        assert not [n for n in names if "trading" in n or "secmaster" in n or "historical" in n]
        for table in ("research_module_state", "research_module_proposals"):
            assert connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    finally:
        connection.close()


def test_a_module_registered_under_its_real_id_switches_every_hook_on(tmp_path, installed):
    """The registry holds the module's real id (``tessera.trading``), not the entry-point name;
    the hooks and the plugins must agree with it, or an enabled module would stay refused."""
    env, reader = _world(tmp_path)
    reset_modules()
    reset_metric_categories()
    try:
        register_module(trading())
        assert research_modules.module_ids() == ("tessera.trading",)
        assert trading_plugins.trading_enabled()
        app = create_app(env.state)
        client = TestClient(app, raise_server_exceptions=False)
        assert client.get(STATUS, headers=reader).status_code == 200
        assert [n for n in _tools(env, app, tmp_path) if "secmaster" in n]
    finally:
        reset_modules()
        reset_metric_categories()
    refused = TestClient(create_app(env.state), raise_server_exceptions=False).get(
        STATUS, headers=reader
    )
    assert refused.status_code == 409
