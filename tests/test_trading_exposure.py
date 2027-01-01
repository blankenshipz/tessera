"""The read-only paper positions and exposure diagnostic. Everything is synthetic."""

from __future__ import annotations

import contextlib
import json
import math
import os
import sys

import pytest
from fastapi.testclient import TestClient
from tessera_trading import _paper_seasons as shared
from tessera_trading import exposure as diagnostic
from tessera_trading.exposure_surfaces import EXPOSURE_PATH as PATH
from tessera_trading_book import GuardLimits
from tessera_trading_book._canon import WEIGHT_TOLERANCE
from tessera_trading_strategy import daily
from test_trading_promotion_readiness import _configure
from test_trading_risk_regime import _owner
from test_trading_strategy_daily import FIRST, SECOND, THIRD, Desk, inputs
from test_trading_summary import _agent, _dump, _files, _instance, trading
from test_trading_tournament_commitments import SETTINGS, Season

from tessera_control.api import create_app

__all__ = ["inputs", "trading"]  # the shared fixtures

FIGURES = (
    "marked_session",
    "synthetic",
    "positions_total",
    "positions_without_mark",
    "gross_exposure",
    "net_exposure",
    "cash",
    "equity",
    "record_digest",
)
LIMITS = {"max_gross": 1.0, "max_position_weight": 0.5}
FILL = "2030-01-02"


def _read(client, headers, **params):
    answer = client.get(PATH, headers=headers, params=params)
    assert answer.status_code == 200, answer.text
    diagnostic.ExposureOut.model_validate(answer.json())
    return answer.json()


def _days(tmp_path, contestant):
    return tmp_path / "data/tournament/s1/paper-days" / contestant


def _day(season, positions, marks, *, cash=100.0, contestant=None, session=None, **changes):
    """Commit an entry and write a sealed day file with this book, as a paper day leaves it."""
    contestant, session = contestant or season.a, session or season.days[0]
    season.commit(contestant, session)
    body = {
        "format": daily.DAY_FORMAT,
        "status": "completed",
        "mode": "paper",
        "synthetic": True,
        "season_id": "s1",
        "contestant_id": contestant,
        "session": session,
        "fill_session": FILL,
        "inputs": {"settings": {"guard_limits": LIMITS}},
        "book_after": {"session": FILL, "positions": positions, "cash": cash, "marks": marks},
        **changes,
    }
    folder = _days(season.root.parent, contestant)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{session}.json"
    path.write_bytes(daily._sealed(body))
    return path


@pytest.fixture
def season(tmp_path):
    made = Season(tmp_path / "data")
    with contextlib.closing(made.ledger):
        yield made


def _books(tmp_path, *, owner=False):
    env, client = _instance(tmp_path)
    found = _read(client, _owner(env) if owner else _agent(env))["latest_paper_season"]
    assert found["state"] == "ok"
    return found["books"]


def _assert_no_figures(book):
    assert {book[name] for name in FIGURES} == {None}
    assert book["positions"] == [] and book["truncated"] is False
    for name in LIMITS:
        assert {book[name][key] for key in ("limit", "used", "headroom")} == {None}


def _assert_damaged(book, problem):
    assert (book["state"], book["problem"]) == ("damaged", problem)
    _assert_no_figures(book)


# -- books ---------------------------------------------------------------------------------


