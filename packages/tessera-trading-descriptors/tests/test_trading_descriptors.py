"""Point-in-time descriptors on small synthetic companies, checked against hand arithmetic."""

from __future__ import annotations

import itertools
import json
import random
from datetime import date, timedelta

import pytest
from tessera_connector_edgar import EdgarCompanyFactsConnector, EdgarSubmissionsConnector
from tessera_trading_descriptors import (
    DESCRIPTOR_FIELDS,
    BetaRule,
    DescriptorInputs,
    DescriptorRefused,
    DescriptorRule,
    FactRow,
    IdentityRecord,
    compute_descriptors,
    coverage_report,
    descriptor_history,
    entity_of_cik,
)
from tessera_trading_panel import Panel, PanelRefused, PitRow, SessionStamp

from tessera_control.connector_kit import RawPayload

SHARES = "dei/EntityCommonStockSharesOutstanding/shares"
EQUITY = "us-gaap/StockholdersEquity/USD"
REVENUE = "us-gaap/Revenues/USD"
CONTRACT_REVENUE = "us-gaap/RevenueFromContractWithCustomerExcludingAssessedTax/USD"
GROSS = "us-gaap/GrossProfit/USD"
OPERATING = "us-gaap/OperatingIncomeLoss/USD"
NET = "us-gaap/NetIncomeLoss/USD"
ACME, CO = "ACME", entity_of_cik(100)
FILED = "2041-02-20T05:00:00Z"
AS_OF = "2041-03-08T00:00:00Z"
SMALL_BETA = DescriptorRule(beta=BetaRule(window=4, min_observations=3, lookback=10))


def fact(field, value, *, end="2040-12-31", start="", known=FILED, entity=CO, **more):
    return FactRow(entity, field, end, known, value, period_start=start, **more)


def annual(field, value, **more):
    return fact(field, value, start="2040-01-01", **more)


def cell(security, field, day, value, known=None):
    return PitRow(
        security, field, f"{day}T00:00:00Z", known or f"{day}T22:00:00Z", value, dimension="1d"
    )


def identity(security=ACME, entity=CO, known="2040-01-02T00:00:00Z", sic="3571", **more):
    return IdentityRecord(security, entity, known, sic=sic, **more)


FACTS = (
    fact(SHARES, 1000, end="2041-02-10"),
    fact(EQUITY, 5000),
    annual(REVENUE, 8000),
    annual(GROSS, 3200),
    annual(OPERATING, 1600),
    annual(NET, 800),
)
PRICES = (cell(ACME, "close", "2041-03-06", 19.0), cell(ACME, "close", "2041-03-07", 20.0))


def run(facts=FACTS, identities=None, market=PRICES, as_of=AS_OF, classifications=(), **more):
    rows = (identity(),) if identities is None else identities
    return compute_descriptors(
        DescriptorInputs(facts, rows, market, classifications), as_of, **more
    )


# -- values --------------------------------------------------------------------------------


def test_every_fundamental_descriptor_matches_the_hand_arithmetic():
    acme = run()[ACME]
    assert acme["market_cap"].value == 20_000.0  # 1000 shares x 20
    assert acme["book_to_market"].value == 0.25  # 5000 / 20000
    assert acme["earnings_to_price"].value == 0.04  # 800 / 20000
    assert acme["gross_margin"].value == 0.4  # 3200 / 8000
    assert acme["operating_margin"].value == 0.2  # 1600 / 8000
    assert acme["net_margin"].value == 0.1  # 800 / 8000
    assert acme["sector"].value == "manufacturing"
    assert acme["sector"].evidence["sic_major_group"] == "35"
    assert acme["market_cap"].evidence["price_session"] == "2041-03-07"
    assert acme.missing == {"beta": "insufficient_beta_observations"}


def test_a_loss_and_negative_equity_are_values_not_gaps():
    acme = run((FACTS[0], fact(EQUITY, -1000), annual(REVENUE, 8000), annual(NET, -400)))[ACME]
    assert acme["book_to_market"].value == -0.05
    assert acme["earnings_to_price"].value == -0.02
    assert acme["net_margin"].value == -0.05


def test_share_classes_are_summed_only_without_a_whole_company_count():
    classes = (
        fact(SHARES, 600, end="2041-02-10", member="class=A"),
        fact(SHARES, 100, end="2041-02-10", member="class=B"),
    )
    found = run(classes)[ACME]["market_cap"]
    assert found.value == 14_000.0  # (600 + 100) x 20
    assert found.evidence["shares"]["basis"] == "member_sum"
    assert found.evidence["shares"]["members"] == ["class=A", "class=B"]
    same_day = run((*classes, FACTS[0]))[ACME]["market_cap"]
    assert same_day.value == 20_000.0
    assert "ignored_newer_members" not in same_day.evidence["shares"]


def test_newer_share_classes_never_replace_a_whole_company_count():
    whole = fact(SHARES, 900, end="2040-10-10", known="2040-11-01T00:00:00Z")
    part = fact(SHARES, 100, end="2041-02-10", member="class=B")
    found = run((whole, part))[ACME]["market_cap"]
    assert found.value == 18_000.0  # 900 x 20, not 100 x 20
    assert found.evidence["shares"]["basis"] == "instant"
    assert found.evidence["shares"]["ignored_newer_members"] == ["class=B"]


def test_a_partial_set_of_share_classes_is_missing_not_the_company():
    before = [
        fact(SHARES, n, end="2040-10-10", known="2040-11-01T00:00:00Z", member=f"class={c}")
        for n, c in ((600, "A"), (100, "B"), (50, "C"))
    ]
    now = [
        fact(SHARES, n, end="2041-02-10", member=f"class={c}") for n, c in ((600, "A"), (9, "B"))
    ]
    found = run((*before, *now))[ACME]["market_cap"]
    assert (found.value, found.reason) == (None, "shares_incomplete")
    assert "without class=C" in found.detail
    assert run(now[:1])[ACME]["market_cap"].reason == "shares_incomplete"  # one class alone
    assert run(now)[ACME]["market_cap"].value == 609 * 20.0


def test_a_split_after_the_share_count_restates_it_to_the_price_day():
    market = (
        *PRICES,
        cell(ACME, "split_multiplier", "2041-02-10", 5.0),  # already in the count
        cell(ACME, "split_multiplier", "2041-03-03", 2.0),
        cell(ACME, "split_multiplier", "2041-03-10", 3.0, "2041-03-01T00:00:00Z"),  # not yet
    )
    assert run(market=market)[ACME]["market_cap"].value == 40_000.0  # 1000 x 2 x 20
    # The count is of 2041-03-07 and the last price is older: undo the split between them.
    late = fact(SHARES, 2000, end="2041-03-07", known="2041-03-07T12:00:00Z")
    market = (PRICES[0], cell(ACME, "split_multiplier", "2041-03-07", 2.0))
    assert run((late,), market=market)[ACME]["market_cap"].value == 19_000.0


