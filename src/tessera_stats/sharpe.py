"""Probabilistic and Deflated Sharpe ratios.

Formulas follow Bailey and López de Prado:

* "The Sharpe Ratio Efficient Frontier", *Journal of Risk* 15(2), 2012, for the
  Probabilistic Sharpe Ratio (PSR).
* "The Deflated Sharpe Ratio: Correcting for Selection Bias, Backtest
  Overfitting and Non-Normality", *Journal of Portfolio Management* 40(5),
  2014, for the Deflated Sharpe Ratio (DSR) and the expected-maximum Sharpe
  under ``N`` trials.

The number of trials ``n_trials`` is an input so a later attempt ledger can
supply it; this module does not keep a ledger of its own.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from tessera_stats._normal import norm_cdf, norm_ppf
from tessera_stats._variance import as_floats, pearson_moments

EULER_MASCHERONI = 0.5772156649015328606


@dataclass(frozen=True)
class SharpeMoments:
    """Sample moments used by PSR and DSR, in the series' native frequency."""

    n: int
    mean: float
    std: float
    sharpe: float
    skewness: float
    kurtosis: float


@dataclass(frozen=True)
class ProbabilisticSharpeResult:
    """PSR: the estimated chance that the true Sharpe exceeds a benchmark."""

    sharpe: float
    benchmark: float
    psr: float
    n: int
    skewness: float
    kurtosis: float
    sharpe_se: float


@dataclass(frozen=True)
class DeflatedSharpeResult:
    """DSR: PSR against the expected maximum Sharpe over ``n_trials`` nulls."""

    sharpe: float
    expected_max_sharpe: float
    dsr: float
    n: int
    n_trials: int
    skewness: float
    kurtosis: float
    sharpe_variance: float
    sharpe_se: float


def sharpe_variance(sharpe: float, n: int, skewness: float, kurtosis: float) -> float:
    """Asymptotic variance of the estimated Sharpe ratio.

    ``(1 - γ₃ SR + ((γ₄ - 1)/4) SR²) / (n - 1)``, with ``γ₄`` the Pearson
    kurtosis (3 for a Gaussian). For Gaussian returns this reduces to
    Lo's (2002) ``(1 + SR² / 2) / (n - 1)``.
    """
    if n < 2:
        raise ValueError("n must be at least 2")
    if not math.isfinite(kurtosis) or kurtosis < 1.0:
        raise ValueError("kurtosis must be a finite number >= 1")
    numer = 1.0 - skewness * sharpe + ((kurtosis - 1.0) / 4.0) * sharpe * sharpe
    if numer <= 0.0:
        raise ValueError("implied Sharpe variance is not positive; check moments")
    return numer / (n - 1)


def moments_from_returns(returns: Sequence[float]) -> SharpeMoments:
    """Estimate Sharpe-ratio moments from a return series at its own frequency."""
    n, mean, std, sharpe, skew, kurt = pearson_moments(as_floats(returns, name="returns"))
    return SharpeMoments(n=n, mean=mean, std=std, sharpe=sharpe, skewness=skew, kurtosis=kurt)


def _moments(
    returns: Sequence[float] | None,
    *,
    n: int | None,
    sharpe: float | None,
    skewness: float | None,
    kurtosis: float | None,
) -> SharpeMoments:
    if returns is not None:
        return moments_from_returns(returns)
    if n is None or sharpe is None:
        raise ValueError("provide either a return series or both n and sharpe")
    if n < 3:
        raise ValueError("n must be at least 3")
    if skewness is None:
        skewness = 0.0
    if kurtosis is None:
        kurtosis = 3.0
    return SharpeMoments(
        n=n,
        mean=float("nan"),
        std=float("nan"),
        sharpe=float(sharpe),
        skewness=float(skewness),
        kurtosis=float(kurtosis),
    )


def probabilistic_sharpe_ratio(
    returns: Sequence[float] | None = None,
    *,
    benchmark: float = 0.0,
    n: int | None = None,
    sharpe: float | None = None,
    skewness: float | None = None,
    kurtosis: float | None = None,
) -> ProbabilisticSharpeResult:
    """Probabilistic Sharpe Ratio of Bailey and López de Prado (2012).

    ``PSR(SR₀) = Φ((SR̂ - SR₀) / √V[SR̂])``, the estimated probability that
    the true Sharpe exceeds ``benchmark``. Moments may be taken from
    ``returns`` or passed directly. All Sharpe values are in the same
    frequency as ``n``; this function does not annualize.
    """
    m = _moments(returns, n=n, sharpe=sharpe, skewness=skewness, kurtosis=kurtosis)
    var = sharpe_variance(m.sharpe, m.n, m.skewness, m.kurtosis)
    se = math.sqrt(var)
    z = (m.sharpe - benchmark) / se
    return ProbabilisticSharpeResult(
        sharpe=m.sharpe,
        benchmark=benchmark,
        psr=norm_cdf(z),
        n=m.n,
        skewness=m.skewness,
        kurtosis=m.kurtosis,
        sharpe_se=se,
    )


def expected_max_sharpe(n_trials: int, sharpe_se: float) -> float:
    """Expected maximum of ``N`` independent null Sharpe estimates.

    Bailey and López de Prado (2014) use the first-order extreme-value
    approximation

    ``SR* = σ_SR * ((1 - γ) Φ⁻¹(1 - 1/N) + γ Φ⁻¹(1 - 1/(N e)))``

    where ``γ`` is the Euler–Mascheroni constant. For ``N = 1`` there is no
    selection across trials, so this returns 0.
    """
    if n_trials < 1:
        raise ValueError("n_trials must be at least 1")
    if not math.isfinite(sharpe_se) or sharpe_se < 0.0:
        raise ValueError("sharpe_se must be a non-negative finite number")
    if n_trials == 1 or sharpe_se == 0.0:
        return 0.0
    n = float(n_trials)
    z1 = norm_ppf(1.0 - 1.0 / n)
    z2 = norm_ppf(1.0 - 1.0 / (n * math.e))
    return sharpe_se * ((1.0 - EULER_MASCHERONI) * z1 + EULER_MASCHERONI * z2)


def deflated_sharpe_ratio(
    returns: Sequence[float] | None = None,
    *,
    n_trials: int,
    n: int | None = None,
    sharpe: float | None = None,
    skewness: float | None = None,
    kurtosis: float | None = None,
) -> DeflatedSharpeResult:
    """Deflated Sharpe Ratio of Bailey and López de Prado (2014).

    This is the PSR whose benchmark is the expected maximum Sharpe over
    ``n_trials`` independent attempts (the selection-bias correction). Pass
    the attempt count from a ledger or any other record of how many
    variants were tried; do not estimate ``N`` from the same results that
    produced ``sharpe``.
    """
    if n_trials < 1:
        raise ValueError("n_trials must be at least 1")
    m = _moments(returns, n=n, sharpe=sharpe, skewness=skewness, kurtosis=kurtosis)
    var = sharpe_variance(m.sharpe, m.n, m.skewness, m.kurtosis)
    se = math.sqrt(var)
    sr_star = expected_max_sharpe(n_trials, se)
    z = (m.sharpe - sr_star) / se
    return DeflatedSharpeResult(
        sharpe=m.sharpe,
        expected_max_sharpe=sr_star,
        dsr=norm_cdf(z),
        n=m.n,
        n_trials=n_trials,
        skewness=m.skewness,
        kurtosis=m.kurtosis,
        sharpe_variance=var,
        sharpe_se=se,
    )
