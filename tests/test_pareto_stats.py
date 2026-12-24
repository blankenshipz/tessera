"""Constrained Pareto ranking, crowding distance and hypervolume."""

from __future__ import annotations

import itertools
import math
import random

import pytest

from tessera_stats import (
    ConstraintSpec,
    constraint_violations,
    crowding_distances,
    dominates,
    hypervolume,
    non_dominated_sort,
    rank_candidates,
)

INF = math.inf
MIN2 = ("minimize", "minimize")
MAX2 = ("maximize", "maximize")
MAX3 = ("maximize",) * 3
MAX4 = ("maximize",) * 4

BAD_NUMBERS = [math.nan, INF, -INF, None, "x", 10**400]


def _brute_ranks(points, directions):
    """Peel fronts directly from the definition."""
    left = set(range(len(points)))
    ranks = [None] * len(points)
    for rank in itertools.count():
        if not left:
            return tuple(ranks)
        front = {
            i for i in left if not any(dominates(points[j], points[i], directions) for j in left)
        }
        for i in front:
            ranks[i] = rank
        left -= front


def _cell_count(points, side):
    """Exact hypervolume from the origin for integer points: count unit cells."""
    cells = itertools.product(range(side), repeat=len(points[0]))
    return sum(
        any(all(c < x for c, x in zip(cell, p, strict=True)) for p in points) for cell in cells
    )


# --- dominance ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("a", "b", "directions", "expected"),
    [
        ((1, 1), (2, 2), MIN2, True),
        ((2, 2), (1, 1), MIN2, False),
        ((1, 2), (1, 3), MIN2, True),
        ((1, 3), (3, 1), MIN2, False),
        ((1, 1), (1, 1), MIN2, False),
        ((2, 2), (1, 1), MAX2, True),
        ((1, 9), (2, 8), ("minimize", "maximize"), True),
        ((0.0, 1), (-0.0, 1), MIN2, False),
    ],
)
def test_dominates(a, b, directions, expected) -> None:
    assert dominates(a, b, directions) is expected


# --- sorting -----------------------------------------------------------------


def test_hand_computed_fronts() -> None:
    points = [(1, 5), (2, 3), (4, 1), (3, 4), (5, 2), (5, 5)]
    # (2,3) beats (3,4); (4,1) beats (5,2); (5,5) is also beaten by both of those.
    assert non_dominated_sort(points, MIN2) == (0, 0, 0, 1, 1, 2)


def test_mixed_directions() -> None:
    # Low cost, high yield.
    points = [(1, 10), (2, 20), (2, 10), (3, 20), (3, 5)]
    assert non_dominated_sort(points, ("minimize", "maximize")) == (0, 0, 1, 1, 2)


def test_ties_share_a_rank() -> None:
    assert non_dominated_sort([(1, 1), (1, 1), (2, 2), (2, 2)], MIN2) == (0, 0, 1, 1)


def test_single_objective_and_single_candidate() -> None:
    assert non_dominated_sort([(3,), (1,), (2,), (1,)], ("minimize",)) == (2, 0, 1, 0)
    assert non_dominated_sort([(3, 4)], MAX2) == (0,)


@pytest.mark.parametrize("dimension", [1, 2, 3, 4])
def test_sort_matches_the_definition(dimension: int) -> None:
    rng = random.Random(dimension)
    for _ in range(40):
        directions = [rng.choice(("minimize", "maximize")) for _ in range(dimension)]
        points = [[rng.randrange(6) for _ in range(dimension)] for _ in range(30)]
        assert non_dominated_sort(points, directions) == _brute_ranks(points, directions)


def test_sort_ignores_infeasible_candidates() -> None:
    points = [(0, 0), (1, 1), (2, 2)]
    assert non_dominated_sort(points, MIN2, feasible=[False, True, True]) == (None, 0, 1)
    assert non_dominated_sort(points, MIN2, feasible=[False] * 3) == (None, None, None)


# --- crowding ----------------------------------------------------------------


def test_crowding_hand_computed() -> None:
    front = [(0, 10), (1, 6), (4, 2), (10, 0)]
    # Second: (4-0)/10 + (10-2)/10; third: (10-1)/10 + (6-0)/10.
    assert crowding_distances(front) == pytest.approx((INF, 1.2, 1.5, INF))


def test_crowding_zero_range_objective_is_skipped() -> None:
    assert crowding_distances([(0, 7), (1, 7), (4, 7)]) == pytest.approx((INF, 1.0, INF))


