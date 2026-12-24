"""Trading panel: manifest corrections change returns, labels and tokens exactly as the
corporate-action audit applies them, and never before they were known."""

from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _name in ("tessera-trading-panel", "tessera-trading-historicaldata"):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

import test_trading_panel_token_invariance as hand  # noqa: E402
from tessera_trading_historicaldata import integrity  # noqa: E402
from tessera_trading_panel import (  # noqa: E402
    PanelRefused,
    PitRow,
    build_labels,
    check_invariance,
    freeze_label,
    freeze_labels,
    label_correction,
    session_return,
)
from tessera_trading_panel.returns_view import Events, events_on  # noqa: E402
from test_trading_panel_universe_labels import (  # noqa: E402
    CLOSES,
    DAYS,
    NAMES,
    OPENS,
    RULES,
    STAMPS,
    TICK,
    T,
    _code,
    _label,
    _panel,
    _row,
    _rows,
)

EXIT = T + 2
SNAPSHOT = STAMPS[EXIT].decision_time
LATER = SNAPSHOT + timedelta(days=10)
POLICIES = ("strict_settled", "provisional_events", "provisional_all")


def _symbols(names=NAMES, day=DAYS[0], known=STAMPS[0].decision_time) -> list[PitRow]:
    return [PitRow(n, "lifecycle.symbol", f"{day}T00:00:00Z", known, n) for n in names]


def _correct(day, known, symbol="AAA", release=1, **cells) -> list[PitRow]:
    """One manifest entry: the connector writes all three cells, blank ones included."""
    return [
        PitRow(
            f"historicaldata.net:xs:{symbol}",
            f"correction.{field}",
            f"{day}T00:00:00Z",
            known,
            cells.get(field, ""),
            release=release,
        )
        for field in ("dividend", "dividend_type", "split")
    ]


def _cells(index, known, settled=None, entity="AAA", **cells) -> list[PitRow]:
    """Stored event cells: the provisional row, and the settled one known at ``settled``."""
    rows = []
    for field, value in cells.items():
        rows.append(_row(entity, f"{field}.provisional", index, value, known))
        rows.append(_row(entity, field, index, value, settled or known))
    return rows


def _missed_split(*extra) -> list[PitRow]:
    """AAA splits 1:2 on the labels' exit session. The vendor adjusted for it but left its split
    cell empty. ``extra`` rows are added."""
    opens, closes = ({n: list(v) for n, v in side.items()} for side in (OPENS, CLOSES))
    for series in (opens["AAA"], closes["AAA"]):
        series[EXIT:] = [value / 2 for value in series[EXIT:]]
    rows = _rows(opens, closes) + _symbols()
    for name in NAMES:
        for index in range(EXIT + 1):
            divisor = 2 if name == "AAA" and index < EXIT else 1
            rows.append(_row(name, "adj_close", index, closes[name][index] / divisor, SNAPSHOT))
    return [*rows, *extra]


def _audit(panel, at=SNAPSHOT):
    seen = panel.view(DAYS[EXIT], at).rows.values()
    return integrity.audit_corporate_actions(integrity.price_days(seen))


# -- an added split: the audit and the label agree -------------------------------------------


def test_a_split_added_by_a_correction_is_in_the_label_the_audit_clears():
    raw = _panel(_missed_split())
    assert [(f.day, f.code) for f in _audit(raw).findings] == [(DAYS[EXIT], "ca_unexplained")]
    assert _label(raw).total_return < -0.45

    panel = _panel(_missed_split(*_correct(DAYS[EXIT], SNAPSHOT, split="1:2")))
    report = _audit(panel)
    assert not report.findings and report.is_clean("AAA", DAYS[EXIT])
    labels = build_labels(panel, DAYS[T], **RULES).labels
    unsplit = build_labels(_panel(), DAYS[T], **RULES).labels
    assert [label.entity for label in labels] == list(NAMES)
    for label, expected in zip(labels, unsplit, strict=True):
        assert label.total_return == pytest.approx(expected.total_return, rel=1e-9)
        assert label.benchmark_return == pytest.approx(expected.benchmark_return, rel=1e-9)
        assert label.value == pytest.approx(expected.value, rel=1e-9)
    frozen, refused = freeze_labels(labels, SNAPSHOT, report)
    assert len(frozen) == 3 and not refused


