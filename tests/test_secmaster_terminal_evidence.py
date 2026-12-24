"""Terminal reasons need evidence about the filer itself, and deal returns a sanity bound (S44).

A buyer's own purchase never makes the buyer "acquired", an implausible deal return goes to
review, a Form 25 of a company that keeps reporting may be an exchange move, and the acquirer's
close carries its day and ``known_at``. Synthetic companies and prices only; no network.
"""

from __future__ import annotations

import pytest
from secmaster_fixture import FILERS  # noqa: F401 - puts the packages on sys.path
from tessera_trading_securitymaster import DEFAULT_POLICY, parse_terms, security_id
from tessera_trading_securitymaster.master import (
    Cited,
    Filer,
    Filing,
    Lifecycle,
    Resolution,
    SecurityMaster,
)
from tessera_trading_securitymaster.returns import (
    ACQUIRER_CLOSE_FALLBACK_DAYS,
    HistoricalDataPrices,
    final_return,
)
from tessera_trading_securitymaster.terms import (
    FILER_IS_ACQUIRER,
    MAX_PLAUSIBLE_DEAL_RETURN,
    implausible_deal_return,
)

from tessera_control.dated_rows import DatedRowLog, NewObservation

SEEN = "2026-11-20T23:00:00Z"
READ = "2026-11-25T12:00:00Z"
NAMES_READ = "2026-11-26T12:00:00Z"
END = "2015-06-30"
CIK, BUYER_CIK = "0003000001", "0003000002"
SID = security_id("SUBJ:2005-01-03")
BUYER = security_id("BUYR:2004-01-02")


def _lifecycle(symbol, start, end, cik, name, last_close=50.0):
    entity = f"historicaldata.net:{symbol}" + (f"@delisted:{end}" if end else "")
    return Lifecycle(
        entity,
        symbol=symbol,
        status="delisted" if end else "active",
        name=name,
        type="CS",
        exchange="NYSE",
        cik=Cited(cik, SEEN, "historicaldata.net:symbols.csv#L2"),
        vendor_cik=True,
        history=[(symbol, start)],
        delisted_at=end,
        first_trade=Cited(10.0, SEEN, f"file:{symbol}#L2"),
        first_day=start,
        last_trade=Cited(last_close, SEEN, f"file:{symbol}#L900"),
        last_day=end or "2026-11-20",
        known_at=SEEN,
        cite="historicaldata.net:symbols.csv#L2",
        scan={},
        price_entity=f"historicaldata.net:lc:{symbol}",
    )


def _filing(form, filed, items=(), text=None):
    accession = f"{form}:{filed}:{','.join(items)}"
    filing = Filing(CIK, accession, form, filed, items, f"{filed}T23:00:00Z", f"sec:{accession}")
    if text is not None:
        parsed = parse_terms(text)
        filing.terms = {
            key: getattr(parsed, key)
            for key in (
                "consideration",
                "cash_per_share",
                "exchange_ratio",
                "acquirer_name",
                "mentions_merger",
                "mentions_bankruptcy",
                "mentions_voluntary_delisting",
                "mentions_spinoff",
            )
        }
        filing.terms_known_at = filing.known_at
        filing.terms_confidence = parsed.confidence
        filing.terms_needs_review = parsed.needs_review
        filing.terms_notes = ",".join(parsed.notes)
    return filing


def _master(
    *filings, last_close=50.0, last_periodic="2015-05-05", resolutions=None, former_names=()
):
    span = {"first_filed": "2004-01-05", "last_filed": "2015-09-01", "pages_expected": 0}
    span |= {"last_periodic": last_periodic, "periodic_forms": 40, "fund_forms": 0}
    filer = Filer(CIK, name="SUBJECT WORKS INC", known_at=READ, spans={f"CIK{CIK}.json": span})
    filer.spans_known_at = READ
    filer.former_names, filer.names_known_at = list(former_names), NAMES_READ
    filer.filings = sorted(filings, key=lambda f: (f.filed, f.accession))
    lifecycles = [
        _lifecycle("SUBJ", "2005-01-03", END, CIK, "Subject Works Inc", last_close),
        _lifecycle("BUYR", "2004-01-02", None, BUYER_CIK, "Bigbuyer Mills Corp"),
    ]
    filers = {CIK: filer, BUYER_CIK: Filer(BUYER_CIK, name="BIGBUYER MILLS CORP", known_at=READ)}
    return SecurityMaster(
        {lc.entity: lc for lc in lifecycles}, filers, {}, resolutions or {}, as_of=None
    )


