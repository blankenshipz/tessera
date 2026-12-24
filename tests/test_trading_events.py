"""Filing events: point-in-time counts by form and 8-K item, and what is missing and why."""

from __future__ import annotations

import ast
import hashlib
import json
import random
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "packages" / "tessera-trading-events" / "src"
EDGAR_SRC = ROOT / "packages" / "tessera-connector-edgar" / "src"
MASTER_SRC = ROOT / "packages" / "tessera-trading-securitymaster" / "src"
for _src in (SRC, EDGAR_SRC, MASTER_SRC):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

from tessera_trading_events import (  # noqa: E402
    FORM_FAMILIES,
    ITEM_CODES,
    KIND_FORMS,
    Coverage,
    EventLink,
    EventsRefused,
    FeatureSpec,
    FilingRelease,
    build_event_features,
    form_kind,
    parse_items,
)

from tessera_control.connector_kit import RawPayload  # noqa: E402
from tessera_control.dated_rows import DatedRow, DatedRowView  # noqa: E402

A, B = "sec-cik:0000000001", "sec-cik:0000000002"
AS_OF = "2026-03-31T00:00:00Z"
SPEC = FeatureSpec(windows=(30, 90), forms=("10-K", "10-Q", "8-K", "OTHER"), items=("2.02", "5.02"))


def _row(n, form, filed, items="", *, entity=A, known_at=None, release=1, **extra):
    """A stored dated-row JSON object, known at the end of its filing day unless stated."""
    accession = f"0000000001-26-{n:06d}"
    attributes = {"cite": f"sec:{accession}:{form}", "source": "sec.edgar"}
    if items:
        attributes["items"] = items
    return {
        "entity": entity,
        "field": "edgar.filing",
        "event_time": f"{filed}T00:00:00Z",
        "dimension": accession,
        "value": form,
        "retracted": False,
        "known_at": known_at or f"{filed}T23:00:00Z",
        "recorded_at": "2026-12-01T00:00:00Z",
        "release": release,
        "source": "edgar.submissions",
        "payload_sha256": "0" * 64,
        "attributes": attributes,
        **extra,
    }


def _pages(expected, read, known_at, entity=A):
    row = _row(1, "x", known_at[:10], entity=entity, known_at=known_at)
    value = json.dumps({"expected": expected, "read": read})
    return {**row, "field": "edgar.filing_pages", "dimension": "", "value": value}


def _one(rows, as_of=AS_OF, spec=SPEC, **options):
    (row,) = build_event_features(rows, as_of, spec=spec, entities=[A], **options).rows
    return row


BASE = [
    _row(1, "10-K", "2026-01-20"),
    _row(2, "8-K", "2026-03-10", "2.02,9.01"),
    _row(3, "8-K", "2026-03-20", "5.02"),
    _row(4, "10-Q", "2026-02-10", entity=B),
]


# -- forms and items -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("form", "kind"),
    [
        ("10-K", "10-K"),
        ("10-K405", "10-K"),
        ("10-K405/A", "10-K/A"),
        ("10-Q/A", "10-Q/A"),
        ("8-K12B", "8-K"),
        ("S-1/A", "S-1/A"),
        ("S-3ASR", "S-3"),
        ("SC 13D/A", "SC 13D/A"),
        ("SCHEDULE 13D", "SC 13D"),
        ("SCHEDULE 13G/A", "SC 13G/A"),
        ("4", "4"),
        ("5/A", "5/A"),
        (" def  14a ", "DEF 14A"),
        ("424B5", "424B"),
        ("10-KX", "OTHER"),
        ("POS AM", "OTHER"),
        ("UNHEARD/A", "OTHER/A"),
    ],
)
def test_form_kinds(form, kind):
    assert form_kind(form) == kind


@pytest.mark.parametrize(
    ("text", "status", "reason", "codes"),
    [
        ("2.02,9.01", "parsed", "", ("2.02", "9.01")),
        (" 9.01 , 2.02,9.01,", "parsed", "", ("2.02", "9.01")),
        ("", "missing", "items_missing", ()),
        (None, "missing", "items_missing", ()),
        (" , ", "missing", "items_missing", ()),
        ("2.02,Item 9", "malformed", "item_token_malformed", ("2.02",)),
        ("2.2", "malformed", "item_token_malformed", ()),
        ("2.02,9.99", "unknown", "item_code_unknown", ("2.02",)),
        ("5,7", "unknown", "item_number_legacy", ()),
        ("9.99,junk", "malformed", "item_token_malformed", ()),
    ],
)
def test_item_parsing(text, status, reason, codes):
    parsed = parse_items(text)
    assert (parsed.status, parsed.reason, parsed.codes) == (status, reason, codes)


def test_every_listed_item_parses_and_a_cut_cell_does_not():
    assert parse_items(",".join(reversed(ITEM_CODES))).codes == ITEM_CODES
    cut = parse_items("2.02,5.02", truncated=True)
    assert (cut.status, cut.reason, cut.codes) == ("malformed", "items_truncated", ("2.02", "5.02"))


# -- values --------------------------------------------------------------------------------


def test_counts_and_days_since():
    row = _one(BASE)
    features = row["features"]
    assert row["status"] == "covered" and row["reason"] == ""
    assert features["form.8-K.count_30d"] == 2
    assert features["form.8-K.days_since"] == 11
    assert features["form.10-K.count_30d"] == 0 and features["form.10-K.count_90d"] == 1
    assert features["item.2.02.count_30d"] == 1 and features["item.2.02.days_since"] == 21
    assert features["item.5.02.count_30d"] == 1
    # A real zero, next to a "since" that has nothing to count from.
    assert features["form.10-Q.count_90d"] == 0
    assert features["form.10-Q.days_since"] is None
    assert row["missing"]["form.10-Q.days_since"] == "no_prior_filing_known"
    assert set(row["missing"]) == {name for name, value in features.items() if value is None}


def test_the_window_includes_its_first_day():
    rows = [_row(1, "10-K", "2026-03-01"), _row(2, "10-Q", "2026-02-28")]
    features = _one(rows)["features"]
    assert features["form.10-K.days_since"] == 30 and features["form.10-K.count_30d"] == 1
    assert features["form.10-Q.days_since"] == 31 and features["form.10-Q.count_30d"] == 0


def test_amendments_are_their_own_kind_and_their_items_are_opt_in():
    rows = [_row(1, "8-K", "2026-03-10", "2.02"), _row(2, "8-K/A", "2026-03-12", "2.02")]
    features = _one(rows)["features"]
    assert (features["form.8-K.count_30d"], features["form.8-K/A.count_30d"]) == (1, 1)
    assert features["item.2.02.count_30d"] == 1
    amended = FeatureSpec(windows=(30,), forms=(), items=("2.02",), amended_items=True)
    assert _one(rows, spec=amended)["features"] == {
        "item.2.02.count_30d": 2,
        "item.2.02.days_since": 19,
    }


