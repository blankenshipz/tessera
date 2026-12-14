"""Bailey and López de Prado PSR / DSR, plus Lo's Gaussian variance."""

from __future__ import annotations

import math

import pytest

from tessera_stats._normal import norm_cdf, norm_ppf
from tessera_stats.sharpe import (
    EULER_MASCHERONI,
    deflated_sharpe_ratio,
    expected_max_sharpe,
    moments_from_returns,
    probabilistic_sharpe_ratio,
    sharpe_variance,
)


def test_gaussian_sharpe_variance_matches_lo_2002() -> None:
    # Lo, "The Statistics of Sharpe Ratios", *Financial Analysts Journal* 58(4),
    # 2002: for iid Gaussian returns, Var(SR) = (1 + SR² / 2) / (n - 1).
    n, sr = 1250, 0.063
    var = sharpe_variance(sr, n, skewness=0.0, kurtosis=3.0)
    assert var == pytest.approx((1.0 + 0.5 * sr * sr) / (n - 1))


def test_psr_is_one_half_when_sharpe_equals_benchmark() -> None:
    result = probabilistic_sharpe_ratio(
        n=200, sharpe=0.0, skewness=0.0, kurtosis=3.0, benchmark=0.0
    )
    assert result.psr == pytest.approx(0.5)


def test_psr_formula_against_an_independent_expansion() -> None:
    # Bailey and López de Prado (2012): PSR(SR0) = Φ((SR - SR0) / √V[SR]).
    n, sr, skew, kurt, sr0 = 1250, 0.06, -0.2, 4.0, 0.0
    result = probabilistic_sharpe_ratio(n=n, sharpe=sr, skewness=skew, kurtosis=kurt, benchmark=sr0)
    var = (1.0 - skew * sr + ((kurt - 1.0) / 4.0) * sr * sr) / (n - 1)
    expected = norm_cdf((sr - sr0) / math.sqrt(var))
    assert result.psr == pytest.approx(expected, rel=1e-15)
    assert result.sharpe_se == pytest.approx(math.sqrt(var))


def test_expected_max_sharpe_is_zero_for_one_trial() -> None:
    assert expected_max_sharpe(1, 0.03) == 0.0


def test_expected_max_sharpe_matches_2014_evt_formula() -> None:
    # Bailey and López de Prado (2014):
    # SR* = σ ((1-γ) Φ⁻¹(1-1/N) + γ Φ⁻¹(1-1/(N e))).
    n_trials, se = 100, 0.02832
    z1 = norm_ppf(1.0 - 1.0 / n_trials)
    z2 = norm_ppf(1.0 - 1.0 / (n_trials * math.e))
    expected = se * ((1.0 - EULER_MASCHERONI) * z1 + EULER_MASCHERONI * z2)
    assert expected_max_sharpe(n_trials, se) == pytest.approx(expected, rel=1e-15)
    # For N=100 the two tail points are Φ⁻¹(0.99) and Φ⁻¹(1 - 1/(100 e)),
    # and SR* is a little over 2.5 standard errors.
    assert expected / se == pytest.approx(
        (1.0 - EULER_MASCHERONI) * z1 + EULER_MASCHERONI * z2, rel=1e-15
    )
    assert 2.5 < expected / se < 2.6


def test_dsr_is_psr_against_the_expected_max() -> None:
    result = deflated_sharpe_ratio(n=1250, sharpe=0.06, skewness=0.0, kurtosis=3.0, n_trials=50)
    psr = probabilistic_sharpe_ratio(
        n=1250,
        sharpe=0.06,
        skewness=0.0,
        kurtosis=3.0,
        benchmark=result.expected_max_sharpe,
    )
    assert result.dsr == pytest.approx(psr.psr)
    assert result.n_trials == 50


def test_dsr_falls_as_the_trial_count_rises() -> None:
    kwargs = {"n": 1250, "sharpe": 0.05, "skewness": 0.0, "kurtosis": 3.0}
    one = deflated_sharpe_ratio(n_trials=1, **kwargs).dsr
    many = deflated_sharpe_ratio(n_trials=200, **kwargs).dsr
    assert one == pytest.approx(probabilistic_sharpe_ratio(benchmark=0.0, **kwargs).psr)
    assert many < one


def test_moments_and_psr_from_a_return_series() -> None:
    returns = [0.01, -0.004, 0.006, 0.002, -0.001, 0.008, 0.0, 0.003]
    moments = moments_from_returns(returns)
    assert moments.n == 8
    assert moments.kurtosis > 0.0
    from_series = probabilistic_sharpe_ratio(returns)
    from_moments = probabilistic_sharpe_ratio(
        n=moments.n,
        sharpe=moments.sharpe,
        skewness=moments.skewness,
        kurtosis=moments.kurtosis,
    )
    assert from_series.psr == pytest.approx(from_moments.psr)
    assert from_series.sharpe == pytest.approx(moments.sharpe)


def test_rejects_non_positive_variance() -> None:
    with pytest.raises(ValueError, match="non-zero variance"):
        moments_from_returns([0.1, 0.1, 0.1, 0.1])
    with pytest.raises(ValueError, match="n_trials"):
        deflated_sharpe_ratio(n=100, sharpe=0.1, n_trials=0)
