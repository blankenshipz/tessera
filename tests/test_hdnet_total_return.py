"""Split and dividend arithmetic for HistoricalData.net rows (WS-E, spec section 5.1).

The TSLA raw closes are figures the spec quotes; the MSFT ones are the vendor public
documentation figures behind the spec's MSFT factors. The vendor sample file is not in the
repository, so the TSLA adjusted close below is the prior close over the split."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-historicaldata" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tessera_trading_historicaldata import (  # noqa: E402
    ReturnRefused,
    audit_factor,
    event_factor,
    gross_return,
    split_multiplier,
    total_return,
)


@pytest.mark.parametrize(
    ("split", "multiplier"),
    [
        (None, 1.0),
        ("", 1.0),
        ("1:3", 3.0),
        ("10:1", 0.1),
        ("1:2+1:3", 6.0),
        ("1:1.5", 1.5),
        ("2.5:5+2:1", 1.0),
    ],
)
def test_a_split_is_from_to_and_joined_terms_multiply(split, multiplier):
    assert split_multiplier(split) == pytest.approx(multiplier)


@pytest.mark.parametrize(
    "split", ["3", "1:0", "0:1", "-1:2", "1:2+", "1:2:3", "a:b", "1:2 ", "1:2\n", "1:nan", 3]
)
def test_a_malformed_or_non_positive_split_is_refused(split):
    with pytest.raises(ReturnRefused) as refused:
        split_multiplier(split)
    assert refused.value.code == "split_malformed"


def test_tsla_split_day_matches_the_adjusted_close_ratio():
    before, after = 891.29, 296.07
    assert split_multiplier("1:3") == 3.0
    gross = gross_return(before, after, "1:3")
    assert gross == pytest.approx(after / (before / 3), rel=1e-12)
    assert gross == pytest.approx(0.99654, abs=5e-6)
    assert audit_factor(before, after, "1:3") == pytest.approx(gross)
    assert event_factor(before, "1:3") == pytest.approx(3.0)


def test_msft_special_dividend_separates_the_return_from_the_audit_factor():
    before, after, cash = 29.97, 27.39, 3.08
    assert gross_return(before, after, None, cash, "CD+SC") == pytest.approx(1.01668, abs=5e-6)
    assert total_return(before, after, None, cash, "CD+SC") == pytest.approx(0.01668, abs=5e-6)
    assert audit_factor(before, after, None, cash, "CD+SC") == pytest.approx(1.01859, abs=5e-6)
    # The event factor alone is the adjustment, before the day's own price move.
    assert event_factor(before, None, cash, "CD+SC") == pytest.approx(1.11454, abs=5e-6)


def test_a_spin_off_scales_the_event_factor_by_d_over_n():
    assert event_factor(100.0, None, None, "ADJ:SPIN:3:4") == pytest.approx(4 / 3)
    assert event_factor(100.0, "1:2", 10.0, "CD+ADJ:SPIN:10:11") == pytest.approx(
        2 * (100 / 90) * 1.1
    )


@pytest.mark.parametrize(
    ("dividend", "kind", "code"),
    [
        (None, "ADJ:UNKNOWN", "adjustment_unknown"),
        (1.0, "CD+ADJ:UNKNOWN", "adjustment_unknown"),
        (1.0, "CUR:CAD+CD", "dividend_currency"),
        (1.0, "CD+CUR:EUR", "dividend_currency"),
        (10.0, "CD", "dividend_exceeds_price"),
        (11.0, "SC", "dividend_exceeds_price"),
        (-1.0, "CD", "dividend_invalid"),
        (float("nan"), "CD", "dividend_invalid"),
        (None, "CD", "dividend_missing"),
        (None, "ADJ:SPIN:0:1", "dividend_type_malformed"),
    ],
)
def test_an_uncomputable_dividend_refuses_every_formula(dividend, kind, code):
    for call in (
        lambda: gross_return(10.0, 9.0, None, dividend, kind),
        lambda: total_return(10.0, 9.0, None, dividend, kind),
        lambda: event_factor(10.0, None, dividend, kind),
        lambda: audit_factor(10.0, 9.0, None, dividend, kind),
    ):
        with pytest.raises(ReturnRefused) as refused:
            call()
        assert refused.value.code == code


@pytest.mark.parametrize("price", [0.0, -1.0, float("inf"), float("nan"), None])
def test_a_bad_price_is_refused(price):
    with pytest.raises(ReturnRefused, match="price_invalid"):
        gross_return(price, 10.0)
    with pytest.raises(ReturnRefused, match="price_invalid"):
        gross_return(10.0, price)
