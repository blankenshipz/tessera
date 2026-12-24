"""Coded refusals shared by every module in this package."""

from __future__ import annotations

from pydantic import ValidationError
from pydantic_core import PydanticCustomError


class StructuresError(ValueError):
    """A refusal with a stable ``code`` and a readable ``detail``."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def coded(code: str, detail: str) -> PydanticCustomError:
    """An error to raise inside a pydantic validator; ``code`` becomes the error type."""
    return PydanticCustomError(code, "{detail}", {"detail": detail})  # type: ignore[arg-type]


def first_problem(error: ValidationError) -> tuple[str, str]:
    """``(error type, one-line detail)`` of a validation error's first entry."""
    item = error.errors(include_url=False, include_input=False)[0]
    where = ".".join(str(part) for part in item["loc"])
    return item["type"], f"{where}: {item['msg']}" if where else item["msg"]
