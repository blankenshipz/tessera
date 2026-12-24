"""Flat cost, square-root impact, ADV participation, capacity curves and break-even cost.

Units. Weights are fractions of NAV, ``capital_usd`` is that NAV in dollars and ``adv_usd`` is a
name's average daily dollar volume. ``sigma`` is a name's return volatility over the trading
horizon as a fraction (0.02 is 2%), and ``impact_coeff`` is a pure number, so
``impact_coeff * sigma * sqrt(participation)`` is a return and 10,000 times it is basis points of
the notional traded. The coefficient is an input: nothing here estimates it.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from tessera_trading.turnover import (
    BPS,
    CostBasis,
    TurnoverConvention,
    check_cost_declaration,
    required_bps_per_turn,
    turnover_cost,
)

from ._canon import FrozenDict, number, numbers


def flat_cost(
    turnover: float,
    convention: TurnoverConvention | str,
    bps_per_side: float,
    *,
    declared_bps_per_turn: float | None = None,
) -> float:
    """The return charged for a period at ``bps_per_side`` on each buy and each sell. With a
    declared ``bps_per_turn``, refuse one that would charge something else."""
    per_turn = required_bps_per_turn(bps_per_side, CostBasis.PER_SIDE, convention)
    if declared_bps_per_turn is not None:
        per_turn = check_cost_declaration(
            convention=convention,
            basis=CostBasis.PER_SIDE,
            quoted_bps=bps_per_side,
            bps_per_turn=declared_bps_per_turn,
        )
    return turnover_cost(turnover, per_turn)


def participation(
    changes: Mapping[str, float], capital_usd: float, adv_usd: Mapping[str, float]
) -> FrozenDict:
    """``|dw| * capital / ADV`` for each traded name. A traded name needs a positive ADV."""
    capital = number(capital_usd, "capital_usd", low=0.0)
    rates = {}
    for name, change in numbers(changes, "weight changes").items():
        if change == 0.0:
            continue
        if name not in adv_usd:
            raise ValueError(f"no ADV for traded name {name!r}")
        rates[name] = abs(change) * capital / number(adv_usd[name], f"ADV of {name!r}", above=0.0)
    return FrozenDict(rates)


def max_participation(
    changes: Mapping[str, float], capital_usd: float, adv_usd: Mapping[str, float]
) -> float:
    """One period of the ``max_participation`` series: 0 when nothing traded."""
    return max(participation(changes, capital_usd, adv_usd).values(), default=0.0)


def max_participation_series(
    changes: Sequence[Mapping[str, float]],
    capital_usd: float,
    adv_usd: Sequence[Mapping[str, float]],
) -> list[float]:
    return [
        max_participation(traded, capital_usd, adv)
        for traded, adv in zip(changes, adv_usd, strict=True)
    ]


def impact_bps(participation_rate: float, sigma: float, impact_coeff: float) -> float:
    """Square-root impact in basis points of the notional traded."""
    rate = number(participation_rate, "participation", low=0.0)
    sigma = number(sigma, "sigma", low=0.0)
    return number(impact_coeff, "impact_coeff", low=0.0) * sigma * math.sqrt(rate) * BPS


def impact_cost(
    changes: Mapping[str, float],
    capital_usd: float,
    adv_usd: Mapping[str, float],
    sigma: Mapping[str, float],
    impact_coeff: float,
) -> float:
    """A period's impact as a return on NAV: each trade's size times its impact."""
    parts = []
    for name, rate in participation(changes, capital_usd, adv_usd).items():
        if name not in sigma:
            raise ValueError(f"no volatility for traded name {name!r}")
        parts.append(abs(changes[name]) * impact_bps(rate, sigma[name], impact_coeff) / BPS)
    return math.fsum(parts)


@dataclass(frozen=True)
class CapacityPeriod:
    """One period's gross return and trades, with the market they traded in."""

    gross_return: float
    changes: Mapping[str, float]
    adv_usd: Mapping[str, float]
    sigma: Mapping[str, float]


@dataclass(frozen=True)
class CapacityPoint:
    """Per-period means at one capital level. ``breach_fraction`` is the share of periods whose
    largest participation is above the plan's rate."""

    capital_usd: float
    gross_return: float
    flat_cost: float
    impact_cost: float
    net_return: float
    max_participation: float
    breach_fraction: float


def capacity_curve(
    periods: Sequence[CapacityPeriod],
    capital_grid_usd: Sequence[float],
    *,
    impact_coeff: float,
    bps_per_side: float,
    max_participation_rate: float,
) -> tuple[CapacityPoint, ...]:
    """The same trades at each capital level: what grows is participation and so impact."""
    if not periods or not capital_grid_usd:
        raise ValueError("a capacity curve needs at least one period and one capital level")
    limit = number(max_participation_rate, "max_participation_rate", above=0.0)
    count = len(periods)
    gross = math.fsum(number(p.gross_return, "gross_return") for p in periods) / count
    traded = math.fsum(abs(change) for p in periods for change in p.changes.values())
    flat = flat_cost(traded, TurnoverConvention.SUM_ABS, bps_per_side) / count
    points = []
    for capital in capital_grid_usd:
        capital = number(capital, "capital_usd", above=0.0)
        rates = [max_participation(p.changes, capital, p.adv_usd) for p in periods]
        impact = (
            math.fsum(
                impact_cost(p.changes, capital, p.adv_usd, p.sigma, impact_coeff) for p in periods
            )
            / count
        )
        points.append(
            CapacityPoint(
                capital_usd=capital,
                gross_return=gross,
                flat_cost=flat,
                impact_cost=impact,
                net_return=gross - flat - impact,
                max_participation=max(rates),
                breach_fraction=sum(rate > limit for rate in rates) / count,
            )
        )
    return tuple(points)


@dataclass(frozen=True)
class BreakEven:
    """The flat cost at which the mean net return is zero. There is none, and both numbers are
    ``None``, when nothing traded or the book loses money before cost."""

    status: Literal["ok", "no_turnover", "negative_gross"]
    bps_per_turn: float | None
    bps_per_side: float | None


def break_even_cost(
    gross_returns: Sequence[float],
    turnover: Sequence[float],
    convention: TurnoverConvention | str,
) -> BreakEven:
    if len(gross_returns) != len(turnover) or not gross_returns:
        raise ValueError("break-even needs a gross return and a turnover for every period")
    gross = math.fsum(number(value, "gross return") for value in gross_returns)
    turned = math.fsum(number(value, "turnover", low=0.0) for value in turnover)
    if turned == 0.0:
        return BreakEven("no_turnover", None, None)
    if gross < 0.0:
        return BreakEven("negative_gross", None, None)
    per_turn = gross / turned * BPS
    # What one bps a side costs per turn is the number of sides in a turn.
    sides = required_bps_per_turn(1.0, CostBasis.PER_SIDE, convention)
    return BreakEven("ok", per_turn, per_turn / sides)
