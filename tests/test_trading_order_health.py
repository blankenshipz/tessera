"""The read-only paper order and execution health diagnostic. Everything is synthetic."""

from __future__ import annotations

import contextlib
import json
import os
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from tessera_trading import _paper_seasons as shared
from tessera_trading import order_health as diagnostic
from tessera_trading.order_health_surfaces import ORDER_HEALTH_PATH as PATH
from tessera_trading_book import GuardLimits
from tessera_trading_strategy import daily
from tessera_trading_tournament import paper
from test_trading_performance import either_clock
from test_trading_promotion_readiness import _configure
from test_trading_risk_regime import _owner
from test_trading_strategy_daily import FIRST, SECOND, THIRD, Desk, inputs
from test_trading_summary import _agent, _dump, _files, _instance, trading
from test_trading_tournament_commitments import SETTINGS, Season

from tessera_control.api import create_app

__all__ = ["either_clock", "inputs", "trading"]  # the shared fixtures

NOT_RECORDED = ("skipped", "blocked", "rejected")
RECORDED = ("submitted", "filled", "partially_filled", "unfilled", "buys", "sells")
FIGURES = (
    "paper_days",
    "days_without_orders",
    "last_session",
    "last_fill_session",
    "unfinished_session",
    "synthetic",
    "guard_trimmed_days",
    "guard_interventions",
    "abandoned_days",
    "record_digest",
)
REASON = "the cut was lost"


def _read(client, headers, **params):
    answer = client.get(PATH, headers=headers, params=params)
    assert answer.status_code == 200, answer.text
    diagnostic.OrderHealthOut.model_validate(answer.json())
    return answer.json()


def _contestants(tmp_path, *, owner=False):
    env, client = _instance(tmp_path)
    found = _read(client, _owner(env) if owner else _agent(env))["latest_paper_season"]
    assert found["state"] == "ok"
    return found["contestants"]


def _direct(season, *, owner=False):
    """The same rows without an instance and its app, for the many cases that need neither."""
    known = shared.read_season(season.ledger)
    rows, _left = diagnostic._contestants(
        known, known["contestants"], owner, diagnostic.MAX_TOTAL_BYTES
    )
    return [json.loads(row.model_dump_json()) for row in rows]


def _order(name, side="buy", quantity=2.0, filled=None, **changes):
    filled = quantity if filled is None else filled
    order = {
        "order_id": f"plan:{name}",
        "plan_id": "plan",
        "name": name,
        "side": side,
        "quantity": quantity,
        "filled_quantity": filled,
        "source": "paper_simulated",
        **({"fill_price": 10.0} if filled else {}),
        **changes,
    }
    return {key: value for key, value in order.items() if value is not ...}


def _write(season, contestant, name, body):
    folder = season.root / "tournament/s1/paper-days" / contestant
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(daily._sealed(body))
    return path


def _day(season, orders, *, session=None, contestant=None, commit=True, guard=..., **changes):
    """Commit an entry and write a sealed day file with these orders, as a paper day leaves it."""
    contestant, session = contestant or season.a, session or season.days[0]
    if commit:
        season.commit(contestant, session)
    guard = {"trimmed": False, "interventions": []} if guard is ... else guard
    count = len(orders) if isinstance(orders, list) else 0
    stages = [
        *([] if guard is None else [{"stage": "guard", "output": guard}]),
        {"stage": "paper_fill", "output": {"execution": {"orders": orders}}},
        {"stage": "reconcile", "output": {"orders": count}},
    ]
    body = {
        "format": daily.DAY_FORMAT,
        "status": "completed",
        "mode": "paper",
        "synthetic": True,
        "season_id": "s1",
        "contestant_id": contestant,
        "session": session,
        "fill_session": (date.fromisoformat(session) + timedelta(days=1)).isoformat(),
        "stages": stages,
        **changes,
    }
    return _write(season, contestant, f"{session}.json", body)


def _given_up(season, session, *, contestant=None, **changes):
    contestant = contestant or season.a
    season.commit(contestant, session)
    body = {
        "format": daily.ABANDONED_FORMAT,
        "status": "abandoned",
        "mode": "paper",
        "season_id": "s1",
        "contestant_id": contestant,
        "session": session,
        "reason": REASON,
        **changes,
    }
    return _write(season, contestant, f"{session}.abandoned.json", body)


