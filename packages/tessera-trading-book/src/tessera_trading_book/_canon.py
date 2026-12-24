"""Validation, immutable mappings and canonical bytes shared by the book's modules."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
from collections.abc import Iterable, Mapping
from datetime import date
from enum import Enum
from typing import Any, NoReturn

# Absolute slack for comparing weights that went through float arithmetic.
WEIGHT_TOLERANCE = 1e-12


class FrozenDict(dict):
    """A read-only dict: equal to, and serialized like, a plain one."""

    def _refuse(self, *_args: Any, **_kwargs: Any) -> NoReturn:
        raise TypeError("this mapping is read-only")

    __setitem__ = __delitem__ = __ior__ = _refuse
    clear = pop = popitem = setdefault = update = _refuse

    def __reduce__(self):
        return (FrozenDict, (dict(self),))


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
        raise ValueError(f"{name} must be a number")
    try:
        finite = math.isfinite(value)
    except OverflowError:  # an integer too large for a float
        finite = False
    if not finite:
        raise ValueError(f"{name} must be finite")
    if low is not None and value < low:
        raise ValueError(f"{name} must be at least {low:g}")
    if above is not None and value <= above:
        raise ValueError(f"{name} must be more than {above:g}")
    if high is not None and value > high:
        raise ValueError(f"{name} must be at most {high:g}")
    return float(value)


def numbers(values: Mapping[str, Any], name: str, **bounds: float) -> FrozenDict:
    """A read-only copy sorted by symbol, every value checked by :func:`number`."""
    if not isinstance(values, Mapping):
        raise ValueError(f"{name} must be a mapping of symbol to number")
    for symbol in values:
        if not isinstance(symbol, str) or not symbol:
            raise ValueError(f"{name} has a symbol that is not a non-empty string")
    return FrozenDict({s: number(values[s], f"{name}[{s!r}]", **bounds) for s in sorted(values)})


def book_weights(values: Mapping[str, Any], name: str) -> FrozenDict:
    """Long-only weights of NAV: finite, not negative, summing to at most one. Zeros dropped."""
    checked = numbers(values, name, low=0.0)
    if math.fsum(checked.values()) > 1.0 + 1e-9:
        raise ValueError(f"{name} sum to more than 1")
    return FrozenDict({s: w for s, w in checked.items() if w > 0.0})


def capped_sum(
    values: Mapping[str, float], cap: float, *, fixed: Iterable[str] = ()
) -> dict[str, float]:
    """Remove float noise above ``cap`` from the largest weight, so the sum is really <= cap.
    ``fixed`` names are never touched, even if noise then remains."""
    out = dict(values)
    fixed = frozenset(fixed)
    while (excess := math.fsum(out.values()) - cap) > 0.0:
        free = [s for s, w in out.items() if s not in fixed and w > 0.0]
        if not free:
            break
        largest = min(free, key=lambda s: (-out[s], s))
        out[largest] = max(0.0, min(out[largest] - excess, math.nextafter(out[largest], 0.0)))
    return out


def symbols(values: Iterable[str], name: str) -> frozenset[str]:
    if isinstance(values, (str, bytes)):
        raise ValueError(f"{name} must be a collection of symbols, not one string")
    found = frozenset(values)
    if any(not isinstance(s, str) or not s for s in found):
        raise ValueError(f"{name} has a symbol that is not a non-empty string")
    return found


def session(value: Any, name: str = "period") -> str:
    """A ``YYYY-MM-DD`` date, so periods order as strings."""
    try:
        if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise ValueError(f"{name} must be a YYYY-MM-DD date")


def plain(value: Any) -> Any:
    """JSON types only. Dataclasses become objects of their fields; -0.0 becomes 0.0."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {str(plain(k)): plain(v) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        return sorted(plain(v) for v in value)
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, float):
        return value + 0.0
    if value is None or isinstance(value, (str, int)):
        return value
    raise TypeError(f"not serializable: {type(value).__name__}")


def canonical_bytes(value: Any) -> bytes:
    return json.dumps(plain(value), sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
        "ascii"
    )


def digest(value: Any) -> str:
    """SHA-256 of the canonical JSON."""
    return hashlib.sha256(canonical_bytes(value)).hexdigest()