def test_a_filing_dated_after_the_as_of_day_but_known_is_zero_days_old():
    row = _row(1, "10-K", "2026-04-01", known_at="2026-03-30T22:00:00Z")
    assert _one([row])["features"]["form.10-K.days_since"] == 0


# -- point in time -------------------------------------------------------------------------


def test_known_at_equal_to_as_of_counts_and_one_microsecond_earlier_does_not():
    known = "2026-03-10T23:00:00Z"
    rows = [_row(1, "10-K", "2026-01-20"), _row(2, "8-K", "2026-03-10", "2.02", known_at=known)]
    from tessera_trading_events._common import parse_utc

    at = parse_utc(known, "t")
    assert _one(rows, at)["features"]["form.8-K.count_30d"] == 1
    assert _one(rows, at - timedelta(microseconds=1))["features"]["form.8-K.count_30d"] == 0


@pytest.mark.parametrize("entities", [None, [A, B]])
def test_later_input_never_changes_an_earlier_as_of(entities):
    times = ["2026-02-15", "2026-03-15", AS_OF]
    later = [
        _row(9, "8-K", "2026-04-02", "junk"),
        _row(10, "10-K", "2026-04-02", entity="sec-cik:0000000003"),
        _row(2, "8-K", "2026-03-10", "4.02", known_at="2026-04-05T00:00:00Z", release=2),
        _row(3, None, "2026-03-20", known_at="2026-04-05T00:00:00Z", release=2, retracted=True),
        _pages(5, 1, "2026-04-06T00:00:00Z"),
    ]
    before = build_event_features(BASE, times, spec=SPEC, entities=entities)
    after = build_event_features(BASE + later, times, spec=SPEC, entities=entities)
    assert after.to_bytes() == before.to_bytes() and after.digest() == before.digest()
    # The audit, unlike the rows, does see them.
    seen = after.audit["as_of"][-1]
    assert seen["releases_not_yet_known"] == (3 if entities else 4)
    assert seen["filings_not_yet_known"] == (1 if entities else 2)


def test_a_time_computed_alone_equals_the_same_time_in_a_series():
    series = build_event_features(BASE, ["2026-02-15", "2026-03-15", AS_OF], spec=SPEC)
    alone = build_event_features(BASE, "2026-03-15", spec=SPEC)
    assert alone.rows == tuple(r for r in series.rows if r["as_of"] == "2026-03-15T00:00:00Z")


def test_the_latest_known_release_counts_once():
    """How a recorded restatement of items is used, if a log holds one.

    The bundled connector does not produce this history by default: the value (the form) is
    unchanged, and a log adds no release when only attributes such as ``items`` change."""
    rows = [
        _row(1, "8-K", "2026-03-02", "2.02"),
        _row(1, "8-K", "2026-03-02", "5.02", known_at="2026-03-20T00:00:00Z", release=2),
    ]
    early, late = (_one(rows, at)["features"] for at in ("2026-03-19", "2026-03-21"))
    assert (early["item.2.02.count_30d"], early["item.5.02.count_30d"]) == (1, 0)
    assert (late["item.2.02.count_30d"], late["item.5.02.count_30d"]) == (0, 1)
    assert late["form.8-K.count_30d"] == 1
    # Restated, not refiled: its age still runs from the filing date.
    assert late["form.8-K.days_since"] == 19


def test_a_retraction_removes_the_filing_once_known():
    gone = _row(2, None, "2026-03-10", known_at="2026-03-25T00:00:00Z", release=2, retracted=True)
    result = build_event_features(BASE + [gone], ["2026-03-24", "2026-03-25"], spec=SPEC)
    before, after = (r["features"] for r in result.rows if r["entity"] == A)
    assert before["item.2.02.count_30d"] == 1 and after["item.2.02.count_30d"] == 0
    assert [a["filings_retracted"] for a in result.audit["as_of"]] == [0, 1]


def test_a_filing_can_come_back_after_a_retraction_and_can_be_redated():
    known = "2026-03-25T00:00:00Z"
    gone = _row(1, None, "2026-03-02", known_at="2026-03-10T00:00:00Z", release=2, retracted=True)
    back = _row(1, "10-K", "2026-03-02", known_at=known, release=3)
    first = _row(1, "10-K", "2026-03-02")
    assert _one([first, gone, back])["features"]["form.10-K.count_30d"] == 1
    # The new date is another dated-row key; with or without the old one retracted, one filing.
    redated = _row(1, "10-K", "2026-03-05", known_at=known)
    for rows in ([first, redated], [first, gone, redated]):
        features = _one(rows)["features"]
        assert features["form.10-K.count_30d"] == 1 and features["form.10-K.days_since"] == 26


def test_releases_without_an_order_are_refused_only_once_known():
    known = "2026-03-20T00:00:00Z"
    rows = [_row(1, form, "2026-03-02", known_at=known) for form in ("10-K", "10-Q")]
    assert _one(rows, "2026-03-19")["status"] == "missing"
    with pytest.raises(EventsRefused) as refused:
        _one(rows)
    assert refused.value.code == "release_ambiguous"


def test_two_filing_dates_known_at_one_time_are_refused_until_a_later_row_decides():
    known, later = "2026-03-20T00:00:00Z", "2026-03-25T00:00:00Z"
    first = _row(1, "10-K", "2026-03-02", known_at=known)
    # Release numbers count per filing date, so a higher one does not decide between dates.
    for release in (1, 2):
        rows = [first, _row(1, "10-K", "2026-03-05", known_at=known, release=release)]
        for order in (rows, rows[::-1]):
            with pytest.raises(EventsRefused, match="two filing dates") as refused:
                _one(order)
            assert refused.value.code == "release_ambiguous"
        assert _one(rows, "2026-03-19")["status"] == "missing"
        gone = _row(1, None, "2026-03-02", known_at=later, release=2, retracted=True)
        assert _one([*rows, gone])["features"]["form.10-K.days_since"] == 26
        third = _row(1, "10-K", "2026-03-07", known_at=later)
        assert _one([*rows, third])["features"]["form.10-K.days_since"] == 24


