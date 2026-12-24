"""Constrained Pareto ranking and the hypervolume indicator.

Candidates are vectors of objective values, each objective having a direction
(``"minimize"`` or ``"maximize"``). Candidate ``A`` *dominates* ``B`` iff ``A``
is no worse on every objective and strictly better on at least one, so exact
ties never dominate each other.

Hard constraints are applied first. A candidate that breaks any of them is
excluded from ranking and dominates nothing, however good its objectives are.

- Non-dominated sorting gives the fronts of Deb, Pratap, Agarwal and
  Meyarivan, "A fast and elitist multiobjective genetic algorithm: NSGA-II",
  *IEEE Trans. Evolutionary Computation* 6(2), 2002. They are computed with the
  presorted binary search of Zhang, Tian, Cheng and Jin, "An efficient approach
  to nondominated sorting for evolutionary multiobjective optimization", *IEEE
  Trans. Evolutionary Computation* 19(2), 2015.
- Hypervolume is the measure of the region dominated by a point set and bounded
  by a reference point (Zitzler and Thiele 1999).
- Above three objectives it is estimated with the union-of-sets estimator of
  Karp, Luby and Madras, "Monte-Carlo approximation algorithms for enumeration
  problems", *Journal of Algorithms* 10(3), 1989.

Ranks treat the supplied values as exact. They say nothing about measurement
uncertainty, so a front built from noisy estimates is itself an estimate.

Missing or non-finite values are refused with ``ValueError``, including those
of candidates that a constraint would have excluded.
"""

from __future__ import annotations

import math
import random
from bisect import bisect_left, insort
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import accumulate
from typing import Literal

Direction = Literal["minimize", "maximize"]
Comparator = Literal["<=", ">="]
HypervolumeMethod = Literal["auto", "exact", "monte_carlo"]

_Point = tuple[float, ...]

_MAX_EXACT_DIMENSION = 3


@dataclass(frozen=True)
class ConstraintSpec:
    """A hard limit: ``value <= bound + tolerance`` or ``value >= bound - tolerance``.

    A value exactly on the limit is feasible. ``tolerance`` is absolute.
    """

    name: str
    comparator: Comparator
    bound: float
    tolerance: float = 0.0

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("constraint name must be a non-empty string")
        if self.comparator not in ("<=", ">="):
            raise ValueError(f"comparator must be '<=' or '>=', got {self.comparator!r}")
        _finite(self.bound, "bound")
        if _finite(self.tolerance, "tolerance") < 0.0:
            raise ValueError("tolerance must be non-negative")

    def is_satisfied(self, value: float) -> bool:
        """Whether a finite ``value`` meets this constraint."""
        x = _finite(value, f"constraint {self.name!r} value")
        if self.comparator == "<=":
            return x <= self.bound + self.tolerance
        return x >= self.bound - self.tolerance


@dataclass(frozen=True)
class RankedCandidate:
    """Ranking of one candidate, identified by its input ``index``.

    ``rank`` and ``crowding_distance`` are ``None`` for an infeasible
    candidate, whose broken constraints are named in ``violations``.
    """

    index: int
    feasible: bool
    rank: int | None
    crowding_distance: float | None
    violations: tuple[str, ...]


@dataclass(frozen=True)
class ParetoRanking:
    """Result of :func:`rank_candidates`.

    ``candidates`` is in input order. ``fronts[r]`` lists the indices of rank
    ``r``, best first, and ``order`` is those fronts joined together. Neither
    contains an infeasible candidate; those are in ``infeasible``.
    """

    candidates: tuple[RankedCandidate, ...]
    fronts: tuple[tuple[int, ...], ...]
    order: tuple[int, ...]
    infeasible: tuple[int, ...]


@dataclass(frozen=True)
class HypervolumeResult:
    """Hypervolume with its standard error (0 when ``method`` is ``"exact"``).

    ``contributing_points`` counts the distinct non-dominated points strictly
    better than the reference. ``samples`` and ``seed`` are ``None`` for an
    exact value.
    """

    value: float
    standard_error: float
    method: Literal["exact", "monte_carlo"]
    contributing_points: int
    samples: int | None
    seed: int | None


def dominates(a: Sequence[float], b: Sequence[float], directions: Sequence[Direction]) -> bool:
    """Whether ``a`` dominates ``b``: no worse everywhere, strictly better somewhere."""
    signs = _signs(directions)
    cost_a, cost_b = _costs((a, b), signs, name="objectives")
    return _cost_dominates(cost_a, cost_b)


