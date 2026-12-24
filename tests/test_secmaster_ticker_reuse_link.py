"""A dead listing never takes the CIK of a company that later got its ticker (S44).

EDGAR's ticker lists are today's, so for an ended listing they are only evidence when the
filer was already filing while the listing lived. Synthetic data only; no network.
"""

from __future__ import annotations

import pytest
from secmaster_fixture import FILERS  # noqa: F401 - puts the packages on sys.path
from tessera_trading_securitymaster import security_id
from tessera_trading_securitymaster.master import Cited, Filer, Filing, Lifecycle, SecurityMaster

SEEN = "2026-11-20T23:00:00Z"
READ = "2026-11-25T12:00:00Z"
CIK = "0003000009"
DEAD = security_id("RCYC:2004-03-01")


def _lifecycle(start, end, status):
    suffix = f"@delisted:{end}" if end else ""
    return Lifecycle(
        f"historicaldata.net:RCYC{suffix}",
        symbol="RCYC",
        status=status,
        name="Old Holder Inc" if end else "New Holder Inc",
        history=[("RCYC", start)],
        delisted_at=end,
        first_trade=Cited(7.0, SEEN, "file#L2"),
        first_day=start,
        last_trade=Cited(6.0, SEEN, "file#L9"),
        last_day=end or "2026-11-20",
        known_at=SEEN,
        cite="historicaldata.net:symbols.csv#L2",
        scan={},
        price_entity="historicaldata.net:lc:x",
    )


def _filer(first, last, *, older_pages=0):
    span = {"first_filed": first, "last_filed": last, "pages_expected": older_pages}
    spans = {f"CIK{CIK}.json": span} if first or last else {}
    return Filer(CIK, name="NEW HOLDER INC", tickers=("RCYC",), known_at=READ, spans=spans)


def _master(filer, *lifecycles, **options):
    by_entity = {lc.entity: lc for lc in lifecycles}
    return SecurityMaster(by_entity, {CIK: filer}, {}, {}, as_of=None, **options)


def _dead(filer, **options):
    dead = _lifecycle("2004-03-01", "2008-05-01", "delisted")
    return _master(filer, dead, **options).get(DEAD)


def test_a_filer_that_began_after_the_listing_ended_is_not_linked():
    dead = _dead(_filer("2013-06-01", "2026-08-03"))
    assert dead.cik is None
    assert dead.terminal.details["reason"] == "unknown" and dead.terminal.needs_review
    assert "no_cik" in dead.terminal.notes


def test_a_filer_that_stopped_before_the_listing_began_is_not_linked():
    assert _dead(_filer("1996-01-05", "2003-12-31")).cik is None


@pytest.mark.parametrize(
    ("first", "last"),
    [("2003-01-05", "2026-08-03"), ("2008-05-01", "2026-08-03"), ("1996-01-05", "2004-03-01")],
)
def test_a_filer_whose_filings_overlap_the_listing_is_linked_at_medium(first, last):
    linked = _dead(_filer(first, last)).cik
    assert linked.value == CIK and linked.confidence == "medium"


def test_an_unread_or_incomplete_span_never_links_on_its_absence():
    assert _dead(_filer(None, None)).cik is None
    # Only the recent page was read; it starts after the listing, so it shows no overlap.
    assert _dead(_filer("2013-06-01", "2026-08-03", older_pages=3)).cik is None


def test_a_kept_filing_is_as_good_as_a_span():
    filer = _filer("2013-06-01", "2026-08-03")
    filed = "2007-02-01"
    filer.filings = [Filing(CIK, "a", "8-K", filed, ("1.01",), f"{filed}T23:00:00Z", "sec:a")]
    assert _dead(filer).cik.value == CIK


def test_the_present_holder_keeps_its_link_and_the_dead_name_its_own_security():
    active = _lifecycle("2014-02-03", None, "active")
    dead = _lifecycle("2004-03-01", "2008-05-01", "delisted")
    master = _master(_filer("2013-06-01", "2026-08-03"), dead, active)
    assert master.get(DEAD).cik is None
    assert master.get(security_id("RCYC:2014-02-03")).cik.value == CIK


def test_the_overlap_is_also_required_under_a_date_seal():
    late = _filer("2013-06-01", "2026-08-03")
    late.known_at = "2014-01-03T00:00:00Z"
    assert _dead(late, sealed_from="2015-01-01").cik is None
    early = _filer("2003-01-05", "2013-08-03")
    early.known_at = "2014-01-03T00:00:00Z"
    assert _dead(early, sealed_from="2015-01-01").cik.value == CIK
