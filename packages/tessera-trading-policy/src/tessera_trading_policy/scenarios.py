"""Seeded joint scenarios, and candidate plans valued on them.

A scenario is one draw of every name's return in each planning period: beta times a shared factor
draw plus a specific draw. The specific spread is the forecast's own uncertainty where it has one,
else the risk model's. The draws are then shifted so that their mean is the return forecast: the
scenarios describe risk and can add no return view.

``rollout`` values fixed candidate plans on those draws. It never calls or feeds a forecaster, and
its numbers are recorded only: no weight depends on them.
"""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from ._canon import FrozenDict
from .returns_map import ReturnMap
from .risk_model import RiskModel

MODEL_DERIVED = "model_derived"  # drawn from forecasts and a fitted risk model; never observed
TAIL_SHARE = 0.05


@dataclass(frozen=True)
class ScenarioSet:
    names: tuple[str, ...]
    draws: tuple[tuple[tuple[float, ...], ...], ...]  # [scenario][period][name]
    seed: int
    label: str = MODEL_DERIVED


def draw_scenarios(
    returns: ReturnMap, risk: RiskModel, names: Sequence[str], *, count: int, seed: int
) -> ScenarioSet:
    """``names`` need a risk estimate. A name without a forecast has a mean of 0."""
    names = tuple(sorted(names))
    periods = len(next(iter(returns.expected.values())))
    nothing = (0.0,) * periods
    means = [returns.expected.get(name, nothing) for name in names]
    spreads = [
        returns.uncertainty.get(name, (math.sqrt(risk.specific_variance[name]),) * periods)
        for name in names
    ]
    betas = [risk.beta[name] for name in names]
    factor = math.sqrt(risk.factor_variance)
    source = random.Random(seed)
    raw = []
    for _ in range(count):
        scenario = []
        for k in range(periods):
            shared = source.gauss(0.0, factor)
            scenario.append(
                [
                    b * shared + s[k] * source.gauss(0.0, 1.0)
                    for b, s in zip(betas, spreads, strict=True)
                ]
            )
        raw.append(scenario)
    shift = [
        [means[i][k] - math.fsum(s[k][i] for s in raw) / count for i in range(len(names))]
        for k in range(periods)
    ]
    draws = tuple(
        tuple(
            tuple(v + d for v, d in zip(row, shift[k], strict=True))
            for k, row in enumerate(scenario)
        )
        for scenario in raw
    )
    return ScenarioSet(names, draws, seed)


@dataclass(frozen=True)
class CandidateValue:
    """Net of trading cost, summed over the planning periods. ``expected_shortfall`` is the mean
    loss in the worst 5% of scenarios, as a positive number."""

    mean_return: float
    volatility: float
    expected_shortfall: float


@dataclass(frozen=True)
class Rollout:
    label: str
    seed: int
    scenarios: int
    periods: int
    unmodelled_weight: float  # held weight no scenario covers
    candidates: FrozenDict  # name -> CandidateValue


def rollout(
    scenarios: ScenarioSet,
    candidates: Mapping[str, Sequence[Mapping[str, float]]],
    start: Mapping[str, float],
    cost_rate: float,
) -> Rollout:
    """Value each candidate, a sequence of weights with one entry a planning period. Weights are
    taken as rebalanced at the start of each period."""
    values = {}
    for label, path in sorted(candidates.items()):
        books = [[weights.get(name, 0.0) for name in scenarios.names] for weights in path]
        before = [start.get(name, 0.0) for name in scenarios.names]
        cost = 0.0
        for weights in books:
            cost += cost_rate * math.fsum(abs(w - b) for w, b in zip(weights, before, strict=True))
            before = weights
        totals = sorted(
            math.fsum(
                w * r
                for row, book in zip(draw, books, strict=True)
                for w, r in zip(book, row, strict=True)
            )
            - cost
            for draw in scenarios.draws
        )
        count = len(totals)
        mean = math.fsum(totals) / count
        tail = totals[: max(1, math.ceil(TAIL_SHARE * count))]
        values[label] = CandidateValue(
            mean,
            math.sqrt(math.fsum((t - mean) ** 2 for t in totals) / (count - 1)),
            -math.fsum(tail) / len(tail) + 0.0,
        )
    covered = set(scenarios.names)
    return Rollout(
        label=scenarios.label,
        seed=scenarios.seed,
        scenarios=len(scenarios.draws),
        periods=len(scenarios.draws[0]),
        unmodelled_weight=math.fsum(w for s, w in start.items() if s not in covered),
        candidates=FrozenDict(values),
    )