@pytest.fixture
def season(tmp_path):
    made = Season(tmp_path / "data", days=8)
    with contextlib.closing(made.ledger):
        yield made


def _assert_no_figures(found):
    assert {found[name] for name in FIGURES} == {None}
    assert set(found["orders"].values()) == {None}
    assert found["recent_abandoned"] == []


def _assert_damaged(found, problem, session):
    assert (found["state"], found["problem"]) == ("damaged", problem)
    assert found["problem_session"] == session
    _assert_no_figures(found)


# -- counts --------------------------------------------------------------------------------


def test_the_formats_are_those_that_the_writers_use():
    assert diagnostic.DAY_FORMAT == daily.DAY_FORMAT
    assert diagnostic.ABANDONED_FORMAT == daily.ABANDONED_FORMAT
    assert diagnostic.SOURCE == paper.SOURCE


def test_real_paper_days_are_counted_from_the_orders_they_recorded(tmp_path, trading, inputs):
    desk = Desk(tmp_path, inputs)
    with contextlib.closing(desk.ledger):
        limits = GuardLimits(max_position_weight=0.1, max_gross=0.6)
        records = [desk.run(day, guard_limits=limits).record for day in (FIRST, SECOND)]
    [found] = _contestants(tmp_path, owner=True)

    outputs = [{s["stage"]: s["output"] for s in record["stages"]} for record in records]
    orders = [order for out in outputs for order in out["paper_fill"]["execution"]["orders"]]
    sides = [order["side"] for order in orders]
    assert orders and all(o["filled_quantity"] == o["quantity"] for o in orders)
    assert (found["state"], found["problem"]) == ("recorded", None)
    assert (found["contestant_id"], found["contestant"]) == (desk.contestant, "A")
    assert found["orders"] == {
        "submitted": len(orders),
        "filled": len(orders),
        "partially_filled": 0,
        "unfilled": 0,
        "buys": sides.count("buy"),
        "sells": sides.count("sell"),
        **dict.fromkeys(NOT_RECORDED),
    }
    assert found["orders"]["submitted"] == sum(out["reconcile"]["orders"] for out in outputs)
    assert (found["paper_days"], found["paper_days_truncated"]) == (2, False)
    assert (found["last_session"], found["last_fill_session"]) == (SECOND, THIRD)
    assert found["guard_trimmed_days"] == sum(out["guard"]["trimmed"] for out in outputs) > 0
    made = sum(len(out["guard"]["interventions"]) for out in outputs)
    assert found["guard_interventions"] == made > 0
    assert found["synthetic"] is True and found["abandoned_days"] == 0
    assert found["record_digest"] == records[-1]["record_digest"]


def test_a_real_abandoned_day_is_counted_with_its_reason(tmp_path, trading, inputs, monkeypatch):
    desk = Desk(tmp_path, inputs)
    with contextlib.closing(desk.ledger):
        desk.crash(monkeypatch, "plan")
        done = daily.abandon_paper_day(
            ledger=desk.ledger, contestant_id=desk.contestant, session=FIRST, reason=REASON
        )
    [found] = _contestants(tmp_path, owner=True)
    assert (found["state"], found["paper_days"], found["abandoned_days"]) == ("no_paper_days", 0, 1)
    assert found["recent_abandoned"] == [
        {
            "session": FIRST,
            "reason": REASON,
            "reason_truncated": False,
            "record_digest": done.record["record_digest"],
        }
    ]
    assert set(found["orders"].values()) == {None} and found["unfinished_session"] is None


