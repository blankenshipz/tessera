"""How much of a result is left at other transaction costs. Descriptive: it decides nothing.

**Units.** Every cost here is *one-way*: basis points of each unit traded, one buy or one sell, as
in ``views``. ``traded`` is the sum of absolute weight changes, so a full switch from one name to
another is 2.0 and a cost of 10 bps charges it 20 bps of capital. A round-trip quote is twice the
one-way number: halve it before using it here. Half-sum turnover is half of ``traded``: double it.

**Active return.** The gross return of each period, less ``benchmark_returns`` when they are given.
The benchmark pays no cost. A dollar-neutral long-short book needs no benchmark: its return is
already active, and ``information_ratio`` is then its Sharpe ratio without a risk-free rate.

**The trades are held fixed.** ``net = active - traded x bps / 10,000`` for every cost. A strategy
that weighs its trades against cost would trade less at a higher one.

**Break-even** is the one-way cost at which the mean net active return is zero:
``sum(active) / sum(traded) x 10,000``. It is ``None`` when nothing traded (``no_turnover``) or the
book loses before cost (``negative_gross``); a gross return of exactly zero breaks even at 0 bps.

**Liquidity scaling** is a stress on the spread, not an estimate of it: no quote is read. A trade
in a name pays ``bps x multiplier``, where::

    multiplier = (reference / dollar_volume) ** exponent, kept in [min_multiplier, max_multiplier]

With the defaults a name at or above the reference pays the flat cost and a thinner one pays more,
up to ten times as much, so the scaled net return is never above the flat one. ``reference`` is a
fixed dollar volume, or by default the median of each period.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from statistics import median
from typing import Any, Literal, TypedDict

from ._common import EvaluationRefused, check_series, finite, mean, stdev

BPS = 10_000.0
DEFAULT_BPS_GRID = (5.0, 10.0, 20.0)
COST_BASIS = "one-way, per unit traded (sum of absolute weight changes)"
# A spread below this share of the largest value is rounding error, not variation.
_NO_VARIATION = 1e-12

Trades = Iterable[tuple[float, float]]


class BreakEven(TypedDict):
    status: Literal["ok", "no_turnover", "negative_gross"]
    bps: float | None


class CostPoint(TypedDict):
    """One cost. The annualized numbers are ``None`` without ``periods_per_year``; a ratio is
    ``None`` with fewer than two periods or no variation."""

    bps: float
    mean_net_active_return: float
    annualized_net_active_return: float | None
    cumulative_net_active_return: float | None
    information_ratio: float | None
    annualized_information_ratio: float | None
    positive_edge: bool


class CostSensitivity(TypedDict):
    cost_basis: str
    periods: int
    periods_per_year: float | None
    benchmark: bool
    mean_gross_active_return: float
    mean_traded: float
    break_even: BreakEven
    positive_edge_at_every_cost: bool
    points: list[CostPoint]


class LiquidityPoint(CostPoint):
    """``effective_bps`` is the mean cost of a unit traded, ``None`` when nothing traded."""

    effective_bps: float | None


class TierPoint(TypedDict):
    bps: float
    effective_bps: float | None
    mean_cost: float


class LiquidityTier(TypedDict):
    """Trades whose ratio of dollar volume to the reference is at least ``min_ratio`` and below
    ``max_ratio``."""

    tier: int
    min_ratio: float
    max_ratio: float | None
    mean_traded: float
    share_of_traded: float | None
    points: list[TierPoint]


class LiquiditySensitivity(TypedDict):
    method: str
    parameters: dict[str, Any]
    break_even: BreakEven
    positive_edge_at_every_cost: bool
    points: list[LiquidityPoint]
    tiers: list[LiquidityTier]


def _parameter(value: Any, name: str, *, above: float | None = None, low: float = 0.0) -> float:
    number = finite(value, name, "parameter_invalid")
    if number < low or (above is not None and number <= above):
        limit = f"at least {low:g}" if above is None else f"above {above:g}"
        raise EvaluationRefused("parameter_invalid", f"{name} must be {limit}")
    return number


def check_bps_grid(grid: Any) -> tuple[float, ...]:
    """The costs as floats: at least one, none negative, strictly increasing."""
    if isinstance(grid, str | bytes | Mapping) or not isinstance(grid, Iterable):
        raise EvaluationRefused("parameter_invalid", "bps_grid must be a list of costs")
    found = tuple(_parameter(value, "bps_grid") for value in grid)
    if not found or any(b <= a for a, b in zip(found, found[1:], strict=False)):
        raise EvaluationRefused("parameter_invalid", "bps_grid must be non-empty and increasing")
    return found


@dataclass(frozen=True)
class LiquidityCostModel:
    """The spread proxy of the module docstring. ``reference_dollar_volume=None`` uses each
    period's median. ``tier_ratios`` are the decreasing lower bounds of the reported tiers, as
    shares of the reference; one more tier holds everything below the last."""

    reference_dollar_volume: float | None = None
    exponent: float = 0.5
    min_multiplier: float = 1.0
    max_multiplier: float = 10.0
    tier_ratios: tuple[float, ...] = (1.0, 0.1)

    def __post_init__(self) -> None:
        if self.reference_dollar_volume is not None:
            reference = _parameter(
                self.reference_dollar_volume, "reference_dollar_volume", above=0.0
            )
            object.__setattr__(self, "reference_dollar_volume", reference)
        for name in ("exponent", "min_multiplier", "max_multiplier"):
            above = 0.0 if name != "exponent" else None
            object.__setattr__(self, name, _parameter(getattr(self, name), name, above=above))
        if self.min_multiplier > self.max_multiplier:
            raise EvaluationRefused("parameter_invalid", "min_multiplier is above max_multiplier")
        ratios = self.tier_ratios
        if isinstance(ratios, str | bytes | Mapping) or not isinstance(ratios, Iterable):
            raise EvaluationRefused("parameter_invalid", "tier_ratios must be a list")
        ratios = tuple(_parameter(value, "tier_ratios", above=0.0) for value in ratios)
        if not ratios or any(b >= a for a, b in zip(ratios, ratios[1:], strict=False)):
            raise EvaluationRefused(
                "parameter_invalid", "tier_ratios must be non-empty and decreasing"
            )
        object.__setattr__(self, "tier_ratios", ratios)

    def multiplier(self, dollar_volume: float, reference: float) -> float:
        """What a trade pays, in flat costs. A name without volume pays the most."""
        if dollar_volume <= 0:
            return self.max_multiplier
        if reference <= 0:
            return self.min_multiplier
        # In logs, so that no ratio of two floats can overflow.
        scaled = self.exponent * (math.log(reference) - math.log(dollar_volume))
        if scaled >= math.log(self.max_multiplier):
            return self.max_multiplier
        return max(self.min_multiplier, math.exp(scaled))

    def tier(self, dollar_volume: float, reference: float) -> int:
        """The position of the trade's tier, 0 being the most liquid."""
        if dollar_volume > 0:
            for index, ratio in enumerate(self.tier_ratios):
                if dollar_volume >= ratio * reference:
                    return index
        return len(self.tier_ratios)

    def to_json(self) -> dict[str, Any]:
        fixed = self.reference_dollar_volume
        return {
            "reference": "period_median" if fixed is None else "fixed",
            "reference_dollar_volume": fixed,
            "exponent": self.exponent,
            "min_multiplier": self.min_multiplier,
            "max_multiplier": self.max_multiplier,
            "tier_ratios": list(self.tier_ratios),
        }


