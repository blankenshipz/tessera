"""The read-only promotion readiness diagnostic. Everything is synthetic."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tessera_trading import promotion_readiness as readiness
from tessera_trading import summary
from tessera_trading.promotion_readiness_surfaces import PROMOTION_READINESS_PATH as PATH
from tessera_trading_tournament.daily_scores import score_day
from tessera_trading_tournament.monitors import Figure, fast_triggers, stop_monitor
from tessera_trading_tournament.season_ledger import SeasonLedger
from test_trading_risk_regime import _owner
from test_trading_summary import _agent, _dump, _files, _instance, trading
from test_trading_tournament_commitments import SETTINGS, UNIVERSE, Season, card

from tessera_control.api import create_app

__all__ = ["trading"]  # the shared fixture

ROOT = Path(__file__).resolve().parents[1]
PLAN_REF = {"experiment_ref": f"rexp_{'a' * 32}@{'b' * 64}"}
CARD = card(look_sizes=(2, 3))
GATES = (
    "primary_comparison",
    "coverage",
    "scored_sessions",
    "drawdown",
    "stop_monitors",
    "planned_test",
)


def _read(client, headers, **params):
    answer = client.get(PATH, headers=headers, params=params)
    assert answer.status_code == 200, answer.text
    readiness.PromotionReadinessOut.model_validate(answer.json())
    return answer.json()


def _configure(env, config):
    """The row that an approved enable proposal leaves."""
    connection = sqlite3.connect(env.state / "tessera.sqlite3")
    with connection:
        connection.execute(
            "INSERT OR REPLACE INTO research_module_state VALUES (?,1,'0.1.0',?,?,?,1,?,'owner')",
            ("tessera.trading", "0" * 64, json.dumps(config), "0" * 64, "2026-01-01T00:00:00Z"),
        )
    connection.close()


def _locked(env, monkeypatch, extension=None):
    """A locked plan: its reference in the config, and a readable Trading extension."""
    _configure(env, PLAN_REF)
    plan = {"portfolio": {"single_name_cap": 0.0123}} if extension is None else extension
    monkeypatch.setattr(summary, "locked_plan_extension", lambda _path: plan)


def _codes(body):
    return [(reason["effect"], reason["code"]) for reason in body["promotion"]["reasons"]]


def _states(contestant):
    assert tuple(gate["gate"] for gate in contestant["gates"]) == GATES
    return {gate["gate"]: gate["state"] for gate in contestant["gates"]}


def _record(season, ident, body):
    named = {} if ident is None else {"contestant_id": ident}
    season.ledger.add_intervention("monitor", {**body, **named})


def _drawdown(season, ident, equity=(100.0, 90.0), unset=(), **changes):
    check = fast_triggers(
        equity=equity,
        max_drawdown=0.25,
        forecasts=[1.0],
        covered_share=1.0,
        min_covered_share=0.5,
    )
    _record(season, ident, _without({**check, **changes}, unset))


def _without(body, unset):
    return {name: value for name, value in body.items() if name not in unset}


def _stop(season, ident, decision="continue", unset=(), **changes):
    body = {"monitor": "stop_monitor", "decision": decision, "observations": 2, **changes}
    _record(season, ident, _without(body, unset))


def _test(season, ident, decision="reject", digest=CARD.digest, unset=(), **changes):
    body = {"monitor": "planned_test", "decision": decision, "gate_card_digest": digest}
    _record(season, ident, _without({**body, "observations": 2, **changes}, unset))


def _season(tmp_path, *, gate_card=CARD):
    """Two fully covered and scored days; ``contestant-b`` is the card's primary comparison."""
    season = Season(tmp_path / "data", gate_card=gate_card)
    primary = season.contestant("contestant-b", {**SETTINGS, "seed": 2})
    for day in season.days[:2]:
        season.commit(season.a, day)
        season.commit(primary, day)
        season.outcome(day)
        score_day(season.ledger, day)
    return season, primary


def _passing(season, ident):
    _drawdown(season, ident)
    _stop(season, ident)
    _test(season, ident)


def _answer(tmp_path, monkeypatch, season):
    """What the route says of the season, two days in, under a locked plan."""
    season.ledger.close()
    # The route reads on the real clock, which is before this synthetic season.
    monkeypatch.setattr(SeasonLedger, "now", lambda _self: "2030-01-02T22:00:00+00:00")
    env, client = _instance(tmp_path)
    _locked(env, monkeypatch)
    body = _read(client, _agent(env))
    found = {c["contestant_id"]: c for c in body["latest_paper_season"]["contestants"]}
    return body, found


