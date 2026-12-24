"""Diebold–Mariano test for paired forecast-loss differences.

Diebold and Mariano, "Comparing predictive accuracy", *Journal of Business
& Economic Statistics* 13(3), 1995, compare two forecasts through the mean
of a loss differential ``d_t = L(e_{a,t}) - L(e_{b,t})``. The standard
error is a truncated long-run variance that retains the first ``horizon - 1``
autocovariances of an ``h``-step-ahead loss (their original weighting is
the Bartlett / Newey–West kernel). Harvey, Leybourne and Newbold (1997)
apply a small-sample correction and refer the statistic to a Student-t
distribution with ``n - 1`` degrees of freedom; that correction is on by
default here.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from tessera_stats._normal import norm_cdf, norm_sf, t_cdf, two_sided_p_from_z
from tessera_stats._variance import as_floats, long_run_variance, sample_mean


@dataclass(frozen=True)
class DieboldMarianoResult:
    """Paired comparison of two loss series.

    ``mean_differential`` is the mean of ``loss_a - loss_b``. A negative
    mean means forecast A had the lower (better) loss. ``p_value`` matches
    ``alternative``.
    """

    n: int
    horizon: int
    mean_differential: float
    standard_error: float
    statistic: float
    p_value: float
    alternative: str
    hln_correction: bool


def diebold_mariano(
    loss_a: Sequence[float],
    loss_b: Sequence[float],
    *,
    horizon: int = 1,
    alternative: str = "two-sided",
    hln_correction: bool = True,
) -> DieboldMarianoResult:
    """Test that two forecasts have the same expected loss.

    ``alternative`` is ``"two-sided"``, ``"less"`` (A is better, mean
    differential < 0) or ``"greater"`` (A is worse). ``horizon`` is the
    forecast lead in steps and sets the Newey–West lag to ``horizon - 1``;
    it must be smaller than the number of paired observations.
    """
    a = as_floats(loss_a, name="loss_a")
    b = as_floats(loss_b, name="loss_b")
    if len(a) != len(b):
        raise ValueError("loss series must have the same length")
    n = len(a)
    if n < 3:
        raise ValueError("Diebold–Mariano needs at least three paired observations")
    if horizon < 1:
        raise ValueError("horizon must be at least 1")
    if horizon >= n:
        raise ValueError(
            f"horizon must be smaller than the number of paired observations, got {horizon} >= {n}"
        )
    if alternative not in {"two-sided", "less", "greater"}:
        raise ValueError("alternative must be 'two-sided', 'less', or 'greater'")
    diff = [x - y for x, y in zip(a, b, strict=True)]
    mean = sample_mean(diff)
    lags = horizon - 1
    lrvar = long_run_variance(diff, lags=lags)
    if lrvar == 0.0:
        raise ValueError("loss differentials have zero long-run variance")
    se = math.sqrt(lrvar / n)
    stat = mean / se
    df = n - 1
    if hln_correction:
        # Harvey, Leybourne and Newbold (1997), equation (3).
        factor = math.sqrt((n + 1 - 2 * horizon + horizon * (horizon - 1) / n) / n)
        if factor <= 0.0:
            raise ValueError("HLN correction is not defined for this n and horizon")
        stat = stat * factor
        se = se / factor
        if alternative == "two-sided":
            p_value = 2.0 * min(t_cdf(stat, df), 1.0 - t_cdf(stat, df))
        elif alternative == "less":
            p_value = t_cdf(stat, df)
        else:
            p_value = 1.0 - t_cdf(stat, df)
    else:
        if alternative == "two-sided":
            p_value = two_sided_p_from_z(stat)
        elif alternative == "less":
            p_value = norm_cdf(stat)
        else:
            p_value = norm_sf(stat)
    return DieboldMarianoResult(
        n=n,
        horizon=horizon,
        mean_differential=mean,
        standard_error=se,
        statistic=stat,
        p_value=p_value,
        alternative=alternative,
        hln_correction=hln_correction,
    )