def test_crowding_small_and_equal_fronts_are_infinite() -> None:
    assert crowding_distances([(1, 2)]) == (INF,)
    assert crowding_distances([(1, 2), (1, 2), (1, 2)]) == (INF,) * 3
    assert crowding_distances([(1, 2), (2, 1)]) == (INF, INF)


def test_crowding_duplicates_share_a_distance() -> None:
    front = [(0, 10), (4, 5), (4, 5), (10, 0)]
    assert crowding_distances(front) == pytest.approx((INF, 2.0, 2.0, INF))


def test_crowding_refuses_an_overflowing_range() -> None:
    with pytest.raises(ValueError, match="overflows"):
        crowding_distances([(1e308,), (-1e308,)])


# --- ranking with constraints ------------------------------------------------


def test_infeasible_candidates_are_never_ranked_and_never_dominate() -> None:
    result = rank_candidates(
        [(0, 0), (1, 2), (2, 1), (3, 3)],
        MIN2,
        constraints=[ConstraintSpec("load", "<=", 1.0), ConstraintSpec("margin", ">=", 0.5)],
        constraint_values=[(2.0, 0.1), (1.0, 0.5), (0.0, 0.9), (0.0, 0.9)],
    )
    best = result.candidates[0]
    assert (best.feasible, best.rank, best.crowding_distance) == (False, None, None)
    assert best.violations == ("load", "margin")
    assert [c.rank for c in result.candidates] == [None, 0, 0, 1]
    assert result.fronts == ((1, 2), (3,))
    assert result.order == (1, 2, 3)
    assert result.infeasible == (0,)


def test_all_infeasible_gives_no_fronts() -> None:
    result = rank_candidates(
        [(0, 0), (1, 1)],
        MIN2,
        constraints=[ConstraintSpec("load", "<=", 0.0)],
        constraint_values=[(1,), (2,)],
    )
    assert (result.fronts, result.order, result.infeasible) == ((), (), (0, 1))


def test_constraint_bounds_are_inclusive_and_honour_tolerance() -> None:
    upper = ConstraintSpec("u", "<=", 1.0, tolerance=0.25)
    lower = ConstraintSpec("l", ">=", 1.0, tolerance=0.25)
    assert upper.is_satisfied(1.25) and not upper.is_satisfied(1.26)
    assert lower.is_satisfied(0.75) and not lower.is_satisfied(0.74)
    strict = ConstraintSpec("s", "<=", 1.0)
    assert strict.is_satisfied(1.0) and not strict.is_satisfied(math.nextafter(1.0, 2.0))


def test_total_order_is_rank_then_crowding_then_index() -> None:
    points = [(4, 2), (9, 9), (1, 6), (0, 10), (10, 0)]
    result = rank_candidates(points, MIN2)
    # Extremes 3 and 4 tie at infinity; 0 has crowding 1.5 and 2 has 1.2.
    assert result.fronts == ((3, 4, 0, 2), (1,))
    assert result.order == (3, 4, 0, 2, 1)


def test_ranking_does_not_depend_on_input_order() -> None:
    rng = random.Random(11)
    points = [tuple(rng.randrange(8) for _ in range(3)) for _ in range(60)]
    limits = [(rng.random(),) for _ in points]
    spec = [ConstraintSpec("c", "<=", 0.8)]
    base = rank_candidates(points, MAX3, constraints=spec, constraint_values=limits)
    for _ in range(5):
        order = list(range(len(points)))
        rng.shuffle(order)
        moved = rank_candidates(
            [points[i] for i in order],
            MAX3,
            constraints=spec,
            constraint_values=[limits[i] for i in order],
        )
        for new, old in enumerate(order):
            a, b = moved.candidates[new], base.candidates[old]
            assert (a.rank, a.crowding_distance, a.feasible) == (
                b.rank,
                b.crowding_distance,
                b.feasible,
            )


# --- hypervolume -------------------------------------------------------------


def test_hypervolume_1d() -> None:
    assert hypervolume([(3,), (5,), (1,)], (0,), ("maximize",)).value == 5.0
    assert hypervolume([(3,), (5,), (12,)], (10,), ("minimize",)).value == 7.0


def test_hypervolume_2d_steps() -> None:
    result = hypervolume([(1, 3), (2, 2), (3, 1)], (0, 0), MAX2)
    assert result.value == 6.0  # columns of height 3, 2, 1
    assert (result.method, result.standard_error, result.contributing_points) == ("exact", 0.0, 3)
    assert (result.samples, result.seed) == (None, None)


