"""The read-only paper performance and drawdown diagnostic. Everything is synthetic."""

from __future__ import annotations

import contextlib
import json
import shutil
import time
from datetime import date, timedelta

import pytest
from tessera_trading import _paper_seasons as shared
from tessera_trading import exposure
from tessera_trading import performance as diagnostic
from tessera_trading.performance_surfaces import PERFORMANCE_PATH as PATH
from tessera_trading_strategy import daily
from test_trading_promotion_readiness import _configure
from test_trading_risk_regime import _owner
from test_trading_strategy_daily import CASH, FIRST, SECOND, THIRD, Desk, inputs
from test_trading_summary import _agent, _dump, _files, _instance, trading
from test_trading_tournament_commitments import (
    SETTINGS,
    UNIVERSE,
    Season,
    commit_forecast,
    forecast_bytes,
)

__all__ = ["inputs", "trading"]  # the shared fixtures

CURVE = (
    "cumulative_return_pct",
    "max_drawdown_pct",
    "winning_days",
    "losing_days",
    "flat_days",
)
FIGURES = (
    *CURVE,
    "paper_days",
    "last_session",
    "marked_session",
    "unfinished_session",
    "missing_session",
    "synthetic",
    "starting_equity",
    "latest_equity",
    "record_digest",
)
START = 100.0


@pytest.fixture(autouse=True)
def _empty_cache():
    shared.clear_day_cache()
    yield
    shared.clear_day_cache()


@pytest.fixture
def season(tmp_path):
    made = Season(tmp_path / "data", days=8)
    with contextlib.closing(made.ledger):
        yield made


def _commit(season, contestant, session):
    """Ahead of the session, as the ledger's clock cannot go back for the next contestant."""
    rows = forecast_bytes([{"name": name, "forecast": 1.0} for name in UNIVERSE])
    commit_forecast(season.ledger, contestant, session, rows, universe=UNIVERSE)


def _folder(season, contestant=None):
    return season.root / "tournament/s1/paper-days" / (contestant or season.a)


def _book(equity, fill):
    """Half in cash and half in one position."""
    return {
        "session": fill,
        "positions": {"N01": equity / 20.0},
        "cash": equity / 2.0,
        "marks": {"N01": 10.0},
    }


def _day(season, equity, *, session=None, contestant=None, commit=True, start=START, **changes):
    """Commit an entry and write a sealed day file with this equity, as a paper day leaves it."""
    contestant, session = contestant or season.a, session or season.days[0]
    if commit:
        _commit(season, contestant, session)
    folder = _folder(season, contestant)
    folder.mkdir(parents=True, exist_ok=True)
    before = sorted(p for p in folder.glob("????-??-??.json") if p.stem < session)
    fill = (date.fromisoformat(session) + timedelta(days=1)).isoformat()
    body = {
        "format": daily.DAY_FORMAT,
        "status": "completed",
        "mode": "paper",
        "synthetic": True,
        "season_id": "s1",
        "contestant_id": contestant,
        "session": session,
        "fill_session": fill,
        "previous_record": json.loads(before[-1].read_bytes())["record_digest"] if before else None,
        "inputs": {"settings": {"starting_cash": start}},
        "book_after": _book(equity, fill),
        **changes,
    }
    path = folder / f"{session}.json"
    path.write_bytes(daily._sealed(body))
    return path


def _days(season, *equities, contestant=None, **changes):
    return [
        _day(season, equity, session=session, contestant=contestant, **changes)
        for session, equity in zip(season.days, equities, strict=False)
    ]


def _large(season, contestant, count, size):
    """``count`` days whose files have exactly ``size`` bytes each."""
    for session in season.days[:count]:
        empty = _day(season, START, session=session, contestant=contestant, pad="")
        pad = "x" * (size - empty.stat().st_size)
        path = _day(season, START, session=session, contestant=contestant, pad=pad, commit=False)
        assert path.stat().st_size == size


