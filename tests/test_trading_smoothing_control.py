"""The turnover-matched smoothing control and the cut rules (S26.6)."""

from __future__ import annotations

import dataclasses
import inspect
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
from tessera_trading_diagnostics import persistence as ps  # noqa: E402
from tessera_trading_diagnostics import smoothing_control as sc  # noqa: E402

README = (PACKAGES / "tessera-trading-diagnostics" / "README.md").read_text("utf-8")
RAW = json.loads(re.search(r"```json\n(.*?)```", README, re.DOTALL).group(1))
SMALL = {"sessions": 80, "panel_ic": 0.4, "half_lives": [5], "phis": [0.7], "seeds": [1, 2]}
PREREG = Prereg.from_mapping({**RAW, **SMALL})
SETUP = ps.ModelSetup(train_sessions=50, ridge_penalty=0.01)
OPTIONS = {"setup": SETUP, "cost_bps_per_side": 10, "limits": book.BookLimits()}


@pytest.fixture(scope="module")
def report():
    return sc.run_smoothing_control(PREREG, expected_digest=PREREG.digest, **OPTIONS)


def _refusal(code, call, *args, **kwargs):
    with pytest.raises(DiagnosticsRefused) as caught:
        call(*args, **kwargs)
    assert caught.value.code == code


def _measures(ic=0.05, break_even=0.02, turnover=0.10):
    return ps.PersistenceMeasures(ic, 20, 0.9, turnover, turnover * 0.002, break_even)


def _grid(*arms):
    return [sc.SmoothedArm(factor, measures) for factor, measures in arms]


# -- the recursion


def test_smoothing_recursion_by_hand():
    scores = {"d1": {"A": 8.0, "B": 0.0}, "d2": {"A": 0.0, "B": 4.0}, "d3": {"A": 4.0, "B": 0.0}}
    assert sc.smooth_scores(scores, ["d1", "d2", "d3"], 0.25) == {
        "d1": {"A": 8.0, "B": 0.0},
        "d2": {"A": 6.0, "B": 1.0},
        "d3": {"A": 5.5, "B": 0.75},
    }


def test_smoothing_factor_of_one_changes_nothing():
    scores = {"d1": {"A": 0.1, "B": 0.7}, "d2": {"A": 0.3, "B": -0.2}}
    assert sc.smooth_scores(scores, ["d1", "d2"], 1.0) == scores


def test_smoothing_restarts_a_name_after_a_gap():
    scores = {"d1": {"A": 8.0, "B": 2.0}, "d2": {"B": 2.0}, "d3": {"A": 4.0, "B": 2.0}}
    found = sc.smooth_scores(scores, ["d1", "d2", "d3"], 0.5)
    assert found == scores  # A is not pulled toward its score from before the gap


def test_smoothing_never_reads_a_later_session():
    scores = {"d1": {"A": 1.0}, "d2": {"A": 2.0}, "d3": {"A": 3.0}}
    changed = {**scores, "d3": {"A": -99.0}}
    a, b = (sc.smooth_scores(s, ["d1", "d2", "d3"], 0.3) for s in (scores, changed))
    assert (a["d1"], a["d2"]) == (b["d1"], b["d2"])
    assert a["d3"] != b["d3"]


@pytest.mark.parametrize("factor", [0, -0.1, 1.1, float("nan"), True, "0.5"])
def test_smoothing_refuses_a_bad_factor(factor):
    _refusal("smoothing_factor_invalid", sc.smooth_scores, {"d1": {"A": 1.0}}, ["d1"], factor)


def test_smoothing_refuses_missing_or_unordered_sessions():
    scores = {"d1": {"A": 1.0}, "d2": {"A": 2.0}}
    _refusal("scores_incomplete", sc.smooth_scores, scores, ["d1"], 0.5)
    _refusal("scores_incomplete", sc.smooth_scores, scores, ["d2", "d1"], 0.5)


# -- the turnover match


def test_match_picks_the_closest_turnover_and_not_the_best_ic():
    grid = _grid(
        (0.2, _measures(ic=0.90, turnover=0.05)),
        (0.5, _measures(ic=0.01, turnover=0.098)),
        (1.0, _measures(ic=0.90, turnover=0.20)),
    )
    found = sc.match_turnover(0.10, grid, 0.05)
    assert (found.smoothing_factor, found.control_turnover) == (0.5, 0.098)
    assert found.within_tolerance