@pytest.mark.parametrize(
    "late_rows",
    [
        _correct(DAYS[EXIT], LATER, split="1:2"),
        [_row("AAA", "split", EXIT, "1:2", LATER)],
    ],
    ids=["correction", "split_row"],
)
def test_a_later_audit_does_not_clear_a_label_built_before_the_split_arrived(late_rows):
    panel = _panel(_missed_split(*late_rows))
    labels = build_labels(panel, DAYS[T], **RULES).labels
    label = labels[0]
    assert label.entity == "AAA" and label.snapshot_at == SNAPSHOT
    assert label.total_return == pytest.approx(-0.5177, abs=5e-5)  # the split is missing

    # Ten days later the split is known and the audit is clean, but not of this label's rows.
    late = _audit(panel, LATER)
    assert not late.findings and late.is_clean("AAA", DAYS[EXIT])
    assert _code(freeze_label, label, LATER, late) == "audit_after_snapshot"
    frozen, refused = freeze_labels(labels, LATER, late)
    assert not frozen and [e.code for e in refused] == ["audit_after_snapshot"] * 3

    # The audit of the label's own rows finds the missing split, however late it is used.
    own = _audit(panel)
    assert [(f.day, f.code) for f in own.findings] == [(DAYS[EXIT], "ca_unexplained")]
    assert _code(freeze_label, label, LATER, own) == "label_provisional_not_clean"


def test_a_settled_label_carries_the_corrected_split_without_an_audit():
    label = _label(_panel(_missed_split(*_correct(DAYS[EXIT], SNAPSHOT, split="1:2"))))
    frozen = freeze_label(label, SNAPSHOT + timedelta(days=100))
    assert frozen.status == "settled"
    assert frozen.label.total_return == pytest.approx(OPENS["AAA"][EXIT] / OPENS["AAA"][T + 1] - 1)


def test_a_settled_label_misses_a_late_split_that_the_snapshot_audit_excludes():
    # The split arrives 10 days after the snapshot; the label is frozen at 100 days.
    panel = _panel(_missed_split(*_correct(DAYS[EXIT], LATER, split="1:2")))
    label, settled_at = _label(panel), SNAPSHOT + timedelta(days=100)
    frozen = freeze_label(label, settled_at)  # settled, so no audit is asked for
    assert frozen.status == "settled"
    assert frozen.label.total_return == pytest.approx(-0.5177, abs=5e-5)  # the split is missing

    # The audit at the snapshot excludes a day the label was computed from.
    own = _audit(panel, label.snapshot_at)
    assert own.excluded == (("AAA", DAYS[EXIT]),) and DAYS[EXIT] in label.audit_sessions
    declared = integrity.row_exclusion_declaration(own, name="ca_integrity", stage_key="fold0")
    assert declared["kind"] == "row_exclusion" and declared["excluded_rows"] == 1
    assert declared["excluded_digest"] == own.excluded_digest
    # An audit after the correction is clean, so it would keep the stale label.
    late = _audit(panel, settled_at)
    assert late.is_clean("AAA", DAYS[EXIT]) and not late.excluded

    rule = {"universe_rule": RULES["universe_rule"]}
    report = label_correction(frozen, panel, settled_at, **rule)
    assert report.revised_total_return == pytest.approx(-0.0354, abs=5e-5)
    assert report.frozen_value == label.value and report.frozen_sha256 == frozen.digest


# -- changed and withdrawn cells -------------------------------------------------------------


