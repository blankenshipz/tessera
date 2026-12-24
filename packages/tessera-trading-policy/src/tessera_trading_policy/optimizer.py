"""A deterministic convex solver for :class:`.objective.Problem`, in the standard library.

Alternating direction method of multipliers with two copies of the weights. One copy carries the
bounds and trading costs and separates by name; its step is solved exactly over the planning
periods, so a name that is not worth trading keeps its weight to the last bit. The other copy
carries the gross and sector limits. The smooth step uses the one-factor form of the covariance, so
an iteration costs time linear in the number of names. Names are visited in sorted order and nothing
is random.

The answer is approximate. ``tolerance`` bounds the solver's primal and dual residuals, both in
weight; it does not bound the distance to the optimum, which can be larger, most of all when a name
is very volatile. A solve that does not reach it reports
``max_iterations``, and callers must not use its weights: ``path`` is then None.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from .objective import ObjectiveValue, Path, Problem, evaluate

SOLVED = "solved"
MAX_ITERATIONS = "max_iterations"
NON_FINITE = "non_finite"
INFEASIBLE = "infeasible"

_RELAXATION = 1.6
_REBALANCE_EVERY = 20


@dataclass(frozen=True)
class SolverResult:
    status: str
    iterations: int
    primal_residual: float | None
    dual_residual: float | None
    path: Path | None
    objective: ObjectiveValue | None


def trade_path(
    wanted: Sequence[float],
    start: float,
    price: float,
    lower: Sequence[float],
    upper: Sequence[float],
) -> list[float]:
    """The exact minimizer of ``sum((x_k - wanted_k)^2) / 2 + price * sum(|x_k - x_(k-1)|)`` with
    ``x_0 = start`` and each ``x_k`` in its bounds."""
    last = len(wanted) - 1

    def slope(k: int, x: float) -> float:
        """Derivative at x of the cost of periods k on, given x_k = x. Infinite out of bounds."""
        if x < lower[k]:
            return -math.inf
        if x > upper[k]:
            return math.inf
        ahead = 0.0 if k == last else min(price, max(-price, slope(k + 1, x)))
        return x - wanted[k] + ahead

    def root(k: int, count: int, total: float) -> float:
        """x where ``count * x - total`` plus the clipped slope of periods k on is 0."""
        if k > last:
            return total / count
        low = (total + price) / count
        if slope(k, low) <= -price:
            return low
        high = (total - price) / count
        if slope(k, high) >= price:
            return high
        return min(upper[k], max(lower[k], root(k + 1, count + 1, total + wanted[k])))

    out, held = [], start
    for k in range(last + 1):
        # Buy up to where one more unit is worth the price, sell down to where keeping it is.
        buy_to = min(upper[k], max(lower[k], root(k + 1, 1, wanted[k] - price)))
        sell_to = min(upper[k], max(lower[k], root(k + 1, 1, wanted[k] + price)))
        held = min(sell_to, max(buy_to, held))
        out.append(held)
    return out


def _fit_sums(values: list[float], gross: float, groups: Sequence[tuple[tuple[int, ...], float]]):
    """The nearest point whose total is at most ``gross`` and each group's at most its cap."""
    sums = [math.fsum(values[i] for i in members) for members, _ in groups]
    grouped = sum(len(members) for members, _ in groups)
    loose_count = len(values) - grouped
    loose = math.fsum(values) - math.fsum(sums) if groups else math.fsum(values)
    ends = [(s - cap) / len(m) for s, (m, cap) in zip(sums, groups, strict=True)]

    def total(shift: float) -> tuple[float, int]:
        parts, count = [loose - loose_count * shift], loose_count
        for s, end, (members, cap) in zip(sums, ends, groups, strict=True):
            if end > shift:
                parts.append(cap)
            else:
                parts.append(s - len(members) * shift)
                count += len(members)
        return math.fsum(parts), count

    shift = 0.0
    if total(0.0)[0] > gross:
        # The total is concave and falling in the shift: Newton from the right is finite.
        shift = max([0.0, *ends, (math.fsum(values) - gross) / len(values)])
        for _ in range(len(groups) + 2):
            now, count = total(shift)
            if count == 0 or abs(now - gross) <= 1e-15:
                break
            shift = max(0.0, shift + (now - gross) / count)
    out = [v - shift for v in values]
    for end, (members, _) in zip(ends, groups, strict=True):
        if end > shift:
            for i in members:
                out[i] = values[i] - end
    return out