def _direct(season, *, owner=False, budget=diagnostic.MAX_TOTAL_BYTES):
    """The same rows without an instance and its app, for the many cases that need neither."""
    known = shared.read_season(season.ledger)
    rows, _left = diagnostic._contestants(known, known["contestants"], owner, budget)
    return [json.loads(row.model_dump_json()) for row in rows]


def _read(client, headers, **params):
    answer = client.get(PATH, headers=headers, params=params)
    assert answer.status_code == 200, answer.text
    diagnostic.PerformanceOut.model_validate(answer.json())
    return answer.json()


def _contestants(tmp_path, *, owner=False):
    env, client = _instance(tmp_path)
    found = _read(client, _owner(env) if owner else _agent(env))["latest_paper_season"]
    assert found["state"] == "ok"
    return found["contestants"]


@pytest.fixture(params=["just_written", "settled"])
def either_clock(request, monkeypatch):
    """The test is run by a clock that never lets a day file be kept in memory, and by one that
    always does: its result must not depend on how long ago the files were written."""
    ahead = {"just_written": -1, "settled": 1}[request.param] * 1000 * shared.SETTLED_NS

    class Clock:
        time_ns = staticmethod(lambda: time.time_ns() + ahead)

    monkeypatch.setattr(shared, "time", Clock)
    return request.param


def _watched(monkeypatch):
    """``(file, bytes)`` of every day file that is used, once for each use, whether it is read from
    the disk or its record is in memory. A look that finds no record is not one."""
    reads, look = [], shared._day_file

    def day_file(folder, name, size, **options):
        found = look(folder, name, size, **options)
        if found is not None:
            reads.append((name, len(found)))
        return found

    monkeypatch.setattr(shared, "_day_file", day_file)
    return reads


def _three(season):
    return [
        season.a,
        *(season.contestant(n, {**SETTINGS, "seed": i}) for i, n in ((2, "B"), (3, "C"))),
    ]


def _assert_damaged(found, problem, session):
    assert (found["state"], found["problem"]) == ("damaged", problem)
    assert found["problem_session"] == session
    assert {found[name] for name in FIGURES} == {None}
    assert found["paper_days_truncated"] is found["budget_reached"] is False


def _assert_no_curve(found, *, budget):
    assert found["paper_days_truncated"] is True and found["budget_reached"] is budget
    assert {found[name] for name in CURVE} == {None}


# -- figures -------------------------------------------------------------------------------


def test_the_curve_runs_from_the_starting_cash_over_every_day(tmp_path, trading, season):
    # Peak 120, then down to 90 (25%). The later fall from 130 to 104 is 20%.
    _days(season, 110.0, 110.0, 120.0, 96.0, 90.0, 130.0, 104.0)
    [found] = _contestants(tmp_path)
    assert (found["state"], found["problem"]) == ("recorded", None)
    assert (found["contestant_id"], found["contestant"]) == (season.a, "A")
    assert (found["starting_equity"], found["latest_equity"]) == (START, 104.0)
    assert found["cumulative_return_pct"] == pytest.approx(4.0)  # percent, not a fraction
    assert found["max_drawdown_pct"] == pytest.approx(25.0)
    counts = [found[name] for name in ("winning_days", "losing_days", "flat_days")]
    assert counts == [3, 3, 1] and sum(counts) == found["paper_days"] == 7
    assert found["last_session"] == season.days[6] < found["marked_session"]
    assert found["synthetic"] is True and found["unfinished_session"] is None
    assert found["paper_days_truncated"] is found["budget_reached"] is False


def test_the_first_day_is_measured_against_the_start(season):
    _day(season, 80.0)
    [found] = _direct(season)
    assert found["cumulative_return_pct"] == pytest.approx(-20.0)
    assert found["max_drawdown_pct"] == pytest.approx(20.0)
    assert [found[name] for name in CURVE[2:]] == [0, 1, 0]


def test_float_rounding_is_neither_a_gain_nor_a_loss(season):
    _days(season, START * (1 + 1e-12), START * (1 - 1e-12), START * (1 + 1e-6))
    [found] = _direct(season)
    assert [found[name] for name in CURVE[2:]] == [1, 0, 2]


