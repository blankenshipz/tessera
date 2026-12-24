"""Adaptive conformal ranges for live forecasts, using only outcomes that have matured.

**Method.** Adaptive conformal inference (Gibbs and Candès 2021) on the miss level ``alpha_t``,
with :class:`tessera_stats.conformal.AciState`. After each matured step (defined below)::

    alpha_{t+1} = alpha_t + gamma (alpha - miss_t)

where ``miss_t`` is the share of its names outside the range *issued* for them. The range issued at
``alpha_t`` runs from the forecast's own ``alpha_t / 2`` quantile to its ``1 - alpha_t / 2``
quantile. Between levels of the grid the quantile is linear. Beyond the 0.01 and 0.99 levels it
follows the exponential tail that ``surprise`` fits through the two outermost quantiles, and the
range is marked ``extrapolated``. The level acts on each name's own distribution, so names of
different volatility need no common scale.

``alpha_t`` and a miss mean what they do in
:func:`~tessera_trading_forecast.surprise.recalibrate`, with one exception. An outcome exactly on
several equal quantiles is inside a range that ends there, while ``recalibrate`` uses the middle of
the levels they span and can count it as a miss.

**Maturity.** :func:`calibrate_ranges` is a replay. The level in force at a time uses exactly the
outcomes with ``known_at`` at or before it. One *step* is the outcomes of one forecast ``as_of``
that became known together, and steps are applied once each, by ``known_at`` then ``as_of``. Over
several sessions an outcome matures after later ranges were issued: it is still judged on the
range issued at its own ``as_of``, at the level known then. Names of one ``as_of`` that become
known at different times are separate steps, and every step moves the level equally whatever its
size.

**Bounds.** ``alpha_t`` is not clipped, as clipping breaks the guarantee. At or below 0 the range
is the whole line and at or above 1 it is empty, and both are reported as such.

**Demotion.** Repeated or sustained misses of the issued ranges set a flag with its reasons and
counts (:class:`DemotionRule`). It counts *cross-sections*, not steps: all matured names of one
forecast ``as_of`` are pooled, however many steps they arrived in, and cross-sections are ordered by
``as_of``. One that has only partly matured is judged on the names known so far, so its miss
fraction, and the flag, can change as the rest arrive. The flag is recomputed each time and clears
on its own once the conditions no longer hold; ``last_flagged_at`` keeps the trace. Its history is
evaluated once per ``known_at``, after every outcome known then. The flag only reports. Because the
ranges adapt, a poor forecast can regain coverage by wide ranges alone: read the effective level and
the unadjusted miss rate as well.

**Limits.** The guarantee is long-run average coverage only, over steps: not per stock, not per
day and not in a crisis. It assumes these ranges were the ones issued and that every outcome is
eventually supplied with an honest ``known_at``. Forecasts that never get an outcome (a delisted
name, say) stay in ``pending`` and are not judged.
"""

from __future__ import annotations

import math
from bisect import bisect_left, bisect_right, insort
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from itertools import groupby
from typing import Any

from tessera_stats.conformal import AciState, PredictionInterval

from .records import QUANTILE_LEVELS, ForecastFile, ForecastRecordError, ForecastRow, parse_utc
from .surprise import Outcome

CALIBRATION_FORMAT = "tessera-trading-live-ranges-v1"

MISS_STREAK = "miss_streak"
WINDOW_MISS_RATE = "window_miss_rate"

_WHOLE_LINE = PredictionInterval(-math.inf, math.inf)
_EMPTY = PredictionInterval(math.inf, -math.inf)


class CalibrationError(ValueError):
    """Forecasts or outcomes that cannot be calibrated on, with a stable ``code``."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class RangeForecast:
    """One name's forecast distribution, on the levels of :data:`QUANTILE_LEVELS`."""

    as_of: str
    instrument: str
    target: str
    horizon: int
    quantiles: tuple[float, ...]

    def __post_init__(self) -> None:
        # One throwaway row applies the record format's checks to the four key fields.
        ForecastRow(
            self.as_of, self.instrument, self.target, self.horizon, "rank_score", "score", 0.0
        )
        object.__setattr__(self, "quantiles", _grid(self.quantiles, self.instrument))


def _grid(quantiles: Sequence[float], where: str) -> tuple[float, ...]:
    values = tuple(float(value) + 0.0 for value in quantiles)  # -0.0 becomes 0.0
    if len(values) != len(QUANTILE_LEVELS):
        raise ForecastRecordError(
            "quantile_grid_incomplete", f"{where}: {len(QUANTILE_LEVELS)} values are required"
        )
    if not all(math.isfinite(value) for value in values):
        raise ForecastRecordError("value_invalid", f"{where}: a forecast value must be finite")
    if any(b < a for a, b in zip(values, values[1:], strict=False)):
        raise ForecastRecordError(
            "quantile_crossing", f"{where}: an upper quantile is below a lower one"
        )
    return values


