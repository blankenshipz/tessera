"""The adjusted open tape and trailing dollar volume. Synthetic rows."""

from __future__ import annotations

import math
import sys
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _name in (
    "tessera-trading-book",
    "tessera-trading-historicaldata",
    "tessera-trading-panel",
    "tessera-trading-securitymaster",
    "tessera-trading-strategy",
):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_book import MarketInputs  # noqa: E402
from tessera_trading_historicaldata.hdnet import opaque_lifecycle_id  # noqa: E402
from tessera_trading_panel import (  # noqa: E402
    Panel,
    PitRow,
    SessionStamp,
    UniverseRule,
    session_return,
    universe_at,
)
from tessera_trading_strategy.book_step import SessionForecast, build_replay_periods  # noqa: E402
from tessera_trading_strategy.corrected_rows import apply_corrections  # noqa: E402
from tessera_trading_strategy.errors import NON_SESSION_ROW, StrategyError  # noqa: E402
from tessera_trading_strategy.price_tape import (  # noqa: E402
    UNUSABLE_CORPORATE_ACTION,
    build_open_tape,
    trailing_volume,
)

COUNT = 40
EX = 10


def _calendar() -> list[SessionStamp]:
    day, out = date(2021, 1, 4), []
    while len(out) < COUNT:
        if day.weekday() < 5:
            known = datetime.combine(day + timedelta(days=1), time(1), UTC)
            out.append(SessionStamp(day.isoformat(), known))
        day += timedelta(days=1)
    return out


STAMPS = _calendar()
DAYS = [stamp.session for stamp in STAMPS]
LC = {symbol: opaque_lifecycle_id(symbol, DAYS[0]) for symbol in ("AAA", "BBB")}
A, B = LC["AAA"], LC["BBB"]


def _open(symbol: str, index: int) -> float:
    return 100 + 10 * (symbol == "BBB") + 3 * math.sin(index * (2.3 if symbol == "BBB" else 1.3))


def _row(entity, field, index, value, known=None, dimension="1d") -> PitRow:
    known = known or STAMPS[index].decision_time
    return PitRow(entity, field, f"{DAYS[index]}T00:00:00Z", known, value, dimension, 1)


def _rows(opens=None, unpriced=()) -> list[PitRow]:
    """``opens`` replaces opens by (symbol, index); ``unpriced`` lists AAA's days with no bar."""
    rows = [_row(LC[s], "lifecycle.symbol", 0, s, dimension="") for s in LC]
    for symbol in LC:
        for index in range(COUNT):
            if symbol == "AAA" and index in unpriced:
                continue
            price = (opens or {}).get((symbol, index), _open(symbol, index))
            cells = {
                "open": price,
                "close": price + math.cos(index),
                "volume": 1000 + index,
                "volume.provisional": 1000 + index,
            }
            rows += [_row(LC[symbol], field, index, value) for field, value in cells.items()]
    return rows


def _event(index=EX, known=None, **cells) -> list[PitRow]:
    return [
        _row(A, f"{field}{suffix}", index, value, known)
        for field, value in cells.items()
        for suffix in ("", ".provisional")
    ]


def _correct(index=EX, **cells) -> list[PitRow]:
    known = STAMPS[index].decision_time + timedelta(days=30)
    cells = {"split": "", "dividend": "", "dividend_type": ""} | cells
    return [
        _row("historicaldata.net:xs:AAA", f"correction.{field}", index, value, known, "")
        for field, value in cells.items()
    ]


def _panel(rows, policy="strict_settled", after=200) -> Panel:
    as_of = STAMPS[-1].decision_time + timedelta(days=after)
    return Panel(tuple(STAMPS), tuple(rows), as_of, policy, ())


def _tape(rows, **options) -> dict[str, float]:
    built = build_open_tape(_panel(rows, **options))
    assert built.issues == ()
    return built.opens[A]


def _ratio(tape, before, after) -> float:
    return tape[DAYS[after]] / tape[DAYS[before]]


def test_a_split_day_leaves_the_tape_continuous():
    halved = {("AAA", i): _open("AAA", i) / 2 for i in range(EX, COUNT)}
    tape = _tape(_rows(halved) + _event(split="1:2"))
    assert tape == pytest.approx(_tape(_rows()))
    assert _ratio(_tape(_rows(halved)), EX - 1, EX) < 0.6  # without the event it is a crash