def test_hypervolume_mixed_directions_and_offset_reference() -> None:
    # Gains over (10, 1) are (1, 3), (2, 2), (3, 1).
    points = [(9, 4), (8, 3), (7, 2)]
    assert hypervolume(points, (10, 1), ("minimize", "maximize")).value == 6.0


def test_hypervolume_3d_hand_computed() -> None:
    # Three boxes of volume 2 sharing one unit cube: 3*2 - 3*1 + 1.
    assert hypervolume([(2, 1, 1), (1, 2, 1), (1, 1, 2)], (0, 0, 0), MAX3).value == 4.0
    assert hypervolume([(2, 3, 4)], (0, 0, 0), MAX3).value == 24.0


@pytest.mark.parametrize("dimension", [2, 3])
def test_exact_hypervolume_matches_cell_counting(dimension: int) -> None:
    rng = random.Random(dimension)
    for _ in range(40):
        points = [
            tuple(rng.randrange(7) for _ in range(dimension)) for _ in range(rng.randrange(1, 12))
        ]
        value = hypervolume(points, (0,) * dimension, ("maximize",) * dimension).value
        assert value == _cell_count(points, 6)


def test_points_not_strictly_better_than_the_reference_add_nothing() -> None:
    base = hypervolume([(2, 2)], (0, 0), MAX2)
    assert hypervolume([(2, 2), (9, 0), (-1, 9), (-3, -3)], (0, 0), MAX2) == base
    empty = hypervolume([(9, 0)], (0, 0), MAX2)
    assert (empty.value, empty.contributing_points) == (0.0, 0)
    assert hypervolume([], (0, 0), MAX2).value == 0.0
    assert hypervolume([], (0,) * 4, MAX4, seed=1).value == 0.0


@pytest.mark.parametrize("dimension", [2, 3, 4])
def test_duplicates_dominated_points_and_order_do_not_change_the_value(dimension: int) -> None:
    rng = random.Random(5)
    points = [tuple(rng.random() for _ in range(dimension)) for _ in range(15)]
    args = ((0.0,) * dimension, ("maximize",) * dimension)
    base = hypervolume(points, *args, samples=500, seed=3)
    padded = points + points[:5] + [tuple(x / 2 for x in p) for p in points]
    rng.shuffle(padded)
    assert hypervolume(padded, *args, samples=500, seed=3) == base


def test_monte_carlo_agrees_with_exact_3d_and_is_reproducible() -> None:
    rng = random.Random(8)
    points = [tuple(rng.random() for _ in range(3)) for _ in range(12)]
    exact = hypervolume(points, (0, 0, 0), MAX3)
    sampled = hypervolume(points, (0, 0, 0), MAX3, method="monte_carlo", seed=21)
    assert sampled.method == "monte_carlo"
    assert (sampled.samples, sampled.seed) == (20_000, 21)
    assert 0.0 < sampled.standard_error < 0.01 * exact.value
    assert abs(sampled.value - exact.value) < 4.0 * sampled.standard_error
    again = hypervolume(points, (0, 0, 0), MAX3, method="monte_carlo", seed=21)
    assert again == sampled
    other = hypervolume(points, (0, 0, 0), MAX3, method="monte_carlo", seed=22)
    assert other.value != sampled.value


def test_monte_carlo_standard_error_is_calibrated() -> None:
    points = [(2, 1, 1), (1, 2, 1), (1, 1, 2)]
    runs = [
        hypervolume(points, (0, 0, 0), MAX3, method="monte_carlo", samples=400, seed=s)
        for s in range(200)
    ]
    within = sum(abs(r.value - 4.0) <= 1.96 * r.standard_error for r in runs)
    assert 180 <= within <= 199


def test_monte_carlo_4d_matches_cell_counting() -> None:
    rng = random.Random(4)
    points = [tuple(rng.randrange(1, 7) for _ in range(4)) for _ in range(8)]
    result = hypervolume(points, (0,) * 4, MAX4, seed=9)
    assert result.method == "monte_carlo"
    assert abs(result.value - _cell_count(points, 6)) < 4.0 * result.standard_error


def test_monte_carlo_single_box_has_no_error() -> None:
    result = hypervolume([(1, 2, 3, 4)], (0,) * 4, MAX4, seed=0)
    assert (result.value, result.standard_error) == (24.0, 0.0)