def _final(master, **options):
    return final_return(master, SID, policy=DEFAULT_POLICY, **options)


def _merger(master):
    return next(e for e in master.get(SID).events if e.kind == "merger")


SOLD = (
    "Subject Works completed its merger. Each share was converted into the right to receive "
    "$52.00 in cash. The company is now a wholly owned subsidiary of Bigbuyer Mills Corp."
)
BOUGHT = (
    "On June 25, 2015, the Company completed its previously announced acquisition of Tiny Target "
    "Inc. under the merger agreement. Each share of Tiny Target was converted into the right to "
    "receive $52.00 in cash."
)
BOUGHT_BY_NAME = (
    "Under the merger agreement each share of Tiny Target was converted into the right to receive "
    "$52.00 in cash, and Tiny Target became a wholly owned subsidiary of Subject Works Inc."
)
# A buyer's closing in words that neither the acquirer name nor the buyer patterns catch.
BOUGHT_UNRECOGNISED = (
    "On June 25, 2015 a merger subsidiary merged into Tiny Target, with Tiny Target continuing as "
    "the surviving corporation and a wholly-owned subsidiary of the Company. Each share of Tiny "
    "Target was converted into the right to receive $52.00 in cash."
)
STOCK = (
    "Subject Works completed its merger. Each share was converted into the right to receive "
    "0.5000 shares of Bigbuyer common stock. The company is now a wholly owned subsidiary of "
    "Bigbuyer Mills Corp."
)


# -- task 1: whose deal it is ----------------------------------------------------------------


@pytest.mark.parametrize("items", [("2.01", "3.01"), ("2.01", "5.01"), ("2.01",)])
def test_the_targets_own_closing_is_an_acquisition(items):
    master = _master(_filing("8-K", END, items, SOLD), _filing("25-NSE", END))
    terminal = master.get(SID).terminal
    assert terminal.details["reason"] == "acquired" and terminal.confidence == "high"
    assert not terminal.needs_review
    result = _final(master)
    assert (result["status"], result["basis"]) == ("final", "deal_cash")
    assert result["final_return"] == pytest.approx(0.04)


@pytest.mark.parametrize("text", [BOUGHT, BOUGHT_BY_NAME])
@pytest.mark.parametrize("last_close", [0.4, 50.0])
def test_a_buyer_that_fails_is_not_acquired_through_its_own_purchase(text, last_close):
    master = _master(
        _filing("8-K", "2015-06-25", ("2.01", "3.01"), text),
        _filing("25-NSE", END),
        last_close=last_close,
    )
    terminal = master.get(SID).terminal
    assert terminal.details["reason"] == "bankruptcy_or_for_cause" and terminal.needs_review
    assert "filer_was_the_acquirer" in terminal.notes
    assert not [e for e in master.get(SID).events if e.kind == "merger"]
    result = _final(master)
    assert result["status"] == "assumed" and result["final_return"] == -0.30


def test_a_closing_with_only_a_delisting_notice_does_not_say_who_was_acquired():
    """No text was ingested: a failing buyer files the same two items as a target."""
    master = _master(_filing("8-K", END, ("2.01", "3.01")), _filing("25-NSE", END))
    terminal = master.get(SID).terminal
    assert terminal.details["reason"] == "acquired" and terminal.needs_review
    assert terminal.confidence == "medium" and "target_side_unconfirmed" in terminal.notes
    result = _final(master)
    assert result["status"] == "assumed" and result["needs_review"]


def test_a_buyer_whose_wording_is_not_recognised_gets_no_final_deal_return():
    parsed = parse_terms(BOUGHT_UNRECOGNISED)
    assert FILER_IS_ACQUIRER not in parsed.notes and parsed.acquirer_name is None
    assert parsed.cash_per_share == 52.0
    master = _master(
        _filing("8-K", "2015-06-25", ("2.01", "3.01"), BOUGHT_UNRECOGNISED),
        _filing("25-NSE", END),
    )
    terminal = master.get(SID).terminal
    assert terminal.needs_review and "target_side_unconfirmed" in terminal.notes
    result = _final(master)
    assert result["status"] == "needs_review" and result["needs_review"]


