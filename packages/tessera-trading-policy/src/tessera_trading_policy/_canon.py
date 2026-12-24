"""Refusals, validation, read-only mappings and canonical bytes shared by this package."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
from collections.abc import Mapping
from datetime import datetime
from enum import Enum
from typing import Any, NoReturn


class PolicyError(ValueError):
    """Something this package will not do. ``code`` names the reason, ``detail`` explains it."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


class CannotPlan(Exception):
    """Valid inputs that no plan can be computed from. The planner turns it into the fallback."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class FrozenDict(dict):
    """A read-only dict: equal to, and serialized like, a plain one."""

    def _refuse(self, *_args: Any, **_kwargs: Any) -> NoReturn:
        raise TypeError("this mapping is read-only")

    __setitem__ = __delitem__ = __ior__ = _refuse
    clear = pop = popitem = setdefault = update = _refuse

    def __reduce__(self):
        return (FrozenDict, (dict(self),))


def finite(
    value: Any,
    name: str,
    code: str,
    *,
    low: float | None = None,
    high: float | None = None,
    above: float | None = None,
) -> float:
    """``value`` as a finite float inside the bounds, with -0.0 as 0.0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PolicyError(code, f"{name} must be a number")
    try:
        out = float(value) + 0.0
    except OverflowError:
        out = math.inf
    if not math.isfinite(out):
        raise PolicyError(code, f"{name} must be finite")
    if (low is not None and out < low) or (above is not None and out <= above):
        raise PolicyError(code, f"{name} is too small")
    if high is not None and out > high:
        raise PolicyError(code, f"{name} must be at most {high:g}")
    return out


def utc(value: Any, name: str, code: str) -> str:
    """``value`` if it is ``YYYY-MM-DDTHH:MM:SSZ``. Such times order as strings."""
    try:
        if isinstance(value, str) and (
            datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").strftime("%Y-%m-%dT%H:%M:%SZ") == value
        ):
            return value
    except ValueError:
        pass
    raise PolicyError(code, f"{name} must be a YYYY-MM-DDTHH:MM:SSZ time")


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
    text = json.dumps(plain(value), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return text.encode("ascii")


def digest(value: Any) -> str:
    """SHA-256 of the canonical JSON."""
    return hashlib.sha256(canonical_bytes(value)).hexdigest()
