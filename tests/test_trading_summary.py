"""The Trading summary route, tool and command, and the paper-only safety rules.

Everything is synthetic. The entry points are the ones the package declares, read from its
``pyproject.toml`` and served through core's one seam, so the wiring itself is under test.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import tomllib
from importlib.metadata import EntryPoint
from pathlib import Path
from types import SimpleNamespace

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from mcp.server.fastmcp import FastMCP
from tessera_trading import safety, summary
from tessera_trading.safety import LIVE_FLAGS
from tessera_trading.summary_surfaces import SUMMARY_PATH, SUMMARY_TOOL, main

from tessera_control import research_modules, trading_plugins
from tessera_control.api import create_app
from tessera_control.connector_kit import Connector
from tessera_control.research_data_config import write_private
from tessera_control.store import Conflict
from tessera_mcp.client import ControlClient

PACKAGES = Path(__file__).resolve().parents[1] / "packages"
ARCHIVE = "trading.synthetic.archive"
SECRET_CONTENT = "synthetic-licensed-row-content"
MTIME = 1_700_000_000  # 2023-11-14T22:13:20Z


class _Archive(Connector):
    connector_id = ARCHIVE
    connector_version = "1"
    licence_label = "synthetic-vendor-licence"


@pytest.fixture
def trading(monkeypatch):
    """The module registered or not, and the package's own declared entry points."""
    state = {"on": True}
    monkeypatch.setattr(
        research_modules, "module_ids", lambda: ("tessera.trading",) if state["on"] else ()
    )
    project = tomllib.loads((PACKAGES / "tessera-trading/pyproject.toml").read_text())["project"]
    archive = SimpleNamespace(name="archive", value="synthetic", load=lambda: _Archive)

    def entry_points(group):
        if group == trading_plugins.CONNECTORS_GROUP:
            return [archive]
        declared = project["entry-points"].get(group, {})
        return [EntryPoint(name, value, group) for name, value in declared.items()]

    monkeypatch.setattr(trading_plugins, "_entry_points", entry_points)
    return state


def _archive_root(tmp_path) -> Path:
    root = tmp_path / "vendor"
    (root / "daily").mkdir(parents=True)
    for name in ("manifest.json", "AAA.csv"):
        (root / "daily" / name).write_text(SECRET_CONTENT)
    os.utime(root / "daily" / "manifest.json", (MTIME, MTIME))
    return root


def _instance(tmp_path, **settings):
    env = Env(tmp_path)
    settings = {"local_root": str(_archive_root(tmp_path)), **settings}
    config = {"data_root": str(tmp_path / "data"), "connectors": {ARCHIVE: {"settings": settings}}}
    write_private(env.state / "research-data.json", json.dumps(config))
    client = TestClient(create_app(env.state), raise_server_exceptions=False)
    return env, client


def _agent(env, scopes=("data:read",), name="reader"):
    env.agent(list(scopes), name=name)
    return {
        "Authorization": f"Bearer synthetic-{name}-token-" + "x" * 30,
        "X-Agent-Destination": "planner.local",
    }


def _dump(env) -> list[str]:
    connection = sqlite3.connect(env.state / "tessera.sqlite3")
    try:
        return list(connection.iterdump())
    finally:
        connection.close()


def _files(root: Path) -> dict[str, tuple[int, int]]:
    """Every file but SQLite's own side files, which any reader may create or remove."""
    return {
        str(path.relative_to(root)): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in root.rglob("*")
        if path.is_file() and not path.name.endswith(("-wal", "-shm"))
    }


# -- safety rules --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "arguments",
    [
        {"mode": "live"},
        {"mode": " LIVE "},
        {"execute": True},
        {"execute": "true"},
        {"place_orders": 1},
        {"Place-Orders": "yes"},
        [("mode", "live"), ("mode", "paper")],
        [("mode", "nonsense"), ("execute", "true")],
        *({flag: "anything"} for flag in sorted(safety.LIVE_FLAGS)),
    ],
)
def test_every_way_to_ask_for_live_execution_is_refused(arguments):
    with pytest.raises(safety.ExecutionRefused) as refused:
        safety.require_paper(arguments)
    assert isinstance(refused.value, Conflict)
    payload = refused.value.payload()
    assert payload["code"] == "live_execution_refused"
    assert payload["allowed_modes"] == ["paper", "dry_run"]
    assert payload["live_execution"]["status"] == "disabled"