def test_a_cash_dividend_adds_its_yield_to_its_own_step_only():
    plain, paid = _tape(_rows()), _tape(_rows() + _event(dividend=2.0, dividend_type="CD"))
    extra = 2.0 / _open("AAA", EX - 1)
    assert _ratio(paid, EX - 1, EX) == pytest.approx(_ratio(plain, EX - 1, EX) + extra)
    for i in range(1, COUNT):
        if i != EX:
            assert _ratio(paid, i - 1, i) == pytest.approx(_ratio(plain, i - 1, i))


def test_events_on_unpriced_days_are_carried_into_the_next_pair():
    after = {("AAA", i): _open("AAA", i) / 2 for i in range(EX + 1, COUNT)}
    rows = _rows(after, unpriced=(EX - 1, EX))
    # paid per old share, then split
    rows += _event(EX - 1, dividend=2.0, dividend_type="CD") + _event(EX, split="1:2")
    tape = _tape(rows)
    assert DAYS[EX - 1] not in tape and DAYS[EX] not in tape
    expected = (_open("AAA", EX + 1) + 2.0) / _open("AAA", EX - 2)
    assert _ratio(tape, EX - 2, EX + 1) == pytest.approx(expected)


def test_a_day_with_a_close_but_no_open_carries_its_event():
    rows = [r for r in _rows() if (r.entity, r.field, r.event_time[:10]) != (A, "open", DAYS[EX])]
    tape = _tape(rows + _event(dividend=2.0, dividend_type="CD"))
    assert DAYS[EX] not in tape
    expected = (_open("AAA", EX + 1) + 2.0) / _open("AAA", EX - 1)
    assert _ratio(tape, EX - 1, EX + 1) == pytest.approx(expected)


@pytest.mark.parametrize("policy", ["strict_settled", "provisional_all"])
@pytest.mark.parametrize("prepare", [list, apply_corrections])
def test_a_withdrawn_event_is_absent(policy, prepare):
    paid = _rows() + _event(dividend=2.0, dividend_type="CD")
    assert _tape(paid, policy=policy) != _tape(_rows())
    assert _tape(prepare(paid + _correct()), policy=policy) == _tape(_rows())


@pytest.mark.parametrize("prepare", [list, apply_corrections])
def test_a_corrected_split_replaces_the_original(prepare):
    third = {("AAA", i): _open("AAA", i) / 3 for i in range(EX, COUNT)}
    rows = _rows(third) + _event(split="1:2") + _correct(split="1:3")
    assert _tape(prepare(rows)) == pytest.approx(_tape(_rows()))


@pytest.mark.parametrize("policy", ["strict_settled", "provisional_events", "provisional_all"])
@pytest.mark.parametrize("prepare", [list, apply_corrections])
def test_a_download_newer_than_the_correction_keeps_its_value(policy, prepare):
    quarter = {("AAA", i): _open("AAA", i) / 4 for i in range(EX, COUNT)}
    downloaded = STAMPS[EX].decision_time + timedelta(days=31)  # a day after the correction
    rows = _rows(quarter) + _event(split="1:2") + _correct(split="1:3")
    rows += [
        replace(_row(A, "split", EX, "1:4", downloaded), release=2),
        replace(_row(A, "split.provisional", EX, "1:4"), release=2),  # known at the bar close
    ]
    assert _tape(prepare(rows), policy=policy) == pytest.approx(_tape(_rows()))


@pytest.mark.parametrize("policy", ["strict_settled", "provisional_all"])
def test_the_tape_is_the_compounded_session_return_of_the_panel(policy):
    halved = {("AAA", i): _open("AAA", i) / 2 for i in range(EX, COUNT)}
    rows = _rows(halved) + _event(split="1:2") + _event(20, dividend=0.5, dividend_type="CD")
    panel = _panel(rows, policy)
    view = panel.view(DAYS[-1], panel.as_of)
    opens = build_open_tape(panel).opens
    assert set(opens) == {A, B}
    for entity, tape in opens.items():
        level = 1.0
        assert tape[DAYS[0]] == level
        for day in DAYS[1:]:
            level *= 1 + session_return(view, entity, day, price_field="open").value
            assert tape[day] == pytest.approx(level, rel=1e-12)