def range_forecasts(forecast: ForecastFile, target: str, horizon: int) -> list[RangeForecast]:
    """The quantile forecasts of one target and horizon in a forecast file."""
    return [
        RangeForecast(forecast.as_of, name, target, horizon, values)
        for name, values in forecast.quantiles(target, horizon).items()
    ]


def range_at(quantiles: Sequence[float], level: float) -> tuple[PredictionInterval, bool]:
    """``(range, extrapolated)`` at miss level ``level`` of one forecast distribution.

    The whole line at ``level <= 0`` and the empty set at ``level >= 1``. When the two outermost
    quantiles are equal the tail has no width, so the range cannot grow past them until ``level``
    reaches 0. A forecast with all quantiles equal is a single point at every level between.
    """
    if not math.isfinite(level):
        raise ValueError("level must be finite")
    return _range(_grid(quantiles, "quantiles"), level)


def _range(values: Sequence[float], level: float) -> tuple[PredictionInterval, bool]:
    if level >= 1.0:
        return _EMPTY, False
    tail = level / 2.0
    if tail <= 0.0:
        return _WHOLE_LINE, False
    # The grid is symmetric around 0.5, so the upper end is the lower end of the mirror image.
    low = _lower_end(values, tail)
    high = -_lower_end([-value for value in reversed(values)], tail)
    return PredictionInterval(low + 0.0, high + 0.0), tail < QUANTILE_LEVELS[0]


def _lower_end(values: Sequence[float], tail: float) -> float:
    """The quantile at ``tail``, which is in (0, 0.5)."""
    levels = QUANTILE_LEVELS
    if tail < levels[0]:
        # The inverse of the tail in ``surprise.pit_from_quantiles``.
        gap = values[1] - values[0]
        reach = math.log(levels[0] / tail) / math.log(levels[1] / levels[0])
        return values[0] - gap * reach
    right = bisect_left(levels, tail)
    if levels[right] == tail:
        return values[right]
    share = (tail - levels[right - 1]) / (levels[right] - levels[right - 1])
    # Rounding must not carry it past the quantile it lies below.
    return min(values[right - 1] + share * (values[right] - values[right - 1]), values[right])