@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize(
    ("stored", "cells", "expected"),
    [
        ({}, {"split": "1:2"}, Events(split="1:2")),
        ({}, {"dividend": "1.5", "dividend_type": "CD"}, Events(None, 1.5, "CD")),
        ({"split": "1:2"}, {"split": "1:4"}, Events(split="1:4")),
        (
            {"dividend": 1.5, "dividend_type": "CD"},
            {"dividend": "2.5", "dividend_type": "CD+SC"},
            Events(None, 2.5, "CD+SC"),
        ),
        ({"split": "1:2"}, {}, Events()),
        ({"dividend": 1.5, "dividend_type": "CD"}, {}, Events()),
        (
            {"split": "1:2", "dividend": 1.5, "dividend_type": "CD"},
            {"dividend": "1.5", "dividend_type": "CD"},
            Events(None, 1.5, "CD"),
        ),
    ],
)
def test_added_changed_and_withdrawn_cells_reach_the_return(policy, stored, cells, expected):
    known = STAMPS[T].decision_time
    rows = [*_rows(), *_symbols(), *_cells(T, known, **stored)]
    corrected_at = known + timedelta(days=5)
    panel = _panel([*rows, *_correct(DAYS[T], corrected_at, **cells)], policy)
    view = panel.view(DAYS[T], corrected_at)
    assert events_on(view, "AAA", DAYS[T]) == expected
    assert events_on(view, "BBB", DAYS[T]) == Events()
    # The audit's own reading of the same rows.
    [day] = [
        d
        for d in integrity.price_days(view.rows.values())
        if (d.lifecycle, d.day) == ("AAA", DAYS[T])
    ]
    assert Events(day.split, day.dividend, day.dividend_type) == expected

    old, new = (int(part) for part in (expected.split or "1:1").split(":"))
    before, after = CLOSES["AAA"][T - 1], CLOSES["AAA"][T]
    value = (after * new / old + (expected.dividend or 0)) / before - 1
    assert session_return(view, "AAA").value == pytest.approx(value, rel=1e-12)


def test_a_withdrawn_split_leaves_the_label():
    stored = _cells(EXIT, STAMPS[EXIT].decision_time - TICK, split="1:2")
    withdrawn = _panel([*_rows(), *_symbols(), *stored, *_correct(DAYS[EXIT], SNAPSHOT)])
    assert _label(withdrawn) == _label(_panel())


# -- what was known when ---------------------------------------------------------------------


@pytest.mark.parametrize("policy", POLICIES)
def test_a_correction_applies_from_its_own_known_at_on(policy):
    known = STAMPS[T].decision_time
    first, second = known + timedelta(days=3), known + timedelta(days=6)
    rows = [
        *_rows(),
        *_symbols(),
        *_cells(T, known, split="1:2"),
        *_correct(DAYS[T], first, split="1:4"),
        *_correct(DAYS[T], second, release=2),  # and later withdrawn
    ]
    panel = _panel(rows, policy)
    for at, split in (
        (known, "1:2"),
        (first - TICK, "1:2"),
        (first, "1:4"),
        (second - TICK, "1:4"),
        (second, None),
    ):
        assert events_on(panel.view(DAYS[T], at), "AAA", DAYS[T]).split == split, at


def test_a_correction_after_the_snapshot_is_reported_beside_the_label():
    panel = _panel(_missed_split(*_correct(DAYS[EXIT], LATER, split="1:2")))
    label = _label(panel)
    assert label == _label(_panel(_missed_split()))  # nothing leaks into the snapshot
    frozen = freeze_label(label, panel.as_of)
    rule = {"universe_rule": RULES["universe_rule"]}
    assert label_correction(frozen, panel, LATER - TICK, **rule) is None
    report = label_correction(frozen, panel, LATER, **rule)
    unsplit = _label(_panel())
    assert report.revised_total_return == pytest.approx(unsplit.total_return, rel=1e-9)
    assert report.revised_benchmark_return == pytest.approx(unsplit.benchmark_return, rel=1e-9)