@dataclass(frozen=True)
class CostSettings:
    """What the evaluation views report about cost. ``periods_per_year`` is the number of
    rebalance periods in a year; without it nothing is annualized, because the rows do not say."""

    bps_grid: tuple[float, ...] = DEFAULT_BPS_GRID
    periods_per_year: float | None = None
    liquidity: LiquidityCostModel = field(default_factory=LiquidityCostModel)

    def __post_init__(self) -> None:
        object.__setattr__(self, "bps_grid", check_bps_grid(self.bps_grid))
        object.__setattr__(self, "periods_per_year", _periods_per_year(self.periods_per_year))
        if not isinstance(self.liquidity, LiquidityCostModel):
            raise EvaluationRefused("parameter_invalid", "liquidity must be a LiquidityCostModel")


def _periods_per_year(value: Any) -> float | None:
    return None if value is None else _parameter(value, "periods_per_year", above=0.0)


@dataclass(frozen=True)
class _Series:
    """Checked inputs, one entry per period."""

    gross: list[float]
    traded: list[float]
    benchmark: list[float] | None

    @property
    def active(self) -> list[float]:
        if self.benchmark is None:
            return self.gross
        return [g - b for g, b in zip(self.gross, self.benchmark, strict=True)]


def _aligned(given: Any, name: str, labels: list[str | int]) -> list[float]:
    others, numbers = check_series(given, name)
    if others != labels:
        raise EvaluationRefused(
            "series_misaligned", f"{name} and gross_returns must cover the same periods"
        )
    return numbers