def test_a_closings_own_delisting_notice_does_not_corroborate_it():
    alone = _filing("8-K", END, ("2.01", "3.01", "5.01"), SOLD)
    terminal = _master(alone).get(SID).terminal
    assert terminal.details["reason"] == "acquired" and terminal.confidence == "medium"
    other = _filing("8-K", "2015-06-26", ("3.01",))
    assert _master(alone, other).get(SID).terminal.confidence == "high"


@pytest.mark.parametrize(("filed", "review"), [("2015-06-25", True), ("2015-03-02", False)])
def test_a_buyers_closing_near_the_end_is_reviewed_and_an_old_one_is_not(filed, review):
    master = _master(_filing("8-K", filed, ("2.01",), BOUGHT), _filing("25", "2015-06-20"))
    terminal = master.get(SID).terminal
    assert terminal.details["reason"] == "voluntary" and terminal.needs_review is review
    assert "filer_was_the_acquirer" in terminal.notes


def test_a_former_name_that_decides_the_side_counts_in_known_at():
    text = BOUGHT_BY_NAME.replace("Subject Works Inc", "Old Subject Inc")
    filings = (_filing("8-K", "2015-03-02", ("2.01",), text), _filing("25", "2015-06-20"))
    terminal = _master(*filings, former_names=[("OLD SUBJECT INC", "2010-01-04")]).get(SID).terminal
    assert "filer_was_the_acquirer" in terminal.notes and terminal.known_at == NAMES_READ
    assert _master(*filings).get(SID).terminal.known_at == READ


def test_a_registration_of_the_filers_own_shares_is_the_buyers_side():
    merger = "The merger agreement: a share converts into the right to receive $52.00 in cash."
    master = _master(_filing("S-4", "2015-02-02", (), merger), _filing("25", "2015-06-20"))
    terminal = master.get(SID).terminal
    assert terminal.details["reason"] == "voluntary"
    assert terminal.needs_review  # a new holding company files one too
    assert "filer_was_the_acquirer" in terminal.notes
    assert any("S-4" in cite for cite in terminal.cites)  # what was set aside is cited


@pytest.mark.parametrize(
    "deal",
    [
        _filing("8-K", "2015-03-02", ("2.01",)),  # no text, months before the ending
        _filing("8-K", "2015-03-02", ("1.01",), "The agreement and plan of merger was signed."),
    ],
)
def test_a_deal_that_does_not_say_whose_it_is_falls_through_to_review(deal):
    terminal = _master(deal, _filing("25", "2015-06-20")).get(SID).terminal
    assert terminal.details["reason"] == "voluntary" and terminal.needs_review
    assert "deal_without_target_evidence" in terminal.notes


def test_an_agreed_deal_without_a_closing_goes_to_review():
    text = SOLD.replace("completed its merger", "signed a merger agreement")
    terminal = _master(_filing("DEFM14A", "2015-03-02", (), text)).get(SID).terminal
    assert terminal.details["reason"] == "acquired" and terminal.needs_review
    assert "deal_completion_not_filed" in terminal.notes


def test_a_closing_only_its_timing_ties_to_the_filer_goes_to_review():
    text = "A merger closed: each share was converted into the right to receive $52.00 in cash."
    master = _master(_filing("8-K", END, ("2.01",), text), _filing("25-NSE", END))
    assert "target_side_unconfirmed" in master.get(SID).terminal.notes
    assert _final(master)["status"] == "needs_review"


def test_the_price_never_comes_from_the_filers_own_purchase():
    master = _master(
        _filing("8-K", "2015-02-02", ("1.01",), BOUGHT.replace("$52.00", "$60.00")),
        _filing("8-K", END, ("2.01", "5.01"), SOLD),
        _filing("25-NSE", END),
    )
    assert _merger(master).details["cash_per_share"] == 52.0
    assert _final(master)["final_return"] == pytest.approx(0.04)


