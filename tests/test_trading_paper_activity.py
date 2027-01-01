"""The read-only recent paper activity diagnostic. Everything is synthetic."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tessera_trading import inspection
from tessera_trading import paper_activity as activity
from tessera_trading.paper_activity_surfaces import PAPER_ACTIVITY_PATH as PATH
from tessera_trading_tournament.daily_scores import score_day
from tessera_trading_tournament.freeze import record_daily_update
from tessera_trading_tournament.void_days import DataCheck, record_void_day
from test_trading_summary import _agent, _dump, _files, _instance, trading
from test_trading_tournament_commitments import SETTINGS, Season

from tessera_control.api import create_app

__all__ = ["trading"]  # the shared fixture

ROOT = Path(__file__).resolve().parents[1]
COUNTS = (
    "contestants_total",
    "scheduled_days",
    "scored_days",
    "void_days",
    "entries_committed",
    "missed_cutoffs",
    "sessions_total",
    "activity_total",
)


def _read(client, headers, **params):
    answer = client.get(PATH, headers=headers, params=params)
    assert answer.status_code == 200, answer.text
    activity.PaperActivityOut.model_validate(answer.json())
    return answer.json()


def _season(tmp_path, days=4):
    """Day 1 is scored for two contestants, day 2 for one (the other was late), day 3 is void."""
    season = Season(tmp_path / "data", days=days)
    other = season.contestant("B", {**SETTINGS, "seed": 2})
    first, second, third = season.days[:3]
    season.commit(season.a, first)
    season.commit(other, first)
    season.outcome(first)
    score_day(season.ledger, first)
    season.commit(season.a, second)
    season.commit(other, second, late=True)
    season.outcome(second)
    score_day(season.ledger, second)
    season.commit(season.a, third)
    record_void_day(season.ledger, third, [DataCheck("prices", False, True, "Prices are missing.")])
    return season, other


def _answer(tmp_path, season):
    season.ledger.close()
    env, client = _instance(tmp_path)
    body = _read(client, _agent(env))
    return body["latest_paper_season"]


def _assert_empty(body, state):
    season = body["latest_paper_season"]
    assert season["state"] == state
    assert season["sessions"] == season["activity"] == []
    assert {season[name] for name in COUNTS} == {None}


def test_a_recorded_season_shows_its_real_counts_and_newest_records_first(tmp_path, trading):
    season, other = _season(tmp_path)
    head = season.ledger.head()["seq"]
    found = _answer(tmp_path, season)
    assert (found["state"], found["season_id"], found["problem"]) == ("ok", "s1", None)
    # Two season rows, two contestants, five entries, two outcomes, three scores and one void day.
    assert found["activity_total"] == head == 15
    assert [found[name] for name in COUNTS[:-1]] == [2, 4, 2, 1, 4, 1, 3]
    assert found["sessions"] == [
        {
            "trading_date": day,
            "state": state,
            "entries_committed": entries,
            "missed_cutoffs": missed,
            "contestants_scored": scored,
        }
        for day, state, entries, missed, scored in (
            ("2030-01-03", "void", 1, 0, 0),
            ("2030-01-02", "scored", 1, 1, 1),
            ("2030-01-01", "scored", 2, 0, 2),
        )
    ]
    rows = found["activity"]
    assert [row["seq"] for row in rows] == list(range(15, 5, -1))
    assert [row["kind"] for row in rows[:6]] == [
        "session_voided",
        "entry_committed",
        "contestant_scored",
        "outcomes_recorded",
        "entry_missed_cutoff",
        "entry_committed",
    ]
    assert rows[0]["recorded_at"] == found["last_recorded_at"]
    assert rows[0]["contestant_id"] is rows[0]["contestant"] is None
    late = rows[4]
    assert (late["contestant_id"], late["contestant"]) == (other, "B")
    assert (late["trading_date"], late["recorded_at"][:16]) == ("2030-01-02", "2030-01-02T14:00")
    assert late["detail"] == "An entry arrived after the cutoff, so it does not count."


def test_a_season_that_only_started_has_no_sessions(tmp_path, trading):
    season = Season(tmp_path / "data")
    found = _answer(tmp_path, season)
    assert [row["kind"] for row in found["activity"]] == [
        "contestant_added",
        "season_started",
        "season_registered",
    ]
    assert found["sessions"] == [] and found["sessions_total"] == 0
    assert (found["scheduled_days"], found["scored_days"]) == (3, 0)


def test_interventions_are_named_and_an_unknown_one_is_not_guessed(tmp_path, trading):
    season = Season(tmp_path / "data")
    for kind, body in (
        ("monitor", {"monitor": "stop_monitor", "contestant_id": season.a}),
        ("monitor", {"monitor": ["odd"], "contestant_id": "nobody"}),
        ("something_new", {}),
    ):
        season.ledger.add_intervention(kind, body)
    unknown, odd, stop = _answer(tmp_path, season)["activity"][:3]
    assert (stop["detail"], stop["contestant"]) == ("A stop monitor result was recorded.", "A")
    assert (odd["kind"], odd["detail"]) == ("monitor_result", "A monitor result was recorded.")
    assert (odd["contestant_id"], odd["contestant"]) == ("nobody", None)
    assert unknown["kind"] == "other_record" and unknown["trading_date"] is None


def test_a_daily_model_update_is_named_with_its_contestant_and_session(tmp_path, trading):
    season = Season(tmp_path / "data")
    adaptive = season.contestant(
        "B", {"model": "b"}, kind="adaptive", initial_state_digest="0" * 64
    )
    day = season.days[0]
    record_daily_update(
        season.ledger,
        adaptive,
        day,
        state_before="0" * 64,
        state_after="1" * 64,
        update_input_digest="2" * 64,
    )
    found = _answer(tmp_path, season)
    row = found["activity"][0]
    assert row["kind"] == "daily_update"
    assert row["detail"] == "The contestant's daily model update was recorded."
    assert (row["contestant_id"], row["contestant"]) == (adaptive, "B")
    assert row["trading_date"] == day
    assert found["sessions"] == []  # an update alone is not an entry


def test_the_lists_are_bounded_and_the_counts_cover_everything(tmp_path, trading):
    season = Season(tmp_path / "data", days=8)
    for day in season.days:
        season.commit(season.a, day)
    found = _answer(tmp_path, season)
    assert len(found["activity"]) == activity.MAX_ACTIVITY == 10
    assert len(found["sessions"]) == activity.MAX_SESSIONS == 5
    assert (found["activity_total"], found["sessions_total"]) == (11, 8)
    assert found["sessions"][0]["trading_date"] == season.days[-1]
    assert {session["state"] for session in found["sessions"]} == {"not_scored"}


# -- no usable record ----------------------------------------------------------------------


def test_no_runs_no_data_and_an_unusable_config_are_stated(tmp_path, trading):
    env, client = _instance(tmp_path)
    headers = _agent(env)
    body = _read(client, headers, mode="dry_run")
    _assert_empty(body, "no_paper_runs")
    assert body["mode"] == "dry_run" and body["live_execution"]["status"] == "disabled"
    config = env.state / "research-data.json"
    for text, state in (("not json", "config_invalid"), (None, "data_not_configured")):
        config.unlink()
        if text is not None:
            config.write_text(text)
            config.chmod(0o600)
        fresh = TestClient(create_app(env.state), raise_server_exceptions=False)
        _assert_empty(_read(fresh, headers), state)


def test_a_missing_package_is_named(tmp_path, trading, monkeypatch):
    env, client = _instance(tmp_path)
    monkeypatch.setitem(sys.modules, "tessera_trading_tournament.season_ledger", None)
    body = _read(client, _agent(env))
    _assert_empty(body, "not_installed")
    assert body["latest_paper_season"]["problem"] == "tessera-trading-tournament"


def test_a_tampered_ledger_shows_nothing(tmp_path, trading):
    season, _ = _season(tmp_path)
    with sqlite3.connect(season.ledger.path) as db:
        db.execute("DROP TRIGGER contestants_no_update")
        db.execute("UPDATE contestants SET payload_json = payload_json || ' '")
    db.close()
    found = _answer(tmp_path, season)
    _assert_empty({"latest_paper_season": found}, "refused")
    assert found["problem"] == "ledger_tampered"


def test_seasons_that_were_not_read_are_noted(tmp_path, trading, monkeypatch):
    season, _ = _season(tmp_path)
    garbled = tmp_path / "data" / "tournament" / "garbled"
    garbled.mkdir()
    (garbled / "ledger.sqlite").write_bytes(b"not a database" * 100)
    season.ledger.close()
    env, client = _instance(tmp_path)
    headers = _agent(env)
    found = _read(client, headers)["latest_paper_season"]
    assert (found["state"], found["unreadable_seasons"], found["truncated"]) == ("ok", 1, False)
    monkeypatch.setattr(inspection, "MAX_SEASONS", 1)
    assert _read(client, headers)["latest_paper_season"]["truncated"] is True


# -- the route -----------------------------------------------------------------------------


def test_nothing_is_written(tmp_path, trading):
    season, _ = _season(tmp_path)
    season.ledger.close()
    env, client = _instance(tmp_path)
    headers = _agent(env)
    _read(client, headers)  # the first call of a credential may record its use
    ledger = season.ledger.path.read_bytes()
    before = _files(tmp_path / "data"), _dump(env)
    assert _read(client, headers)["latest_paper_season"]["state"] == "ok"
    assert (_files(tmp_path / "data"), _dump(env)) == before
    assert season.ledger.path.read_bytes() == ledger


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


@pytest.mark.parametrize("name", ["order", "fill"])
def test_no_field_claims_an_order_or_a_fill(name):
    for model in (activity.ActivityOut, activity.SessionOut, activity.ActivitySeasonOut):
        assert not [field for field in model.model_fields if name in field]
