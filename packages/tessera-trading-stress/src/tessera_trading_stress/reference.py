"""A small stand-in policy, guard and kill switch, so the command line has something to run.

It is not the Trading policy engine. A guard that fires here says that the harness works, and
nothing about any other guard. To test a real one, wrap it in an ``Engine`` and call the runner.

The policy moves part of the way each session toward equal weights in the names that rose most.
The guard blocks trading on stale data, on a missing value for a name that is held or had one the
session before, and on too much turnover after the opening trade. The kill switch is on whenever
the guard fires.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from dataclasses import fields as dataclass_fields
from typing import Any

from ._common import fields, number, whole
from .runner import Engine, GuardVerdict, StressContext
from .tape import PRICES


@dataclass(frozen=True)
class ReferenceSettings:
    lookback: int = 10  # sessions of return the ranking uses
    top_n: int = 5
    trade_rate: float = 0.2  # share of the gap to the target closed each session
    max_turnover: float = 0.6  # sum of absolute weight changes in one session
    max_lag_sessions: int = 1  # data may be this many sessions old
    cost_bps: float = 10.0

    def __post_init__(self) -> None:
        whole(self.lookback, "lookback", low=1)
        whole(self.top_n, "top_n", low=1)
        number(self.trade_rate, "trade_rate", above=0.0, high=1.0)
        number(self.max_turnover, "max_turnover", above=0.0)
        whole(self.max_lag_sessions, "max_lag_sessions", low=0)
        number(self.cost_bps, "cost_bps", low=0.0)

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> ReferenceSettings:
        return cls(**fields(value, "settings", {field.name for field in dataclass_fields(cls)}))

    def as_dict(self) -> dict[str, Any]:
        return {field.name: getattr(self, field.name) for field in dataclass_fields(self)}


def reference_engine(settings: ReferenceSettings) -> Engine:
    def gain(context: StressContext, name: str) -> float:
        # A price window needs one more session than a return window.
        size = settings.lookback + (context.kind == PRICES)
        window = [seen.values.get(name) for seen in context.history[-size:]]
        values = [v for v in [*window, context.values[name]][-size:] if v is not None]
        return values[-1] / values[0] - 1.0 if context.kind == PRICES else math.fsum(values)

    def policy(context: StressContext) -> dict[str, float]:
        valued = [name for name, value in context.values.items() if value is not None]
        best = sorted(valued, key=lambda name: (-gain(context, name), name))[: settings.top_n]
        target = {name: 1.0 / len(best) for name in best}
        if context.opening:
            return target
        held, rate = context.held, settings.trade_rate
        return {
            name: held.get(name, 0.0) + rate * (target.get(name, 0.0) - held.get(name, 0.0))
            for name in sorted({*held, *target})
        }

    def guard(context: StressContext) -> GuardVerdict:
        reasons = []
        dates = [*(seen.session for seen in context.history), context.session]
        if sum(day > context.as_of for day in dates) > settings.max_lag_sessions:
            reasons.append("stale_data")
        expected = set(context.held)
        if context.history:
            expected |= {n for n, v in context.history[-1].values.items() if v is not None}
        if any(context.values.get(name) is None for name in expected):
            reasons.append("missing_prices")
        if not context.opening and (context.turnover or 0.0) > settings.max_turnover:
            reasons.append("max_turnover")
        return GuardVerdict(bool(reasons), tuple(reasons))

    def kill_switch(context: StressContext) -> bool:
        return bool(context.guard_reasons)

    return Engine(policy, guard, kill_switch)
