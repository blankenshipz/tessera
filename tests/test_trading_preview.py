"""The dry-run workflow preview: route, tool and command. Everything is synthetic."""

from __future__ import annotations

import asyncio
import json
import sys

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, ValidationError
from tessera_trading import preview as previews
from tessera_trading import preview_surfaces as surfaces
from tessera_trading.preview import SCENARIOS, PreviewOut, preview
from tessera_trading.preview_surfaces import PREVIEW_PATH, PREVIEW_TOOL, main
from tessera_trading.safety import LIVE_FLAGS
from test_trading_summary import _agent, _dump, _files, _instance, _Through, trading

from tessera_control import trading_plugins

__all__ = ["trading"]  # the shared fixture

LIVE = [{"mode": "live"}, {"execute": "true"}, {"place_orders": "1"}, {"live": "yes"}]
SECRET = "/etc/caller-value"


def _report(name):
    found = preview(name, 100, 0)
    return found.report, {item.symbol: item for item in found.items}


def _checks(report):
    return {item.check: item.status for item in report.readiness.checks}


def test_every_schema_is_strict():
    models = [
        m
        for m in vars(previews).values()
        if isinstance(m, type) and issubclass(m, BaseModel) and m.__module__ == previews.__name__
    ]
    assert len(models) >= 8
    for model in models:
        assert model.model_config["extra"] == "forbid", model.__name__


# -- what the scenarios say ----------------------------------------------------------------


@pytest.mark.parametrize("name", SCENARIOS)
def test_each_scenario_adds_up_and_is_never_ready(name):
    report, items = _report(name)
    risk, cost = report.risk, report.turnover_cost
    held = [item.target_weight for item in items.values() if item.target_weight > 0]
    assert len(items) == previews.NAMES and len(held) == risk.names_held
    assert sum(held) == pytest.approx(risk.gross) and risk.gross + risk.cash == pytest.approx(1)
    assert max(held) == risk.largest_position
    traded = sum(abs(item.trade) for item in items.values()) / 2
    assert cost.turnover_convention == "half_sum"
    assert cost.last_turnover == pytest.approx(traded)
    # Half-sum turnover counts one side, and each side pays.
    assert cost.last_cost == pytest.approx(2 * traded * cost.cost_bps_per_side / 10_000)
    assert cost.max_participation <= 0.05 + 1e-9
    assert report.readiness.ready is False and report.orders_placed == 0
    checks = _checks(report)
    assert checks["plan_chain"] == "pass"
    for never in ("evaluation_record", "gate_card_calibration", "locked_plan"):
        assert checks[never] == "not_run"
    assert checks["season_registration"] == "not_run"


def test_the_scenarios_differ_as_their_names_say():
    baseline, _ = _report("baseline")
    assert baseline.fallback is None
    assert {_checks(baseline)[c] for c in ("limits", "operating_envelope", "risk_guard")} == {
        "pass"
    }
    tight, _ = _report("tight_limits")
    assert "bound" in {item.status for item in tight.constraints}
    assert tight.turnover_cost.last_turnover <= 0.05 + 1e-9
    costly, _ = _report("high_cost")
    assert costly.turnover_cost.total_cost == pytest.approx(5 * baseline.turnover_cost.total_cost)
    stale, _ = _report("stale_inputs")
    assert stale.fallback == "hold" and stale.turnover_cost.last_turnover == 0
    assert _checks(stale)["operating_envelope"] == "fail"
    shock, items = _report("price_shock")
    assert shock.risk.guard_interventions and _checks(shock)["risk_guard"] == "fail"
    assert items[previews.SHOCKED].target_weight <= 0.01 + 1e-9


def test_a_scenario_gives_the_same_answer_when_it_is_run_again():
    assert previews._compute("baseline") == previews.STUDIES["baseline"]()


# -- optional packages ---------------------------------------------------------------------


def _uninstall(monkeypatch, package):
    for name in [name for name in sys.modules if name.partition(".")[0] == package]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, package, None)


def test_without_the_book_package_there_is_no_preview(monkeypatch):
    monkeypatch.setitem(previews.STUDIES, "baseline", lambda: previews._compute("baseline"))
    _uninstall(monkeypatch, "tessera_trading_book")
    found = preview("baseline", 10, 0)
    assert (found.state, found.missing_package) == ("not_installed", "tessera-trading-book")
    assert found.report is None and found.items == [] and found.page.total == 0