def test_flows_use_four_adjoining_quarters_when_they_end_later_than_the_year():
    quarters = [
        ("2040-04-01", "2040-06-30", 100),
        ("2040-07-01", "2040-09-30", 110),
        ("2040-10-01", "2040-12-31", 120),
        ("2041-01-01", "2041-03-31", 170),
    ]
    known = "2041-05-01T00:00:00Z"
    rows = [fact(NET, v, start=s, end=e, known=known) for s, e, v in quarters]
    rows += [fact(REVENUE, 10 * v, start=s, end=e, known=known) for s, e, v in quarters]
    market = (cell(ACME, "close", "2041-05-01", 10.0),)
    acme = run((*FACTS, *rows), market=market, as_of="2041-05-02T00:00:00Z")[ACME]
    assert acme["earnings_to_price"].value == 0.05  # (100+110+120+170) / 10000
    assert acme["earnings_to_price"].evidence["net_income"]["basis"] == "ttm"
    assert acme["net_margin"].value == 0.1  # 500 / 5000
    assert acme["gross_margin"].evidence["revenue"]["basis"] == "annual"  # no quarterly gross
    # With a quarter missing the last full year is used, never a partial sum.
    gap = run((*FACTS, *rows[:2], *rows[3:]), market=market, as_of="2041-05-02T00:00:00Z")[ACME]
    assert gap["earnings_to_price"].value == 0.08  # 800 / 10000
    assert gap["earnings_to_price"].evidence["net_income"]["basis"] == "annual"


def test_margins_need_the_same_period_and_follow_a_change_of_revenue_concept():
    old = annual(REVENUE, 9999, known="2041-02-19T00:00:00Z", end="2040-12-30")
    new = annual(CONTRACT_REVENUE, 4000)
    acme = run((*FACTS[3:], old, new))[ACME]
    assert acme["net_margin"].value == 0.2  # 800 / 4000, the revenue of the same days
    assert run((*FACTS[3:], old))[ACME].missing["net_margin"] == "period_mismatch"


def test_the_revenue_field_known_last_wins_for_one_period():
    listed_first = annual(REVENUE, 8000)
    restated = annual(CONTRACT_REVENUE, 4000, known="2041-03-01T05:00:00Z")
    found = run((*FACTS[3:], listed_first, restated))[ACME]["net_margin"]
    assert found.value == 0.2  # 800 / 4000
    assert found.evidence["revenue"]["field"] == CONTRACT_REVENUE
    # Known together, the order of the rule decides; before the restatement it is not seen.
    tied = run((*FACTS[3:], listed_first, annual(CONTRACT_REVENUE, 4000)))[ACME]["net_margin"]
    assert (tied.value, tied.evidence["revenue"]["field"]) == (0.1, REVENUE)
    early = run((*FACTS[3:], listed_first, restated), as_of="2041-02-28")[ACME]["net_margin"]
    assert early.value == 0.1


def test_a_restatement_that_moves_the_first_day_wins_from_its_known_at():
    first = annual(NET, 800)  # 366 days
    moved = fact(NET, 400, start="2039-12-22", known="2041-03-01T05:00:00Z")  # 376 days
    rows = (FACTS[0], first, moved)
    assert run(rows)[ACME]["earnings_to_price"].value == 0.02
    assert (
        run(rows, as_of="2041-02-28", market=(cell(ACME, "close", "2041-02-27", 20.0),))[ACME][
            "earnings_to_price"
        ].value
        == 0.04
    )


QUARTERS = (
    ("2040-01-01", "2040-03-31"),
    ("2040-04-01", "2040-06-30"),
    ("2040-07-01", "2040-09-30"),
    ("2040-10-01", "2040-12-31"),
)


def test_a_restated_quarter_with_a_new_first_day_wins():
    rows = [fact(NET, 100, start=s, end=e) for s, e in QUARTERS]
    late = "2041-03-01T05:00:00Z"
    moved = fact(NET, 500, start="2039-12-27", end="2040-03-31", known=late)
    found = run((FACTS[0], *rows, moved))[ACME]["earnings_to_price"]
    assert found.value == 0.04  # (500 + 3 x 100) / 20000
    assert found.evidence["net_income"]["period_start"] == "2039-12-27"


LATE = "2041-03-01T05:00:00Z"
OLDER_YEAR = [
    fact(field, value, start="2039-01-01", end="2039-12-31", known="2040-02-20T05:00:00Z")
    for field, value in ((NET, 1), (REVENUE, 2))
]


def test_a_margin_never_uses_revenue_that_was_superseded():
    moved = {"start": "2039-12-22", "known": LATE}
    rows = [*OLDER_YEAR, annual(NET, 800), annual(REVENUE, 8000), fact(REVENUE, 4000, **moved)]
    assert run(rows, as_of="2041-02-28")[ACME]["net_margin"].value == 0.1  # not restated yet
    found = run(rows)[ACME]["net_margin"]
    assert (found.value, found.reason) == (None, "period_mismatch")
    # Quarters with the old revenue are no way round it.
    quarters = [
        fact(f, n, start=s, end=e) for f, n in ((NET, 1), (REVENUE, 9)) for s, e in QUARTERS
    ]
    assert run((*rows, *quarters))[ACME].missing["net_margin"] == "period_mismatch"
    # Once both are restated for the same days they match again.
    both = run((*rows, fact(NET, 1000, **moved)))[ACME]["net_margin"]
    assert both.value == 0.25  # 1000 / 4000
    assert both.evidence["revenue"]["period_start"] == "2039-12-22"


def _year(field, value, skip=None):
    return [fact(field, value, start=s, end=e) for s, e in QUARTERS if e != skip]


@pytest.mark.parametrize("index", [1, 2, 3])
def test_a_restated_quarter_that_no_longer_adjoins_keeps_the_year(index):
    end = QUARTERS[index][1]
    start = (date.fromisoformat(QUARTERS[index][0]) + timedelta(days=5)).isoformat()
    rows = [FACTS[0], *OLDER_YEAR, *_year(NET, 100), *_year(REVENUE, 1000)]
    moved = [fact(f, n, start=start, end=end, known=LATE) for f, n in ((NET, 500), (REVENUE, 5000))]
    found = run((*rows, *moved))[ACME]
    income = found["earnings_to_price"]
    assert income.value == 0.02  # 4 x 100 / 20000: the version of the quarter that adjoins
    assert income.evidence["net_income"]["period_end"] == "2040-12-31"
    assert income.evidence["net_income"]["superseded_quarters"] == [end]
    assert found["net_margin"].value == 0.1  # both sides use the older version
    assert found["net_margin"].evidence["revenue"]["superseded_quarters"] == [end]
    one_side = run((*rows, moved[1]))[ACME]
    assert one_side.missing["net_margin"] == "period_mismatch"
    assert "superseded_quarters" not in one_side["earnings_to_price"].evidence["net_income"]
    # When its neighbour is restated to match, the restated quarters are used.
    before_start, before_end = QUARTERS[index - 1]
    joined = (date.fromisoformat(before_end) + timedelta(days=5)).isoformat()
    neighbour = fact(NET, 300, start=before_start, end=joined, known=LATE)
    restated = run((*rows, moved[0], neighbour))[ACME]["earnings_to_price"]
    assert restated.value == 0.05  # (500 + 300 + 2 x 100) / 20000
    assert "superseded_quarters" not in restated.evidence["net_income"]


