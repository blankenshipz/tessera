"""Proper scores, Diebold–Mariano, PIT and calibration diagnostics."""

from __future__ import annotations

import math
import random

import pytest

from tessera_stats._normal import norm_cdf, norm_ppf
from tessera_stats.calibration import interval_coverage, quantile_coverage, reliability_diagram
from tessera_stats.diebold_mariano import diebold_mariano
from tessera_stats.pit import (
    pit_from_ensemble,
    pit_gaussian,
    pit_histogram,
    tail_surprise,
)
from tessera_stats.scoring import (
    ScorecardReferences,
    crps_ensemble,
    crps_from_quantiles,
    crps_gaussian,
    energy_score,
    mean_qlike,
    qlike,
    twcrps_ensemble,
    weighted_interval_score,
)


def test_gaussian_crps_at_the_mean_has_a_closed_form() -> None:
    # Gneiting, Raftery, Westveld and Goldman (2005): for N(0, 1) and y = 0,
    # CRPS = √(2/π) - 1/√π.
    expected = math.sqrt(2.0 / math.pi) - 1.0 / math.sqrt(math.pi)
    assert crps_gaussian(0.0, 0.0, 1.0) == pytest.approx(expected)
    # Location-scale: CRPS(μ, σ) at y = μ is σ times the standard value.
    assert crps_gaussian(4.0, 4.0, 2.0) == pytest.approx(2.0 * expected)


def test_crps_is_proper_for_a_gaussian() -> None:
    # The true N(0, 1) forecast should beat a shifted or mis-scaled one at y=0.
    truth = crps_gaussian(0.0, 0.0, 1.0)
    assert truth < crps_gaussian(0.0, 1.0, 1.0)
    assert truth < crps_gaussian(0.0, 0.0, 2.0)


def test_ensemble_crps_identities() -> None:
    assert crps_ensemble(3.0, [1.0]) == pytest.approx(2.0)
    # Two-point ensemble {0, 2} at y = 1: mean abs = 1, pairwise term = 0.5,
    # CRPS = 1 - 0.5 = 0.5.
    assert crps_ensemble(1.0, [0.0, 2.0]) == pytest.approx(0.5)
    # Symmetric around y.
    assert crps_ensemble(0.0, [-1.0, 1.0]) == pytest.approx(0.5)


def test_one_dimensional_energy_score_equals_crps() -> None:
    samples = [-1.2, 0.0, 0.4, 1.1, 2.0]
    y = 0.3
    energy = energy_score([y], [[x] for x in samples])
    assert energy == pytest.approx(crps_ensemble(y, samples), abs=1e-12)


def test_unit_weight_twcrps_equals_crps() -> None:
    samples = [0.0, 0.5, 1.5, -0.5]
    y = 0.25
    assert twcrps_ensemble(y, samples, weight="unit") == pytest.approx(crps_ensemble(y, samples))


def test_threshold_weighted_crps_ignores_the_unweighted_region() -> None:
    # Weight 1{x >= 10}: everything in this sample is below 10, so v is 0
    # and the score is 0.
    assert twcrps_ensemble(0.0, [-1.0, 0.0, 2.0], weight="above", threshold=10.0) == (
        pytest.approx(0.0)
    )
    # Weight 1{x >= 0} on {0, 2} at y = 1 should equal the CRPS of {0, 2} at 1
    # after mapping with v(x) = max(x, 0), which leaves the points unchanged.
    assert twcrps_ensemble(1.0, [0.0, 2.0], weight="above", threshold=0.0) == (
        pytest.approx(crps_ensemble(1.0, [0.0, 2.0]))
    )


def test_qlike_is_minimized_when_the_forecast_matches_the_realization() -> None:
    realized = 0.04
    at_truth = qlike(realized, realized)
    assert at_truth == pytest.approx(math.log(realized) + 1.0)
    assert at_truth < qlike(realized, 0.01)
    assert at_truth < qlike(realized, 0.16)
    series = mean_qlike([0.04, 0.09], [0.04, 0.09])
    assert series == pytest.approx(0.5 * (qlike(0.04, 0.04) + qlike(0.09, 0.09)))
    with pytest.raises(ValueError):
        qlike(0.04, 0.0)


def test_weighted_interval_score_and_quantile_crps_near_gaussian() -> None:
    # A dense, symmetric quantile grid for N(0, 1) at y = 0 should approach
    # the closed-form Gaussian CRPS.
    levels = [i / 40 for i in range(1, 40)]
    quantiles = [norm_ppf(t) for t in levels]
    approx = crps_from_quantiles(0.0, levels, quantiles)
    assert approx == pytest.approx(crps_gaussian(0.0, 0.0, 1.0), rel=0.05)

    # 50%, 80% and 90% central intervals plus the median, Bracher et al. 2021.
    intervals = [
        (0.5, norm_ppf(0.25), norm_ppf(0.75)),
        (0.2, norm_ppf(0.10), norm_ppf(0.90)),
        (0.1, norm_ppf(0.05), norm_ppf(0.95)),
    ]
    wis = weighted_interval_score(0.0, median=0.0, intervals=intervals)
    assert wis > 0.0
    # WIS is a coarser CRPS and should stay in the same ballpark.
    assert wis == pytest.approx(crps_gaussian(0.0, 0.0, 1.0), rel=0.5)


