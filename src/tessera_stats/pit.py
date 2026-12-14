"""Probability integral transform histograms and surprise scores.

If a forecast CDF ``F`` is correctly calibrated, ``F(Y)`` is Uniform(0, 1)
(Rosenblatt 1952; Dawid 1984). A PIT histogram that is U-shaped means the
forecasts are too narrow (over-confident); a central hump means they are
too wide (Diebold, Gunther and Tay, "Evaluating density forecasts with
applications to financial risk management", *International Economic Review*
39(4), 1998).

A surprise score is recorded only after the outcome has matured, from the
forecast that was issued before it: ``-log F dens`` is not available from a
PIT alone, so this module reports the tail surprise ``-log( 2 min(PIT, 1-PIT) )``,
which is large when the outcome landed in either tail.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from tessera_stats._normal import norm_cdf
from tessera_stats._variance import as_floats, sample_mean


def pit_gaussian(y: float, mu: float, sigma: float) -> float:
    """PIT of a Gaussian forecast, ``Φ((y - μ)/σ)``."""
    if not math.isfinite(y) or not math.isfinite(mu):
        raise ValueError("y and mu must be finite")
    if not math.isfinite(sigma) or sigma <= 0.0:
        raise ValueError("sigma must be a positive finite number")
    return norm_cdf((y - mu) / sigma)


def pit_from_ensemble(y: float, samples: Sequence[float], *, randomized: bool = False) -> float:
    """Empirical PIT ``(# samples ≤ y) / m``.

    For a discrete ensemble the raw PIT can have atoms. The default leaves
    it as a right-continuous empirical CDF value in ``[0, 1]``. Randomized
    PIT (optional) smears ties uniformly between the fraction strictly
    below ``y`` and the fraction at most ``y``, but needs an explicit RNG
    seed supplied by the caller — this function then requires that the
    caller pass the already-smeared value, so ``randomized`` is accepted
    only as a reserved flag and currently raises if set.
    """
    if randomized:
        raise ValueError("randomized PIT is not implemented; compute F(y-) and F(y) yourself")
    if not math.isfinite(float(y)):
        raise ValueError("y must be finite")
    xs = as_floats(samples, name="samples")
    return sum(1 for x in xs if x <= y) / len(xs)


def tail_surprise(pit: float) -> float:
    """``-log(2 min(PIT, 1 - PIT))``, large in either tail, 0 at 0.5.

    The argument of the log is the two-sided tail probability of a Uniform
    (0, 1) random variable. Values of 0 or 1 are clipped to a tiny positive
    tail so the score stays finite.
    """
    if not 0.0 <= pit <= 1.0 or not math.isfinite(pit):
        raise ValueError("pit must be in [0, 1]")
    tail = 2.0 * min(pit, 1.0 - pit)
    tail = max(tail, 1e-15)
    return -math.log(tail)


@dataclass(frozen=True)
class PitHistogram:
    """Equal-width PIT histogram and a simple shape diagnosis."""

    bins: int
    counts: tuple[int, ...]
    expected: float
    edges: tuple[float, ...]
    chi_square: float
    shape: str
    n: int


def _chi_square(counts: Sequence[int], expected: float) -> float:
    if expected <= 0.0:
        raise ValueError("expected count must be positive")
    return math.fsum((c - expected) ** 2 / expected for c in counts)


def diagnose_pit_shape(counts: Sequence[int]) -> str:
    """Classify a PIT histogram as ``flat``, ``u_shape``, ``hump``, or ``skew``.

    The rule is deliberately simple and is meant as a display aid, not a
    formal test: compare the mean count in the outer fifth of the bins with
    the mean count in the middle fifth (at least 5 bins are required;
    otherwise the diagnosis is ``flat`` unless a chi-square would already
    be decisive, in which case the function still returns ``flat``).
    """
    bins = len(counts)
    if bins < 5:
        return "flat"
    edge = max(1, bins // 5)
    mid_start = bins // 2 - max(1, bins // 10)
    mid_end = mid_start + max(1, bins // 5)
    outer = sample_mean([float(c) for c in list(counts[:edge]) + list(counts[-edge:])])
    middle = sample_mean([float(c) for c in counts[mid_start:mid_end]])
    overall = sample_mean([float(c) for c in counts])
    # Skew: one tail much heavier than the other.
    left = sample_mean([float(c) for c in counts[:edge]])
    right = sample_mean([float(c) for c in counts[-edge:]])
    if overall == 0.0:
        return "flat"
    if abs(left - right) > 0.35 * overall and max(left, right) > 1.2 * overall:
        return "skew"
    if outer > middle * 1.25 and outer > overall:
        return "u_shape"
    if middle > outer * 1.25 and middle > overall:
        return "hump"
    return "flat"


def pit_histogram(pits: Sequence[float], *, bins: int = 10) -> PitHistogram:
    """Equal-width PIT histogram on ``[0, 1]``.

    A value of exactly 1 is placed in the last bin. The chi-square statistic
    is the usual Pearson statistic against a uniform (each bin expected to
    hold ``n / bins`` observations).
    """
    if bins < 2:
        raise ValueError("bins must be at least 2")
    values = as_floats(pits, name="pits")
    if any(v < 0.0 or v > 1.0 for v in values):
        raise ValueError("every PIT value must be in [0, 1]")
    n = len(values)
    counts = [0] * bins
    for v in values:
        if v == 1.0:
            idx = bins - 1
        else:
            idx = min(bins - 1, int(math.floor(v * bins)))
        counts[idx] += 1
    expected = n / bins
    edges = tuple(i / bins for i in range(bins + 1))
    return PitHistogram(
        bins=bins,
        counts=tuple(counts),
        expected=expected,
        edges=edges,
        chi_square=_chi_square(counts, expected),
        shape=diagnose_pit_shape(counts),
        n=n,
    )