# -- posture -------------------------------------------------------------------------------


def test_data_only_is_read_from_the_config_and_blocks_promotion(tmp_path, trading):
    env, client = _instance(tmp_path)
    _configure(env, {"mode": "data_only"})
    body = _read(client, _agent(env), mode="dry_run")
    assert body["mode"] == "dry_run" and body["posture"]["state"] == "data_only"
    assert body["posture"]["plan"] == "none" and body["posture"]["execution"] == "paper_only"
    assert body["live_execution"]["status"] == "disabled"
    assert body["live_approval"] == {
        "state": "none",
        "detail": "Live execution is disabled; no live approval exists.",
    }
    assert body["promotion"]["state"] == "blocked"
    assert _codes(body) == [("blocks", "data_only"), ("blocks", "no_paper_runs")]


@pytest.mark.parametrize("config", [None, {}, {"mode": "live"}, {"mode": "data_only", "x": 1}])
def test_a_mode_that_the_config_does_not_give_is_not_guessed(tmp_path, trading, config):
    env, client = _instance(tmp_path)
    if config is not None:
        _configure(env, config)
    body = _read(client, _agent(env))
    assert body["posture"]["state"] == "not_determined"
    assert ("unknown", "mode_not_determined") in _codes(body)


def test_a_plan_that_cannot_be_used_is_not_paper_mode(tmp_path, trading, monkeypatch):
    env, client = _instance(tmp_path)
    headers = _agent(env)
    _configure(env, PLAN_REF)  # names a plan that this instance does not have
    body = _read(client, headers)
    assert (body["posture"]["state"], body["posture"]["plan"]) == ("not_determined", "unreadable")
    assert ("unknown", "plan_unreadable") in _codes(body)
    _locked(env, monkeypatch, {})
    assert ("blocks", "plan_without_trading") in _codes(_read(client, headers))


def test_no_value_or_reference_of_the_locked_plan_is_returned_to_anyone(
    tmp_path, trading, monkeypatch
):
    env, client = _instance(tmp_path)
    _locked(env, monkeypatch)
    owner, agent = _read(client, _owner(env)), _read(client, _agent(env))
    assert owner["posture"]["state"] == agent["posture"]["state"] == "paper"
    for body in (owner, agent):
        del body["generated_at"]
        assert "rexp_" not in json.dumps(body) and "0.0123" not in json.dumps(body)
    assert owner == agent


# -- no usable record ----------------------------------------------------------------------


def _assert_no_season(body, state):
    season = body["latest_paper_season"]
    assert season["state"] == state and season["contestants"] == []
    for name in ("promotable", "scheduled_days", "scored_days", "void_days", "contestants_total"):
        assert season[name] is None, name
    assert body["promotion"]["state"] != "eligible"


def test_no_runs_no_data_and_an_unusable_config_are_stated(tmp_path, trading, monkeypatch):
    env, client = _instance(tmp_path)
    _locked(env, monkeypatch)
    headers = _agent(env)
    body = _read(client, headers)
    _assert_no_season(body, "no_paper_runs")
    assert _codes(body) == [("blocks", "no_paper_runs")]
    config = env.state / "research-data.json"
    for text, state, effect in (
        ("not json", "config_invalid", "unknown"),
        (None, "data_not_configured", "blocks"),
    ):
        config.unlink()
        if text is not None:
            config.write_text(text)
            config.chmod(0o600)
        fresh = TestClient(create_app(env.state), raise_server_exceptions=False)
        body = _read(fresh, headers)
        _assert_no_season(body, state)
        assert _codes(body) == [(effect, state)]


def test_a_missing_package_is_named(tmp_path, trading, monkeypatch):
    env, client = _instance(tmp_path)
    _locked(env, monkeypatch)
    monkeypatch.setitem(sys.modules, "tessera_trading_tournament.season_ledger", None)
    body = _read(client, _agent(env))
    _assert_no_season(body, "not_installed")
    assert body["latest_paper_season"]["problem"] == "tessera-trading-tournament"
    assert body["promotion"]["state"] == "not_determined"


