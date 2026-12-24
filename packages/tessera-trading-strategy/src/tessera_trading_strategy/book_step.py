"""The book step: forecasts and an adjusted open tape in, one replayed book out.

One session clock. The forecast for session *t* is formed at *t*'s decision time and trades at
the open of the next session, *t+1*. A period is keyed by that fill session. Its gross return is
what the book held from the previous session's open earned up to this open, before it trades here,
so the book bought at open(t+1) earns open(t+1) -> open(t+2), the window of *t*'s label.

The caller names only the forecast's own session; the fill session always comes from the calendar.
The tape carries no clock, so the caller must supply opens: closes cannot be told from them. What
is checked is that every forecast was made before 09:30 New York on its fill session.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Any
from zoneinfo import ZoneInfo

from tessera_trading_book import (
    BookLimits,
    EnvelopeConfig,
    GuardLimits,
    MarketInputs,
    Planner,
    PlannerConfig,
    ReplayPeriod,
    ReplayResult,
    replay_book,
)

from .errors import FORECAST_NOT_BEFORE_FILL, NON_SESSION_ROW, StrategyError

INVALID_BOOK_INPUTS = "invalid_book_inputs"

NEW_YORK = ZoneInfo("America/New_York")
REGULAR_OPEN = time(9, 30)  # New York wall clock; early closes open at the same time


def _invalid(detail: str) -> StrategyError:
    return StrategyError(INVALID_BOOK_INPUTS, detail)


def session_open(session: str) -> datetime:
    """The regular open of a session date, in UTC."""
    try:
        day = date.fromisoformat(session)
        if day.isoformat() == session:
            return datetime.combine(day, REGULAR_OPEN, NEW_YORK).astimezone(UTC)
    except (TypeError, ValueError):
        pass
    raise _invalid(f"{session!r} is not a YYYY-MM-DD session date")


def _instant(value: Any) -> datetime:
    try:
        moment = datetime.fromisoformat(value) if isinstance(value, str) else value
        if moment.utcoffset() is not None:
            return moment.astimezone(UTC)
    except (AttributeError, ValueError, OverflowError):
        pass
    raise _invalid(f"as_of {value!r} is not a time with a time zone")


@dataclass(frozen=True)
class SessionForecast:
    """The rank scores formed after ``session``, and when: ``as_of`` is the real decision time,
    as ISO text with a zone or an aware datetime."""

    session: str
    as_of: str | datetime
    scores: Mapping[str, float]


@dataclass(frozen=True)
class BookPeriod:
    """One scored period. ``gross_return`` was earned by the book held into ``period``;
    ``turnover`` is what was traded at its open. The forecast fields describe the forecast
    traded there and are None in a period without one."""

    period: str
    gross_return: float
    turnover: float
    forecast_session: str | None
    forecast_as_of: str | None


@dataclass(frozen=True)
class BookRun:
    result: ReplayResult
    periods: tuple[BookPeriod, ...]


def check_forecast_before_fill(as_of: str | datetime, fill_session: str) -> datetime:
    """``as_of`` in UTC if it is before the fill session's open, else a refusal."""
    moment, opens = _instant(as_of), session_open(fill_session)
    if moment >= opens:
        raise StrategyError(
            FORECAST_NOT_BEFORE_FILL,
            f"the forecast made at {moment.isoformat()} cannot trade at the {fill_session} open, "
            f"{opens.isoformat()}",
        )
    return moment


def _records(forecast: SessionForecast, fill_session: str) -> list[dict[str, Any]]:
    """The book's forecast records. A bare score mapping would replace as_of by the period."""
    moment = check_forecast_before_fill(forecast.as_of, fill_session)
    if not isinstance(forecast.scores, Mapping) or not forecast.scores:
        raise _invalid(f"the forecast of {forecast.session} has no scores")
    as_of = moment.isoformat().replace("+00:00", "Z")
    return [
        {"instrument": name, "value": value, "as_of": as_of, "output_type": "rank_score"}
        for name, value in forecast.scores.items()
    ]