@pytest.mark.parametrize(
    ("package", "check"),
    [
        ("tessera_trading_evaluation", "evaluation_record"),
        ("tessera_trading_replay", "gate_card_calibration"),
    ],
)
def test_a_missing_readiness_package_is_a_check_not_an_error(package, check, monkeypatch):
    _uninstall(monkeypatch, package)
    report, _items = previews._compute("baseline")
    assert _checks(report)[check] == "not_installed"


# -- route ---------------------------------------------------------------------------------


def test_the_route_serves_the_strict_schema_and_pages(tmp_path, trading):
    env, client = _instance(tmp_path)
    headers = _agent(env)
    answer = client.get(PREVIEW_PATH, headers=headers)
    assert answer.status_code == 200, answer.text
    body = answer.json()
    PreviewOut.model_validate(body)
    with pytest.raises(ValidationError):
        PreviewOut.model_validate({**body, "extra": 1})
    assert (body["state"], body["mode"], body["evidence"]) == ("ok", "dry_run", "synthetic")
    assert body["live_execution"]["status"] == "disabled"
    assert body["scenarios"] == list(SCENARIOS) and body["report"]["scenario"] == "baseline"
    assert str(tmp_path) not in answer.text

    # paper is accepted, and honestly answered as a dry run
    assert client.get(PREVIEW_PATH, headers=headers, params={"mode": "paper"}).json() == body
    page = client.get(PREVIEW_PATH, headers=headers, params={"limit": 3, "offset": 2}).json()
    assert page["items"] == body["items"][2:5]
    assert page["page"] == {"total": previews.NAMES, "limit": 3, "offset": 2, "next_offset": 5}
    for bad in ({"limit": 0}, {"limit": 101}, {"offset": -1}):
        assert client.get(PREVIEW_PATH, headers=headers, params=bad).status_code == 422


def test_the_route_refuses_in_order(tmp_path, trading, monkeypatch):
    calls = []
    for name in SCENARIOS:
        monkeypatch.setitem(previews.STUDIES, name, lambda: calls.append(1))
    env, client = _instance(tmp_path)
    reader, other = _agent(env), _agent(env, ["experiments:read"], "other")
    assert client.get(PREVIEW_PATH, params={"mode": "live"}).status_code in {401, 403}
    assert client.get(PREVIEW_PATH, headers=other, params={"mode": "live"}).status_code == 403
    unknown = client.get(PREVIEW_PATH, headers=reader, params={"scenario": SECRET})
    assert unknown.status_code == 409 and unknown.json()["code"] == "scenario_unknown"
    assert SECRET not in unknown.text
    trading["on"] = False
    for params in LIVE:
        refused = client.get(PREVIEW_PATH, headers=reader, params=params)
        assert refused.status_code == 409 and refused.json()["code"] == "live_execution_refused"
    wrong = client.get(PREVIEW_PATH, headers=reader, params={"mode": SECRET})
    assert wrong.json()["code"] == "mode_invalid" and SECRET not in wrong.text
    off = client.get(PREVIEW_PATH, headers=reader)
    assert off.status_code == 409 and off.json()["code"] == "trading_module_disabled"
    for method in ("post", "put", "patch", "delete"):
        assert getattr(client, method)(PREVIEW_PATH, headers=reader).status_code == 405
    assert calls == []


# -- MCP -----------------------------------------------------------------------------------


def _server(client, actions=frozenset({"data:read"})):
    server = FastMCP("preview")
    return server, trading_plugins.register_trading_mcp_tools(server, client, actions)


