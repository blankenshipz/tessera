"""Rank IC: ties, refusals, daily series, leads and the Newey–West error."""

from __future__ import annotations

import math
import random

import pytest

from tessera_stats._variance import mean_standard_error
from tessera_stats.rank_ic import (
    average_ranks,
    daily_ic_series,
    ic_by_lead,
    ic_standard_error,
    rank_ic,
)


def test_ties_share_their_average_rank() -> None:
    assert average_ranks([10.0, 20.0, 20.0, 5.0]) == [2.0, 3.5, 3.5, 1.0]
    assert average_ranks([7.0, 7.0, 7.0]) == [2.0, 2.0, 2.0]


def test_rank_ic_known_values() -> None:
    assert rank_ic([1, 2, 3, 4], [10, 200, 3000, 40000]) == pytest.approx(1.0)
    assert rank_ic([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    # Without ties, 1 - 6 Σd² / (n (n² - 1)) holds: d = (0, 1, -1, 0), so 1 - 12/60.
    assert rank_ic([1, 2, 3, 4], [1, 3, 2, 4]) == pytest.approx(0.8)
    # With ties: ranks (1, 2.5, 2.5, 4) against (1, 2, 3, 4) give 4.5 / sqrt(4.5 * 5).
    assert rank_ic([1, 2, 2, 3], [1, 2, 3, 4]) == pytest.approx(4.5 / math.sqrt(22.5))


def test_rank_ic_ignores_monotone_transforms() -> None:
    rng = random.Random(3)
    x = [rng.gauss(0, 1) for _ in range(40)]
    y = [a + rng.gauss(0, 1) for a in x]
    assert rank_ic([math.exp(a) for a in x], y) == pytest.approx(rank_ic(x, y))


@pytest.mark.parametrize(
    ("scores", "outcomes", "message"),
    [
        ([1.0, 2.0], [1.0], "same length"),
        ([1.0], [1.0], "at least two"),
        ([], [], "at least two"),
        ([1.0, math.nan], [1.0, 2.0], "finite"),
        ([1.0, 2.0], [1.0, math.inf], "finite"),
        ([1.0, 1.0], [1.0, 2.0], "scores are constant"),
        ([1.0, 2.0], [3.0, 3.0], "outcomes are constant"),
    ],
)
def test_rank_ic_refuses_degenerate_input(scores, outcomes, message) -> None:
    with pytest.raises(ValueError, match=message):
        rank_ic(scores, outcomes)


def test_daily_series_matches_names_and_reports_what_it_skips() -> None:
    scores = {
        "2026-01-06": {"a": 1.0, "b": 2.0, "c": 3.0, "gone": 9.0},
        "2026-01-05": {"a": 1.0, "b": 2.0},
        "2026-01-07": {"a": 1.0, "b": 1.0},
        "2026-01-08": {"a": 1.0, "b": 2.0},
        "2026-01-09": {"a": 1.0, "z": 2.0},
        "2026-01-12": {"a": 1.0, "b": 2.0},
    }
    outcomes = {
        "2026-01-05": {"b": 1.0, "a": 2.0},
        "2026-01-06": {"c": 3.0, "a": 1.0, "b": 2.0},
        "2026-01-07": {"a": 1.0, "b": 2.0},
        "2026-01-08": {"a": 0.0, "b": 0.0},
        "2026-01-09": {"a": 1.0, "b": 2.0},
    }
    series = daily_ic_series(scores, outcomes)
    assert [(d.day, d.ic, d.names, d.unmatched) for d in series.days] == [
        ("2026-01-05", pytest.approx(-1.0), 2, 0),
        ("2026-01-06", pytest.approx(1.0), 3, 1),
    ]
    assert series.skipped == (
        ("2026-01-07", "constant scores"),
        ("2026-01-08", "constant outcomes"),
        ("2026-01-09", "fewer than two shared names"),
        ("2026-01-12", "no outcomes"),
    )
    assert series.mean == pytest.approx(0.0)
    with pytest.raises(ValueError, match="non-empty"):
        daily_ic_series({}, outcomes)
    with pytest.raises(ValueError, match="finite"):
        daily_ic_series({"d": {"a": 1.0, "b": 2.0, "unmatched": math.nan}}, {"d": {"a": 1, "b": 2}})


def test_ic_by_lead_finds_the_lead_where_the_signal_sits() -> None:
    rng = random.Random(11)
    days = [f"2026-02-{d:02d}" for d in range(1, 21)]
    names = [f"n{i}" for i in range(30)]
    scores = {day: {n: rng.random() for n in names} for day in days}
    outcomes = {day: {n: rng.random() for n in names} for day in days}
    for i in range(3, len(days)):
        outcomes[days[i]] = dict(scores[days[i - 3]])
    at_three = ic_by_lead(scores, outcomes, 3)
    assert at_three.lead == 3 and at_three.mean == pytest.approx(1.0)
    assert len(at_three.series.days) == 17
    assert at_three.series.skipped == tuple((day, "no outcomes") for day in days[-3:])
    assert abs(ic_by_lead(scores, outcomes, 1).mean) < 0.2
    assert ic_by_lead(scores, outcomes, 0).series == daily_ic_series(scores, outcomes)
    for bad in (-1, 1.0, True):
        with pytest.raises(ValueError, match="whole number"):
            ic_by_lead(scores, outcomes, bad)


def test_standard_error_is_the_newey_west_one() -> None:
    series = [0.10, 0.08, 0.09, 0.01, -0.02, 0.00, 0.05, 0.07]
    assert ic_standard_error(series) == mean_standard_error(series)
    # Positive day-to-day correlation widens the error.
    assert ic_standard_error(series, lags=2) > ic_standard_error(series, lags=0)
    with pytest.raises(ValueError, match="two observations"):
        ic_standard_error([0.1])
    with pytest.raises(ValueError, match="non-negative"):
        ic_standard_error(series, lags=-1)


def test_standard_error_uses_at_least_horizon_minus_one_lags() -> None:
    series = [0.1 if i % 20 < 10 else -0.05 for i in range(60)]
    # The automatic choice for 60 days is 3 lags.
    assert ic_standard_error(series) == ic_standard_error(series, lags=3)
    assert ic_standard_error(series, horizon=2) == ic_standard_error(series, lags=3)
    assert ic_standard_error(series, horizon=5) == ic_standard_error(series, lags=4)
    assert ic_standard_error(series, horizon=21) == ic_standard_error(series, lags=20)
    # No more than n - 1 lags exist, and an explicit choice is kept.
    assert ic_standard_error(series, horizon=500) == ic_standard_error(series, lags=59)
    assert ic_standard_error(series, lags=0, horizon=21) == ic_standard_error(series, lags=0)
    for horizon in (0, 1.0, True):
        with pytest.raises(ValueError, match="horizon"):
            ic_standard_error(series, horizon=horizon)