def test_real_paper_days_have_the_equity_that_they_worked_out(tmp_path, trading, inputs):
    desk = Desk(tmp_path, inputs)
    with contextlib.closing(desk.ledger):
        records = [desk.run(day).record for day in (FIRST, SECOND)]
    env, client = _instance(tmp_path)
    [found] = _read(client, _owner(env))["latest_paper_season"]["contestants"]
    navs = []
    for record in records:
        [fill] = [s["output"] for s in record["stages"] if s["stage"] == "paper_fill"]
        navs.append(fill["execution"]["reconciliation"]["nav"])
    assert (found["state"], found["paper_days"]) == ("recorded", 2)
    assert (found["last_session"], found["marked_session"]) == (SECOND, THIRD)
    assert found["starting_equity"] == CASH
    assert found["latest_equity"] == pytest.approx(navs[1])
    assert found["cumulative_return_pct"] == pytest.approx(100 * (navs[1] / CASH - 1))
    peak = max(CASH, navs[0])
    fall = max(0.0, 1 - navs[0] / CASH, 1 - navs[1] / peak)
    assert found["max_drawdown_pct"] == pytest.approx(100 * fall)
    assert found["record_digest"] == records[1]["record_digest"]


def test_the_latest_equity_is_that_of_the_exposure(season):
    _days(season, 101.7, 99.1)
    known = shared.read_season(season.ledger)
    book = exposure._book(known, known["contestants"][0], False)
    assert _direct(season)[0]["latest_equity"] == book.equity


def test_contestants_are_kept_apart_and_never_added_up(tmp_path, trading, season):
    _first, second, _third = _three(season)
    _days(season, 110.0)
    _days(season, 50.0, 60.0, contestant=second)
    env, client = _instance(tmp_path)
    found = _read(client, _agent(env))["latest_paper_season"]
    assert [
        (row["contestant"], row["state"], row["paper_days"], row["latest_equity"])
        for row in found["contestants"]
    ] == [("A", "recorded", 1, 110.0), ("B", "recorded", 2, 60.0), ("C", "no_paper_days", 0, None)]
    assert (found["contestants_total"], found["contestants_truncated"]) == (3, False)
    assert not [name for name in found if "equity" in name or name.endswith("_pct")]


def test_a_contestant_without_paper_days_has_no_figures(season):
    [found] = _direct(season)
    assert (found["state"], found["problem"], found["paper_days"]) == ("no_paper_days", None, 0)
    assert {found[name] for name in FIGURES if name != "paper_days"} == {None}
    assert found["paper_days_truncated"] is found["budget_reached"] is False


def test_unfinished_and_abandoned_days_are_no_points_of_the_curve(season):
    _day(season, 110.0)
    _commit(season, season.a, season.days[1])
    (_folder(season) / f"{season.days[1]}.abandoned.json").write_text("{}")
    _day(season, 121.0, session=season.days[2])
    (_folder(season) / f"{season.days[3]}.pending.json").write_text("{}")
    [found] = _direct(season)
    assert (found["state"], found["paper_days"], found["winning_days"]) == ("recorded", 2, 2)
    assert found["unfinished_session"] == season.days[3]


# -- a newest day without a file -----------------------------------------------------------


def _assert_missing(found, session, *, days, last):
    assert (found["state"], found["problem"]) == ("day_missing", None)
    assert (found["missing_session"], found["paper_days"]) == (session, days)
    assert found["last_session"] == last
    known = {"missing_session", "paper_days", "last_session", "unfinished_session"}
    assert {found[name] for name in FIGURES if name not in known} == {None}
    assert found["paper_days_truncated"] is found["budget_reached"] is False