def test_full_partial_and_missing_fills_are_told_apart(season):
    first, second, third = season.days[:3]
    _day(
        season,
        [
            _order("N01", quantity=3.0, filled=3.0 * (1 - 1e-12)),  # float rounding only
            _order("N02", "sell"),
            _order("N03", quantity=3.0, filled=1.0),
            _order("N04", "sell", filled=0.0),
        ],
        guard={"trimmed": True, "interventions": [{}, {}]},
    )
    _day(season, [_order("N01", "sell")], session=second)
    _day(season, [_order("N01", filled=0.0)], session=third)
    [found] = _direct(season)
    counts = [found["orders"][name] for name in RECORDED]
    assert counts == [6, 3, 1, 2, 3, 3]
    assert {found["orders"][name] for name in NOT_RECORDED} == {None}
    assert (found["paper_days"], found["days_without_orders"]) == (3, 0)
    # Nothing was filled in the newest day's fill session.
    assert (found["last_session"], found["last_fill_session"]) == (third, third)
    assert (found["guard_trimmed_days"], found["guard_interventions"]) == (1, 2)


def test_days_without_orders_are_empty_and_not_unknown(tmp_path, trading, season):
    _day(season, [])
    [found] = _contestants(tmp_path)
    assert found["state"] == "recorded"
    assert [found["orders"][name] for name in RECORDED] == [0] * 6
    assert {found["orders"][name] for name in NOT_RECORDED} == {None}
    assert (found["paper_days"], found["days_without_orders"]) == (1, 1)
    assert (found["last_session"], found["last_fill_session"]) == (season.days[0], None)
    assert (found["guard_trimmed_days"], found["guard_interventions"]) == (0, 0)


def test_what_a_day_does_not_say_about_its_guard_is_null(season):
    _day(season, [])
    _day(season, [], session=season.days[1], guard=None)
    [found] = _direct(season)
    assert (found["state"], found["orders"]["submitted"]) == ("recorded", 0)
    assert found["guard_trimmed_days"] is found["guard_interventions"] is None


def test_contestants_are_kept_apart_and_never_added_up(tmp_path, trading, season):
    other = season.contestant("B", {**SETTINGS, "seed": 2})
    third = season.contestant("C", {**SETTINGS, "seed": 3})
    _day(season, [_order("N01"), _order("N02")])
    _day(season, [_order("N01")], contestant=other)
    env, client = _instance(tmp_path)
    found = _read(client, _agent(env))["latest_paper_season"]
    assert [
        (row["contestant_id"], row["contestant"], row["state"], row["orders"]["submitted"])
        for row in found["contestants"]
    ] == [
        (season.a, "A", "recorded", 2),
        (other, "B", "recorded", 1),
        (third, "C", "no_paper_days", None),
    ]
    assert (found["contestants_total"], found["contestants_truncated"]) == (3, False)
    assert not [name for name in found if "order" in name or "fill" in name]


def test_a_contestant_without_paper_days_has_no_counts(season):
    [found] = _direct(season)
    assert (found["state"], found["problem"]) == ("no_paper_days", None)
    assert (found["paper_days"], found["abandoned_days"]) == (0, 0)
    assert set(found["orders"].values()) == {None}
    assert found["last_session"] is found["guard_trimmed_days"] is None


def test_a_day_that_was_started_and_not_finished_is_named(season):
    folder = _day(season, []).parent
    (folder / f"{season.days[1]}.pending.json").write_text("{}")
    [found] = _direct(season)
    assert (found["state"], found["paper_days"]) == ("recorded", 1)
    assert found["unfinished_session"] == season.days[1]


def test_no_field_claims_a_latency_or_the_time_of_an_order():
    for model in (
        diagnostic.OrderCountsOut,
        diagnostic.ContestantOrdersOut,
        diagnostic.AbandonedDayOut,
    ):
        for name in model.model_fields:
            assert "latency" not in name and not name.endswith("_at"), name


# -- bounds --------------------------------------------------------------------------------