def _series(gross: Any, traded: Any, benchmark: Any) -> _Series:
    labels, values = check_series(gross, "gross_returns")
    sizes = _aligned(traded, "traded", labels)
    if any(value < 0 for value in sizes):
        raise EvaluationRefused("value_invalid", "traded must not be negative")
    against = None if benchmark is None else _aligned(benchmark, "benchmark_returns", labels)
    return _Series(values, sizes, against)


def _break_even(active: Sequence[float], charged: Sequence[float]) -> BreakEven:
    """``charged`` is what each period pays per unit of cost: traded, times any multiplier."""
    gross, units = math.fsum(active), math.fsum(charged)
    bps = gross / units * BPS if units > 0 else math.inf
    if not math.isfinite(bps):  # nothing traded, or too little to tell from nothing
        return {"status": "no_turnover", "bps": None}
    if gross < 0:
        return {"status": "negative_gross", "bps": None}
    return {"status": "ok", "bps": bps}


def _compounded(returns: Sequence[float]) -> float:
    """Growth of 1; nothing is left after a period that loses everything."""
    return 0.0 if any(value <= -1.0 for value in returns) else math.prod(1 + v for v in returns)


def _point(
    series: _Series, charged: Sequence[float], bps: float, periods_per_year: float | None
) -> CostPoint:
    book = [g - t * bps / BPS for g, t in zip(series.gross, charged, strict=True)]
    net = _Series(book, series.traded, series.benchmark).active
    average, spread = mean(net), stdev(net)
    ratio = None
    if spread is not None and spread > _NO_VARIATION * max(map(abs, net)):
        ratio = average / spread
    base = 1.0 if series.benchmark is None else _compounded(series.benchmark)
    cumulative = _compounded(book) - base
    year = periods_per_year
    return {
        "bps": bps,
        "mean_net_active_return": average,
        "annualized_net_active_return": None if year is None else average * year,
        "cumulative_net_active_return": cumulative if math.isfinite(cumulative) else None,
        "information_ratio": ratio,
        "annualized_information_ratio": (
            None if year is None or ratio is None else ratio * math.sqrt(year)
        ),
        "positive_edge": average > 0,
    }


def break_even_bps(gross_returns: Any, traded: Any, *, benchmark_returns: Any = None) -> BreakEven:
    """The one-way cost at which the mean net active return is zero."""
    series = _series(gross_returns, traded, benchmark_returns)
    try:
        return _break_even(series.active, series.traded)
    except OverflowError:
        raise EvaluationRefused("value_invalid", "the returns are too large to add up") from None


def cost_sensitivity(
    gross_returns: Any,
    traded: Any,
    *,
    benchmark_returns: Any = None,
    bps_grid: Iterable[float] = DEFAULT_BPS_GRID,
    periods_per_year: float | None = None,
) -> CostSensitivity:
    """The net active return at each one-way cost of ``bps_grid``, and the break-even cost.

    Each series is a list of numbers in time order or of ``{date, value}`` records, and all must
    cover the same periods."""
    grid, year = check_bps_grid(bps_grid), _periods_per_year(periods_per_year)
    series = _series(gross_returns, traded, benchmark_returns)
    try:
        points = [_point(series, series.traded, bps, year) for bps in grid]
        return {
            "cost_basis": COST_BASIS,
            "periods": len(series.gross),
            "periods_per_year": year,
            "benchmark": series.benchmark is not None,
            "mean_gross_active_return": mean(series.active),
            "mean_traded": mean(series.traded),
            "break_even": _break_even(series.active, series.traded),
            "positive_edge_at_every_cost": all(point["positive_edge"] for point in points),
            "points": points,
        }
    except OverflowError:
        raise EvaluationRefused("value_invalid", "the returns are too large to add up") from None


def _trades(trades: Any, periods: int) -> list[list[tuple[float, float]]]:
    found = []
    for period in trades:
        pairs = []
        for pair in period:
            if isinstance(pair, str | bytes) or not isinstance(pair, Sequence) or len(pair) != 2:
                raise EvaluationRefused("rows_invalid", "a trade is (traded, dollar_volume)")
            size, volume = finite(pair[0], "traded"), finite(pair[1], "dollar_volume")
            if size < 0 or volume < 0:
                raise EvaluationRefused("value_invalid", "a trade has no negative numbers")
            if size > 0:
                pairs.append((size, volume))
        found.append(pairs)
    if len(found) != periods:
        raise EvaluationRefused(
            "series_misaligned", "trades and gross_returns must cover the same periods"
        )
    return found


