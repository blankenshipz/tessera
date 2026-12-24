"""U.S. stock exchange (NYSE and Nasdaq) regular sessions, 2003-10-01 to 2028-12-31.

Standard library only. A day is a *session* when the exchanges held a regular session on it,
including a scheduled early close (13:00 New York instead of 16:00).

Outside ``[CALENDAR_START, CALENDAR_END]`` every query raises :class:`CalendarRangeError`.
The start is the vendor's first covered day. The end is the last day of the NYSE's published
schedule (nyse.com/markets/hours-calendars, 2026 to 2028, read 2026-12-22). Move it only
when the exchange publishes further years. A closure announced later (a day of mourning, a
storm) must be added to ``_SPECIAL_CLOSURES``; no rule can predict one.

Rules, all within this range:

* Closed on Saturdays, Sundays, New Year's Day, Martin Luther King, Jr. Day, Washington's
  Birthday, Good Friday, Memorial Day, Juneteenth (from 2022), Independence Day, Labor Day,
  Thanksgiving Day and Christmas Day.
* A fixed-date holiday on a Sunday is observed on Monday, and on a Saturday on the Friday
  before. New Year's Day is the exception: on a Saturday it is not observed at all, so
  2004-12-31, 2010-12-31, 2021-12-31 and 2027-12-31 are sessions.
* 13:00 close on July 3, on the day after Thanksgiving and on December 24, whenever that day
  is a session; and on 2003-12-26 (a one-off). Unscheduled interruptions (the systems halt
  minutes before the close on 2005-06-01) and late opens are not modelled.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from functools import lru_cache

CALENDAR_START = date(2003, 10, 1)
CALENDAR_END = date(2028, 12, 31)
REGULAR_CLOSE = time(16, 0)  # America/New_York wall clock
EARLY_CLOSE = time(13, 0)

_JUNETEENTH_FROM = 2022
_SPECIAL_CLOSURES = {
    date(2004, 6, 11): "Day of mourning for President Reagan",
    date(2007, 1, 2): "Day of mourning for President Ford",
    date(2012, 10, 29): "Hurricane Sandy",
    date(2012, 10, 30): "Hurricane Sandy",
    date(2018, 12, 5): "Day of mourning for President George H. W. Bush",
    date(2025, 1, 9): "Day of mourning for President Carter",
}
_SPECIAL_EARLY_CLOSES = frozenset({date(2003, 12, 26)})
_ONE_DAY = timedelta(days=1)


class CalendarRangeError(ValueError):
    """The day is outside the calendar's range: whether it is a session is not known here."""


def _as_date(day: date | str) -> date:
    if isinstance(day, str):
        parsed = date.fromisoformat(day)
        if parsed.isoformat() != day:  # fromisoformat also takes 20240102 and 2024-W01-2
            raise ValueError("a day must be YYYY-MM-DD")
        return parsed
    if isinstance(day, datetime) or not isinstance(day, date):
        raise TypeError("a day must be a datetime.date or a YYYY-MM-DD string")
    return day


def _checked(day: date | str) -> date:
    value = _as_date(day)
    if not CALENDAR_START <= value <= CALENDAR_END:
        raise CalendarRangeError(
            f"{value} is outside the exchange calendar ({CALENDAR_START} to {CALENDAR_END})"
        )
    return value


def in_calendar_range(day: date | str) -> bool:
    """Whether the calendar can answer for ``day`` (the one query that never refuses a day)."""
    return CALENDAR_START <= _as_date(day) <= CALENDAR_END


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _easter(year: int) -> date:
    """Gregorian Easter Sunday (the anonymous, or Meeus/Jones/Butcher, algorithm)."""
    a, (b, c) = year % 19, divmod(year, 100)
    d, e = divmod(b, 4)
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    n = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * n) // 451
    month, day = divmod(h + n - 7 * m + 114, 31)
    return date(year, month, day + 1)


def _observed(day: date) -> date:
    return day + timedelta(days={5: -1, 6: 1}.get(day.weekday(), 0))


@lru_cache(maxsize=64)
def _closures(year: int) -> dict[date, str]:
    """Weekday closures dated in ``year``, by name."""
    may_31 = date(year, 5, 31)
    closed = {
        _nth_weekday(year, 1, 0, 3): "Martin Luther King, Jr. Day",
        _nth_weekday(year, 2, 0, 3): "Washington's Birthday",
        _easter(year) - timedelta(days=2): "Good Friday",
        may_31 - timedelta(days=may_31.weekday()): "Memorial Day",
        _observed(date(year, 7, 4)): "Independence Day",
        _nth_weekday(year, 9, 0, 1): "Labor Day",
        _nth_weekday(year, 11, 3, 4): "Thanksgiving Day",
        _observed(date(year, 12, 25)): "Christmas Day",
    }
    new_year = date(year, 1, 1)
    if new_year.weekday() != 5:  # a Saturday New Year's Day is not observed on December 31
        closed[_observed(new_year)] = "New Year's Day"
    if year >= _JUNETEENTH_FROM:
        closed[_observed(date(year, 6, 19))] = "Juneteenth National Independence Day"
    return closed | {day: name for day, name in _SPECIAL_CLOSURES.items() if day.year == year}


def closure_name(day: date | str) -> str | None:
    """The holiday or special closure on a weekday, else None (sessions and weekends)."""
    value = _checked(day)
    return _closures(value.year).get(value)


def is_session(day: date | str) -> bool:
    """Whether the exchanges held a regular session, early closes included."""
    value = _checked(day)
    return value.weekday() < 5 and value not in _closures(value.year)


def is_early_close(day: date | str) -> bool:
    """Whether ``day`` is a session with a scheduled 13:00 close."""
    value = _checked(day)
    if not is_session(value):
        return False
    return (
        (value.month, value.day) in ((7, 3), (12, 24))
        or value == _nth_weekday(value.year, 11, 3, 4) + _ONE_DAY
        or value in _SPECIAL_EARLY_CLOSES
    )


def session_close(day: date | str) -> time:
    """The scheduled regular close, New York wall clock. ``ValueError`` when not a session."""
    value = _checked(day)
    if not is_session(value):
        raise ValueError(f"{value} is not a session")
    return EARLY_CLOSE if is_early_close(value) else REGULAR_CLOSE


def sessions_between(start: date | str, end: date | str) -> list[date]:
    """Every session from ``start`` to ``end``, both included, ascending."""
    first, last = _checked(start), _checked(end)
    if first > last:
        raise ValueError("start is after end")
    days = (first + timedelta(days=n) for n in range((last - first).days + 1))
    return [day for day in days if is_session(day)]
