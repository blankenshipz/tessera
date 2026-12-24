"""The validation of the timing metrics on books of known quality (S26.4)."""

from __future__ import annotations

import dataclasses
import json
import re
import sys
from pathlib import Path

import pytest
from trading_package import trading

trading()
PACKAGES = Path(__file__).resolve().parents[1] / "packages"
for _name in ("panel", "historicaldata", "forecast", "book", "diagnostics"):
    _src = str(PACKAGES / f"tessera-trading-{_name}" / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

import tessera_trading_book as book  # noqa: E402
from tessera_trading_diagnostics import DiagnosticsRefused, Prereg, canonical_bytes  # noqa: E402
from tessera_trading_diagnostics import timing_ic as timing  # noqa: E402
from tessera_trading_diagnostics import timing_validation as tv  # noqa: E402
from tessera_trading_panel import synthesize  # noqa: E402

from tessera_control.score_terms import _plan_diagnostics  # noqa: E402

README = (PACKAGES / "tessera-trading-diagnostics" / "README.md").read_text("utf-8")
RAW = json.loads(re.search(r"```json\n(.*?)```", README, re.DOTALL).group(1))
PROXY = {"name": "stand-in", "definition": "what stands in for the planted quantity"}
OPTIONS = {"config": book.PlannerConfig(cost_bps_per_side=10), "limits": book.BookLimits()}


def _prereg(**changes):
    """Four cells with a strong planted signal."""
    small = {"panel_ic": 0.4, "half_lives": [2, 5], "phis": [0.5, 0.9], "seeds": [1]}
    return Prereg.from_mapping({**RAW, **small, "sessions": 80, "ic_leads": [0, 1], **changes})


PREREG = _prereg()
NAMES = tv.metric_names(PREREG)
# The cells that are really run. At a half-life of 2 the late book can have no exposure to regain,
# which leaves its latency undefined.
RUN = _prereg(half_lives=[5])


def _cells(prereg=PREREG, **pairs):
    """Hand-made values: every metric orders the books correctly unless ``pairs`` says not."""
    out = []
    for index, cell in enumerate(prereg.cells):
        better, worse = {}, {}
        for name in (tv.REFERENCE, *tv.metric_names(prereg)):
            right = (1.0, 2.0) if name == tv.RESPONSE_LATENCY else (2.0, 1.0)
            better[name], worse[name] = pairs[name][index] if name in pairs else right
        out.append(tv.CellValues(cell, better, worse))
    return out


def _judge(prereg=PREREG, **pairs):
    report = tv.judge(prereg, _cells(prereg, **pairs), construction={})
    return report, {row.name: row for row in report.metrics}


@pytest.fixture(scope="module")
def report():
    return tv.validate_timing(RUN, expected_digest=RUN.digest, **OPTIONS)


def test_each_order_of_the_books_is_counted_and_only_a_strict_win_is_correct():
    _, rows = _judge(stale_score_ic=[(2, 1), (1, 1), (1, 2), (None, 1)])
    assert rows["stale_score_ic"].counts == tv.RankingCounts(1, 1, 1, 1, 0.25)
    assert rows["capture_ratio"].counts == tv.RankingCounts(4, 0, 0, 0, 1.0)


def test_a_shorter_latency_ranks_a_book_higher():
    _, rows = _judge(response_latency=[(1, 2), (2, 1), (1, 1), (1, None)])
    assert rows["response_latency"].counts == tv.RankingCounts(1, 1, 1, 1, 0.25)


@pytest.mark.parametrize(("share", "status"), [(0.5, "kept"), (0.75, "kept"), (0.76, "dropped")])
def test_the_preregistered_share_alone_decides(share, status):
    three_of_four = [(2, 1), (2, 1), (2, 1), (1, 2)]
    report, rows = _judge(_prereg(keep_share_of_cells=share), capture_ratio=three_of_four)
    row = rows["capture_ratio"]
    assert (row.status, row.counts.share) == (status, 0.75)
    # The reference was right everywhere. That is reported and does not decide.
    assert (row.share_less_reference, row.only_metric, row.only_reference) == (-0.25, 0, 1)
    assert ("capture_ratio" in report.survivors) == (status == "kept")


def test_a_metric_is_compared_with_the_per_date_rank_ic_cell_by_cell():
    report, rows = _judge(
        per_date_rank_ic=[(1, 2), (1, 2), (2, 1), (2, 1)],
        stale_score_ic=[(2, 1), (1, 2), (1, 2), (2, 1)],
    )
    assert report.reference.share == 0.5
    row = rows["stale_score_ic"]
    assert (row.share_less_reference, row.only_metric, row.only_reference) == (0.0, 1, 1)
    assert tv.REFERENCE not in rows


def test_a_dropped_metric_stays_on_the_record_with_its_share():
    report, _ = _judge(stale_score_ic=[(1, 2)] * 3 + [(2, 1)])
    assert report.dropped == ("stale_score_ic",)
    assert set(report.survivors) | set(report.dropped) == set(NAMES)
    export = tv.export_survivors(report)
    assert export["dropped"] == {"stale_score_ic": 0.25}
    assert "stale_score_ic" not in export["diagnostics"]
    assert "stale_score_ic" in {row["name"] for row in report.to_mapping()["metrics"]}


def test_nothing_survives_if_nothing_ranks_the_books():
    report, _ = _judge(**{name: [(1, 1)] * 4 for name in NAMES})
    export = tv.export_survivors(report)
    assert export["diagnostics"] == [] and set(export["dropped"]) == set(NAMES)


def test_the_export_is_json_with_names_a_plan_accepts_as_labels():
    report, _ = _judge()
    export = tv.export_survivors(report)
    assert json.loads(canonical_bytes(export)) == export
    assert export["diagnostics"] == list(NAMES)
    assert export["evidence"] == "synthetic" and export["diagnostic_only"] is True
    assert export["prereg_digest"] == PREREG.digest
    assert export["validation_digest"] == report.digest
    entries = [{"label": name, "bps_per_turn": 10.0} for name in export["diagnostics"]]
    declared = _plan_diagnostics({"diagnostics": entries})
    assert [item.label for item in declared] == export["diagnostics"]


def test_scope_labels_travel_with_the_names():
    only = {"evidence": "synthetic", "scope": "synthetic_only", "proxy": None}
    scopes = tv.export_survivors(_judge()[0])["scopes"]
    assert scopes["capture_ratio"] == scopes["response_latency"] == only
    assert scopes["stale_score_ic"] is None
    declared, _ = _judge(_prereg(capture_ratio_proxy=PROXY))
    scopes = tv.export_survivors(declared)["scopes"]
    assert scopes["capture_ratio"] == {**only, "scope": "proxy_declared", "proxy": PROXY}
    assert scopes["response_latency"] == only


def test_an_incomplete_grid_or_metric_set_is_refused():
    cells = _cells()
    for bad in (cells[:-1], cells[::-1], [*cells, cells[0]], []):
        with pytest.raises(DiagnosticsRefused, match="cells_incomplete"):
            tv.judge(PREREG, bad, construction={})
    short = {name: value for name, value in cells[0].worse.items() if name != "capture_ratio"}
    bad = [dataclasses.replace(cells[0], worse=short), *cells[1:]]
    with pytest.raises(DiagnosticsRefused, match="metrics_incomplete"):
        tv.judge(PREREG, bad, construction={})


def test_the_worse_score_is_the_better_one_late_on_the_same_names():
    shift = tv.reversal(PREREG)
    panel = synthesize(PREREG.synth_spec(PREREG.cells[0], tv.ARM, (shift,)))
    better, worse = tv.paired_scores(panel)
    assert list(better) == list(worse)
    assert all(set(better[day]) == set(worse[day]) for day in better)
    place = {day: index for index, day in enumerate(panel.sessions)}
    signal = tv.signal_scores(panel)
    turned = range(shift.onset, shift.onset + shift.duration)
    for day in better:
        source = panel.sessions[place[day] - tv.LAG_SESSIONS]
        for scores, origin in ((better, day), (worse, source)):
            sign = -1 if place[origin] in turned else 1
            for name, value in scores[day].items():
                assert value == sign * signal[origin][name]


def test_a_strong_planted_signal_is_ranked_by_the_reference_and_latency(report):
    assert report.reference.share == 1.0
    rows = {row.name: row for row in report.metrics}
    assert rows["ic_lead_0"].counts == report.reference  # lead 0 is the reference itself
    assert rows["ic_lead_0"].status == rows["response_latency"].status == "kept"
    assert tuple(row.cell for row in report.cells) == RUN.cells
    assert tuple(row.name for row in report.metrics) == NAMES


def test_the_run_is_deterministic_and_records_its_construction(report):
    # Cells are independent, so one measured again and the whole grid judged again cover the run.
    first = tv.measure_cell(RUN, RUN.cells[0], **OPTIONS)
    again = tv.judge(RUN, [first, *report.cells[1:]], construction=report.construction)
    assert canonical_bytes(again.to_mapping()) == canonical_bytes(report.to_mapping())
    assert canonical_bytes(tv.export_survivors(again)) == canonical_bytes(
        tv.export_survivors(report)
    )
    built = report.to_mapping()["construction"]
    assert built["lag_sessions"] == tv.LAG_SESSIONS
    assert built["planner"]["cost_bps_per_side"] == 10


def test_the_ic_metrics_read_the_same_book_as_their_own_module(report):
    cell = RUN.cells[0]
    panel = synthesize(RUN.synth_spec(cell, tv.ARM, (tv.reversal(RUN),)))
    better, _ = tv.paired_scores(panel)
    inputs = timing.inputs_from_panel(panel, better, timing.panel_outcomes(panel), **OPTIONS)
    assert report.cells[0].better["stale_score_ic"] == timing.stale_score_ic(inputs).value


def test_no_output_carries_a_verdict_or_picks_a_horizon(report):
    for mapping in (report.to_mapping(), tv.export_survivors(report)):
        assert mapping["evidence"] == "synthetic" and mapping["diagnostic_only"] is True
        text = canonical_bytes(mapping).decode()
        assert not re.search("verdict|passed|selected|horizon|gate", text)


def test_a_run_needs_the_recorded_digest_and_a_registered_cell():
    with pytest.raises(TypeError):
        tv.validate_timing(PREREG, **OPTIONS)
    with pytest.raises(DiagnosticsRefused, match="prereg_digest_mismatch"):
        tv.validate_timing(PREREG, expected_digest="0" * 64, **OPTIONS)
    cell = dataclasses.replace(PREREG.cells[0], seed=99)
    with pytest.raises(DiagnosticsRefused, match="cell_not_registered"):
        tv.measure_cell(PREREG, cell, **OPTIONS)