def _references(
    given: Any, trades: Sequence[Sequence[tuple[float, float]]], model: LiquidityCostModel
) -> list[float]:
    if model.reference_dollar_volume is not None:
        return [model.reference_dollar_volume] * len(trades)
    if given is None:
        return [median(volume for _, volume in pairs) if pairs else 0.0 for pairs in trades]
    found = [finite(value, "references") for value in given]
    if len(found) != len(trades):
        raise EvaluationRefused(
            "series_misaligned", "references and gross_returns must cover the same periods"
        )
    if any(value < 0 for value in found):
        raise EvaluationRefused("value_invalid", "references must not be negative")
    return found


def liquidity_scaled_sensitivity(
    gross_returns: Any,
    trades: Iterable[Trades],
    *,
    references: Iterable[float] | None = None,
    benchmark_returns: Any = None,
    model: LiquidityCostModel | None = None,
    bps_grid: Iterable[float] = DEFAULT_BPS_GRID,
    periods_per_year: float | None = None,
) -> LiquiditySensitivity:
    """The same grid with each trade's cost scaled by its name's liquidity, in total and by tier.

    ``trades`` holds, per period, one ``(traded, dollar_volume)`` pair for each name traded, with
    the dollar volume known at the decision. ``references`` are the periods' reference levels;
    without them the median of the names traded is used. A fixed reference in ``model`` wins."""
    model = LiquidityCostModel() if model is None else model
    grid, year = check_bps_grid(bps_grid), _periods_per_year(periods_per_year)
    labels, returns = check_series(gross_returns, "gross_returns")
    against = (
        None
        if benchmark_returns is None
        else _aligned(benchmark_returns, "benchmark_returns", labels)
    )
    found = _trades(trades, len(returns))
    levels = _references(references, found, model)
    count, tier_count = len(found), len(model.tier_ratios) + 1
    sizes: list[list[float]] = [[] for _ in range(tier_count)]
    scaled: list[list[float]] = [[] for _ in range(tier_count)]
    charged: list[float] = []
    for pairs, level in zip(found, levels, strict=True):
        paid = []
        for size, volume in pairs:
            tier, units = model.tier(volume, level), size * model.multiplier(volume, level)
            sizes[tier].append(size)
            scaled[tier].append(units)
            paid.append(units)
        charged.append(math.fsum(paid))
    try:
        flat = [math.fsum(size for size, _ in pairs) for pairs in found]
        series = _Series(returns, flat, against)
        total, units = math.fsum(flat), math.fsum(charged)
        per_unit = units / total if total > 0 else None
        points: list[LiquidityPoint] = [
            {
                **_point(series, charged, bps, year),
                "effective_bps": None if per_unit is None else bps * per_unit,
            }
            for bps in grid
        ]
        tiers = [
            _tier(index, sizes[index], scaled[index], total, count, model, grid)
            for index in range(tier_count)
        ]
        return {
            "method": "bps x (reference / dollar_volume) ** exponent, within the multipliers",
            "parameters": model.to_json(),
            "break_even": _break_even(series.active, charged),
            "positive_edge_at_every_cost": all(point["positive_edge"] for point in points),
            "points": points,
            "tiers": tiers,
        }
    except OverflowError:
        raise EvaluationRefused("value_invalid", "the returns are too large to add up") from None


def _tier(
    index: int,
    sizes: Sequence[float],
    scaled: Sequence[float],
    total: float,
    periods: int,
    model: LiquidityCostModel,
    grid: Sequence[float],
) -> LiquidityTier:
    bounds = (*model.tier_ratios, 0.0)
    size, units = math.fsum(sizes), math.fsum(scaled)
    return {
        "tier": index + 1,
        "min_ratio": bounds[index],
        "max_ratio": bounds[index - 1] if index else None,
        "mean_traded": size / periods,
        "share_of_traded": size / total if total > 0 else None,
        "points": [
            {
                "bps": bps,
                "effective_bps": bps * (units / size) if size > 0 else None,
                "mean_cost": units * bps / BPS / periods,
            }
            for bps in grid
        ],
    }
