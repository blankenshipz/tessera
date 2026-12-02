"""CUSUM rollback detector with a replay-calibrated false-alarm rate.

Page's CUSUM (Page, "Continuous inspection schemes", *Biometrika* 41, 1954)
is a running sum with a reflecting barrier at zero. This module uses the
standardized one-sided form

    S_t = max(0, S_{t-1} + direction * (x_t - target) / scale - allowance)

and raises an alarm when ``S_t`` reaches a threshold ``h``. The default
``allowance`` of 0.5 (in scale units) is the usual choice for a one-scale
shift. ``direction`` is ``-1`` (``side='lower'``) to detect a drop, ``+1``
to detect a rise, or both for a two-sided detector.

The alarm threshold is not a textbook constant. It is calibrated on replay
(or any other collection of null seasons) so that a series identical to the
reference alarms in at most a target fraction of seasons, as required by
the Tessera rollback rule.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass, field

from tessera_stats._variance import as_floats, sample_std


def _quantile(sorted_values: Sequence[float], p: float) -> float:
    """Linear interpolated sample quantile, ``p`` in (0, 1]."""
    if not sorted_values:
        raise ValueError("cannot take a quantile of an empty sample")
    if not 0.0 < p <= 1.0:
        raise ValueError("p must be in (0, 1]")
    n = len(sorted_values)
    idx = p * (n - 1)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return float(sorted_values[lo])
    weight = idx - lo
    return (1.0 - weight) * sorted_values[lo] + weight * sorted_values[hi]


def cusum_step(
    statistic: float,
    observation: float,
    *,
    target: float,
    scale: float,
    allowance: float,
    side: str,
) -> float:
    """Advance a one-sided CUSUM statistic (the lower or upper chart)."""
    if scale <= 0.0:
        raise ValueError("scale must be positive")
    if allowance < 0.0:
        raise ValueError("allowance must be non-negative")
    increment = (observation - target) / scale
    if side == "lower":
        # Detect a downward shift: accumulate negative increments.
        return max(0.0, statistic - increment - allowance)
    if side == "upper":
        return max(0.0, statistic + increment - allowance)
    raise ValueError("side must be 'lower' or 'upper'")


@dataclass(frozen=True)
class CusumState:
    """Current CUSUM statistics and alarm flag."""

    n_obs: int
    lower: float
    upper: float
    threshold: float
    alarmed: bool
    side: str


@dataclass
class CusumDetector:
    """Running CUSUM rollback detector."""

    threshold: float
    scale: float
    allowance: float = 0.5
    target: float = 0.0
    side: str = "lower"
    _lower: float = field(default=0.0, init=False, repr=False)
    _upper: float = field(default=0.0, init=False, repr=False)
    _n: int = field(default=0, init=False, repr=False)
    _alarmed: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        if not math.isfinite(self.threshold) or self.threshold <= 0.0:
            raise ValueError("threshold must be a positive finite number")
        if not math.isfinite(self.scale) or self.scale <= 0.0:
            raise ValueError("scale must be a positive finite number")
        if self.allowance < 0.0:
            raise ValueError("allowance must be non-negative")
        if self.side not in {"lower", "upper", "two-sided"}:
            raise ValueError("side must be 'lower', 'upper', or 'two-sided'")

    def state(self) -> CusumState:
        return CusumState(
            n_obs=self._n,
            lower=self._lower,
            upper=self._upper,
            threshold=self.threshold,
            alarmed=self._alarmed,
            side=self.side,
        )

    def update(self, observation: float) -> CusumState:
        x = float(observation)
        if not math.isfinite(x):
            raise ValueError("observation must be finite")
        if self.side in {"lower", "two-sided"}:
            object.__setattr__(
                self,
                "_lower",
                cusum_step(
                    self._lower,
                    x,
                    target=self.target,
                    scale=self.scale,
                    allowance=self.allowance,
                    side="lower",
                ),
            )
        if self.side in {"upper", "two-sided"}:
            object.__setattr__(
                self,
                "_upper",
                cusum_step(
                    self._upper,
                    x,
                    target=self.target,
                    scale=self.scale,
                    allowance=self.allowance,
                    side="upper",
                ),
            )
        object.__setattr__(self, "_n", self._n + 1)
        if self._lower >= self.threshold or self._upper >= self.threshold:
            object.__setattr__(self, "_alarmed", True)
        return self.state()

    def update_many(self, observations: Sequence[float]) -> CusumState:
        for value in as_floats(observations, name="observations"):
            state = self.update(value)
            if state.alarmed:
                return state
        return self.state()


def season_max_statistic(
    series: Sequence[float],
    *,
    scale: float,
    allowance: float = 0.5,
    target: float = 0.0,
    side: str = "lower",
) -> float:
    """Maximum CUSUM statistic attained over a season (no threshold)."""
    if side not in {"lower", "upper", "two-sided"}:
        raise ValueError("side must be 'lower', 'upper', or 'two-sided'")
    xs = as_floats(series, name="series")
    lower = 0.0
    upper = 0.0
    peak = 0.0
    for x in xs:
        if side in {"lower", "two-sided"}:
            lower = cusum_step(
                lower, x, target=target, scale=scale, allowance=allowance, side="lower"
            )
            peak = max(peak, lower)
        if side in {"upper", "two-sided"}:
            upper = cusum_step(
                upper, x, target=target, scale=scale, allowance=allowance, side="upper"
            )
            peak = max(peak, upper)
    return peak


def _as_seasons(
    null_series: Sequence[float] | Sequence[Sequence[float]],
    *,
    season_length: int | None,
    n_seasons: int | None,
    seed: int,
) -> list[list[float]]:
    """Interpret the input as a list of seasons, splitting or resampling if needed."""
    if not null_series:
        raise ValueError("null_series must be non-empty")
    first = null_series[0]
    # A list of seasons: the first element is itself a sequence of numbers,
    # not a bare number.
    if isinstance(first, (list, tuple)):
        seasons = [as_floats(season, name="season") for season in null_series]  # type: ignore[arg-type]
        if any(len(s) < 2 for s in seasons):
            raise ValueError("each null season needs at least two observations")
        return seasons
    long_series = as_floats(null_series, name="null_series")  # type: ignore[arg-type]
    if season_length is None:
        raise ValueError("season_length is required when a single null series is given")
    if season_length < 2:
        raise ValueError("season_length must be at least 2")
    if n_seasons is None:
        if len(long_series) < season_length:
            raise ValueError("null series is shorter than season_length")
        n_blocks = len(long_series) // season_length
        return [long_series[i * season_length : (i + 1) * season_length] for i in range(n_blocks)]
    if n_seasons < 1:
        raise ValueError("n_seasons must be at least 1")
    if len(long_series) < season_length:
        raise ValueError("null series is shorter than season_length")
    rng = random.Random(seed)
    max_start = len(long_series) - season_length
    seasons = []
    for _ in range(n_seasons):
        start = rng.randint(0, max_start)
        seasons.append(long_series[start : start + season_length])
    return seasons


@dataclass(frozen=True)
class CusumCalibration:
    """Threshold estimated from null seasons to meet a target false-alarm rate."""

    threshold: float
    target_far: float
    empirical_far: float
    n_seasons: int
    allowance: float
    scale: float
    side: str
    maxima: tuple[float, ...]


def calibrate_cusum_threshold(
    null_series: Sequence[float] | Sequence[Sequence[float]],
    *,
    target_far: float = 0.05,
    allowance: float = 0.5,
    scale: float | None = None,
    target: float = 0.0,
    side: str = "lower",
    season_length: int | None = None,
    n_seasons: int | None = None,
    seed: int = 0,
) -> CusumCalibration:
    """Choose ``h`` so the empirical false-alarm rate is at most ``target_far``.

    ``null_series`` is either a sequence of seasons (each a series) or one
    long series that is cut into non-overlapping blocks of ``season_length``.
    Pass ``n_seasons`` to resample overlapping windows from the long series
    instead. ``scale`` defaults to the sample standard deviation of all
    null observations; prefer a pre-fixed scale when one is available.

    The threshold is the ``(1 - target_far)`` quantile of the season-maximum
    CUSUM statistic. The reported ``empirical_far`` is the fraction of those
    seasons whose maximum is at or above the threshold.
    """
    if not 0.0 < target_far < 1.0:
        raise ValueError("target_far must be in (0, 1)")
    seasons = _as_seasons(null_series, season_length=season_length, n_seasons=n_seasons, seed=seed)
    if scale is None:
        pooled = [x for season in seasons for x in season]
        scale = sample_std(pooled)
    maxima = [
        season_max_statistic(season, scale=scale, allowance=allowance, target=target, side=side)
        for season in seasons
    ]
    ordered = sorted(maxima)
    # A slightly conservative quantile: use the smallest h such that the
    # empirical FAR is <= target_far, which is the value at index
    # ceil((1 - target_far) * n) - 1, falling back to the max.
    n = len(ordered)
    k = math.ceil((1.0 - target_far) * n)
    k = min(max(k, 1), n)
    threshold = ordered[k - 1]
    # If many seasons share the same maximum, the empirical FAR at this
    # closed threshold can exceed the target; step up until it does not,
    # when possible.
    empirical = sum(1 for m in maxima if m >= threshold) / n
    i = k
    while empirical > target_far and i < n:
        i += 1
        threshold = ordered[i - 1]
        empirical = sum(1 for m in maxima if m >= threshold) / n
    return CusumCalibration(
        threshold=threshold,
        target_far=target_far,
        empirical_far=empirical,
        n_seasons=n,
        allowance=allowance,
        scale=scale,
        side=side,
        maxima=tuple(maxima),
    )
