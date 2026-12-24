"""The read-only research views: diagnostics, stress, parity, shift benchmark and tournament.

Everything is synthetic. Each fixed study runs once in this process and is then kept, as it is on
the server. The entry points are the ones the package declares, through ``trading``.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys

import pytest
from fastapi.testclient import TestClient
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, ValidationError
from tessera_trading import inspection as views
from tessera_trading import inspection_surfaces as surfaces
from tessera_trading.inspection_surfaces import VIEWS, main
from tessera_trading.safety import LIVE_FLAGS
from test_trading_summary import _agent, _dump, _files, _instance, _Through, trading
from test_trading_tournament_commitments import Season

from tessera_control import trading_plugins
from tessera_control.api import create_app
from tessera_control.store import Conflict

__all__ = ["trading"]  # the shared fixture

STUDIES = [view for view in VIEWS if "/tournament/" not in view.path]
SEASONS, RANKINGS = (view for view in VIEWS if "/tournament/" in view.path)
BY_ACTION = {view.action: view for view in VIEWS}
LIVE = [{"mode": "live"}, {"execute": "true"}, {"place_orders": "1"}, {"live": "yes"}]


def _path(view, season_id="s1"):
    return view.path.format(season_id=season_id)


def _stub(monkeypatch):
    """Replace each study with its schema's own empty, not-installed answer: no computation."""
    calls = []

    def absent():
        calls.append(1)
        raise ModuleNotFoundError(name="tessera_trading_panel")

    for name in [name for name in vars(views) if name.endswith("_study")]:
        monkeypatch.setattr(views, name, absent)
    return calls


@pytest.fixture
def season(tmp_path):
    """Two contestants over three days: A ranks the names right and B exactly wrong."""
    found = Season(tmp_path / "data")
    b = found.contestant("B", {"model": "other"})
    from tessera_trading_tournament.daily_scores import score_day

    for day in found.days[:2]:
        found.commit(found.a, day)
        found.commit(b, day, sign=-1)
        found.outcome(day)
        score_day(found.ledger, day)
    found.contestant("C", {"model": "never entered"})
    found.ledger.close()
    return found


# -- schemas -------------------------------------------------------------------------------


def _models(kind=BaseModel):
    found = [m for m in vars(views).values() if isinstance(m, type) and issubclass(m, kind)]
    return [m for m in found if m.__module__ == views.__name__]


def test_every_schema_is_strict():
    assert len(_models()) > 20
    for model in _models():
        assert model.model_config["extra"] == "forbid", model.__name__


def test_each_study_is_served_as_its_strict_schema(tmp_path, trading):
    env, client = _instance(tmp_path)
    headers = _agent(env)
    for view in STUDIES:
        answer = client.get(view.path, headers=headers, params={"mode": "dry_run"})
        assert answer.status_code == 200, (view.action, answer.text)
        body = answer.json()
        view.model.model_validate(body)
        with pytest.raises(ValidationError):
            view.model.model_validate({**body, "extra": 1})
        assert (body["state"], body["mode"], body["evidence"]) == ("ok", "dry_run", "synthetic")
        assert body["live_execution"]["status"] == "disabled"
        assert body["report"] is not None
        assert len(body["items"]) == body["page"]["total"] > 0
        assert client.get(view.path, headers=headers, params={"mode": "dry_run"}).json() == body
        assert str(tmp_path) not in answer.text


# -- what the studies say ------------------------------------------------------------------


def _items(action, key):
    view = BY_ACTION[action].build(None, None, "paper", 100, 0)
    return view.report, {getattr(item, key): item for item in view.items}


def test_the_diagnostics_share_one_pre_registration():
    prereg, _ = _items("diagnostics-prereg", "seed")
    timing, leads = _items("timing-ic", "lead")
    persistence, objectives = _items("persistence", "objective")
    assert prereg.digest == timing.prereg_digest == persistence.prereg_digest
    assert list(leads) == prereg.ic_leads
    assert all(row.floor.rankings == len(views.FLOOR_SEEDS) for row in leads.values())
    assert leads[1].mean > leads[1].floor.q95  # the panel plants a signal
    assert "plain" in objectives and persistence.verdict == "not_run"