def test_real_paper_days_give_the_book_the_newest_one_left(tmp_path, trading, inputs):
    desk = Desk(tmp_path, inputs)
    with contextlib.closing(desk.ledger):
        limits = GuardLimits(max_gross=1.0)
        desk.run(guard_limits=limits)
        record = desk.run(SECOND, guard_limits=limits).record
    env, client = _instance(tmp_path)
    [book] = _read(client, _owner(env))["latest_paper_season"]["books"]

    after = record["book_after"]
    values = {name: size * after["marks"][name] for name, size in after["positions"].items()}
    assert values and (book["state"], book["problem"]) == ("recorded", None)
    assert (book["contestant_id"], book["contestant"]) == (desk.contestant, "A")
    assert (book["session"], book["marked_session"]) == (SECOND, THIRD) and FIRST < SECOND
    assert book["price_basis"] == "adjusted_tape"  # neither shares nor dollar prices
    assert book["synthetic"] is True and book["unfinished_session"] is None
    assert {p["symbol"]: p["notional"] for p in book["positions"]} == values
    assert {p["symbol"]: p["quantity"] for p in book["positions"]} == after["positions"]
    assert {p["symbol"]: p["mark"] for p in book["positions"]} == after["marks"]
    assert {(p["side"], p["cost_basis"]) for p in book["positions"]} == {("long", None)}
    total = math.fsum(values.values())
    assert book["positions_total"] == len(values) and book["positions_without_mark"] == 0
    assert book["gross_exposure"] == book["net_exposure"] == total
    assert book["cash"] == after["cash"]
    assert book["equity"] == pytest.approx(total + after["cash"])
    execution = next(s for s in record["stages"] if s["stage"] == "paper_fill")["output"]
    nav = execution["execution"]["reconciliation"]["nav"]
    assert book["equity"] == pytest.approx(nav)  # what the paper day itself worked out
    assert book["max_gross"]["limit"] == 1.0
    assert book["max_gross"]["used"] == pytest.approx(total / nav)
    assert book["max_position_weight"]["state"] == "not_set"
    assert book["record_digest"] == record["record_digest"]


def test_gross_net_and_order_of_a_book_with_a_short(tmp_path, trading, season):
    _day(
        season,
        {"N01": 2.0, "N02": -5.0, "N03": 1.0, "N04": 0.0},
        dict.fromkeys(("N01", "N02", "N03", "N04"), 10.0),
    )
    [book] = _books(tmp_path, owner=True)
    assert [(p["symbol"], p["side"], p["notional"]) for p in book["positions"]] == [
        ("N02", "short", -50.0),
        ("N01", "long", 20.0),
        ("N03", "long", 10.0),
    ]
    assert (book["gross_exposure"], book["net_exposure"]) == (80.0, -20.0)
    assert (book["cash"], book["equity"], book["positions_total"]) == (100.0, 80.0, 3)
    assert book["max_gross"] == {"state": "recorded", "limit": 1.0, "used": 1.0, "headroom": 0.0}
    assert book["max_position_weight"]["headroom"] == 0.5 - 50 / 80  # a breach is below zero


def test_a_book_filled_exactly_at_its_limits_is_not_a_breach(tmp_path, trading, season):
    equity = 90_222.78
    marks = {f"N{index:02d}": 0.7 + index * 0.1 for index in range(7)}
    limits = {"max_gross": 0.7, "max_position_weight": 0.1}
    sizes = {name: 0.1 * equity / mark for name, mark in marks.items()}
    cash = equity - sum(sizes[name] * marks[name] for name in marks)
    _day(season, sizes, marks, cash=cash, inputs={"settings": {"guard_limits": limits}})
    [book] = _books(tmp_path, owner=True)
    for name, limit in limits.items():
        assert 0 < book[name]["used"] - limit < 1e-15  # rounding puts it above the limit
    assert [book[name]["headroom"] for name in limits] == [0.0, 0.0]


@pytest.mark.parametrize(
    ("excess", "breached"), [(1e-13, False), (1e-11, True), (1e-6, True), (-1e-6, False)]
)
def test_only_an_excess_above_the_guards_own_tolerance_is_a_breach(excess, breached):
    assert diagnostic.WEIGHT_TOLERANCE == WEIGHT_TOLERANCE
    record = {"inputs": {"settings": {"guard_limits": LIMITS}}}
    for name, limit in LIMITS.items():
        used = limit + excess
        found = diagnostic._limit(record, name, used, True)
        assert (found.limit, found.used) == (limit, used)  # both as they are
        assert (found.headroom < 0) is breached
        assert found.headroom == (0.0 if abs(excess) < WEIGHT_TOLERANCE else limit - used)


