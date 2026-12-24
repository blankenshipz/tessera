"""Adaptive conformal ranges: ACI, a PID variant, and weighted quantiles.

* Adaptive conformal inference (ACI): Gibbs and Candès, "Adaptive conformal
  inference under distribution shift", *NeurIPS* 2021.
* Conformal PID control: Angelopoulos, Candès and Tibshirani, "Conformal PID
  control for time series prediction", *NeurIPS* 2023. The variant here acts
  on the miss level ``alpha_t`` rather than on the score quantile, and its
  integral term is bounded; see :class:`ConformalPidState`.
* Conformalized quantile regression: Romano, Patterson and Candès, *NeurIPS*
  2019. Weighted conformal quantiles: Tibshirani, Foygel Barber, Candès and
  Ramdas, "Conformal prediction under covariate shift", *NeurIPS* 2019.

What is guaranteed, and what is not
-----------------------------------
ACI and the PID variant guarantee **long-run average coverage only**: the
share of misses over many steps approaches the target, for any sequence of
outcomes. They do **not** guarantee coverage for a given stock, for a given
day, or during a crisis. Misses may cluster in exactly the names and weeks
that matter, and be paid back by over-coverage in calm periods. Do not quote
the target level as the coverage of any subgroup or period; measure it.

The guarantee also needs the state to be used as returned. ``alpha_t`` may
leave ``[0, 1]``; :func:`interval` then answers with the whole line (at or
below 0) or the empty set (at or above 1). Clipping ``alpha_t`` breaks it.

This module is imported by its full path, ``tessera_stats.conformal``.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field

from tessera_stats._variance import as_floats

# (n + 1)(1 - alpha) can land a rounding error above a whole number.
_ROUNDING = 1e-9


def _unit_open(value: float, name: str) -> float:
    x = float(value)
    if not 0.0 < x < 1.0:
        raise ValueError(f"{name} must be in (0, 1)")
    return x


def _finite(value: float, name: str, *, positive: bool = False) -> float:
    x = float(value)
    if not math.isfinite(x) or x < 0.0 or (positive and x == 0.0):
        kind = "positive" if positive else "non-negative"
        raise ValueError(f"{name} must be a {kind} finite number")
    return x


def _miss(value: bool | float) -> float:
    x = float(value)
    if not 0.0 <= x <= 1.0:
        raise ValueError("miss must be a bool, or a miss fraction in [0, 1]")
    return x


@dataclass
class AciState:
    """Adaptive conformal inference, ``alpha_{t+1} = alpha_t + gamma (alpha - miss_t)``.

    Long-run average coverage only (see the module docstring): it says
    nothing about one stock, one day or a crisis. After ``T`` steps the miss
    rate is within :attr:`miss_rate_bound` of ``target_alpha``, whatever the
    outcomes were, provided each miss was judged on the interval at the
    ``alpha_t`` then in force.

    One step may cover a whole cross-section: pass the fraction of that day's
    names that missed. The average is then over days, equally weighted.
    """

    target_alpha: float = 0.1
    gamma: float = 0.005
    #: The level to use for the next interval. Defaults to ``target_alpha``.
    alpha_t: float | None = None
    steps: int = field(default=0, init=False)
    missed: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        self.target_alpha = _unit_open(self.target_alpha, "target_alpha")
        self.gamma = _finite(self.gamma, "gamma", positive=True)
        start = self.target_alpha if self.alpha_t is None else float(self.alpha_t)
        if not 0.0 <= start <= 1.0:
            raise ValueError("the starting alpha_t must be in [0, 1]")
        self.alpha_t = start
        self._start = start

    @property
    def miss_rate(self) -> float | None:
        return self.missed / self.steps if self.steps else None

    @property
    def miss_rate_bound(self) -> float | None:
        """Largest possible ``|miss_rate - target_alpha|`` now (Gibbs and Candès, Prop. 4.1)."""
        if not self.steps:
            return None
        return (max(self._start, 1.0 - self._start) + self.gamma) / (self.gamma * self.steps)

    def update(self, miss: bool | float) -> float:
        """Record whether the last interval missed; return the next ``alpha_t``."""
        err = _miss(miss)
        self.steps += 1
        self.missed += err
        self.alpha_t += self.gamma * (self.target_alpha - err)
        return self.alpha_t


@dataclass
class ConformalPidState:
    """ACI with a bounded integral and a derivative term on ``alpha_t``.

    With ``e_t = target_alpha - miss_t``::

        track_{t+1} = track_t + kp e_t                      (proportional: ACI itself)
        alpha_{t+1} = track_{t+1}
                      + ki tanh(sum_{s<=t} e_s / saturation)   (integral)
                      + kd (e_t - e_{t-1})                     (derivative, e_0 = 0)

    The proportional term is the online gradient step, so it already
    accumulates, as in the paper. Two choices differ from the paper: the
    control acts on ``alpha_t`` instead of the score quantile, and the
    integrator saturates with ``tanh`` instead of ``tan``. The integral and
    derivative terms are therefore bounded by ``ki + kd``, which is why
    ``track_t`` stays bounded and long-run average coverage survives for any
    ``kp > 0``. That is all it guarantees: not per-stock, per-day or crisis
    coverage. ``ki = kd = 0`` is exactly :class:`AciState`.
    """

    target_alpha: float = 0.1
    kp: float = 0.005
    ki: float = 0.0
    kd: float = 0.0
    saturation: float = 10.0
    alpha_t: float = field(init=False)
    steps: int = field(default=0, init=False)
    missed: float = field(default=0.0, init=False)

    def __post_init__(self) -> None:
        self.target_alpha = _unit_open(self.target_alpha, "target_alpha")
        self.kp = _finite(self.kp, "kp", positive=True)
        self.ki = _finite(self.ki, "ki")
        self.kd = _finite(self.kd, "kd")
        self.saturation = _finite(self.saturation, "saturation", positive=True)
        self.alpha_t = self.target_alpha
        self._track = self.target_alpha
        self._error_sum = 0.0
        self._last_error = 0.0

    @property
    def miss_rate(self) -> float | None:
        return self.missed / self.steps if self.steps else None

    @property
    def miss_rate_bound(self) -> float | None:
        """Largest possible ``|miss_rate - target_alpha|`` after the steps so far."""
        if not self.steps:
            return None
        reach = max(self.target_alpha, 1.0 - self.target_alpha) + self.ki + self.kd + self.kp
        return reach / (self.kp * self.steps)

    def update(self, miss: bool | float) -> float:
        """Record whether the last interval missed; return the next ``alpha_t``."""
        err = _miss(miss)
        error = self.target_alpha - err
        self.steps += 1
        self.missed += err
        self._track += self.kp * error
        self._error_sum += error
        integral = self.ki * math.tanh(self._error_sum / self.saturation)
        derivative = self.kd * (error - self._last_error)
        self._last_error = error
        self.alpha_t = self._track + integral + derivative
        return self.alpha_t


@dataclass(frozen=True)
class PredictionInterval:
    """A closed interval; infinite ends mean "no bound", ``lower > upper`` means empty."""

    lower: float
    upper: float

    @property
    def is_empty(self) -> bool:
        return self.lower > self.upper

    def covers(self, outcome: float) -> bool:
        return self.lower <= outcome <= self.upper


_EMPTY = PredictionInterval(math.inf, -math.inf)


def conformal_quantile(scores: Sequence[float], alpha: float) -> float:
    """The ``ceil((n + 1)(1 - alpha))``-th smallest nonconformity score.

    ``+inf`` when that rank is past ``n`` (too few scores for the level, or
    ``alpha <= 0``) and ``-inf`` for ``alpha >= 1``.
    """
    ordered = sorted(as_floats(scores, name="scores"))
    if not math.isfinite(alpha):
        raise ValueError("alpha must be finite")
    if alpha >= 1.0:
        return -math.inf
    rank = math.ceil((len(ordered) + 1) * (1.0 - alpha) - _ROUNDING)
    return math.inf if rank > len(ordered) else ordered[max(rank, 1) - 1]


def weighted_conformal_quantile(
    scores: Sequence[float],
    weights: Sequence[float],
    alpha: float,
    *,
    test_weight: float | None = None,
) -> float:
    """Smallest score whose normalized weight at or below it reaches ``1 - alpha``.

    ``weights`` are non-negative and need not sum to 1: they are normalized
    together with ``test_weight``, the new point's own weight, whose mass sits
    at ``+inf`` (Tibshirani et al. 2019). The default ``test_weight`` is the
    largest calibration weight, which gives :func:`conformal_quantile` when all
    weights are equal. It is conservative when the new point's true weight does
    not exceed that maximum; pass ``test_weight`` when it may.
    ``test_weight=0`` is the plain weighted quantile, with no finite-sample
    correction.

    The coverage this implies holds on average over new points, and only if
    the weights are the true density ratio. Estimated similarity weights carry
    no exact guarantee, and none of this is per-stock or crisis coverage.
    """
    s = as_floats(scores, name="scores")
    w = as_floats(weights, name="weights")
    if len(s) != len(w):
        raise ValueError("scores and weights must have the same length")
    if min(w) < 0.0:
        raise ValueError("weights must be non-negative")
    if not math.isfinite(alpha):
        raise ValueError("alpha must be finite")
    top = max(w)
    if top == 0.0:
        raise ValueError("at least one weight must be positive")
    own = top if test_weight is None else _finite(test_weight, "test_weight")
    if alpha >= 1.0:
        return -math.inf
    if alpha <= 0.0:
        return math.inf
    # Scaled by the largest weight first, so a sum of huge weights cannot overflow.
    scale = max(top, own)
    total = math.fsum(x / scale for x in w) + own / scale
    need = (1.0 - alpha) * total - _ROUNDING * total
    reached = 0.0
    for score, weight in sorted(zip(s, w, strict=True)):
        reached += weight / scale
        if weight > 0.0 and reached >= need:
            return score
    return math.inf


def _widen(point: float | tuple[float, float], margin: float) -> PredictionInterval:
    low, high = point if isinstance(point, tuple) else (point, point)
    low, high = float(low), float(high)
    if not math.isfinite(low) or not math.isfinite(high):
        raise ValueError("the forecast must be finite")
    if high < low:
        raise ValueError("the forecast's upper quantile must be at least its lower one")
    if margin == -math.inf:
        return _EMPTY
    return PredictionInterval(low - margin, high + margin)


def interval(
    point: float | tuple[float, float], scores: Sequence[float], alpha_t: float
) -> PredictionInterval:
    """The prediction interval at ``alpha_t`` from past nonconformity ``scores``.

    ``point`` is a point forecast, with scores ``|y - forecast|``, or a
    ``(lower, upper)`` pair of forecast quantiles, with scores
    ``max(lower - y, y - upper)`` (:func:`quantile_nonconformity`), which may
    be negative and then narrow the pair. The scores must come from outcomes
    already known when the forecast is made.

    ``alpha_t <= 0`` gives the whole line and ``alpha_t >= 1`` the empty set.
    With ``alpha_t`` from :class:`AciState` or :class:`ConformalPidState` the
    coverage is right on long-run average, not per stock and not in a crisis.
    """
    return _widen(point, conformal_quantile(scores, alpha_t))


def weighted_conformal_interval(
    point: float | tuple[float, float],
    scores: Sequence[float],
    weights: Sequence[float],
    alpha: float,
    *,
    test_weight: float | None = None,
) -> PredictionInterval:
    """:func:`interval` with :func:`weighted_conformal_quantile` (its limits apply)."""
    return _widen(
        point, weighted_conformal_quantile(scores, weights, alpha, test_weight=test_weight)
    )


def quantile_nonconformity(outcome: float, lower: float, upper: float) -> float:
    """``max(lower - y, y - upper)``: how far ``y`` is outside the pair, negative inside."""
    y, low, high = as_floats([outcome, lower, upper], name="outcome, lower, upper")
    if high < low:
        raise ValueError("upper must be at least lower")
    return max(low - y, y - high)