def test_quarters_that_cannot_make_a_year_are_a_reason_not_an_older_year():
    end = QUARTERS[2][1]
    moved = [fact(f, 500, start="2040-07-06", end=end, known=LATE) for f in (NET, REVENUE)]
    rows = [FACTS[0], *OLDER_YEAR, *_year(NET, 100, skip=end), *_year(REVENUE, 1000, skip=end)]
    found = run((*rows, *moved))[ACME]
    assert found.missing["earnings_to_price"] == "quarters_inconsistent"
    assert found.missing["net_margin"] == "quarters_inconsistent"
    assert (
        run((*rows[:1], *rows[3:], *moved))[ACME].missing["net_margin"] == "quarters_inconsistent"
    )
    # A quarter that was never reported is an ordinary gap, and so is a year only one side has.
    assert run(rows)[ACME]["earnings_to_price"].value == 1 / 20_000
    revenue_by_year = [r for r in (*rows, *moved) if r.field != REVENUE or r in OLDER_YEAR]
    assert run(revenue_by_year)[ACME]["net_margin"].value == 0.5  # 1 / 2 of 2039
    # An annual figure for the same end settles it.
    settled = run((*rows, *moved, annual(NET, 800), annual(REVENUE, 8000)))[ACME]
    assert settled["earnings_to_price"].value == 0.04
    assert settled["net_margin"].value == 0.1


def test_quarterly_revenue_matches_quarterly_income_even_beside_an_annual_figure():
    rows = [fact(NET, 100, start=s, end=e) for s, e in QUARTERS]
    rows += [fact(REVENUE, 1000, start=s, end=e) for s, e in QUARTERS]
    older = [
        fact(field, value, start="2039-01-01", end="2039-12-31", known="2040-02-20T05:00:00Z")
        for field, value in ((NET, 1), (REVENUE, 2))
    ]
    found = run((*rows, *older, annual(NET, 800)))[ACME]["net_margin"]
    assert found.value == 0.1  # 400 / 4000 of 2040, not 1 / 2 of 2039
    assert found.evidence["revenue"]["basis"] == found.evidence["net_income"]["basis"] == "ttm"


def test_only_the_amount_that_is_used_must_be_a_number():
    old = {"known": "2040-02-20T05:00:00Z", "end": "2039-12-31"}
    junk = [fact(f, "n/a", start="2039-01-01", **old) for f in (NET, REVENUE)]
    junk.append(fact(EQUITY, "n/a", **old))
    junk += [fact(NET, "n/a", start="2039-10-01", **old)]
    assert run((*FACTS, *junk)).to_json() == run().to_json()
    bad = run((*FACTS[:3], annual(NET, "n/a")))[ACME]
    assert bad.missing["net_margin"] == bad.missing["earnings_to_price"] == "fact_not_numeric"


# -- beta ----------------------------------------------------------------------------------

DAYS = ("2041-03-01", "2041-03-04", "2041-03-05", "2041-03-06", "2041-03-07")


def returns(security, values, days=DAYS):
    return [
        cell(security, "total_return", d, v) for d, v in zip(days, values, strict=True) if v != ""
    ]


def test_beta_is_the_slope_on_the_benchmark_over_the_window():
    market = (
        *returns("MKT", (0.5, 0.01, -0.01, 0.02, -0.02)),
        *returns(ACME, (-0.9, 0.02, -0.02, 0.05, -0.05)),  # the first day is outside the window
    )
    found = run(market=market, rule=SMALL_BETA, benchmark="MKT")
    # Means are 0. Cov: .0002 + .0002 + .001 + .001 = .0024; var: .0001 x 2 + .0004 x 2 = .001.
    assert found[ACME]["beta"].value == pytest.approx(2.4)
    assert found[ACME]["beta"].evidence == {
        "observations": 4,
        "first_session": "2041-03-04",
        "last_session": "2041-03-07",
    }
    assert [n.security for n in found.names] == [ACME]  # the benchmark is not a name


def test_beta_defaults_to_the_equal_weighted_market():
    # Market: .02, -.02, .04, -.04. A is half of it and B one and a half times it.
    market = (
        *returns("A", (0.01, -0.01, 0.02, -0.02), DAYS[1:]),
        *returns("B", (0.03, -0.03, 0.06, -0.06), DAYS[1:]),
    )
    found = run(identities=(), market=market, rule=SMALL_BETA)
    assert found["A"]["beta"].value == pytest.approx(0.5)
    assert found["B"]["beta"].value == pytest.approx(1.5)
    # The names asked for do not change the market they are measured against.
    alone = run(identities=(), market=market, rule=SMALL_BETA, names=["A"])
    assert alone["A"]["beta"] == found["A"]["beta"]


@pytest.mark.parametrize(
    ("bench", "ours", "as_of", "reason"),
    [
        ((0.1, 0.01, 0.02, 0.03, 0.04), ("", "", "", 0.1, 0.2), AS_OF, "few"),
        ((0.1,) * 5, (0.1, 0.2, 0.3, 0.4, 0.5), AS_OF, "beta_undefined"),
        ((0.1, 0.2, 0.3, 0.4, 0.5),) * 2 + ("2041-03-15T00:00:00Z", "returns_stale"),
        ((0.1, 0.2, 0.3, 0.4, 0.5),) * 2 + ("2041-03-06T00:00:00Z", None),
        ((0.1, 0.2, 0.3, 0.4, 0.5),) * 2 + ("2041-03-05T00:00:00Z", "few"),
    ],
)
def test_beta_without_enough_known_returns_has_a_reason(bench, ours, as_of, reason):
    market = (*returns("MKT", bench), *returns(ACME, ours))
    found = run(market=market, rule=SMALL_BETA, benchmark="MKT", as_of=as_of, names=[ACME])
    value = found[ACME]["beta"]
    assert value.reason == ("insufficient_beta_observations" if reason == "few" else reason)
    assert (value.value is None) is (reason is not None)


