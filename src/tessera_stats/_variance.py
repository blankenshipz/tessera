"""Clipping and long-run variance helpers."""

from __future__ import annotations

import math
from collections.abc import Sequence


def as_floats(values: Sequence[float], *, name: str = "values") -> list[float]:
    """Copy ``values`` as finite floats, or raise ``ValueError``."""
    if not values:
        raise ValueError(f"{name} must be a non-empty sequence")
    out: list[float] = []
    for i, raw in enumerate(values):
        try:
            x = float(raw)
        except OverflowError:  # an integer beyond the largest float
            x = math.inf
        if not math.isfinite(x):
            raise ValueError(f"{name}[{i}] must be a finite number, got {raw!r}")
        out.append(x)
    return out


def sample_mean(values: Sequence[float]) -> float:
    """Arithmetic mean."""
    xs = as_floats(values)
    return math.fsum(xs) / len(xs)


def sample_std(values: Sequence[float], *, ddof: int = 1) -> float:
    """Sample standard deviation with the given delta degrees of freedom."""
    xs = as_floats(values)
    n = len(xs)
    if n <= ddof:
        raise ValueError(f"need more than {ddof} observations to compute a standard deviation")
    mean = math.fsum(xs) / n
    var = math.fsum((x - mean) ** 2 for x in xs) / (n - ddof)
    return math.sqrt(var)


def clip_observations(
    values: Sequence[float],
    scale: float,
    *,
    multiple: float = 4.0,
) -> list[float]:
    """Clip each value to ``± multiple * scale``.

    The default multiple of 4 matches the planned-test clipping level in the
    Tessera research design: a pre-fixed scale from a walk-forward replay so
    one extreme observation cannot decide a test.
    """
    if not math.isfinite(scale) or scale <= 0.0:
        raise ValueError("scale must be a positive finite number")
    if not math.isfinite(multiple) or multiple <= 0.0:
        raise ValueError("multiple must be a positive finite number")
    cap = multiple * scale
    return [max(-cap, min(cap, x)) for x in as_floats(values)]


def newey_west_lags(n: int) -> int:
    """Automatic Newey–West lag ``floor(4 (n/100)^{2/9})`` (Newey and West 1994)."""
    if n < 2:
        return 0
    return max(0, int(math.floor(4.0 * (n / 100.0) ** (2.0 / 9.0))))


def long_run_variance(
    values: Sequence[float],
    *,
    lags: int | None = None,
    center: bool = True,
) -> float:
    """Bartlett-kernel (Newey–West) long-run variance of a scalar series.

    With ``lags = L``, the estimator is ``γ₀ + 2 Σ_{j=1}^{L} (1 - j/(L+1)) γⱼ``,
    where ``γⱼ`` are sample autocovariances of the (optionally demeaned)
    series, each divided by ``n`` (Newey and West 1987). ``lags=0`` reduces
    to the sample variance of the mean's summands. A negative result from
    rounding is clipped at 0.
    """
    xs = as_floats(values)
    n = len(xs)
    if n < 2:
        raise ValueError("long-run variance needs at least two observations")
    if center:
        mean = math.fsum(xs) / n
        e = [x - mean for x in xs]
    else:
        e = list(xs)
    if lags is None:
        lags = newey_west_lags(n)
    if lags < 0:
        raise ValueError("lags must be non-negative")
    lags = min(lags, n - 1)
    gamma0 = math.fsum(v * v for v in e) / n
    lrvar = gamma0
    for lag in range(1, lags + 1):
        gamma = math.fsum(e[i] * e[i - lag] for i in range(lag, n)) / n
        weight = 1.0 - lag / (lags + 1)
        lrvar += 2.0 * weight * gamma
    return max(0.0, lrvar)


def mean_standard_error(
    values: Sequence[float],
    *,
    lags: int | None = None,
    scale: float | None = None,
) -> float:
    """Standard error of the sample mean.

    If ``scale`` is given and ``lags`` is 0, this is ``scale / sqrt(n)``.
    Otherwise a Newey–West long-run variance is used so day-to-day
    correlation is reflected in the standard error.
    """
    xs = as_floats(values)
    n = len(xs)
    if n < 2:
        raise ValueError("a standard error needs at least two observations")
    if scale is not None and lags == 0:
        if not math.isfinite(scale) or scale <= 0.0:
            raise ValueError("scale must be a positive finite number")
        return scale / math.sqrt(n)
    lrvar = long_run_variance(xs, lags=lags)
    return math.sqrt(lrvar / n)


def pearson_moments(values: Sequence[float]) -> tuple[int, float, float, float, float, float]:
    """Return ``(n, mean, sample_std, sharpe, skewness, kurtosis)``.

    Skewness and kurtosis are Pearson moments (divided by ``n``, kurtosis of
    a Gaussian is 3, not excess 0). The Sharpe ratio uses the sample
    standard deviation (``ddof=1``), which is the convention in Lo (2002)
    and Bailey and López de Prado (2012, 2014).
    """
    xs = as_floats(values)
    n = len(xs)
    if n < 3:
        raise ValueError("moment estimates need at least three observations")
    mean = math.fsum(xs) / n
    sum_sq = math.fsum((x - mean) ** 2 for x in xs)
    if sum_sq == 0.0:
        raise ValueError("moment estimates need a non-zero variance")
    sigma_n = math.sqrt(sum_sq / n)
    sample_sd = math.sqrt(sum_sq / (n - 1))
    skew = math.fsum(((x - mean) / sigma_n) ** 3 for x in xs) / n
    kurt = math.fsum(((x - mean) / sigma_n) ** 4 for x in xs) / n
    sharpe = mean / sample_sd
    return n, mean, sample_sd, sharpe, skew, kurt