def test_a_latest_cut_is_flagged_and_strict_mode_refuses_it():
    known = "2026-03-20T00:00:00Z"
    first = _row(1, "8-K", "2026-03-02", "2.02")
    second = _row(1, "8-K", "2026-03-02", "5.02", known_at=known, release=2)
    times = ["2026-03-10", "2026-03-21"]
    latest = [BASE[0], second]
    result = build_event_features(latest, times, spec=SPEC)
    gap = {
        "accession": second["dimension"],
        "entity": A,
        "filed": "2026-03-02",
        "releases": [2],
    }
    # The earlier time has a zero that is not one; only the input-wide list can say so.
    assert result.rows[0]["features"]["form.8-K.count_30d"] == 0
    assert [a["filings_with_release_gaps"] for a in result.audit["as_of"]] == [[], [gap]]
    assert result.audit["input"]["filings_with_release_gaps"] == [gap]
    with pytest.raises(EventsRefused) as refused:
        build_event_features(latest, times, spec=SPEC, strict_releases=True)
    assert refused.value.code == "release_gap"

    whole = build_event_features([*latest, first], times, spec=SPEC, strict_releases=True)
    assert whole.rows[0]["features"]["form.8-K.count_30d"] == 1
    assert whole.audit["input"]["filings_with_release_gaps"] == []
    # An issuer outside the universe does not matter, and an unstated number says nothing.
    build_event_features(latest, times, entities=[B], strict_releases=True)
    record = FilingRelease(A, "x", "2026-03-02", known, form="10-K")
    assert not build_event_features([record], AS_OF, strict_releases=True).audit["input"][
        "filings_with_release_gaps"
    ]


def test_release_two_known_before_release_one_is_accepted_and_listed():
    # keep_source files a late arrival at its own, earlier time.
    first = _row(1, "8-K", "2026-03-02", "2.02", known_at="2026-03-20T00:00:00Z")
    second = _row(1, "8-K", "2026-03-02", "5.02", known_at="2026-03-10T00:00:00Z", release=2)
    result = build_event_features(
        [first, second], ["2026-03-15", AS_OF], spec=SPEC, strict_releases=True
    )
    assert result.rows[0]["features"]["item.5.02.count_30d"] == 1
    assert result.rows[1]["features"]["item.2.02.count_30d"] == 1
    early, late = (a["filings_with_release_gaps"] for a in result.audit["as_of"])
    assert [g["releases"] for g in early] == [[2]] and late == []
    # A vintages cut taken between the two holds release 2 alone, and is not refused.
    assert _one([second], "2026-03-15") == result.rows[0]


# -- missing is not zero -------------------------------------------------------------------


def test_an_issuer_without_known_filings_is_missing_not_zero():
    for rows in ([], [_row(1, "10-K", "2026-05-01")]):
        row = _one(rows)
        assert (row["status"], row["reason"]) == ("missing", "no_known_filings")
        assert set(row["features"].values()) == {None}
        assert set(row["missing"].values()) == {"no_known_filings"}


def test_an_issuer_whose_filings_were_all_retracted_is_missing():
    known = "2026-03-05T00:00:00Z"
    gone = _row(1, None, "2026-03-02", known_at=known, release=2, retracted=True)
    assert _one([_row(1, "10-K", "2026-03-02"), gone])["reason"] == "all_filings_retracted"


@pytest.mark.parametrize("items", ["", "Item 2", "9.99", "5"])
def test_an_8k_with_unresolved_items_makes_item_counts_missing(items):
    rows = [_row(1, "8-K", "2026-01-10", "2.02"), _row(2, "8-K", "2026-02-10", items)]
    row = _one(rows)
    features = row["features"]
    assert features["form.8-K.count_90d"] == 2
    assert features["item.2.02.count_30d"] == 0  # the unresolved 8-K is outside this window
    for name in ("item.2.02.count_90d", "item.5.02.count_90d", "item.2.02.days_since"):
        assert features[name] is None and row["missing"][name] == "items_unresolved"
    # A newer 8-K that did parse settles "since" for its own item, and only for that.
    newer = _one([*rows, _row(3, "8-K", "2026-03-10", "2.02")])["features"]
    assert newer["item.2.02.days_since"] == 21 and newer["item.5.02.days_since"] is None


def test_stated_coverage_decides_what_a_zero_can_mean():
    def reasons(**stated):
        return _one(BASE, coverage={A: Coverage(**stated)})["missing"]

    ended = reasons(through="2026-03-30T00:00:00Z")
    assert set(ended.values()) == {"coverage_ends_before_as_of"} and len(ended) == 30
    assert "form.10-Q.count_30d" not in reasons(through=AS_OF)
    begins = reasons(start="2026-03-01")
    assert begins["form.10-Q.count_90d"] == "window_before_coverage"
    assert "form.10-Q.count_30d" not in begins
    only = reasons(forms=KIND_FORMS["8-K"])
    assert only["form.10-Q.count_30d"] == only["form.8-K/A.count_30d"] == "form_not_covered"
    assert "form.8-K.count_30d" not in only and "item.2.02.count_30d" not in only


def test_kind_forms_lists_exactly_the_forms_counted_under_each_kind():
    kinds = {kind for family in FORM_FAMILIES for kind in (family, f"{family}/A")}
    assert set(KIND_FORMS) == kinds - {"OTHER", "OTHER/A"}
    for kind, names in KIND_FORMS.items():
        assert names and {form_kind(name) for name in names} == {kind}
    with pytest.raises(TypeError):
        KIND_FORMS["8-K"] = ("8-K",)


def test_a_filter_on_exact_forms_covers_only_whole_kinds():
    spec = FeatureSpec(windows=(90,), forms=("8-K", "SC 13D", "OTHER"), items=("2.02",))
    source = [
        _row(1, "10-K", "2026-01-20"),
        _row(2, "SCHEDULE 13D", "2026-03-10"),
        _row(3, "8-K12B", "2026-03-11", "2.02"),
    ]

    def run(*forms):
        kept = [row for row in source if row["value"] in ("10-K", *forms)]
        return _one(kept, spec=spec, coverage={A: Coverage(forms=forms)})

    # The source has one filing of each kind, and this filter left both of them out.
    partial = run("SC 13D", "8-K")
    names = ("form.SC 13D.count_90d", "form.8-K.count_90d", "item.2.02.count_90d")
    for name in (*names, "form.8-K.days_since"):
        assert partial["features"][name] is None
        assert partial["missing"][name] == "form_not_covered"

    whole = run(*KIND_FORMS["SC 13D"], *KIND_FORMS["8-K"])
    assert [whole["features"][name] for name in names] == [1, 1, 1]
    # An amendment is a kind of its own, and no filter covers OTHER.
    for name in ("form.8-K/A.count_90d", "form.SC 13D/A.count_90d", "form.OTHER.count_90d"):
        assert whole["missing"][name] == "form_not_covered"


def test_covered_kinds_come_from_the_exact_requested_forms():
    assert Coverage().covered_kinds is None
    assert Coverage(forms=()).covered_kinds == ()
    assert Coverage(forms=["10-K405", "POS AM", "OTHER"]).covered_kinds == ()
    assert Coverage(forms=["SC 13D", "SCHEDULE 13D/A"]).covered_kinds == ()
    both = Coverage(forms=["SC 13D/A", "SCHEDULE 13D/A", "20-F"])
    assert set(both.covered_kinds) == {"SC 13D/A", "20-F"}
    # The connector's filter compares names as written, so a near miss covers nothing.
    assert Coverage(forms=["20-f", " 20-F"]).covered_kinds == ()
    for kind, names in KIND_FORMS.items():
        assert Coverage(forms=names).covered_kinds == (kind,)
        assert Coverage(forms=names[1:]).covered_kinds == ()