def test_the_stress_view_shows_every_fault_caught():
    report, runs = _items("stress", "name")
    assert report.failed == 0 and report.gate_verdict is False
    for name in ("stale_data", "missing_prices", "runaway_trading"):
        assert runs[name].outcome == "passed"
        assert runs[name].guard_fired and runs[name].kill_switch_fired
        assert runs[name].sessions_to_fire >= 1 and runs[name].net_return is None
    assert runs["resampled_0"].label == "resampled" and runs["resampled_0"].turnover > 0


def test_the_parity_view_tells_the_two_models_apart_without_a_verdict():
    report, models = _items("parity", "model")
    assert models["reference"].train_serve_equal and models["reference"].max_abs_difference == 0
    assert not models["failing"].train_serve_equal and models["failing"].max_abs_difference > 0
    assert all(row.pairs_compared > 0 and row.rerun_equal for row in models.values())
    assert report.verdict == "not_run"


def test_the_shift_benchmark_view_cuts_nobody():
    report, rows = _items("shiftbench", "contestant")
    assert (report.verdict, report.case) == ("not_run", "no_shift")
    assert rows["A"].cost_of_adapting == 0 and {"B", "D-sim", "D-rec"} <= set(rows)


def test_the_evaluation_view_is_a_full_record_without_a_verdict():
    report, rows = _items("evaluation", "position")
    assert [rows[n].view for n in (1, 2, 3)] == [
        "value_weighted_top500_net_10bps",
        "equal_weighted",
        "without_least_liquid_third",
    ]
    assert report.verdict == "not_run" and report.sections_absent == []
    assert report.point_in_time_checked and report.dates_below_top_names == report.sessions
    assert report.controls.controls_complete and len(report.controls.applied) == 6
    assert report.cohorts.mean_ic > 0  # the panel plants a signal
    skill = {(pair.a, pair.b): pair for pair in report.relative_skill}
    assert skill["signal", "zero"].relative_skill > 0 > skill["noise", "signal"].relative_skill
    assert all(row.mean_net_return < row.mean_gross_return for row in rows.values())


@pytest.mark.parametrize("name", ["_prereg_study", "_stress_study", "_evaluation_study"])
def test_a_study_gives_the_same_answer_when_it_is_run_again(name):
    study = getattr(views, name)
    assert study.__wrapped__() == study()


def test_a_study_runs_once_and_a_failure_is_not_kept():
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise ValueError
        return None, ()

    kept = views._once(flaky)
    with pytest.raises(ValueError):
        kept()
    assert kept() == kept() == (None, ()) and len(calls) == 2


# -- optional packages ---------------------------------------------------------------------


def _uninstall(monkeypatch, package):
    for name in [name for name in sys.modules if name.partition(".")[0] == package]:
        monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, package, None)


@pytest.mark.parametrize(
    ("action", "study", "package"),
    [
        ("diagnostics-prereg", "_prereg_study", "tessera_trading_diagnostics"),
        ("timing-ic", "_timing_study", "tessera_trading_book"),  # needed by the package
        ("persistence", "_persistence_study", "tessera_trading_diagnostics"),
        ("stress", "_stress_study", "tessera_trading_stress"),
        ("parity", "_parity_study", "tessera_trading_parity"),
        ("shiftbench", "_shiftbench_study", "tessera_trading_shiftbench"),
        ("evaluation", "_evaluation_study", "tessera_trading_evaluation"),
        ("tournament-seasons", None, "tessera_trading_tournament"),
        ("tournament-rankings", None, "tessera_trading_tournament"),
    ],
)
def test_a_missing_package_is_reported(action, study, package, monkeypatch):
    if study is not None:
        monkeypatch.setattr(views, study, getattr(views, study).__wrapped__)
    _uninstall(monkeypatch, package)
    found = BY_ACTION[action].build(None, "s1", "paper", 10, 0)
    assert isinstance(found, BY_ACTION[action].model)
    assert found.state == "not_installed"
    assert found.missing_package == package.replace("_", "-")
    assert found.items == [] and found.page.total == 0