@pytest.mark.usefixtures("either_clock")
def test_a_missing_newest_day_never_leaves_an_older_equity_as_the_latest(
    tmp_path, trading, season, monkeypatch
):
    second = season.contestant("B", {**SETTINGS, "seed": 2})
    paths = _days(season, 110.0, 120.0, 60.0)
    _days(season, 90.0, contestant=second)
    env, client = _instance(tmp_path)

    def read():
        return _read(client, _owner(env))["latest_paper_season"]["contestants"]

    whole = read()[0]
    assert (whole["state"], whole["missing_session"]) == ("recorded", None)
    assert whole["cumulative_return_pct"] == pytest.approx(-40.0)
    assert whole["max_drawdown_pct"] == pytest.approx(50.0)
    paths[2].unlink()
    reads = _watched(monkeypatch)
    found, other = read()
    _assert_missing(found, season.days[2], days=2, last=season.days[1])
    assert (other["state"], other["losing_days"]) == ("recorded", 1)
    assert [name for name, _size in reads] == [f"{season.days[0]}.json"]  # of the other one only
    paths[1].unlink()  # the first of the missing days is named
    _assert_missing(read()[0], season.days[1], days=1, last=season.days[0])
    paths[0].unlink()
    _assert_missing(read()[0], season.days[0], days=0, last=None)
    shutil.rmtree(_folder(season))
    _assert_missing(read()[0], season.days[0], days=0, last=None)
    shutil.rmtree(_folder(season).parent)
    assert [row["state"] for row in read()] == ["day_missing"] * 2


def test_a_missing_newest_day_is_noticed_when_the_curve_is_not_read(season, monkeypatch):
    _days(season, 110.0, 120.0, 60.0)[2].unlink()
    monkeypatch.setattr(diagnostic, "MAX_DAYS", 1)
    for budget in (0, diagnostic.MAX_TOTAL_BYTES):
        [found] = _direct(season, budget=budget)
        _assert_missing(found, season.days[2], days=2, last=season.days[1])


def test_a_forecast_without_a_paper_day_is_no_damage_but_withholds_the_figures(season):
    _day(season, 110.0)
    _commit(season, season.a, season.days[1])
    [found] = _direct(season)
    _assert_missing(found, season.days[1], days=1, last=season.days[0])


def test_a_later_day_that_is_pending_keeps_the_figures_and_is_named(season):
    _days(season, 110.0, 120.0)
    _commit(season, season.a, season.days[2])
    (_folder(season) / f"{season.days[2]}.pending.json").write_text("{}")
    [found] = _direct(season)
    assert (found["state"], found["latest_equity"]) == ("recorded", 120.0)
    assert found["cumulative_return_pct"] == pytest.approx(20.0)
    assert (found["unfinished_session"], found["missing_session"]) == (season.days[2], None)


def test_a_later_day_that_was_abandoned_keeps_the_figures(season):
    _days(season, 110.0, 120.0)
    _commit(season, season.a, season.days[2])
    (_folder(season) / f"{season.days[2]}.abandoned.json").write_text("{}")
    [found] = _direct(season)
    assert (found["state"], found["latest_equity"], found["winning_days"]) == ("recorded", 120.0, 2)
    assert found["unfinished_session"] is found["missing_session"] is None


@pytest.mark.parametrize("suffix", ["pending", "abandoned"])
def test_a_missing_day_is_not_hidden_by_a_later_pending_or_abandoned_one(season, suffix):
    _days(season, 110.0, 60.0)[1].unlink()
    _commit(season, season.a, season.days[2])
    (_folder(season) / f"{season.days[2]}.{suffix}.json").write_text("{}")
    [found] = _direct(season)
    _assert_missing(found, season.days[1], days=1, last=season.days[0])
    assert found["unfinished_session"] == (season.days[2] if suffix == "pending" else None)


def test_a_real_paper_day_that_stops_after_its_entry_is_pending_until_it_is_abandoned(
    tmp_path, inputs, monkeypatch
):
    desk = Desk(tmp_path, inputs)
    with contextlib.closing(desk.ledger):
        desk.run(FIRST)
        desk.crash(monkeypatch, "plan", SECOND)
        [found] = _direct(desk)
        assert (found["state"], found["paper_days"]) == ("recorded", 1)
        assert (found["unfinished_session"], found["missing_session"]) == (SECOND, None)
        (desk.folder() / f"{SECOND}.pending.json").unlink()
        [found] = _direct(desk)
        _assert_missing(found, SECOND, days=1, last=FIRST)
        daily.abandon_paper_day(
            ledger=desk.ledger, contestant_id=desk.contestant, session=SECOND, reason="no open"
        )
        [found] = _direct(desk)
        assert (found["state"], found["paper_days"]) == ("recorded", 1)
        assert found["unfinished_session"] is found["missing_session"] is None