@pytest.mark.parametrize("policy", POLICIES)
def test_a_correction_not_later_than_the_download_does_not_apply(policy):
    # A provisional cell says "bar close" whatever file it is from; the settled row of the same
    # download has the download's time, and the audit orders by that.
    known = STAMPS[T].decision_time
    corrected_at, downloaded = known + timedelta(days=3), known + timedelta(days=6)
    rows = [*_rows(), *_symbols(), *_correct(DAYS[T], corrected_at, split="1:4")]
    panel = _panel([*rows, *_cells(T, known, downloaded, split="1:3")], policy)
    view = panel.view(DAYS[T], downloaded)
    assert events_on(view, "AAA", DAYS[T]).split == "1:3"
    days = integrity.price_days(view.rows.values())
    assert {d.split for d in days if d.day == DAYS[T]} == {"1:3", None}


def test_a_correction_alone_does_not_settle_a_day():
    known = STAMPS[T].decision_time
    rows = [*_rows(), *_symbols(), *_correct(DAYS[T], known, split="1:2")]
    panel = _panel(rows, "strict_settled")
    found = session_return(panel.view(DAYS[T]), "AAA")
    assert found.value == pytest.approx(2 * CLOSES["AAA"][T] / CLOSES["AAA"][T - 1] - 1)
    assert not found.events_settled  # a dividend of the same day could still be missing
    assert session_return(panel.view(DAYS[T], known + timedelta(days=90)), "AAA").events_settled


def test_views_and_the_sweep_apply_the_same_corrections():
    known = STAMPS[T].decision_time
    rows = [
        *_correct(DAYS[T], STAMPS[T + 1].decision_time, split="1:4"),
        *_cells(T, known, split="1:2"),
        *_symbols(),
        *_rows(),
    ]
    panel = _panel(rows)
    seen = [events_on(view, "AAA", DAYS[T]).split for view in panel.sweep(DAYS[T:])]
    assert seen == [events_on(panel.view(day), "AAA", DAYS[T]).split for day in DAYS[T:]]
    assert seen[:2] == ["1:2", "1:4"]


# -- halts and unsafe corrections ------------------------------------------------------------


def test_corrections_inside_a_halt():
    known = STAMPS[T].decision_time
    gone = DAYS[T - 2 : T]
    halted = [r for r in _rows() if not (r.entity == "AAA" and r.event_time[:10] in gone)]
    rows = [*halted, *_symbols()]
    split = _panel([*rows, *_correct(DAYS[T - 1], known, split="1:2")]).view(DAYS[T])
    expected = 2 * CLOSES["AAA"][T] / CLOSES["AAA"][T - 3] - 1
    assert session_return(split, "AAA").value == pytest.approx(expected)

    paid = _cells(T - 1, known - TICK, dividend=1.0, dividend_type="CD")
    assert _code(session_return, _panel([*rows, *paid]).view(DAYS[T]), "AAA") == (
        "dividend_inside_halt"
    )
    withdrawn = _panel([*rows, *paid, *_correct(DAYS[T - 1], known)]).view(DAYS[T])
    assert session_return(withdrawn, "AAA").value == pytest.approx((expected + 1) / 2 - 1)