@dataclass(frozen=True)
class DemotionRule:
    """When repeated misses of the issued ranges raise the flag.

    Every count is in cross-sections: the matured names of one forecast ``as_of``, pooled however
    they arrived, with the latest ``as_of`` last. One counts as soon as its first name matures.

    * ``miss_streak``: the last ``streak`` cross-sections each had at least ``step_miss_fraction``
      of their matured names outside. With one name that is ``streak`` misses in a row.
    * ``window_miss_rate``: the mean miss fraction of the last ``window`` cross-sections is more
      than ``margin`` above the target, judged once there are ``min_steps``. Names weigh equally
      within a cross-section, and cross-sections weigh equally whatever their size.

    The defaults are conventions, not tests with a stated error rate. Outcomes over several sessions
    overlap, so their misses cluster and the flag rises more easily by chance.
    """

    streak: int = 4
    step_miss_fraction: float = 0.5
    window: int = 60
    margin: float = 0.1
    min_steps: int = 40

    def __post_init__(self) -> None:
        for name in ("streak", "window", "min_steps"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive whole number")
        if self.min_steps > self.window:
            raise ValueError("min_steps cannot be more than window")
        if not 0.0 < self.step_miss_fraction <= 1.0:
            raise ValueError("step_miss_fraction must be in (0, 1]")
        if not 0.0 <= self.margin < 1.0:
            raise ValueError("margin must be in [0, 1)")

    def as_dict(self) -> dict[str, Any]:
        return {
            "streak": self.streak,
            "step_miss_fraction": self.step_miss_fraction,
            "window": self.window,
            "margin": self.margin,
            "min_steps": self.min_steps,
        }


@dataclass(frozen=True)
class CalibrationStep:
    """The outcomes of one ``as_of`` that became known together, and the update they caused."""

    known_at: str
    as_of: str
    #: The miss level the judged ranges were issued at.
    issued_level: float
    names: int
    misses: int
    #: Misses of the forecast's own range at the target level, for comparison only.
    nominal_misses: int
    level_after: float
    #: Demotion reasons that held at ``known_at``, once every outcome known then was applied. Steps
    #: with the same ``known_at`` therefore have the same reasons.
    reasons: tuple[str, ...]

    @property
    def miss_fraction(self) -> float:
        return self.misses / self.names

    def as_dict(self) -> dict[str, Any]:
        return {
            "known_at": self.known_at,
            "as_of": self.as_of,
            "issued_level": self.issued_level,
            "names": self.names,
            "misses": self.misses,
            "nominal_misses": self.nominal_misses,
            "level_after": self.level_after,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True)
class AdjustedRange:
    """The range issued for one name at the calibration's ``as_of``."""

    instrument: str
    interval: PredictionInterval
    #: The forecast's own range at the target level.
    nominal: PredictionInterval
    extrapolated: bool

    @property
    def kind(self) -> str:
        """``bounded``, ``unbounded`` (the whole line) or ``empty``."""
        if self.interval.is_empty:
            return "empty"
        ends = (self.interval.lower, self.interval.upper)
        return "bounded" if all(math.isfinite(end) for end in ends) else "unbounded"

    def as_dict(self) -> dict[str, Any]:
        """JSON form: an end that is not finite is null, and ``kind`` says why."""

        def end(value: float) -> float | None:
            return value if math.isfinite(value) else None

        return {
            "instrument": self.instrument,
            "kind": self.kind,
            "lower": end(self.interval.lower),
            "upper": end(self.interval.upper),
            "nominal_lower": end(self.nominal.lower),
            "nominal_upper": end(self.nominal.upper),
            "extrapolated": self.extrapolated,
        }


@dataclass(frozen=True)
class Demotion:
    """Whether the forecast should be demoted now, and the evidence."""

    flagged: bool
    #: :data:`MISS_STREAK`, :data:`WINDOW_MISS_RATE`, both or none.
    reasons: tuple[str, ...]
    detail: str
    #: Latest cross-sections in a row with at least ``step_miss_fraction`` of their matured names
    #: outside.
    streak: int
    #: Mean miss fraction of the last ``window_steps`` cross-sections; ``None`` before the first.
    window_miss_rate: float | None
    #: Cross-sections in the window, at most the rule's ``window``.
    window_steps: int
    effective_level: float
    #: The ``known_at`` at which the flag that holds now was raised.
    since: str | None
    #: The last ``known_at`` at which the flag held, also when it has cleared.
    last_flagged_at: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "flagged": self.flagged,
            "reasons": list(self.reasons),
            "detail": self.detail,
            "streak": self.streak,
            "window_miss_rate": self.window_miss_rate,
            "window_steps": self.window_steps,
            "effective_level": self.effective_level,
            "since": self.since,
            "last_flagged_at": self.last_flagged_at,
        }


@dataclass(frozen=True)
class LiveCalibration:
    """The adjusted ranges of one target and horizon at ``as_of``, and how they came about."""

    as_of: str
    target: str
    horizon: int
    alpha: float
    gamma: float
    rule: DemotionRule
    #: ``alpha_t`` after every matured step; ``alpha`` when nothing has matured. It may be outside
    #: [0, 1].
    effective_level: float
    #: Ranges for the forecasts made at exactly ``as_of``, by instrument. Empty when there are none.
    ranges: tuple[AdjustedRange, ...]
    steps: tuple[CalibrationStep, ...]
    demotion: Demotion
    #: Forecasts up to ``as_of`` without a matured outcome, as (as_of, instrument).
    pending: tuple[tuple[str, str], ...]
    #: Outcomes supplied but known only after ``as_of``. Counted, never used.
    immature_excluded: int
    #: Forecasts supplied but made after ``as_of``. Counted, never used.
    later_forecasts_excluded: int
    #: The most steps applied between issuing a range and judging it.
    max_delay_steps: int

    @property
    def matured(self) -> int:
        """Outcomes applied, each exactly once."""
        return sum(step.names for step in self.steps)

    @property
    def miss_rate(self) -> float | None:
        """Mean over steps of the miss fraction of the issued ranges.

        The guarantee is about this rate. ``demotion.window_miss_rate`` averages cross-sections.
        """
        return _rate([step.miss_fraction for step in self.steps])

    @property
    def nominal_miss_rate(self) -> float | None:
        """The same for the unadjusted ranges."""
        return _rate([step.nominal_misses / step.names for step in self.steps])

    @property
    def miss_rate_bound(self) -> float | None:
        """Largest possible ``|miss_rate - alpha|`` after the steps so far, for any outcomes.

        With ``D = max_delay_steps``, a range judged now was issued at a level at most ``gamma D``
        away from today's. So ``alpha_t`` stays within ``gamma (D + 1)`` of [0, 1], where without
        a delay it stays within ``gamma``.
        """
        if not self.steps:
            return None
        reach = max(self.alpha, 1.0 - self.alpha) + self.gamma * (self.max_delay_steps + 1)
        return reach / (self.gamma * len(self.steps))

    def as_dict(self) -> dict[str, Any]:
        return {
            "format": CALIBRATION_FORMAT,
            "as_of": self.as_of,
            "target": self.target,
            "horizon": self.horizon,
            "alpha": self.alpha,
            "gamma": self.gamma,
            "rule": self.rule.as_dict(),
            "effective_level": self.effective_level,
            "adjusted": bool(self.steps),
            "miss_rate": self.miss_rate,
            "nominal_miss_rate": self.nominal_miss_rate,
            "miss_rate_bound": self.miss_rate_bound,
            "matured": self.matured,
            "immature_excluded": self.immature_excluded,
            "later_forecasts_excluded": self.later_forecasts_excluded,
            "max_delay_steps": self.max_delay_steps,
            "demotion": self.demotion.as_dict(),
            "ranges": [row.as_dict() for row in self.ranges],
            "pending": [{"as_of": as_of, "instrument": name} for as_of, name in self.pending],
            "steps": [step.as_dict() for step in self.steps],
        }


