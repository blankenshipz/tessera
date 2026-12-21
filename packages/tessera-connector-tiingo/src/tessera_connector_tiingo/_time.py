"""Vendor timestamp parsing and the two conservative ``known_at`` rules (news and EOD).

Every rule only ever moves ``known_at`` *later* when in doubt. Both rules are pure functions of
vendor data and policy, never of the download time (except a news article with only a
``publishedDate``, which is known at download): the same row then gets the same ``known_at`` on
every run, so a vendor revision found later is a revision in place that the log re-stamps, and
is never backdated. A row whose ``known_at`` is still after the download time is not stored
that run (the kit refuses a ``source_known_at`` after ``retrieved_at``); an overlapping later
run picks it up.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from typing import Any
from zoneinfo import ZoneInfo

from tessera_control.connector_kit import ConnectorError
from tessera_control.dated_rows import format_utc, parse_utc

NEW_YORK = ZoneInfo("America/New_York")
EARLIEST_YEAR = 1990
EOD_AVAILABILITY = ("next_day_0600_et", "same_day_2000_et", "same_day_1730_et")
_FIRST_AVAILABLE = dtime(17, 30)  # most US equity prices (Tiingo EOD docs)
_CORRECTIONS_CLOSED = dtime(20, 0)  # exchanges may correct until 8 PM
_NEXT_DAY = dtime(6, 0)
_INSTANT = re.compile(
    r"^([0-9]{4})-([0-9]{2})-([0-9]{2})[T ]([0-9]{2}):([0-9]{2}):([0-9]{2})"
    r"(?:\.([0-9]{1,9}))?(Z|[+-][0-9]{2}:?[0-9]{2})?$"
)
_DAY = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
# A publishedDate this far after crawlDate is implausible (a source clock or zone error).
IMPLAUSIBLE_PUBLISHED_SECONDS = 86_400
# Instants this close to the end of datetime are refused, so adding a lag never overflows.
_LATEST = datetime.max.replace(tzinfo=UTC) - timedelta(days=2)


def parse_vendor_instant(text: Any) -> datetime | None:
    """A vendor timestamp as an aware UTC datetime, or None when it is not a usable instant.

    No offset means UTC (Tiingo documents both news timestamps as UTC). Fractions beyond
    microseconds round up, so a later ``ceil_utc`` never lands before the vendor's instant."""
    if not isinstance(text, str) or not text:
        return None
    match = _INSTANT.match(text.strip())
    if not match:
        return None
    year, month, day, hour, minute, second, fraction, zone = match.groups()
    micro = 0
    if fraction:
        padded = (fraction + "0" * 9)[:9]
        nanos = int(padded)
        micro = -(-nanos // 1000)  # ceil to microseconds
    try:
        instant = datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second), tzinfo=UTC
        )
        instant += timedelta(microseconds=micro)
        if zone and zone != "Z":
            sign = 1 if zone[0] == "+" else -1
            digits = zone[1:].replace(":", "")
            hours, minutes = int(digits[:2]), int(digits[2:])
            if hours > 23 or minutes > 59:
                return None
            instant -= sign * timedelta(hours=hours, minutes=minutes)
    except (ValueError, OverflowError):
        return None  # an impossible or unrepresentable instant is not a usable timestamp
    if instant.year < EARLIEST_YEAR or instant > _LATEST:
        return None
    return instant


def ceil_utc(instant: datetime) -> str:
    """Seconds-resolution ``...Z`` text rounded *up* (``format_utc`` floors)."""
    instant = instant.astimezone(UTC)
    if instant.microsecond:
        instant = instant.replace(microsecond=0) + timedelta(seconds=1)
    return format_utc(instant)


def news_known_at(
    published: Any, crawled: Any, retrieved_at: str, *, lag_seconds: int = 0
) -> tuple[str, str]:
    """``(known_at, basis)`` for one article, rounded up to the second.

    Both timestamps valid: the later of the two plus the lag, unless ``publishedDate`` is more
    than a day after ``crawlDate`` (implausible; ``crawlDate`` plus the lag is used). Only
    ``crawlDate``: it plus the lag. Only ``publishedDate``: the download time (nothing bounds
    when Tiingo had it). The result is never capped at the download time, so it can lie after
    it: the caller then skips the article this run."""
    p, c = parse_vendor_instant(published), parse_vendor_instant(crawled)
    if p is not None and c is not None:
        if (p - c).total_seconds() > IMPLAUSIBLE_PUBLISHED_SECONDS:
            candidate, basis = c, "crawl_published_implausible"
        else:
            candidate, basis = max(p, c), "max_published_crawl"
    elif c is not None:
        candidate, basis = c, "crawl_only"
    elif p is not None:
        parse_utc(retrieved_at, name="retrieved_at")
        return retrieved_at, "retrieved_fallback"
    else:
        raise ConnectorError(
            "a Tiingo news article has neither a valid publishedDate nor crawlDate"
        )
    try:
        candidate += timedelta(seconds=lag_seconds)
    except OverflowError:  # unreachable for parsed instants; never let it escape
        raise ConnectorError("a Tiingo news article timestamp is out of range") from None
    return ceil_utc(candidate), basis


def eod_known_at(day: str, retrieved_at: str, availability: str) -> tuple[str, bool] | None:
    """``(known_at, provisional)`` for a bar dated ``day``, or None when it is not yet available.

    ``availability`` picks the bound (New York wall-clock time, with daylight saving) and the
    result is exactly that bound, whatever the download time: a bar downloaded before its bound
    is not available (None) and is never stored early. ``provisional`` is true when the bar was
    downloaded before 20:00 New York on its own day (corrections still open), which only
    ``same_day_1730_et`` allows."""
    if not isinstance(day, str) or not _DAY.match(day):
        raise ConnectorError("a Tiingo bar date is not YYYY-MM-DD")
    if availability not in EOD_AVAILABILITY:
        raise ConnectorError(f"eod_availability must be one of {', '.join(EOD_AVAILABILITY)}")
    try:
        d = date.fromisoformat(day)
    except ValueError:
        raise ConnectorError("a Tiingo bar date is not a real date") from None
    retrieved = parse_utc(retrieved_at, name="retrieved_at")

    def at(on: date, clock: dtime) -> datetime:
        return datetime.combine(on, clock, tzinfo=NEW_YORK).astimezone(UTC)

    try:
        if availability == "next_day_0600_et":
            bound = at(d + timedelta(days=1), _NEXT_DAY)
        elif availability == "same_day_2000_et":
            bound = at(d, _CORRECTIONS_CLOSED)
        else:
            bound = at(d, _FIRST_AVAILABLE)
    except OverflowError:
        raise ConnectorError("a Tiingo bar date is out of range") from None
    if retrieved < bound:
        return None
    return format_utc(bound), retrieved < at(d, _CORRECTIONS_CLOSED)


def ingest_window(request: Mapping[str, Any]) -> tuple[str, str]:
    """The ingest window's ``(start, end)`` days, checked."""
    window = request.get("window") or {}
    start, end = window.get("start"), window.get("end")
    if not (_DAY.match(str(start or "")) and _DAY.match(str(end or ""))):
        raise ConnectorError("a Tiingo ingest needs a window (YYYY-MM-DD dates)")
    try:
        first, last = date.fromisoformat(start), date.fromisoformat(end)
    except ValueError:
        raise ConnectorError("the Tiingo window holds an impossible date") from None
    if first > last:
        raise ConnectorError("the Tiingo window starts after it ends")
    return start, end
