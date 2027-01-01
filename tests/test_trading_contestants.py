"""The read-only paper contestant status and promotion readiness diagnostic. All is synthetic."""

from __future__ import annotations

import contextlib
import json
import shutil
import tomllib

import pytest
from tessera_trading import _paper_seasons as shared
from tessera_trading import contestants as diagnostic
from tessera_trading import performance as performance_diagnostic
from tessera_trading.contestants_surfaces import CONTESTANTS_PATH as PATH
from tessera_trading.promotion_readiness_surfaces import PROMOTION_READINESS_PATH
from tessera_trading_strategy import daily
from tessera_trading_tournament.season_ledger import SeasonLedger
from test_trading_performance import (
    _commit,
    _day,
    _days,
    _folder,
    _large,
    _three,
    _watched,
    either_clock,
)
from test_trading_promotion_readiness import GATES, ROOT, _configure, _locked, _passing
from test_trading_promotion_readiness import _season as _scored_season
from test_trading_risk_regime import _owner
from test_trading_strategy_daily import FIRST, SECOND, Desk, inputs
from test_trading_summary import _agent, _dump, _files, _instance, trading
from test_trading_tournament_commitments import SETTINGS, Season

__all__ = ["either_clock", "inputs", "trading"]  # the shared fixtures

COUNTS = ("completed_days", "abandoned_days", "pending_days", "missing_days")
FIGURES = (
    *COUNTS,
    "last_session",
    "last_abandoned_session",
    "unfinished_session",
    "missing_session",
    "days_verified",
    "record_digest",
)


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


def _pending(season, session, contestant=None, *, commit=True):
    """Its content is never looked at."""
    if commit:
        _commit(season, contestant or season.a, session)
    folder = _folder(season, contestant)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{session}.pending.json").write_text("not json")


def _give_up(season, session, contestant=None, *, commit=True, **changes):
    contestant = contestant or season.a
    if commit:
        _commit(season, contestant, session)
    folder = _folder(season, contestant)
    folder.mkdir(parents=True, exist_ok=True)
    body = {
        "format": daily.ABANDONED_FORMAT,
        "status": "abandoned",
        "mode": "paper",
        "season_id": "s1",
        "contestant_id": contestant,
        "session": session,
        "inputs": None,
        "reason": "the operator's own words",
        **changes,
    }
    path = folder / f"{session}.abandoned.json"
    path.write_bytes(daily._sealed(body))
    return path


def _direct(season, *, owner=False, budget=diagnostic.MAX_TOTAL_BYTES):
    """The same rows without an instance and its app, for the many cases that need neither."""
    known = diagnostic._season(season.ledger)
    gates = known["gates"]["contestants"]
    rows, _left = diagnostic._contestants(known, known["contestants"], owner, budget)
    return [
        json.loads(row.out(diagnostic._contestant_promotion(gate, [])).model_dump_json())
        for row, gate in zip(rows, gates, strict=True)
    ]


def _read(client, headers, **params):
    answer = client.get(PATH, headers=headers, params=params)
    assert answer.status_code == 200, answer.text
    diagnostic.ContestantsOut.model_validate(answer.json())
    return answer.json()


def _counts(found):
    return [found[name] for name in COUNTS]


def _assert_damaged(found, problem, session):
    assert (found["state"], found["problem"]) == ("damaged", problem)
    assert found["problem_session"] == session
    assert {found[name] for name in FIGURES} == {None}  # null, never 0
    assert found["verification_truncated"] is found["budget_reached"] is False


# -- status and counts ---------------------------------------------------------------------