def test_any_other_failed_import_is_not_called_not_installed(monkeypatch):
    def broken():
        raise ModuleNotFoundError(name="numpy")

    monkeypatch.setattr(views, "_stress_study", broken)
    with pytest.raises(ModuleNotFoundError):
        views.stress_view("paper", 10, 0)


# -- pages ---------------------------------------------------------------------------------


def test_pages_cover_the_list_once():
    rows, seen, offset = list(range(7)), [], 0
    while offset is not None:
        items, page = views._page(rows, 3, offset)
        seen += items
        assert page.total == 7
        offset = page.next_offset
    assert seen == rows
    assert views._page(rows, 3, 99)[0] == [] and views._page(rows, 7, 0)[1].next_offset is None
    for limit, offset in ((0, 0), (views.MAX_LIMIT + 1, 0), (1, -1)):
        with pytest.raises(Conflict, match="page_invalid"):
            views._page(rows, limit, offset)


def test_the_route_pages_and_bounds_the_limit(tmp_path, trading):
    env, client = _instance(tmp_path)
    headers, path = _agent(env), BY_ACTION["stress"].path
    whole = client.get(path, headers=headers).json()["items"]
    page = client.get(path, headers=headers, params={"limit": 2, "offset": 1}).json()
    assert page["items"] == whole[1:3]
    assert page["page"] == {"total": len(whole), "limit": 2, "offset": 1, "next_offset": 3}
    for bad in ({"limit": 0}, {"limit": views.MAX_LIMIT + 1}, {"offset": -1}, {"limit": "x"}):
        refused = client.get(path, headers=headers, params=bad)
        assert refused.status_code == 422 and refused.json()["code"] == "invalid_request"


# -- refusals ------------------------------------------------------------------------------


def test_credentials_then_live_then_the_module(tmp_path, trading, monkeypatch):
    calls = _stub(monkeypatch)
    env, client = _instance(tmp_path)
    reader, other = _agent(env), _agent(env, ["experiments:read"], "other")
    for path in map(_path, VIEWS):
        trading["on"] = True
        assert client.get(path, params={"mode": "live"}).status_code in {401, 403}
        assert client.get(path, headers=other, params={"mode": "live"}).status_code == 403
        trading["on"] = False
        assert client.get(path, headers=other).status_code == 403
        for params in LIVE:
            refused = client.get(path, headers=reader, params=params)
            assert refused.status_code == 409, (path, refused.text)
            assert refused.json()["code"] == "live_execution_refused"
        unknown = client.get(path, headers=reader, params={"mode": "backtest"})
        assert unknown.json()["code"] == "mode_invalid"
        off = client.get(path, headers=reader)
        assert off.status_code == 409 and off.json()["code"] == "trading_module_disabled"
    assert calls == []


def test_only_get_is_served(tmp_path, trading):
    env, client = _instance(tmp_path)
    headers = _agent(env)
    for path in map(_path, VIEWS):
        for method in ("post", "put", "patch", "delete"):
            assert getattr(client, method)(path, headers=headers).status_code == 405


# -- tournament ----------------------------------------------------------------------------


