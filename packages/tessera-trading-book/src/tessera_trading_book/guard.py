"""The risk guard: prices, positions and fixed limits in, equal or smaller positions out.

It knows nothing about any model. No function here takes a predicted value and the module
imports nothing that makes one, so a broken model cannot talk the guard out of a cut.

The guard only cuts. Against what it is given (the plan's weights, or between plans the current
ones) no weight rises and no name is opened. Position, gross and price-shock limits get the
smallest trim that meets them. A drawdown or one-period loss cannot be undone by a trim, so it
triggers the fallback: ``hold`` blocks every buy while the breach lasts, ``wind_down`` cuts gross
on a schedule fixed in advance and, once started, runs until the caller starts a new
``GuardState``. A name without a price cannot be traded, so it is not trimmed, only barred from
growing, and any breach that leaves is reported in ``unresolved``, as is the gross a wind-down
could not cut.

Prices must be adjusted for splits and distributions; a raw price would show a split as a crash.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum

from ._canon import (
    WEIGHT_TOLERANCE,
    FrozenDict,
    book_weights,
    capped_sum,
    number,
    numbers,
    session,
    symbols,
)
from .weights import portfolio_return


class FallbackMode(StrEnum):
    HOLD = "hold"
    WIND_DOWN = "wind_down"


@dataclass(frozen=True)
class WindDownSchedule:
    """Fractions of the starting gross to hold at each step. They never rise and end at 0."""

    fractions: tuple[float, ...]

    def __post_init__(self) -> None:
        steps = tuple(number(f, "wind-down fraction", low=0.0, high=1.0) for f in self.fractions)
        if not steps or steps[-1] != 0.0:
            raise ValueError("a wind-down schedule must end at 0")
        if any(later > earlier for earlier, later in zip(steps, steps[1:], strict=False)):
            raise ValueError("a wind-down schedule may not rise")
        object.__setattr__(self, "fractions", steps)

    @classmethod
    def linear(cls, steps: int) -> WindDownSchedule:
        """Equal cuts that reach 0 at the last of ``steps``."""
        if type(steps) is not int or steps < 1:
            raise ValueError("steps must be a whole number, at least 1")
        return cls(tuple((steps - step) / steps for step in range(1, steps + 1)))

    def fraction_at(self, step: int) -> float:
        """The fraction at a zero-based step; 0 after the last."""
        return self.fractions[step] if step < len(self.fractions) else 0.0


def wind_down_weights(
    weights: Mapping[str, float],
    start_gross: float,
    fraction: float,
    *,
    untradable: Iterable[str] = (),
) -> FrozenDict:
    """Scale tradable names down until gross is at most ``start_gross * fraction``."""
    return _cut_gross(
        book_weights(weights, "weights"),
        number(start_gross, "start_gross", low=0.0) * number(fraction, "fraction", low=0.0),
        symbols(untradable, "untradable"),
    )


def _cut_gross(weights: Mapping[str, float], cap: float, fixed: frozenset[str]) -> FrozenDict:
    if math.fsum(weights.values()) <= cap + WEIGHT_TOLERANCE:
        return FrozenDict(weights)
    free = {s: w for s, w in weights.items() if s not in fixed}
    room = max(0.0, cap - math.fsum(w for s, w in weights.items() if s in fixed))
    movable = math.fsum(free.values())
    if movable <= room:
        return FrozenDict(weights)
    scale = room / movable
    scaled = capped_sum({s: w * scale for s, w in free.items()}, room) if scale > 0.0 else {}
    return FrozenDict({s: scaled.get(s, 0.0) if s in free else w for s, w in weights.items()})


@dataclass(frozen=True)
class GuardLimits:
    """Fixed before the period; each is optional and none has a default value. A name whose price
    moved by more than ``max_price_shock`` either way may weigh at most ``shock_max_weight``. A
    name with no earlier price, such as a new listing, has no move to test."""

    max_position_weight: float | None = None
    max_gross: float | None = None
    max_drawdown: float | None = None
    max_period_loss: float | None = None
    max_price_shock: float | None = None
    shock_max_weight: float | None = None
    fallback_mode: FallbackMode = FallbackMode.HOLD
    wind_down: WindDownSchedule | None = None

    def __post_init__(self) -> None:
        for name in (
            "max_position_weight",
            "max_gross",
            "max_drawdown",
            "max_period_loss",
            "shock_max_weight",
        ):
            if getattr(self, name) is not None:
                object.__setattr__(self, name, number(getattr(self, name), name, low=0.0, high=1.0))
        if self.max_price_shock is not None:
            shock = number(self.max_price_shock, "max_price_shock", above=0.0)
            object.__setattr__(self, "max_price_shock", shock)
        if (self.max_price_shock is None) != (self.shock_max_weight is None):
            raise ValueError("max_price_shock and shock_max_weight go together")
        object.__setattr__(self, "fallback_mode", FallbackMode(self.fallback_mode))
        if (self.fallback_mode is FallbackMode.WIND_DOWN) != (self.wind_down is not None):
            raise ValueError("a wind_down schedule goes with fallback_mode wind_down only")


@dataclass(frozen=True)
class GuardState:
    """The book's value as the guard marks it, before trading cost, and a running wind-down."""

    nav: float = 1.0
    peak_nav: float = 1.0
    last_return: float = 0.0
    wind_down_step: int = 0
    wind_down_period: str | None = None
    wind_down_start_gross: float | None = None

    @property
    def drawdown(self) -> float:
        return 1.0 - self.nav / self.peak_nav


