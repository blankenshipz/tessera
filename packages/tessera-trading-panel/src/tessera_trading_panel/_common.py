"""Refusals, canonical JSON and strict UTC time parsing shared by the panel modules."""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import UTC, date, datetime
from functools import lru_cache
from typing import Any

_UTC_TEXT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?(Z|\+00:00)"
)
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


class PanelRefused(ValueError):  # noqa: N818 - condition name
    """Something this package will not compute. ``code`` names the reason."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def canonical_bytes(payload: Any) -> bytes:
    """Sorted keys, compact separators, ASCII, no NaN or infinity."""
    text = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    )
    return text.encode("utf-8")


def digest(payload: Any) -> str:
    return hashlib.sha256(canonical_bytes(payload)).hexdigest()


def parse_utc(value: str | datetime, name: str = "time") -> datetime:
    """An aware UTC datetime. Text must be ISO-8601 with ``Z`` or ``+00:00``; a ``datetime``
    must be timezone-aware and is converted. Naive or malformed times are refused."""
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            raise PanelRefused("time_naive", f"{name} has no timezone")
        return value.astimezone(UTC)
    if not isinstance(value, str):
        raise PanelRefused("time_malformed", f"{name} is {type(value).__name__}, not a time")
    return _parse_text(value, name)


@lru_cache(maxsize=1 << 16)
def _parse_text(value: str, name: str) -> datetime:
    if not _UTC_TEXT.fullmatch(value):
        raise PanelRefused("time_malformed", f"{name} must look like 2026-12-01T09:00:00Z")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        raise PanelRefused("time_malformed", f"{name} is not a real time") from None


def parse_moment(value: str | datetime, name: str = "as_of") -> datetime:
    """As :func:`parse_utc`, but a bare ``YYYY-MM-DD`` means that day's 00:00 UTC."""
    if isinstance(value, str) and _DAY.fullmatch(value):
        return parse_utc(f"{value}T00:00:00Z", name)
    return parse_utc(value, name)


def utc_text(moment: datetime) -> str:
    """``...Z`` text, with microseconds only when there are any."""
    return moment.astimezone(UTC).replace(tzinfo=None).isoformat() + "Z"


def check_day(value: Any, name: str = "session") -> str:
    if isinstance(value, str) and _DAY.fullmatch(value):
        try:
            date.fromisoformat(value)
        except ValueError:
            pass
        else:
            return value
    raise PanelRefused("session_malformed", f"{name} must be a real YYYY-MM-DD day")


def finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise PanelRefused("value_invalid", f"{name} is not a finite number")
    return float(value)


def positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise PanelRefused("parameter_invalid", f"{name} must be a positive integer")
    return value