def test_a_stated_start_settles_unread_pages():
    # An 8-K-only download: the recent table reaches back to 2020, the first 8-K is from 2026.
    rows = [_row(1, "8-K", "2026-01-20", "2.02"), _pages(3, 0, "2026-03-25T00:00:00Z")]
    spec = FeatureSpec(windows=(90, 365, 3650), forms=("8-K",), items=("2.02",))
    unstated = _one(rows, spec=spec)["missing"]
    assert unstated["form.8-K.count_90d"] == "older_pages_not_read"
    stated = Coverage(start="2020-01-05", forms=KIND_FORMS["8-K"])
    row = _one(rows, spec=spec, coverage={A: stated}, strict_pages=True)
    for name in ("form.8-K", "item.2.02"):
        assert [row["features"][f"{name}.count_{n}d"] for n in (90, 365)] == [1, 1]
        assert row["missing"][f"{name}.count_3650d"] == "window_before_coverage"


def test_an_incremental_download_after_a_backfill_counts_as_unread_until_start_is_stated():
    pages = [_pages(3, 3, "2026-03-01T00:00:00Z"), _pages(3, 0, "2026-03-25T00:00:00Z")]
    rows = [*BASE, *pages]
    assert _one(rows)["missing"]["form.8-K.count_90d"] == "older_pages_not_read"
    with pytest.raises(EventsRefused, match="pages_unread"):
        _one(rows, strict_pages=True)
    stated = _one(rows, strict_pages=True, coverage={A: Coverage(start="2015-01-01")})
    assert stated["features"]["form.8-K.count_90d"] == 2


LONG = FeatureSpec(windows=(30, 1825, 3650), forms=("10-K", "8-K"), items=("2.02",))
BACKFILL = [
    _row(1, "10-K", "2010-02-01"),
    _row(2, "8-K", "2019-12-02", "2.02"),
    _pages(3, 3, "2020-01-05T00:00:00Z"),
]
# Rows start in 2025: whatever was filed from 2020 to 2024 is in the unread pages.
INCREMENT = [
    _row(3, "8-K", "2025-03-03", "5.02"),
    _row(4, "8-K", "2026-03-10", "2.02"),
    _pages(5, 0, "2026-03-25T00:00:00Z"),
]


def test_a_gap_between_two_downloads_makes_every_value_missing():
    row = _one([*BACKFILL, *INCREMENT], spec=LONG)
    assert row["status"] == "covered"
    assert set(row["features"].values()) == {None}
    assert set(row["missing"].values()) == {"older_pages_not_read"}
    # The same holds when the first download was incomplete too.
    partial = _pages(3, 0, "2020-01-05T00:00:00Z")
    row = _one([*BACKFILL[:2], partial, *INCREMENT], spec=LONG)
    assert set(row["missing"].values()) == {"older_pages_not_read"}
    # A later download that read every page closes the gap, whatever came before it.
    whole = _one([*BACKFILL, *INCREMENT, _pages(5, 5, "2026-03-26T00:00:00Z")], spec=LONG)
    assert whole["features"]["form.10-K.count_1825d"] == 0
    assert whole["features"]["form.10-K.days_since"] == 5902


def test_one_incomplete_download_only_affects_windows_past_its_rows():
    for rows in (INCREMENT, [*INCREMENT, INCREMENT[-1]]):  # a duplicate is not a second download
        row = _one(rows, spec=LONG)
        assert row["features"]["form.8-K.count_30d"] == 1
        assert row["features"]["form.10-K.count_30d"] == 0
        assert row["features"]["form.8-K.days_since"] == 21
        assert row["missing"]["form.8-K.count_1825d"] == "older_pages_not_read"
        assert row["missing"]["form.10-K.days_since"] == "no_prior_filing_known"


def test_the_gap_rule_uses_only_page_counts_known_at_the_time():
    rows = [*BACKFILL, *INCREMENT]
    times = ["2020-01-01", "2020-02-01", "2026-03-24", AS_OF]
    result = build_event_features(rows, times, spec=LONG, entities=[A])
    earlier = build_event_features(rows[:-1], times[:3], spec=LONG, entities=[A])
    assert result.rows[:3] == earlier.rows
    assert "older_pages_not_read" not in result.rows[2]["missing"].values()
    assert set(result.rows[3]["missing"].values()) == {"older_pages_not_read"}
    # Those earlier values may be wrong, and the audit counts them: before any download only the
    # windows past the oldest row (2010-02-01), after the first one all three.
    counted = [at["windows_with_pages_unread_later"] for at in result.audit["as_of"]]
    assert counted == [1, 3, 3, 0]


def test_a_later_gap_counts_only_windows_not_already_missing():
    rows = [*INCREMENT, _pages(6, 0, "2026-05-01T00:00:00Z")]
    (at,) = build_event_features(rows, AS_OF, spec=LONG).audit["as_of"]
    assert at["issuers_with_pages_unread_later"] == [A]
    assert at["windows_with_pages_unread_later"] == 1  # the two long ones are missing already


def test_a_stated_start_settles_a_gap_but_not_a_last_filing_before_it():
    stated = {A: Coverage(start="2025-01-01")}
    row = _one([*BACKFILL, *INCREMENT], spec=LONG, coverage=stated)
    assert row["features"]["form.10-K.count_30d"] == 0
    assert row["features"]["form.8-K.days_since"] == 21
    assert row["missing"]["form.10-K.count_1825d"] == "window_before_coverage"
    assert row["features"]["form.10-K.days_since"] is None
    assert row["missing"]["form.10-K.days_since"] == "last_filing_before_coverage"


@pytest.mark.parametrize(
    ("start", "expected"), [("2026-03-10", 21), ("2026-03-11", None), ("2010-01-01", 21)]
)
def test_days_since_needs_the_last_filing_on_or_after_the_stated_start(start, expected):
    rows = [_row(1, "8-K", "2026-03-10", "2.02")]
    row = _one(rows, coverage={A: Coverage(start=start)})
    for name in ("form.8-K.days_since", "item.2.02.days_since"):
        assert row["features"][name] == expected
        reason = None if expected else "last_filing_before_coverage"
        assert row["missing"].get(name) == reason


def test_unread_older_pages_make_windows_past_the_rows_missing():
    rows = BASE[1:3]
    short = _one([*rows, _pages(3, 0, "2026-03-25T00:00:00Z")])
    assert short["missing"]["form.8-K.count_30d"] == "older_pages_not_read"
    assert short["features"]["form.8-K.days_since"] == 11
    assert _one([*rows, _pages(3, 3, "2026-03-25T00:00:00Z")]) == _one(rows)
    # Known only after as_of: it changes nothing here and the audit says so.
    late = build_event_features([*rows, _pages(3, 0, "2026-04-25T00:00:00Z")], AS_OF, spec=SPEC)
    assert late.rows == build_event_features(rows, AS_OF, spec=SPEC).rows
    assert late.audit["input"]["issuers_with_unread_pages"] == [A]