def test_the_rankings_of_a_season(tmp_path, trading, season):
    env, client = _instance(tmp_path)
    headers = _agent(env)
    listed = client.get(SEASONS.path, headers=headers).json()
    views.SeasonsViewOut.model_validate(listed)
    [row] = listed["items"]
    assert (row["season_id"], row["state"], row["started"]) == ("s1", "ok", True)
    assert (row["contestants"], row["scored_days"], row["void_days"]) == (3, 2, 0)

    answer = client.get(_path(RANKINGS), headers=headers)
    body = answer.json()
    views.RankingsViewOut.model_validate(body)
    assert body["state"] == "ok" and body["evidence"] == "live_paper_descriptive"
    assert body["report"]["chain_verified"] is True and body["report"]["scorers"] == ["rank_ic"]
    found = [(r["rank"], r["label"], r["mean_score"], r["scored_days"]) for r in body["items"]]
    assert found == [
        (1, "A", pytest.approx(1.0), 2),
        (2, "B", pytest.approx(-1.0), 2),
        (None, "C", None, 0),
    ]
    assert str(tmp_path) not in answer.text
    page = client.get(_path(RANKINGS), headers=headers, params={"limit": 1, "offset": 1}).json()
    assert page["items"] == body["items"][1:2] and page["page"]["next_offset"] == 2


def test_reading_a_season_changes_no_byte_and_needs_no_write_access(tmp_path, trading, season):
    env, client = _instance(tmp_path)
    headers, ledger = _agent(env), season.ledger.path
    before = ledger.read_bytes()
    ledger.chmod(0o400)
    ledger.parent.chmod(0o500)
    try:
        for path in (SEASONS.path, _path(RANKINGS)):
            assert client.get(path, headers=headers).json()["state"] == "ok"
        assert [p.name for p in ledger.parent.iterdir()] == ["ledger.sqlite"]
    finally:
        ledger.parent.chmod(0o700)
    assert ledger.read_bytes() == before


def test_the_ledger_connection_refuses_a_write(tmp_path, season):
    import sqlite3

    def write(ledger):
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            ledger._connection.execute("DROP TABLE seasons")
        return "tried"

    assert views._read_ledger(tmp_path / "data", "s1", write) == "tried"


def test_a_season_that_cannot_be_read_is_reported(tmp_path, trading, season):
    env, client = _instance(tmp_path)
    headers, root = _agent(env), tmp_path / "data" / "tournament"
    for name, content in (("garbled", b"not a database" * 100), ("vacant", b"")):
        (root / name).mkdir()
        (root / name / "ledger.sqlite").write_bytes(content)
    (root / "nothing").mkdir()
    shutil.copytree(root / "s1", tmp_path / "elsewhere")
    (root / "linked").symlink_to(tmp_path / "elsewhere")
    (root / "linkedfile").mkdir()
    (root / "linkedfile" / "ledger.sqlite").symlink_to(tmp_path / "elsewhere" / "ledger.sqlite")
    listed = client.get(SEASONS.path, headers=headers).json()
    assert {r["season_id"]: r["problem"] for r in listed["items"]} == {
        "garbled": "ledger_unreadable",
        "linkedfile": "season_not_found",
        "nothing": "season_not_found",
        "s1": None,
        "vacant": "ledger_version_unsupported",
    }

    def state(season_id):
        body = client.get(_path(RANKINGS, season_id), headers=headers).json()
        views.RankingsViewOut.model_validate(body)
        return body["state"], body["problem"]

    assert state("garbled") == ("refused", "ledger_unreadable")
    assert state("linked") == state("linkedfile") == state("absent") == ("season_not_found", None)


def test_a_tampered_chain_gives_no_ranking(tmp_path, trading, season):
    import sqlite3

    with sqlite3.connect(season.ledger.path) as db:
        db.execute("DROP TRIGGER daily_scores_no_update")
        db.execute(
            "UPDATE daily_scores SET payload_json = replace(payload_json, '\"value\":', "
            "'\"value\": ')"
        )
    db.close()
    env, client = _instance(tmp_path)
    body = client.get(_path(RANKINGS), headers=_agent(env)).json()
    assert (body["state"], body["problem"]) == ("refused", "ledger_tampered")
    assert body["report"] is None and body["items"] == []