def test_scorecard_references_report_skill() -> None:
    refs = ScorecardReferences(no_skill=2.0, baseline=1.0, candidate=0.5)
    assert refs.skill_vs_no_skill == pytest.approx(0.75)
    assert refs.skill_vs_baseline == pytest.approx(0.5)


def test_diebold_mariano_detects_a_clear_loss_gap() -> None:
    rng = random.Random(2)
    loss_a = [0.1 + rng.gauss(0.0, 0.02) for _ in range(80)]
    loss_b = [0.3 + rng.gauss(0.0, 0.02) for _ in range(80)]
    result = diebold_mariano(loss_a, loss_b, alternative="less")
    assert result.mean_differential < 0.0
    assert result.p_value < 1e-10
    assert result.hln_correction is True
    # The two-sided test agrees on the sign and also rejects.
    two = diebold_mariano(loss_a, loss_b, alternative="two-sided")
    assert two.p_value < 1e-10
    identical = [a + 0.0 for a in loss_a]
    with pytest.raises(ValueError, match="zero long-run variance"):
        diebold_mariano(loss_a, identical)


def test_diebold_mariano_hln_shrinks_the_statistic() -> None:
    rng = random.Random(3)
    a = [rng.random() for _ in range(20)]
    b = [rng.random() + 0.2 for _ in range(20)]
    raw = diebold_mariano(a, b, horizon=1, hln_correction=False)
    hln = diebold_mariano(a, b, horizon=1, hln_correction=True)
    # HLN multiplies by sqrt((n-1)/n) < 1 at horizon 1.
    assert abs(hln.statistic) < abs(raw.statistic)


def test_pit_gaussian_known_values() -> None:
    assert pit_gaussian(0.0, 0.0, 1.0) == pytest.approx(0.5)
    assert pit_gaussian(1.0, 0.0, 1.0) == pytest.approx(norm_cdf(1.0))
    assert pit_from_ensemble(2.0, [0.0, 1.0, 2.0, 3.0]) == pytest.approx(0.75)


def test_pit_histogram_is_flat_for_a_true_forecast_and_u_shaped_when_too_narrow() -> None:
    rng = random.Random(4)
    true_pits = [pit_gaussian(rng.gauss(0.0, 1.0), 0.0, 1.0) for _ in range(2000)]
    flat = pit_histogram(true_pits, bins=10)
    assert flat.shape == "flat"
    assert flat.n == 2000
    assert sum(flat.counts) == 2000
    # Forecasts that are much too narrow put mass in the tails.
    narrow_pits = [pit_gaussian(rng.gauss(0.0, 1.0), 0.0, 0.3) for _ in range(2000)]
    assert pit_histogram(narrow_pits, bins=10).shape == "u_shape"
    # Forecasts that are much too wide pile up in the middle.
    wide_pits = [pit_gaussian(rng.gauss(0.0, 1.0), 0.0, 3.0) for _ in range(2000)]
    assert pit_histogram(wide_pits, bins=10).shape == "hump"


def test_tail_surprise_is_zero_at_one_half_and_large_in_the_tails() -> None:
    assert tail_surprise(0.5) == pytest.approx(0.0)
    assert tail_surprise(0.01) == pytest.approx(tail_surprise(0.99))
    assert tail_surprise(0.01) > tail_surprise(0.2)


def test_reliability_diagram_is_perfect_when_predictions_match_outcomes() -> None:
    predicted = [0.1, 0.1, 0.7, 0.7, 0.7, 0.9]
    realized = list(predicted)
    diagram = reliability_diagram(predicted, realized, bins=5, range_hint=(0.0, 1.0))
    assert diagram.ece == pytest.approx(0.0)
    assert all(row.gap == pytest.approx(0.0) for row in diagram.bins)


def test_interval_and_quantile_coverage() -> None:
    lower = [-1.0] * 100
    upper = [1.0] * 100
    # Standard normal: P(|Z| <= 1) ≈ 0.6827.
    rng = random.Random(5)
    outcomes = [rng.gauss(0.0, 1.0) for _ in range(100)]
    coverage = interval_coverage(lower, upper, outcomes, nominal=0.6827)
    assert 0.4 < coverage.coverage < 0.9
    assert coverage.mean_width == pytest.approx(2.0)
    assert coverage.covered + coverage.below + coverage.above == 100

    levels = (0.25, 0.5, 0.75)
    # Constant quantile forecasts at the true standard-normal quantiles.
    q25, q50, q75 = norm_ppf(0.25), 0.0, norm_ppf(0.75)
    rows = [[q25, q50, q75] for _ in outcomes]
    qc = quantile_coverage(levels, rows, outcomes)
    assert qc.n == 100
    for empirical, level in zip(qc.empirical, qc.levels, strict=True):
        assert abs(empirical - level) < 0.2
