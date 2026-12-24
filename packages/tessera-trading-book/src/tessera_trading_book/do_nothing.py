"""The do-nothing book: buy the benchmark once and hold it.

After the first purchase it never trades. Weights drift with returns, and a delisted name's
proceeds stay in cash. It is the floor for book metrics and the trivial rule a planner has to
beat.

Every book here is timed the same way: a period first earns the return of the weights held into
it, then pays for the trades made in it. The first period therefore earns nothing and pays for
building the book.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from tessera_trading.turnover import TurnoverConvention

from ._canon import FrozenDict, book_weights, digest, number, session, symbols
from .cost import flat_cost
from .legs import Legs, period_legs
from .weights import dollar_volume_weights, portfolio_return, pre_trade_weights


@dataclass(frozen=True)
class BookMetrics:
    """``return_ratio`` is mean over standard deviation (n - 1) per period, not annualized; None
    with fewer than two periods or no variation."""

    periods: int
    cumulative_net_return: float
    mean_gross_return: float
    mean_net_return: float
    net_volatility: float | None
    return_ratio: float | None
    max_drawdown: float
    mean_turnover: float
    total_cost: float


def book_metrics(
    gross_returns: Sequence[float], turnover: Sequence[float], costs: Sequence[float]
) -> BookMetrics:
    count = len(gross_returns)
    if not count or len(turnover) != count or len(costs) != count:
        raise ValueError("metrics need a gross return, turnover and cost for every period")
    net = [number(g, "gross return") - c for g, c in zip(gross_returns, costs, strict=True)]
    mean = math.fsum(net) / count
    value = peak = 1.0
    drawdown = 0.0
    for change in net:
        value *= 1.0 + change
        peak = max(peak, value)
        drawdown = max(drawdown, 1.0 - value / peak)
    volatility = ratio = None
    if count > 1:
        volatility = math.sqrt(math.fsum((x - mean) ** 2 for x in net) / (count - 1))
        ratio = mean / volatility if volatility > 1e-15 else None
    return BookMetrics(
        periods=count,
        cumulative_net_return=value - 1.0,
        mean_gross_return=math.fsum(gross_returns) / count,
        mean_net_return=mean,
        net_volatility=volatility,
        return_ratio=ratio,
        max_drawdown=drawdown,
        mean_turnover=math.fsum(turnover) / count,
        total_cost=math.fsum(costs),
    )


@dataclass(frozen=True)
class MarketPeriod:
    """Returns since the previous period, and names delisted (and paid out) in this one."""

    period: str
    returns: Mapping[str, float] = field(default_factory=FrozenDict)
    delisted: Iterable[str] = ()


@dataclass(frozen=True)
class DoNothingResult:
    periods: tuple[str, ...]
    weights: tuple[FrozenDict, ...]  # held out of each period
    gross_returns: tuple[float, ...]
    net_returns: tuple[float, ...]
    legs: tuple[Legs, ...]
    turnover: tuple[float, ...]
    costs: tuple[float, ...]
    metrics: BookMetrics

    def result_digest(self) -> str:
        return digest(self)


def benchmark_weights(trailing_dollar_volume: Mapping[str, float]) -> FrozenDict:
    """Dollar-volume weights over every name that has traded."""
    traded = {s for s, volume in trailing_dollar_volume.items() if volume > 0}
    return dollar_volume_weights(traded, trailing_dollar_volume)


def run_do_nothing(
    benchmark: Mapping[str, float],
    market: Sequence[MarketPeriod],
    *,
    cost_bps_per_side: float,
    convention: TurnoverConvention | str = TurnoverConvention.HALF_SUM,
) -> DoNothingResult:
    """Buy ``benchmark`` in the first period and hold. The first period's returns are not used:
    nothing was held into it."""
    if not market:
        raise ValueError("the do-nothing book needs at least one period")
    periods = tuple(session(step.period) for step in market)
    if any(later <= earlier for earlier, later in zip(periods, periods[1:], strict=False)):
        raise ValueError("periods must be in increasing order")
    held = book_weights(benchmark, "benchmark weights")
    books, gross, legs = [held], [0.0], [period_legs(None, held, convention)]
    for step in market[1:]:
        gross.append(portfolio_return(held, step.returns))
        held = pre_trade_weights(
            held, step.returns, "drifted_pre_trade", settled=symbols(step.delisted, "delisted")
        )
        books.append(held)
        legs.append(period_legs(held, held, convention))
    turnover = tuple(leg.turnover for leg in legs)
    costs = tuple(flat_cost(turned, convention, cost_bps_per_side) for turned in turnover)
    return DoNothingResult(
        periods=periods,
        weights=tuple(books),
        gross_returns=tuple(gross),
        net_returns=tuple(g - c for g, c in zip(gross, costs, strict=True)),
        legs=tuple(legs),
        turnover=turnover,
        costs=costs,
        metrics=book_metrics(gross, turnover, costs),
    )


@dataclass(frozen=True)
class FloorComparison:
    """A book against the floor on the same periods. Descriptive: it is not a test."""

    excess_net_returns: tuple[float, ...]
    mean_excess: float
    cumulative_excess: float  # difference of compounded net returns
    above_floor: bool


def compare_to_floor(
    net_returns: Sequence[float], floor_net_returns: Sequence[float]
) -> FloorComparison:
    if len(net_returns) != len(floor_net_returns) or not net_returns:
        raise ValueError("the book and the floor must cover the same periods")
    excess = tuple(a - b for a, b in zip(net_returns, floor_net_returns, strict=True))
    compounded = math.prod(1.0 + r for r in net_returns) - math.prod(
        1.0 + r for r in floor_net_returns
    )
    return FloorComparison(excess, math.fsum(excess) / len(excess), compounded, compounded > 0.0)
