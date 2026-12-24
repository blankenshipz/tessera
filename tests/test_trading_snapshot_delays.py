"""Trading snapshots: the live delay schedule replayed in a backtest."""

from __future__ import annotations

import random
import sys
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-snapshot" / "src"),
)

from tessera_trading_snapshot import (  # noqa: E402
    SnapshotRefused,
    build_schedule,
    check_schedule,
    freeze,
    rebuild,
    record_period,
    replay,
)

# Entity X is published at 20:00 and Y at 20:50; X takes the live system 30 minutes to load.
DELAYS = {"X": 1800, "Y": 300}
DAYS = ("2024-03-04", "2024-03-05", "2024-03-06")


def _code(call, *args, **kwargs) -> str:
    with pytest.raises(SnapshotRefused) as error:
        call(*args, **kwargs)
    return error.value.code


def _rows(days=DAYS):
    rows = []
    for index, day in enumerate(days):
        rows.append(_row("X", day, f"{day}T20:00:00Z", 10.0 + index))
        rows.append(_row("Y", day, f"{day}T20:50:00Z", 20.0 + index))
    return rows


def _row(entity, day, known_at, value):
    return {"entity": entity, "event_time": day, "known_at": known_at, "value": value}


def _live(rows=None, delays=DELAYS, lead=300):
    minute = 60 - lead // 60
    return {
        day: freeze(
            _rows() if rows is None else rows,
            as_of=f"{day}T21:00:00Z",
            cut_time=f"{day}T20:{minute}:00Z",
            delays=delays,
        )
        for day in DAYS
    }


def _schedule(live):
    return build_schedule([record_period(manifest, day) for day, manifest in live.items()])


def test_a_recorded_delay_decides_what_is_visible():
    day = DAYS[0]
    entry = {"period": day, "as_of": f"{day}T21:00:00Z", "cut_lead_seconds": 300}

    def seen(**delays):
        snapshot = rebuild(_rows(), [{**entry, "delays": delays}], day)
        return [item["entity"] for item in snapshot["inputs"]]

    assert seen(X=0, Y=0) == ["X", "Y"]
    assert seen(X=0, Y=300) == ["X", "Y"]  # usable exactly at the cut, 20:55
    assert seen(X=0, Y=301) == ["X"]
    assert seen(X=3301, Y=300) == ["Y"]


def test_the_backtest_rebuilds_every_live_snapshot_from_a_later_store():
    live = _live()
    # The backtest store has since gained revisions, new days and another row order.
    later = [
        *_rows((*DAYS, "2024-03-07")),
        _row("X", DAYS[0], "2024-04-01T00:00:00Z", 99.0),
    ]
    random.Random(2).shuffle(later)
    result = replay(later, _schedule(live), live)
    assert result["all_same"] is True
    assert [period["period"] for period in result["periods"]] == list(DAYS)
    for period in result["periods"]:
        assert period["live_digest"] == period["rebuilt_digest"]
        assert rebuild(later, _schedule(live), period["period"]) == live[period["period"]]


def test_a_revision_published_inside_the_delay_is_not_seen():
    rows = [*_rows(), _row("X", DAYS[0], f"{DAYS[1]}T20:40:00Z", 50.0)]
    live = _live(rows)

    def value(day):
        return next(i["value"] for i in live[day]["inputs"] if i["event_time"] == DAYS[0])

    assert value(DAYS[1]) == 10.0  # out at 20:40, usable at 21:10
    assert value(DAYS[2]) == 50.0
    assert replay(rows, _schedule(live), live)["all_same"] is True


def test_a_withdrawal_inside_the_delay_is_not_seen():
    rows = _rows()
    rows[0]["known_to"] = f"{DAYS[1]}T20:40:00Z"  # X of the first day, seen closed from 21:10
    live = _live(rows)

    def held(day):
        return [i["event_time"] for i in live[day]["inputs"] if i["entity"] == "X"]

    assert held(DAYS[1]) == [DAYS[0], DAYS[1]]
    assert held(DAYS[2]) == [DAYS[1], DAYS[2]]
    assert replay(rows, _schedule(live), live)["all_same"] is True