def test_every_status_is_told_apart_in_one_season(tmp_path, trading, season):
    names = ("waiting", "given up", "missing", "damaged", "new")
    waiting, given_up, missing, damaged, _new = (
        season.contestant(name, {**SETTINGS, "seed": seed}) for seed, name in enumerate(names, 2)
    )
    _days(season, 110.0, 120.0, 130.0)
    _days(season, 110.0, contestant=waiting)
    _pending(season, season.days[1], waiting)
    _days(season, 110.0, 120.0, contestant=given_up)
    _give_up(season, season.days[2], given_up)
    _days(season, 110.0, contestant=missing)
    _commit(season, missing, season.days[1])
    _commit(season, missing, season.days[2])
    _days(season, 110.0, contestant=damaged)[0].write_bytes(b"{}")
    env, client = _instance(tmp_path)
    found = _read(client, _agent(env))["latest_paper_season"]
    assert (found["state"], found["season_id"]) == ("ok", "s1") and found["last_recorded_at"]
    assert (found["contestants_total"], found["contestants_truncated"]) == (6, False)
    assert [
        (row["contestant"], row["state"], *_counts(row), row["last_session"])
        for row in found["contestants"]
    ] == [
        ("A", "active", 3, 0, 0, 0, season.days[2]),
        ("waiting", "waiting_on_paper_day", 1, 0, 1, 0, season.days[0]),
        ("given up", "abandoned", 2, 1, 0, 0, season.days[1]),
        ("missing", "day_missing", 1, 0, 0, 2, season.days[0]),
        ("damaged", "damaged", None, None, None, None, None),
        ("new", "waiting_on_paper_day", 0, 0, 0, 0, None),
    ]
    rows = {row["contestant"]: row for row in found["contestants"]}
    assert rows["waiting"]["unfinished_session"] == season.days[1]
    assert rows["given up"]["last_abandoned_session"] == season.days[2]
    assert rows["missing"]["missing_session"] == season.days[1]  # the first of them
    _assert_damaged(rows["damaged"], "day_record_damaged", season.days[0])
    # What the ledger says stands even when the files cannot be used.
    assert rows["damaged"]["last_entry_session"] == season.days[0]
    assert rows["damaged"]["last_entry_at"]
    assert rows["new"]["last_entry_session"] is rows["new"]["last_entry_at"] is None


def test_the_latest_day_decides_the_status(season):
    _day(season, 110.0)
    _give_up(season, season.days[1])
    assert _direct(season)[0]["state"] == "abandoned"
    _pending(season, season.days[2])
    [found] = _direct(season)
    assert (found["state"], _counts(found)) == ("waiting_on_paper_day", [1, 1, 1, 0])
    (_folder(season) / f"{season.days[2]}.pending.json").unlink()
    _day(season, 120.0, session=season.days[2], commit=False)
    [found] = _direct(season)
    assert (found["state"], _counts(found)) == ("active", [2, 1, 0, 0])
    assert found["days_verified"] == 3 and found["verification_truncated"] is False


def test_a_first_day_that_is_pending_or_was_abandoned(season):
    _pending(season, season.days[0], commit=False)  # written before its entry
    [found] = _direct(season)
    assert (found["state"], _counts(found)) == ("waiting_on_paper_day", [0, 0, 1, 0])
    _give_up(season, season.days[0])  # the pending file is removed only after this
    [found] = _direct(season)
    assert (found["state"], _counts(found)) == ("abandoned", [0, 1, 0, 0])
    assert found["last_session"] is found["unfinished_session"] is None


def test_a_left_over_pending_file_is_not_a_pending_day(season):
    _days(season, 110.0, 120.0)
    for session in season.days[:2]:
        _pending(season, session, commit=False)
    [found] = _direct(season)
    assert (found["state"], _counts(found)) == ("active", [2, 0, 0, 0])


@pytest.mark.parametrize("later", [_pending, _give_up])
@pytest.mark.usefixtures("either_clock")
def test_a_missing_day_is_not_hidden_by_a_later_one(season, later, monkeypatch):
    _days(season, 110.0, 60.0)[1].unlink()
    later(season, season.days[2])
    reads = _watched(monkeypatch)
    [found] = _direct(season)
    assert (found["state"], found["missing_days"]) == ("day_missing", 1)
    assert found["missing_session"] == season.days[1]
    assert (found["days_verified"], found["verification_truncated"], reads) == (0, True, [])