def test_a_day_that_finishes_while_the_folder_is_listed_is_not_missing(season, monkeypatch):
    _days(season, 110.0, 60.0)
    names, listings = diagnostic.day_names, []

    def day_names(folder):
        found = names(folder)
        listings.append(found)
        if len(listings) == 1:  # neither the pending file nor the day file was seen
            found[None].remove(season.days[1])
        return found

    monkeypatch.setattr(diagnostic, "day_names", day_names)
    [found] = _direct(season)
    assert (found["state"], found["latest_equity"], len(listings)) == ("recorded", 60.0, 2)


# -- bounds --------------------------------------------------------------------------------


def test_a_day_is_counted_once_for_each_use(season, monkeypatch, either_clock):
    path = _day(season, 110.0)
    size = path.stat().st_size
    reads = _watched(monkeypatch)
    _direct(season)
    once = list(reads)
    assert set(once) == {(path.name, size)}
    _direct(season)
    assert reads == once * 2
    assert shared.day_cache_size()[0] == (1 if either_clock == "settled" else 0)


def test_the_limits_are_those_of_the_order_health():
    assert diagnostic.MAX_TOTAL_BYTES == 128 * 1024 * 1024
    assert shared.MAX_DAY_BYTES <= diagnostic.SECOND_LOOK_BYTES < diagnostic.MAX_TOTAL_BYTES


@pytest.mark.usefixtures("either_clock")
def test_with_more_days_than_are_read_only_the_latest_equity_is_given(season, monkeypatch):
    _days(season, 110.0, 90.0, 95.0)
    monkeypatch.setattr(diagnostic, "MAX_DAYS", 2)
    reads = _watched(monkeypatch)
    [found] = _direct(season)
    _assert_no_curve(found, budget=False)
    assert (found["state"], found["paper_days"]) == ("recorded", 3)
    assert (found["starting_equity"], found["latest_equity"]) == (START, 95.0)
    assert [name for name, _size in reads] == [f"{season.days[2]}.json"]
    monkeypatch.setattr(diagnostic, "MAX_DAYS", 3)
    [found] = _direct(season)
    assert found["paper_days_truncated"] is False and found["losing_days"] == 1
    # The newest day comes first, and then the curve from its start.
    order = [season.days[index] for index in (2, 0, 1)]
    assert [name for name, _size in reads[1:]] == [f"{day}.json" for day in order]


def test_the_contestants_listed_are_bounded(tmp_path, trading, season, monkeypatch):
    season.contestant("B", {**SETTINGS, "seed": 2})
    monkeypatch.setattr(diagnostic, "MAX_CONTESTANTS", 1)
    env, client = _instance(tmp_path)
    found = _read(client, _agent(env))["latest_paper_season"]
    assert (found["contestants_total"], found["contestants_truncated"]) == (2, True)
    assert len(found["contestants"]) == 1


@pytest.mark.parametrize("longest", [0, 1, 2])
@pytest.mark.usefixtures("either_clock")
def test_a_curve_within_an_equal_share_is_always_whole(season, monkeypatch, longest):
    everyone = _three(season)
    for index, contestant in enumerate(everyone):
        _large(season, contestant, 6 if index == longest else 2, 2_000)
    reads = _watched(monkeypatch)
    found = _direct(season, budget=12_000)  # an equal share is two files
    for index, row in enumerate(found):
        assert (row["state"], row["latest_equity"]) == ("recorded", START)
        if index == longest:
            _assert_no_curve(row, budget=True)
            assert row["paper_days"] == 6
        else:
            assert (row["flat_days"], row["budget_reached"]) == (2, False)
    assert sum(size for _name, size in reads) == 10_000  # no part of a curve is read in vain
    # What the others do not need goes to the longest one.
    assert [row["budget_reached"] for row in _direct(season, budget=20_000)] == [False] * 3