def test_paper_arguments_pass_and_an_unknown_mode_is_refused_without_an_echo():
    safety.require_paper({"mode": "paper", "execute": False, "place_orders": "false"})
    safety.require_paper({"mode": "dry-run", "limit": 5})
    safety.require_paper({"mode": None})
    for value in ("backtest", ""):
        with pytest.raises(safety.ExecutionRefused) as refused:
            safety.require_paper({"mode": value})
        assert refused.value.code == "mode_invalid" and "backtest" not in str(refused.value)


def test_custody_tiers_fail_closed():
    assert safety.custody_tier("synthetic") == "public"
    assert safety.custody_tier("some-vendor-terms") == "licensed"
    assert safety.custody_tier("producer-experimental") == "experimental"
    assert {safety.custody_tier(label) for label in (None, "", "unlabelled", 3)} == {"unknown"}
    for tier in ("licensed", "experimental", "unknown"):
        assert safety.custody_problem(tier, {}) is None
        assert safety.custody_problem(tier, {"data_class": "public"}) == "custody_tier_mismatch"
    assert safety.custody_problem("public", {"data_class": "public"}) is None


# -- route ---------------------------------------------------------------------------------


def test_the_route_reports_paper_only_and_no_path_or_content(tmp_path, trading):
    env, client = _instance(tmp_path)
    answer = client.get(SUMMARY_PATH, headers=_agent(env), params={"mode": "dry_run"})
    assert answer.status_code == 200, answer.text
    body = answer.json()
    summary.TradingSummaryOut.model_validate(body)  # strict: no undeclared field
    assert body["mode"] == "dry_run"
    assert body["live_execution"] == {"status": "disabled", "reason": safety.LIVE_REASON}
    assert body["posture"]["execution"] == "paper_only" and body["posture"]["plan"] == "none"
    assert body["kill_switch"]["state"] == "not_configured"
    [source] = body["vendor_data"]["sources"]
    assert source["custody_tier"] == "licensed" and source["handled_as_licensed"]
    assert source["freshness"]["newest_manifest_at"] == "2023-11-14T22:13:20Z"
    assert source["freshness"]["manifests"] == 1 and source["freshness"]["age_days"] > 0
    assert body["health"] == "ok"  # not_configured items are listed, but are not warnings
    assert {i["code"] for i in body["issues"]} == {"plan_none", "kill_switch_not_configured"}
    assert str(tmp_path) not in answer.text and SECRET_CONTENT not in answer.text


def test_the_route_checks_credentials_then_live_then_the_module(tmp_path, trading):
    env, client = _instance(tmp_path)
    reader, other = _agent(env), _agent(env, ["experiments:read"], "other")
    live = {"mode": "live"}
    assert client.get(SUMMARY_PATH, params=live).status_code in {401, 403}
    assert client.get(SUMMARY_PATH, headers=other, params=live).status_code == 403
    trading["on"] = False
    assert client.get(SUMMARY_PATH, headers=other).status_code == 403
    for params in (live, {"execute": "true"}, {"place_orders": "1"}, {"live": "yes"}):
        refused = client.get(SUMMARY_PATH, headers=reader, params=params)
        assert refused.status_code == 409, refused.text
        assert refused.json()["code"] == "live_execution_refused"
    off = client.get(SUMMARY_PATH, headers=reader)
    assert off.status_code == 409 and off.json()["code"] == "trading_module_disabled"


def test_a_repeated_mode_cannot_hide_a_live_request(tmp_path, trading):
    env, client = _instance(tmp_path)
    for query in ("mode=live&mode=paper", "mode=paper&mode=live"):
        refused = client.get(f"{SUMMARY_PATH}?{query}", headers=_agent(env, name="r" + query[5]))
        assert refused.json()["code"] == "live_execution_refused"


# -- vendor data ---------------------------------------------------------------------------


