"""Shared field types, vector math and summary statistics."""

from __future__ import annotations

import math
from collections.abc import Hashable, Iterable, Sequence
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictFloat
from tessera_worldsim import refusal

Name = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^\S(.*\S)?$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Finite = Annotated[StrictFloat, Field(allow_inf_nan=False)]
NonNegative = Annotated[StrictFloat, Field(ge=0, allow_inf_nan=False)]
Positive = Annotated[StrictFloat, Field(gt=0, allow_inf_nan=False)]
Fraction = Annotated[StrictFloat, Field(ge=0, le=1, allow_inf_nan=False)]
Count = Annotated[int, Field(ge=0, strict=True)]
Vector2 = tuple[Finite, Finite]
Vector3 = tuple[Finite, Finite, Finite]


def _unit_quaternion(value: tuple[float, float, float, float]) -> tuple[float, ...]:
    if abs(math.hypot(*value) - 1) > 1e-4:
        raise refusal("rotation_not_unit", "a rotation must be a unit (w, x, y, z) quaternion")
    return value


Rotation = Annotated[tuple[Finite, Finite, Finite, Finite], AfterValidator(_unit_quaternion)]


class EvalModel(BaseModel):
    """Closed and immutable. Instances are revalidated, so an edited copy is checked again."""

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")


def require_unique(values: Iterable[Hashable], what: str) -> None:
    items = list(values)
    if len(set(items)) != len(items):
        raise refusal("duplicate_entry", f"{what} must be unique")


def require_increasing(times: Sequence[float], what: str) -> None:
    if any(later <= earlier for earlier, later in zip(times, times[1:], strict=False)):
        raise refusal("time_not_increasing", f"{what} must be in strictly increasing time order")


def distance(a: Sequence[float], b: Sequence[float]) -> float:
    return math.dist(a, b)


def mean(values: Sequence[float]) -> float:
    """Exactly rounded sum, so the order of the samples does not change the result."""
    return math.fsum(values) / len(values)


def rmse(errors: Sequence[float]) -> float:
    return math.sqrt(mean([error * error for error in errors]))


def percentile(values: Sequence[float], percent: int) -> float:
    """Nearest-rank percentile: always one of the values, never interpolated."""
    rank = -(-percent * len(values) // 100)
    return sorted(values)[max(rank, 1) - 1]


def share(flags: Sequence[bool]) -> float:
    return sum(flags) / len(flags)