@dataclass(frozen=True)
class InterventionRecord:
    """One thing the guard did. A ``hold`` that found no buy to block has no trims."""

    period: str
    reason: str
    pre_weights: FrozenDict
    post_weights: FrozenDict
    trim_amounts: FrozenDict
    fallback_mode: FallbackMode | None  # set when the fallback acted, not for a trim


@dataclass(frozen=True)
class GuardOutput:
    period: str
    weights: FrozenDict
    interventions: tuple[InterventionRecord, ...]
    # limit -> value still over it; ``wind_down_shortfall`` -> gross above the schedule's target
    unresolved: FrozenDict = field(default_factory=FrozenDict)


def price_moves(
    names: Iterable[str],
    previous_prices: Mapping[str, float],
    prices: Mapping[str, float | None],
) -> FrozenDict:
    """Each name's return between two price sets. A name without a price now has not moved yet:
    its whole move shows when it prices again against the last price it had."""
    moves = {}
    for name in sorted(symbols(names, "names")):
        now = prices.get(name)
        if now is None:
            moves[name] = 0.0
            continue
        if name not in previous_prices:
            raise ValueError(f"no previous price for {name!r}")
        before = number(previous_prices[name], f"previous price of {name!r}", above=0.0)
        moves[name] = number(now, f"price of {name!r}", low=0.0) / before - 1.0
    return FrozenDict(moves)


def mark_positions(
    state: GuardState,
    positions: Mapping[str, float],
    previous_prices: Mapping[str, float],
    prices: Mapping[str, float | None],
) -> GuardState:
    """Mark the positions held between two price sets. Call it once a period, before trading."""
    gained = portfolio_return(positions, price_moves(positions, previous_prices, prices))
    nav = state.nav * (1.0 + gained)
    return replace(state, nav=nav, peak_nav=max(state.peak_nav, nav), last_return=gained)