def test_the_days_and_contestants_read_are_bounded_and_say_so(
    tmp_path, trading, season, monkeypatch
):
    season.contestant("B", {**SETTINGS, "seed": 2})
    for session in season.days[:3]:
        _day(season, [_order("N01")], session=session)
    monkeypatch.setattr(diagnostic, "MAX_CONTESTANTS", 1)
    monkeypatch.setattr(diagnostic, "MAX_DAYS", 2)
    env, client = _instance(tmp_path)
    headers = _agent(env)

    def read():
        found = _read(client, headers)["latest_paper_season"]
        assert (found["contestants_total"], found["contestants_truncated"]) == (2, True)
        [row] = found["contestants"]
        return row

    row = read()
    assert (row["paper_days"], row["paper_days_truncated"]) == (2, True)
    assert (row["orders"]["submitted"], row["last_session"]) == (2, season.days[2])
    monkeypatch.setattr(diagnostic, "MAX_DAYS", 3)
    row = read()
    assert (row["paper_days"], row["paper_days_truncated"]) == (3, False)
    monkeypatch.setattr(diagnostic, "MAX_READ_BYTES", 1)  # the newest is always read
    row = read()
    assert (row["paper_days"], row["paper_days_truncated"]) == (1, True)
    monkeypatch.setattr(diagnostic, "MAX_ORDERS", 0)
    _assert_damaged(read(), "day_orders_too_many", season.days[2])
    monkeypatch.setattr(shared, "MAX_DAY_BYTES", 100)
    _assert_damaged(read(), "day_file_too_large", season.days[2])
    monkeypatch.setattr(shared, "MAX_DAY_ENTRIES", 0)
    _assert_damaged(read(), "day_folder_too_large", None)


def test_the_newest_abandoned_days_are_listed_and_all_that_are_read_counted(
    tmp_path, trading, season, monkeypatch
):
    long = "x" * (diagnostic.MAX_REASON + 1)
    for session in season.days[:6]:
        _given_up(season, session)
    _given_up(season, season.days[6], reason=long)
    env, client = _instance(tmp_path)
    headers = _owner(env)
    [found] = _read(client, headers)["latest_paper_season"]["contestants"]
    assert (found["abandoned_days"], found["abandoned_days_truncated"]) == (7, False)
    listed = [day["session"] for day in found["recent_abandoned"]]
    assert listed == season.days[6:1:-1] and len(listed) == diagnostic.MAX_ABANDONED_LISTED
    newest = found["recent_abandoned"][0]
    assert (newest["reason"], newest["reason_truncated"]) == (long[:-1], True)
    monkeypatch.setattr(diagnostic, "MAX_DAYS", 3)
    [found] = _read(client, headers)["latest_paper_season"]["contestants"]
    assert (found["abandoned_days"], found["abandoned_days_truncated"]) == (3, True)


def _three(season):
    return [
        season.a,
        *(season.contestant(n, {**SETTINGS, "seed": i}) for i, n in ((2, "B"), (3, "C"))),
    ]


def _large(season, contestant, session, size, **changes):
    """A paper day with one order whose file has exactly ``size`` bytes."""
    empty = _day(season, [_order("N01")], contestant=contestant, session=session, pad="", **changes)
    pad = "x" * (size - empty.stat().st_size)
    path = _day(
        season, [_order("N01")], contestant=contestant, session=session, pad=pad, commit=False
    )
    assert path.stat().st_size == size


def _watched(monkeypatch):
    """``(contestant, file, bytes)`` of every day file that is used, once for each use, whether it
    is read from the disk or its record is in memory. A look that finds no record is not one."""
    reads, look, opened = [], shared._day_file, {}
    open_days = diagnostic.open_day_folder

    def open_day_folder(season, ident):
        folder = open_days(season, ident)
        opened[folder] = ident
        return folder

    def day_file(folder, name, size, **options):
        found = look(folder, name, size, **options)
        if found is not None:
            reads.append((opened[folder], name, len(found)))
        return found

    monkeypatch.setattr(diagnostic, "open_day_folder", open_day_folder)
    monkeypatch.setattr(shared, "_day_file", day_file)
    return reads


def _budget(monkeypatch, first, second=0):
    monkeypatch.setattr(diagnostic, "MAX_TOTAL_BYTES", first + second)
    monkeypatch.setattr(diagnostic, "SECOND_LOOK_BYTES", second)


def test_the_second_look_always_has_room_for_one_file():
    assert shared.MAX_DAY_BYTES <= diagnostic.SECOND_LOOK_BYTES < diagnostic.MAX_TOTAL_BYTES