def test_unread_pages_learned_later_are_counted_per_time_and_strict_mode_refuses():
    rows = [*BASE, _pages(0, 0, "2026-03-25T00:00:00Z", B), _pages(3, 0, "2026-03-25T00:00:00Z")]
    times = ["2026-01-01", "2026-03-15", AS_OF]

    def run(**options):
        return build_event_features(rows, times, spec=SPEC, entities=[A, B], **options)

    def counted(result):
        names = ("issuers_with_pages_unread_later", "windows_with_pages_unread_later")
        return [tuple(at[name] for name in names) for at in result.audit["as_of"]]

    # At first nothing is known (already missing); then the 90-day window passes the oldest row
    # (2026-01-20, 54 days back) and the 30-day one does not; at last the rows say so themselves.
    result = run()
    assert counted(result) == [([], 0), ([A], 1), ([], 0)]
    missing = [row["missing"] for row in result.rows if row["entity"] == A]
    assert "form.8-K.count_90d" not in missing[1]
    assert missing[2]["form.8-K.count_90d"] == "older_pages_not_read"
    assert result.rows[:4] == build_event_features(BASE, times[:2], spec=SPEC, entities=[A, B]).rows

    with pytest.raises(EventsRefused) as refused:
        run(strict_pages=True)
    assert refused.value.code == "pages_unread"
    with pytest.raises(EventsRefused, match="pages_unread"):
        run(strict_pages=True, coverage={A: Coverage(through=AS_OF)})
    stated = run(strict_pages=True, coverage={A: Coverage(start="2026-01-20")})
    assert counted(stated) == [([], 0)] * 3
    gone = [row["missing"] for row in stated.rows if row["entity"] == A][1]
    assert gone["form.8-K.count_90d"] == "window_before_coverage"
    # A later download that read everything settles it, and so does leaving the issuer out.
    rows.append(_pages(3, 3, "2026-04-25T00:00:00Z"))
    assert counted(run(strict_pages=True)) == [([], 0)] * 3
    rows.pop()
    build_event_features(rows, times, spec=SPEC, entities=[B], strict_pages=True)


def _refused(rows, **options):
    with pytest.raises(EventsRefused) as refused:
        build_event_features(rows, AS_OF, spec=SPEC, **options)
    return refused.value.code


def _unknown(rows, **options):
    result = build_event_features(rows, AS_OF, spec=SPEC, **options)
    return result.audit["input"]["issuers_with_pages_unknown"]


def test_filings_without_a_page_count_are_listed_and_strict_mode_refuses_them():
    # A cut of only edgar.filing: the pages row is gone, and with it every sign of unread pages.
    filing, pages = _row(1, "8-K", "2026-03-10", "2.02"), _pages(3, 0, "2026-03-25T00:00:00Z")
    row = _one([filing])
    assert row["features"]["form.10-K.count_90d"] == 0  # the default values stay as they are
    result = build_event_features([filing], AS_OF, spec=SPEC)
    assert result.audit["input"]["issuers_with_unread_pages"] == []
    assert _unknown([filing]) == [A]
    assert _refused([filing], strict_pages=True) == "pages_unknown"
    # An end or a form filter says nothing about older pages; a start does.
    ended = {A: Coverage(through=AS_OF, forms=KIND_FORMS["8-K"])}
    assert _unknown([filing], coverage=ended) == [A]
    assert _refused([filing], coverage=ended, strict_pages=True) == "pages_unknown"
    assert _unknown([filing], coverage={A: Coverage(start="2015-01-01")}, strict_pages=True) == []
    # With the pages row it is known, whichever way it turns out and whenever it was learned.
    assert _unknown([filing, pages]) == []
    assert _refused([filing, pages], strict_pages=True) == "pages_unread"
    for known_at in ("2026-03-25T00:00:00Z", "2026-04-25T00:00:00Z"):
        assert _unknown([filing, _pages(3, 3, known_at)], strict_pages=True) == []


def test_only_issuers_used_with_filings_can_lack_a_page_count():
    assert _unknown(BASE) == [A, B]
    assert _unknown([*BASE, _pages(0, 0, "2026-03-25T00:00:00Z")]) == [B]
    assert _unknown(BASE, entities=[B, "sec-cik:0000000009"]) == [B]
    assert _unknown(BASE, entities=["sec-cik:0000000009"], strict_pages=True) == []


def _retracted(pages, known_at, release=2):
    return {**pages, "value": None, "retracted": True, "known_at": known_at, "release": release}


def test_a_retracted_page_count_no_longer_applies_once_the_retraction_is_known():
    rows = BASE[1:3]
    for read in (0, 3):
        count = _pages(3, read, "2026-03-22T00:00:00Z")
        gone = _retracted(count, "2026-03-25T00:00:00Z")
        for given in ([*rows, count, gone], [gone, count, *rows]):
            assert _one(given) == _one(rows)
            assert _unknown(given) == [A]
            assert _refused(given, strict_pages=True) == "pages_unknown"
            # Before the retraction the count still applies, and the bytes are as without it.
            before = build_event_features(given, "2026-03-24", spec=SPEC)
            same = build_event_features([*rows, count], "2026-03-24", spec=SPEC)
            assert before.to_bytes() == same.to_bytes()
        # A release after the retraction restores the key.
        back = {**_pages(3, 3, "2026-03-22T00:00:00Z"), "release": 3}
        back["known_at"] = "2026-03-26T00:00:00Z"
        assert _unknown([*rows, count, gone, back], strict_pages=True) == []


def test_a_retraction_withdraws_only_the_page_count_it_names():
    rows = BASE[1:3]
    old, new = _pages(3, 0, "2026-03-12T00:00:00Z"), _pages(3, 3, "2026-03-22T00:00:00Z")
    gone = _retracted(new, "2026-03-25T00:00:00Z")
    assert _unknown([*rows, old, new], strict_pages=True) == []
    # The older, incomplete count decides again. Both downloads happened, so a gap is possible.
    assert _refused([*rows, old, new, gone], strict_pages=True) == "pages_unread"
    row = _one([*rows, old, new, gone])
    assert row["missing"]["form.8-K.days_since"] == "older_pages_not_read"
    # Withdrawing the first of two counts does not undo its download either.
    first = _retracted(BACKFILL[2], "2020-02-01T00:00:00Z")
    row = _one([*BACKFILL, first, *INCREMENT], spec=LONG)
    assert set(row["missing"].values()) == {"older_pages_not_read"}


def test_page_counts_of_equal_rank_are_read_the_worst_way_in_any_order():
    whole, unread = (_pages(3, read, "2026-03-22T00:00:00Z") for read in (3, 0))
    gone = _retracted(whole, whole["known_at"], release=1)
    for pair, code in (
        ((whole, unread), "pages_unread"),
        ((gone, unread), "pages_unread"),
        ((whole, gone), "pages_unknown"),
    ):
        for given in (pair, pair[::-1]):
            assert _refused([*BASE[1:3], *given], strict_pages=True) == code