def test_a_benchmark_without_any_returns_is_refused_not_reported_as_a_gap():
    market = (*returns("MKT", (0.1, 0.2, 0.3, 0.4, 0.5)), *PRICES)
    for wrong in ("MTK", ACME):  # mistyped; and one with closes but no returns
        with pytest.raises(DescriptorRefused, match="missing_benchmark"):
            run(market=market, benchmark=wrong)
    with pytest.raises(DescriptorRefused, match="missing_benchmark"):
        run(market=_panel(), benchmark="MTK")
    # A real benchmark whose returns start later is a gap at an earlier time.
    early = run(market=market, benchmark="MKT", as_of="2041-02-20", names=[ACME])
    assert early[ACME]["beta"].reason == "insufficient_beta_observations"


def test_a_single_name_is_never_its_own_market():
    found = run(market=returns(ACME, (0.1, 0.2, 0.3, 0.4, 0.5)), rule=SMALL_BETA)
    assert found[ACME]["beta"].reason == "insufficient_beta_observations"


# -- a Panel as the market -----------------------------------------------------------------


IN_PANEL = fact(SHARES, 1000, end="2041-03-04", known="2041-03-04T12:00:00Z")


def _panel(policy="provisional_events", extra=()):
    closes = {"MKT": (100, 101, 99.99, 101.9898), ACME: (40, 40.8, 19.992, 20.79168)}
    rows = [
        cell(name, "close", day, float(value))
        for name, values in closes.items()
        for day, value in zip(DAYS[1:], values, strict=True)
    ]
    rows.append(cell(ACME, "split.provisional", "2041-03-06", "1:2"))
    rows.extend(extra)
    stamps = tuple(SessionStamp(day, f"{day}T22:00:00Z") for day in DAYS[1:])
    return Panel(stamps, tuple(rows), AS_OF, policy, ({"kind": "synthetic"},), label="synthetic")


def test_a_panel_gives_prices_split_adjusted_returns_and_shares():
    rule = DescriptorRule(beta=BetaRule(window=3, min_observations=3, lookback=3))
    acme = run((IN_PANEL,), market=_panel(), rule=rule, benchmark="MKT")[ACME]
    # MKT: +1%, -1%, +2%. ACME: +2%, -2% (19.992 x 2 / 40.8), +4%: twice the market.
    assert acme["beta"].value == pytest.approx(2.0)
    assert acme["market_cap"].value == pytest.approx(1000 * 2 * 20.79168)
    early = run(
        (IN_PANEL,), market=_panel(), rule=rule, benchmark="MKT", as_of="2041-03-05T23:00:00Z"
    )[ACME]
    assert early["market_cap"].value == pytest.approx(40_800.0)
    assert early["beta"].reason == "insufficient_beta_observations"
    before = run(market=_panel(), names=[ACME], as_of="2041-03-01T00:00:00Z")[ACME]
    assert before["market_cap"].reason == "missing_price"


def test_a_panel_that_cannot_know_a_split_yet_says_so_and_a_cut_is_not_passed():
    found = run((IN_PANEL, FACTS[1]), market=_panel("strict_settled"))[ACME]
    assert found["market_cap"].evidence["splits_unsettled"] is True
    assert found["book_to_market"].evidence["splits_unsettled"] is True
    with pytest.raises(DescriptorRefused, match="after_cut"):
        run(market=_panel(), as_of="2041-03-09T00:00:00Z")


def test_a_share_count_from_before_the_panel_gives_no_market_cap():
    acme = run(market=_panel())[ACME]  # counted on 2041-02-10; the panel starts on 2041-03-04
    for field in ("market_cap", "book_to_market", "earnings_to_price"):
        assert (acme[field].value, acme[field].reason) == (None, "split_history_short")
    assert acme["net_margin"].covered
    # Also when the panel happens to hold an earlier split row: others may be missing.
    split = cell(ACME, "split.provisional", "2041-02-20", "1:2")
    assert run(market=_panel(extra=[split]))[ACME].missing["market_cap"] == "split_history_short"


@pytest.mark.parametrize("policy", ["provisional_events", "strict_settled"])
def test_a_panel_split_that_is_null_or_off_session_is_unresolved(policy):
    name = "split" if policy == "strict_settled" else "split.provisional"
    days = ("2041-03-01", "2041-03-07", "2041-03-09")
    stamps = tuple(SessionStamp(day, f"{day}T22:00:00Z") for day in (days[0], days[1]))

    def cap(day, value, end="2041-03-01"):
        rows = (
            cell(ACME, "close", days[1], 20.0),
            cell(ACME, name, day, value, "2041-03-07T21:00:00Z"),
        )
        panel = Panel(stamps, rows, AS_OF, policy, ({"kind": "synthetic"},), label="synthetic")
        shares = fact(SHARES, 1000, end=end, known="2041-03-07T12:00:00Z")
        return run((shares,), market=panel)[ACME]["market_cap"]

    assert cap("2041-03-03", "1:2").reason == "split_unresolved"  # not a session
    assert cap("2041-03-07", None).reason == "split_unresolved"
    assert cap("2041-03-07", "1:2").value == 40_000.0
    assert cap("2041-03-03", "1:2", end="2041-03-04").value == 20_000.0  # before the span


XS, XS_OTHER = "historicaldata.net:xs:ACME", "historicaldata.net:xs:OTHER"


def _corrected_cap(policy, stored, corrections, end="2041-03-06"):
    """The market cap of ``XS`` with ``stored`` as its split cell of 2041-03-07. Each correction is
    ``(entity, field, text)`` for that day, known after the cell."""
    name = "split" if policy == "strict_settled" else "split.provisional"
    rows = [
        cell(entity, "close", day, 20.0)
        for entity in (XS, XS_OTHER)
        for day in ("2041-03-06", "2041-03-07")
    ]
    rows.append(cell(XS, name, "2041-03-07", stored))
    rows += [
        PitRow(entity, f"correction.{field}", "2041-03-07T00:00:00Z", "2041-03-07T23:00:00Z", text)
        for entity, field, text in corrections
    ]
    stamps = tuple(SessionStamp(d, f"{d}T22:00:00Z") for d in ("2041-03-06", "2041-03-07"))
    panel = Panel(stamps, tuple(rows), AS_OF, policy, ({"kind": "synthetic"},), label="synthetic")
    shares = fact(SHARES, 1000, end=end, known="2041-03-07T12:00:00Z")
    return run((shares,), [identity(XS)], panel)[XS]["market_cap"]


@pytest.mark.parametrize("policy", ["provisional_events", "strict_settled"])
def test_only_its_own_split_correction_resolves_a_null_split(policy):
    other = (XS_OTHER, "split", "1:3")
    dividend = [(XS, "dividend", "0.5"), (XS, "dividend_type", "CD")]
    for corrections in ([], [other], dividend, [other, *dividend], [(XS, "split", "")]):
        assert _corrected_cap(policy, None, corrections).reason == "split_unresolved"
    own = _corrected_cap(policy, None, [other, (XS, "split", "1:2")])
    assert own.value == 40_000.0  # 1000 x 2 x 20
    # A split that is there stays under another's correction, and its own can withdraw it.
    assert _corrected_cap(policy, "1:2", [other]).value == 40_000.0
    assert _corrected_cap(policy, "1:2", [(XS, "split", "")]).value == 20_000.0


