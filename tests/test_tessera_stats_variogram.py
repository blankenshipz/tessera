"""Variogram scores and quantile-forecast helpers, against values worked out by hand."""

from __future__ import annotations

import math
import random
from fractions import Fraction

import pytest

import tessera_stats
from tessera_stats.scoring import (
    crps_from_quantiles,
    mean_from_quantiles,
    random_portfolio_variogram_score,
    twcrps_ensemble,
    twcrps_from_quantiles,
    variogram_score,
)

NAN, INF = math.nan, math.inf
HUGE = 10**400  # an integer that no float can hold


@pytest.mark.parametrize(
    ("p", "expected"),
    [
        # y differs by 4, the members by 1 and 9; the pair counts twice (i,j and j,i).
        (0.5, 0.0),  # sqrt: 2 - (1 + 3)/2 = 0
        (1.0, 2.0),  # 4 - (1 + 9)/2 = -1; 2 * 1
        (2.0, 1250.0),  # 16 - (1 + 81)/2 = -25; 2 * 625
    ],
)
def test_order_p_by_hand(p: float, expected: float) -> None:
    assert variogram_score([0, 4], [[0, 1], [0, 9]], p=p) == expected


def test_the_default_order_is_one_half() -> None:
    # sqrt: 3 - (1 + 1)/2 = 2; 2 * 4 = 8.
    assert variogram_score([0, 9], [[0, 1], [5, 4]]) == 8.0


Y3 = [0.0, 1.0, 3.0]
X3 = [[0.0, 0.0, 0.0], [2.0, 0.0, 1.0]]


def test_three_coordinates_by_hand() -> None:
    # p = 1. Pair (0,1): 1 - (0 + 2)/2 = 0. Pair (0,2): 3 - (0 + 1)/2 = 5/2.
    # Pair (1,2): 2 - (0 + 1)/2 = 3/2. Sum of squares 25/4 + 9/4 = 17/2, twice = 17.
    assert variogram_score(Y3, X3, p=1.0) == 17.0


def test_weights_act_through_their_symmetric_part_and_ignore_the_diagonal() -> None:
    # w01 + w10 = 4 on a zero term, w02 + w20 = 2, w12 + w21 = 4:
    # 2 * 25/4 + 4 * 9/4 = 21.5.
    w = [[9.0, 1.0, 2.0], [3.0, 9.0, 0.0], [0.0, 4.0, 9.0]]
    transposed = [list(row) for row in zip(*w, strict=True)]
    assert variogram_score(Y3, X3, p=1.0, weights=w) == 21.5
    assert variogram_score(Y3, X3, p=1.0, weights=transposed) == 21.5
    assert variogram_score(Y3, X3, p=1.0, weights=[[1.0] * 3] * 3) == 17.0
    assert variogram_score(Y3, X3, p=1.0, weights=[[0.0] * 3] * 3) == 0.0


def test_identical_members_and_other_edge_cases() -> None:
    # No spread at all: the expected variogram is 0, so 2 * (sqrt 4)^2 = 8.
    assert variogram_score([0, 4], [[1, 1]] * 3) == 8.0
    # Every member equal to the outcome scores 0, and so does any common shift of it.
    assert variogram_score([0, 4], [[0, 4]] * 3) == 0.0
    assert variogram_score([0, 4], [[10, 14], [-3, 1]]) == 0.0
    # One coordinate has no pairs.
    assert variogram_score([5], [[1], [2]]) == 0.0


def test_a_wrong_dependence_scores_worse_with_equal_marginals() -> None:
    together, opposed = [[-1, -1], [1, 1]], [[-1, 1], [1, -1]]
    assert variogram_score([1, 1], together, p=1.0) == 0.0
    # Opposed members differ by 2, the outcome by 0: 2 * 2^2 = 8.
    assert variogram_score([1, 1], opposed, p=1.0) == 8.0


@pytest.mark.parametrize(
    ("y", "samples", "options"),
    [
        ([0, NAN], [[0, 1]], {}),
        ([0, 1], [[0, INF]], {}),
        ([], [[]], {}),
        ([0, 1], [], {}),
        ([0, 1], [[0, 1, 2]], {}),
        ([0, 1], [[0, 1], [0]], {}),
        ([0, 1], [[0, 1]], {"p": 0.0}),
        ([0, 1], [[0, 1]], {"p": -1.0}),
        ([0, 1], [[0, 1]], {"p": NAN}),
        ([0, 1], [[0, 1]], {"p": INF}),
        ([0, 1], [[0, 1]], {"p": HUGE}),
        ([0, HUGE], [[0, 1]], {}),
        ([0, 1], [[0, HUGE]], {}),
        ([0, 1], [[0, 1]], {"weights": [[0, HUGE], [1, 0]]}),
        ([0, 1], [[0, 1]], {"weights": [[0, 1]]}),
        ([0, 1], [[0, 1]], {"weights": [[0, 1], [1]]}),
        ([0, 1], [[0, 1]], {"weights": [[0, -1], [1, 0]]}),
        ([0, 1], [[0, 1]], {"weights": [[0, NAN], [1, 0]]}),
        ([0, 1e300], [[0, 1]], {"p": 2.0}),  # overflow in the power
        ([0, 1e300], [[0, 1]], {"p": 1.0}),  # overflow in the square
        ([-1e308, 1e308], [[0, 1]], {}),  # overflow in the difference
    ],
)
def test_bad_inputs_are_refused(y, samples, options) -> None:
    with pytest.raises(ValueError):
        variogram_score(y, samples, **options)