def test_missing_folders_are_missing_days_only_if_there_are_entries(season):
    second = season.contestant("B", {**SETTINGS, "seed": 2})
    _days(season, 110.0, 120.0)
    shutil.rmtree(_folder(season).parent)
    first, other = _direct(season)
    assert (first["state"], _counts(first)) == ("day_missing", [0, 0, 0, 2])
    assert (other["contestant_id"], other["state"]) == (second, "waiting_on_paper_day")


def test_the_missing_days_are_those_of_the_performance(season):
    _days(season, 110.0, 120.0, 130.0)[2].unlink()
    known = shared.read_season(season.ledger)
    rows, _left = performance_diagnostic._contestants(known, known["contestants"], False, 10**6)
    [found] = _direct(season)
    assert (found["state"], found["missing_session"]) == (rows[0].state, rows[0].missing_session)
    assert found["completed_days"] == rows[0].paper_days == 2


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
    assert (found["state"], _counts(found), len(listings)) == ("active", [2, 0, 0, 0], 2)


def test_real_paper_days_go_through_the_states(tmp_path, inputs, monkeypatch):
    desk = Desk(tmp_path, inputs)
    with contextlib.closing(desk.ledger):
        assert _direct(desk)[0]["state"] == "waiting_on_paper_day"
        desk.run(FIRST)
        [found] = _direct(desk)
        assert (found["state"], found["last_session"]) == ("active", FIRST)
        assert found["last_entry_session"] == FIRST and found["last_entry_at"]
        desk.crash(monkeypatch, "plan", SECOND)
        [found] = _direct(desk)
        assert (found["state"], _counts(found)) == ("waiting_on_paper_day", [1, 0, 1, 0])
        daily.abandon_paper_day(
            ledger=desk.ledger, contestant_id=desk.contestant, session=SECOND, reason="no open"
        )
        [found] = _direct(desk)
        assert (found["state"], _counts(found)) == ("abandoned", [1, 1, 0, 0])
        assert found["days_verified"] == 2


# -- bounds --------------------------------------------------------------------------------


def test_the_limits_are_those_of_the_other_diagnostics():
    assert diagnostic.MAX_TOTAL_BYTES == 128 * 1024 * 1024
    assert shared.MAX_DAY_BYTES <= diagnostic.SECOND_LOOK_BYTES < diagnostic.MAX_TOTAL_BYTES
    assert diagnostic.MAX_CONTESTANTS == performance_diagnostic.MAX_CONTESTANTS == 20
    assert diagnostic.MAX_DAYS == performance_diagnostic.MAX_DAYS


@pytest.mark.usefixtures("either_clock")
def test_the_route_keeps_a_part_of_the_budget_for_the_second_look(
    tmp_path, trading, season, monkeypatch
):
    _large(season, season.a, 4, 2_000)
    monkeypatch.setattr(diagnostic, "MAX_TOTAL_BYTES", 6_000)
    monkeypatch.setattr(diagnostic, "SECOND_LOOK_BYTES", 2_000)
    reads = _watched(monkeypatch)
    env, client = _instance(tmp_path)
    [found] = _read(client, _agent(env))["latest_paper_season"]["contestants"]
    assert (found["days_verified"], found["budget_reached"]) == (2, True)
    assert sum(size for _name, size in reads) == 4_000


def test_the_contestants_listed_are_bounded_and_the_gates_counted_for_all(
    tmp_path, trading, season, monkeypatch
):
    season.contestant("B", {**SETTINGS, "seed": 2})
    monkeypatch.setattr(diagnostic, "MAX_CONTESTANTS", 1)
    env, client = _instance(tmp_path)
    body = _read(client, _agent(env))
    found = body["latest_paper_season"]
    assert (found["contestants_total"], found["contestants_truncated"]) == (2, True)
    assert [row["contestant"] for row in found["contestants"]] == ["A"]
    counted = [body["promotion"][f"contestants_{name}"] for name in diagnostic.Status.__args__]
    assert sum(counted) == 2