def constraint_violations(
    constraint_values: Sequence[Sequence[float]],
    constraints: Sequence[ConstraintSpec],
) -> tuple[tuple[str, ...], ...]:
    """Names of the constraints each candidate breaks; empty means feasible.

    ``constraint_values[i][j]`` is candidate ``i``'s value for ``constraints[j]``.
    """
    names = [spec.name for spec in constraints]
    if len(set(names)) != len(names):
        raise ValueError("constraint names must be unique")
    out: list[tuple[str, ...]] = []
    for i, row in enumerate(constraint_values):
        if len(row) != len(names):
            raise ValueError(f"constraint_values[{i}] has {len(row)} values, expected {len(names)}")
        out.append(
            tuple(
                spec.name
                for spec, value in zip(constraints, row, strict=True)
                if not spec.is_satisfied(value)
            )
        )
    return tuple(out)


def non_dominated_sort(
    objectives: Sequence[Sequence[float]],
    directions: Sequence[Direction],
    *,
    feasible: Sequence[bool] | None = None,
) -> tuple[int | None, ...]:
    """Pareto front rank of each candidate; 0 is the best front.

    A candidate's rank is 0 if nothing dominates it, otherwise one more than
    the highest rank among its dominators. Candidates marked infeasible get
    ``None`` and are ignored. Permuting the input permutes the output.

    Distinct vectors are sorted lexicographically, so each can only be
    dominated by an earlier one, then placed by binary search over the fronts.
    With ``n`` candidates and ``m`` objectives the worst case is ``O(m n²)``
    time, reached when all are on one front, and memory is ``O(m n)``.
    """
    costs = _costs(objectives, _signs(directions), name="objectives")
    if feasible is None:
        feasible = [True] * len(costs)
    elif len(feasible) != len(costs):
        raise ValueError(f"feasible has {len(feasible)} entries, expected {len(costs)}")
    ranks = _rank_costs({c for c, ok in zip(costs, feasible, strict=True) if ok})
    return tuple(ranks[c] if ok else None for c, ok in zip(costs, feasible, strict=True))


def crowding_distances(front: Sequence[Sequence[float]]) -> tuple[float, ...]:
    """Crowding distance of each point within one front.

    For each objective, a point at the smallest or largest value gets ``∞``.
    Any other point adds ``(above - below) / (max - min)``, using the nearest
    distinct values on either side. Direction does not matter.

    Conventions that keep the result independent of input order:

    - An objective with zero range is skipped: it adds nothing and makes no
      point extreme.
    - Points tied on an objective share its neighbours, and equal vectors share
      a distance. (Deb et al. leave both to the sort's tie order.)
    - If all vectors are equal, including a front of one, every distance is ``∞``.
    """
    points = _matrix(front, name="front")
    if len(set(points)) == 1:
        return (math.inf,) * len(points)
    totals = [0.0] * len(points)
    for j in range(len(points[0])):
        levels = sorted({p[j] for p in points})
        span = levels[-1] - levels[0]
        if span == 0.0:
            continue
        if math.isinf(span):
            raise ValueError(f"the range of objective {j} overflows a float; rescale it")
        for i, p in enumerate(points):
            at = bisect_left(levels, p[j])
            if at in (0, len(levels) - 1):
                totals[i] = math.inf
            else:
                totals[i] += (levels[at + 1] - levels[at - 1]) / span
    return tuple(totals)


def rank_candidates(
    objectives: Sequence[Sequence[float]],
    directions: Sequence[Direction],
    *,
    constraints: Sequence[ConstraintSpec] = (),
    constraint_values: Sequence[Sequence[float]] | None = None,
) -> ParetoRanking:
    """Filter by hard constraints, then rank the feasible candidates.

    The total order is rank ascending, then crowding distance descending, then
    input index ascending. Only that last step depends on input order, and it
    decides only between candidates equal on the first two.
    """
    points = _matrix(objectives, name="objectives")
    if constraint_values is None:
        if constraints:
            raise ValueError("constraint_values is required when constraints are given")
        violations: tuple[tuple[str, ...], ...] = ((),) * len(points)
    else:
        if not constraints:
            raise ValueError("constraint_values is only used when constraints are given")
        if len(constraint_values) != len(points):
            raise ValueError(
                f"constraint_values has {len(constraint_values)} rows, expected {len(points)}"
            )
        violations = constraint_violations(constraint_values, constraints)

    ranks = non_dominated_sort(points, directions, feasible=[not v for v in violations])
    members: dict[int, list[int]] = {}
    for i, rank in enumerate(ranks):
        if rank is not None:
            members.setdefault(rank, []).append(i)

    crowding: dict[int, float] = {}
    fronts: list[tuple[int, ...]] = []
    for rank in sorted(members):
        indices = members[rank]
        distances = crowding_distances([points[i] for i in indices])
        crowding.update(zip(indices, distances, strict=True))
        fronts.append(tuple(sorted(indices, key=lambda i: (-crowding[i], i))))

    return ParetoRanking(
        candidates=tuple(
            RankedCandidate(
                index=i,
                feasible=not violations[i],
                rank=ranks[i],
                crowding_distance=crowding.get(i),
                violations=violations[i],
            )
            for i in range(len(points))
        ),
        fronts=tuple(fronts),
        order=tuple(i for front in fronts for i in front),
        infeasible=tuple(i for i, v in enumerate(violations) if v),
    )