@pytest.mark.usefixtures("either_clock")
def test_all_contestants_share_one_limit_equally(tmp_path, trading, season, monkeypatch):
    everyone = _three(season)
    for session in season.days[:4]:
        for contestant in everyone:
            _large(season, contestant, session, 2_000)
    _budget(monkeypatch, 13_000)  # six files, and a part of a seventh that must not be read
    reads = _watched(monkeypatch)
    found = _contestants(tmp_path)
    assert sum(size for *_about, size in reads) == 12_000
    assert [row["contestant_id"] for row in found] == everyone
    for row in found:
        assert (row["state"], row["paper_days"], row["paper_days_truncated"]) == (
            "recorded",
            2,
            True,
        )
        assert (row["orders"]["submitted"], row["last_session"]) == (2, season.days[3])


@pytest.mark.usefixtures("either_clock")
def test_what_one_contestant_does_not_need_goes_to_the_others(season, monkeypatch):
    first, second, third = _three(season)
    _large(season, second, season.days[0], 2_000)
    _given_up(season, season.days[0], contestant=third)
    for session in season.days[:4]:
        _large(season, first, session, 5_000)
    monkeypatch.setattr(diagnostic, "MAX_TOTAL_BYTES", 18_000)
    reads = _watched(monkeypatch)
    found = _direct(season)
    assert sum(size for *_about, size in reads) <= 18_000
    days = [(row["state"], row["paper_days"], row["paper_days_truncated"]) for row in found]
    assert days == [("recorded", 3, True), ("recorded", 1, False), ("no_paper_days", 0, False)]
    assert (found[2]["abandoned_days"], found[2]["abandoned_days_truncated"]) == (1, False)


def test_days_that_the_limit_leaves_out_are_never_reported_as_none(season, monkeypatch):
    first, second, _third = _three(season)
    _given_up(season, season.days[0], contestant=first, reason="x" * 9_000)
    _large(season, second, season.days[0], 2_000)
    _large(season, first, season.days[1], 1_500)  # would fit, but is not the newest
    _large(season, first, season.days[2], 9_000)
    monkeypatch.setattr(diagnostic, "MAX_TOTAL_BYTES", 8_000)
    left_out, sound, empty = _direct(season, owner=True)
    assert (left_out["state"], left_out["problem"]) == ("not_read", None)
    _assert_no_figures(left_out)
    assert left_out["paper_days_truncated"] is left_out["abandoned_days_truncated"] is True
    assert (sound["state"], sound["paper_days"], sound["paper_days_truncated"]) == (
        "recorded",
        1,
        False,
    )
    assert (empty["state"], empty["paper_days"], empty["abandoned_days"]) == ("no_paper_days", 0, 0)
    assert empty["paper_days_truncated"] is empty["abandoned_days_truncated"] is False


def test_a_file_that_grows_after_it_was_measured_is_not_read_on(season, monkeypatch):
    _day(season, [])
    real = os.stat

    def smaller(*args, **kwargs):
        found = real(*args, **kwargs)
        if kwargs.get("dir_fd") is None:
            return found
        return os.stat_result([*found[:6], found.st_size - 9, *found[7:10]])

    monkeypatch.setattr(diagnostic.os, "stat", smaller)
    [found] = _direct(season)
    _assert_damaged(found, "day_file_unreadable", season.days[0])


# -- files that cannot be trusted ----------------------------------------------------------


def _edited(path):
    path.write_bytes(path.read_bytes().replace(b'"side":"buy"', b'"side":"sell"'))