def test_a_season_id_is_never_a_path(tmp_path, trading, season):
    env, client = _instance(tmp_path)
    headers = _agent(env)
    for bad in ("..", "%2e%2e", "S1", "a%2Fb", "..%2F..%2Fetc", "s1%0A", "a" * 65, "%2Fetc"):
        answer = client.get(f"{SEASONS.path}/{bad}", headers=headers)
        assert answer.status_code in {404, 422}, bad


def test_an_instance_without_data_config_or_seasons(tmp_path, trading):
    env, client = _instance(tmp_path)
    headers = _agent(env)
    empty = client.get(SEASONS.path, headers=headers).json()
    assert empty["state"] == "ok" and empty["items"] == []
    (env.state / "research-data.json").unlink()
    fresh = TestClient(create_app(env.state), raise_server_exceptions=False)
    for path in (SEASONS.path, _path(RANKINGS)):
        assert fresh.get(path, headers=headers).json()["state"] == "not_configured"
    assert not (tmp_path / "data" / "tournament").exists()


def test_the_season_list_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(views, "MAX_SEASONS", 2)
    for name in "abc":
        (tmp_path / "tournament" / name).mkdir(parents=True)
    names, truncated = views._season_ids(tmp_path)
    assert len(names) == 2 and truncated


# -- MCP -----------------------------------------------------------------------------------


def _server(client, actions=frozenset({"data:read"})):
    server = FastMCP("inspection")
    return server, trading_plugins.register_trading_mcp_tools(server, client, actions)


def test_each_tool_is_declared_read_only_and_dispatches_to_its_route(
    tmp_path, trading, monkeypatch
):
    _stub(monkeypatch)
    env, http = _instance(tmp_path)
    client = _Through(http, _agent(env))
    server, names = _server(client)
    declared = trading_plugins.plugin_mcp_declarations(server)
    tools = {tool.name: tool for tool in asyncio.run(server.list_tools())}
    for view in VIEWS:
        assert view.tool in names
        found = declared[view.tool]
        assert (found.method, found.path, found.permission) == ("GET", view.path, "read")
        tool = tools[view.tool]
        assert tool.annotations.readOnlyHint and not tool.annotations.destructiveHint
        given = {"mode", "limit", "offset", *LIVE_FLAGS}
        given |= {"season_id"} if view.season else set()
        assert set(tool.inputSchema["properties"]) == given  # and no path
        assert tool.inputSchema["properties"]["limit"]["maximum"] == views.MAX_LIMIT
        arguments = {"limit": 5, "offset": 2, **({"season_id": "s1"} if view.season else {})}
        client.sent.clear()
        _content, body = asyncio.run(server.call_tool(view.tool, arguments))
        assert client.sent == [("GET", _path(view) + "?mode=paper&limit=5&offset=2")]
        view.model.model_validate(body)


@pytest.mark.parametrize("view", VIEWS, ids=lambda view: view.action)
def test_a_tool_refuses_live_execution_and_bad_arguments_without_a_request(view, trading):
    client = _Through(None, {})
    server, _names = _server(client)
    season = {"season_id": "s1"} if view.season else {}
    for live in ({"mode": "live"}, {"execute": True}, {"place_orders": True}):
        result = asyncio.run(server.call_tool(view.tool, {**season, **live}))
        assert result.isError and result.structuredContent["code"] == "live_execution_refused"
        assert json.loads(result.content[0].text) == result.structuredContent
    bad = [{"limit": 0}, {"limit": views.MAX_LIMIT + 1}, {"offset": -1}]
    bad += [{"season_id": "../x"}, {"season_id": "s1\n"}] if view.season else []
    for arguments in bad:
        with pytest.raises(ToolError):
            asyncio.run(server.call_tool(view.tool, {**season, **arguments}))
    assert client.sent == []


def test_the_tools_need_the_scope_and_the_module(trading):
    assert _server(object(), frozenset({"data:propose"}))[1] == []
    trading["on"] = False
    assert _server(object())[1] == []


# -- CLI -----------------------------------------------------------------------------------


