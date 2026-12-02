"""Fixed-slice error budgets and multiple-testing helpers.

The research design spends a programme-wide false-promotion chance ``α``
across a pre-declared maximum of ``k`` confirmatory tests. Fixed slices are
a union bound, so they remain valid whatever the dependence between tests
(see also the discussion of platform-trial rules such as LOND, which this
module does not implement).

The ``front_loaded`` weights generalize the suggested 10% / six-test
schedule of 4%, 2%, then 1% each: the relative weights are
``(4, 2, 1, …, 1)``. Equal slices are the Bonferroni split ``α / k``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


def _require_alpha(alpha: float, *, name: str = "alpha") -> float:
    value = float(alpha)
    if not 0.0 < value < 1.0:
        raise ValueError(f"{name} must be in (0, 1), got {alpha!r}")
    return value


def front_loaded_weights(max_tests: int) -> tuple[int, ...]:
    """Relative weights ``(4, 2, 1, …, 1)`` for ``max_tests >= 1``."""
    if max_tests < 1:
        raise ValueError("max_tests must be at least 1")
    if max_tests == 1:
        return (1,)
    if max_tests == 2:
        return (4, 2)
    return (4, 2, *([1] * (max_tests - 2)))


def allocate_slices(
    total_alpha: float,
    max_tests: int,
    *,
    scheme: str = "front_loaded",
    slices: Sequence[float] | None = None,
) -> tuple[float, ...]:
    """Split ``total_alpha`` into ``max_tests`` fixed slices that sum to it.

    ``scheme`` is ``"front_loaded"``, ``"equal"``, or ``"custom"`` (then
    ``slices`` is required and is rescaled only when the values already
    sum to ``total_alpha`` within 1e-12; otherwise it must sum exactly and
    each slice must be positive and less than 1).
    """
    alpha = _require_alpha(total_alpha, name="total_alpha")
    if max_tests < 1:
        raise ValueError("max_tests must be at least 1")
    if scheme == "equal":
        return tuple(alpha / max_tests for _ in range(max_tests))
    if scheme == "front_loaded":
        weights = front_loaded_weights(max_tests)
        total_w = float(sum(weights))
        return tuple(alpha * w / total_w for w in weights)
    if scheme == "custom":
        if slices is None:
            raise ValueError("custom slices must be provided")
        values = [float(s) for s in slices]
        if len(values) != max_tests:
            raise ValueError(f"expected {max_tests} custom slices, got {len(values)}")
        if any(s <= 0.0 or s >= 1.0 for s in values):
            raise ValueError("each custom slice must be in (0, 1)")
        summed = sum(values)
        if abs(summed - alpha) > 1e-12:
            raise ValueError(f"custom slices must sum to total_alpha={alpha}, got {summed}")
        # Re-scale tiny rounding error so the slices sum exactly.
        if summed != alpha:
            values = [s * alpha / summed for s in values]
        return tuple(values)
    raise ValueError("scheme must be 'front_loaded', 'equal', or 'custom'")


def bonferroni_alpha(total_alpha: float, max_tests: int) -> float:
    """Per-test alpha ``α / k`` (Bonferroni)."""
    if max_tests < 1:
        raise ValueError("max_tests must be at least 1")
    return _require_alpha(total_alpha, name="total_alpha") / max_tests


def sidak_alpha(total_alpha: float, max_tests: int) -> float:
    """Per-test alpha ``1 - (1 - α)^{1/k}``. Assumes independent tests."""
    if max_tests < 1:
        raise ValueError("max_tests must be at least 1")
    alpha = _require_alpha(total_alpha, name="total_alpha")
    return 1.0 - (1.0 - alpha) ** (1.0 / max_tests)


@dataclass(frozen=True)
class ErrorBudget:
    """A pre-declared split of a programme-wide false-promotion chance.

    Use :meth:`spend` to record that a confirmatory test has used its
    reserved slice. Slices cannot be transferred after allocation; a new
    test beyond ``max_tests`` is refused.
    """

    total_alpha: float
    max_tests: int
    scheme: str
    slices: tuple[float, ...]
    spent_index: tuple[int, ...] = ()

    @classmethod
    def allocate(
        cls,
        total_alpha: float,
        max_tests: int,
        *,
        scheme: str = "front_loaded",
        slices: Sequence[float] | None = None,
    ) -> ErrorBudget:
        allocated = allocate_slices(total_alpha, max_tests, scheme=scheme, slices=slices)
        return cls(
            total_alpha=float(total_alpha),
            max_tests=max_tests,
            scheme=scheme,
            slices=allocated,
        )

    @property
    def spent_alpha(self) -> float:
        return sum(self.slices[i] for i in self.spent_index)

    @property
    def remaining_alpha(self) -> float:
        return self.total_alpha - self.spent_alpha

    @property
    def remaining_tests(self) -> int:
        return self.max_tests - len(set(self.spent_index))

    def slice_for(self, test_index: int) -> float:
        if not 0 <= test_index < self.max_tests:
            raise IndexError(f"test_index {test_index} is outside 0..{self.max_tests - 1}")
        return self.slices[test_index]

    def spend(self, test_index: int) -> ErrorBudget:
        """Return a copy with ``test_index`` marked spent (idempotent)."""
        if not 0 <= test_index < self.max_tests:
            raise IndexError(
                f"cannot spend test_index {test_index}; only {self.max_tests} tests were reserved"
            )
        if test_index in self.spent_index:
            return self
        return ErrorBudget(
            total_alpha=self.total_alpha,
            max_tests=self.max_tests,
            scheme=self.scheme,
            slices=self.slices,
            spent_index=(*self.spent_index, test_index),
        )