def _rate(fractions: Sequence[float]) -> float | None:
    return math.fsum(fractions) / len(fractions) if fractions else None


def _judge(
    steps: Sequence[CalibrationStep], alpha: float, level: float, rule: DemotionRule
) -> tuple[tuple[CalibrationStep, ...], Demotion]:
    """The steps with their reasons, and the demotion after the last of them.

    Outcomes are pooled by forecast time. The rule is evaluated once per ``known_at``, after all
    outcomes known then, so every state in the history is one that a run at that time reports.
    """
    counts: dict[str, tuple[int, int]] = {}  # names and misses by forecast time
    order: list[str] = []  # the forecast times, sorted
    judged: list[CalibrationStep] = []
    reasons: tuple[str, ...] = ()
    recent: list[float] = []
    streak = 0
    since = last = None

    def fraction(made_at: str) -> float:
        names, misses = counts[made_at]
        return misses / names

    for known_at, group in groupby(steps, key=lambda step: step.known_at):
        together = list(group)
        for step in together:
            if step.as_of not in counts:
                insort(order, step.as_of)
            names, misses = counts.get(step.as_of, (0, 0))
            counts[step.as_of] = (names + step.names, misses + step.misses)
        recent = [fraction(made_at) for made_at in order[-rule.window :]]
        streak = 0
        for made_at in reversed(order):
            if fraction(made_at) < rule.step_miss_fraction:
                break
            streak += 1
        found = []
        if streak >= rule.streak:
            found.append(MISS_STREAK)
        if len(recent) >= rule.min_steps and _rate(recent) > alpha + rule.margin:
            found.append(WINDOW_MISS_RATE)
        reasons = tuple(found)
        if reasons:
            last = known_at
            since = since or known_at
        else:
            since = None
        judged.extend(replace(step, reasons=reasons) for step in together)

    parts = []
    if MISS_STREAK in reasons:
        parts.append(
            f"{streak} cross-sections in a row had at least {rule.step_miss_fraction:g} of their "
            f"matured names outside the issued range (limit {rule.streak})"
        )
    if WINDOW_MISS_RATE in reasons:
        parts.append(
            f"mean miss fraction {_rate(recent):.4f} over the last {len(recent)} cross-sections, "
            f"above {alpha + rule.margin:.4f}"
        )
    if not steps:
        parts.append("no matured outcome yet")
    elif not reasons:
        parts.append("no demotion condition holds")
    return tuple(judged), Demotion(
        flagged=bool(reasons),
        reasons=reasons,
        detail="; ".join(parts),
        streak=streak,
        window_miss_rate=_rate(recent),
        window_steps=len(recent),
        effective_level=level,
        since=since,
        last_flagged_at=last,
    )


