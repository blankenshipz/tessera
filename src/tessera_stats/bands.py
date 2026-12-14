"""Always-valid confidence sequences for a mean, for display only.

The normal-mixture bound is the time-uniform interval of Robbins (1970) and
Howard, Ramdas, McAuliffe and Sekhon, "Time-uniform, nonparametric,
nonasymptotic confidence sequences", *Annals of Statistics* 49(2), 2021. For
a scale proxy ``σ`` and mixing parameter ``ρ`` it satisfies

    P( for all t ≥ 1: |S_t - t μ| < √( 2 (t σ² + ρ) log(√(1 + t σ²/ρ) / α) ) )
        ≥ 1 - α.

The band is a display of running evidence. It decides nothing: it must not
be used to stop, promote, or otherwise call a test.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from tessera_stats._variance import as_floats, clip_observations


@dataclass(frozen=True)
class ConfidenceBandPoint:
    """Running mean and always-valid interval after ``n`` observations."""

    n: int
    mean: float
    lower: float
    upper: float
    halfwidth: float


def normal_mixture_halfwidth(
    n: int,
    *,
    alpha: float,
    scale: float,
    rho: float,
) -> float:
    """Half-width of the normal-mixture confidence sequence for the mean."""
    if n < 1:
        raise ValueError("n must be at least 1")
    if not 0.0 < alpha < 1.0:
        raise ValueError("alpha must be in (0, 1)")
    if not math.isfinite(scale) or scale <= 0.0:
        raise ValueError("scale must be a positive finite number")
    if not math.isfinite(rho) or rho <= 0.0:
        raise ValueError("rho must be a positive finite number")
    inner = (n * scale * scale) / rho
    # log(sqrt(1 + t σ²/ρ) / α) = 0.5 log(1 + t σ²/ρ) - log(α)
    log_term = 0.5 * math.log1p(inner) - math.log(alpha)
    if log_term < 0.0:
        # Can only happen for huge alpha and tiny t; width is then 0.
        log_term = 0.0
    numer = 2.0 * (n * scale * scale + rho) * log_term
    return math.sqrt(numer) / n


def always_valid_mean_band(
    observations: Sequence[float],
    *,
    scale: float,
    alpha: float = 0.05,
    rho: float | None = None,
    clip_multiple: float | None = 4.0,
) -> tuple[ConfidenceBandPoint, ...]:
    """Always-valid band on the running mean, for display only.

    ``scale`` is a pre-fixed sub-Gaussian / standard-deviation proxy. When
    ``clip_multiple`` is set, observations are clipped to
    ``± clip_multiple * scale`` first (the same default used by the planned
    test). ``rho`` defaults to ``scale²``, a unit-information prior.

    The result is a sequence of intervals. There is no decision attached.
    """
    if not math.isfinite(scale) or scale <= 0.0:
        raise ValueError("scale must be a positive finite number")
    raw = as_floats(observations, name="observations")
    if clip_multiple is not None:
        series = clip_observations(raw, scale, multiple=clip_multiple)
    else:
        series = raw
    if rho is None:
        rho = scale * scale
    points: list[ConfidenceBandPoint] = []
    running = 0.0
    for n, value in enumerate(series, start=1):
        running += value
        mean = running / n
        half = normal_mixture_halfwidth(n, alpha=alpha, scale=scale, rho=rho)
        points.append(
            ConfidenceBandPoint(
                n=n,
                mean=mean,
                lower=mean - half,
                upper=mean + half,
                halfwidth=half,
            )
        )
    return tuple(points)


def band_at(
    observations: Sequence[float],
    *,
    scale: float,
    alpha: float = 0.05,
    rho: float | None = None,
    clip_multiple: float | None = 4.0,
) -> ConfidenceBandPoint:
    """Return only the latest point of :func:`always_valid_mean_band`."""
    points = always_valid_mean_band(
        observations, scale=scale, alpha=alpha, rho=rho, clip_multiple=clip_multiple
    )
    if not points:
        raise ValueError("observations must be non-empty")
    return points[-1]
