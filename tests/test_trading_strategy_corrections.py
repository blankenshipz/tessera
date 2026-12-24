"""Vendor corrections as point-in-time revisions, through to the panel's labels. Synthetic rows."""

from __future__ import annotations

import math
import sys
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _name in (
    "tessera-trading-panel",
    "tessera-trading-historicaldata",
    "tessera-trading-strategy",
):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading_historicaldata.hdnet import opaque_lifecycle_id  # noqa: E402
from tessera_trading_historicaldata.integrity import price_days  # noqa: E402
from tessera_trading_panel import (  # noqa: E402
    BetaRule,
    Panel,
    PanelRefused,
    PitRow,
    SessionStamp,
    UniverseRule,
    as_of_view,
    build_labels,
)
from tessera_trading_panel.returns_view import Events, events_on  # noqa: E402
from tessera_trading_strategy.corrected_rows import (  # noqa: E402
    MALFORMED_CORRECTION,
    apply_corrections,
)
from tessera_trading_strategy.errors import (  # noqa: E402
    UNMAPPED_CORRECTION_SYMBOL,
    StrategyError,
)

COUNT = 110  # over 90 days of settled history before T, which a strict_settled beta needs
T = 100  # the decision session; the label's window is open(101) -> open(102)
EX = T + 2
SECOND = timedelta(seconds=1)
RULES = {
    "universe_rule": UniverseRule(size=3, window=5, min_observations=3, lookback=10),
    "beta_rule": BetaRule(window=20, min_observations=10, lookback=COUNT),
}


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
SYMBOLS = ("AAA", "BBB", "CCC")
LC = {symbol: opaque_lifecycle_id(symbol, DAYS[0]) for symbol in SYMBOLS}
SETTLED = STAMPS[EX].decision_time + timedelta(days=5)  # when the original event row was known
CORRECTED = SETTLED + timedelta(days=30)