def test_a_security_that_joins_the_panel_after_its_share_count_is_flagged():
    late = [
        cell("LATE", "close", day, 10.0) for day in DAYS[3:]
    ]  # the panel starts two days before
    market, who = _panel(extra=late), [identity("LATE")]
    found = run((IN_PANEL, FACTS[1]), who, market)["LATE"]
    assert found["market_cap"].value == 10_000.0
    assert found["market_cap"].evidence["split_history_short"] is True
    assert found["book_to_market"].evidence["split_history_short"] is True
    counted_later = fact(SHARES, 1000, end=DAYS[3], known="2041-03-07T12:00:00Z")
    full = run((counted_later,), who, market)["LATE"]["market_cap"]
    assert "split_history_short" not in full.evidence
    first_day = run((IN_PANEL,), market=market)[ACME]["market_cap"]
    assert "split_history_short" not in first_day.evidence


BETA_DAYS = ("2041-02-25", "2041-02-26", "2041-02-27", "2041-02-28", *DAYS[1:])
MOVES = {
    "MKT": (0.01, -0.02, 0.03, -0.01, 0.02, -0.03, 0.01),
    ACME: (0.02, -0.04, 0.06, -0.02, 0.04, -0.06, 0.02),  # twice MKT
    "B": (0.03, 0.01, -0.02, 0.02, -0.01, 0.01, -0.03),
    "C": (-0.01, 0.02, 0.01, -0.03, 0.03, 0.02, -0.02),
}


def _beta_panel(split, policy="provisional_events", splitting=ACME):
    """Closes that follow ``MOVES``; the close of ``splitting`` halves on 2041-03-04, a Monday.
    ``split`` is its ``(day, value)`` cell."""
    rows = []
    for name, moves in MOVES.items():
        price = 100.0
        for day, move in zip(BETA_DAYS, (0.0, *moves), strict=True):
            price *= (1 + move) * (0.5 if (name, day) == (splitting, "2041-03-04") else 1)
            rows.append(cell(name, "close", day, price))
    field = "split" if policy == "strict_settled" else "split.provisional"
    rows.append(cell(splitting, field, *split, "2041-03-04T21:00:00Z"))
    stamps = tuple(SessionStamp(day, f"{day}T22:00:00Z") for day in BETA_DAYS)
    return Panel(stamps, tuple(rows), AS_OF, policy, ({"kind": "synthetic"},), label="synthetic")


def _slope(ours, market):
    a, b = sum(ours) / len(ours), sum(market) / len(market)
    joint = sum((x - a) * (y - b) for x, y in zip(ours, market, strict=True))
    return joint / sum((y - b) ** 2 for y in market)


BETA_RULE = DescriptorRule(beta=BetaRule(window=7, min_observations=3, lookback=8))
UNRESOLVED = [("2041-03-04", None), ("2041-03-02", None), ("2041-03-02", "1:2")]


@pytest.mark.parametrize("split", UNRESOLVED)
def test_an_unresolved_split_never_enters_its_own_or_another_beta(split):
    """2041-03-04 is the fourth return; 2041-03-02 is a Saturday before it."""
    names = [ACME, "B", "C"]
    found = run(market=_beta_panel(split), rule=BETA_RULE, benchmark="MKT", names=names)
    assert found[ACME]["beta"].value == pytest.approx(2.0)
    assert found[ACME]["beta"].evidence["observations"] == 6
    assert found["B"]["beta"].evidence["observations"] == 7
    # Without a benchmark the splitting name leaves that day's market, not the day the market.
    found = run(market=_beta_panel(split), rule=BETA_RULE, names=names)
    market = [
        sum(day) / len(day)
        for day in (
            [moves[i] for name, moves in MOVES.items() if (name, i) != (ACME, 3)] for i in range(7)
        )
    ]
    for name in ("B", "C"):
        assert found[name]["beta"].value == pytest.approx(_slope(MOVES[name], market))
        assert found[name]["beta"].evidence["observations"] == 7
    ours, theirs = ([x for i, x in enumerate(m) if i != 3] for m in (MOVES[ACME], market))
    assert found[ACME]["beta"].value == pytest.approx(_slope(ours, theirs))


@pytest.mark.parametrize("split", UNRESOLVED)
def test_an_unresolved_split_of_the_benchmark_drops_the_day_for_every_name(split):
    market = _beta_panel(split, splitting="MKT")
    found = run(market=market, rule=BETA_RULE, benchmark="MKT", names=[ACME, "B"])
    assert found[ACME]["beta"].value == pytest.approx(2.0)
    assert found[ACME]["beta"].evidence["observations"] == 6
    assert found["B"]["beta"].evidence["observations"] == 6


def test_a_resolved_split_keeps_every_return_and_strict_replay_drops_a_null_one():
    def beta(*panel):
        market = _beta_panel(*panel)
        return run(market=market, rule=BETA_RULE, benchmark="MKT", names=[ACME])[ACME]["beta"]

    assert beta(("2041-03-04", "1:2")).value == pytest.approx(2.0)
    assert beta(("2041-03-04", "1:2")).evidence["observations"] == 7
    # Only days with an event cell are settled this early, so no usable return is left.
    assert beta(("2041-03-04", None), "strict_settled").reason == "insufficient_beta_observations"


def test_a_split_row_never_changes_a_given_total_return():
    market = (*returns("MKT", (0.5, 0.01, -0.01, 0.02, -0.02)), *returns(ACME, (0.1,) * 5))
    plain = run(market=market, rule=SMALL_BETA, benchmark="MKT")[ACME]["beta"]
    for value in (None, 2.0):
        rows = (*market, cell(ACME, "split_multiplier", "2041-03-06", value))
        assert run(market=rows, rule=SMALL_BETA, benchmark="MKT")[ACME]["beta"] == plain


@pytest.mark.parametrize("kind", ["panel", "rows"])
def test_a_share_count_dated_after_the_last_market_row_is_flagged(kind):
    if kind == "panel":
        stamps = tuple(SessionStamp(day, f"{day}T22:00:00Z") for day in DAYS[1:])
        # A split announced for later says nothing about the days before it.
        rows = (*PRICES, cell(ACME, "split.provisional", "2041-03-12", "1:2", FILED))
        market = Panel(
            stamps, rows, "2041-03-12T00:00:00Z", "provisional_events", ({"kind": "synthetic"},)
        )
    else:  # another security's later rows prove nothing
        market = (*PRICES, cell("B", "close", "2041-03-11", 1.0))

    def found(day):
        facts = (fact(SHARES, 1000, end=day, known="2041-03-11T12:00:00Z"), FACTS[1])
        return run(facts, market=market, as_of="2041-03-12T00:00:00Z")[ACME]

    late = found("2041-03-11")
    assert late["market_cap"].value == 20_000.0
    assert late["market_cap"].evidence["split_history_short"] is True
    assert late["book_to_market"].evidence["split_history_short"] is True
    for day in ("2041-03-06", "2041-03-07"):
        assert "split_history_short" not in found(day)["market_cap"].evidence


