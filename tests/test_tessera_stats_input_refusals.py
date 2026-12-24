"""Malformed inputs to the planned test, Diebold-Mariano and scoring functions."""

from __future__ import annotations

import math

import pytest

from tessera_stats.calibration import quantile_coverage
from tessera_stats.diebold_mariano import diebold_mariano
from tessera_stats.scoring import (
    crps_ensemble,
    crps_from_quantiles,
    twcrps_ensemble,
    weighted_interval_score,
)
from tessera_stats.sequential import evaluate_planned_test

NAN = math.nan
INF = math.inf
SERIES = [0.3, -0.2, 0.5, 0.1, -0.4, 0.6, 0.2, -0.1, 0.4, 0.0]


# --- evaluate_planned_test ---------------------------------------------------


def test_planned_test_refuses_a_scale_it_would_ignore() -> None:
    with pytest.raises(ValueError, match="scale is only used when use_hac is false"):
        evaluate_planned_test(SERIES, look_sizes=(5, 10), scale=1.0)


def test_planned_test_refuses_hac_lags_it_would_ignore() -> None:
    with pytest.raises(ValueError, match="hac_lags is only used when use_hac is true"):
        evaluate_planned_test(SERIES, look_sizes=(5, 10), use_hac=False, scale=1.0, hac_lags=0)


@pytest.mark.parametrize("scale", [NAN, INF, 0.0, -1.0])
def test_planned_test_refuses_a_bad_scale(scale: float) -> None:
    with pytest.raises(ValueError, match="scale must be a positive finite number"):
        evaluate_planned_test(SERIES, look_sizes=(5, 10), use_hac=False, scale=scale)


@pytest.mark.parametrize("use_hac", [True, False])
def test_planned_test_refuses_a_look_of_one_without_a_scale(use_hac: bool) -> None:
    with pytest.raises(ValueError, match="look of size 1"):
        evaluate_planned_test(SERIES, look_sizes=(1, 10), use_hac=use_hac)


def test_planned_test_accepts_a_look_of_one_with_a_fixed_scale() -> None:
    result = evaluate_planned_test(SERIES, look_sizes=(1,), use_hac=False, scale=1.0)
    assert result.looks[0].n == 1
    assert result.looks[0].z == pytest.approx(0.3)


def test_planned_test_still_estimates_its_standard_error() -> None:
    # Single looks keep this fast: their bound needs no numerical integration.
    default = evaluate_planned_test(SERIES, look_sizes=(2,))
    assert default.looks[0].standard_error > 0.0
    lagged = evaluate_planned_test(SERIES, look_sizes=(10,), hac_lags=0)
    assert lagged.looks[0].standard_error > 0.0
    sample = evaluate_planned_test(SERIES, look_sizes=(2,), use_hac=False)
    # Sample standard deviation of {0.3, -0.2} over sqrt(2).
    assert sample.looks[0].standard_error == pytest.approx(0.25)


# --- diebold_mariano ---------------------------------------------------------


@pytest.mark.parametrize("hln_correction", [True, False])
@pytest.mark.parametrize("horizon", [10, 11, 50])
def test_diebold_mariano_refuses_a_horizon_as_long_as_the_sample(
    horizon: int, hln_correction: bool
) -> None:
    with pytest.raises(ValueError, match="horizon must be smaller"):
        diebold_mariano(SERIES, [0.0] * 10, horizon=horizon, hln_correction=hln_correction)


def test_diebold_mariano_accepts_a_shorter_horizon() -> None:
    result = diebold_mariano(SERIES, [0.0] * 10, horizon=3)
    assert result.horizon == 3
    assert 0.0 <= result.p_value <= 1.0
    with pytest.raises(ValueError, match="at least 1"):
        diebold_mariano(SERIES, [0.0] * 10, horizon=0)


# --- quantile forecasts ------------------------------------------------------


def test_crps_from_quantiles_refuses_crossing_quantiles() -> None:
    with pytest.raises(ValueError, match="must not cross"):
        crps_from_quantiles(0.0, [0.25, 0.5, 0.75], [-1.0, 1.0, 0.5])