@pytest.mark.parametrize(
    "spoil", [_edited, lambda path: path.write_bytes(b"[]"), lambda path: path.write_bytes(b"")]
)
@pytest.mark.parametrize("index", [0, 1])
def test_any_damaged_day_leaves_the_contestant_without_counts(season, spoil, index):
    other = season.contestant("B", {**SETTINGS, "seed": 2})
    paths = [_day(season, [_order("N01")], session=session) for session in season.days[:2]]
    _day(season, [_order("N01")], contestant=other, session=season.days[1])
    spoil(paths[index])
    damaged, sound = _direct(season, owner=True)
    _assert_damaged(damaged, "day_record_damaged", season.days[index])
    assert (sound["state"], sound["orders"]["submitted"]) == ("recorded", 1)


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"mode": "live"}, "day_record_damaged"),
        ({"format": daily.ABANDONED_FORMAT}, "day_record_damaged"),
        ({"season_id": "s2"}, "day_record_foreign"),
        ({"contestant_id": "0" * 64}, "day_record_foreign"),
        ({"stages": None}, "day_orders_invalid"),
        ({"stages": []}, "day_orders_invalid"),
        ({"stages": [None]}, "day_orders_invalid"),
        ({"stages": [{"stage": [], "output": {}}]}, "day_orders_invalid"),
        ({"stages": [{"stage": "paper_fill", "output": []}]}, "day_orders_invalid"),
        ({"stages": [{"stage": "guard", "output": {}}] * 2}, "day_orders_invalid"),
        ({"fill_session": None}, "day_orders_invalid"),
        ({"fill_session": "later"}, "day_orders_invalid"),
        ({"fill_session": "2030-01-01"}, "day_orders_invalid"),
        ({"guard": {"trimmed": 1, "interventions": []}}, "day_orders_invalid"),
        ({"guard": {"trimmed": True, "interventions": 3}}, "day_orders_invalid"),
    ],
)
def test_a_sound_file_that_is_not_such_a_day_is_a_problem(season, changes, problem):
    _day(season, [], **changes)
    [found] = _direct(season)
    _assert_damaged(found, problem, season.days[0])


@pytest.mark.parametrize(
    "orders",
    [
        None,
        {},
        [None],
        ["order"],
        [_order("N01", quantity="2")],
        [_order("N01", quantity=True)],
        [_order("N01", quantity=0.0)],
        [_order("N01", quantity=10**400)],  # reads back as a number that no float holds
        [_order("N01", filled=-1.0)],
        [_order("N01", filled=2.1)],
        [_order("N01", filled_quantity=...)],
        [_order("N01", filled_quantity=None)],
        [_order("N01", fill_price=...)],
        [_order("N01", fill_price=0.0)],
        [_order("N01", filled=0.0, fill_price=10.0)],
        [_order("N01", side="short")],
        [_order("N01", side=["buy"])],
        [_order("N01", source="broker_paper")],
        [_order("")],
        [_order("\ud800")],
        [_order("N01", plan_id=...)],
        [_order("N01", order_id={})],
        [_order("N01"), _order("N01")],
    ],
)
def test_a_malformed_order_makes_the_day_damaged(season, orders):
    _day(season, orders)
    [found] = _direct(season)
    _assert_damaged(found, "day_orders_invalid", season.days[0])


def test_a_malformed_day_is_an_answer_of_the_route_and_not_an_error(tmp_path, trading, season):
    other = season.contestant("B", {**SETTINGS, "seed": 2})
    _day(season, [_order("\ud800", quantity=10**400)])
    _day(season, [_order("N01")], contestant=other)
    damaged, sound = _contestants(tmp_path)
    _assert_damaged(damaged, "day_orders_invalid", season.days[0])
    assert (sound["state"], sound["orders"]["submitted"]) == ("recorded", 1)


def test_a_number_that_is_not_finite_is_not_a_record(season):
    path = _day(season, [_order("N01")])
    path.write_bytes(path.read_bytes().replace(b'"quantity":2.0', b'"quantity":NaN'))
    [found] = _direct(season)
    _assert_damaged(found, "day_record_damaged", season.days[0])


def test_orders_that_are_not_as_many_as_the_day_counted_are_a_problem(season):
    stages = [
        {"stage": "paper_fill", "output": {"execution": {"orders": [_order("N01")]}}},
        {"stage": "reconcile", "output": {"orders": 2}},
    ]
    _day(season, [], stages=stages)
    [found] = _direct(season)
    _assert_damaged(found, "day_orders_invalid", season.days[0])


@pytest.mark.parametrize("changes", [{"reason": None}, {"reason": ""}, {"status": "completed"}])
def test_a_damaged_abandoned_day_is_a_problem_too(season, changes):
    _day(season, [_order("N01")])
    _given_up(season, season.days[1], **changes)
    [found] = _direct(season)
    _assert_damaged(found, "day_record_damaged", season.days[1])


