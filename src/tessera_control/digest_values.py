"""One spelling for numbers inside contract digests.

``store.canonical_digest`` is the only encoder and hash. These helpers prepare a payload for
it, because a float written by a JSON encoder depends on that encoder: a digested float is
written as decimal text instead, and :func:`contract_digest` refuses any float left over.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from .store import canonical_digest

NON_FINITE = "non_finite"
NON_STRING_KEY = "non_string_key"
UNSUPPORTED = "unsupported"


class DigestValueError(ValueError):
    """A value has no canonical form; ``code`` says why."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def decimal_string(value: int | float) -> str:
    """Write a number as plain decimal text: ``0.02``, ``10`` or ``0.0000001``.

    A float gets the shortest decimal that reads back as the same float. There is no exponent,
    trailing zero or negative zero, so ``1`` and ``1.0`` agree, as do ``-0.0`` and ``0.0``.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DigestValueError(UNSUPPORTED, "Only a number has a decimal form.")
    if isinstance(value, int):
        try:
            return int.__repr__(value)
        except ValueError as error:
            raise DigestValueError(UNSUPPORTED, "The integer has too many digits.") from error
    if not math.isfinite(value):
        raise DigestValueError(NON_FINITE, "A digested number must be finite.")
    # float.__repr__ gives the shortest decimal; Decimal only removes its exponent, exactly.
    text = format(Decimal(float.__repr__(value)), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def tagged_value(value: Any) -> Any:
    """Copy a free-form JSON value into the form that may be digested.

    A number becomes ``{"number": "<decimal>"}`` and an object ``{"object": {...}}``. The tags
    keep the number ``0.5`` apart from the text ``"0.5"``, and from an object that spells out
    a tag itself. Other values, including booleans, stay as they are.
    """
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, (int, float)):
        return {"number": decimal_string(value)}
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            # JSON would write the keys 1 and "1" the same way.
            raise DigestValueError(NON_STRING_KEY, "Object keys must be strings.")
        return {"object": {key: tagged_value(item) for key, item in value.items()}}
    if isinstance(value, (list, tuple)):
        return [tagged_value(item) for item in value]
    raise DigestValueError(UNSUPPORTED, "The value is not a JSON value.")


def _refuse_uncanonical(value: Any) -> None:
    if isinstance(value, float):
        raise DigestValueError(UNSUPPORTED, "A digest payload cannot hold a raw float.")
    if isinstance(value, dict):
        if not all(isinstance(key, str) for key in value):
            raise DigestValueError(NON_STRING_KEY, "Object keys must be strings.")
        for item in value.values():
            _refuse_uncanonical(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _refuse_uncanonical(item)


def contract_digest(payload: dict[str, Any]) -> str:
    """Return the repository's canonical digest, refusing raw floats and non-string keys."""
    _refuse_uncanonical(payload)
    return canonical_digest(payload)
