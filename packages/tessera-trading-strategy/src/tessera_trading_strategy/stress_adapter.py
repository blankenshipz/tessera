"""The real book as an engine for the stress package's replays and injected faults.

:func:`stress_tape` and :func:`stress_engine` both take the ``ReplayPeriod``s the backtest
replays (``book_step.build_replay_periods``), so stress and backtest share one adjusted open tape,
one set of forecasts and one clock: a tape session is a fill session, and the book trades at its
open on the forecast made the session before. The engine refuses any other tape, such as a
resampled one, whose values its forecasts were not made for.

**What the engine does.** The policy is the planner of ``tessera-trading-book``. It plans from the
weights the stress runner says are held, so a trade that was blocked is not assumed done. The
guard is :mod:`.guards`, and its kill switch is the engine's.

**Input age** is ``MarketInputs.input_age_sessions`` (0 if unset) plus the age, in sessions, of
the oldest price the held book is marked on: the whole row's when the feed is stale, or one
name's since it last had a price. This is how a missing price trips a limit: the book's planner
freezes an unpriced name, so the book's own guard has nothing to cut and stays silent. A held name
listed in ``MarketInputs.halted`` has a known reason for no price and does not count.

**Limits of the replay.** Forecasts are the recorded ones; a fault does not reach the model that
made them. The runner knows no delistings, so a final price is the name's price on the payout
session, and the exit counts as turnover there, unlike in the backtest. If that exit is blocked,
the name stays in the book, unpriced. A final price of 0 cannot be on a price tape and is refused.

``tessera-trading-stress`` is optional and imported only when used.
"""

from __future__ import annotations

import importlib
import itertools
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from types import ModuleType
from typing import TYPE_CHECKING, Any

from tessera_trading_book import (
    BookLimits,
    BookState,
    EnvelopeConfig,
    GuardState,
    Planner,
    PlannerConfig,
    PlanningState,
    RankBufferPlanner,
    ReplayPeriod,
    price_moves,
)

from .errors import OPTIONAL_PACKAGE_ABSENT, StrategyError
from .guards import KillSwitch, StrategyLimits, apply_strategy_guard

if TYPE_CHECKING:
    from tessera_trading_stress import Engine, GuardVerdict, StressContext, Tape

STRESS_PACKAGE = "tessera_trading_stress"
INVALID_STRESS_PERIODS = "invalid_stress_periods"
STRESS_TAPE_MISMATCH = "stress_tape_mismatch"


def _stress() -> ModuleType:
    try:
        return importlib.import_module(STRESS_PACKAGE)
    except ModuleNotFoundError as error:
        if error.name != STRESS_PACKAGE:
            raise  # installed, but broken
        raise StrategyError(
            OPTIONAL_PACKAGE_ABSENT, "stress needs the tessera-trading-stress package"
        ) from None


def _marks(periods: Sequence[ReplayPeriod]) -> dict[str, dict[str, float]]:
    """Session -> name -> adjusted open, or the final price of a name paid out that session."""
    if not periods:
        raise StrategyError(INVALID_STRESS_PERIODS, "stress needs at least one period")
    if any(a.period >= b.period for a, b in itertools.pairwise(periods)):
        raise StrategyError(INVALID_STRESS_PERIODS, "periods must be in increasing order")
    for step in periods:
        for name, price in step.delisted.items():
            if price <= 0.0:
                raise StrategyError(
                    INVALID_STRESS_PERIODS,
                    f"{name!r} is paid 0 on {step.period}, which a price tape cannot hold",
                )
    return {step.period: {**step.prices, **step.delisted} for step in periods}


def stress_tape(periods: Sequence[ReplayPeriod]) -> Tape:
    """The backtest's own adjusted opens as a price tape. A name has None where it has no open.
    The stress package refuses a session in the sealed holdout."""
    stress = _stress()
    marks = _marks(periods)
    names = sorted(set().union(*marks.values()))
    return stress.make_tape(
        ((day, {name: found.get(name) for name in names}) for day, found in marks.items()),
        kind=stress.tape.PRICES,
    )


def stress_engine(
    periods: Sequence[ReplayPeriod],
    config: PlannerConfig,
    limits: BookLimits,
    strategy_limits: StrategyLimits,
    *,
    envelope: EnvelopeConfig | None = None,
    make_planner: Callable[[], Planner] | None = None,
) -> Callable[[], Engine]:
    """A factory for the stress package's ``Engine(policy, guard, kill_switch)``. Pass the factory
    itself to ``run_fault`` and the others: the book has state, and each run needs a new one.
    ``make_planner`` swaps the planner as it does in ``run_book``."""
    stress = _stress()
    periods = tuple(periods)
    marks = _marks(periods)

    def make() -> Engine:
        planner = make_planner() if make_planner else RankBufferPlanner(config, envelope)
        engine = _BookEngine(periods, marks, planner, limits, strategy_limits, stress.GuardVerdict)
        return stress.Engine(engine.policy, engine.guard, engine.kill_switch)

    return make


@dataclass(frozen=True)
class _Day:
    """What the engine works out once a session, before it trades."""

    step: ReplayPeriod
    held: dict[str, float]
    delisted: frozenset[str]
    before: dict[str, float]  # each name's last price before this session
    input_age: float