def test_the_buyer_note_changes_no_confidence_and_spares_a_targets_text():
    bought = parse_terms(BOUGHT)
    assert FILER_IS_ACQUIRER in bought.notes
    assert bought.confidence == "high" and not bought.needs_review
    for text in (
        SOLD,
        "Bigbuyer completed its acquisition of the Company.",
        "Shares held by any wholly owned subsidiary of the Company are cancelled.",
    ):
        assert FILER_IS_ACQUIRER not in parse_terms(text).notes


# -- task 2: the plausibility bound ----------------------------------------------------------


def test_the_bound_is_inclusive_and_symmetric():
    assert MAX_PLAUSIBLE_DEAL_RETURN == 0.25
    assert not implausible_deal_return(0.25) and not implausible_deal_return(-0.25)
    assert implausible_deal_return(0.26) and implausible_deal_return(-0.26)
    assert implausible_deal_return(float("nan"))


@pytest.mark.parametrize("last_close", [2.0, 100.0])
def test_an_implausible_cash_return_is_withheld_until_the_owner_confirms_it(last_close):
    filings = (_filing("8-K", END, ("2.01", "5.01"), SOLD), _filing("25-NSE", END))
    master = _master(*filings, last_close=last_close)
    result = _final(master)
    assert result["status"] == "needs_review" and result["final_return"] is None
    assert result["basis"] == "deal_return_implausible"
    assert result["implausible_deal_return"] == pytest.approx(52.0 / last_close - 1)
    item = result["review_item_id"]
    assert item in {row["item_id"] for row in master.review_queue()}
    decision = Resolution(item, "merger", {"cash_per_share": 52.0}, READ, "review:x")
    confirmed = _final(_master(*filings, last_close=last_close, resolutions={item: decision}))
    assert confirmed["status"] == "final"
    assert confirmed["final_return"] == pytest.approx(52.0 / last_close - 1)


def _resolved(filings, item, values, **options):
    decision = Resolution(item, "merger", values, READ, "review:x")
    return _master(*filings, resolutions={item: decision}, **options)


@pytest.mark.parametrize("values", [{"acquirer_security": BUYER}, {"accepted": True}])
def test_a_resolution_without_the_price_leaves_the_bound_in_force(values):
    filings = (_filing("8-K", END, ("2.01", "5.01"), SOLD), _filing("25-NSE", END))
    item = _merger(_master(*filings, last_close=2.0)).item_id
    result = _final(_resolved(filings, item, values, last_close=2.0))
    assert result["status"] == "needs_review" and result["final_return"] is None
    assert result["basis"] == "deal_return_implausible" and result["review_item_id"] == item


def test_a_stock_deal_needs_its_ratio_and_its_acquirer_confirmed(tmp_path):
    filings = (_filing("8-K", END, ("2.01", "3.01"), STOCK), _filing("25-NSE", END))
    prices = _prices(tmp_path, (END, 400.0, SEEN))
    item = _merger(_master(*filings)).item_id
    ratio, acquirer = {"exchange_ratio": 0.5}, {"acquirer_security": BUYER}
    for values in (ratio, acquirer):
        result = _final(_resolved(filings, item, values), prices=prices)
        assert result["status"] == "needs_review" and result["final_return"] is None
    result = _final(_resolved(filings, item, ratio | acquirer), prices=prices)
    assert result["status"] == "final" and result["final_return"] == pytest.approx(3.0)


# -- task 3: a Form 25 of a company that keeps reporting -------------------------------------


@pytest.mark.parametrize("form", ["25", "25-NSE"])
def test_periodic_reports_after_a_form_25_suggest_an_exchange_move(form):
    master = _master(_filing(form, "2015-06-20"), last_periodic="2019-03-01")
    terminal = master.get(SID).terminal
    assert terminal.needs_review and terminal.confidence == "low"
    assert "possible_exchange_move" in terminal.notes
    assert terminal.details["reason"] != "exchange_move"  # an owner says so, not the resolver
    assert terminal.known_at == READ  # the filing span that shows the later report
    assert _final(master)["needs_review"]