def calibrate_ranges(
    forecasts: Iterable[RangeForecast],
    outcomes: Iterable[Outcome],
    *,
    as_of: str,
    alpha: float = 0.1,
    gamma: float = 0.01,
    rule: DemotionRule | None = None,
) -> LiveCalibration:
    """Replay the matured history and issue the ranges of the forecasts made at ``as_of``.

    Pass the whole history of one target and horizon each time, in any order; names share one
    level, so pass a single name's history to calibrate it alone. ``alpha`` is the target miss rate
    and ``gamma`` the step size: larger adapts faster and makes the ranges less steady. Changing
    ``alpha``, ``gamma`` or the history replays ranges that were not the ones issued.

    Only forecasts made at exactly ``as_of`` get a range. If none was, for example because ``as_of``
    is later than the latest forecast, ``ranges`` is empty and that is not an error: the level and
    the demotion are still those at ``as_of``.

    Refused with :class:`CalibrationError`: more than one target or horizon, a repeated forecast
    or matured outcome, and a matured outcome that has no forecast or was known when it was made.
    """
    now = parse_utc(as_of, "as_of")
    rule = DemotionRule() if rule is None else rule
    state = AciState(target_alpha=alpha, gamma=gamma)
    target_level = state.target_alpha
    if rule.step_miss_fraction <= target_level:
        raise ValueError("step_miss_fraction must be above alpha")
    if target_level + rule.margin >= 1.0:
        raise ValueError("alpha plus margin must be below 1")
    given, results = list(forecasts), list(outcomes)
    if not given:
        raise CalibrationError("no_forecasts", "at least one forecast is required")
    heads = {(item.target, item.horizon) for item in (*given, *results)}
    if len(heads) > 1:
        raise CalibrationError("mixed_heads", f"one target and horizon at a time, got {len(heads)}")
    ((target, horizon),) = heads

    # Times share one fixed-width UTC form, so text order is time order.
    issued: dict[tuple[str, str], tuple[float, ...]] = {}
    for item in given:
        if item.as_of > as_of:
            continue
        key = (item.as_of, item.instrument)
        if key in issued:
            raise CalibrationError(
                "duplicate_forecast", f"{item.instrument} has two forecasts as of {item.as_of}"
            )
        issued[key] = item.quantiles

    matured: dict[tuple[str, str], Outcome] = {}
    for item in results:
        if parse_utc(item.known_at, "known_at") > now:
            continue
        key = (item.as_of, item.instrument)
        where = f"{item.instrument} as of {item.as_of}"
        if key in matured:
            raise CalibrationError("duplicate_outcome", f"{where} has two outcomes")
        if item.known_at <= item.as_of:
            raise CalibrationError(
                "outcome_known_at_forecast", f"{where}: the outcome was known at {item.known_at}"
            )
        if key not in issued:
            raise CalibrationError("no_forecast", f"{where} has an outcome but no forecast")
        matured[key] = item

    groups: dict[tuple[str, str], list[Outcome]] = {}
    for item in sorted(matured.values(), key=lambda o: (o.known_at, o.as_of, o.instrument)):
        groups.setdefault((item.known_at, item.as_of), []).append(item)

    known_times = [known_at for known_at, _ in groups]
    levels = [state.alpha_t]  # levels[k] is in force once k steps are known
    steps: list[CalibrationStep] = []
    delay = 0
    for (known_at, made_at), members in groups.items():
        # Every step known by made_at precedes this one, so its level has been computed.
        in_force = bisect_right(known_times, made_at)
        delay = max(delay, len(steps) - in_force)
        level = levels[in_force]
        misses = nominal_misses = 0
        for item in members:
            quantiles = issued[(made_at, item.instrument)]
            misses += not _range(quantiles, level)[0].covers(item.value)
            nominal_misses += not _range(quantiles, target_level)[0].covers(item.value)
        levels.append(state.update(misses / len(members)))
        steps.append(
            CalibrationStep(
                known_at=known_at,
                as_of=made_at,
                issued_level=level,
                names=len(members),
                misses=misses,
                nominal_misses=nominal_misses,
                level_after=levels[-1],
                reasons=(),
            )
        )

    judged, demotion = _judge(steps, target_level, levels[-1], rule)
    ranges = []
    for made_at, name in sorted(issued):
        if made_at == as_of:
            interval, extrapolated = _range(issued[(made_at, name)], levels[-1])
            nominal = _range(issued[(made_at, name)], target_level)[0]
            ranges.append(AdjustedRange(name, interval, nominal, extrapolated))
    return LiveCalibration(
        as_of=as_of,
        target=target,
        horizon=horizon,
        alpha=target_level,
        gamma=state.gamma,
        rule=rule,
        effective_level=levels[-1],
        ranges=tuple(ranges),
        steps=judged,
        demotion=demotion,
        pending=tuple(sorted(set(issued) - set(matured))),
        immature_excluded=len(results) - len(matured),
        later_forecasts_excluded=len(given) - len(issued),
        max_delay_steps=delay,
    )
