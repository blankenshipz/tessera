"""The planning problem and its value.

Over ``H`` planning periods, with ``w_0`` the drifted book, maximize the sum over periods of::

    expected return - risk_aversion * variance - uncertainty_aversion * sum(u * w)
      - (cost + turnover penalty) * sum(|w_k - w_(k-1)|)

for long-only weights inside per-name bounds, a gross limit and sector limits. The uncertainty term
is the worst case of a robust problem in which each expected return may be off by
``uncertainty_aversion`` times its uncertainty.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

Path = tuple[tuple[float, ...], ...]  # one tuple of weights a planning period


@dataclass(frozen=True)
class SectorCap:
    members: tuple[int, ...]
    caps: tuple[float, ...]  # one a planning period


@dataclass(frozen=True)
class Problem:
    """Names are in sorted order and every per-name tuple follows it."""

    names: tuple[str, ...]
    start: tuple[float, ...]
    expected: Path
    uncertainty: Path
    beta: tuple[float, ...]
    factor_variance: float
    specific_variance: tuple[float, ...]
    risk_aversion: float
    uncertainty_aversion: float
    cost_rate: float  # per unit of weight bought or sold
    penalty_rate: float
    lower: Path
    upper: Path
    gross: tuple[float, ...]
    sectors: tuple[SectorCap, ...] = ()

    @property
    def periods(self) -> int:
        return len(self.expected)


@dataclass(frozen=True)
class ObjectiveValue:
    expected_return: float
    risk_penalty: float
    uncertainty_penalty: float
    trading_cost: float
    turnover_penalty: float
    total: float


def evaluate(problem: Problem, path: Sequence[Sequence[float]]) -> ObjectiveValue:
    earned, risk, doubt, traded = [], [], [], []
    before: Sequence[float] = problem.start
    for k, weights in enumerate(path):
        earned += [m * w for m, w in zip(problem.expected[k], weights, strict=True)]
        doubt += [u * w for u, w in zip(problem.uncertainty[k], weights, strict=True)]
        exposure = math.fsum(b * w for b, w in zip(problem.beta, weights, strict=True))
        risk.append(problem.factor_variance * exposure**2)
        risk += [s * w * w for s, w in zip(problem.specific_variance, weights, strict=True)]
        traded += [abs(w - b) for w, b in zip(weights, before, strict=True)]
        before = weights
    moved = math.fsum(traded)
    parts = (
        math.fsum(earned),
        problem.risk_aversion * math.fsum(risk),
        problem.uncertainty_aversion * math.fsum(doubt),
        problem.cost_rate * moved,
        problem.penalty_rate * moved,
    )
    return ObjectiveValue(*parts, total=parts[0] - math.fsum(parts[1:]))
