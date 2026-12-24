"""Corporate-action integrity audit and the label-freeze rule (WS-E).

Prices are synthetic except in ``test_a_dividend_day_uses_the_vendor_factor``. That test uses the
real MSFT 2004-11-15 ex-dividend day the spec pins (audit factor 1.01859): raw closes 29.97 and
27.39 and the 3.08 dividend. Its earlier adjusted close, 26.89, is the prior close less the
dividend."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-historicaldata" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tessera_trading_historicaldata import (  # noqa: E402
    LabelFreezeRefused,
    PriceDay,
    audit_corporate_actions,
    label_status,
    price_days,
    require_label_freezable,
    row_exclusion_declaration,
)
from tessera_trading_historicaldata.hdnet import DAY_COLUMNS, bar_observations  # noqa: E402
from test_trading_historicaldata import _csv, _day  # noqa: E402

from tessera_control.score_terms import declaration_bytes  # noqa: E402

D1, D2 = "2026-06-01", "2026-06-02"
DOWNLOAD = "2026-06-03T12:00:00Z"


def _pair(close=(100.0, 50.0), adj=(50.0, 50.0), downloads=(DOWNLOAD, DOWNLOAD), **event):
    return [
        PriceDay("lc:a", D1, close[0], adj[0], downloads[0]),
        PriceDay("lc:a", D2, close[1], adj[1], downloads[1], **event),
    ]


def _codes(report):
    return [finding.code for finding in report.findings]


def test_a_two_for_one_with_its_split_row_is_clean():
    report = audit_corporate_actions(_pair(split="1:2"))
    assert report.findings == () and report.excluded == ()
    assert report.is_clean("lc:a", D2) and report.candidate_rows == 2
    assert not report.is_clean("lc:a", D1)  # no earlier day: nothing was checked


def test_the_same_day_without_the_split_row_is_unexplained_and_excluded():
    report = audit_corporate_actions(_pair())
    assert _codes(report) == ["ca_unexplained"]
    assert report.findings[0].implied_factor == pytest.approx(2.0)
    assert report.excluded == (("lc:a", D2),)


def test_a_wrong_ratio_is_a_mismatch():
    report = audit_corporate_actions(_pair(split="1:3"))
    assert _codes(report) == ["ca_ratio_mismatch"]
    assert report.findings[0].event_factor == pytest.approx(3.0)
    assert report.excluded == (("lc:a", D2),)


def test_a_spin_off_row_explains_its_factor():
    spin = _pair(close=(100.0, 75.0), adj=(75.0, 75.0), dividend_type="ADJ:SPIN:3:4")
    report = audit_corporate_actions(spin)  # explained, but the distributed value is missing
    assert _codes(report) == ["ca_spin_value_omitted"] and not report.is_clean("lc:a", D2)


def test_a_dividend_day_uses_the_vendor_factor():
    # MSFT 2004-11-15: the vendor scales the earlier price by (prev - dividend) / prev.
    days = _pair(close=(29.97, 27.39), adj=(26.89, 27.39), dividend=3.08, dividend_type="CD+SC")
    assert audit_corporate_actions(days).is_clean("lc:a", D2)


def test_adjusted_closes_of_two_downloads_are_skipped_and_counted():
    report = audit_corporate_actions(_pair(downloads=("2026-06-01T23:00:00Z", DOWNLOAD)))
    assert report.findings == () and report.counts["ca_basis_mixed"] == 1
    assert not report.is_clean("lc:a", D2)
    missing = audit_corporate_actions(_pair(adj=(50.0, None)))
    assert missing.counts["ca_not_checked"] == 1 and not missing.is_clean("lc:a", D2)


@pytest.mark.parametrize("close", [60.0, 67.0, 150.0, 200.0])
def test_a_real_large_move_is_reported_not_excluded(close):
    report = audit_corporate_actions(_pair(close=(100.0, close), adj=(100.0, close)))
    assert _codes(report) == ["ca_unadjusted_drop"]
    assert report.excluded == () and report.to_json()["excluded_rows"] == 0
    assert report.findings[0].raw_return == pytest.approx(close / 100 - 1)


@pytest.mark.parametrize("close", [68.0, 149.0])
def test_a_smaller_move_is_clean(close):
    assert audit_corporate_actions(_pair(close=(100.0, close), adj=(100.0, close))).is_clean(
        "lc:a", D2
    )


def test_the_tolerance_is_two_percent():
    def codes(factor):
        return _codes(audit_corporate_actions(_pair(close=(100.0, 100.0), adj=(100.0, factor))))

    assert codes(102.0) == [] and codes(98.0) == []
    assert codes(102.1) == ["ca_unexplained"] and codes(97.9) == ["ca_unexplained"]


@pytest.mark.parametrize(
    "event",
    [
        {"dividend_type": "ADJ:UNKNOWN"},
        {"dividend": 1.0, "dividend_type": "CD+CUR:CAD"},
        {"dividend": 100.0, "dividend_type": "SC"},
    ],
)
def test_an_event_with_no_computable_factor_is_excluded(event):
    report = audit_corporate_actions(_pair(close=(100.0, 99.0), adj=(100.0, 99.0), **event))
    assert _codes(report) == ["ca_unverifiable"] and report.excluded == (("lc:a", D2),)


def test_lifecycles_are_never_paired_and_duplicates_are_refused():
    first, second = _pair()
    other = PriceDay("lc:b", D2, 50.0, 50.0, DOWNLOAD)
    report = audit_corporate_actions([first, other])
    assert report.findings == () and report.candidate_rows == 2
    with pytest.raises(ValueError, match="two rows"):
        audit_corporate_actions([first, second, second])


def test_the_declaration_is_the_existing_row_exclusion_kind():
    report = audit_corporate_actions(_pair())
    declaration = row_exclusion_declaration(report, name="ca_integrity", stage_key="fold0")
    assert declaration["kind"] == "row_exclusion"
    assert (declaration["candidate_rows"], declaration["excluded_rows"]) == (2, 1)
    keys = json.dumps([["lc:a", D2]], separators=(",", ":")).encode()
    assert declaration["excluded_digest"] == hashlib.sha256(keys).hexdigest()
    assert json.loads(declaration_bytes(declaration)) == declaration
    with pytest.raises(ValueError):
        row_exclusion_declaration(report, name="x", stage_key="s", basis_digest="bad")


def test_connector_rows_feed_the_audit():
    content = _csv(
        DAY_COLUMNS,
        [
            _day(D1, "100", "100", "100", "100", "9", ("50", "50", "50", "50", "18")),
            _day(D2, "50", "50", "50", "50", "9", split="1:2"),
        ],
    )
    rows = list(bar_observations(content, path="KO_day.csv", retrieved_at=DOWNLOAD))
    days = price_days(rows)
    assert [(d.day, d.close, d.adj_close, d.adj_download, d.split) for d in days] == [
        (D1, 100, 50, DOWNLOAD, None),
        (D2, 50, 50, DOWNLOAD, "1:2"),
    ]
    assert audit_corporate_actions(days).is_clean(days[1].lifecycle, D2)
    with pytest.raises(ValueError, match="two releases"):
        price_days(rows + rows)


def test_a_label_settles_after_ninety_days():
    assert label_status(D2, "2026-08-30") == "provisional"
    assert label_status(D2, "2026-08-31") == "settled"
    assert label_status(D2, "2026-08-30T23:59:59Z") == "provisional"
    assert label_status(D2, "2026-08-31T00:00:00Z") == "settled"


def test_a_provisional_label_is_frozen_only_on_a_clean_check():
    clean = audit_corporate_actions(_pair(split="1:2"))
    assert require_label_freezable(clean, "lc:a", D2, "2026-06-10") == "provisional"
    mixed = _pair(downloads=("2026-06-01T23:00:00Z", DOWNLOAD))
    drop = _pair(close=(100.0, 60.0), adj=(100.0, 60.0))
    for days in (_pair(), mixed, drop):
        report = audit_corporate_actions(days)
        with pytest.raises(LabelFreezeRefused, match="label_provisional_not_clean"):
            require_label_freezable(report, "lc:a", D2, "2026-06-10")
        assert require_label_freezable(report, "lc:a", D2, "2026-12-01") == "settled"
    with pytest.raises(LabelFreezeRefused):
        require_label_freezable(clean, "lc:other", D2, "2026-06-10")