def _feasible(problem: Problem) -> bool:
    for k in range(problem.periods):
        low, high = problem.lower[k], problem.upper[k]
        if any(a > b for a, b in zip(low, high, strict=True)):
            return False
        if math.fsum(low) > problem.gross[k] + 1e-12:
            return False
        for sector in problem.sectors:
            if math.fsum(low[i] for i in sector.members) > sector.caps[k] + 1e-12:
                return False
    return True


def solve(problem: Problem, *, max_iterations: int, tolerance: float) -> SolverResult:
    if not problem.names:
        return SolverResult(INFEASIBLE, 0, None, None, None, None)
    if not _feasible(problem):
        return SolverResult(INFEASIBLE, 0, None, None, None, None)
    n, periods = len(problem.names), problem.periods
    risk = 2.0 * problem.risk_aversion
    factor = risk * problem.factor_variance
    beta = problem.beta
    curve = [risk * s for s in problem.specific_variance]
    gain = [
        [m - problem.uncertainty_aversion * u for m, u in zip(*rows, strict=True)]
        for rows in zip(problem.expected, problem.uncertainty, strict=True)
    ]
    groups = [[(s.members, s.caps[k]) for s in problem.sectors] for k in range(periods)]
    price = problem.cost_rate + problem.penalty_rate
    bounds = [
        (tuple(row[i] for row in problem.lower), tuple(row[i] for row in problem.upper))
        for i in range(n)
    ]
    rho = max(math.fsum(curve) / n + factor * math.fsum(b * b for b in beta) / n, 1e-12)
    traded = [list(problem.start) for _ in range(periods)]
    summed = [list(problem.start) for _ in range(periods)]
    dual_t = [[0.0] * n for _ in range(periods)]
    dual_s = [[0.0] * n for _ in range(periods)]

    primal = dual = math.inf
    for iteration in range(1, max_iterations + 1):
        diagonal = [c + 2.0 * rho for c in curve]
        scaled = [b / d for b, d in zip(beta, diagonal, strict=True)]
        bend = factor / (1.0 + factor * math.fsum(b * s for b, s in zip(beta, scaled, strict=True)))
        smooth = []
        for k in range(periods):
            right = [
                (g + rho * (a - p + b - q)) / d
                for g, a, p, b, q, d in zip(
                    gain[k], traded[k], dual_t[k], summed[k], dual_s[k], diagonal, strict=True
                )
            ]
            pull = bend * math.fsum(b * r for b, r in zip(beta, right, strict=True))
            smooth.append([r - pull * s for r, s in zip(right, scaled, strict=True)])

        primal = dual = 0.0
        mixed_t = [
            [_RELAXATION * x + (1.0 - _RELAXATION) * z for x, z in zip(*rows, strict=True)]
            for rows in zip(smooth, traded, strict=True)
        ]
        mixed_s = [
            [_RELAXATION * x + (1.0 - _RELAXATION) * z for x, z in zip(*rows, strict=True)]
            for rows in zip(smooth, summed, strict=True)
        ]
        for i in range(n):
            wanted = [mixed_t[k][i] + dual_t[k][i] for k in range(periods)]
            path = trade_path(wanted, problem.start[i], price / rho, *bounds[i])
            for k, value in enumerate(path):
                dual = max(dual, abs(value - traded[k][i]))
                primal = max(primal, abs(value - smooth[k][i]))
                dual_t[k][i] = wanted[k] - value
                traded[k][i] = value
        for k in range(periods):
            wanted = [m + d for m, d in zip(mixed_s[k], dual_s[k], strict=True)]
            fitted = _fit_sums(wanted, problem.gross[k], groups[k])
            for i, value in enumerate(fitted):
                dual = max(dual, abs(value - summed[k][i]))
                primal = max(primal, abs(value - smooth[k][i]))
                dual_s[k][i] = wanted[i] - value
            summed[k] = fitted

        if not math.isfinite(primal + dual):
            return SolverResult(NON_FINITE, iteration, None, None, None, None)
        if primal <= tolerance and dual <= tolerance:
            answer = tuple(tuple(row) for row in traded)
            return SolverResult(SOLVED, iteration, primal, dual, answer, evaluate(problem, answer))
        # Balance the residuals early on, then leave the step alone so the method converges.
        if iteration % _REBALANCE_EVERY == 0 and iteration <= max_iterations // 2:
            change = 2.0 if primal > 5.0 * dual else 0.5 if dual > 5.0 * primal else 1.0
            if change != 1.0:
                rho *= change
                dual_t = [[d / change for d in row] for row in dual_t]
                dual_s = [[d / change for d in row] for row in dual_s]
    return SolverResult(MAX_ITERATIONS, max_iterations, primal, dual, None, None)