def test_a_flat_book_is_empty_and_not_unknown(tmp_path, trading, season):
    _day(season, {}, {})
    [book] = _books(tmp_path)
    assert (book["state"], book["positions"], book["positions_total"]) == ("recorded", [], 0)
    assert (book["gross_exposure"], book["net_exposure"]) == (0.0, 0.0)
    assert book["cash"] == book["equity"] == 100.0


def test_a_missing_mark_or_cash_makes_what_needs_it_null(tmp_path, trading, season):
    other = season.contestant("B", {**SETTINGS, "seed": 2})
    _day(season, {"N01": 2.0}, {"N01": 10.0}, cash=None, contestant=other)
    _day(season, {"N01": 2.0, "N02": 9.0}, {"N01": 10.0})
    book, no_cash = _books(tmp_path, owner=True)
    assert [(p["symbol"], p["mark"], p["notional"]) for p in book["positions"]] == [
        ("N01", 10.0, 20.0),
        ("N02", None, None),
    ]
    assert (book["positions_total"], book["positions_without_mark"]) == (2, 1)
    assert book["gross_exposure"] is book["net_exposure"] is book["equity"] is None
    assert book["cash"] == 100.0
    assert (book["max_gross"]["limit"], book["max_gross"]["used"]) == (1.0, None)
    assert [no_cash[name] for name in ("gross_exposure", "cash", "equity")] == [20.0, None, None]


def test_each_contestant_has_its_own_book(tmp_path, trading, season):
    other = season.contestant("B", {**SETTINGS, "seed": 2})
    third = season.contestant("C", {**SETTINGS, "seed": 3})
    _day(season, {"N01": 2.0}, {"N01": 10.0})
    _day(season, {"N01": 1.0}, {"N01": 10.0}, contestant=other)
    env, client = _instance(tmp_path)
    found = _read(client, _agent(env))["latest_paper_season"]
    assert [
        (book["contestant_id"], book["contestant"], book["state"], book["gross_exposure"])
        for book in found["books"]
    ] == [
        (season.a, "A", "recorded", 20.0),
        (other, "B", "recorded", 10.0),
        (third, "C", "no_paper_days", None),
    ]
    assert (found["contestants_total"], found["books_truncated"]) == (3, False)
    assert not [name for name in found if "exposure" in name or name in ("cash", "equity")]


def test_a_day_that_was_started_and_not_finished_is_named(tmp_path, trading, season):
    folder = _day(season, {}, {}).parent
    (folder / f"{season.days[1]}.pending.json").write_text("{}")
    (folder / f"{season.days[2]}.pending.json").write_text("{}")
    (folder / f"{season.days[2]}.abandoned.json").write_text("{}")
    (folder / f"{season.days[0]}.pending.json").write_text("{}")  # left behind by a finished day
    [book] = _books(tmp_path)
    assert (book["state"], book["session"]) == ("recorded", season.days[0])
    assert book["unfinished_session"] == season.days[1]