def test_a_custody_mismatch_is_refused_before_the_archive_is_looked_at(
    tmp_path, trading, monkeypatch
):
    env, client = _instance(tmp_path, data_class="public")
    monkeypatch.setattr(summary, "_manifest_times", lambda root: pytest.fail("archive touched"))
    body = client.get(SUMMARY_PATH, headers=_agent(env)).json()
    [source] = body["vendor_data"]["sources"]
    assert source["problem"] == "custody_tier_mismatch"
    assert source["freshness"]["state"] == "refused" and body["health"] == "attention"


def test_no_vendor_file_is_opened(tmp_path, trading):
    env, client = _instance(tmp_path)
    for path in (tmp_path / "vendor").rglob("*.*"):
        path.unlink()
        os.mkfifo(path)  # opening one would block; a manifest that is not a file is not counted
    body = client.get(SUMMARY_PATH, headers=_agent(env)).json()
    assert body["vendor_data"]["sources"][0]["freshness"]["state"] == "manifest_missing"


def test_archive_states(tmp_path):
    now = summary.datetime.fromtimestamp(MTIME + 86400, summary.UTC)

    def state(root):
        return summary._freshness({"local_root": str(root)}, now)

    root = _archive_root(tmp_path)
    assert state(root).age_days == 1.0
    assert state(tmp_path / "nowhere").state == "missing"
    assert state("relative/root").state == "no_local_archive"
    (tmp_path / "linked").mkdir()
    (tmp_path / "linked" / "daily").symlink_to(root / "daily")
    assert state(tmp_path / "linked").state == "manifest_missing"  # symlinks are not followed


def test_the_package_list_matches_the_repository():
    names = {path.name for path in PACKAGES.glob("tessera-trading*") if path.is_dir()}
    assert set(summary.trading_distributions()) == names


def test_packages_report_versions_or_say_there_is_none(monkeypatch):
    def version(name):
        if name == "tessera-trading":
            return "9.9"
        raise summary.importlib.metadata.PackageNotFoundError(name)

    monkeypatch.setattr(summary.importlib.metadata, "version", version)
    monkeypatch.setattr(
        summary.importlib.util,
        "find_spec",
        lambda name: object() if name == "tessera_trading_book" else None,
    )
    found = {
        p.name: (p.state, p.version)
        for p in summary.package_states(summary.trading_distributions())
    }
    assert found["tessera-trading"] == ("installed", "9.9")
    assert found["tessera-trading-book"] == ("source_only", None)
    assert found["tessera-trading-stress"] == ("not_installed", None)


# -- kill switch ---------------------------------------------------------------------------


def test_the_kill_switch_is_judged_by_the_paper_boundary(tmp_path):
    config, switch = tmp_path / "operator.json", tmp_path / "control" / "STOP"

    def state():
        return summary.kill_switch(config).state

    assert summary.kill_switch().state == "not_configured"
    assert state() == "unknown"  # no such config
    config.write_text(json.dumps({"capital_cap": 1000, "kill_switch_file": str(switch)}))
    assert state() == "engaged"  # its directory is missing: that could hide a thrown switch
    switch.parent.mkdir()
    assert state() == "disengaged"
    switch.touch()
    assert state() == "engaged"
    assert str(tmp_path) not in summary.kill_switch(config).model_dump_json()


# -- MCP -----------------------------------------------------------------------------------


class _Through(ControlClient):
    """A control client that sends each request through the TestClient."""

    def __init__(self, http, headers):
        super().__init__(SimpleNamespace(project_id="p", default_project_id="p"))
        self.http, self.headers, self.sent = http, headers, []

    async def _request(self, method, path, *, body=None, key=None, **_kwargs):
        self.sent.append((method, path))
        return self.http.request(method, path, headers=self.headers, json=body).json()


def _server(client, actions=frozenset({"data:read"})):
    server = FastMCP("summary")
    return server, trading_plugins.register_trading_mcp_tools(server, client, actions)