def test_a_tampered_ledger_shows_nothing_and_decides_nothing(tmp_path, trading, monkeypatch):
    season, primary = _season(tmp_path)
    _passing(season, primary)
    with sqlite3.connect(season.ledger.path) as db:
        db.execute("DROP TRIGGER contestants_no_update")
        db.execute("UPDATE contestants SET payload_json = payload_json || ' '")
    db.close()
    body, _ = _answer(tmp_path, monkeypatch, season)
    _assert_no_season(body, "refused")
    assert body["latest_paper_season"]["problem"] == "ledger_tampered"
    assert body["promotion"]["state"] == "not_determined"
    assert _codes(body) == [("unknown", "refused")]


# -- gates ---------------------------------------------------------------------------------


def test_only_a_contestant_that_passes_every_recorded_gate_is_eligible(
    tmp_path, trading, monkeypatch
):
    season, primary = _season(tmp_path)
    _passing(season, primary)
    _passing(season, season.a)
    body, found = _answer(tmp_path, monkeypatch, season)
    assert body["promotion"] == {"state": "eligible", "reasons": []}
    assert body["live_approval"]["state"] == "none"  # eligible on paper is no approval
    assert set(_states(found[primary]).values()) == {"passed"}
    coverage, scored, drawdown = found[primary]["gates"][1:4]
    assert (coverage["value"], coverage["required"]) == (1.0, 0.9)
    assert (scored["value"], scored["required"]) == (2, 2)
    assert drawdown["value"] == pytest.approx(0.1) and drawdown["required"] == 0.25
    # The comparator passes every other gate, but it is not what the season would promote.
    assert found[season.a]["state"] == "blocked"
    assert _states(found[season.a])["primary_comparison"] == "failed"
    record = body["latest_paper_season"]
    assert [c["contestant_id"] for c in record["contestants"]] == [primary, season.a]
    assert (record["contestants_total"], record["contestants_eligible"]) == (2, 1)
    assert (record["contestants_blocked"], record["contestants_not_determined"]) == (1, 0)


def test_a_gate_without_a_record_is_never_a_pass(tmp_path, trading, monkeypatch):
    season, primary = _season(tmp_path)
    body, found = _answer(tmp_path, monkeypatch, season)
    states = _states(found[primary])
    assert {k for k, v in states.items() if v == "not_recorded"} == {
        "drawdown",
        "stop_monitors",
        "planned_test",
    }
    drawdown = found[primary]["gates"][3]
    assert drawdown["value"] is drawdown["required"] is drawdown["recorded_at"] is None
    assert found[primary]["state"] == body["promotion"]["state"] == "not_determined"
    assert _codes(body) == [("unknown", "gates_not_determined")]


@pytest.mark.parametrize(
    ("record", "gate", "state", "status"),
    [
        (lambda s, c: _drawdown(s, c, (100.0, 75.0)), "drawdown", "failed", "blocked"),
        (lambda s, c: _drawdown(s, c, (100.0, -1.0)), "drawdown", "not_recorded", "blocked"),
        (
            lambda s, c: _drawdown(s, c, max_drawdown=10**400),
            "drawdown",
            "not_determined",
            "not_determined",
        ),
        (lambda s, c: _stop(s, c, "stop"), "stop_monitors", "failed", "blocked"),
        (lambda s, c: _stop(s, c, "?"), "stop_monitors", "not_determined", "not_determined"),
        (
            lambda s, c: _record(s, c, {"monitor": "rollback_detector", "action": "rollback"}),
            "stop_monitors",
            "failed",
            "blocked",
        ),
        (
            lambda s, c: _stop(s, None, "stop"),
            "stop_monitors",
            "not_determined",
            "not_determined",
        ),
        (lambda s, c: _test(s, c, "continue"), "planned_test", "failed", "blocked"),
        (lambda s, c: _test(s, c, "?"), "planned_test", "not_determined", "not_determined"),
    ],
)
def test_one_later_record_takes_eligibility_away(
    tmp_path, trading, monkeypatch, record, gate, state, status
):
    season, primary = _season(tmp_path)
    _passing(season, primary)
    record(season, primary)
    body, found = _answer(tmp_path, monkeypatch, season)
    assert _states(found[primary])[gate] == state
    assert found[primary]["state"] == body["promotion"]["state"] == status