def test_the_lists_are_bounded_and_the_totals_cover_everything(
    tmp_path, trading, season, monkeypatch
):
    other = season.contestant("B", {**SETTINGS, "seed": 2})
    names = [f"N{index:03d}" for index in range(60)]
    _day(season, {n: float(i + 1) for i, n in enumerate(names)}, dict.fromkeys(names, 1.0))
    monkeypatch.setattr(diagnostic, "MAX_BOOKS", 1)
    env, client = _instance(tmp_path)
    headers = _agent(env)
    found = _read(client, headers)["latest_paper_season"]
    [book] = found["books"]
    assert book["contestant_id"] != other
    assert (found["contestants_total"], found["books_truncated"]) == (2, True)
    assert len(book["positions"]) == diagnostic.MAX_POSITIONS == 50
    assert (book["positions_total"], book["truncated"]) == (60, True)
    assert book["positions"][0]["symbol"] == "N059"
    assert book["gross_exposure"] == sum(range(1, 61))
    monkeypatch.setattr(shared, "MAX_DAY_BYTES", 100)
    _assert_damaged(_read(client, headers)["latest_paper_season"]["books"][0], "day_file_too_large")
    monkeypatch.setattr(shared, "MAX_DAY_ENTRIES", 0)
    [book] = _read(client, headers)["latest_paper_season"]["books"]
    _assert_damaged(book, "day_folder_too_large")


# -- files that cannot be trusted ----------------------------------------------------------


def _edited(path):
    path.write_bytes(path.read_bytes().replace(b'"cash":100.0', b'"cash":900.0'))


@pytest.mark.parametrize(
    "spoil",
    [
        _edited,
        lambda path: path.write_bytes(path.read_bytes().rstrip()),  # not the canonical bytes
        lambda path: path.write_bytes(b"[]"),
        lambda path: path.write_bytes(b"\xff"),
        lambda path: path.write_bytes(b"[" * 200_000),
        lambda path: path.write_bytes(b""),
    ],
)
def test_a_damaged_newest_day_is_a_problem_and_no_earlier_day_replaces_it(
    tmp_path, trading, season, spoil
):
    _day(season, {"N01": 2.0}, {"N01": 10.0})
    spoil(_day(season, {"N01": 3.0}, {"N01": 10.0}, session=season.days[1]))
    [book] = _books(tmp_path, owner=True)
    _assert_damaged(book, "day_record_damaged")
    assert book["session"] == season.days[1]


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"format": "other"}, "day_record_damaged"),
        ({"mode": "live"}, "day_record_damaged"),
        ({"session": "2030-01-03"}, "day_record_damaged"),
        ({"season_id": "s2"}, "day_record_foreign"),
        ({"contestant_id": "0" * 64}, "day_record_foreign"),
        ({"book_after": None}, "book_invalid"),
        ({"fill_session": "2030-01-03"}, "book_invalid"),
    ],
)
def test_a_sound_file_that_is_not_this_book_is_a_problem(
    tmp_path, trading, season, changes, problem
):
    path = _day(season, {"N01": 2.0}, {"N01": 10.0})
    record = json.loads(path.read_bytes())
    del record["record_digest"]
    path.write_bytes(daily._sealed({**record, **changes}))
    _assert_damaged(_books(tmp_path)[0], problem)


@pytest.mark.parametrize(
    ("positions", "marks", "cash"),
    [
        ({"N01": "2"}, {"N01": 1.0}, 1.0),
        ({"N01": None}, {"N01": 1.0}, 1.0),
        ({"N01": 1.0}, {"N01": -1.0}, 1.0),
        ({"N01": 1.0}, [], 1.0),
        ({"N01": 1.0}, {"N01": 1.0}, True),
        ({"": 1.0}, {"": 1.0}, 1.0),
        ({"\ud800": 1.0}, {"\ud800": 1.0}, 1.0),
    ],
)
def test_a_book_with_impossible_values_is_a_problem(
    tmp_path, trading, season, positions, marks, cash
):
    _day(season, positions, marks, cash=cash)
    _assert_damaged(_books(tmp_path)[0], "book_invalid")


def test_a_day_the_ledger_does_not_know_is_a_problem(tmp_path, trading, season):
    path = _day(season, {"N01": 2.0}, {"N01": 10.0})
    record = json.loads(path.read_bytes())
    del record["record_digest"]
    later = season.days[2]
    (path.parent / f"{later}.json").write_bytes(daily._sealed({**record, "session": later}))
    _assert_damaged(_books(tmp_path)[0], "day_not_committed")


