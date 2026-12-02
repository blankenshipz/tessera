"""Fixed-slice error budgets and multiple-testing splits."""

from __future__ import annotations

import pytest

from tessera_stats.error_budget import (
    ErrorBudget,
    allocate_slices,
    bonferroni_alpha,
    front_loaded_weights,
    sidak_alpha,
)


def test_front_loaded_ten_percent_over_six_tests() -> None:
    slices = allocate_slices(0.10, 6, scheme="front_loaded")
    assert slices == pytest.approx((0.04, 0.02, 0.01, 0.01, 0.01, 0.01))
    assert sum(slices) == pytest.approx(0.10)
    assert front_loaded_weights(6) == (4, 2, 1, 1, 1, 1)


def test_front_loaded_generalizes_the_weight_pattern() -> None:
    slices = allocate_slices(0.10, 4, scheme="front_loaded")
    # Weights (4, 2, 1, 1) sum to 8, so the slices are 0.05, 0.025, 0.0125, 0.0125.
    assert slices == pytest.approx((0.05, 0.025, 0.0125, 0.0125))


def test_equal_slices_are_bonferroni() -> None:
    slices = allocate_slices(0.10, 5, scheme="equal")
    assert slices == pytest.approx((0.02,) * 5)
    assert bonferroni_alpha(0.10, 5) == pytest.approx(0.02)


def test_sidak_is_larger_than_bonferroni_and_assumes_independence() -> None:
    sidak = sidak_alpha(0.10, 5)
    assert sidak == pytest.approx(1.0 - (1.0 - 0.10) ** 0.2)
    assert sidak > bonferroni_alpha(0.10, 5)


def test_error_budget_spend_and_remaining() -> None:
    budget = ErrorBudget.allocate(0.10, 6)
    assert budget.remaining_alpha == pytest.approx(0.10)
    assert budget.remaining_tests == 6
    spent = budget.spend(0).spend(1)
    assert spent.spent_alpha == pytest.approx(0.06)
    assert spent.remaining_alpha == pytest.approx(0.04)
    assert spent.remaining_tests == 4
    # Spending a slice twice is idempotent and does not double-count.
    again = spent.spend(0)
    assert again.spent_alpha == spent.spent_alpha
    assert again.spent_index == spent.spent_index


def test_error_budget_refuses_a_seventh_test() -> None:
    budget = ErrorBudget.allocate(0.10, 6)
    with pytest.raises(IndexError, match="only 6 tests"):
        budget.spend(6)


def test_custom_slices_must_sum_to_the_total() -> None:
    slices = allocate_slices(0.10, 2, scheme="custom", slices=(0.07, 0.03))
    assert slices == pytest.approx((0.07, 0.03))
    with pytest.raises(ValueError, match="sum"):
        allocate_slices(0.10, 2, scheme="custom", slices=(0.07, 0.04))