@pytest.mark.parametrize("longest", [0, 1, 2])
@pytest.mark.usefixtures("either_clock")
def test_every_contestant_has_an_equal_share_and_every_count_is_whole(season, monkeypatch, longest):
    everyone = _three(season)
    for index, contestant in enumerate(everyone):
        _large(season, contestant, 6 if index == longest else 2, 2_000)
    reads = _watched(monkeypatch)
    for index, row in enumerate(_direct(season, budget=12_000)):  # a share is two files
        most = index == longest
        assert (row["state"], row["completed_days"]) == ("active", 6 if most else 2)
        assert row["days_verified"] == 2
        assert row["verification_truncated"] is row["budget_reached"] is most
    assert sum(size for _name, size in reads) == 12_000
    # What the others do not need goes to the longest one.
    assert [row["budget_reached"] for row in _direct(season, budget=20_000)] == [False] * 3


def test_a_latest_day_that_does_not_fit_leaves_the_condition_open_but_not_the_counts(season):
    first, second, _third = _three(season)
    _large(season, first, 1, 9_000)
    _large(season, second, 2, 2_000)
    large, other, _new = _direct(season, budget=5_000, owner=True)
    assert (large["state"], _counts(large)) == ("not_read", [1, 0, 0, 0])
    assert large["budget_reached"] is large["verification_truncated"] is True
    assert (large["days_verified"], large["record_digest"]) == (0, None)
    assert (other["state"], other["days_verified"]) == ("active", 2)


@pytest.mark.usefixtures("either_clock")
def test_abandoned_files_share_the_budget_and_pending_ones_are_never_read(season, monkeypatch):
    _day(season, 110.0)
    size = _give_up(season, season.days[1]).stat().st_size
    _pending(season, season.days[2])
    reads = _watched(monkeypatch)
    [found] = _direct(season, budget=size)
    assert reads == [(f"{season.days[1]}.abandoned.json", size)]
    assert (_counts(found), found["budget_reached"]) == ([1, 1, 1, 0], True)


@pytest.mark.usefixtures("either_clock")
def test_no_more_days_than_the_limit_are_read_the_newest_first(season, monkeypatch):
    _days(season, 110.0, 90.0, 95.0)
    monkeypatch.setattr(diagnostic, "MAX_DAYS", 2)
    reads = _watched(monkeypatch)
    [found] = _direct(season)
    assert [name for name, _size in reads] == [f"{season.days[i]}.json" for i in (2, 1)]
    assert (found["state"], found["completed_days"], found["days_verified"]) == ("active", 3, 2)
    assert found["verification_truncated"] is True and found["budget_reached"] is False


# -- files that cannot be trusted ----------------------------------------------------------


@pytest.mark.parametrize("index", [0, 1, 2])
@pytest.mark.parametrize("content", [None, b"[]", b""])
def test_a_damaged_contestant_does_not_break_the_others(season, content, index):
    _first, second, _third = _three(season)
    paths = _days(season, 110.0, 120.0, 130.0)
    _days(season, 90.0, contestant=second)
    edited = paths[index].read_bytes().replace(b'"cash":', b'"cash":1')
    paths[index].write_bytes(edited if content is None else content)
    damaged, sound, new = _direct(season, owner=True)
    _assert_damaged(damaged, "day_record_damaged", season.days[index])
    assert (sound["state"], _counts(sound)) == ("active", [1, 0, 0, 0])
    assert new["state"] == "waiting_on_paper_day"
    assert damaged["promotion"]["gates"]  # the gates are the ledger's


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"mode": "live"}, "day_record_damaged"),
        ({"season_id": "s2"}, "day_record_foreign"),
        ({"contestant_id": "0" * 64}, "day_record_foreign"),
    ],
)
@pytest.mark.parametrize("kind", ["completed", "abandoned"])
def test_a_sound_file_that_is_not_such_a_day_is_a_problem(season, changes, problem, kind):
    if kind == "completed":
        _day(season, 110.0, **changes)
    else:
        _give_up(season, season.days[0], **changes)
    _assert_damaged(_direct(season)[0], problem, season.days[0])