# --- refusals ----------------------------------------------------------------


@pytest.mark.parametrize("bad", BAD_NUMBERS)
def test_non_finite_values_are_refused(bad) -> None:
    with pytest.raises(ValueError, match="finite"):
        non_dominated_sort([(1, 2), (1, bad)], MIN2)
    with pytest.raises(ValueError, match="finite"):
        dominates((1, bad), (1, 2), MIN2)
    with pytest.raises(ValueError, match="finite"):
        crowding_distances([(1, bad)])
    with pytest.raises(ValueError, match="finite"):
        hypervolume([(1, bad)], (0, 0), MAX2)
    with pytest.raises(ValueError, match="finite"):
        hypervolume([(1, 1)], (0, bad), MAX2)
    with pytest.raises(ValueError, match="finite"):
        constraint_violations([(bad,)], [ConstraintSpec("c", "<=", 1.0)])


def test_a_missing_objective_is_refused_even_when_infeasible() -> None:
    with pytest.raises(ValueError, match="finite"):
        rank_candidates(
            [(math.nan, 1), (1, 1)],
            MIN2,
            constraints=[ConstraintSpec("c", "<=", 0.0)],
            constraint_values=[(1,), (0,)],
        )


def test_bad_shapes_and_directions_are_refused() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        non_dominated_sort([], MIN2)
    with pytest.raises(ValueError, match="non-empty"):
        non_dominated_sort([(1,)], ())
    with pytest.raises(ValueError, match="at least one objective"):
        crowding_distances([()])
    with pytest.raises(ValueError, match="expected 2"):
        non_dominated_sort([(1, 2), (1,)], MIN2)
    with pytest.raises(ValueError, match="columns"):
        non_dominated_sort([(1, 2, 3)], MIN2)
    with pytest.raises(ValueError, match="direction must be"):
        non_dominated_sort([(1, 2)], ("minimize", "min"))
    with pytest.raises(ValueError, match="feasible has"):
        non_dominated_sort([(1, 2)], MIN2, feasible=[True, True])


@pytest.mark.parametrize(
    "kwargs",
    [
        {"name": "", "comparator": "<=", "bound": 1.0},
        {"name": "c", "comparator": "<", "bound": 1.0},
        {"name": "c", "comparator": "<=", "bound": math.nan},
        {"name": "c", "comparator": "<=", "bound": 1.0, "tolerance": -0.1},
    ],
)
def test_bad_constraint_specs_are_refused(kwargs) -> None:
    with pytest.raises(ValueError):
        ConstraintSpec(**kwargs)


def test_mismatched_constraint_inputs_are_refused() -> None:
    spec = ConstraintSpec("c", "<=", 1.0)
    with pytest.raises(ValueError, match="is required"):
        rank_candidates([(1, 2)], MIN2, constraints=[spec])
    with pytest.raises(ValueError, match="only used"):
        rank_candidates([(1, 2)], MIN2, constraint_values=[(1,)])
    with pytest.raises(ValueError, match="rows"):
        rank_candidates([(1, 2)], MIN2, constraints=[spec], constraint_values=[(1,), (1,)])
    with pytest.raises(ValueError, match="expected 1"):
        rank_candidates([(1, 2)], MIN2, constraints=[spec], constraint_values=[(1, 2)])
    with pytest.raises(ValueError, match="unique"):
        constraint_violations([(1, 1)], [spec, spec])


def test_bad_hypervolume_settings_are_refused() -> None:
    four = [(1, 1, 1, 1)]
    with pytest.raises(ValueError, match="integer seed"):
        hypervolume(four, (0,) * 4, MAX4)
    with pytest.raises(ValueError, match="integer seed"):
        hypervolume(four, (0,) * 4, MAX4, seed=1.5)
    with pytest.raises(ValueError, match="samples"):
        hypervolume(four, (0,) * 4, MAX4, seed=1, samples=1)
    with pytest.raises(ValueError, match="at most 3"):
        hypervolume(four, (0,) * 4, MAX4, method="exact")
    with pytest.raises(ValueError, match="method"):
        hypervolume([(1, 1)], (0, 0), MAX2, method="fast")
    with pytest.raises(ValueError, match="overflow"):
        hypervolume([(1e200, 1e200)], (0, 0), MAX2)
    with pytest.raises(ValueError, match="overflow"):
        hypervolume([(1e200,) * 4], (0,) * 4, MAX4, seed=1)