def build_replay_periods(
    sessions: Sequence[str],
    forecasts: Iterable[SessionForecast],
    open_tape: Mapping[str, Mapping[str, float]],
    markets: Mapping[str, MarketInputs],
    final_prices: Mapping[str, float] | None = None,
    settlements: Mapping[str, Mapping[str, float]] | None = None,
) -> tuple[ReplayPeriod, ...]:
    """One period per session, from the first fill to the last of ``sessions``.

    ``sessions`` is the calendar, in order and without gaps. ``open_tape`` is entity -> session ->
    adjusted open. ``markets`` is keyed by the forecast's session, as what was known then; each
    forecast needs one, with ``returns`` and ``delisted`` left empty. ``final_prices`` is what a
    holder of a delisted entity was paid, on the tape's scale. It is paid in the first session
    after the entity's last open on the tape, or not at all if the tape ends with it still priced.

    ``settlements`` is session -> entity -> the price a holder is paid there in cash. It is for a
    tape on which an entity can leave and be listed again, which ``final_prices`` cannot say. An
    entity has no open in a session that settles it, and may have one in any later session.
    """
    sessions = tuple(sessions)
    for session in sessions:
        session_open(session)
    if any(a >= b for a, b in itertools.pairwise(sessions)):
        raise _invalid("sessions must be in increasing order without repeats")
    following = dict(itertools.pairwise(sessions))

    by_fill: dict[str, SessionForecast] = {}
    for forecast in forecasts:
        fill = following.get(forecast.session)
        if fill is None:
            raise _invalid(f"the calendar has no session after a forecast of {forecast.session!r}")
        if fill in by_fill:
            raise _invalid(f"two forecasts for {forecast.session}")
        if forecast.session not in markets:
            raise _invalid(f"no market inputs for the forecast of {forecast.session}")
        by_fill[fill] = forecast
    if not by_fill:
        raise _invalid("a book needs at least one forecast")

    known = set(sessions)
    if unknown := sorted(set(markets) - known):
        raise StrategyError(NON_SESSION_ROW, f"market inputs for {unknown[0]!r}, not a session")
    prices: dict[str, dict[str, float]] = {session: {} for session in sessions}
    delisted: dict[str, dict[str, float]] = {session: {} for session in sessions}
    for entity, opens in open_tape.items():
        if unknown := sorted(set(opens) - known):
            raise StrategyError(
                NON_SESSION_ROW, f"{entity!r} has an open on {unknown[0]!r}, not a session"
            )
        for session, price in opens.items():
            prices[session][entity] = price
        if opens and final_prices and entity in final_prices:
            paid = following.get(max(opens))
            if paid is not None:
                delisted[paid][entity] = final_prices[entity]
    for session, paid_out in (settlements or {}).items():
        if session not in known:
            raise StrategyError(NON_SESSION_ROW, f"a settlement on {session!r}, not a session")
        if twice := sorted(set(paid_out) & set(delisted[session])):
            raise _invalid(f"{twice[0]!r} is paid out twice on {session}")
        delisted[session].update(paid_out)

    periods = []
    first = sessions.index(min(by_fill))
    for before, period in itertools.pairwise(sessions[first - 1 :]):
        forecast = by_fill.get(period)
        records = None if forecast is None else _records(forecast, period)
        market = markets.get(before) or MarketInputs(dollar_volume={})
        try:
            periods.append(ReplayPeriod(period, prices[period], market, records, delisted[period]))
        except ValueError as error:
            raise _invalid(f"period {period}: {error}") from error
    return tuple(periods)


def run_book(
    sessions: Sequence[str],
    forecasts: Iterable[SessionForecast],
    open_tape: Mapping[str, Mapping[str, float]],
    markets: Mapping[str, MarketInputs],
    config: PlannerConfig,
    limits: BookLimits,
    *,
    final_prices: Mapping[str, float] | None = None,
    settlements: Mapping[str, Mapping[str, float]] | None = None,
    envelope: EnvelopeConfig | None = None,
    guard_limits: GuardLimits | None = None,
    make_planner: Callable[[], Planner] | None = None,
) -> BookRun:
    """Replay the book over :func:`build_replay_periods`. The book's own refusals, such as an
    invalid score, are its ``ValueError``."""
    forecasts = tuple(forecasts)
    steps = build_replay_periods(sessions, forecasts, open_tape, markets, final_prices, settlements)
    result = replay_book(
        steps,
        config,
        limits,
        envelope=envelope,
        guard_limits=guard_limits,
        make_planner=make_planner,
    )
    following = dict(itertools.pairwise(sessions))
    made_for = {following[forecast.session]: forecast.session for forecast in forecasts}
    return BookRun(
        result,
        tuple(
            BookPeriod(
                period=step.period,
                gross_return=gross,
                turnover=turnover,
                forecast_session=made_for.get(step.period),
                forecast_as_of=step.forecasts[0]["as_of"] if step.forecasts else None,
            )
            for step, gross, turnover in zip(
                steps, result.gross_returns, result.turnover, strict=True
            )
        ),
    )