def test_an_abandoned_day_without_a_reason_is_a_problem(season):
    _give_up(season, season.days[0], reason="")
    _assert_damaged(_direct(season)[0], "day_record_damaged", season.days[0])


@pytest.mark.parametrize("gone", [0, 1])
def test_a_day_file_that_was_removed_breaks_the_chain(season, gone):
    _days(season, 110.0, 50.0, 120.0)[gone].unlink()
    _assert_damaged(_direct(season)[0], "day_chain_broken", season.days[gone + 1])


def test_a_day_that_is_both_finished_and_abandoned_is_a_problem(season):
    _day(season, 110.0)
    _give_up(season, season.days[0], commit=False)
    _assert_damaged(_direct(season)[0], "day_record_damaged", season.days[0])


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
    shutil.rmtree(_folder(season))
    _folder(season).symlink_to(tmp_path)
    _assert_damaged(_direct(season)[0], "day_folder_unreadable", None)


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
    first, other, _new = _read(client, headers)["latest_paper_season"]["contestants"]
    assert (first["state"], first["completed_days"], len(looks)) == ("active", 2, 2)
    assert other["state"] == "active" and len(reads) == 3  # the other one is not read again
    _give_up(season, season.days[2], commit=False)
    first, other, _new = _read(client, headers)["latest_paper_season"]["contestants"]
    _assert_damaged(first, "day_not_committed", season.days[2])
    assert other["state"] == "active" and len(looks) == 4


def test_a_damaged_ledger_shows_no_contestant_and_decides_nothing(tmp_path, trading, season):
    _day(season, 110.0)
    season.ledger.close()
    season.ledger.path.write_bytes(b"not a database" * 100)
    env, client = _instance(tmp_path)
    body = _read(client, _agent(env))
    found = body["latest_paper_season"]
    assert (found["state"], found["problem"]) == ("refused", "ledger_unreadable")
    assert (found["unreadable_seasons"], found["contestants"]) == (1, [])
    assert found["contestants_total"] is body["promotion"]["contestants_eligible"] is None
    assert "refused" in [reason["code"] for reason in body["promotion"]["reasons"]]


# -- promotion -----------------------------------------------------------------------------


def _assert_disabled(body):
    rows = body["latest_paper_season"]["contestants"]
    assert body["live_execution"]["status"] == "disabled"
    assert body["live_approval"]["state"] == "none"
    for promotion in (body["promotion"], *(row["promotion"] for row in rows)):
        assert promotion["live_promotion"]["state"] == "disabled"
        assert promotion["live_promotion"]["detail"].startswith("Live promotion is disabled.")


def test_an_eligible_contestant_still_has_live_promotion_disabled(tmp_path, trading, monkeypatch):
    season, primary = _scored_season(tmp_path)
    _passing(season, primary)
    season.ledger.close()
    monkeypatch.setattr(SeasonLedger, "now", lambda _self: "2030-01-02T22:00:00+00:00")
    env, client = _instance(tmp_path)
    headers = _agent(env)
    _locked(env, monkeypatch)
    body = _read(client, headers)
    _assert_disabled(body)
    assert (body["promotion"]["state"], body["promotion"]["reasons"]) == ("eligible", [])
    assert "Live promotion is disabled" in body["promotion"]["summary"]
    first, other = body["latest_paper_season"]["contestants"]  # in the order they joined
    assert (other["contestant_id"], other["promotion"]["state"]) == (primary, "eligible")
    assert other["promotion"]["reasons"] == []
    blocked = first["promotion"]
    assert blocked["state"] == "blocked"
    assert blocked["reasons"][0] == {
        "effect": "blocks",
        "code": "primary_comparison",
        "detail": "Another contestant is the season's primary comparison.",
    }
    assert {r["effect"] for r in blocked["reasons"][1:]} == {"unknown"}  # without a record
    # The same gates, states and reasons as the promotion readiness gives.
    ready = client.get(PROMOTION_READINESS_PATH, headers=headers).json()
    gates = {c["contestant_id"]: c for c in ready["latest_paper_season"]["contestants"]}
    for row in (first, other):
        assert tuple(gate["gate"] for gate in row["promotion"]["gates"]) == GATES
        assert row["promotion"]["gates"] == gates[row["contestant_id"]]["gates"]
        assert row["promotion"]["state"] == gates[row["contestant_id"]]["state"]
    for name in ("state", "reasons"):
        assert body["promotion"][name] == ready["promotion"][name]
    for name in ("eligible", "blocked", "not_determined"):
        count = f"contestants_{name}"
        assert body["promotion"][count] == ready["latest_paper_season"][count]