def test_the_price_scale_does_not_matter_and_later_events_change_nothing_earlier():
    scaled = {("AAA", i): 7 * _open("AAA", i) for i in range(COUNT)}
    assert _tape(_rows(scaled)) == pytest.approx(_tape(_rows()))
    split = _tape(_rows() + _event(split="1:2"))
    assert [split[d] for d in DAYS[:EX]] == [_tape(_rows())[d] for d in DAYS[:EX]]


def test_unsettled_events_follow_the_replay_policy():
    settled = STAMPS[EX].decision_time + timedelta(days=90)
    halved = {("AAA", i): _open("AAA", i) / 2 for i in range(EX, COUNT)}
    rows = _rows(halved) + [_row(A, "split.provisional", EX, "1:2")]
    late = _panel(rows + [_row(A, "split", EX, "1:2", settled)], after=90)
    assert build_open_tape(late).settled_through == DAYS[-1]
    strict = build_open_tape(_panel(rows, after=0))
    assert strict.settled_through is None
    assert _ratio(strict.opens[A], EX - 1, EX) < 0.6
    provisional = build_open_tape(_panel(rows, "provisional_events", after=0))
    assert provisional.settled_through == DAYS[-1]
    assert provisional.opens[A] == pytest.approx(_tape(_rows()))


def test_a_step_without_a_computable_return_is_refused_or_bridged_and_listed():
    panel = _panel(_rows() + _event(dividend=2.0, dividend_type="CD+CUR:CAD"))
    with pytest.raises(StrategyError) as caught:
        build_open_tape(panel)
    assert caught.value.code == UNUSABLE_CORPORATE_ACTION
    built = build_open_tape(panel, bridge_unusable=True)
    (issue,) = built.issues
    assert (issue.entity, issue.session, issue.bridged) == (A, DAYS[EX], True)
    assert issue.code == "dividend_currency"
    assert _ratio(built.opens[A], EX - 1, EX) == 1.0
    assert _ratio(built.opens[A], EX, EX + 1) == pytest.approx(_ratio(_tape(_rows()), EX, EX + 1))


def test_a_spin_off_step_is_computed_and_listed():
    built = build_open_tape(_panel(_rows() + _event(dividend_type="ADJ:SPIN:9:10")))
    (issue,) = built.issues
    assert (issue.code, issue.bridged) == ("ca_spin_value_omitted", False)
    assert built.opens[A] == _tape(_rows())


def test_an_open_on_a_day_that_is_not_a_session_is_refused():
    saturday = PitRow(A, "open", "2021-01-09T00:00:00Z", STAMPS[9].decision_time, 100.0, "1d")
    with pytest.raises(StrategyError) as caught:
        build_open_tape(_panel([*_rows(), saturday]))
    assert caught.value.code == NON_SESSION_ROW


def test_trailing_volume_is_the_known_twenty_session_mean():
    panel = _panel(_rows(), "provisional_all")
    found = trailing_volume(panel)
    window = range(COUNT - 20, COUNT)
    expected = math.fsum((_open("AAA", i) + math.cos(i)) * (1000 + i) for i in window) / 20
    assert found.dollar_volume[DAYS[-1]][A] == pytest.approx(expected)
    assert found.adv_usd[DAYS[-1]] == found.dollar_volume[DAYS[-1]]
    assert found.dollar_volume[DAYS[3]] == {}  # fewer than 5 sessions observed
    universe = universe_at(panel.view(DAYS[-1]), UniverseRule())
    assert found.dollar_volume[DAYS[-1]] == {m.entity: m.dollar_volume for m in universe.members}
    # nothing known later reaches an earlier session
    cut = trailing_volume(panel.truncated(DAYS[25]))
    assert cut.dollar_volume == {day: found.dollar_volume[day] for day in DAYS[:26]}


def test_the_book_takes_the_tape_and_the_volumes_as_they_are():
    panel = _panel(_rows(), "provisional_all")
    tape, volume = build_open_tape(panel), trailing_volume(panel)
    session = DAYS[30]
    forecast = SessionForecast(session, STAMPS[30].decision_time, {A: 1.0, B: 0.5})
    market = MarketInputs(
        dollar_volume=volume.dollar_volume[session], adv_usd=volume.adv_usd[session]
    )
    periods = build_replay_periods(DAYS, [forecast], tape.opens, {session: market})
    assert periods[0].period == DAYS[31]
    assert periods[0].prices == {name: tape.opens[name][DAYS[31]] for name in (A, B)}
