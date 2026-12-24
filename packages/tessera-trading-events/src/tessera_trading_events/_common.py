"""Refusals, canonical JSON and strict UTC time parsing."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime
from typing import Any

_UTC_TEXT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?(Z|\+00:00)"
)
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


class EventsRefused(ValueError):  # noqa: N818 - condition name
    """Input this package will not compute from. ``code`` names the reason."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}")


def canonical_bytes(payload: Any) -> bytes:
    """Sorted keys, compact separators, ASCII, no NaN or infinity."""
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")


def digest(payload: Any) -> str:
    return hashlib.sha256(canonical_bytes(payload)).hexdigest()


def parse_utc(value: Any, name: str) -> datetime:
    """An aware UTC datetime from ``...Z`` or ``+00:00`` text, or from an aware ``datetime``."""
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            raise EventsRefused("time_naive", f"{name} has no timezone")
        try:
            return value.astimezone(UTC)
        except OverflowError:
            raise EventsRefused("time_malformed", f"{name} is out of range in UTC") from None
    if not isinstance(value, str) or not _UTC_TEXT.fullmatch(value):
        raise EventsRefused("time_malformed", f"{name} must look like 2026-12-01T09:00:00Z")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        raise EventsRefused("time_malformed", f"{name} is not a real time") from None


def parse_moment(value: Any, name: str) -> datetime:
    """As :func:`parse_utc`, but a bare ``YYYY-MM-DD`` means that day's 00:00 UTC."""
    if isinstance(value, str) and _DAY.fullmatch(value):
        value = f"{value}T00:00:00Z"
    return parse_utc(value, name)


def parse_day(value: Any, name: str) -> date:
    if isinstance(value, str) and _DAY.fullmatch(value):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    raise EventsRefused("day_malformed", f"{name} must be a real YYYY-MM-DD day")


def utc_text(moment: datetime) -> str:
    return moment.astimezone(UTC).replace(tzinfo=None).isoformat() + "Z"


def listed(values: Any, name: str) -> tuple[Any, ...]:
    """The members of a list parameter. A single text, a mapping or no list at all is refused."""
    if isinstance(values, str | bytes | Mapping) or not isinstance(values, Iterable):
        raise EventsRefused("parameter_invalid", f"{name} must be a list")
    return tuple(values)


def text(value: Any, name: str, code: str = "row_malformed") -> str:
    if not isinstance(value, str) or not value.strip():
        raise EventsRefused(code, f"{name} must be non-empty text")
    return value