@pytest.mark.parametrize("problem", ["unmapped", "ambiguous", "malformed"])
def test_a_correction_that_cannot_be_applied_is_refused_not_guessed(problem):
    symbols = _symbols([n for n in NAMES if n != "AAA"])
    if problem == "ambiguous":  # BBB's rows say it is AAA too
        symbols = [
            PitRow(n, "lifecycle.symbol", f"{DAYS[0]}T00:00:00Z", STAMPS[0].decision_time, s)
            for n, s in (("AAA", "AAA"), ("BBB", "AAA"), ("CCC", "CCC"))
        ]
    elif problem == "malformed":
        symbols = _symbols()
    split = "1:0" if problem == "malformed" else "1:2"
    panel = _panel([*_rows(), *symbols, *_correct(DAYS[EXIT], SNAPSHOT, split=split)])
    view = panel.view(DAYS[EXIT])
    assert _code(events_on, view, "AAA", DAYS[EXIT]) == f"correction_{problem}"
    [day] = [
        d
        for d in integrity.price_days(view.rows.values())
        if (d.lifecycle, d.day) == ("AAA", DAYS[EXIT])
    ]
    assert day.event_problem == f"correction_{problem}"
    # The name gets no label and is in nobody's benchmark.
    found = build_labels(panel, DAYS[T], **RULES)
    refused = {e.entity: e.code for e in found.exclusions}
    assert refused["AAA"] == f"correction_{problem}"
    for label in found.labels:
        assert all("AAA" not in item.entities for item in label.benchmark_reads)


def test_a_correction_for_another_symbol_or_outside_the_span_is_ignored():
    rows = [*_rows(last={"AAA": T}), *_symbols()]
    for extra in (
        _correct(DAYS[T], SNAPSHOT, symbol="ZZZ", split="1:2"),
        _correct(DAYS[T + 1], SNAPSHOT, split="1:2"),
    ):
        view = _panel([*rows, *extra]).view(DAYS[EXIT])
        for name in NAMES:
            assert all(events_on(view, name, day) == Events() for day in DAYS[T : EXIT + 1])


# -- tokens ----------------------------------------------------------------------------------


def _hand(day, known, **cells):
    symbols = _symbols(("AAA", "BBB", "CCC", "DDD"), hand.DAYS[0], hand.KNOWN[0])
    return hand._hand_panel(*symbols, *_correct(hand.DAYS[day], known, "BBB", **cells))


def test_tokens_use_the_corrected_events():
    known = hand.KNOWN[4]
    plain = hand._tokens(hand._hand_panel())
    # BBB closes at 50 and trades 100 shares on every session.
    today = hand._tokens(_hand(4, known, split="1:2"))
    assert today["BBB"]["total_return"] == pytest.approx(1.0)
    assert today["BBB"]["volume_ratio"] == pytest.approx(0.5)  # each earlier volume is doubled
    assert today["BBB"]["rank_total_return"] > today["CCC"]["rank_total_return"]
    earlier = hand._tokens(_hand(3, known, split="1:2"))
    assert earlier["BBB"]["total_return"] == 0
    assert earlier["BBB"]["volume_ratio"] == pytest.approx(100 / (500 / 3))
    for name in ("AAA", "CCC", "DDD"):
        assert today[name].get("volume_ratio") == plain[name].get("volume_ratio")
    # One tick later it was not yet known at the decision.
    assert hand._tokens(_hand(4, known + TICK, split="1:2")) == plain


def test_a_later_correction_changes_no_earlier_token():
    before = hand._hand_panel(*_symbols(("AAA", "BBB", "CCC", "DDD"), hand.DAYS[0], hand.KNOWN[0]))
    after = _hand(3, hand.KNOWN[4], split="1:2")
    assert check_invariance(before, after, hand.DAYS[3]).passed


def test_a_token_whose_correction_is_malformed_is_refused():
    row = hand._tokens(_hand(4, hand.KNOWN[4], split="1:0"))["BBB"]
    assert row["refusals"] == dict.fromkeys(
        ("total_return", "volume_ratio"), "correction_malformed"
    )


def test_corrections_need_the_vendor_package(monkeypatch):
    view = _panel([*_rows(), *_symbols(), *_correct(DAYS[T], SNAPSHOT, split="1:2")]).view(
        DAYS[EXIT]
    )
    monkeypatch.setitem(sys.modules, "tessera_trading_historicaldata", None)
    with pytest.raises(PanelRefused) as error:
        events_on(view, "AAA", DAYS[T])
    assert error.value.code == "returns_package_absent"
