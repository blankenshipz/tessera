"""The read-only risk guardrail and paper coverage diagnostics. Everything is synthetic."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tessera_trading import risk_regime as diagnostics
from tessera_trading import summary
from tessera_trading.risk_regime_surfaces import RISK_REGIME_PATH as PATH
from tessera_trading.risk_regime_surfaces import _is_owner
from tessera_trading_tournament.daily_scores import score_day
from tessera_trading_tournament.monitors import fast_triggers
from test_trading_summary import _agent, _dump, _files, _instance, trading
from test_trading_tournament_commitments import SETTINGS, Season

from tessera_control.api import create_app
from tessera_control.approval_trust import DESKTOP_OWNER_LABEL
from tessera_control.store import Conflict, Forbidden, NotFound, StoreError

__all__ = ["trading"]  # the shared fixture

ROOT = Path(__file__).resolve().parents[1]
LIMITS = (
    "drawdown_cap",
    "max_position_weight",
    "max_gross_exposure",
    "max_net_exposure",
    "max_daily_turnover",
)
METRICS = ("contestant_id", "drawdown", "drawdown_cap", "headroom", "breached", "recorded_at")
UNSET = {"state": "not_configured", "value": None, "source": None}
PLAN = {
    "portfolio": {"gross_exposure": 0.8, "single_name_cap": 0.05},
    "walk_forward": {"start": "2010-01-01", "end": "2012-12-31", "test_years": [2011, 2012]},
}


def _owner(env):
    name, value = (env.state / "owner.header").read_text().strip().split(": ", 1)
    return {name: value, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}


def _read(client, headers, **params):
    answer = client.get(PATH, headers=headers, params=params)
    assert answer.status_code == 200, answer.text
    diagnostics.RiskRegimeOut.model_validate(answer.json())
    return answer.json()


def _assert_no_metrics(run):
    assert set(run["coverage"].values()) == {None}
    assert run["regimes"]["state"] == "not_recorded" and run["regimes"]["regimes_covered"] is None
    drawdown = run["drawdown"]
    assert drawdown["state"] == "not_recorded"
    assert {drawdown[k] for k in METRICS} == {None}


def _lock(monkeypatch, extension):
    for module in (summary, diagnostics):
        monkeypatch.setattr(module, "locked_plan_extension", lambda _path: extension)


def test_unset_guardrails_are_null_and_live_execution_is_disabled(tmp_path, trading):
    env, client = _instance(tmp_path)
    body = _read(client, _agent(env), mode="dry_run")
    rails = body["guardrails"]
    assert body["mode"] == "dry_run" and rails["execution"] == "paper_only"
    assert body["live_execution"]["status"] == rails["live_execution"]["status"] == "disabled"
    assert rails["kill_switch"]["state"] == "not_configured" and rails["plan"] == "none"
    assert all(rails[name] == UNSET for name in LIMITS)
    assert body["walk_forward_plan"]["state"] == "no_plan"


def test_the_locked_plans_limits_are_shown_to_the_owner_only(tmp_path, trading, monkeypatch):
    env, client = _instance(tmp_path)
    _lock(monkeypatch, PLAN)
    body = _read(client, _owner(env))
    rails = body["guardrails"]
    assert rails["max_gross_exposure"] == {
        "state": "configured",
        "value": 0.8,
        "source": "locked_plan",
    }
    assert rails["max_position_weight"]["value"] == 0.05
    assert rails["drawdown_cap"] == rails["max_net_exposure"] == UNSET
    assert body["walk_forward_plan"] == {"state": "planned", **PLAN["walk_forward"]}

    hidden = _read(client, _agent(env))
    for name in ("max_gross_exposure", "max_position_weight"):
        assert hidden["guardrails"][name]["state"] == "owner_only"
        assert hidden["guardrails"][name]["value"] is None
    walk = hidden["walk_forward_plan"]
    assert walk["state"] == "owner_only" and walk["test_years"] is None


class _Gate:
    """Only the read predicate: the decision gate (``authorize``) must not be asked."""

    def __init__(self, answer):
        self.answer = answer

    def reads_as_owner(self, actor):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def test_the_read_predicate_decides_who_is_the_owner():
    assert _is_owner(_Gate(True), {}) is True
    assert _is_owner(_Gate(False), {}) is False


@pytest.mark.parametrize(
    "error",
    [
        Forbidden("Unauthorized"),
        Conflict("x"),
        NotFound("x"),
        StoreError("x"),
        sqlite3.OperationalError("database is locked"),
        PermissionError("x"),
        ValueError("x"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_any_error_from_the_owner_check_is_raised(error):
    with pytest.raises(type(error)) as raised:
        _is_owner(_Gate(error), {})
    assert raised.value is error


def test_a_plan_without_readable_limits_gives_no_number(tmp_path, trading, monkeypatch):
    env, client = _instance(tmp_path)
    _lock(monkeypatch, {"portfolio": {"gross_exposure": "much"}})
    body = _read(client, _owner(env))
    for name in ("max_gross_exposure", "max_position_weight"):
        assert body["guardrails"][name]["state"] == "unreadable"
        assert body["guardrails"][name]["value"] is None
    assert body["walk_forward_plan"]["state"] == "unreadable"


def test_no_paper_runs_and_no_data_config_are_stated_with_null_metrics(tmp_path, trading):
    env, client = _instance(tmp_path)
    headers = _agent(env)
    run = _read(client, headers)["latest_paper_run"]
    assert run["state"] == "no_paper_runs" and run["season_id"] is None
    _assert_no_metrics(run)
    (env.state / "research-data.json").unlink()
    fresh = TestClient(create_app(env.state), raise_server_exceptions=False)
    run = _read(fresh, headers)["latest_paper_run"]
    assert run["state"] == "data_not_configured"
    _assert_no_metrics(run)
    assert not (tmp_path / "data" / "tournament").exists()


def test_a_recorded_season_gives_coverage_and_headroom_and_is_not_changed(tmp_path, trading):
    season = Season(tmp_path / "data")
    for day in season.days[:2]:
        season.commit(season.a, day)
        season.outcome(day)
        score_day(season.ledger, day)
    env, client = _instance(tmp_path)
    headers = _agent(env)
    run = _read(client, headers)["latest_paper_run"]
    assert (run["state"], run["season_id"]) == ("ok", "s1")
    assert run["coverage"] == {
        "scheduled_days": 3,
        "scored_days": 2,
        "void_days": 0,
        "scored_share": 2 / 3,
        "first_scored_day": season.days[0],
        "last_scored_day": season.days[1],
    }
    assert run["drawdown"]["state"] == "not_recorded" and run["drawdown"]["headroom"] is None

    check = fast_triggers(
        equity=[100.0, 90.0],
        max_drawdown=0.25,
        forecasts=[1.0],
        covered_share=1.0,
        min_covered_share=0.5,
    )
    season.ledger.add_intervention("monitor", check)
    season.ledger.close()
    before = _files(tmp_path / "data"), _dump(env)
    drawdown = _read(client, headers)["latest_paper_run"]["drawdown"]
    assert drawdown["state"] == "recorded" and drawdown["drawdown_cap"] == 0.25
    assert drawdown["drawdown"] == pytest.approx(0.1)
    assert drawdown["headroom"] == pytest.approx(0.15) and drawdown["breached"] is False
    assert drawdown["contestant_id"] is None and drawdown["contestants_checked"] == 1
    assert (_files(tmp_path / "data"), _dump(env)) == before


def _check(season, contestant, equity, **changes):
    check = fast_triggers(
        equity=equity,
        max_drawdown=0.25,
        forecasts=[1.0],
        covered_share=1.0,
        min_covered_share=0.5,
    )
    named = {} if contestant is None else {"contestant_id": contestant}
    season.ledger.add_intervention("monitor", {**check, **named, **changes})


def _drawdown_of(tmp_path, season):
    season.ledger.close()
    env, client = _instance(tmp_path)
    return _read(client, _agent(env))["latest_paper_run"]["drawdown"]


def test_a_later_healthy_contestant_does_not_hide_an_earlier_breach(tmp_path, trading):
    season = Season(tmp_path / "data")
    healthy = season.contestant("B", {**SETTINGS, "seed": 2})
    _check(season, season.a, [100.0, 60.0])
    _check(season, healthy, [100.0, 50.0])  # replaced by its later check
    _check(season, healthy, [100.0, 95.0])
    found = _drawdown_of(tmp_path, season)
    assert found["contestant_id"] == season.a and found["breached"] is True
    assert found["drawdown"] == pytest.approx(0.4)
    assert found["headroom"] == pytest.approx(-0.15)
    assert (found["contestants_checked"], found["contestants_without_drawdown"]) == (2, 0)


def test_a_drawdown_exactly_at_the_cap_is_a_breach(tmp_path, trading):
    season = Season(tmp_path / "data")
    _check(season, season.a, [100.0, 75.0])
    found = _drawdown_of(tmp_path, season)
    assert (found["drawdown"], found["headroom"], found["breached"]) == (0.25, 0.0, True)


def test_without_a_cap_the_largest_drawdown_is_shown(tmp_path, trading):
    season = Season(tmp_path / "data")
    other = season.contestant("B", {**SETTINGS, "seed": 2})
    _check(season, season.a, [100.0, 80.0], max_drawdown=10**400)
    _check(season, other, [100.0, 90.0])
    found = _drawdown_of(tmp_path, season)
    assert found["contestant_id"] == season.a and found["drawdown"] == pytest.approx(0.2)
    assert found["drawdown_cap"] is None and found["headroom"] is None
    assert found["breached"] is False  # the monitor's own list says so


def test_checks_without_a_drawdown_are_counted_and_give_no_number(tmp_path, trading):
    season = Season(tmp_path / "data")
    _check(season, season.a, [100.0, -1.0])
    found = _drawdown_of(tmp_path, season)
    assert found["state"] == "not_recorded" and {found[k] for k in METRICS} == {None}
    assert (found["contestants_checked"], found["contestants_without_drawdown"]) == (1, 1)


def test_an_integer_too_large_for_a_float_is_unreadable(tmp_path, trading, monkeypatch):
    env, client = _instance(tmp_path)
    _lock(monkeypatch, {"portfolio": {"gross_exposure": 10**400, "single_name_cap": 0.05}})
    rails = _read(client, _owner(env))["guardrails"]
    assert rails["max_gross_exposure"]["state"] == "unreadable"
    assert rails["max_gross_exposure"]["value"] is None
    assert rails["max_position_weight"]["value"] == 0.05


def test_a_season_that_cannot_be_trusted_gives_no_metrics(tmp_path, trading):
    season = Season(tmp_path / "data")
    season.ledger.close()
    env, client = _instance(tmp_path)
    headers = _agent(env)
    garbled = tmp_path / "data" / "tournament" / "garbled"
    garbled.mkdir()
    (garbled / "ledger.sqlite").write_bytes(b"not a database" * 100)
    run = _read(client, headers)["latest_paper_run"]
    assert (run["state"], run["season_id"], run["unreadable_seasons"]) == ("ok", "s1", 1)

    with sqlite3.connect(season.ledger.path) as db:
        db.execute("DROP TRIGGER contestants_no_update")
        db.execute("UPDATE contestants SET payload_json = payload_json || ' '")
    db.close()
    run = _read(client, headers)["latest_paper_run"]
    assert (run["state"], run["problem"]) == ("refused", "ledger_tampered")
    _assert_no_metrics(run)


def test_credentials_then_live_refusal_then_the_module_gate(tmp_path, trading):
    env, client = _instance(tmp_path)
    reader = _agent(env)
    stranger = _agent(env, ("data:propose",), "stranger")
    trading["on"] = False
    live = {"mode": "live"}
    assert client.get(PATH, params=live).status_code == 401
    assert client.get(PATH, params=live, headers=stranger).status_code == 403
    for params in (live, {"execute": "true"}, {"place_orders": "1"}, {"live": "yes"}):
        refused = client.get(PATH, params=params, headers=reader)
        assert refused.status_code == 409, params
        assert refused.json()["code"] == "live_execution_refused", params
    disabled = client.get(PATH, headers=reader)
    assert disabled.status_code == 409
    assert disabled.json()["code"] == "trading_module_disabled"
    assert client.post(PATH, headers=reader, json={}).status_code == 405


def test_the_web_proxy_allows_this_read_as_it_does_the_summary():
    routes = json.loads((ROOT / "web/proxy-allowlist.json").read_text(encoding="utf-8"))["routes"]
    found = [route for route in routes if route["path"] == PATH]
    assert found == [{"method": "GET", "path": PATH, "query": []}]