def test_match_flags_the_closest_when_it_is_out_of_tolerance():
    grid = _grid((0.2, _measures(turnover=0.05)), (1.0, _measures(turnover=0.12)))
    found = sc.match_turnover(0.10, grid, 0.05)
    assert (found.smoothing_factor, found.within_tolerance) == (1.0, False)
    # The tolerance is a share of the learned version's turnover.
    assert found.allowed_difference == pytest.approx(0.005)
    assert sc.match_turnover(0.10, grid, 0.25).within_tolerance


def test_match_tie_goes_to_the_larger_factor_in_any_order():
    grid = _grid((0.2, _measures(turnover=0.25)), (0.5, _measures(turnover=0.75)))
    for order in (grid, grid[::-1]):
        assert sc.match_turnover(0.5, order, 0.9).smoothing_factor == 0.5
    _refusal("smoothing_grid_empty", sc.match_turnover, 0.1, [], 0.05)


# -- the cut rules: margins are ic - break_even

PLAIN = _measures(ic=0.06, break_even=0.05, turnover=0.30)  # margin 0.01
LEARNED = _measures(ic=0.05, break_even=0.02)  # margin 0.03, loses 0.01 and gains 0.03


def test_survives_when_it_beats_the_control_and_the_loss_is_covered():
    found = sc.judge(LEARNED, PLAIN, _grid((0.5, _measures(ic=0.04))), 0.05)
    assert (found.study_result, found.reasons) == (sc.SURVIVES, ())
    assert found.learned_margin == pytest.approx(0.03)
    assert found.control_margin == pytest.approx(0.02)
    assert found.ic_lost == pytest.approx(0.01)
    assert found.break_even_gain == pytest.approx(0.03)


@pytest.mark.parametrize("control_ic", [0.05, 0.07])  # a tie is a cut
def test_cut_when_the_smoothed_control_is_not_beaten(control_ic):
    found = sc.judge(LEARNED, PLAIN, _grid((0.5, _measures(ic=control_ic))), 0.05)
    assert (found.study_result, found.reasons) == (sc.CUT, (sc.CONTROL_NOT_BEATEN,))


def test_cut_when_the_ic_lost_exceeds_the_break_even_gain():
    plain = _measures(ic=0.10, break_even=0.05, turnover=0.30)  # loses 0.05, gains 0.03
    found = sc.judge(LEARNED, plain, _grid((0.5, _measures(ic=0.04))), 0.05)
    assert (found.study_result, found.reasons) == (sc.CUT, (sc.IC_LOSS,))


def test_cut_reports_both_rules():
    plain = _measures(ic=0.10, break_even=0.05, turnover=0.30)
    found = sc.judge(LEARNED, plain, _grid((0.5, _measures(ic=0.07))), 0.05)
    assert found.reasons == (sc.CONTROL_NOT_BEATEN, sc.IC_LOSS)


def test_cut_without_a_comparison_when_no_factor_matches():
    # The unmatched arm is much worse: comparing with it would have been a win.
    found = sc.judge(LEARNED, PLAIN, _grid((0.5, _measures(ic=-0.5, turnover=0.2))), 0.05)
    assert (found.study_result, found.reasons) == (sc.CUT, (sc.NO_MATCH,))
    assert found.control_margin is None
    assert not found.match.within_tolerance


@pytest.mark.parametrize("arm", ["learned", "plain", "control"])
@pytest.mark.parametrize("field", ["ic", "break_even_ic"])
def test_cut_when_a_needed_measure_is_undefined(arm, field):
    arms = {"learned": LEARNED, "plain": PLAIN, "control": _measures(ic=0.04)}
    arms[arm] = dataclasses.replace(arms[arm], **{field: None})
    found = sc.judge(arms["learned"], arms["plain"], _grid((0.5, arms["control"])), 0.05)
    assert (found.study_result, found.reasons) == (sc.CUT, (sc.UNDEFINED,))


# -- the book


def test_book_is_the_imported_one_and_cannot_be_respecified():
    config = sc.card_book(10)
    assert config == book.PlannerConfig(cost_bps_per_side=10)
    assert config.rank_buffer == book.RankBufferConfig()
    assert config.rank_buffer.retain_top_fraction == 0.70
    assert config.band_weight == book.DEFAULT_BAND_WEIGHT == pytest.approx(0.0010)
    accepted = set(inspect.signature(sc.run_smoothing_control).parameters)
    assert accepted == {"prereg", "expected_digest", "setup", "cost_bps_per_side", "limits"}