def test_a_large_newest_day_does_not_take_the_share_of_the_others(season):
    first, second, third = _three(season)
    _large(season, first, 1, 9_000)
    _large(season, second, 2, 2_000)
    _large(season, third, 2, 2_000)
    large, *others = _direct(season, budget=12_000)
    assert (large["state"], large["paper_days"]) == ("not_read", 1)
    _assert_no_curve(large, budget=True)
    assert large["starting_equity"] is large["latest_equity"] is None
    assert [(row["state"], row["flat_days"]) for row in others] == [("recorded", 2)] * 2


# -- files that cannot be trusted ----------------------------------------------------------


@pytest.mark.parametrize("index", [0, 1, 2])
@pytest.mark.parametrize("content", [None, b"[]", b""])
def test_any_damaged_day_leaves_only_its_contestant_without_figures(season, content, index):
    _first, second, _third = _three(season)
    paths = _days(season, 110.0, 120.0, 130.0)
    _days(season, 90.0, contestant=second)
    edited = paths[index].read_bytes().replace(b'"cash":', b'"cash":1')
    paths[index].write_bytes(edited if content is None else content)
    damaged, sound, _empty = _direct(season, owner=True)
    _assert_damaged(damaged, "day_record_damaged", season.days[index])
    assert (sound["state"], sound["losing_days"]) == ("recorded", 1)


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"mode": "live"}, "day_record_damaged"),
        ({"season_id": "s2"}, "day_record_foreign"),
        ({"contestant_id": "0" * 64}, "day_record_foreign"),
        ({"previous_record": "0" * 64}, "day_chain_broken"),
        ({"book_after": None}, "book_invalid"),
        ({"fill_session": "2031-01-01"}, "book_invalid"),
        ({"inputs": None}, "book_invalid"),
        ({"inputs": {"settings": {}}}, "book_invalid"),
        *(({"start": bad}, "book_invalid") for bad in (0.0, -1.0, "100", True, None, 10**400)),
        ({"start": 1e-307}, "book_invalid"),  # the return is too large for a float
    ],
)
def test_a_sound_file_that_is_not_such_a_day_is_a_problem(season, changes, problem):
    _day(season, 110.0, **changes)
    [found] = _direct(season)
    _assert_damaged(found, problem, season.days[0])


@pytest.mark.parametrize(
    "changes",
    [
        {"cash": None},
        {"cash": "5"},
        {"cash": 10**400},
        {"positions": []},
        {"positions": {"N01": None}},
        {"marks": {}},  # without a mark there is no equity
        {"marks": {"N01": 0.0}},
        {"positions": {"N01": 1e200}, "marks": {"N01": 1e200}},
    ],
)
def test_a_book_without_an_equity_is_a_problem(season, changes):
    fill = (date.fromisoformat(season.days[0]) + timedelta(days=1)).isoformat()
    _day(season, 110.0, book_after={**_book(110.0, fill), **changes})
    [found] = _direct(season)
    _assert_damaged(found, "book_invalid", season.days[0])


@pytest.mark.parametrize("gone", [0, 1])
def test_a_day_file_that_was_removed_breaks_the_chain(season, gone):
    _days(season, 110.0, 50.0, 120.0)[gone].unlink()
    [found] = _direct(season)
    _assert_damaged(found, "day_chain_broken", season.days[gone + 1])


def test_another_starting_cash_is_a_problem(season):
    _day(season, 110.0)
    _day(season, 110.0, session=season.days[1], start=50.0)
    [found] = _direct(season)
    _assert_damaged(found, "book_invalid", season.days[0])