def test_a_form_25_that_ends_the_reporting_is_still_voluntary():
    for filings, periodic in (
        ([_filing("25", "2015-06-20")], "2015-05-05"),
        ([_filing("25", "2015-06-20"), _filing("15-12B", "2015-08-20")], "2015-08-05"),
    ):
        terminal = _master(*filings, last_periodic=periodic).get(SID).terminal
        assert terminal.details["reason"] == "voluntary" and not terminal.needs_review
        assert terminal.known_at == READ  # the filing span that shows no later report


@pytest.mark.parametrize("form", ["15-12G", "15-15D"])
def test_a_company_that_goes_dark_after_its_form_25_did_not_move(form):
    """Form 25, one more 10-Q, then a Form 15 filed after the matching window."""
    dark = _filing(form, "2015-10-01")
    master = _master(_filing("25", "2015-06-20"), dark, last_periodic="2015-08-05")
    terminal = master.get(SID).terminal
    assert terminal.details["reason"] == "voluntary" and not terminal.needs_review
    assert "possible_exchange_move" not in terminal.notes and dark.cite in terminal.cites


def test_a_form_15_before_the_last_periodic_report_does_not_end_the_reporting():
    filings = (_filing("25", "2015-06-20"), _filing("15-12G", "2015-07-10"))
    terminal = _master(*filings, last_periodic="2019-03-01").get(SID).terminal
    assert terminal.needs_review and "possible_exchange_move" in terminal.notes


# -- task 6: the acquirer's close ------------------------------------------------------------


def _prices(tmp_path, *closes):
    log = DatedRowLog(tmp_path / "archive.jsonl")
    log.append(
        [
            NewObservation(
                "historicaldata.net:BUYR",
                "close",
                f"{day}T00:00:00Z",
                known,
                "trading.historicaldata.archive",
                "0" * 64,
                value=close,
                dimension="1d",
            )
            for day, close, known in closes
        ],
        recorded_at="2026-12-02T00:00:00Z",
    )
    return HistoricalDataPrices(log)


def _stock_deal():
    return _master(_filing("8-K", END, ("2.01", "3.01"), STOCK), _filing("25-NSE", END))


def test_the_acquirers_close_counts_in_inputs_known_at(tmp_path):
    known = "2026-12-01T00:00:00Z"
    prices = _prices(tmp_path, (END, 104.0, known), ("2015-06-29", 90.0, SEEN))
    result = _final(_stock_deal(), prices=prices)
    assert result["status"] == "final" and result["final_return"] == pytest.approx(0.04)
    assert result["inputs_known_at"] == known
    assert (result["acquirer_close_date"], result["acquirer_close_days_back"]) == (END, 0)
    assert "acquirer_close_from_earlier_day" not in result["notes"]


def test_the_acquirers_close_falls_back_a_bounded_recorded_number_of_days(tmp_path):
    assert ACQUIRER_CLOSE_FALLBACK_DAYS == 5
    later = ("2015-07-01", 500.0, SEEN)  # never used: it is after the deal
    prices = _prices(tmp_path, ("2015-06-25", 104.0, SEEN), ("2015-06-24", 90.0, SEEN), later)
    result = _final(_stock_deal(), prices=prices)
    assert result["acquirer_close"] == 104.0 and result["acquirer_close_date"] == "2015-06-25"
    assert result["acquirer_close_days_back"] == 5
    assert "acquirer_close_from_earlier_day" in result["notes"]


def test_a_close_beyond_the_fallback_is_not_used(tmp_path):
    prices = _prices(tmp_path, ("2015-06-24", 104.0, SEEN))
    result = _final(_stock_deal(), prices=prices)
    assert result["status"] == "needs_review" and result["final_return"] is None
    assert result["basis"] == "deal_stock_price_unavailable"


def test_an_implausible_stock_return_is_withheld(tmp_path):
    result = _final(_stock_deal(), prices=_prices(tmp_path, (END, 400.0, SEEN)))
    assert result["status"] == "needs_review" and result["final_return"] is None
    assert result["implausible_deal_return"] == pytest.approx(3.0)


def test_a_plain_price_lookup_still_works_and_says_what_it_cannot_tell():
    result = _final(_stock_deal(), prices=lambda security, day, as_of: 104.0)
    assert result["final_return"] == pytest.approx(0.04)
    assert "acquirer_price_known_at_unknown" in result["notes"]