def test_the_tool_is_declared_read_only_and_dispatches_to_the_route(tmp_path, trading):
    env, http = _instance(tmp_path)
    client = _Through(http, _agent(env))
    server, names = _server(client)
    assert PREVIEW_TOOL in names
    declared = trading_plugins.plugin_mcp_declarations(server)[PREVIEW_TOOL]
    assert (declared.method, declared.path, declared.permission) == ("GET", PREVIEW_PATH, "read")
    tool = {tool.name: tool for tool in asyncio.run(server.list_tools())}[PREVIEW_TOOL]
    hints = tool.annotations
    assert (hints.readOnlyHint, hints.destructiveHint, hints.openWorldHint) == (True, False, False)
    given = tool.inputSchema["properties"]
    assert set(given) == {"scenario", "mode", "limit", "offset", *LIVE_FLAGS}
    assert given["scenario"]["enum"] == list(SCENARIOS)
    arguments = {"scenario": "stale_inputs", "limit": 5, "offset": 2}
    _content, body = asyncio.run(server.call_tool(PREVIEW_TOOL, arguments))
    query = "?scenario=stale_inputs&mode=dry_run&limit=5&offset=2"
    assert client.sent == [("GET", PREVIEW_PATH + query)]
    assert PreviewOut.model_validate(body).report.fallback == "hold"


def test_the_tool_refuses_without_a_request(trading):
    client = _Through(None, {})
    server, _names = _server(client)
    for arguments, code in (
        ({"mode": "live"}, "live_execution_refused"),
        ({"execute": True}, "live_execution_refused"),
        ({"place_orders": True, "scenario": SECRET}, "live_execution_refused"),
        ({"mode": SECRET}, "mode_invalid"),
        ({"scenario": SECRET}, "scenario_unknown"),
    ):
        result = asyncio.run(server.call_tool(PREVIEW_TOOL, arguments))
        assert result.isError and result.structuredContent["code"] == code
        assert SECRET not in result.content[0].text
    for arguments in ({"limit": 0}, {"limit": 101}, {"offset": -1}):
        with pytest.raises(ToolError):
            asyncio.run(server.call_tool(PREVIEW_TOOL, arguments))
    assert client.sent == []


def test_the_tool_needs_the_scope_and_the_module(trading):
    assert _server(object(), frozenset({"data:propose"}))[1] == []
    trading["on"] = False
    assert _server(object())[1] == []


# -- CLI -----------------------------------------------------------------------------------


def test_core_mounts_the_command(trading):
    from tessera_control import cli

    parsed = cli.parser().parse_args(["trading", "preview", "high_cost", "--json"])
    assert parsed.handler is surfaces.run and parsed.scenario == "high_cost"


def test_the_command_prints_text_or_json(tmp_path, trading, capsys):
    env, _client = _instance(tmp_path)
    argv = ["preview", "price_shock", "--state-dir", str(env.state), "--limit", "2"]
    assert main([*argv, "--json"]) == 0
    body = PreviewOut.model_validate_json(capsys.readouterr().out)
    assert body.report.scenario == "price_shock" and len(body.items) == 2
    assert main(argv) == 0
    text = capsys.readouterr().out
    assert text.startswith("tessera-trading-book: ok (mode: dry_run, evidence: synthetic)\n")
    assert "live execution: disabled" in text and "more: --offset 2" in text


def test_the_command_refuses(tmp_path, trading, capsys):
    argv = ["preview", "--state-dir", str(tmp_path / "none")]
    for extra, code in (
        (["--mode", "live"], "live_execution_refused"),
        (["--execute"], "live_execution_refused"),
        (["--place-orders"], "live_execution_refused"),
        (["--mode", SECRET], "mode_invalid"),
        ([SECRET], "scenario_unknown"),
    ):
        assert main([*argv, *extra]) == 2
        captured = capsys.readouterr()
        assert captured.out == "" and SECRET not in captured.err
        assert json.loads(captured.err)["code"] == code
    trading["on"] = False
    assert main(argv) == 2
    assert capsys.readouterr().err.startswith("trading_module_disabled:")
    assert not (tmp_path / "none").exists()


# -- no writes -----------------------------------------------------------------------------


def test_no_surface_writes_anything(tmp_path, trading, monkeypatch, capsys):
    env, http = _instance(tmp_path)
    headers = _agent(env)
    server, _names = _server(_Through(http, headers))
    # Computed here, not read back from an earlier test.
    monkeypatch.setitem(previews.STUDIES, "baseline", lambda: previews._compute("baseline"))
    rows, files = _dump(env), _files(tmp_path)
    assert http.get(PREVIEW_PATH, headers=headers).json()["state"] == "ok"
    asyncio.run(server.call_tool(PREVIEW_TOOL, {}))
    assert main(["preview", "--state-dir", str(env.state)]) == 0
    assert _dump(env) == rows
    assert _files(tmp_path) == files
