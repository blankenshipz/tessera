"""What was planned, what the guard changed, what was ordered and what filled, period by period.

Records form a hash chain. ``replay_book`` produces them from a price tape; its fills are
simulated (each order fills in full at the period's price) and say so. Running the same tape with
and without the guard gives what the guard's cuts cost.

Orders, fills and returns always follow the drifted book. ``turnover_basis`` only sets what legs,
turnover and so cost are measured from: on ``previous_target``, drift counts as turnover even in
a period without orders.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from ._canon import FrozenDict, digest, number, numbers, plain, session
from .constraints import BookLimits
from .cost import flat_cost, max_participation
from .do_nothing import BookMetrics, MarketPeriod, book_metrics
from .envelope import EnvelopeConfig
from .guard import (
    GuardLimits,
    GuardOutput,
    GuardState,
    apply_guard,
    mark_positions,
    price_moves,
)
from .legs import bucket_legs, leg_values, period_legs, weight_changes
from .planner import (
    ApprovedPlan,
    MarketInputs,
    Planner,
    PlannerConfig,
    PlanningState,
    RankBufferPlanner,
)
from .rank_buffer import BookState
from .weights import portfolio_return, pre_trade_weights

CHAIN_START = "0" * 64
SIMULATED_FILL = "simulated_full_fill"


@dataclass(frozen=True)
class Order:
    symbol: str
    side: Literal["buy", "sell"]
    weight: float  # fraction of NAV, always positive


@dataclass(frozen=True)
class Fill:
    symbol: str
    side: Literal["buy", "sell"]
    weight: float
    price: float
    source: str


@dataclass(frozen=True)
class PlanVsActualRecord:
    """``plan`` is None in a period between plans; ``guard_output`` is None without a guard."""

    period: str
    plan: ApprovedPlan | None
    guard_output: GuardOutput | None
    orders: tuple[Order, ...]
    fills: tuple[Fill, ...]
    previous_digest: str = CHAIN_START
    record_digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {**plain(self), "plan": None if self.plan is None else self.plan.to_dict()}

    def computed_digest(self) -> str:
        content = self.to_dict()
        del content["record_digest"]
        return digest(content)


def chain_record(
    record: PlanVsActualRecord, previous: PlanVsActualRecord | None
) -> PlanVsActualRecord:
    """The record linked to the one before it and sealed with its own digest."""
    if previous is not None and record.period <= previous.period:
        raise ValueError("chain records must be in increasing period order")
    linked = replace(record, previous_digest=previous.record_digest if previous else CHAIN_START)
    return replace(linked, record_digest=linked.computed_digest())


def verify_chain(records: Sequence[PlanVsActualRecord]) -> bool:
    """Whether every record matches its digest and follows the one before it."""
    expected = CHAIN_START
    for record in records:
        if record.previous_digest != expected or record.record_digest != record.computed_digest():
            return False
        if record.plan is not None and record.plan.plan_digest != record.plan.computed_digest():
            return False
        expected = record.record_digest
    periods = [record.period for record in records]
    return all(earlier < later for earlier, later in itertools.pairwise(periods))


def orders_between(current: Mapping[str, float], target: Mapping[str, float]) -> tuple[Order, ...]:
    return tuple(
        Order(name, "buy" if change > 0 else "sell", abs(change))
        for name, change in weight_changes(current, target).items()
    )


@dataclass(frozen=True)
class ReplayPeriod:
    """One period of the tape. Prices are adjusted for splits and distributions; a name without
    one is treated as halted. ``delisted`` gives the final price a holder was paid, which may be
    0. ``forecasts`` is None in a period with no plan, when only the guard may act. The market's
    own ``returns`` and ``delisted`` are filled in from the prices and must be empty."""

    period: str
    prices: Mapping[str, float]
    market: MarketInputs
    forecasts: Any = None
    delisted: Mapping[str, float] = field(default_factory=FrozenDict)

    def __post_init__(self) -> None:
        session(self.period)
        object.__setattr__(self, "prices", numbers(self.prices, "prices", above=0.0))
        object.__setattr__(self, "delisted", numbers(self.delisted, "delisted", low=0.0))
        if both := sorted(set(self.prices) & set(self.delisted)):
            raise ValueError(f"both a price and a delisting for {both[0]!r}")
        if self.market.returns or self.market.delisted:
            raise ValueError("a replay takes returns and delistings from its prices")


def _last_prices(periods: Sequence[ReplayPeriod]) -> list[dict[str, float]]:
    """For each period, the last price each name had before it."""
    if any(a.period >= b.period for a, b in itertools.pairwise(periods)):
        raise ValueError("periods must be in increasing order")
    known: dict[str, float] = {}
    before = []
    for step in periods:
        before.append(dict(known))
        known.update(step.prices)
        for name in step.delisted:
            known.pop(name, None)
    return before


def market_periods(periods: Sequence[ReplayPeriod]) -> list[MarketPeriod]:
    """The tape as returns, for :func:`~tessera_trading_book.do_nothing.run_do_nothing`."""
    return [
        MarketPeriod(
            step.period, price_moves(before, before, step.prices | step.delisted), step.delisted
        )
        for step, before in zip(periods, _last_prices(periods), strict=True)
    ]


@dataclass(frozen=True)
class ReplayResult:
    records: tuple[PlanVsActualRecord, ...]
    weights: tuple[FrozenDict, ...]
    gross_returns: tuple[float, ...]
    net_returns: tuple[float, ...]
    turnover: tuple[float, ...]
    costs: tuple[float, ...]
    legs: tuple[FrozenDict, ...]
    max_participation: tuple[float, ...] | None  # None without limits.capital_usd
    metrics: BookMetrics
    book: BookState
    guard_state: GuardState | None


def replay_book(
    periods: Sequence[ReplayPeriod],
    config: PlannerConfig,
    limits: BookLimits,
    *,
    envelope: EnvelopeConfig | None = None,
    guard_limits: GuardLimits | None = None,
    make_planner: Callable[[], Planner] | None = None,
) -> ReplayResult:
    """Run one book over the tape from empty. ``make_planner`` swaps in another ``Planner``."""
    if not periods:
        raise ValueError("a replay needs at least one period")
    planner = make_planner() if make_planner else RankBufferPlanner(config, envelope)
    book, guard_state = BookState(), GuardState()
    records: list[PlanVsActualRecord] = []
    gross, turnover, costs, legs, books, rates = [], [], [], [], [], []
    for step, before in zip(periods, _last_prices(periods), strict=True):
        marks = step.prices | step.delisted
        moves = price_moves(book.weights, before, marks)
        gross.append(portfolio_return(book.weights, moves))
        guard_state = mark_positions(guard_state, book.weights, before, marks)

        current = pre_trade_weights(book.weights, moves, "drifted_pre_trade", settled=step.delisted)
        reference = pre_trade_weights(
            book.weights, moves, config.turnover_basis, settled=step.delisted
        )
        plan = None
        if step.forecasts is None:
            weights = current
            book = book.advance(
                step.period,
                current,
                fallback_step=book.fallback_step,
                fallback_start_gross=book.fallback_start_gross,
            )
        else:
            market = step.market
            named = {*book.weights, *market.dollar_volume, *_forecast_names(step.forecasts)}
            unpriced = named - set(step.prices) - set(step.delisted)
            market = replace(
                market,
                returns=moves,
                delisted=frozenset(step.delisted),
                halted=market.halted | unpriced,
            )
            plan = planner.plan(step.forecasts, PlanningState(step.period, book, market), limits)
            weights, book = plan.target_weights, plan.next_state

        output = None
        if guard_limits is not None:
            untradable = step.market.halted | step.market.open_corporate_actions
            output, guard_state = apply_guard(
                period=step.period,
                positions=current,
                prices={s: p for s, p in step.prices.items() if s not in untradable},
                previous_prices=before,
                limits=guard_limits,
                state=guard_state,
                proposed=None if plan is None else weights,
            )
            weights = output.weights
            book = book.settle(weights)

        orders = orders_between(current, weights)
        fills = tuple(
            Fill(o.symbol, o.side, o.weight, step.prices[o.symbol], SIMULATED_FILL) for o in orders
        )
        record = PlanVsActualRecord(step.period, plan, output, orders, fills)
        records.append(chain_record(record, records[-1] if records else None))

        traded = period_legs(reference, weights, config.convention)
        values = leg_values(traded, config.leg_names)
        if config.bucket_ids:
            values = FrozenDict(
                values
                | bucket_legs(
                    reference, weights, step.market.buckets, config.bucket_ids, config.leg_names
                )
            )
        legs.append(values)
        turnover.append(traded.turnover)
        costs.append(flat_cost(traded.turnover, config.convention, config.cost_bps_per_side))
        if limits.capital_usd is not None:
            changes = weight_changes(current, weights)
            rates.append(max_participation(changes, limits.capital_usd, step.market.adv_usd))
        books.append(weights)
    return ReplayResult(
        records=tuple(records),
        weights=tuple(books),
        gross_returns=tuple(gross),
        net_returns=tuple(g - c for g, c in zip(gross, costs, strict=True)),
        turnover=tuple(turnover),
        costs=tuple(costs),
        legs=tuple(legs),
        max_participation=tuple(rates) if limits.capital_usd is not None else None,
        metrics=book_metrics(gross, turnover, costs),
        book=book,
        guard_state=guard_state if guard_limits is not None else None,
    )


def _forecast_names(forecasts: Any) -> set[str]:
    if isinstance(forecasts, Mapping):
        return set(forecasts)
    return {r["instrument"] if isinstance(r, Mapping) else r.instrument for r in forecasts}


@dataclass(frozen=True)
class GuardTrimCost:
    """``guard_trim_cost`` is unguarded minus guarded net return, so a positive number is what
    the cuts cost and a negative one what they saved. ``cumulative`` is its running sum."""

    periods: tuple[str, ...]
    unguarded_net_returns: tuple[float, ...]
    guarded_net_returns: tuple[float, ...]
    guard_trim_cost: tuple[float, ...]
    cumulative: tuple[float, ...]


def guard_trim_cost(guarded: ReplayResult, unguarded: ReplayResult) -> GuardTrimCost:
    periods = tuple(record.period for record in guarded.records)
    if periods != tuple(record.period for record in unguarded.records):
        raise ValueError("both replays must cover the same periods")
    cost = tuple(
        number(without - with_guard, "guard trim cost")
        for without, with_guard in zip(unguarded.net_returns, guarded.net_returns, strict=True)
    )
    return GuardTrimCost(
        periods,
        unguarded.net_returns,
        guarded.net_returns,
        cost,
        tuple(itertools.accumulate(cost)),
    )


def replay_guard_cost(
    periods: Sequence[ReplayPeriod],
    config: PlannerConfig,
    limits: BookLimits,
    guard_limits: GuardLimits,
    *,
    envelope: EnvelopeConfig | None = None,
    make_planner: Callable[[], Planner] | None = None,
) -> tuple[GuardTrimCost, ReplayResult, ReplayResult]:
    """``(cost, guarded, unguarded)``: the whole tape twice, each with its own book."""
    options = {"envelope": envelope, "make_planner": make_planner}
    guarded = replay_book(periods, config, limits, guard_limits=guard_limits, **options)
    unguarded = replay_book(periods, config, limits, **options)
    return guard_trim_cost(guarded, unguarded), guarded, unguarded