def test_a_null_split_row_is_unresolved_not_no_split():
    market = (*PRICES, cell(ACME, "split_multiplier", "2041-03-03", None))
    assert run(market=market)[ACME].missing["market_cap"] == "split_unresolved"
    outside = (*PRICES, cell(ACME, "split_multiplier", "2041-02-10", None))
    assert run(market=outside)[ACME]["market_cap"].value == 20_000.0


def test_market_rows_that_start_after_the_share_count_are_flagged():
    acme = run()[ACME]  # counted on 2041-02-10; the first row is of 2041-03-06
    assert acme["market_cap"].evidence["split_history_short"] is True
    assert acme["book_to_market"].evidence["split_history_short"] is True
    other = cell("B", "close", "2041-02-10", 1.0)  # another security's rows prove nothing
    assert "split_history_short" in run(market=(*PRICES, other))[ACME]["market_cap"].evidence
    full = run(market=(*PRICES, cell(ACME, "close", "2041-02-10", 18.0)))[ACME]["market_cap"]
    assert full.value == 20_000.0
    assert "split_history_short" not in full.evidence


# -- point in time -------------------------------------------------------------------------

RESTATED = "2041-06-01T04:00:00Z"
LATER = (
    fact(SHARES, 5000, end="2041-02-10", known=RESTATED, accession="0000000100-41-000009"),
    fact(EQUITY, 1000, known=RESTATED),
    annual(REVENUE, 4000, known=RESTATED),
    annual(NET, 100, known=RESTATED),
    annual(GROSS, None, known=RESTATED, retracted=True),
)


def test_a_restatement_changes_only_what_is_computed_after_it():
    before = run().to_json()
    assert run((*FACTS, *LATER)).to_json() == before
    market = (*PRICES, cell(ACME, "close", "2041-06-03", 10.0))
    after = run((*FACTS, *LATER), market=market, as_of="2041-06-04T00:00:00Z")[ACME]
    assert after["market_cap"].value == 50_000.0  # 5000 x 10
    assert after["book_to_market"].value == 0.02  # 1000 / 50000
    assert after["net_margin"].value == 0.025  # 100 / 4000
    assert after["operating_margin"].value == 0.4  # 1600 / 4000
    assert after["gross_margin"].reason == "missing_gross_profit"  # withdrawn
    assert after["market_cap"].evidence["shares"]["accessions"] == ["0000000100-41-000009"]


def test_a_row_counts_from_the_very_instant_it_is_known():
    rows = (*FACTS, fact(EQUITY, 1000, known="2041-03-07T12:00:00Z"))
    just_before = run(rows, market=PRICES[:1], as_of="2041-03-07T11:59:59.999999Z")[ACME]
    at = run(rows, market=PRICES[:1], as_of="2041-03-07T12:00:00Z")[ACME]
    assert just_before["book_to_market"].value == pytest.approx(5000 / 19_000)
    assert at["book_to_market"].value == pytest.approx(1000 / 19_000)


def test_no_later_row_of_any_kind_alters_an_earlier_result():
    source = random.Random(4)
    days = [(date(2041, 1, 1) + timedelta(days=n)).isoformat() for n in range(66)]
    market = [
        cell(name, "total_return", day, source.gauss(0, 0.02))
        for name, day in itertools.product((ACME, "B", "C"), days)
    ] + list(PRICES)
    base = DescriptorInputs(FACTS, (identity(),), tuple(market))
    later = "2041-03-08T00:00:01Z"
    future = DescriptorInputs(
        (*FACTS, *LATER, fact(SHARES, 7, end="2041-03-01", known=later)),
        (
            identity(),
            identity(entity=entity_of_cik(200), known=later, sic="6021"),
            identity(known=later, sic="6021", effective="2040-01-02"),  # a corrected record
            identity("NEW", known=later),
        ),
        (
            *market,
            cell(ACME, "close", "2041-03-07", 99.0, later),
            cell(ACME, "split_multiplier", "2041-03-05", 4.0, later),
            cell(ACME, "total_return", days[-1], 0.9, later),
            cell("NEW", "total_return", days[-1], 0.9, later),
        ),
        (PitRow(CO, "edgar.filer_sic", "2041-03-08T00:00:00Z", later, "6021"),),
    )
    expected = compute_descriptors(base, AS_OF)
    assert expected[ACME]["beta"].covered
    assert compute_descriptors(future, AS_OF).to_json() == expected.to_json()
    assert compute_descriptors(future, "2041-03-08T00:00:01Z").digest != expected.digest


@pytest.mark.parametrize("policy", ["provisional_events", "strict_settled"])
def test_nothing_known_later_alters_an_earlier_result_from_a_panel(policy):
    facts = (IN_PANEL, *FACTS[1:])
    rule = DescriptorRule(beta=BetaRule(window=3, min_observations=2, lookback=3))
    base = _panel(policy)
    later = "2041-03-08T00:00:01Z"
    split = "split" if policy == "strict_settled" else "split.provisional"
    grown = base.with_rows(
        [
            cell(ACME, "close", "2041-03-07", 99.0, later),  # a corrected price
            cell("MKT", "close", "2041-03-05", 50.0, later),
            cell(ACME, split, "2041-03-07", "1:4", later),  # a late split
            cell(ACME, split, "2041-03-05", None, later),
            cell(ACME, "close", "2041-03-10", 7.0),
            cell("MKT", "close", "2041-03-10", 7.0),
            cell("NEW", "close", "2041-03-10", 7.0),
        ],
        stamps=[SessionStamp("2041-03-10", "2041-03-10T22:00:00Z")],
        as_of="2041-07-01T00:00:00Z",
    )
    reversed_period = {
        "entity": CO,
        "field": NET,
        "event_time": "2040-12-31T00:00:00Z",
        "dimension": "start=2041-01-01",
        "known_at": later,
        "value": 1,
    }
    more = (
        *facts,
        *LATER,
        fact(SHARES, 7, end="2041-03-05", known=later),
        annual(CONTRACT_REVENUE, 1, known=later),
        fact(NET, 1, start="2039-12-28", known=later),
        reversed_period,
    )
    identities = (identity(), identity(entity=entity_of_cik(200), known=later, sic="6021"))
    times = ["2041-03-05T23:00:00Z", "2041-03-06T23:00:00Z", AS_OF]
    options = {"rule": rule, "benchmark": "MKT"}
    before = descriptor_history(DescriptorInputs(facts, (identity(),), base), times, **options)
    future = DescriptorInputs(more, identities, grown)
    after = descriptor_history(future, times, **options)
    assert before[-1][ACME]["market_cap"].covered
    assert before[-1][ACME]["net_margin"].covered
    assert before[-1][ACME]["beta"].covered is (policy == "provisional_events")
    assert [item.to_json() for item in after] == [item.to_json() for item in before]
    assert compute_descriptors(future, later, **options).digest != before[-1].digest


