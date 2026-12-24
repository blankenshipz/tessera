"""Coded refusals, decimal amounts, UTC timestamps and canonical JSON for this package.

Units. Quantities are whole shares (``int``). Prices, money and basis points are ``Decimal`` with
six decimal places, so shares times price is exact and the ledger's identities hold without
float noise. Rates (participation, exposure, drawdown) are plain fractions: 0.01 is 1%.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from enum import Enum
from typing import Any

QUANTUM = Decimal("0.000001")
ZERO = Decimal(0)
BPS = Decimal(10_000)
MAX_QUANTITY = 10**9
MAX_PRICE = Decimal(10**6)
MAX_AMOUNT = Decimal(10**15)
GENESIS = "0" * 64


@dataclass(frozen=True)
class Rejection:
    """Why something was refused. ``code`` is stable and meant for machines, ``message`` for
    people. ``requires_escalation`` says an owner has to decide before a retry can succeed; it is
    advice for an approval flow, and nothing here reads an approval back."""

    code: str
    message: str
    requires_escalation: bool = False
    limit: str | None = None
    observed: Decimal | None = None
    allowed: Decimal | None = None


class ExecutionRefused(ValueError):  # noqa: N818 - condition name, as in the sibling packages
    """A coded refusal. ``str()`` is ``code: detail``."""

    def __init__(self, code: str, detail: str, *, requires_escalation: bool = False) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.rejection = Rejection(code, detail, requires_escalation)


def invalid(detail: str) -> ExecutionRefused:
    return ExecutionRefused("input_invalid", detail)


def decimal(
    value: Any,
    name: str,
    *,
    low: Decimal | int | None = None,
    above: Decimal | int | None = None,
    high: Decimal | int = MAX_AMOUNT,
    exact: bool = False,
) -> Decimal:
    """``value`` with six decimal places. A float is read by its shortest repr. ``exact`` refuses
    a value that would have to be rounded."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise invalid(f"{name} must be a number")
    try:
        found = Decimal(repr(value) if isinstance(value, float) else value)
    except InvalidOperation:
        raise invalid(f"{name} must be a number") from None
    if not found.is_finite():
        raise invalid(f"{name} must be finite")
    # Before any arithmetic: a huge exponent overflows in abs() and quantize().
    if found.copy_abs() > high:
        raise invalid(f"{name} must be at most {high}")
    if low is not None and found < low:
        raise invalid(f"{name} must be at least {low}")
    rounded = quantize(found)
    if exact and rounded != found:
        raise invalid(f"{name} has more than six decimal places")
    if above is not None and rounded <= above:
        raise invalid(f"{name} must be more than {above}")
    return rounded


def quantize(value: Decimal, rounding: str = ROUND_HALF_EVEN) -> Decimal:
    return value.quantize(QUANTUM, rounding=rounding) + ZERO  # + 0 turns -0 into 0


def shares(value: Any, name: str, *, low: int = 0) -> int:
    if type(value) is not int or not low <= value <= MAX_QUANTITY:
        raise invalid(f"{name} must be a whole number from {low} to {MAX_QUANTITY}")
    return value


def text(value: Any, name: str) -> str:
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 200
        or value != value.strip()
        or not value.isprintable()
    ):
        raise invalid(f"{name} must be 1 to 200 printable characters without outer spaces")
    return value


def timestamp(value: Any, name: str = "timestamp") -> str:
    """A UTC time as ``YYYY-MM-DDTHH:MM:SSZ``, so times order as strings."""
    try:
        if (
            isinstance(value, str)
            and datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").strftime("%Y-%m-%dT%H:%M:%SZ")
            == value
        ):
            return value
    except ValueError:
        pass
    raise invalid(f"{name} must be a UTC time like 2030-01-02T14:30:00Z")


def day(value: Any, name: str = "date") -> str:
    try:
        if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise invalid(f"{name} must be a YYYY-MM-DD date")


def plain(value: Any) -> Any:
    """JSON types only. A ``Decimal`` becomes its decimal text; no float is accepted, so no
    record depends on float formatting."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Decimal):
        return format(value + ZERO, "f")
    if isinstance(value, Mapping):
        return {str(plain(k)): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if value is None or isinstance(value, (str, int)):
        return value
    raise TypeError(f"not serializable: {type(value).__name__}")


def digest(value: Any) -> str:
    """SHA-256 of canonical JSON: sorted keys, no spaces, ASCII."""
    content = json.dumps(plain(value), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(content.encode("ascii")).hexdigest()