class _BookEngine:
    def __init__(
        self,
        periods: tuple[ReplayPeriod, ...],
        marks: Mapping[str, Mapping[str, float]],
        planner: Planner,
        limits: BookLimits,
        strategy_limits: StrategyLimits,
        verdict: type[GuardVerdict],
    ) -> None:
        self._steps = {step.period: step for step in periods}
        self._order = {step.period: index for index, step in enumerate(periods)}
        self._marks = marks
        self._planner = planner
        self._limits = limits
        self._strategy_limits = strategy_limits
        self._verdict = verdict
        self._switch = KillSwitch()
        self._guard_state = GuardState()
        self._book = BookState()
        self._last: str | None = None  # the last session traded
        self._fallback: tuple[int, float | None] = (0, None)
        self._ever_held = False
        self._prices: dict[str, float] = {}
        self._priced_on: dict[str, int] = {}
        self._day: _Day | None = None

    # -- the three callables --

    def policy(self, context: StressContext) -> dict[str, float]:
        day = self._open_day(context)
        step = day.step
        if self._last is not None:
            # Ages and entries follow what is really held, not what the last plan wanted.
            start, gross = self._fallback
            self._book = self._book.advance(
                self._last, day.held, fallback_step=start, fallback_start_gross=gross
            )
        self._last = context.session
        if step.forecasts is None:
            return {name: w for name, w in day.held.items() if name not in day.delisted}
        market = step.market
        named = {*day.held, *market.dollar_volume, *_forecast_names(step.forecasts)}
        unpriced = {name for name in named if context.values.get(name) is None}
        market = replace(
            market,
            returns=dict.fromkeys(day.held, 0.0),  # the held weights have drifted already
            delisted=day.delisted,
            halted=market.halted | unpriced,
            input_age_sessions=day.input_age,
        )
        plan = self._planner.plan(
            step.forecasts, PlanningState(context.session, self._book, market), self._limits
        )
        self._fallback = (plan.next_state.fallback_step, plan.next_state.fallback_start_gross)
        return dict(plan.target_weights)

    def guard(self, context: StressContext) -> GuardVerdict:
        day = self._day
        if day is None or day.step.period != context.session:
            raise RuntimeError("the guard is asked after the policy, on the same session")
        market = day.step.market
        untradable = market.halted | market.open_corporate_actions
        output, self._guard_state = apply_strategy_guard(
            period=context.session,
            positions={n: w for n, w in day.held.items() if n not in day.delisted},
            prices={n: p for n, p in context.values.items() if n not in untradable},
            previous_prices=day.before,
            limits=self._strategy_limits,
            state=self._guard_state,
            kill_switch=self._switch,
            input_age_sessions=day.input_age,
            proposed=context.proposed,
            building=not self._ever_held,
        )
        return self._verdict(bool(output.reasons), output.reasons, dict(output.weights))

    def kill_switch(self, context: StressContext) -> bool:
        return self._switch.engaged

    # -- marking --

    def _open_day(self, context: StressContext) -> _Day:
        self._check_tape(context.session, context.as_of, context.values)
        if self._last is None:  # a run that starts inside the tape
            for seen in context.history:
                self._check_tape(seen.session, seen.as_of, seen.values)
                self._see(seen.as_of, seen.values)
        now, step = self._order[context.session], self._steps[context.session]
        held = dict(context.held)
        before = dict(self._prices)
        self._ever_held = self._ever_held or bool(held)
        self._mark(held, before, context.values)
        self._see(context.as_of, context.values)
        ages = [now - self._order[context.as_of]]
        ages += [
            now - self._priced_on[name]
            for name in held
            if context.values.get(name) is None and name not in step.market.halted
        ]
        # A stale feed does not show today's payouts.
        delisted = frozenset(step.delisted) if context.as_of == context.session else frozenset()
        age = (step.market.input_age_sessions or 0.0) + max(ages)
        self._day = _Day(step, held, delisted, before, age)
        return self._day

    def _check_tape(self, session: str, as_of: str, values: Mapping[str, float | None]) -> None:
        """Values may be missing or old, but must be the backtest's own."""
        if session not in self._order or as_of not in self._order:
            raise StrategyError(STRESS_TAPE_MISMATCH, f"{session} is not a session of the backtest")
        known = self._marks[as_of]
        for name, value in values.items():
            if value is not None and value != known.get(name):
                raise StrategyError(
                    STRESS_TAPE_MISMATCH,
                    f"{name!r} on {session} is not at the backtest's adjusted open of {as_of}",
                )

    def _see(self, as_of: str, values: Mapping[str, float | None]) -> None:
        for name, value in values.items():
            if value is not None:
                self._prices[name] = value
                self._priced_on[name] = self._order[as_of]

    def _mark(
        self,
        held: Mapping[str, float],
        before: Mapping[str, float],
        values: Mapping[str, float | None],
    ) -> None:
        """The book guard's marks, before cost. ``held`` has drifted with this session's moves, so
        the return is recovered from it: undoing each move leaves 1 / (1 + return) of today's NAV.
        """
        moves = price_moves(held, before, values)
        cash = 1.0 - math.fsum(held.values())
        gained = 1.0 / (cash + math.fsum(w / (1.0 + moves[n]) for n, w in held.items())) - 1.0
        state = self._guard_state
        nav = state.nav * (1.0 + gained)
        self._guard_state = replace(
            state, nav=nav, peak_nav=max(state.peak_nav, nav), last_return=gained
        )


def _forecast_names(forecasts: Any) -> set[str]:
    if isinstance(forecasts, Mapping):
        return set(forecasts)
    return {r["instrument"] if isinstance(r, Mapping) else r.instrument for r in forecasts}