def test_a_book_that_cannot_be_shown_does_not_hide_the_others(tmp_path, trading, season):
    other = season.contestant("B", {**SETTINGS, "seed": 2})
    third = season.contestant("C", {**SETTINGS, "seed": 3})
    _day(season, {"\ud800": 1.0}, {"\ud800": 1.0})
    half = {"session": "\ud800", "positions": {}, "cash": 1.0, "marks": {}}
    _day(season, {}, {}, contestant=other, fill_session="\ud800", book_after=half)
    _day(season, {"N01": 2.0}, {"N01": 10.0}, contestant=third)
    spoiled, unmarked, sound = _books(tmp_path)
    _assert_damaged(spoiled, "book_invalid")
    _assert_damaged(unmarked, "book_invalid")
    assert (sound["state"], sound["gross_exposure"]) == ("recorded", 20.0)


def _looks(monkeypatch, unknown=None):
    """Count the looks at the ledger. The first is from before the entry ``unknown`` was made."""
    read, looks = diagnostic.latest_season, []

    def latest_season(*args):
        found = read(*args)
        looks.append(found)
        if len(looks) == 1 and unknown:
            found[2]["committed"].remove(unknown)
        return found

    monkeypatch.setattr(diagnostic, "latest_season", latest_season)
    return looks


def test_a_day_that_finishes_during_the_read_is_not_damaged(tmp_path, trading, season, monkeypatch):
    _day(season, {"N01": 2.0}, {"N01": 10.0})
    second = season.days[1]
    _day(season, {"N01": 3.0}, {"N01": 10.0}, session=second)
    looks = _looks(monkeypatch, unknown=(season.a, second))
    [book] = _books(tmp_path)
    assert (book["state"], book["problem"], book["session"]) == ("recorded", None, second)
    assert book["gross_exposure"] == 30.0 and len(looks) == 2


def test_the_ledger_is_read_again_once_and_only_for_an_unknown_day(
    tmp_path, trading, season, monkeypatch
):
    path = _day(season, {"N01": 2.0}, {"N01": 10.0})
    env, client = _instance(tmp_path)
    headers = _agent(env)
    looks = _looks(monkeypatch)
    [book] = _read(client, headers)["latest_paper_season"]["books"]
    assert book["state"] == "recorded" and len(looks) == 1
    record = json.loads(path.read_bytes())
    del record["record_digest"]
    later = season.days[2]
    (path.parent / f"{later}.json").write_bytes(daily._sealed({**record, "session": later}))
    looks.clear()
    _assert_damaged(_read(client, headers)["latest_paper_season"]["books"][0], "day_not_committed")
    assert len(looks) == 2


@pytest.mark.parametrize(
    "ident", ["", ".", "..", "../s1", "../../../../away", "/", "a/b", "a\0b", "A" * 64, "0" * 63]
)
def test_only_a_contestants_digest_names_a_folder(tmp_path, monkeypatch, ident):
    opened = []
    monkeypatch.setattr(shared.os, "open", lambda *args, **kwargs: opened.append(args))
    for name in (ident, f"{tmp_path}/{ident}"):
        with pytest.raises(shared.Damaged) as refused:
            shared.open_day_folder(tmp_path, name)
        assert refused.value.problem == "day_folder_unreadable"
    assert opened == []


def test_a_registered_contestant_has_such_a_digest(season):
    assert shared._CONTESTANT.fullmatch(season.a)


@pytest.mark.parametrize("linked", ["file", "contestant", "paper-days", "pipe"])
def test_no_link_is_followed(tmp_path, trading, season, linked):
    path = _day(season, {"N01": 2.0}, {"N01": 10.0})
    target = {"contestant": path.parent, "paper-days": path.parent.parent}.get(linked, path)
    away = tmp_path / "away"
    target.rename(away)
    if linked == "pipe":
        os.mkfifo(target)  # must not wait for a writer either
    else:
        target.symlink_to(away)
    problem = "day_file_unreadable" if target == path else "day_folder_unreadable"
    _assert_damaged(_books(tmp_path)[0], problem)