def apply_guard(
    *,
    period: str,
    positions: Mapping[str, float],
    prices: Mapping[str, float | None],
    previous_prices: Mapping[str, float],
    limits: GuardLimits,
    state: GuardState,
    proposed: Mapping[str, float] | None = None,
) -> tuple[GuardOutput, GuardState]:
    """Check ``proposed`` (a plan's weights) or, between plans, ``positions`` themselves.

    ``positions`` are the current weights. The state is returned unchanged unless a wind-down is
    running, which moves one step each period however often the guard is called in it."""
    session(period)
    held = book_weights(positions, "positions")
    weights = held if proposed is None else book_weights(proposed, "proposed weights")
    records: list[InterventionRecord] = []

    def step_to(after: Mapping[str, float], reason: str, mode: FallbackMode | None = None) -> None:
        nonlocal weights
        after = book_weights(after, "guarded weights")
        trims = {s: w - after.get(s, 0.0) for s, w in weights.items() if after.get(s, 0.0) != w}
        if any(cut < 0.0 for cut in trims.values()) or not after.keys() <= weights.keys():
            raise AssertionError("the guard may only cut exposure")
        if trims or mode is not None:
            records.append(
                InterventionRecord(
                    period, reason, weights, after, numbers(trims, "trim amounts"), mode
                )
            )
        weights = after

    def without_buys() -> dict[str, float]:
        return {s: min(w, held.get(s, 0.0)) for s, w in weights.items()}

    untradable = frozenset(s for s in {*weights, *held} if prices.get(s) is None)
    if untradable:
        capped = without_buys()
        step_to({s: capped[s] if s in untradable else w for s, w in weights.items()}, "unpriced")

    shocked = set()
    if limits.max_price_shock is not None:
        moves = price_moves(
            {s for s in weights if s in previous_prices and s not in untradable},
            previous_prices,
            prices,
        )
        shocked = {s for s, move in moves.items() if abs(move) > limits.max_price_shock}

    wind_down_gross = None
    causes = []
    if limits.max_drawdown is not None and state.drawdown > limits.max_drawdown:
        causes.append("max_drawdown")
    if limits.max_period_loss is not None and -state.last_return > limits.max_period_loss:
        causes.append("max_period_loss")
    if state.wind_down_period is not None or (causes and limits.wind_down is not None):
        if limits.wind_down is None:
            raise ValueError("a wind-down is running but the limits have no schedule")
        if state.wind_down_period is None:
            start = math.fsum(held.values())
            state = replace(state, wind_down_period=period, wind_down_start_gross=start)
        elif state.wind_down_period != period:
            state = replace(state, wind_down_period=period, wind_down_step=state.wind_down_step + 1)
        start = state.wind_down_start_gross or 0.0
        fraction = limits.wind_down.fraction_at(state.wind_down_step)
        wind_down_gross = start * fraction
        after = wind_down_weights(without_buys(), start, fraction, untradable=untradable)
        step_to(after, "+".join(causes) or "wind_down_running", FallbackMode.WIND_DOWN)
    elif causes:
        step_to(without_buys(), "+".join(causes), FallbackMode.HOLD)

    if limits.shock_max_weight is not None and shocked:
        cap = limits.shock_max_weight
        step_to({s: min(w, cap) if s in shocked else w for s, w in weights.items()}, "price_shock")
    if limits.max_position_weight is not None:
        cap = limits.max_position_weight
        step_to(
            {s: w if s in untradable else min(w, cap) for s, w in weights.items()},
            "max_position_weight",
        )
    if limits.max_gross is not None:
        step_to(_cut_gross(weights, limits.max_gross, untradable), "max_gross")

    unresolved = {}
    largest = max(weights.values(), default=0.0)
    if limits.max_position_weight is not None and largest > limits.max_position_weight:
        unresolved["max_position_weight"] = largest
    gross = math.fsum(weights.values())
    if limits.max_gross is not None and gross > limits.max_gross + WEIGHT_TOLERANCE:
        unresolved["max_gross"] = gross
    if wind_down_gross is not None and gross > wind_down_gross + WEIGHT_TOLERANCE:
        unresolved["wind_down_shortfall"] = gross - wind_down_gross
    return GuardOutput(period, weights, tuple(records), FrozenDict(unresolved)), state
