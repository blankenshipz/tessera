"""Calibration plots and conformal / quantile band coverage.

A reliability diagram bins predicted values and compares the mean prediction
in each bin to the mean of the realized outcomes (DeGroot and Fienberg
1983; Niculescu-Mizil and Caruana 2005). The expected calibration error
(ECE) is the size-weighted mean absolute gap.

Coverage of a predicted interval ``[L, U]`` is the fraction of outcomes
that fall inside it. For a pair of nominal quantiles the same check is
made against the empirical CDF of the outcomes (for example a 10%–90%
band should cover about 80% of outcomes if it is calibrated). These
summaries are diagnostics; they do not update the bands.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from tessera_stats._variance import as_floats, sample_mean


@dataclass(frozen=True)
class ReliabilityBin:
    """One bin of a reliability diagram."""

    lower: float
    upper: float
    count: int
    mean_predicted: float
    mean_realized: float

    @property
    def gap(self) -> float:
        return self.mean_predicted - self.mean_realized


@dataclass(frozen=True)
class ReliabilityDiagram:
    """Binned predicted-versus-realized summary and ECE."""

    bins: tuple[ReliabilityBin, ...]
    ece: float
    n: int


def reliability_diagram(
    predicted: Sequence[float],
    realized: Sequence[float],
    *,
    bins: int = 10,
    range_hint: tuple[float, float] | None = None,
) -> ReliabilityDiagram:
    """Equal-width reliability diagram and expected calibration error.

    Empty bins are omitted from the result (they do not enter the ECE).
    ``range_hint`` sets the bin edges; the default is the range of the
    predicted values, widened to a point interval when they are constant.
    """
    pred = as_floats(predicted, name="predicted")
    real = as_floats(realized, name="realized")
    if len(pred) != len(real):
        raise ValueError("predicted and realized must have the same length")
    if bins < 2:
        raise ValueError("bins must be at least 2")
    n = len(pred)
    if range_hint is not None:
        lo, hi = float(range_hint[0]), float(range_hint[1])
    else:
        lo, hi = min(pred), max(pred)
    if not math.isfinite(lo) or not math.isfinite(hi):
        raise ValueError("bin range must be finite")
    if hi < lo:
        raise ValueError("range_hint upper must be at least the lower")
    if hi == lo:
        hi = lo + 1.0
        # A single effective bin: everything lands in bin 0.
    width = (hi - lo) / bins
    buckets: list[list[tuple[float, float]]] = [[] for _ in range(bins)]
    for p, r in zip(pred, real, strict=True):
        if p == hi:
            idx = bins - 1
        else:
            idx = int(math.floor((p - lo) / width))
            idx = min(max(idx, 0), bins - 1)
        buckets[idx].append((p, r))
    rows: list[ReliabilityBin] = []
    ece_acc = 0.0
    for i, bucket in enumerate(buckets):
        if not bucket:
            continue
        mean_p = sample_mean([p for p, _ in bucket])
        mean_r = sample_mean([r for _, r in bucket])
        row = ReliabilityBin(
            lower=lo + i * width,
            upper=lo + (i + 1) * width,
            count=len(bucket),
            mean_predicted=mean_p,
            mean_realized=mean_r,
        )
        rows.append(row)
        ece_acc += (len(bucket) / n) * abs(mean_p - mean_r)
    return ReliabilityDiagram(bins=tuple(rows), ece=ece_acc, n=n)


@dataclass(frozen=True)
class IntervalCoverage:
    """Empirical coverage of a collection of predicted intervals."""

    n: int
    covered: int
    coverage: float
    mean_width: float
    nominal: float | None
    below: int
    above: int


def interval_coverage(
    lower: Sequence[float],
    upper: Sequence[float],
    outcomes: Sequence[float],
    *,
    nominal: float | None = None,
) -> IntervalCoverage:
    """Fraction of outcomes inside the predicted intervals ``[lower, upper]``.

    ``nominal``, when given, is the intended coverage (for example 0.9) and
    is stored for display; it is not used in the calculation.
    """
    lo = as_floats(lower, name="lower")
    hi = as_floats(upper, name="upper")
    y = as_floats(outcomes, name="outcomes")
    if not (len(lo) == len(hi) == len(y)):
        raise ValueError("lower, upper and outcomes must have the same length")
    if nominal is not None and not 0.0 < nominal < 1.0:
        raise ValueError("nominal must be in (0, 1)")
    covered = 0
    below = 0
    above = 0
    widths = []
    for a, b, v in zip(lo, hi, y, strict=True):
        if b < a:
            raise ValueError("each upper bound must be at least the lower bound")
        widths.append(b - a)
        if a <= v <= b:
            covered += 1
        elif v < a:
            below += 1
        else:
            above += 1
    n = len(y)
    return IntervalCoverage(
        n=n,
        covered=covered,
        coverage=covered / n,
        mean_width=sample_mean(widths),
        nominal=nominal,
        below=below,
        above=above,
    )


@dataclass(frozen=True)
class QuantileCoverage:
    """Empirical frequency of outcomes at or below each predicted quantile."""

    levels: tuple[float, ...]
    empirical: tuple[float, ...]
    n: int

    @property
    def gaps(self) -> tuple[float, ...]:
        return tuple(emp - lvl for emp, lvl in zip(self.empirical, self.levels, strict=True))


def quantile_coverage(
    levels: Sequence[float],
    quantiles: Sequence[Sequence[float]],
    outcomes: Sequence[float],
) -> QuantileCoverage:
    """Check that the share of outcomes ≤ the predicted quantile is the level.

    ``quantiles`` has one row per observation, each row a predicted quantile
    for the corresponding ``levels``. For a calibrated forecast the empirical
    frequency at level ``τ`` should be close to ``τ``. Within a row the
    quantiles must not decrease as the level rises; ties are allowed.
    """
    tau = as_floats(levels, name="levels")
    if any(not 0.0 < t < 1.0 for t in tau):
        raise ValueError("each level must be in (0, 1)")
    if any(tau[i] <= tau[i - 1] for i in range(1, len(tau))):
        raise ValueError("levels must be strictly increasing")
    y = as_floats(outcomes, name="outcomes")
    if len(quantiles) != len(y):
        raise ValueError("quantiles must have one row per outcome")
    counts = [0] * len(tau)
    for row_index, (row, v) in enumerate(zip(quantiles, y, strict=True)):
        qs = as_floats(row, name="quantiles")
        if len(qs) != len(tau):
            raise ValueError("each quantile row must match the number of levels")
        if any(qs[i] < qs[i - 1] for i in range(1, len(qs))):
            raise ValueError(
                f"quantiles[{row_index}] must not cross: they must be non-decreasing in the level"
            )
        for i, q in enumerate(qs):
            if v <= q:
                counts[i] += 1
    n = len(y)
    empirical = tuple(c / n for c in counts)
    return QuantileCoverage(levels=tuple(tau), empirical=empirical, n=n)