def hypervolume(
    points: Sequence[Sequence[float]],
    reference: Sequence[float],
    directions: Sequence[Direction],
    *,
    method: HypervolumeMethod = "auto",
    samples: int = 20_000,
    seed: int | None = None,
) -> HypervolumeResult:
    """Volume dominated by ``points`` and bounded by ``reference``.

    ``reference`` is in the same units as the points and should be worse than
    any point worth counting. Internally each point becomes a vector of gains
    over the reference, positive when better. A point that is not strictly
    better on every objective contributes nothing. Duplicate and dominated
    points are dropped first, so they cannot change the value or the random
    draws. An empty ``points`` has hypervolume 0.

    ``method="auto"`` is exact for up to three objectives and Monte Carlo
    above that. With ``n`` contributing points the exact cost is ``O(n)`` in
    one dimension, ``O(n log n)`` in two and ``O(n²)`` in three, after
    ``O(n²)`` filtering.

    Monte Carlo needs an integer ``seed``. Writing ``V_i`` for the volume of
    the box between the reference and point ``i``, each sample picks box ``i``
    with probability ``V_i / Σ V``, draws a uniform point in it, and counts the
    ``c ≥ 1`` boxes covering that point. The unbiased estimate and its error are

        HV = Σ V · mean(1/c),    SE = Σ V · sd(1/c) / √samples.

    Unlike sampling one bounding box, this does not degrade as the dominated
    share of that box shrinks with dimension. Cost is ``O(samples · n · m)``.
    """
    signs = _signs(directions)
    ref = _vector(reference, len(signs), "reference")
    if method not in ("auto", "exact", "monte_carlo"):
        raise ValueError("method must be 'auto', 'exact' or 'monte_carlo'")
    dimension = len(signs)
    if method == "exact" and dimension > _MAX_EXACT_DIMENSION:
        raise ValueError(f"exact hypervolume supports at most {_MAX_EXACT_DIMENSION} objectives")
    exact = method == "exact" or (method == "auto" and dimension <= _MAX_EXACT_DIMENSION)
    if not exact:
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise ValueError("Monte Carlo hypervolume needs an integer seed")
        if isinstance(samples, bool) or not isinstance(samples, int) or samples < 2:
            raise ValueError("samples must be an integer of at least 2")

    gains: set[_Point] = set()
    for i, row in enumerate(points):
        p = _vector(row, dimension, f"points[{i}]")
        gain = tuple(s * (r - x) for s, r, x in zip(signs, ref, p, strict=True))
        if all(g > 0.0 for g in gain):
            gains.add(gain)
    ranks = _rank_costs({tuple(-g for g in gain) for gain in gains})
    front = sorted((tuple(-c for c in cost) for cost, r in ranks.items() if r == 0), reverse=True)

    error = 0.0
    if not front:
        value = 0.0
    elif not exact:
        assert seed is not None
        value, error = _sampled_volume(front, samples, random.Random(seed))
    elif dimension == 1:
        value = front[0][0]
    elif dimension == 2:
        value = _staircase_area([(p[0], p[1]) for p in front])
    else:
        value = _volume_3d(front)
    if not (math.isfinite(value) and math.isfinite(error)):
        raise ValueError("hypervolume overflows a float; rescale the objectives")
    return HypervolumeResult(
        value=value,
        standard_error=error,
        method="exact" if exact else "monte_carlo",
        contributing_points=len(front),
        samples=None if exact else samples,
        seed=None if exact else seed,
    )


def _finite(raw: float, name: str) -> float:
    try:
        x = float(raw)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{name} must be a finite number, got {raw!r}") from None
    if not math.isfinite(x):
        raise ValueError(f"{name} must be a finite number, got {raw!r}")
    return x