def test_without_a_locked_plan_a_contestant_that_passes_its_gates_says_why_it_is_blocked(
    tmp_path, trading, monkeypatch
):
    season, primary = _scored_season(tmp_path)
    _passing(season, primary)
    season.ledger.close()
    monkeypatch.setattr(SeasonLedger, "now", lambda _self: "2030-01-02T22:00:00+00:00")
    env, client = _instance(tmp_path)
    _configure(env, {"mode": "data_only"})
    body = _read(client, _agent(env))
    _assert_disabled(body)
    _first, other = body["latest_paper_season"]["contestants"]
    assert other["contestant_id"] == primary and other["promotion"]["state"] == "blocked"
    assert [reason["code"] for reason in other["promotion"]["reasons"]] == ["data_only"]
    assert body["promotion"]["contestants_eligible"] == 0


# -- the route -----------------------------------------------------------------------------


def test_no_runs_and_no_data_are_stated(tmp_path, trading):
    env, client = _instance(tmp_path)
    _configure(env, {"mode": "data_only"})
    body = _read(client, _agent(env), mode="dry_run")
    found = body["latest_paper_season"]
    assert (found["state"], found["contestants"]) == ("no_paper_runs", [])
    assert found["contestants_total"] is body["promotion"]["contestants_blocked"] is None
    assert body["mode"] == "dry_run"
    assert (body["posture"]["state"], body["posture"]["execution"]) == ("data_only", "paper_only")
    codes = [reason["code"] for reason in body["promotion"]["reasons"]]
    assert (body["promotion"]["state"], codes) == ("blocked", ["data_only", "no_paper_runs"])
    _assert_disabled(body)


def test_the_digest_is_shown_to_the_owner_only(tmp_path, trading, season):
    digest = json.loads(_day(season, 110.0).read_bytes())["record_digest"]
    abandoned = json.loads(_give_up(season, season.days[1]).read_bytes())
    env, client = _instance(tmp_path)
    answer = client.get(PATH, headers=_owner(env))
    [owner] = answer.json()["latest_paper_season"]["contestants"]
    text = client.get(PATH, headers=_agent(env)).text
    [agent] = json.loads(text)["latest_paper_season"]["contestants"]
    assert owner["record_digest"] == digest and digest not in text
    assert agent == {**owner, "record_digest": None}
    for private in (abandoned["reason"], abandoned["record_digest"]):  # not part of this answer
        assert private not in text and private not in answer.text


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
    assert [row["state"] for row in found] == ["active", "waiting_on_paper_day"]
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


def test_the_route_is_declared_and_has_no_tool_or_command():
    text = (ROOT / "packages/tessera-trading/pyproject.toml").read_text(encoding="utf-8")
    declared = tomllib.loads(text)["project"]["entry-points"]
    value = "tessera_trading.contestants_surfaces:build_router"
    assert declared["tessera.trading.routers"]["contestants"] == value
    for group in ("tessera.trading.mcp_tools", "tessera.trading.cli"):
        assert not {"contestants", "performance"} & set(declared[group])
