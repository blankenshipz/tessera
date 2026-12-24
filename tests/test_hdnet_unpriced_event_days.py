"""Events on days without a trade: they belong to the next priced day's return, and manifest
corrections (withdrawals included) change which events are in force. Synthetic prices only."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-historicaldata" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tessera_trading_historicaldata import (  # noqa: E402
    DayEvents,
    LabelFreezeRefused,
    PriceDay,
    ReturnRefused,
    audit_corporate_actions,
    event_factor,
    gross_return,
    price_days,
    priced_pairs,
    require_label_freezable,
    span_event_factor,
    span_gross_return,
    span_total_return,
    total_return,
)
from tessera_trading_historicaldata.hdnet import (  # noqa: E402
    DAY_COLUMNS,
    bar_observations,
    manifest_observations,
    parse_manifest,
)
from test_trading_historicaldata import _csv, _day, _manifest  # noqa: E402

from tessera_control.connector_kit import ConnectorError, Observation  # noqa: E402

D1, D2, D3, D4 = "2026-06-01", "2026-06-02", "2026-06-03", "2026-06-04"
DOWNLOAD = "2026-06-05T12:00:00Z"
LATER = "2026-06-06T12:00:00Z"


def _priced(day, close, adj=None, lifecycle="lc:a", **event):
    return PriceDay(lifecycle, day, close, close if adj is None else adj, DOWNLOAD, **event)


def _halted(day, lifecycle="lc:a", **event):
    return PriceDay(lifecycle, day, **event)


def _codes(report):
    return [finding.code for finding in report.findings]


def _label(days):
    [pair] = priced_pairs(days)
    end = pair.current
    return span_total_return(
        pair.before.close,
        end.close,
        end.split,
        end.dividend,
        end.dividend_type,
        carried=pair.carried,
    )


# -- the audit carries events ----------------------------------------------------------------


def test_a_split_on_a_halted_ex_date_explains_the_next_priced_day():
    days = [_priced(D1, 100.0, 50.0), _halted(D2, split="1:2"), _priced(D3, 51.0)]
    report = audit_corporate_actions(days)
    assert report.findings == () and report.is_clean("lc:a", D3)
    assert report.candidate_rows == 2 and not report.is_clean("lc:a", D2)
    assert _label(days) == pytest.approx(0.02)
    # The day's own cells alone would have made a -49 % label.
    assert total_return(100.0, 51.0) == pytest.approx(-0.49)


def test_a_small_dividend_on_a_halted_ex_date_is_in_the_return_of_a_clean_pair():
    halted = _halted(D2, dividend=1.0, dividend_type="CD")
    days = [_priced(D1, 100.0, 99.0), halted, _priced(D3, 99.0)]
    assert audit_corporate_actions(days).is_clean("lc:a", D3)
    assert _label(days) == pytest.approx(0.0)
    assert priced_pairs(days)[0].carried == (halted,)


def test_a_carried_event_the_vendor_did_not_adjust_for_is_a_mismatch():
    days = [_priced(D1, 100.0), _halted(D2, split="1:2"), _priced(D3, 100.0)]
    report = audit_corporate_actions(days)
    assert _codes(report) == ["ca_ratio_mismatch"]
    assert report.findings[0].event_factor == pytest.approx(2.0)
    assert report.findings[0].detail == f"carried from {D2}"


def test_a_carried_event_without_a_factor_makes_the_pair_unverifiable():
    days = [_priced(D1, 100.0), _halted(D2, dividend_type="ADJ:UNKNOWN"), _priced(D3, 100.0)]
    assert _codes(audit_corporate_actions(days)) == ["ca_unverifiable"]


def test_a_carried_event_is_used_once():
    days = [
        _priced(D1, 100.0, 50.0),
        _halted(D2, split="1:2"),
        _priced(D3, 50.0),
        _priced(D4, 50.0),
    ]
    first, second = priced_pairs(days)
    assert [e.day for e in first.carried] == [D2] and second.carried == ()
    report = audit_corporate_actions(days)
    assert report.is_clean("lc:a", D3) and report.is_clean("lc:a", D4)


def test_a_pair_that_cannot_be_checked_still_uses_up_its_carried_event():
    unchecked = PriceDay("lc:a", D3, 50.0)
    days = [_priced(D1, 100.0), _halted(D2, split="1:2"), unchecked, _priced(D4, 50.0)]
    report = audit_corporate_actions(days)
    assert report.counts["ca_not_checked"] == 2 and report.findings == ()


@pytest.mark.parametrize("close", [None, 0.0, float("nan")])
def test_a_close_that_is_not_usable_is_an_unpriced_day(close):
    halted = PriceDay("lc:a", D2, close, split="1:2")
    days = [_priced(D1, 100.0, 50.0), halted, _priced(D3, 50.0)]
    assert audit_corporate_actions(days).is_clean("lc:a", D3)


def test_events_before_the_first_and_after_the_last_close_make_no_pair():
    days = [
        _halted(D1, split="1:2"),
        _priced(D2, 100.0),
        _priced(D3, 100.0),
        _halted(D4, split="1:3"),
        # Another lifecycle never receives them.
        _priced(D1, 10.0, lifecycle="lc:b"),
        _priced(D2, 10.0, lifecycle="lc:b"),
    ]
    report = audit_corporate_actions(days)
    assert report.findings == () and report.counts["ca_event_pending"] == 1
    assert report.is_clean("lc:a", D3) and report.is_clean("lc:b", D2)
    with pytest.raises(LabelFreezeRefused):  # the open event's own day has no return
        require_label_freezable(report, "lc:a", D4, "2026-06-10")
    # The next close pairs it.
    traded = audit_corporate_actions([*days, _priced("2026-06-05", 34.0)])
    assert _codes(traded) == ["ca_ratio_mismatch"] and traded.counts["ca_event_pending"] == 0


def test_connector_rows_of_an_event_only_day_reach_the_next_close():
    content = _csv(
        DAY_COLUMNS,
        [
            _day(D1, "100", "100", "100", "100", "9", ("50", "50", "50", "50", "18")),
            [D2, *[""] * 15, "1:2"],
            _day(D3, "50", "50", "50", "50", "9"),
        ],
    )
    days = price_days(bar_observations(content, path="KO_day.csv", retrieved_at=DOWNLOAD))
    assert audit_corporate_actions(days).is_clean(days[0].lifecycle, D3)
    assert _label(days) == pytest.approx(0.0)


# -- span arithmetic and units ---------------------------------------------------------------


def test_a_dividend_is_paid_on_the_share_count_of_its_own_day():
    split, cash = DayEvents(split="1:2"), DayEvents(dividend=1.0, dividend_type="CD")
    # After the split two shares are held, so 1.00 a share is 2.00; before it, 1.00.
    assert span_gross_return(100.0, 49.0, carried=[split, cash]) == pytest.approx(1.00)
    assert span_gross_return(100.0, 49.0, carried=[cash, split]) == pytest.approx(0.99)
    assert span_gross_return(100.0, 49.0, None, 1.0, "CD", carried=[split]) == pytest.approx(1.0)
    # A split and a dividend on one day: the dividend is per share before that split.
    both = DayEvents("1:2", 1.0, "CD")
    assert span_gross_return(100.0, 49.0, carried=[both]) == pytest.approx(0.99)


def test_the_span_factor_restates_the_last_price_after_a_split():
    split, cash = DayEvents(split="1:2"), DayEvents(dividend=5.0, dividend_type="SC")
    assert span_event_factor(100.0, carried=[split, cash]) == pytest.approx(2 * 50 / 45)
    assert span_event_factor(100.0, carried=[cash, split]) == pytest.approx(2 * 100 / 95)
    # 60 is under the old price but not under the split-adjusted 50.
    with pytest.raises(ReturnRefused, match="dividend_exceeds_price"):
        span_gross_return(100.0, 50.0, None, 60.0, "SC", carried=[split])
    assert span_gross_return(100.0, 40.0, None, 60.0, "SC") == pytest.approx(1.0)


@pytest.mark.parametrize("event", [(), ("1:3",), (None, 2.0, "CD"), ("2:1", 2.0, "CD")])
def test_without_carried_events_a_span_is_the_one_day_formula(event):
    assert span_gross_return(100.0, 90.0, *event) == gross_return(100.0, 90.0, *event)
    assert span_total_return(100.0, 90.0, *event) == total_return(100.0, 90.0, *event)
    assert span_event_factor(100.0, *event) == event_factor(100.0, *event)


# -- manifest corrections --------------------------------------------------------------------


def _bars(symbol="KO", at=DOWNLOAD, second=None, first=D1, path=None):
    event = {"split": "1:2"} if second is None else second
    content = _csv(
        DAY_COLUMNS,
        [
            _day(first, "100", "100", "100", "100", "9"),
            _day(D2, "100", "100", "100", "100", "9", **event),
            _day(D3, "100", "100", "100", "100", "9"),
        ],
    )
    path = path or f"{symbol}_day.csv"
    return list(bar_observations(content, path=path, retrieved_at=at))


def _correct(symbol="KO", day=D2, at=LATER, **cells):
    item = {"symbol": symbol, "date": day, "dividend": "", "dividend_type": "", "split": ""}
    raw = _manifest({}, "synthetic", corrections=[item | cells])
    return list(manifest_observations(parse_manifest(raw, "manifest.json"), at))


def _day_of(rows, day=D2):
    [found] = [d for d in price_days(rows) if d.day == day]
    return found


def test_a_withdrawn_split_is_no_longer_in_force():
    bars = _bars()
    before = audit_corporate_actions(price_days(bars))
    assert _codes(before) == ["ca_ratio_mismatch"]
    rows = bars + _correct()
    assert _day_of(rows).split is None and not _day_of(rows).has_event
    assert audit_corporate_actions(price_days(rows)).is_clean(_day_of(rows).lifecycle, D2)


def test_a_correction_replaces_and_adds_cells():
    bars = _bars(second={"dividend": "0.44", "kind": "CD"})
    day = _day_of(bars + _correct(dividend="0.54", dividend_type="CD+SC", split="1:3"))
    assert (day.dividend, day.dividend_type, day.split) == (0.54, "CD+SC", "1:3")
    assert day.event_problem is None


def test_a_correction_not_later_than_the_cell_does_not_apply():
    for at in (DOWNLOAD, "2026-06-04T12:00:00Z"):
        assert _day_of(_bars() + _correct(at=at)).split == "1:2"


def test_each_cell_is_ordered_on_its_own():
    # The re-download wrote a new dividend after the correction, and only blanked the split.
    rows = [
        Observation(o.entity, o.field, o.event_time, 0.7, o.dimension, "2026-06-07T12:00:00Z")
        if o.field == "dividend"
        else o
        for o in _bars(second={"dividend": "0.5", "kind": "CD", "split": "1:2"})
    ]
    day = _day_of(rows + _correct(dividend="0.6", dividend_type="CD"))
    assert (day.dividend, day.dividend_type, day.split) == (0.7, "CD", None)


def test_a_correction_adds_an_event_on_a_day_without_a_row():
    rows = [o for o in _bars(second={}) if o.event_time[:10] != D2 or "delivery" in o.field]
    assert D2 not in [d.day for d in price_days(rows + _correct())]  # nothing to withdraw
    days = price_days(rows + _correct(split="1:2"))
    assert [e.day for e in priced_pairs(days)[0].carried] == [D2]
    assert _codes(audit_corporate_actions(days)) == ["ca_ratio_mismatch"]


def test_a_correction_reaches_only_its_own_symbol_and_span():
    other = _bars() + _correct("PEP")
    assert _day_of(other).split == "1:2" and _day_of(other).event_problem is None
    outside = _bars() + _correct(day="2026-07-01", split="1:9")
    assert [d.day for d in price_days(outside)] == [D1, D2, D3]


def test_a_reused_ticker_is_matched_by_date():
    old = _csv(DAY_COLUMNS, [_day("2020-01-02", "9", "9", "9", "9", "9", split="1:5")])
    old_rows = list(
        bar_observations(old, path="KO_day_delisted_2020-01-03.csv", retrieved_at=DOWNLOAD)
    )
    days = price_days(old_rows + _bars() + _correct())
    assert {d.day: d.split for d in days if d.split} == {"2020-01-02": "1:5"}
    assert not any(d.event_problem for d in days)


def test_a_correction_that_cannot_be_placed_makes_the_day_not_clean():
    clean = _bars(second={})
    overlapping = _bars(second={}, first="2026-05-29")  # the same symbol, another entity
    nameless = [o for o in clean if o.field != "lifecycle.symbol"]
    for rows, problem in (
        (clean + overlapping, "correction_ambiguous"),
        (nameless, "correction_unmapped"),
    ):
        assert audit_corporate_actions(price_days(rows)).findings == ()
        days = price_days(rows + _correct(split="1:2"))
        assert {d.event_problem for d in days if d.day == D2} == {problem}
        assert {d.split for d in days} == {None}  # the stored cells stay
        report = audit_corporate_actions(days)
        assert set(_codes(report)) == {"ca_unverifiable"}
        assert report.findings[0].detail == problem


@pytest.mark.parametrize(
    "cells",
    [
        {"split": "1:0"},
        {"split": "two"},
        {"dividend": "abc", "dividend_type": "CD"},
        {"dividend": "0", "dividend_type": "CD"},
        {"dividend": "nan", "dividend_type": "CD"},
        {"dividend": "0.5"},
        {"dividend_type": "CD"},
        {"dividend_type": "??"},
    ],
)
def test_a_malformed_correction_changes_nothing_and_blocks_the_day(cells):
    day = _day_of(_bars() + _correct(**cells))
    assert day.split == "1:2" and day.event_problem == "correction_malformed"


def test_names_that_carry_their_symbol_need_no_symbol_row():
    def rows(entity):
        out = []
        for day in (D1, D2):
            for name, value in (("close", 10.0), ("split", "1:2")):
                stamp = f"{day}T00:00:00Z"
                out.append(Observation(entity, name, stamp, value, "1d", DOWNLOAD))
        return out

    names = ("historicaldata.net:xs:KO", "historicaldata.net:KO@delisted:2026-06-09")
    # One log can hold both kinds: they are two views of the listing, not an ambiguity.
    days = price_days(rows(names[0]) + rows(names[1]) + _correct())
    assert {(d.lifecycle, d.split, d.event_problem) for d in days if d.day == D2} == {
        (name, None, None) for name in names
    }


# -- ingest refusals -------------------------------------------------------------------------


@pytest.mark.parametrize("split", ["1:0", "0:1", "0.0:2", "1:2+1:0", "1:2+0:3"])
def test_a_split_with_a_zero_side_is_refused(split):
    with pytest.raises(ConnectorError, match="split has a zero side"):
        _bars(second={"split": split})


@pytest.mark.parametrize("kind", ["ADJ:SPIN:0:4", "ADJ:SPIN:3:0"])
def test_a_spin_off_with_a_zero_side_is_refused(kind):
    with pytest.raises(ConnectorError, match="dividend_type is malformed"):
        _bars(second={"kind": kind})


@pytest.mark.parametrize("column", [0, 1, 2, 3])
def test_a_zero_adjusted_price_is_refused(column):
    adjusted = ["1", "1", "1", "1", "9"]
    adjusted[column] = "0.0"
    with pytest.raises(ConnectorError, match="an adjusted price must be positive"):
        _bars(second={"adj": tuple(adjusted)})


def test_a_zero_adjusted_volume_and_vwap_are_accepted():
    row = _day(D1, "1", "1", "1", "1", "0", ("1", "1", "1", "1", "0"))
    row[DAY_COLUMNS.index("adj_vwap")] = "0"
    rows = bar_observations(_csv(DAY_COLUMNS, [row]), path="KO_day.csv", retrieved_at=DOWNLOAD)
    values = {o.field: o.value for o in rows}
    assert values["adj_volume"] == 0 and values["adj_vwap"] == 0