def test_a_day_that_is_both_finished_and_abandoned_is_a_problem(season):
    _given_up(season, season.days[0])
    _day(season, [], commit=False)
    [found] = _direct(season)
    _assert_damaged(found, "day_record_damaged", season.days[0])


def test_a_day_the_ledger_does_not_know_is_a_problem_after_a_second_look(
    tmp_path, trading, season, monkeypatch
):
    _day(season, [_order("N01")])
    env, client = _instance(tmp_path)
    headers = _agent(env)
    read, looks = diagnostic.latest_season, []

    def latest_season(*args):
        found = read(*args)
        looks.append(found)
        if len(looks) == 1:  # as if the day finished after this look
            found[2]["committed"].clear()
        return found

    monkeypatch.setattr(diagnostic, "latest_season", latest_season)
    [found] = _read(client, headers)["latest_paper_season"]["contestants"]
    assert (found["state"], found["orders"]["submitted"], len(looks)) == ("recorded", 1, 2)
    _day(season, [], session=season.days[1], commit=False)
    [found] = _read(client, headers)["latest_paper_season"]["contestants"]
    _assert_damaged(found, "day_not_committed", season.days[1])
    assert len(looks) == 4


def _late(monkeypatch, change):
    """Change what the first look at the ledger finds."""
    read, looks = diagnostic.latest_season, []

    def latest_season(*args):
        found = read(*args)
        looks.append(found)
        if len(looks) == 1:
            change(found[2])
        return found

    monkeypatch.setattr(diagnostic, "latest_season", latest_season)
    return looks


@pytest.mark.usefixtures("either_clock")
def test_the_second_look_reads_only_the_contestants_it_can_change(
    tmp_path, trading, season, monkeypatch
):
    everyone = _three(season)
    for session in season.days[:2]:
        for contestant in everyone:
            _large(season, contestant, session, 2_000)
    late = (everyone[1], season.days[1])
    looks = _late(monkeypatch, lambda found: found["committed"].remove(late))
    # The first look has room for five files. Its limit does not fall on the one that is read again.
    _budget(monkeypatch, 10_000, 4_000)
    reads = _watched(monkeypatch)
    found = _contestants(tmp_path)
    assert len(looks) == 2
    assert [row["contestant_id"] for row in found] == everyone
    assert [(row["state"], row["orders"]["submitted"]) for row in found] == [("recorded", 2)] * 3
    names = [(who, name) for who, name, _size in reads]
    assert sorted(names[-2:]) == [(everyone[1], f"{day}.json") for day in season.days[:2]]
    assert [names.count((who, f"{season.days[1]}.json")) for who in everyone] == [1, 2, 1]
    assert sum(size for *_about, size in reads) == 14_000


@pytest.mark.usefixtures("either_clock")
def test_both_looks_share_one_limit(tmp_path, trading, season, monkeypatch):
    everyone = _three(season)
    for session in season.days[:3]:
        for contestant in everyone:
            _large(season, contestant, session, 2_000)
    for contestant in everyone[:2]:
        _day(season, [], contestant=contestant, session=season.days[3], commit=False)
    _budget(monkeypatch, 7_000, 2_000)
    reads = _watched(monkeypatch)
    first, second, third = _contestants(tmp_path)
    assert sum(size for *_about, size in reads) <= 9_000
    for row in (first, second):
        _assert_damaged(row, "day_not_committed", season.days[3])
    assert (third["state"], third["paper_days_truncated"]) == ("recorded", True)


