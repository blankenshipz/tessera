"""The exchange session calendar (``tessera_trading_historicaldata.sessions``)."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import pytest
from tessera_trading_historicaldata.hdnet import COVERAGE_START
from tessera_trading_historicaldata.sessions import (
    CALENDAR_END,
    CALENDAR_START,
    CalendarRangeError,
    closure_name,
    in_calendar_range,
    is_early_close,
    is_session,
    session_close,
    sessions_between,
)

# The NYSE's published table (nyse.com/markets/hours-calendars, read 2026-12-22).
PUBLISHED = {
    2026: "01-01 01-19 02-16 04-03 05-25 06-19 07-03 09-07 11-26 12-25",
    2027: "01-01 01-18 02-15 03-26 05-31 06-18 07-05 09-06 11-25 12-24",
    2028: "01-17 02-21 04-14 05-29 06-19 07-04 09-04 11-23 12-25",
}
SESSIONS_PER_YEAR = {
    2004: 252,
    2006: 251,
    2007: 251,
    2008: 253,
    2012: 250,
    2018: 251,
    2020: 253,
    2021: 252,
    2022: 251,
    2023: 250,
    2024: 252,
    2025: 250,
}


def _year(year):
    return (date(year, 1, 1) + timedelta(days=n) for n in range(366))


@pytest.mark.parametrize("year", PUBLISHED)
def test_the_rules_reproduce_the_published_holiday_table(year):
    closed = [f"{d:%m-%d}" for d in _year(year) if d.year == year and closure_name(d)]
    assert closed == PUBLISHED[year].split()


@pytest.mark.parametrize(("year", "count"), SESSIONS_PER_YEAR.items())
def test_sessions_per_year(year, count):
    assert len(sessions_between(f"{year}-01-01", f"{year}-12-31")) == count


@pytest.mark.parametrize(
    ("day", "name"),
    [
        ("2004-06-11", "Reagan"),
        ("2007-01-02", "Ford"),
        ("2012-10-29", "Sandy"),
        ("2012-10-30", "Sandy"),
        ("2018-12-05", "Bush"),
        ("2025-01-09", "Carter"),
        ("2008-03-21", "Good Friday"),
        ("2024-03-29", "Good Friday"),
        ("2004-12-24", "Christmas"),  # a Saturday holiday, observed on Friday
        ("2022-12-26", "Christmas"),  # a Sunday holiday, observed on Monday
        ("2020-07-03", "Independence"),
        ("2021-07-05", "Independence"),
        ("2022-06-20", "Juneteenth"),
        ("2023-01-02", "New Year"),
    ],
)
def test_holidays_and_special_closures(day, name):
    assert name in closure_name(day)
    assert not is_session(day) and not is_early_close(day)
    with pytest.raises(ValueError, match="not a session"):
        session_close(day)


@pytest.mark.parametrize(
    "day",
    [
        "2004-12-31",  # January 1 falls on a Saturday: not observed on the Friday
        "2010-12-31",
        "2021-12-31",
        "2027-12-31",
        "2021-06-18",  # the exchanges first closed for Juneteenth in 2022
        "2012-10-31",
        "2024-10-14",  # Columbus Day and Veterans Day are sessions
        "2024-11-11",
        "2005-06-01",  # interrupted, but not a scheduled early close
    ],
)
def test_ordinary_sessions(day):
    assert is_session(day) and closure_name(day) is None
    assert not is_early_close(day) and session_close(day) == time(16, 0)


@pytest.mark.parametrize(
    "day",
    [
        "2003-11-28",
        "2003-12-24",
        "2003-12-26",
        "2013-07-03",
        "2017-07-03",
        "2024-07-03",
        "2024-11-29",  # November 1 on a Friday: the fourth Thursday is the 28th
        "2024-12-24",
        "2026-11-27",
        "2028-07-03",
    ],
)
def test_early_closes_are_sessions(day):
    assert is_session(day) and is_early_close(day) and session_close(day) == time(13, 0)


@pytest.mark.parametrize("day", ["2022-07-01", "2021-07-02", "2025-12-26", "2023-12-22"])
def test_days_near_a_holiday_that_close_at_the_regular_time(day):
    assert is_session(day) and not is_early_close(day)


def test_weekends_are_never_sessions():
    day = CALENDAR_START
    while day <= CALENDAR_END:
        if day.weekday() >= 5:
            assert not is_session(day) and closure_name(day) is None
        day += timedelta(days=1)


def test_sessions_between_is_inclusive_and_ordered():
    assert sessions_between("2024-07-03", date(2024, 7, 8)) == [
        date(2024, 7, 3),
        date(2024, 7, 5),
        date(2024, 7, 8),
    ]
    assert sessions_between("2024-07-06", "2024-07-07") == []
    with pytest.raises(ValueError, match="start is after end"):
        sessions_between("2024-07-08", "2024-07-03")


def test_the_range_ends_are_answered_and_everything_beyond_is_refused():
    assert CALENDAR_START.isoformat() == COVERAGE_START
    assert is_session(CALENDAR_START) and not is_session(CALENDAR_END)  # a Sunday
    assert in_calendar_range(CALENDAR_START) and in_calendar_range("2028-12-31")
    for day in ("2003-09-30", date(2029, 1, 1), "2029-01-02"):
        assert not in_calendar_range(day)
        for query in (is_session, is_early_close, session_close, closure_name):
            with pytest.raises(CalendarRangeError):
                query(day)
    for start, end in (("2003-09-30", "2004-01-02"), ("2028-12-01", "2029-01-02")):
        with pytest.raises(CalendarRangeError):
            sessions_between(start, end)


def test_dates_and_iso_strings_only():
    assert is_session(date(2024, 1, 2)) and is_session("2024-01-02")
    for bad in ("20240102", "2024-W01-2", "2024-02-30", "2024-01-02 ", ""):
        with pytest.raises(ValueError):
            is_session(bad)
    for bad in (datetime(2024, 1, 2), 20240102, None):
        with pytest.raises(TypeError):
            is_session(bad)
