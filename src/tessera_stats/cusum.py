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
the Tessera rollback rule. A calibration that cannot meet the target on the
supplied seasons is refused.

Non-finite inputs are refused throughout: ``max(0, nan)`` is 0, so a single
NaN would otherwise hold the statistic at zero and switch the detector off.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass, field
from fractions import Fraction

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


def _check_parameters(*, target: float, scale: float, allowance: float) -> None:
    """Refuse chart parameters that would silently disable the statistic."""
    if not math.isfinite(target):
        raise ValueError("target must be a finite number")
    if not math.isfinite(scale) or scale <= 0.0:
        raise ValueError("scale must be a positive finite number")
    if not math.isfinite(allowance) or allowance < 0.0:
        raise ValueError("allowance must be a finite, non-negative number")


def cusum_step(
    statistic: float,
    observation: float,
    *,
    target: float,
    scale: float,
    allowance: float,
    side: str,
) -> float:
    """Advance a one-sided CUSUM statistic (the lower or upper chart).

    Every number must be finite, and so must the result: inputs that
    overflow are refused rather than carried into the next step.
    """
    if side not in {"lower", "upper"}:
        raise ValueError("side must be 'lower' or 'upper'")
    _check_parameters(target=target, scale=scale, allowance=allowance)
    if not math.isfinite(statistic):
        raise ValueError("statistic must be finite")
    if not math.isfinite(observation):
        raise ValueError("observation must be finite")
    increment = (observation - target) / scale
    if side == "lower":
        # Detect a downward shift: accumulate negative increments.
        increment = -increment
    advanced = statistic + increment - allowance
    if not math.isfinite(advanced):
        raise ValueError("CUSUM statistic overflowed; check the observation, target and scale")
    return max(0.0, advanced)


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
        _check_parameters(target=self.target, scale=self.scale, allowance=self.allowance)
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
    _check_parameters(target=target, scale=scale, allowance=allowance)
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


def _minimum_seasons(target_far: float) -> int:
    """Smallest ``n`` for which one alarm in ``n`` seasons is within the target."""
    # Exact arithmetic first, then allow the float comparison used by the
    # calibration (1/3 as a float is just below one third, for example).
    n = math.ceil(1 / Fraction(target_far))
    if n > 1 and 1 / (n - 1) <= target_far:
        n -= 1
    return n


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
    """Choose ``h`` so at most ``target_far`` of the supplied seasons alarm.

    ``null_series`` is either a sequence of seasons (each a series) or one
    long series that is cut into non-overlapping blocks of ``season_length``.
    Pass ``n_seasons`` to resample overlapping windows from the long series
    instead. ``scale`` defaults to the sample standard deviation of all
    null observations; prefer a pre-fixed scale when one is available.

    The threshold is the smallest observed season maximum, at or above the
    ``(1 - target_far)`` quantile, that meets the target. The reported
    ``empirical_far`` is the fraction of those seasons whose maximum is at or
    above the threshold. It describes the supplied seasons only; it does not
    bound the false-alarm rate of future seasons.

    The threshold is itself an observed maximum, so at least one season
    always alarms and the lowest attainable rate is ``1 / n``. ``ValueError``
    is raised when the target cannot be met: with fewer than about
    ``1 / target_far`` seasons (20 at 5%), or when too many seasons tie at
    the largest maximum, which includes every maximum being 0.
    """
    if not 0.0 < target_far < 1.0:
        raise ValueError("target_far must be in (0, 1)")
    seasons = _as_seasons(null_series, season_length=season_length, n_seasons=n_seasons, seed=seed)
    if scale is None:
        pooled = [x for season in seasons for x in season]
        scale = sample_std(pooled)
    _check_parameters(target=target, scale=scale, allowance=allowance)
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
    if empirical > target_far:
        minimum = _minimum_seasons(target_far)
        if n < minimum:
            raise ValueError(
                f"target_far={target_far} is unattainable with {n} null seasons: the lowest "
                f"possible empirical rate is 1/{n}; supply at least {minimum} seasons"
            )
        ties = sum(1 for m in maxima if m == threshold)
        raise ValueError(
            f"target_far={target_far} is unattainable: {ties} of {n} null seasons tie at the "
            f"largest CUSUM maximum ({threshold}), so the empirical rate cannot go below "
            f"{empirical}; at least {minimum} seasons are needed, without such ties"
        )
    if not math.isfinite(threshold) or threshold <= 0.0:
        raise ValueError(f"calibrated threshold must be positive and finite, got {threshold}")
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