@pytest.mark.parametrize("change", ["season", "entries"])
@pytest.mark.usefixtures("either_clock")
def test_nothing_is_kept_when_the_ledger_is_another_one(
    tmp_path, trading, season, monkeypatch, change
):
    everyone = _three(season)
    for contestant in everyone:
        _large(season, contestant, season.days[0], 2_000)
    others = {(everyone[0], season.days[5])} if change == "entries" else set()

    def earlier(found):
        found["committed"].remove((everyone[1], season.days[0]))
        found["committed"] |= others  # an entry that the second look no longer finds
        if change == "season":
            found["contestants"] = found["contestants"][:2]

    reads = _watched(monkeypatch)
    looks = _late(monkeypatch, earlier)
    if change == "season":
        # A reading of the ledger is kept while the ledger is unchanged, so the second look would
        # get the first look's season again and never call `read_season`. Touch the ledger after
        # the first look, so that the second look reads it anew and sees the other season.
        latest = diagnostic.latest_season

        def latest_season(*args):
            found = latest(*args)
            if len(looks) == 1:
                path = season.ledger.path
                stat = os.stat(path)
                os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
            return found

        monkeypatch.setattr(diagnostic, "latest_season", latest_season)
        known = diagnostic.read_season

        def read_season(ledger):
            found = known(ledger)
            return {**found, "season_id": "s1" if looks else "s0"}

        monkeypatch.setattr(diagnostic, "read_season", read_season)
        # Every file is taken as one of the season that is looked at.
        record = shared.read_day_record

        def read_day_record(content, session, holder, *rest):
            return record(content, session, {**holder, "season_id": "s1"}, *rest)

        monkeypatch.setattr(shared, "read_day_record", read_day_record)
    found = _contestants(tmp_path)
    assert len(looks) == 2
    assert [(row["contestant_id"], row["state"]) for row in found] == [
        (contestant, "recorded") for contestant in everyone
    ]
    assert [who for who, *_rest in reads][-3:] == everyone


@pytest.mark.parametrize("linked", ["file", "abandoned", "contestant", "paper-days", "pipe"])
def test_no_link_is_followed(tmp_path, season, linked):
    path = _day(season, [_order("N01")])
    if linked == "abandoned":
        path = _given_up(season, season.days[1])
    target = {"contestant": path.parent, "paper-days": path.parent.parent}.get(linked, path)
    away = tmp_path / "away"
    target.rename(away)
    if linked == "pipe":
        os.mkfifo(target)  # must not wait for a writer either
    else:
        target.symlink_to(away)
    [found] = _direct(season)
    if target == path:
        _assert_damaged(found, "day_file_unreadable", path.name.partition(".")[0])
    else:
        _assert_damaged(found, "day_folder_unreadable", None)


@pytest.mark.parametrize("ident", ["", "..", "../../../away", "a/b", "A" * 64, "0" * 63])
def test_only_a_contestants_digest_names_a_folder(tmp_path, monkeypatch, ident):
    opened = []
    monkeypatch.setattr(shared.os, "open", lambda *args, **kwargs: opened.append(args))
    season = {"season_id": "s1", "folder": tmp_path, "committed": set()}
    row = {"contestant_id": ident, "label": "A"}
    [found], left = diagnostic._contestants(season, [row], True, 100)
    assert left == 100
    _assert_damaged(found.model_dump(), "day_folder_unreadable", None)
    assert opened == []


# -- no usable record ----------------------------------------------------------------------


def _assert_empty(body, state):
    found = body["latest_paper_season"]
    assert (found["state"], found["contestants"]) == (state, [])
    assert found["contestants_total"] is None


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


# -- the route -----------------------------------------------------------------------------


def test_reasons_and_digests_are_shown_to_the_owner_only(tmp_path, trading, season):
    days = [_day(season, [_order("N01")]), _given_up(season, season.days[1])]
    digests = [json.loads(path.read_bytes())["record_digest"] for path in days]
    env, client = _instance(tmp_path)
    [owner] = _read(client, _owner(env))["latest_paper_season"]["contestants"]
    text = client.get(PATH, headers=_agent(env)).text
    [agent] = json.loads(text)["latest_paper_season"]["contestants"]
    [seen], [hidden] = owner["recent_abandoned"], agent["recent_abandoned"]
    assert [owner["record_digest"], seen["record_digest"]] == digests and seen["reason"] == REASON
    assert agent["record_digest"] is None
    assert hidden == {
        "session": season.days[1],
        "reason": None,
        "reason_truncated": None,
        "record_digest": None,
    }
    assert REASON not in text and not [digest for digest in digests if digest in text]
    same = set(owner) - {"record_digest", "recent_abandoned"}
    assert {name: owner[name] for name in same} == {name: agent[name] for name in same}


def test_nothing_is_written(tmp_path, trading, season):
    _day(season, [_order("N01")])
    _given_up(season, season.days[1])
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