def test_book_is_identical_for_every_arm(monkeypatch):
    seen = []
    real = sc.measure_scores

    def spy(data, setup, scores, *, config, limits):
        seen.append((config, limits))
        return real(data, setup, scores, config=config, limits=limits)

    monkeypatch.setattr(sc, "measure_scores", spy)
    one = dataclasses.replace(PREREG, seeds=(1,))
    sc.run_smoothing_control(one, expected_digest=one.digest, **OPTIONS)
    assert len(seen) == 2 + len(one.smoothing_factors)  # plain, blended and the grid
    assert all(pair == (sc.card_book(10), book.BookLimits()) for pair in seen)


# -- the study


def test_report_measures_the_whole_grid_and_judges_from_it(report):
    assert [cell.cell for cell in report.cells] == list(PREREG.cells)
    for cell in report.cells:
        assert tuple(arm.smoothing_factor for arm in cell.smoothed) == PREREG.smoothing_factors
        assert cell.smoothed[-1].measures == cell.plain  # a factor of 1 is the plain model
        assert cell.smoothed[0].measures.phi > cell.plain.phi
        assert cell.smoothed[0].measures.turnover < cell.plain.turnover
        (learned,) = cell.learned
        assert learned.objective == ps.BLENDED
        assert learned.judgement == sc.judge(
            learned.measures, cell.plain, cell.smoothed, PREREG.turnover_match_tolerance
        )


def test_report_agrees_with_the_persistence_study(report):
    other = ps.run_persistence(
        PREREG,
        expected_digest=PREREG.digest,
        setup=SETUP,
        config=sc.card_book(10),
        limits=book.BookLimits(),
    )
    for mine, theirs in zip(report.cells, other.cells, strict=True):
        assert [mine.plain, mine.learned[0].measures] == [o.measures for o in theirs.objectives]


def test_report_survives_only_if_every_cell_does(report):
    def with_results(*results):
        cells = []
        for cell, result in zip(report.cells, results, strict=True):
            item = cell.learned[0]
            judged = dataclasses.replace(item.judgement, study_result=result)
            cells.append(
                dataclasses.replace(cell, learned=(dataclasses.replace(item, judgement=judged),))
            )
        return dataclasses.replace(report, cells=tuple(cells)).study_results[ps.BLENDED]

    assert with_results(sc.SURVIVES, sc.SURVIVES) == sc.SURVIVES
    assert with_results(sc.CUT, sc.SURVIVES) == sc.CUT
    assert with_results(sc.SURVIVES, sc.CUT) == sc.CUT


def test_report_judges_the_change_penalty_only_if_it_was_named():
    named = dataclasses.replace(
        PREREG, seeds=(1,), change_penalty=ps.ChangePenalty(name="score change", strength=20.0)
    )
    found = sc.run_smoothing_control(named, expected_digest=named.digest, **OPTIONS)
    assert set(found.study_results) == {ps.BLENDED, ps.CHANGE_PENALTY}


def _keys(value):
    if isinstance(value, dict):
        return set(value).union(*map(_keys, value.values()))
    if isinstance(value, list | tuple):
        return set().union(*map(_keys, value))
    return set()


def test_report_is_synthetic_and_has_no_return_ratio(report):
    found = report.to_mapping()
    assert (found["evidence"], found["diagnostic_only"]) == ("synthetic", True)
    assert found["prereg_digest"] == PREREG.digest
    assert set(found["study_results"].values()) <= {"cut", "survives"}
    banned = ("sharpe", "sortino", "information_ratio", "return")
    assert not [key for key in _keys(found) if any(word in key.lower() for word in banned)]


def test_run_needs_the_digest_recorded_before_it():
    other = dataclasses.replace(PREREG, smoothing_factors=(0.3, 1.0))
    _refusal(
        "prereg_digest_mismatch",
        sc.run_smoothing_control,
        other,
        expected_digest=PREREG.digest,
        **OPTIONS,
    )
    with pytest.raises(TypeError):
        sc.run_smoothing_control(PREREG, **OPTIONS)


def test_determinism_the_same_inputs_give_the_same_bytes(report):
    again = sc.run_smoothing_control(PREREG, expected_digest=PREREG.digest, **OPTIONS)
    assert canonical_bytes(again.to_mapping()) == canonical_bytes(report.to_mapping())
    assert again.digest == report.digest