# -- no usable record ----------------------------------------------------------------------


def _assert_empty(body, state):
    found = body["latest_paper_season"]
    assert (found["state"], found["books"], found["contestants_total"]) == (state, [], None)


def test_no_runs_no_data_and_an_unusable_config_are_stated(tmp_path, trading):
    env, client = _instance(tmp_path)
    _configure(env, {"mode": "data_only"})
    headers = _agent(env)
    body = _read(client, headers, mode="dry_run")
    _assert_empty(body, "no_paper_runs")
    assert body["mode"] == "dry_run" and body["live_execution"]["status"] == "disabled"
    assert (body["posture"]["state"], body["posture"]["execution"]) == ("data_only", "paper_only")
    config = env.state / "research-data.json"
    for text, state in (("not json", "config_invalid"), (None, "data_not_configured")):
        config.unlink()
        if text is not None:
            config.write_text(text)
            config.chmod(0o600)
        fresh = TestClient(create_app(env.state), raise_server_exceptions=False)
        _assert_empty(_read(fresh, headers), state)


def test_a_season_without_paper_days_has_books_without_figures(tmp_path, trading, season):
    [book] = _books(tmp_path)
    assert (book["state"], book["problem"], book["session"]) == ("no_paper_days", None, None)
    _assert_no_figures(book)
    assert not (tmp_path / "data/tournament/s1/paper-days").exists()


def test_a_missing_tournament_package_is_named_and_the_strategy_one_is_not_needed(
    tmp_path, trading, season, monkeypatch
):
    _day(season, {"N01": 2.0}, {"N01": 10.0})
    env, client = _instance(tmp_path)
    headers = _agent(env)
    monkeypatch.setitem(sys.modules, "tessera_trading_strategy", None)
    assert _read(client, headers)["latest_paper_season"]["books"][0]["state"] == "recorded"
    monkeypatch.setitem(sys.modules, "tessera_trading_tournament.season_ledger", None)
    body = _read(client, headers)
    _assert_empty(body, "not_installed")
    assert body["latest_paper_season"]["problem"] == "tessera-trading-tournament"


# -- the route -----------------------------------------------------------------------------


def test_limits_and_the_digest_are_shown_to_the_owner_only(tmp_path, trading, season):
    path = _day(season, {"N01": 2.0}, {"N01": 10.0})
    digest = json.loads(path.read_bytes())["record_digest"]
    env, client = _instance(tmp_path)
    [owner] = _read(client, _owner(env))["latest_paper_season"]["books"]
    [agent] = _read(client, _agent(env))["latest_paper_season"]["books"]
    assert owner["record_digest"] == digest and agent["record_digest"] is None
    hidden = {"state": "owner_only", "limit": None, "used": None, "headroom": None}
    for name, limit in LIMITS.items():
        assert owner[name]["limit"] == limit and agent[name] == hidden
    same = set(owner) - {"record_digest", *LIMITS}
    assert {name: owner[name] for name in same} == {name: agent[name] for name in same}


def test_nothing_is_written(tmp_path, trading, season):
    _day(season, {"N01": 2.0}, {"N01": 10.0})
    season.contestant("B", {**SETTINGS, "seed": 2})  # has no folder, and gets none
    season.ledger.close()
    env, client = _instance(tmp_path)
    headers = _agent(env)
    _read(client, headers)  # the first call of a credential may record its use

    def state():
        folders = sorted(str(p) for p in (tmp_path / "data").rglob("*") if p.is_dir())
        return _files(tmp_path / "data"), folders, _dump(env)

    before = state()
    assert _read(client, headers)["latest_paper_season"]["books"][0]["state"] == "recorded"
    assert state() == before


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