def _day_pages(day, release, read):
    """The page count of one download day; all of them became known at the same time."""
    row = _pages(3, read, "2026-03-22T00:00:00Z")
    return {**row, "event_time": f"{day}T00:00:00Z", "release": release}


@pytest.mark.parametrize(("whole_release", "unread_release"), [(3, 2), (2, 3), (2, 2)])
@pytest.mark.parametrize(
    ("whole_day", "unread_day"), [("2026-03-20", "2026-03-21"), ("2026-03-21", "2026-03-20")]
)
def test_release_numbers_do_not_rank_page_counts_of_different_downloads(
    whole_day, unread_day, whole_release, unread_release
):
    whole = _day_pages(whole_day, whole_release, 3)
    unread = _day_pages(unread_day, unread_release, 0)
    outputs = set()
    for pair in ((whole, unread), (unread, whole)):
        rows = [*BASE[1:3], *pair]
        result = build_event_features(rows, AS_OF, spec=SPEC, entities=[A])
        outputs.add(result.to_bytes())
        (row,) = result.rows
        assert row["features"]["form.10-K.count_30d"] is None
        assert set(row["missing"].values()) == {"older_pages_not_read"}
        assert result.audit["input"]["issuers_with_unread_pages"] == [A]
        assert _refused(rows, strict_pages=True) == "pages_unread"
    assert len(outputs) == 1


def test_two_unread_downloads_known_at_one_time_are_two_downloads():
    first, second = _day_pages("2026-03-20", 1, 0), _day_pages("2026-03-21", 1, 0)
    filings = [_row(1, "8-K", "2026-01-20", "2.02"), _row(2, "8-K", "2026-03-10", "2.02")]
    # One download, even if its row is repeated, leaves the window inside its rows alone.
    assert _one([*filings, first, first])["features"]["form.8-K.count_30d"] == 1
    for pair in ((first, second), (second, first)):
        row = _one([*filings, *pair])
        assert set(row["features"].values()) == {None}
        assert set(row["missing"].values()) == {"older_pages_not_read"}


def test_within_one_download_day_the_higher_release_still_decides():
    unread, whole = _day_pages("2026-03-20", 1, 0), _day_pages("2026-03-20", 2, 3)
    for pair in ((unread, whole), (whole, unread)):
        assert _unknown([*BASE[1:3], *pair], strict_pages=True) == []


def test_coverage_names_and_values_are_checked():
    stated = Coverage(start="2026-01-01")
    typo = "sec-cik:1"
    for bad in ({A: stated, typo: stated}, {A: {"start": "2026-01-01"}}, {A: None}, {1: stated}):
        with pytest.raises(EventsRefused, match="parameter_invalid"):
            _one(BASE, coverage=bad)
    for bad in ([A], "", {typo: "2026-01-01"}):
        with pytest.raises(EventsRefused, match="parameter_invalid"):
            build_event_features(BASE, AS_OF, coverage=bad)
    # Without a universe a name may be for an issuer with no rows yet: listed, not refused.
    open_ended = build_event_features(BASE, AS_OF, coverage={A: stated, typo: stated})
    assert open_ended.audit["input"]["coverage_unmatched"] == [typo]
    # In the universe but without rows is not a mistake.
    known = build_event_features(BASE, AS_OF, entities=[A, typo], coverage={typo: stated})
    assert known.audit["input"]["coverage_unmatched"] == []


# -- bytes and audit -----------------------------------------------------------------------


def test_the_bytes_do_not_depend_on_input_order_or_duplicates():
    rows = [*BASE, _row(5, "8-K", "2026-03-21", "junk"), _row(6, "ODD", "2026-03-22")]
    links = [
        EventLink(A, "news", f"n{i}", "2026-03-21T00:00:00Z", filed="2026-03-20") for i in "ba"
    ]
    times = [AS_OF, "2026-03-01"]
    first = build_event_features(rows, times, links=links)
    for seed in range(5):
        shuffled = random.Random(seed).sample(rows, len(rows))
        again = build_event_features(shuffled, times[::-1], links=links[::-1])
        assert again.to_bytes() == first.to_bytes() and again.audit == first.audit
    assert build_event_features(rows + rows, times, links=links).to_bytes() == first.to_bytes()
    assert first.digest() == hashlib.sha256(first.to_bytes()).hexdigest()
    payload = json.loads(first.to_bytes())
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    assert canonical.encode() == first.to_bytes()


def test_the_bytes_are_the_same_in_another_process():
    code = (
        "import json,sys;from tessera_trading_events import build_event_features as b;"
        "print(b(json.load(sys.stdin), '2026-03-31').digest())"
    )
    found = {
        subprocess.run(
            [sys.executable, "-c", code],
            input=json.dumps(BASE),
            capture_output=True,
            text=True,
            check=True,
            env={
                "PYTHONDONTWRITEBYTECODE": "1",
                "PYTHONHASHSEED": seed,
                "PYTHONPATH": str(SRC),
            },
        ).stdout.strip()
        for seed in ("1", "2")
    }
    assert found == {build_event_features(BASE, AS_OF).digest()}


def test_the_audit_accounts_for_every_row():
    rows = [
        *BASE,
        BASE[0],
        {**BASE[0], "field": "edgar.tickers"},
        _pages(0, 0, "2026-03-25T00:00:00Z"),
        _row(2, "8-K", "2026-03-10", "2.02,9.01", known_at="2026-03-12T00:00:00Z", release=2),
        _row(3, None, "2026-03-20", known_at="2026-03-22T00:00:00Z", release=2, retracted=True),
        _row(5, "8-K", "2026-03-21"),
        _row(6, "8-K", "2026-03-21", "2.02;5.02"),
        _row(7, "8-K/A", "2026-03-21", "9.99"),
        _row(8, "ODD", "2026-03-22"),
        _row(9, "10-Q", "2026-05-01"),
    ]
    universe = [A, "sec-cik:0000000009"]
    audit = build_event_features(rows, AS_OF, spec=SPEC, entities=universe).audit
    assert audit["input"] == {
        "coverage_unmatched": [],
        "duplicate_rows": 1,
        "filing_releases": 11,
        "filings_with_release_gaps": [],
        "ignored_by_field": {"edgar.tickers": 1},
        "ignored_rows": 1,
        "issuers_outside_universe": [B],
        "issuers_with_pages_unknown": [],
        "issuers_with_unread_pages": [],
        "pages_rows": 1,
        "rows": 14,
    }
    (at,) = audit["as_of"]
    assert at["filings_used"] == 6 and at["filings_not_yet_known"] == 1
    assert at["filings_retracted"] == 1 and at["releases_superseded"] == 2
    assert at["filings_by_form"] == {"10-K": 1, "8-K": 3, "8-K/A": 1, "OTHER": 1}
    assert at["forms_unmapped"] == {"ODD": 1}
    assert at["items_8k"] == {
        "items_parsed": 1,
        "items_missing": 1,
        "items_malformed": 1,
        "items_unknown": 1,
    }
    issues = {i["accession"][-1]: (i["status"], i["reason"]) for i in at["item_issues"]}
    assert issues == {
        "5": ("missing", "items_missing"),
        "6": ("malformed", "item_token_malformed"),
        "7": ("unknown", "item_code_unknown"),
    }
    assert at["issuers_covered"] == [A]
    assert at["issuers_missing"] == {"sec-cik:0000000009": "no_known_filings"}
    assert at["missing_features"]["no_known_filings"] == 30
    assert at["missing_features"]["items_unresolved"] == 6