def test_the_tool_is_declared_read_only_and_dispatches_to_the_route(tmp_path, trading):
    env, http = _instance(tmp_path)
    client = _Through(http, _agent(env))
    server, names = _server(client)
    assert SUMMARY_TOOL in names
    declared = trading_plugins.plugin_mcp_declarations(server)[SUMMARY_TOOL]
    assert (declared.method, declared.path, declared.permission) == ("GET", SUMMARY_PATH, "read")
    [tool] = [t for t in asyncio.run(server.list_tools()) if t.name == SUMMARY_TOOL]
    assert tool.annotations.readOnlyHint and not tool.annotations.destructiveHint
    assert set(tool.inputSchema["properties"]) == {"mode", *LIVE_FLAGS}
    _content, body = asyncio.run(server.call_tool(SUMMARY_TOOL, {}))
    assert summary.TradingSummaryOut.model_validate(body).mode == "paper"
    assert client.sent == [("GET", SUMMARY_PATH + "?mode=paper")]


@pytest.mark.parametrize("arguments", [{"mode": "live"}, {"execute": True}, {"place_orders": True}])
def test_the_tool_refuses_live_execution_without_a_request(arguments, trading):
    client = _Through(None, {})
    server, _names = _server(client)
    result = asyncio.run(server.call_tool(SUMMARY_TOOL, arguments))
    assert result.isError and result.structuredContent["code"] == "live_execution_refused"
    assert json.loads(result.content[0].text) == result.structuredContent
    assert client.sent == []


def test_the_tool_needs_its_scope_and_the_module(trading):
    assert _server(object(), frozenset({"data:propose"}))[1] == []
    trading["on"] = False
    assert _server(object())[1] == []


# -- CLI -----------------------------------------------------------------------------------


def test_core_mounts_the_command(trading):
    from tessera_control import cli

    parsed = cli.parser().parse_args(["trading", "summary", "--json"])
    assert parsed.command == "trading" and callable(parsed.handler)


def test_the_command_prints_text_or_json(tmp_path, trading, capsys):
    env, _client = _instance(tmp_path)
    argv = ["summary", "--state-dir", str(env.state)]
    assert main([*argv, "--json", "--mode", "dry_run"]) == 0
    body = json.loads(capsys.readouterr().out)
    assert summary.TradingSummaryOut.model_validate(body).mode == "dry_run"
    assert main(argv) == 0
    text = capsys.readouterr().out
    assert "live execution: disabled" in text and "kill switch: not_configured" in text
    assert f"{ARCHIVE}: licensed, ok" in text and str(tmp_path) not in text


def test_the_command_refuses_live_execution_and_a_disabled_module(tmp_path, trading, capsys):
    argv = ["summary", "--state-dir", str(tmp_path / "none")]
    for extra in (["--mode", "live"], ["--execute"], ["--place-orders"]):
        assert main([*argv, *extra]) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert json.loads(captured.err)["code"] == "live_execution_refused"
    trading["on"] = False
    assert main(argv) == 2
    assert capsys.readouterr().err.startswith("trading_module_disabled:")
    assert not (tmp_path / "none").exists()


# -- no writes -----------------------------------------------------------------------------


def test_no_surface_writes_anything(tmp_path, trading, capsys):
    env, http = _instance(tmp_path)
    headers = _agent(env)
    server, _names = _server(_Through(http, headers))
    rows, files = _dump(env), _files(tmp_path)
    assert http.get(SUMMARY_PATH, headers=headers).status_code == 200
    assert http.get(SUMMARY_PATH, headers=headers, params={"mode": "live"}).status_code == 409
    asyncio.run(server.call_tool(SUMMARY_TOOL, {}))
    assert main(["summary", "--state-dir", str(env.state)]) == 0
    assert _dump(env) == rows
    assert _files(tmp_path) == files


def test_an_unreadable_package_list_is_an_issue_and_stops_nothing(tmp_path, monkeypatch):
    catalog = tmp_path / "distributions.json"
    monkeypatch.setattr(summary, "CATALOG", catalog)
    assert summary.trading_distributions() is None  # missing
    for text in ("{", "[]", '{"distributions": [{}]}', '{"distributions": [{"name": 1}]}'):
        catalog.write_text(text)
        assert summary.trading_distributions() is None, text
    data = SimpleNamespace(connectors={})
    store = SimpleNamespace(database_path=tmp_path / "none", data_config=lambda: data)
    found = summary.trading_summary(store)
    assert found.packages == [] and found.health == "attention"
    assert "package_catalog_unreadable" in {issue.code for issue in found.issues}
