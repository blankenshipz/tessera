"""Refusals and input checks shared by the stress modules."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import date
from fractions import Fraction
from typing import Any

#: The first sealed session. Stress inputs dated on or after it are refused everywhere.
HOLDOUT_START = "2023-01-01"


class StressRefused(ValueError):
    """An input that must not be used, with a stable ``code``."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def number(
    value: Any,
    name: str,
    *,
    low: float | None = None,
    high: float | None = None,
    above: float | None = None,
) -> float:
    """``value`` as a finite float inside ``[low, high]`` (and strictly over ``above``)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise StressRefused("number_invalid", f"{name} must be a number")
    try:
        found = float(value)
    except OverflowError:
        found = math.inf
    if not math.isfinite(found):
        raise StressRefused("number_invalid", f"{name} must be finite")
    if low is not None and found < low:
        raise StressRefused("number_invalid", f"{name} must be at least {low:g}")
    if above is not None and found <= above:
        raise StressRefused("number_invalid", f"{name} must be more than {above:g}")
    if high is not None and found > high:
        raise StressRefused("number_invalid", f"{name} must be at most {high:g}")
    return found


def whole(value: Any, name: str, *, low: int, high: int | None = None) -> int:
    if type(value) is not int or value < low or (high is not None and value > high):
        limit = f"at least {low}" if high is None else f"from {low} to {high}"
        raise StressRefused("number_invalid", f"{name} must be a whole number {limit}")
    return value


def share_of(share: float, count: int) -> int:
    """``share`` of ``count`` rounded up, exactly as written (0.07 of 100 is 7, not 8)."""
    exact = Fraction(repr(share)) * count
    return -(-exact.numerator // exact.denominator)


def check_seed(value: Any) -> int:
    """Not negative: ``random.Random`` gives ``-1`` and ``1`` the same stream."""
    return whole(value, "seed", low=0)


def text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise StressRefused("text_invalid", f"{name} must be a non-empty string")
    return value


def session(value: Any, name: str = "session") -> str:
    """A ``YYYY-MM-DD`` date before the sealed holdout. Such dates order as strings."""
    try:
        valid = isinstance(value, str) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        valid = False
    if not valid:
        raise StressRefused("date_invalid", f"{name} must be a YYYY-MM-DD date")
    if value >= HOLDOUT_START:
        raise StressRefused(
            "holdout_sealed", f"{name} {value} is in the sealed holdout, from {HOLDOUT_START} on"
        )
    return value


def fields(
    value: Any, name: str, known: set[str], required: set[str] | frozenset[str] = frozenset()
) -> dict[str, Any]:
    """A copy of a JSON object with only ``known`` fields and all ``required`` ones."""
    if not isinstance(value, Mapping):
        raise StressRefused("object_invalid", f"{name} must be an object")
    if unknown := sorted(str(key) for key in set(value) - known):
        raise StressRefused("object_invalid", f"{name} has an unknown field {unknown[0]!r}")
    if missing := sorted(required - set(value)):
        raise StressRefused("object_invalid", f"{name} needs {missing[0]!r}")
    return dict(value)