def test_a_malformed_closing_after_the_cut_does_not_stop_a_replay():
    live = _live()
    schedule = _schedule(live)
    for closing in ("2024-03-20", "2024-03-20T00:00:00", "9999-12-31T23:59:59-14:00"):
        later = _rows()
        later[0]["known_to"] = closing
        assert replay(later, schedule, live)["all_same"] is True


def test_an_overwritten_store_does_not_rebuild_the_live_snapshot():
    live = _live()
    overwritten = _rows()
    overwritten[0]["value"] = 11.5  # the first release is gone from the store
    result = replay(overwritten, _schedule(live), live)
    assert result["all_same"] is False
    (change,) = result["periods"][0]["changed"]
    assert (change["live"]["value"], change["rebuilt"]["value"]) == (10.0, 11.5)
    missing = replay(_rows()[1:], _schedule(live), live)["periods"][0]
    assert missing["only_in_live"] == [{"entity": "X", "event_time": DAYS[0]}]


def test_a_missing_delay_is_refused_and_never_zero():
    live = _live()
    schedule = _schedule(live)
    unrecorded = freeze(_rows(), as_of=f"{DAYS[0]}T21:00:00Z")
    assert _code(record_period, unrecorded, DAYS[0]) == "delay_missing"
    assert _code(freeze, _rows(), as_of=f"{DAYS[0]}T21:00:00Z", delays={"X": 1}) == "delay_missing"
    assert _code(rebuild, _rows(), schedule, "2024-03-07") == "delay_missing"
    extra = [*_rows(), _row("Z", DAYS[0], f"{DAYS[0]}T01:00:00Z", 1.0)]
    assert _code(replay, extra, schedule, live) == "delay_missing"
    assert _code(build_schedule, []) == "delay_missing"
    entry = schedule["periods"][0]
    for name in ("cut_lead_seconds", "delays", "as_of"):
        assert _code(build_schedule, [{**entry, name: None}]) == "delay_missing"
    assert _code(build_schedule, [{**entry, "delays": {"X": None}}]) == "delay_invalid"


def test_live_snapshots_and_schedule_must_cover_the_same_periods():
    live = _live()
    schedule = _schedule(live)
    fewer = {day: live[day] for day in DAYS[:2]}
    assert _code(replay, _rows(), schedule, fewer) == "live_snapshot_missing"
    assert _code(replay, _rows(), _schedule(fewer), live) == "delay_missing"


def test_an_inconsistent_schedule_is_refused():
    live = _live()
    first, second, third = _schedule(live)["periods"]
    for change in (
        {"delays": {"X": 1800, "Y": 0}},
        {"cut_lead_seconds": 0},
        {"as_of": f"{DAYS[0]}T20:59:00Z"},
    ):
        schedule = [{**first, **change}, second, third]
        assert _code(replay, _rows(), schedule, live) == "schedule_inconsistent"
    assert _code(build_schedule, [first, first]) == "schedule_inconsistent"
    same_time = {**second, "as_of": first["as_of"]}
    assert _code(build_schedule, [first, same_time]) == "schedule_inconsistent"
    assert _code(build_schedule, [{**first, "note": 1}]) == "schedule_invalid"
    for bad in (-1, float("nan"), 1e30, "60", True):
        assert _code(build_schedule, [{**first, "delays": {"X": bad}}]) == "delay_invalid"
    naive = {**second, "as_of": f"{DAYS[1]}T21:00:00"}
    assert _code(build_schedule, [first, naive]) == "time_mixed"


def test_the_schedule_is_sealed_and_order_independent():
    entries = _schedule(_live())["periods"]
    schedule = build_schedule(entries)
    assert build_schedule(entries[::-1]) == schedule
    assert check_schedule(schedule) == schedule
    edited = {**schedule, "periods": [{**entries[0], "cut_lead_seconds": 0.0}, *entries[1:]]}
    assert _code(check_schedule, edited) == "schedule_invalid"
    huge = {**entries[0], "cut_lead_seconds": 8e13}  # a valid length, before year 1
    assert _code(rebuild, _rows(), [huge], DAYS[0]) == "delay_invalid"