# -- links ---------------------------------------------------------------------------------


def test_links_attach_by_accession_or_date_without_changing_a_feature():
    accession = BASE[1]["dimension"]
    links = [
        EventLink(A, "news", "by-accession", "2026-03-11T00:00:00Z", accession=accession),
        EventLink(A, "news", "by-date", "2026-03-21T00:00:00Z", filed="2026-03-20"),
        EventLink(A, "news", "future", "2026-04-01T00:00:00Z", accession=accession),
        EventLink(A, "news", "nothing", "2026-03-11T00:00:00Z", filed="2026-03-11"),
        EventLink("sec-cik:0000000009", "news", "nobody", AS_OF, filed="2026-03-11"),
    ]
    plain = build_event_features(BASE, AS_OF, spec=SPEC, entities=[A])
    linked = build_event_features(BASE, AS_OF, spec=SPEC, entities=[A], links=links)
    assert "links" not in plain.rows[0] and "links" not in plain.audit["as_of"][0]
    assert linked.rows[0]["features"] == plain.rows[0]["features"]
    attached = {link["ref"]: link for link in linked.rows[0]["links"]}
    assert set(attached) == {"by-accession", "by-date"}
    assert attached["by-accession"]["accessions"] == [accession]
    assert attached["by-date"]["accessions"] == [BASE[2]["dimension"]]
    assert linked.audit["as_of"][0]["links"] == {
        "attached": 2,
        "entity_without_row": 1,
        "not_yet_known": 1,
        "outside_windows": 0,
        "unmatched": 1,
    }


@pytest.mark.parametrize("target", [{}, {"accession": "x", "filed": "2026-03-20"}])
def test_a_link_names_exactly_one_target(target):
    with pytest.raises(EventsRefused, match="link_malformed"):
        EventLink(A, "news", "n", AS_OF, **target)


# -- input shapes and refusals -------------------------------------------------------------


def test_rows_row_objects_and_records_give_the_same_bytes():
    objects = [DatedRowView(DatedRow.from_json(row)) for row in BASE]
    records = [
        FilingRelease(
            entity=row["entity"],
            accession=row["dimension"],
            filed=row["event_time"][:10],
            known_at=row["known_at"],
            form=row["value"],
            items=row["attributes"].get("items", ""),
            release=row["release"],
        )
        for row in BASE
    ]
    expected = build_event_features(BASE, AS_OF).to_bytes()
    assert build_event_features(objects, AS_OF).to_bytes() == expected
    assert build_event_features(records, AS_OF).to_bytes() == expected


def test_the_connector_s_own_observations_are_read():
    from tessera_connector_edgar.filings import EdgarSubmissionsConnector

    table = {
        "accessionNumber": ["0000000001-26-000001", "0000000001-26-000002"],
        "filingDate": ["2026-03-10", "2026-03-20"],
        "form": ["8-K", "10-K/A"],
        "items": ["9.01,2.02", ""],
    }
    document = {"cik": "1", "filings": {"recent": table, "files": []}}
    payload = RawPayload(
        "https://data.sec.gov/submissions/CIK0000000001.json#older_pages_read=0",
        json.dumps(document).encode(),
        "2026-03-25T00:00:00Z",
        "application/json",
    )
    connector = EdgarSubmissionsConnector(user_agent="Example admin@example.com")
    result = build_event_features(connector.normalize(payload), AS_OF, spec=SPEC)
    (row,) = result.rows
    assert row["entity"] == A and row["features"]["item.2.02.days_since"] == 21
    assert row["features"]["form.10-K/A.count_30d"] == 1
    assert result.audit["input"]["pages_rows"] == 1


def _master_observations():
    """What the security master's connector makes of a 10-Q and two 8-Ks: one of the 8-Ks."""
    master = pytest.importorskip("tessera_trading_securitymaster.edgar")
    table = {
        "accessionNumber": [f"0000000001-26-{n:06d}" for n in (1, 2, 3)],
        "filingDate": ["2026-03-10", "2026-03-11", "2026-03-12"],
        "form": ["10-Q", "8-K", "8-K"],
        "items": ["", "2.02,9.01", "1.01"],
    }
    document = {"cik": "1", "name": "Example", "filings": {"recent": table, "files": []}}
    payload = RawPayload(
        "https://data.sec.gov/submissions/CIK0000000001.json",
        json.dumps(document).encode(),
        "2026-03-25T00:00:00Z",
        "application/json",
    )
    connector = master.EdgarFilingsConnector(user_agent="Example admin@example.com")
    found = list(connector.normalize(payload))
    assert [o.field for o in found].count("edgar.filing") == 1
    return connector.connector_id, found


def _stored(observation, source):
    return {
        "entity": observation.entity,
        "field": observation.field,
        "event_time": observation.event_time,
        "dimension": observation.dimension,
        "value": observation.value,
        "retracted": False,
        "known_at": observation.source_known_at,
        "recorded_at": "2026-12-01T00:00:00Z",
        "release": 1,
        "source": source,
        "payload_sha256": "0" * 64,
        "attributes": dict(observation.attributes),
    }


def test_filing_rows_of_the_security_master_are_refused():
    source, observations = _master_observations()
    stored = [_stored(o, source) for o in observations]
    filings = [row for row in stored if row["field"] == "edgar.filing"]
    spans = [row for row in stored if row["field"] == "edgar.filing_span"]
    assert len(filings) == len(spans) == 1
    inputs = {
        "stored": stored,
        "stored filings": filings,
        "row objects": [DatedRowView(DatedRow.from_json(row)) for row in filings],
        "a span beside other filings": [*BASE, *spans],
        "one filing beside others": [*BASE, *filings],
        "observations": observations,
        "filing observations": [o for o in observations if o.field == "edgar.filing"],
    }
    for name, rows in inputs.items():
        with pytest.raises(EventsRefused) as refused:
            build_event_features(rows, AS_OF, spec=SPEC)
        assert refused.value.code == "source_not_supported", name