def test_input_order_does_not_matter_and_ties_are_resolved_or_refused():
    tied = (
        fact(EQUITY, 1, known=FILED, accession="0000000100-41-000002"),
        fact(EQUITY, 4000, known=FILED, accession="0000000100-41-000003"),
        fact(EQUITY, 2, known=FILED, accession="0000000100-41-000001"),
    )
    for rows in itertools.permutations(tied):
        assert run((FACTS[0], *rows))[ACME]["book_to_market"].value == 0.2  # 4000 / 20000
    with pytest.raises(PanelRefused, match="release_ambiguous"):
        run((fact(EQUITY, 1), fact(EQUITY, 2)))


def test_a_later_owner_of_a_security_does_not_leak_back():
    other = entity_of_cik(200)
    rows = (identity(symbol="OLD"), identity(entity=other, known=RESTATED, sic="6021"))
    assert run(identities=rows)[ACME].entity == CO
    assert run(identities=rows)[ACME].symbol == "OLD"
    late = run(identities=rows, as_of="2041-06-02T00:00:00Z")[ACME]
    assert (late.entity, late["sector"].value) == (other, "finance_insurance_real_estate")
    # Announced early, but in force only from its effective day.
    ahead = identity(entity=other, known="2041-01-05T00:00:00Z", effective="2041-04-01")
    assert run(identities=(identity(), ahead))[ACME].entity == CO
    assert run(identities=(identity(), ahead), as_of="2041-04-01T00:00:00Z")[ACME].entity == other


# -- sector sources ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sic", "filer", "sector", "reason"),
    [
        ("100", None, "agriculture_forestry_fishing", None),
        (7372, "3571", "services", None),
        (None, "3571", "manufacturing", None),
        (None, None, "unmapped", "missing_sic"),
        ("", "", "unmapped", "missing_sic"),
        ("ABC", "3571", "unmapped", "invalid_sic"),
        ("6800", None, "unmapped", "unmapped_sic"),
    ],
)
def test_the_sector_comes_from_the_identity_then_the_filer(sic, filer, sector, reason):
    rows = [PitRow(CO, "edgar.filer_sic", "2041-03-01T00:00:00Z", "2041-03-01T09:00:00Z", filer)]
    found = run(identities=(identity(sic=sic),), classifications=rows if filer is not None else ())
    assert (found[ACME]["sector"].value, found[ACME]["sector"].reason) == (sector, reason)


def test_rows_from_the_edgar_connectors_are_read_as_they_are():
    agent = "Example Research admin@example.com"
    period = {"start": "2040-01-01", "end": "2040-12-31", "filed": "2041-02-19", "form": "10-K"}
    accession = "0000000100-41-000001"
    units = {
        "Revenues": {"units": {"USD": [period | {"val": 8000, "accn": accession}]}},
        "NetIncomeLoss": {"units": {"USD": [period | {"val": 800, "accn": accession}]}},
    }
    facts = RawPayload(
        "https://data.sec.gov/api/xbrl/companyfacts/CIK0000000100.json",
        json.dumps({"cik": 100, "facts": {"us-gaap": units}}).encode(),
        "2041-03-01T09:00:00Z",
        "application/json",
    )
    filer = RawPayload(
        "https://data.sec.gov/submissions/CIK0000000100.json",
        json.dumps({"cik": "100", "sic": "7372", "filings": {"recent": {}}}).encode(),
        "2041-03-01T09:00:00Z",
        "application/json",
    )

    def rows(connector, payload):
        return [
            {
                "entity": o.entity,
                "field": o.field,
                "event_time": o.event_time,
                "dimension": o.dimension,
                "known_at": o.source_known_at,
                "value": o.value,
                "attributes": [list(pair) for pair in o.attributes],
            }
            for o in connector(user_agent=agent).normalize(payload)
        ]

    sics = rows(EdgarSubmissionsConnector, filer)
    acme = run(
        rows(EdgarCompanyFactsConnector, facts),
        [{"security": ACME, "cik": 100, "known_at": "2040-01-02T00:00:00Z"}],
        classifications=[row for row in sics if row["field"] == "edgar.filer_sic"],
    )[ACME]
    assert acme["net_margin"].value == 0.1
    assert acme["net_margin"].evidence["revenue"]["accessions"] == [accession]
    assert acme["sector"].value == "services"


@pytest.mark.parametrize("start", ["2041-01-01", "2040-02-31"])
@pytest.mark.parametrize("field", [NET, "us-gaap/SomethingUnused/USD"])
def test_a_connector_fact_with_an_impossible_period_is_counted_not_fatal(field, start):
    odd = {
        "entity": CO,
        "field": field,
        "event_time": "2040-12-31T00:00:00Z",
        "dimension": f"start={start}",
        "known_at": "2041-03-01T05:00:00Z",
        "value": 1,
        "attributes": [["accn", "0000000100-41-000001"], ["form", "10-K"]],
    }
    found = run((*FACTS, odd))
    assert found.bad_period_facts == found.to_json()["bad_period_facts"] == 1
    assert found.names == run().names
    assert run((*FACTS, odd), as_of="2041-02-28").bad_period_facts == 0  # not known yet
    with pytest.raises(PanelRefused):  # given by hand, the same period is a mistake
        run((*FACTS, odd | {"period_start": start}))


MISTYPED = fact(SHARES, 10, end="2042-01-31")  # known on 2041-02-20


def test_a_fact_dated_after_it_became_known_is_never_used():
    real = fact(SHARES, 1000, end="2041-10-31", known="2041-11-05T05:00:00Z")
    income = fact(NET, 7, start="2041-02-01", end="2042-01-31")
    rows = (MISTYPED, income, real, annual(NET, 800))
    market = (cell(ACME, "close", "2042-02-07", 20.0),)
    found = run(rows, market=market, as_of="2042-02-08T00:00:00Z")
    assert found[ACME]["market_cap"].value == 20_000.0  # 1000 x 20, not 10 x 20
    assert found[ACME]["earnings_to_price"].value == 0.04
    assert found.bad_period_facts == 2
    assert run(rows).bad_period_facts == 2  # counted from the time it is known
    assert run(rows, as_of="2041-02-19").bad_period_facts == 0


