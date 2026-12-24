"""CUSUM inputs that would disable the detector, and unattainable calibrations."""

from __future__ import annotations

import math

import pytest

from tessera_stats.cusum import (
    CusumDetector,
    calibrate_cusum_threshold,
    cusum_step,
    season_max_statistic,
)

NAN = math.nan
INF = math.inf

BAD_PARAMETERS = [
    ("target", NAN),
    ("target", INF),
    ("target", -INF),
    ("allowance", NAN),
    ("allowance", INF),
    ("allowance", -0.1),
    ("scale", NAN),
    ("scale", INF),
    ("scale", 0.0),
    ("scale", -1.0),
]


def _seasons(n: int) -> list[list[float]]:
    """Seasons whose lower-chart maxima are 1, 2, ..., n (scale 1, allowance 0.5)."""
    return [[0.0, -(i + 0.5), 0.0] for i in range(1, n + 1)]


@pytest.mark.parametrize(("name", "value"), BAD_PARAMETERS)
def test_every_entry_point_refuses_bad_parameters(name: str, value: float) -> None:
    parameters = {"target": 0.0, "scale": 1.0, "allowance": 0.5, name: value}
    with pytest.raises(ValueError, match=name):
        CusumDetector(threshold=3.0, **parameters)
    with pytest.raises(ValueError, match=name):
        cusum_step(0.0, -1.0, side="lower", **parameters)
    with pytest.raises(ValueError, match=name):
        season_max_statistic([0.0, -1.0], **parameters)
    with pytest.raises(ValueError, match=name):
        calibrate_cusum_threshold(_seasons(20), **parameters)


@pytest.mark.parametrize("value", [NAN, INF, -INF])
def test_step_refuses_a_non_finite_statistic_or_observation(value: float) -> None:
    with pytest.raises(ValueError, match="statistic"):
        cusum_step(value, -1.0, target=0.0, scale=1.0, allowance=0.5, side="lower")
    with pytest.raises(ValueError, match="observation"):
        cusum_step(0.0, value, target=0.0, scale=1.0, allowance=0.5, side="lower")


def test_step_refuses_an_overflowing_statistic() -> None:
    with pytest.raises(ValueError, match="overflowed"):
        cusum_step(0.0, -1e300, target=0.0, scale=1e-300, allowance=0.5, side="lower")


def test_detector_refuses_a_target_changed_to_nan_after_construction() -> None:
    detector = CusumDetector(threshold=3.0, scale=1.0)
    detector.target = NAN
    with pytest.raises(ValueError, match="target"):
        detector.update(-1.0)


def test_step_values_for_valid_inputs() -> None:
    def step(statistic: float, observation: float, side: str) -> float:
        return cusum_step(statistic, observation, target=1.0, scale=2.0, allowance=0.5, side=side)

    assert step(1.0, -3.0, "lower") == pytest.approx(2.5)
    assert step(1.0, -3.0, "upper") == 0.0
    assert step(1.0, 5.0, "upper") == pytest.approx(2.5)
    assert step(0.0, 1.0, "lower") == 0.0


def test_calibration_with_the_minimum_season_count_meets_the_target() -> None:
    calibration = calibrate_cusum_threshold(_seasons(20), target_far=0.05, scale=1.0)
    assert calibration.n_seasons == 20
    assert calibration.threshold == pytest.approx(20.0)
    assert calibration.empirical_far == pytest.approx(0.05)
    assert calibration.empirical_far <= 0.05
    detector = CusumDetector(threshold=calibration.threshold, scale=calibration.scale)
    assert detector.update_many([-30.0]).alarmed is True


def test_calibration_uses_the_smallest_threshold_that_meets_the_target() -> None:
    calibration = calibrate_cusum_threshold(_seasons(100), target_far=0.05, scale=1.0)
    assert calibration.threshold == pytest.approx(96.0)
    assert calibration.empirical_far == pytest.approx(0.05)


@pytest.mark.parametrize(
    ("n", "target_far", "minimum"),
    [
        (1, 0.05, 20),
        (10, 0.05, 20),
        (19, 0.05, 20),
        (9, 0.1, 10),
        (2, 1 / 3, 3),
        (3, 0.3, 4),
        (48, 1 / 49, 49),
        (50, 0.01, 100),
    ],
)
def test_calibration_names_the_minimum_season_count(
    n: int, target_far: float, minimum: int
) -> None:
    with pytest.raises(ValueError, match=rf"supply at least {minimum} seasons"):
        calibrate_cusum_threshold(_seasons(n), target_far=target_far, scale=1.0)
    # The count named in the error is sufficient.
    calibration = calibrate_cusum_threshold(_seasons(minimum), target_far=target_far, scale=1.0)
    assert calibration.empirical_far <= target_far


def test_calibration_refuses_ties_at_the_largest_maximum() -> None:
    seasons = [*_seasons(20), [0.0, -20.5, 0.0]]
    with pytest.raises(ValueError, match="2 of 21 null seasons tie"):
        calibrate_cusum_threshold(seasons, target_far=0.05, scale=1.0)


def test_calibration_steps_over_ties_below_the_largest_maximum() -> None:
    seasons = [*_seasons(20)[:-1], *([[0.0, -19.5, 0.0]] * 3), [0.0, -20.5, 0.0]]
    calibration = calibrate_cusum_threshold(seasons, target_far=0.05, scale=1.0)
    assert calibration.threshold == pytest.approx(20.0)
    assert calibration.empirical_far == pytest.approx(1 / 23)


def test_calibration_refuses_a_zero_threshold() -> None:
    # No season ever leaves zero, so there is no positive threshold to return.
    with pytest.raises(ValueError, match="40 of 40 null seasons tie"):
        calibrate_cusum_threshold([[0.0, 0.1]] * 40, target_far=0.05, scale=1.0)


def test_calibration_refuses_a_constant_series_without_a_scale() -> None:
    with pytest.raises(ValueError, match="scale"):
        calibrate_cusum_threshold([[1.0, 1.0]] * 40, target_far=0.05)


def test_calibration_counts_blocks_of_a_long_series() -> None:
    long_series = [x for season in _seasons(20) for x in season]
    calibration = calibrate_cusum_threshold(
        long_series, target_far=0.05, scale=1.0, season_length=3
    )
    assert calibration.n_seasons == 20
    with pytest.raises(ValueError, match="at least 20 seasons"):
        calibrate_cusum_threshold(long_series[:-3], target_far=0.05, scale=1.0, season_length=3)


@pytest.mark.parametrize("target_far", [0.0, 1.0, -0.1, NAN])
def test_calibration_refuses_a_target_rate_outside_the_unit_interval(target_far: float) -> None:
    with pytest.raises(ValueError, match="target_far"):
        calibrate_cusum_threshold(_seasons(20), target_far=target_far, scale=1.0)