def _text(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _open(symbol: str, index: int) -> float:
    k = SYMBOLS.index(symbol)
    return 100 + 10 * k + 3 * math.sin(index * (k + 1.3))


def _row(entity, field, day, value, known, dimension="1d", release=1, retracted=False) -> dict:
    """A row as a cut's JSON line gives it."""
    return {
        "entity": entity,
        "field": field,
        "event_time": f"{day}T00:00:00Z",
        "known_at": _text(known),
        "value": value,
        "dimension": dimension,
        "release": release,
        "retracted": retracted,
    }


def _symbol(entity, symbol, day=DAYS[0], known=STAMPS[0].decision_time, release=1) -> dict:
    return _row(entity, "lifecycle.symbol", day, symbol, known, "", release)


def _base() -> list[dict]:
    rows = [_symbol(LC[symbol], symbol) for symbol in SYMBOLS]
    for symbol in SYMBOLS:
        for index, stamp in enumerate(STAMPS):
            values = {
                "open": _open(symbol, index),
                "close": _open(symbol, index) + math.cos(index),
                "volume": 1000,
                "volume.provisional": 1000,
            }
            rows += [
                _row(LC[symbol], field, DAYS[index], value, stamp.decision_time)
                for field, value in values.items()
            ]
    return rows


BASE = _base()


def _event(symbol="AAA", index=EX, known=SETTLED, **cells) -> list[dict]:
    """Settled rows known at ``known`` and their provisional twins known at the close."""
    rows = []
    for field, value in cells.items():
        rows.append(_row(LC[symbol], field, DAYS[index], value, known))
        closed = STAMPS[index].decision_time
        rows.append(_row(LC[symbol], f"{field}.provisional", DAYS[index], value, closed))
    return rows


def _correct(symbol="AAA", index=EX, known=CORRECTED, release=1, **cells) -> list[dict]:
    """A manifest correction: always all three cells, blank unless given."""
    cells = {"split": "", "dividend": "", "dividend_type": ""} | cells
    entity = f"historicaldata.net:xs:{symbol}"
    return [
        _row(entity, f"correction.{field}", DAYS[index], value, known, "", release)
        for field, value in cells.items()
    ]


def _panel(rows, policy="strict_settled") -> Panel:
    return Panel(
        stamps=tuple(STAMPS),
        rows=tuple(rows),
        as_of=STAMPS[-1].decision_time + timedelta(days=200),
        replay_policy=policy,
        sources=(),
    )


def _events(rows, at, policy="strict_settled", index=EX, symbol="AAA") -> Events:
    return events_on(_panel(rows, policy).view(DAYS[-1], at), LC[symbol], DAYS[index])


def _labels(rows) -> dict:
    found = build_labels(_panel(rows), DAYS[T], **RULES)
    assert found.exclusions == ()
    return {label.entity: label for label in found.labels}


def _added(rows) -> tuple[PitRow, ...]:
    """The revisions alone; the rows given must come back first and unchanged."""
    out = apply_corrections(rows)
    assert out[: len(rows)] == tuple(PitRow.of(row) for row in rows)
    return out[len(rows) :]


def _refused(code, rows) -> str:
    with pytest.raises(StrategyError) as caught:
        apply_corrections(rows)
    assert caught.value.code == code
    return caught.value.detail


def test_a_withdrawn_dividend_reaches_the_label_only_once_it_is_known():
    dividend = _event(dividend=2.0, dividend_type="CD")
    raw = BASE + dividend + _correct()
    rows = apply_corrections(raw)

    paid = Events(None, 2.0, "CD")
    for policy in ("strict_settled", "provisional_events", "provisional_all"):
        for given in (raw, rows):  # the panel applies corrections itself; the revisions agree
            assert _events(given, CORRECTED - SECOND, policy) == paid
            assert _events(given, CORRECTED, policy) == Events()

    # A strict label reads its events 90 days after the ex-date.
    bought, sold = _open("AAA", T + 1), _open("AAA", EX)
    before, after = _labels(BASE + dividend), _labels(rows)
    assert before[LC["AAA"]].total_return == pytest.approx((sold + 2.0) / bought - 1)
    assert after[LC["AAA"]].total_return == pytest.approx(sold / bought - 1)
    assert after[LC["AAA"]].value != before[LC["AAA"]].value
    # It moves the basket, so the other names' labels too.
    assert after[LC["BBB"]].benchmark_return < before[LC["BBB"]].benchmark_return
    assert after == _labels(raw) == _labels(BASE)

    # Known only after the label's snapshot, the withdrawal leaves the label as it was.
    late = STAMPS[EX].decision_time + timedelta(days=90) + SECOND
    assert _labels(apply_corrections(BASE + dividend + _correct(known=late))) == before


def test_a_corrected_split_replaces_the_original_from_its_known_time():
    rows = BASE + _event(split="1:2") + _correct(split="1:3")
    revisions = _added(rows)
    assert [(r.entity, r.field, r.event_time, r.dimension) for r in revisions] == [
        (LC["AAA"], field, f"{DAYS[EX]}T00:00:00Z", "1d")
        for field in ("split", "split.provisional")
    ]
    for row in revisions:
        assert (row.value, row.release, row.retracted) == ("1:3", 2, False)
        assert row.known_at == _text(CORRECTED)
    out = apply_corrections(rows)
    assert _events(out, CORRECTED - SECOND) == Events(split="1:2")
    assert _events(out, CORRECTED) == Events(split="1:3")
    gross = 3 * _open("AAA", EX) / _open("AAA", T + 1)
    assert _labels(out)[LC["AAA"]].total_return == pytest.approx(gross - 1)


def test_a_withdrawal_is_a_retracted_release_without_a_value():
    revisions = _added(BASE + _event(split="1:2") + _correct())
    assert {(r.field, r.value, r.release, r.retracted) for r in revisions} == {
        ("split", None, 2, True),
        ("split.provisional", None, 2, True),
    }


def test_an_unmapped_symbol_is_refused():
    for cells in ({}, {"split": "1:2"}):
        assert "ZZZ" in _refused(UNMAPPED_CORRECTION_SYMBOL, BASE + _correct("ZZZ", **cells))
    nameless = [row for row in BASE if row["field"] != "lifecycle.symbol"]
    _refused(UNMAPPED_CORRECTION_SYMBOL, nameless + _correct())


def test_a_reused_symbol_is_resolved_by_date_and_refused_when_it_cannot_be():
    old = opaque_lifecycle_id("AAA", "2015-01-02")
    known = datetime(2015, 1, 3, 1, tzinfo=UTC)
    rows = BASE + _event(split="1:2") + _correct()
    earlier = [_symbol(old, "AAA", "2015-01-02"), _row(old, "close", "2015-01-02", 9.0, known)]
    assert {r.entity for r in _added(rows + earlier)} == {LC["AAA"]}
    overlapping = [*earlier, _row(old, "close", DAYS[-1], 9.0, STAMPS[-1].decision_time)]
    _refused(UNMAPPED_CORRECTION_SYMBOL, rows + overlapping)
    # Renamed before the correction was known, it no longer answers to the symbol.
    renamed = _symbol(old, "OLD", "2015-01-02", CORRECTED - SECOND, release=2)
    assert {r.entity for r in _added([*rows, *overlapping, renamed])} == {LC["AAA"]}


def test_a_vendor_row_as_new_as_the_correction_wins():
    split = _row(LC["AAA"], "split", DAYS[EX], "1:2", SETTLED)
    for known in (SETTLED, SETTLED - SECOND):
        out = apply_corrections([*BASE, split, *_correct(known=known, split="1:3")])
        assert _events(out, SETTLED) == Events(split="1:2")
    fresh = _row(LC["AAA"], "split", DAYS[EX], "1:4", CORRECTED + SECOND, release=2)
    out = apply_corrections([*BASE, split, *_correct(split="1:3"), fresh])
    assert _events(out, CORRECTED) == Events(split="1:3")
    assert _events(out, CORRECTED + SECOND) == Events(split="1:4")


@pytest.mark.parametrize("policy", ["strict_settled", "provisional_events", "provisional_all"])
@pytest.mark.parametrize("corrected", ["1:3", ""])
def test_a_download_newer_than_the_correction_keeps_its_value(policy, corrected):
    # The provisional row of a download says "bar close"; only its settled twin has the time.
    downloaded = CORRECTED + timedelta(days=1)
    closed = STAMPS[EX].decision_time
    rows = [
        *BASE,
        *_event(split="1:2"),
        *_correct(split=corrected),
        _row(LC["AAA"], "split", DAYS[EX], "1:4", downloaded, release=2),
        _row(LC["AAA"], "split.provisional", DAYS[EX], "1:4", closed, release=2),
    ]
    out = apply_corrections(rows)
    assert apply_corrections(out) == out
    for given in (rows, out):  # the panel alone, and with the revisions
        assert _events(given, downloaded - SECOND, policy) == Events(split=corrected or None)
        assert _events(given, downloaded, policy) == Events(split="1:4")
    # A correction newer than that download applies again.
    again = downloaded + timedelta(days=1)
    out = apply_corrections(rows + _correct(known=again, release=2, split="1:5"))
    assert _events(out, again - SECOND, policy) == Events(split="1:4")
    assert _events(out, again, policy) == Events(split="1:5")


def test_a_newer_download_that_disagrees_with_a_correction_in_force_is_refused():
    # The dividend is withdrawn, then a download restates its amount but not its type.
    downloaded = CORRECTED + timedelta(days=1)
    closed = STAMPS[EX].decision_time
    rows = [
        *BASE,
        *_event(dividend=2.0, dividend_type="CD"),
        *_correct(),
        _row(LC["AAA"], "dividend", DAYS[EX], 2.5, downloaded, release=2),
        _row(LC["AAA"], "dividend.provisional", DAYS[EX], 2.5, closed, release=2),
    ]
    _refused(MALFORMED_CORRECTION, rows)
    for policy in ("strict_settled", "provisional_events", "provisional_all"):
        with pytest.raises(PanelRefused) as caught:  # as the panel alone does
            _events(rows, downloaded, policy)
        assert caught.value.code == "correction_malformed"


def test_a_correction_adds_a_missing_event_and_a_blank_one_adds_nothing():
    assert _added(BASE + _correct()) == ()
    out = apply_corrections(BASE + _correct(dividend="0.5", dividend_type="CD"))
    assert _events(out, CORRECTED - SECOND) == Events()
    assert _events(out, CORRECTED) == Events(None, 0.5, "CD")


def test_each_release_of_a_correction_is_its_own_revision():
    again, undone = CORRECTED + timedelta(days=1), CORRECTED + timedelta(days=2)
    rows = BASE + _event(split="1:2") + _correct() + _correct(known=again, release=2, split="1:3")
    entity = "historicaldata.net:xs:AAA"
    rows.append(_row(entity, "correction.split", DAYS[EX], None, undone, "", 3, True))
    out = apply_corrections(rows)
    seen = [_events(out, at).split for at in (SETTLED, CORRECTED, again, undone)]
    assert seen == ["1:2", None, "1:3", "1:2"]
    assert [r.release for r in _added(rows) if r.field == "split"] == [2, 3, 4]


def test_the_result_is_stable_and_agrees_with_the_vendor_packages_own_rule():
    rows = (
        BASE
        + _event(split="1:2", dividend=2.0, dividend_type="CD")
        + _event("BBB", split="1:5")
        + _correct(split="1:3", dividend="1.5", dividend_type="CD")
        + _correct("BBB")
    )
    out = apply_corrections(rows)
    assert apply_corrections(out) == out
    assert set(apply_corrections(reversed(rows))) == set(out)
    assert apply_corrections(BASE) == tuple(PitRow.of(row) for row in BASE)
    for at in (CORRECTED - SECOND, CORRECTED):
        view = _panel(out).view(DAYS[-1], at)
        expected = {
            (d.lifecycle, d.day): Events(d.split, d.dividend, d.dividend_type)
            for d in price_days(as_of_view(rows, at).values())
        }
        for symbol in SYMBOLS:
            assert events_on(view, LC[symbol], DAYS[EX]) == expected[LC[symbol], DAYS[EX]]


@pytest.mark.parametrize(
    "cells",
    [
        {"split": "1:0"},
        {"split": "two"},
        {"dividend": "abc", "dividend_type": "CD"},
        {"dividend": "nan", "dividend_type": "CD"},
        {"dividend": "0.5"},
        {"dividend_type": "CD"},
        {"dividend_type": "??"},
    ],
)
def test_a_correction_that_is_not_a_valid_event_is_refused(cells):
    _refused(MALFORMED_CORRECTION, BASE + _event(split="1:2") + _correct(**cells))
