"""The coded refusal every view and surface raises, and strict loading of evidence."""

from __future__ import annotations

from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

Model = TypeVar("Model", bound=BaseModel)


class ViewRefused(ValueError):  # noqa: N818 - matches the refusal naming of the other packages
    """``code`` is stable. ``reasons`` holds the codes of the checks that failed, if any."""

    def __init__(self, code: str, detail: str, reasons: tuple[str, ...] = ()) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.reasons = reasons

    def payload(self) -> dict[str, Any]:
        body: dict[str, Any] = {"code": self.code, "detail": self.detail}
        if self.reasons:
            body["reasons"] = list(self.reasons)
        return body


def load(model: type[Model], value: Any, what: str) -> Model:
    """Validate evidence. The refusal names the failed fields and never repeats their values."""
    try:
        return model.model_validate(value)
    except ValidationError as error:
        items = error.errors(include_input=False, include_url=False, include_context=False)
    first = items[0]
    where = ".".join(str(part) for part in first["loc"]) or "the document"
    raise ViewRefused(
        "evidence_invalid",
        f"{what} is not valid at {where}: {first['msg']}",
        tuple(dict.fromkeys(item["type"] for item in items)),
    )