@pytest.mark.parametrize(
    ("record", "gate", "state"),
    [
        (lambda s, c: _drawdown(s, c, ()), "drawdown", "not_recorded"),
        (lambda s, c: _drawdown(s, c, (100.0,)), "drawdown", "not_recorded"),
        # A check recorded before the count existed.
        (lambda s, c: _drawdown(s, c, unset=("observations",)), "drawdown", "not_determined"),
        (lambda s, c: _drawdown(s, c, observations=True), "drawdown", "not_determined"),
        (lambda s, c: _drawdown(s, c, observations="2"), "drawdown", "not_determined"),
        (lambda s, c: _stop(s, c, observations=0), "stop_monitors", "not_recorded"),
        (lambda s, c: _stop(s, c, unset=("observations",)), "stop_monitors", "not_determined"),
        (lambda s, c: _stop(s, c, observations=-1), "stop_monitors", "not_determined"),
        (lambda s, c: _stop(s, c, observations=2.0), "stop_monitors", "not_determined"),
        (lambda s, c: _test(s, c, observations=0), "planned_test", "not_determined"),
        (lambda s, c: _test(s, c, observations=1), "planned_test", "not_determined"),
        (lambda s, c: _test(s, c, unset=("observations",)), "planned_test", "not_determined"),
    ],
)
def test_a_result_that_observed_nothing_or_does_not_say_is_not_a_pass(
    tmp_path, trading, monkeypatch, record, gate, state
):
    season, primary = _season(tmp_path)
    _passing(season, primary)
    record(season, primary)
    body, found = _answer(tmp_path, monkeypatch, season)
    states = _states(found[primary])
    assert states.pop(gate) == state and set(states.values()) == {"passed"}
    assert found[primary]["state"] == body["promotion"]["state"] == "not_determined"


def test_the_monitors_own_empty_results_are_not_a_pass(tmp_path, trading, monkeypatch):
    replay = card(look_sizes=(2, 3), clip_scale=0.01, provenance="replay")
    empty = stop_monitor([], replay, false_stop_rate=Figure("false_stop", 0.05, "replay"))
    assert (empty["decision"], empty["observations"]) == ("continue", 0)
    season, primary = _season(tmp_path)
    _drawdown(season, primary, ())
    _record(season, primary, empty)
    _test(season, primary)
    body, found = _answer(tmp_path, monkeypatch, season)
    assert _states(found[primary])["drawdown"] == "not_recorded"
    assert _states(found[primary])["stop_monitors"] == "not_recorded"
    assert found[primary]["gates"][3]["value"] is None  # no drawdown of zero is claimed
    assert body["promotion"]["state"] == "not_determined"


def test_an_uncounted_check_that_reached_its_cap_still_fails(tmp_path, trading, monkeypatch):
    season, primary = _season(tmp_path)
    _drawdown(season, primary, (100.0, 70.0), unset=("observations",))
    _, found = _answer(tmp_path, monkeypatch, season)
    assert _states(found[primary])["drawdown"] == "failed"


def _score(season, primary, day):
    season.commit(season.a, day)
    season.commit(primary, day)
    season.outcome(day)
    score_day(season.ledger, day)


def test_a_result_older_than_a_later_scored_session_is_not_a_pass(tmp_path, trading, monkeypatch):
    season, primary = _season(tmp_path)
    _passing(season, primary)
    _score(season, primary, season.days[2])
    body, found = _answer(tmp_path, monkeypatch, season)
    for gate in found[primary]["gates"][3:]:
        assert gate["state"] == "not_determined", gate
        assert gate["detail"].startswith("1 session was scored after") and gate["recorded_at"]
    assert found[primary]["state"] == body["promotion"]["state"] == "not_determined"


def test_an_old_failure_stands_and_a_new_result_counts_again(tmp_path, trading, monkeypatch):
    season, primary = _season(tmp_path)
    _drawdown(season, primary, (100.0, 70.0))
    _stop(season, primary)
    _score(season, primary, season.days[2])
    _stop(season, primary, observations=3)
    _test(season, primary, observations=3)
    _, found = _answer(tmp_path, monkeypatch, season)
    states = _states(found[primary])
    # The fast triggers fired on that drawdown, so they fail the stop gate too.
    assert (states["drawdown"], states["stop_monitors"]) == ("failed", "failed")
    assert states["planned_test"] == "passed"


def test_a_stop_stays_and_another_cards_test_does_not_count(tmp_path, trading, monkeypatch):
    season, primary = _season(tmp_path)
    _drawdown(season, primary)
    _stop(season, primary, "stop")
    _stop(season, primary)
    _test(season, primary, digest="0" * 64)
    _, found = _answer(tmp_path, monkeypatch, season)
    states = _states(found[primary])
    assert (states["stop_monitors"], states["planned_test"]) == ("failed", "not_recorded")