def test_core_mounts_the_command_beside_the_packages_own(trading):
    import argparse

    from tessera_control import cli

    parsed = cli.parser().parse_args(["trading", "inspect", "stress", "--json"])
    assert parsed.handler is surfaces.run and parsed.view is BY_ACTION["stress"]
    names = argparse.ArgumentParser().add_subparsers()
    surfaces.add_parser(names)
    taken = {"diagnostics", "tournament", "stress", "parity", "shiftbench", "summary"}
    assert set(names.choices) == {"inspect"} and not taken & set(names.choices)


def test_the_command_prints_text_or_json(tmp_path, trading, capsys):
    env, _client = _instance(tmp_path)
    argv = ["inspect", "stress", "--state-dir", str(env.state), "--limit", "2"]
    assert main([*argv, "--json", "--mode", "dry_run"]) == 0
    body = views.StressViewOut.model_validate_json(capsys.readouterr().out)
    assert body.mode == "dry_run" and len(body.items) == 2
    assert main(argv) == 0
    text = capsys.readouterr().out
    assert text.startswith("tessera-trading-stress: ok (mode: paper, evidence: synthetic)\n")
    assert "live execution: disabled" in text and "more: --offset 2" in text
    assert "  name=resampled_0, kind=tape, label=resampled" in text


def test_the_command_reads_a_season(tmp_path, trading, season, capsys):
    env, _client = _instance(tmp_path)
    state = ["--state-dir", str(env.state)]
    assert main(["inspect", "tournament-seasons", *state]) == 0
    assert "season_id=s1, state=ok" in capsys.readouterr().out
    assert main(["inspect", "tournament-rankings", "s1", *state]) == 0
    assert "rank=1" in capsys.readouterr().out
    assert main(["inspect", "tournament-rankings", "absent", *state]) == 0
    assert "tessera-trading-tournament: season_not_found" in capsys.readouterr().out


@pytest.mark.parametrize("view", VIEWS, ids=lambda view: view.action)
def test_the_command_refuses_live_execution_and_a_disabled_module(view, tmp_path, trading, capsys):
    argv = ["inspect", view.action, *(["s1"] if view.season else [])]
    argv += ["--state-dir", str(tmp_path / "none")]
    for extra in (["--mode", "live"], ["--execute"], ["--place-orders"]):
        assert main([*argv, *extra]) == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert json.loads(captured.err)["code"] == "live_execution_refused"
    trading["on"] = False
    assert main(argv) == 2
    assert capsys.readouterr().err.startswith("trading_module_disabled:")
    assert not (tmp_path / "none").exists()


@pytest.mark.parametrize(
    "extra", [["--limit", "0"], ["--limit", "101"], ["--offset", "-1"], ["--limit", "x"]]
)
def test_the_command_refuses_a_bad_page(extra, capsys):
    with pytest.raises(SystemExit) as stopped:
        main(["inspect", "stress", *extra])
    assert stopped.value.code == 2


# -- no writes -----------------------------------------------------------------------------


def test_no_surface_writes_anything(tmp_path, trading, season, monkeypatch, capsys):
    env, http = _instance(tmp_path)
    headers = _agent(env)
    server, _names = _server(_Through(http, headers))
    views.stress_view("paper", 1, 0)  # real studies, whatever ran before
    rows, files = _dump(env), _files(tmp_path)
    studies = [BY_ACTION[name] for name in ("stress", "diagnostics-prereg", "evaluation")]
    for view in (*studies, SEASONS, RANKINGS):
        season_id = {"season_id": "s1"} if view.season else {}
        assert http.get(_path(view), headers=headers).json()["state"] == "ok"
        asyncio.run(server.call_tool(view.tool, season_id))
        extra = ["s1"] if view.season else []
        assert main(["inspect", view.action, *extra, "--state-dir", str(env.state)]) == 0
    assert _dump(env) == rows
    assert _files(tmp_path) == files