def test_filing_rows_that_name_no_source_are_accepted():
    bare = [{k: v for k, v in row.items() if k != "source"} for row in BASE]
    expected = build_event_features(BASE, AS_OF).to_bytes()
    assert build_event_features(bare, AS_OF).to_bytes() == expected


@pytest.mark.parametrize(
    "change",
    [
        {"release": "1"},
        {"release": True},
        {"release": -1},
        {"release": 1.0},
        {"retracted": "no"},
        *(
            {"value": value}
            for value in (
                None,
                "x",
                "[]",
                "3",
                '{"expected": 1}',
                '{"expected": Infinity, "read": 0}',
                '{"expected": 1, "read": Infinity}',
                '{"expected": NaN, "read": 0}',
                '{"expected": -1, "read": 0}',
                '{"expected": 1, "read": -1}',
                '{"expected": true, "read": 1}',
                '{"expected": 1, "read": true}',
                '{"expected": "1", "read": 1}',
                '{"expected": 1.5, "read": 1}',
                '{"expected": null, "read": 1}',
                "[" * 200_000,
            )
        ),
    ],
)
def test_an_unreadable_pages_row_is_refused(change):
    # Beside a good row of the same time: the two are compared, so a bad release would show.
    good = _pages(1, 1, "2026-03-25T00:00:00Z")
    with pytest.raises(EventsRefused) as refused:
        build_event_features([*BASE, good, {**good, **change}], AS_OF)
    assert refused.value.code == "row_malformed"


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"known_at": "2026-03-10"}, "time_malformed"),
        ({"known_at": None}, "time_malformed"),
        ({"event_time": "2026-02-30T00:00:00Z"}, "time_malformed"),
        ({"value": None}, "row_malformed"),
        ({"dimension": ""}, "row_malformed"),
        ({"entity": None}, "row_malformed"),
        ({"release": "1"}, "row_malformed"),
        ({"retracted": "no"}, "row_malformed"),
        ({"attributes": "x"}, "row_malformed"),
        ({"attributes": {"items": 2.02}}, "row_malformed"),
    ],
)
def test_an_unreadable_filing_row_is_refused(change, code):
    with pytest.raises(EventsRefused) as refused:
        build_event_features([{**BASE[0], **change}], AS_OF)
    assert refused.value.code == code


@pytest.mark.parametrize("rows", [None, 5, "rows", b"rows", BASE[0]])
def test_rows_that_are_no_list_are_refused(rows):
    with pytest.raises(EventsRefused, match="row_malformed"):
        build_event_features(rows, AS_OF)


def test_a_time_that_utc_cannot_hold_is_refused():
    early = datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=5)))
    with pytest.raises(EventsRefused, match="time_malformed"):
        build_event_features(BASE, early)


def test_as_of_may_be_no_earlier_than_the_longest_window_allows():
    rows = [_row(1, "10-K", "0001-01-01")]
    spec = FeatureSpec(windows=(30,), forms=("10-K",), items=())
    assert _one(rows, "0001-01-31", spec=spec)["features"]["form.10-K.count_30d"] == 1
    with pytest.raises(EventsRefused, match="parameter_invalid"):
        _one(rows, "0001-01-30", spec=spec)


@pytest.mark.parametrize("target", [{"accession": 5}, {"accession": "x", "filed": None}])
def test_a_link_target_must_be_text(target):
    with pytest.raises(EventsRefused, match="link_malformed"):
        EventLink(A, "news", "n", AS_OF, **target)


def test_bad_parameters_are_refused():
    for bad in (
        lambda: FeatureSpec(windows=(0,)),
        lambda: FeatureSpec(windows=(True,)),
        lambda: FeatureSpec(forms=("10-KSB",)),
        lambda: FeatureSpec(items="2.02"),
        lambda: FeatureSpec(windows=5),
        lambda: FeatureSpec(windows=None),
        lambda: FeatureSpec(forms=5),
        lambda: FeatureSpec(items=([],)),
        lambda: Coverage(forms="8-K"),
        lambda: Coverage(forms=5),
        lambda: Coverage(forms=("8-K", "")),
        lambda: Coverage(forms=(8,)),
        lambda: build_event_features(BASE, date(2026, 3, 31)),
        lambda: build_event_features(BASE, None),
        lambda: build_event_features(BASE, AS_OF, entities=5),
        lambda: build_event_features(BASE, []),
        lambda: build_event_features(BASE, AS_OF, entities=A),
        lambda: build_event_features(BASE, AS_OF, strict_pages=1),
        lambda: build_event_features(BASE, AS_OF, strict_releases="yes"),
        lambda: build_event_features(BASE, AS_OF, links=5),
        lambda: build_event_features(BASE, AS_OF, links={}),
        lambda: build_event_features(BASE, AS_OF, links=[{"entity": A}]),
        lambda: build_event_features(BASE, AS_OF, spec={}),
        lambda: build_event_features(BASE, AS_OF, spec={"windows": (30,)}),
        lambda: build_event_features(BASE, "0001-01-01T00:00:00Z"),
        lambda: build_event_features([], "0001-01-01"),
        lambda: FeatureSpec(windows={30: "days"}),
        lambda: FeatureSpec(windows=b"\x07"),
        lambda: form_kind(None),
        lambda: parse_items(5),
        lambda: parse_items(["2.02"]),
    ):
        with pytest.raises(EventsRefused, match="parameter_invalid"):
            bad()


@pytest.mark.parametrize(
    ("call", "code"),
    [
        (lambda: build_event_features(BASE, "yesterday"), "time_malformed"),
        (lambda: build_event_features(BASE, datetime(2026, 3, 31)), "time_naive"),
        (lambda: Coverage(through=5), "time_malformed"),
        (lambda: Coverage(start=5), "day_malformed"),
        (lambda: build_event_features(BASE, AS_OF, entities=[1]), "row_malformed"),
        (lambda: EventLink("", "news", "n", AS_OF, accession="x"), "row_malformed"),
        (lambda: EventLink(A, "news", "n", AS_OF), "link_malformed"),
        (lambda: EventLink(A, "", "n", AS_OF, accession="x"), "link_malformed"),
        (lambda: EventLink(A, "news", "", AS_OF, accession="x"), "link_malformed"),
        (lambda: EventLink(A, "news", "n", AS_OF, accession=" "), "link_malformed"),
    ],
)
def test_a_refusal_names_the_problem_as_the_readme_lists_it(call, code):
    with pytest.raises(EventsRefused) as refused:
        call()
    assert refused.value.code == code
    readme = (SRC.parent / "README.md").read_text(encoding="utf-8")
    assert f"`{code}`" in readme


# -- packaging -----------------------------------------------------------------------------


def test_the_package_imports_only_harmless_standard_library_modules():
    allowed = {
        *("__future__", "collections", "dataclasses", "datetime"),
        *("hashlib", "json", "re", "types", "typing"),
    }
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and not node.level:
                names = [node.module]
            else:
                continue
            assert {name.split(".")[0] for name in names} <= allowed, path.name