def test_coverage_and_scored_sessions_are_held_to_the_seasons_own_rules(
    tmp_path, trading, monkeypatch
):
    season = Season(tmp_path / "data", gate_card=card())  # its first look needs 250 days
    primary = season.contestant("contestant-b", {**SETTINGS, "seed": 2})
    season.commit(primary, season.days[0], UNIVERSE[:10])
    body, found = _answer(tmp_path, monkeypatch, season)
    coverage, scored = found[primary]["gates"][1:3]
    assert (coverage["state"], coverage["value"]) == ("failed", 0.0)
    assert (scored["state"], scored["value"], scored["required"]) == ("failed", 0, 250)
    assert _codes(body) == [("blocks", "every_contestant_blocked")]


def test_before_the_first_cutoff_coverage_is_not_recorded(tmp_path, trading, monkeypatch):
    season = Season(tmp_path / "data", gate_card=CARD)
    season.ledger.close()
    env, client = _instance(tmp_path)
    _locked(env, monkeypatch)
    monkeypatch.setattr(SeasonLedger, "now", lambda _self: "2029-12-31T00:00:00+00:00")
    [contestant] = _read(client, _agent(env))["latest_paper_season"]["contestants"]
    coverage = contestant["gates"][1]
    assert (coverage["state"], coverage["value"]) == ("not_recorded", None)


def test_a_season_that_promotes_nothing_blocks_everyone(tmp_path, trading, monkeypatch):
    plain = card(look_sizes=(2, 3), primary_comparison=None, alpha_slice=0.0)
    season, primary = _season(tmp_path, gate_card=plain)
    _drawdown(season, primary)
    _stop(season, primary)
    _test(season, primary, digest=plain.digest)
    body, found = _answer(tmp_path, monkeypatch, season)
    assert body["latest_paper_season"]["promotable"] is False
    assert ("blocks", "season_not_promotable") in _codes(body)
    assert body["promotion"]["state"] == "blocked"
    assert {c["state"] for c in found.values()} == {"blocked"}


def test_an_ambiguous_or_absent_primary_is_not_determined(tmp_path, trading, monkeypatch):
    season, primary = _season(tmp_path)
    twin = season.contestant("contestant-b", {**SETTINGS, "seed": 3})
    _passing(season, primary)
    _, found = _answer(tmp_path, monkeypatch, season)
    assert _states(found[primary])["primary_comparison"] == "not_determined"
    assert _states(found[twin])["primary_comparison"] == "not_determined"
    assert found[primary]["state"] == "not_determined"


def test_an_unread_season_leaves_no_contestant_eligible(tmp_path, trading, monkeypatch):
    season, primary = _season(tmp_path)
    _passing(season, primary)
    garbled = tmp_path / "data" / "tournament" / "garbled"
    garbled.mkdir()
    (garbled / "ledger.sqlite").write_bytes(b"not a database" * 100)
    body, found = _answer(tmp_path, monkeypatch, season)
    assert body["latest_paper_season"]["unreadable_seasons"] == 1
    assert _codes(body) == [
        ("unknown", "newer_season_possible"),
        ("unknown", "gates_not_determined"),
    ]
    assert found[primary]["state"] == body["promotion"]["state"] == "not_determined"


def test_the_list_is_bounded_and_the_counts_cover_everyone(tmp_path, trading, monkeypatch):
    monkeypatch.setattr(readiness, "MAX_CONTESTANTS", 2)
    season, primary = _season(tmp_path)
    late = season.contestant("late", {**SETTINGS, "seed": 9})
    _passing(season, primary)
    body, found = _answer(tmp_path, monkeypatch, season)
    record = body["latest_paper_season"]
    assert record["contestants_truncated"] is True and len(record["contestants"]) == 2
    assert record["contestants_total"] == 3 and record["contestants_blocked"] == 2
    assert primary in found and late not in found


# -- the route -----------------------------------------------------------------------------


def test_nothing_is_written(tmp_path, trading, monkeypatch):
    season, primary = _season(tmp_path)
    _passing(season, primary)
    season.ledger.close()
    env, client = _instance(tmp_path)
    _locked(env, monkeypatch)
    headers = _agent(env)
    _read(client, headers)  # the first call of a credential may record its use
    before = _files(tmp_path / "data"), _dump(env)
    assert _read(client, headers)["latest_paper_season"]["state"] == "ok"
    assert (_files(tmp_path / "data"), _dump(env)) == before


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
