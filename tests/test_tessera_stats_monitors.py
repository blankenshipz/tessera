"""E-process stop monitor, always-valid bands and CUSUM rollback."""

from __future__ import annotations

import random

import pytest

from tessera_stats.bands import always_valid_mean_band, band_at, normal_mixture_halfwidth
from tessera_stats.cusum import (
    CusumDetector,
    calibrate_cusum_threshold,
    season_max_statistic,
)
from tessera_stats.eprocess import StopMonitor, evaluate_stop_monitor


def test_stop_monitor_starts_at_one_and_never_promotes() -> None:
    monitor = StopMonitor(clip_scale=1.0, alpha=0.05)
    state = monitor.state()
    assert state.evidence == pytest.approx(1.0)
    assert state.threshold == pytest.approx(20.0)
    assert state.decision == "continue"
    assert state.stopped is False
    assert not hasattr(state, "promote")
    # A sequence of zeros does not change the evidence (Y = 0).
    later = monitor.update_many([0.0] * 25)
    assert later.evidence == pytest.approx(1.0)
    assert later.n_obs == 25
    assert later.decision == "continue"


def test_stop_monitor_stops_on_a_sustained_positive_mean() -> None:
    # Clipped at 4σ with σ = 1, a constant +1 observation is Y = 0.25 and
    # grows the mixture until it crosses 1/α.
    state = evaluate_stop_monitor([1.0] * 200, clip_scale=1.0, alpha=0.05)
    assert state.stopped
    assert state.decision == "stop"
    assert state.evidence >= 20.0
    assert state.n_obs <= 200


def test_stop_monitor_is_a_martingale_under_a_symmetric_null() -> None:
    # Under a symmetric mean-zero law the wealth process is a martingale,
    # so the average terminal evidence over many short paths stays near 1
    # (Ville / testing-by-betting).
    rng = random.Random(0)
    terminals: list[float] = []
    stops = 0
    for _ in range(400):
        series = [rng.choice((-1.0, 1.0)) for _ in range(40)]
        state = evaluate_stop_monitor(series, clip_scale=1.0, alpha=0.05)
        terminals.append(state.evidence)
        stops += int(state.stopped)
    assert sum(terminals) / len(terminals) == pytest.approx(1.0, abs=0.15)
    # Ville's inequality is an upper bound; a short symmetric walk should
    # almost never hit 20.
    assert stops / 400 <= 0.05


def test_always_valid_band_contains_the_mean_and_widens_in_alpha() -> None:
    series = [0.2, -0.1, 0.0, 0.3, -0.05, 0.1]
    tight = always_valid_mean_band(series, scale=1.0, alpha=0.05)
    wide = always_valid_mean_band(series, scale=1.0, alpha=0.20)
    assert len(tight) == 6
    latest = tight[-1]
    assert latest.lower < latest.mean < latest.upper
    assert latest.n == 6
    assert wide[-1].halfwidth < latest.halfwidth
    # The half-width is exactly the Robbins / Howard et al. formula.
    assert latest.halfwidth == pytest.approx(
        normal_mixture_halfwidth(6, alpha=0.05, scale=1.0, rho=1.0)
    )
    assert band_at(series, scale=1.0).mean == pytest.approx(latest.mean)


def test_always_valid_band_has_no_decision() -> None:
    point = band_at([0.0, 0.1, -0.1], scale=1.0)
    assert not hasattr(point, "decision")
    assert not hasattr(point, "stopped")
    assert not hasattr(point, "promote")


def test_cusum_alarms_on_a_downward_shift() -> None:
    detector = CusumDetector(threshold=3.0, scale=1.0, allowance=0.5, side="lower")
    state = detector.update_many([0.0] * 10)
    assert state.alarmed is False
    state = detector.update_many([-1.0] * 20)
    assert state.alarmed is True
    assert state.lower >= 3.0


def test_calibrated_threshold_meets_the_target_false_alarm_rate() -> None:
    rng = random.Random(1)
    # 200 null seasons of iid noise, length 40.
    seasons = [[rng.gauss(0.0, 1.0) for _ in range(40)] for _ in range(200)]
    calibration = calibrate_cusum_threshold(
        seasons, target_far=0.05, allowance=0.5, scale=1.0, side="lower"
    )
    assert calibration.empirical_far <= 0.05 + 1e-12
    assert calibration.n_seasons == 200
    assert calibration.threshold > 0.0
    # Replaying the same seasons at the calibrated threshold should not
    # exceed the target FAR.
    alarms = 0
    for season in seasons:
        if season_max_statistic(season, scale=1.0, allowance=0.5, side="lower") >= (
            calibration.threshold
        ):
            alarms += 1
    assert alarms / 200 == pytest.approx(calibration.empirical_far)