def test_random_portfolios_follow_the_documented_draws() -> None:
    # In two dimensions a portfolio is (u, 1 - u), so two of them differ by
    # (u_a - u_b)(x_1 - x_2). With y = (0, 4), members without spread and p = 1, a draw
    # scores 2 * (4 |u_a - u_b|)^2 = 32 (u_a - u_b)^2.
    rng = random.Random(7)
    expected = [32 * (rng.random() - rng.random()) ** 2 for _ in range(5)]
    score = random_portfolio_variogram_score([0, 4], [[1, 1], [2, 2]], seed=7, draws=5, p=1.0)
    assert score == pytest.approx(math.fsum(expected) / 5, rel=1e-12)


def test_random_portfolios_are_deterministic_and_seeded() -> None:
    rng = random.Random(0)
    y = [rng.gauss(0, 1) for _ in range(6)]
    samples = [[rng.gauss(0, 1) for _ in range(6)] for _ in range(20)]
    random.seed(1)
    first = random_portfolio_variogram_score(y, samples, seed=3)
    random.seed(2)  # the global generator is not read
    assert random_portfolio_variogram_score(y, samples, seed=3) == first
    assert random_portfolio_variogram_score(y, samples, seed=4) != first
    assert random_portfolio_variogram_score(y, [y, y], seed=3) == 0.0


@pytest.mark.parametrize(
    "options",
    [
        {"seed": -1},
        {"seed": True},
        {"seed": 1.5},
        {"seed": 1, "draws": 0},
        {"seed": 1, "p": 0.0},
        {"seed": 1, "p": HUGE},
    ],
)
def test_random_portfolio_parameters_are_checked(options) -> None:
    with pytest.raises(ValueError):
        random_portfolio_variogram_score([0, 1], [[0, 1]], **options)


def test_random_portfolios_need_two_coordinates() -> None:
    with pytest.raises(ValueError, match="two coordinates"):
        random_portfolio_variogram_score([0], [[0]], seed=1)


def test_a_portfolio_mean_that_overflows_is_refused() -> None:
    # Each draw is finite, at up to 2 * 9e153^2 = 1.6e308, but their sum is not.
    with pytest.raises(ValueError, match="overflows"):
        random_portfolio_variogram_score([0, 9e153], [[0, 0]], seed=1, p=1.0)


LEVELS = [0.25, 0.5, 0.75]  # cells [0, 3/8], [3/8, 5/8], [5/8, 1]


def test_quantile_mean_and_tail_score_by_hand() -> None:
    # Cell masses 3/8, 1/4, 3/8: -4 * 3/8 + 1 * 1/4 + 8 * 3/8 = 7/4.
    assert mean_from_quantiles(LEVELS, [-4, 1, 8]) == 1.75
    # Tails beyond 2 map the quantiles to -2, 0, 6 and y = 5 to 3. Twice the pinball terms:
    # 2 * 3/8 * 1/4 * 5 + 2 * 1/4 * 1/2 * 3 + 2 * 3/8 * 1/4 * 3 = 15/16 + 12/16 + 9/16.
    score = twcrps_from_quantiles(5, LEVELS, [-4, 1, 8], weight="tails", threshold=2)
    assert score == float(Fraction(36, 16))


def test_quantile_tail_score_agrees_with_its_neighbours() -> None:
    plain = crps_from_quantiles(5, LEVELS, [-4, 1, 8])
    assert twcrps_from_quantiles(5, LEVELS, [-4, 1, 8]) == plain
    assert twcrps_from_quantiles(5, LEVELS, [-4, 1, 8], weight="tails", threshold=0) == plain
    # A point mass at 7 is scored |v(7) - v(-3)| = 5 + 1 = 6 by both estimators.
    tails = {"weight": "tails", "threshold": 2}
    assert twcrps_from_quantiles(-3, LEVELS, [7, 7, 7], **tails) == 6.0
    assert twcrps_ensemble(-3, [7, 7, 7], **tails) == 6.0
    for bad in ({"weight": "tails"}, {"weight": lambda x: -x}):
        with pytest.raises(ValueError):
            twcrps_from_quantiles(5, LEVELS, [-4, 1, 8], **bad)


@pytest.mark.parametrize("big", [HUGE, -HUGE])
def test_integers_beyond_any_float_are_refused_by_the_quantile_helpers(big) -> None:
    tails = {"weight": "tails", "threshold": 2}
    for call in (
        lambda: mean_from_quantiles(LEVELS, [0, 1, big]),
        lambda: mean_from_quantiles([0.25, 0.5, big], [0, 1, 2]),
        lambda: twcrps_from_quantiles(big, LEVELS, [0, 1, 2], **tails),
        lambda: twcrps_from_quantiles(0, LEVELS, [0, 1, big], **tails),
        lambda: twcrps_from_quantiles(0, LEVELS, [0, 1, 2], weight="tails", threshold=big),
        lambda: twcrps_from_quantiles(0, LEVELS, [0, 1, 2], weight=lambda x: big),
    ):
        with pytest.raises(ValueError):
            call()


def test_the_new_names_are_public() -> None:
    names = {
        "mean_from_quantiles",
        "random_portfolio_variogram_score",
        "twcrps_from_quantiles",
        "variogram_score",
    }
    assert names <= set(tessera_stats.__all__)
    assert all(hasattr(tessera_stats, name) for name in names)