def _vector(row: Sequence[float], width: int, name: str) -> _Point:
    if len(row) != width:
        raise ValueError(f"{name} has {len(row)} values, expected {width}")
    return tuple(_finite(x, f"{name}[{j}]") for j, x in enumerate(row))


def _matrix(rows: Sequence[Sequence[float]], *, name: str) -> list[_Point]:
    if len(rows) == 0:
        raise ValueError(f"{name} must be a non-empty sequence")
    width = len(rows[0])
    if width == 0:
        raise ValueError(f"{name} must have at least one objective")
    return [_vector(row, width, f"{name}[{i}]") for i, row in enumerate(rows)]


def _signs(directions: Sequence[Direction]) -> _Point:
    """+1 for minimize and -1 for maximize, so that ``sign * value`` is a cost."""
    if len(directions) == 0:
        raise ValueError("directions must be a non-empty sequence")
    for d in directions:
        if d not in ("minimize", "maximize"):
            raise ValueError(f"direction must be 'minimize' or 'maximize', got {d!r}")
    return tuple(1.0 if d == "minimize" else -1.0 for d in directions)


def _costs(rows: Sequence[Sequence[float]], signs: _Point, *, name: str) -> list[_Point]:
    matrix = _matrix(rows, name=name)
    if len(matrix[0]) != len(signs):
        raise ValueError(f"{name} has {len(matrix[0])} columns but {len(signs)} directions")
    return [tuple(s * x for s, x in zip(signs, row, strict=True)) for row in matrix]


def _cost_dominates(a: _Point, b: _Point) -> bool:
    return a != b and all(x <= y for x, y in zip(a, b, strict=True))


def _rank_costs(costs: Iterable[_Point]) -> dict[_Point, int]:
    """Front rank of each distinct cost vector (lower cost is better).

    A point dominated by a member of front ``k`` is also dominated by some
    member of every earlier front, which is what makes binary search valid.
    """
    ranks: dict[_Point, int] = {}
    fronts: list[list[_Point]] = []
    for cost in sorted(costs):
        low, high = 0, len(fronts)
        while low < high:
            mid = (low + high) // 2
            # The latest members are the likeliest dominators, so look there first.
            if any(_cost_dominates(other, cost) for other in reversed(fronts[mid])):
                low = mid + 1
            else:
                high = mid
        if low == len(fronts):
            fronts.append([])
        fronts[low].append(cost)
        ranks[cost] = low
    return ranks


def _staircase_area(points: Sequence[tuple[float, float]]) -> float:
    """Area of the union of boxes ``[0, x] × [0, y]``, for ``points`` in descending order."""
    slabs: list[float] = []
    height = 0.0
    for x, y in points:
        if y > height:
            slabs.append(x * (y - height))
            height = y
    return math.fsum(slabs)


def _volume_3d(front: Sequence[_Point]) -> float:
    """Sweep the third axis downwards, summing cross-section area times depth."""
    by_depth = sorted(front, key=lambda p: (-p[2], p))
    section: list[tuple[float, float]] = []
    slabs: list[float] = []
    for i, (x, y, z) in enumerate(by_depth):
        insort(section, (x, y))
        below = by_depth[i + 1][2] if i + 1 < len(by_depth) else 0.0
        if z > below:
            slabs.append(_staircase_area(section[::-1]) * (z - below))
    return math.fsum(slabs)


def _sampled_volume(
    front: Sequence[_Point], samples: int, rng: random.Random
) -> tuple[float, float]:
    """Karp-Luby-Madras estimate of a union of boxes, with its standard error."""
    cumulative = list(accumulate(math.prod(p) for p in front))
    total = cumulative[-1]
    if not math.isfinite(total) or total <= 0.0:
        raise ValueError("box volumes overflow or underflow a float; rescale the objectives")
    last = len(front) - 1
    shares: list[float] = []
    for _ in range(samples):
        # First box whose cumulative volume reaches a uniform draw in (0, total].
        box = front[min(bisect_left(cumulative, (1.0 - rng.random()) * total), last)]
        # 1 - random() is in (0, 1], so the draw always lies inside its own box.
        draw = [(1.0 - rng.random()) * side for side in box]
        cover = sum(all(d <= g for d, g in zip(draw, p, strict=True)) for p in front)
        shares.append(1.0 / cover)
    mean = math.fsum(shares) / samples
    variance = math.fsum((s - mean) ** 2 for s in shares) / (samples - 1)
    return total * mean, total * math.sqrt(variance / samples)