@pytest.mark.parametrize("value", [NAN, INF])
def test_quantile_functions_refuse_non_finite_quantiles(value: float) -> None:
    with pytest.raises(ValueError, match="finite"):
        crps_from_quantiles(0.0, [0.25, 0.75], [-1.0, value])
    with pytest.raises(ValueError, match="finite"):
        quantile_coverage([0.25, 0.75], [[-1.0, value]], [0.0])


def test_crps_from_quantiles_accepts_ordered_and_tied_quantiles() -> None:
    assert crps_from_quantiles(0.0, [0.25, 0.5, 0.75], [-1.0, 0.0, 1.0]) > 0.0
    # A point forecast is every quantile tied, and scores the absolute error.
    assert crps_from_quantiles(2.0, [0.25, 0.5, 0.75], [0.0, 0.0, 0.0]) == pytest.approx(2.0)


def test_quantile_coverage_refuses_a_crossing_row() -> None:
    with pytest.raises(ValueError, match=r"quantiles\[1\] must not cross"):
        quantile_coverage([0.25, 0.75], [[-1.0, 1.0], [1.0, -1.0]], [0.0, 0.0])


def test_quantile_coverage_accepts_ordered_and_tied_rows() -> None:
    result = quantile_coverage([0.25, 0.75], [[-1.0, 1.0], [0.5, 0.5]], [0.0, 0.0])
    assert result.empirical == (0.5, 1.0)


# --- weighted_interval_score -------------------------------------------------


def test_weighted_interval_score_refuses_duplicate_alphas() -> None:
    with pytest.raises(ValueError, match="distinct alphas"):
        weighted_interval_score(
            0.0, median=0.0, intervals=[(0.2, -1.0, 1.0), (0.5, -0.5, 0.5), (0.2, -1.0, 1.0)]
        )


@pytest.mark.parametrize("wide", [(0.1, -0.5, 2.0), (0.1, -2.0, 0.5), (0.1, -0.5, 0.5)])
def test_weighted_interval_score_refuses_intervals_that_are_not_nested(
    wide: tuple[float, float, float],
) -> None:
    narrow = (0.5, -1.0, 1.0)
    for intervals in ([narrow, wide], [wide, narrow]):
        with pytest.raises(ValueError, match="nested"):
            weighted_interval_score(0.0, median=0.0, intervals=intervals)


def test_weighted_interval_score_accepts_nested_intervals_in_any_order() -> None:
    intervals = [(0.5, -1.0, 1.0), (0.1, -2.0, 2.0), (0.2, -1.0, 1.5)]
    # Each interval contributes alpha/2 times its width when y is inside.
    expected = (0.25 * 2.0 + 0.05 * 4.0 + 0.1 * 2.5) / 3.5
    for ordering in (intervals, intervals[::-1]):
        score = weighted_interval_score(0.0, median=0.0, intervals=ordering)
        assert score == pytest.approx(expected)


# --- twcrps_ensemble ---------------------------------------------------------


@pytest.mark.parametrize("weight", ["above", "below", "tails"])
@pytest.mark.parametrize("threshold", [NAN, INF, -INF])
def test_twcrps_refuses_a_non_finite_threshold(weight: str, threshold: float) -> None:
    with pytest.raises(ValueError, match="threshold must be finite"):
        twcrps_ensemble(0.0, [-1.0, 1.0], weight=weight, threshold=threshold)


def test_twcrps_refuses_a_negative_tails_threshold() -> None:
    with pytest.raises(ValueError, match="non-negative"):
        twcrps_ensemble(0.0, [-1.0, 1.0], weight="tails", threshold=-0.5)


def test_twcrps_accepts_valid_thresholds() -> None:
    samples = [-2.0, 0.0, 3.0]
    plain = crps_ensemble(1.0, samples)
    assert twcrps_ensemble(1.0, samples, weight="tails", threshold=0.0) == pytest.approx(plain)
    assert twcrps_ensemble(1.0, samples, weight="tails", threshold=5.0) == pytest.approx(0.0)
    # One-sided thresholds are locations, so a negative one is meaningful.
    assert twcrps_ensemble(1.0, samples, weight="above", threshold=-5.0) == pytest.approx(plain)
    assert twcrps_ensemble(1.0, samples, weight="below", threshold=-5.0) == pytest.approx(0.0)