@pytest.mark.parametrize("end", ["2041-02-20", "2041-02-19", "2041-02-10"])
def test_a_fact_dated_up_to_the_day_it_became_known_is_used(end):
    found = run((fact(SHARES, 1000, end=end),))
    assert found[ACME]["market_cap"].value == 20_000.0
    assert found.bad_period_facts == 0
    after = (date.fromisoformat(FILED[:10]) + timedelta(days=1)).isoformat()
    assert run((fact(SHARES, 1000, end=after),)).bad_period_facts == 1


def test_the_connector_flag_for_a_mistyped_end_is_honoured():
    row = {
        "entity": CO,
        "field": SHARES,
        "event_time": "2041-02-10T00:00:00Z",
        "known_at": FILED,
        "value": 1000,
    }
    flagged = row | {"attributes": [["end_after_filed_implausible", "true"]]}
    assert FactRow.of(flagged).bad_period and not FactRow.of(row).bad_period
    found = run((flagged,))
    assert found[ACME].missing["market_cap"] == "missing_shares"
    assert found.bad_period_facts == 1
    # As the connector writes it.
    fact_json = {"end": "2042-03-31", "val": 10, "filed": "2041-02-19", "form": "10-K"}
    units = {"EntityCommonStockSharesOutstanding": {"units": {"shares": [fact_json]}}}
    payload = RawPayload(
        "https://data.sec.gov/api/xbrl/companyfacts/CIK0000000100.json",
        json.dumps({"cik": 100, "facts": {"dei": units}}).encode(),
        "2041-03-01T09:00:00Z",
        "application/json",
    )
    connector = EdgarCompanyFactsConnector(user_agent="Example Research admin@example.com")
    [item] = connector.normalize(payload)
    made = {
        name: getattr(item, name)
        for name in ("entity", "field", "event_time", "value", "attributes")
    }
    assert FactRow.of(made | {"known_at": item.source_known_at}).bad_period


# -- gaps and coverage ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("facts", "market", "reason"),
    [
        (FACTS[1:], PRICES, "missing_shares"),
        ((fact(SHARES, 0),), PRICES, "shares_not_positive"),
        ((fact(SHARES, "many"),), PRICES, "fact_not_numeric"),
        ((fact(SHARES, 10, end="2039-01-31"),), PRICES, "facts_stale"),
        ((fact(SHARES, 10, end="2042-01-31"),), PRICES, "missing_shares"),  # a mistyped year
        (FACTS, (), "missing_price"),
        (FACTS, (cell(ACME, "close", "2041-02-28", 20.0),), "price_stale"),
        (FACTS, (cell(ACME, "close", "2041-03-07", 0.0),), "price_invalid"),
        (FACTS, (*PRICES, cell(ACME, "split_multiplier", "2041-03-03", 0)), "split_unresolved"),
    ],
)
def test_no_market_cap_means_no_value_ratio_and_one_reason(facts, market, reason):
    acme = run((*facts, fact(EQUITY, 5000)) if facts is not FACTS else facts, market=market)[ACME]
    for field in ("market_cap", "book_to_market"):
        assert (acme[field].value, acme[field].reason) == (None, reason)


@pytest.mark.parametrize("revenue", [0, -5])
def test_revenue_that_is_not_positive_gives_no_margin(revenue):
    acme = run((annual(REVENUE, revenue), annual(NET, 5)))[ACME]
    assert acme.missing["net_margin"] == "revenue_not_positive"
    assert acme.missing["gross_margin"] == "missing_gross_profit"
    assert run((annual(NET, 5),))[ACME].missing["net_margin"] == "missing_revenue"


def test_every_unmapped_name_is_listed_and_coverage_is_counted_by_year():
    names = [ACME, "GHOST", "LOOSE", "NOSIC"]
    identities = (
        identity(),
        identity("NOSIC", entity_of_cik(300), sic=None),
        identity("LOOSE", "", sic=None),
    )
    market = (*PRICES, cell(ACME, "close", "2042-03-07", 25.0))
    sets = descriptor_history(
        DescriptorInputs(FACTS, identities, market),
        ["2042-03-08", "2041-03-08", "2041-03-07"],
        names=(name for name in names),
    )
    listed = sets[1].unmapped
    assert set(listed) == set(names)
    assert set(listed[ACME]) == {"beta"}
    assert set(listed["GHOST"]) == set(DESCRIPTOR_FIELDS)
    assert {r for f, r in listed["GHOST"].items() if f != "beta"} == {"missing_identity"}
    assert listed["LOOSE"]["market_cap"] == "missing_entity"
    assert listed["LOOSE"]["sector"] == "missing_sic"
    assert listed["NOSIC"]["market_cap"] == "missing_shares"
    assert listed["NOSIC"]["gross_margin"] == "missing_revenue"

    report = coverage_report(sets)
    assert len(report.rows) == 2 * len(DESCRIPTOR_FIELDS)
    cap = report.row(2041, "market_cap")
    assert (cap.dates, cap.names, cap.observations, cap.covered) == (2, 4, 8, 2)
    assert cap.fraction == 0.25
    assert cap.reasons == {"missing_entity": 2, "missing_identity": 2, "missing_shares": 2}
    assert report.row(2041, "beta").fraction == 0.0
    next_year = report.row(2042, "sector")
    assert (next_year.observations, next_year.covered, next_year.fraction) == (4, 1, 0.25)
    assert coverage_report(reversed(sets)).digest == report.digest


def test_coverage_refuses_mixed_rules_and_repeated_times_and_allows_no_names():
    with pytest.raises(DescriptorRefused, match="as_of_repeated"):
        coverage_report([run(), run()])
    with pytest.raises(DescriptorRefused, match="rule_mixed"):
        coverage_report([run(), run(as_of="2041-03-09", rule=SMALL_BETA)])
    empty = coverage_report([run(names=[])])
    assert empty.row(2041, "beta").fraction is None


@pytest.mark.parametrize(
    "make",
    [
        lambda: fact(EQUITY, 1, end="2040-13-01"),
        lambda: fact(EQUITY, 1, start="2041-01-01"),
        lambda: fact(EQUITY, 1, known="2041-02-20"),
        lambda: FactRow.of({"field": EQUITY, "period_end": "2040-12-31", "known_at": FILED}),
        lambda: IdentityRecord("", CO, FILED),
        lambda: identity(sic=35.71),
        lambda: entity_of_cik("0"),
        lambda: DescriptorInputs(classifications=PRICES),
        lambda: DescriptorRule(max_price_age_days=-1),
        lambda: DescriptorRule(revenue_fields=REVENUE),
        lambda: run(names=[ACME, ACME]),
        lambda: run(as_of="yesterday"),
    ],
)
def test_malformed_input_is_refused(make):
    with pytest.raises(PanelRefused):
        make()
