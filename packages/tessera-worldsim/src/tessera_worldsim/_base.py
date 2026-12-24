"""Shared field types and the coded refusal used by every contract in this package."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from pydantic_core import PydanticCustomError

Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Identifier = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Finite = Annotated[float, Field(allow_inf_nan=False)]


class Contract(BaseModel):
    """Strict, closed and immutable. Sequences are lists so a JSON round trip revalidates."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


def refusal(code: str, detail: str) -> PydanticCustomError:
    """A ``ValueError`` with a stable code: ``.type`` here, ``type`` in ``ValidationError``."""
    return PydanticCustomError(code, "{detail}", {"detail": detail})


def refusal_codes(error: ValidationError) -> list[str]:
    """The error codes of a failed validation, in order."""
    return [item["type"] for item in error.errors()]