def test_a_day_that_is_both_finished_and_abandoned_is_a_problem(season):
    _day(season, 110.0)
    (_folder(season) / f"{season.days[0]}.abandoned.json").write_text("{}")
    [found] = _direct(season)
    _assert_damaged(found, "day_record_damaged", season.days[0])


def test_files_and_folders_that_are_too_large_or_links_are_problems(tmp_path, season, monkeypatch):
    path = _day(season, 110.0)
    with monkeypatch.context() as patch:
        patch.setattr(shared, "MAX_DAY_BYTES", 100)
        _assert_damaged(_direct(season)[0], "day_file_too_large", season.days[0])
        patch.setattr(shared, "MAX_DAY_ENTRIES", 0)
        _assert_damaged(_direct(season)[0], "day_folder_too_large", None)
    path.rename(tmp_path / "away")
    path.symlink_to(tmp_path / "away")
    _assert_damaged(_direct(season)[0], "day_file_unreadable", season.days[0])


@pytest.mark.usefixtures("either_clock")
def test_a_day_the_ledger_does_not_know_is_a_problem_after_a_second_look(
    tmp_path, trading, season, monkeypatch
):
    _first, second, _third = _three(season)
    _days(season, 110.0, 120.0)
    _days(season, 90.0, contestant=second)
    env, client = _instance(tmp_path)
    headers = _agent(env)
    read, looks = diagnostic.latest_season, []

    def latest_season(*args):
        found = read(*args)
        looks.append(found)
        if len(looks) == 1:  # as if the day finished after this look
            found[2]["committed"].remove((season.a, season.days[1]))
        return found

    monkeypatch.setattr(diagnostic, "latest_season", latest_season)
    reads = _watched(monkeypatch)
    first, other, _empty = _read(client, headers)["latest_paper_season"]["contestants"]
    assert (first["state"], first["winning_days"], len(looks)) == ("recorded", 2, 2)
    assert (other["state"], other["losing_days"]) == ("recorded", 1)
    assert len(reads) == 3  # the other one is not read again
    _day(season, 130.0, session=season.days[2], commit=False)
    first, other, _empty = _read(client, headers)["latest_paper_season"]["contestants"]
    _assert_damaged(first, "day_not_committed", season.days[2])
    assert other["state"] == "recorded" and len(looks) == 4


# -- the route -----------------------------------------------------------------------------


def test_no_runs_and_no_data_are_stated(tmp_path, trading):
    env, client = _instance(tmp_path)
    _configure(env, {"mode": "data_only"})
    body = _read(client, _agent(env), mode="dry_run")
    found = body["latest_paper_season"]
    assert (found["state"], found["contestants"]) == ("no_paper_runs", [])
    assert found["contestants_total"] is None
    assert body["mode"] == "dry_run" and body["live_execution"]["status"] == "disabled"
    assert (body["posture"]["state"], body["posture"]["execution"]) == ("data_only", "paper_only")


def test_the_digest_is_shown_to_the_owner_only(tmp_path, trading, season):
    digest = json.loads(_day(season, 110.0).read_bytes())["record_digest"]
    env, client = _instance(tmp_path)
    [owner] = _read(client, _owner(env))["latest_paper_season"]["contestants"]
    text = client.get(PATH, headers=_agent(env)).text
    [agent] = json.loads(text)["latest_paper_season"]["contestants"]
    assert owner["record_digest"] == digest and digest not in text
    assert agent == {**owner, "record_digest": None}  # equities are for every reader


def test_nothing_is_written(tmp_path, trading, season):
    _days(season, 110.0, 120.0)
    season.contestant("B", {**SETTINGS, "seed": 2})  # has no folder, and gets none
    season.ledger.close()
    env, client = _instance(tmp_path)
    headers = _agent(env)
    _read(client, headers)  # the first call of a credential may record its use

    def state():
        folders = sorted(str(p) for p in (tmp_path / "data").rglob("*") if p.is_dir())
        return _files(tmp_path / "data"), folders, _dump(env)

    before = state()
    found = _read(client, headers)["latest_paper_season"]["contestants"]
    assert [row["state"] for row in found] == ["recorded", "no_paper_days"]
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
