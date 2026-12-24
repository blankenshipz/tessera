"""Trailing-only factor returns: market, sector, size, momentum, reversal and
volatility-timed momentum.

**Input.** One record per session and instrument: ``date`` (the session), ``instrument``,
``return`` (the simple total return earned in that session), ``market_cap`` (at its close),
``known_at`` and optionally ``sector``.

**Two clocks.** A row with ``known_at > decision_time`` is excluded before anything else looks at
it. Within what is left, the weights and signals for session *t* use only rows of earlier sessions
that were known by ``formation_utc`` on day *t* (default 13:30 UTC, the earliest US regular open).
Only the return being explained comes from session *t*. A session and instrument may have several
releases: the first is used, so a later correction never rewrites history. Two visible releases of
one session and instrument with the same ``known_at`` are refused, in whatever order they come.

**Factors at session t.** Weights inside a leg are market caps of session *t-1*. A leg holds
``floor(names x leg_fraction)`` names (default 0.3); equal signals fall in instrument order.

* ``market``: the cap-weighted return of all names, with no risk-free rate subtracted.
* ``size``: smallest minus largest by market cap.
* ``momentum``: winners minus losers by the compounded return of sessions *t-252* to *t-22*
  (12 months less the latest one).
* ``reversal``: losers minus winners by the compounded return of sessions *t-21* to *t-1*.
* ``volatility_timed_momentum``: ``momentum`` times ``target_volatility`` over its own annualised
  volatility (root mean square) in the 126 sessions before *t*. There is no leverage cap.
* ``sector``: each sector's cap-weighted return less the market, only if every row used names a
  sector and there are at least two. Otherwise its status is ``control_unavailable``.

A name needs an unbroken window to have a signal. A value that cannot be formed is ``None``. A name
that was held but has no return in session *t* is left out of it, its weight spread over the rest
of its leg, and counted in ``names_without_return``.
"""

from __future__ import annotations

import math
from bisect import bisect_left
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, time
from fractions import Fraction
from typing import Any

from ._common import (
    EvaluationRefused,
    check_day,
    check_rows,
    check_text,
    field,
    finite,
    fraction,
    parse_time,
    positive_int,
    simple_return,
    tags,
    utc_text,
)

FACTORS = ("market", "size", "momentum", "reversal", "volatility_timed_momentum")
AVAILABLE = "available"
CONTROL_UNAVAILABLE = "control_unavailable"


@dataclass(frozen=True)
class FactorWindows:
    """Every window, in sessions, and the other construction choices."""

    momentum_lookback: int = 252
    momentum_skip: int = 21
    reversal_lookback: int = 21
    volatility_lookback: int = 126
    target_volatility: float = 0.12
    periods_per_year: int = 252
    leg_fraction: float = 0.3
    formation_utc: str = "13:30"

    def __post_init__(self) -> None:
        for name in (
            "momentum_lookback",
            "momentum_skip",
            "reversal_lookback",
            "volatility_lookback",
            "periods_per_year",
        ):
            positive_int(getattr(self, name), name)
        finite(self.periods_per_year, "periods_per_year", "parameter_invalid")
        if self.momentum_skip >= self.momentum_lookback:
            raise EvaluationRefused("parameter_invalid", "momentum_skip must be below its lookback")
        if finite(self.target_volatility, "target_volatility", "parameter_invalid") <= 0:
            raise EvaluationRefused("parameter_invalid", "target_volatility must be positive")
        fraction(self.leg_fraction, "leg_fraction", Fraction(1, 2))
        self.formation_time()

    def formation_time(self) -> time:
        try:
            return datetime.strptime(self.formation_utc, "%H:%M").time()
        except (TypeError, ValueError):
            raise EvaluationRefused("parameter_invalid", "formation_utc must be HH:MM") from None


DEFAULT_WINDOWS = FactorWindows()


@dataclass(frozen=True)
class _Row:
    value: float
    cap: float
    sector: str | None
    usable_from: int  # the first session whose formation may use this row


class _History:
    """One instrument's rows by session index, with running sums for window returns."""

    def __init__(self, rows: dict[int, _Row], sessions: int) -> None:
        self.rows = rows
        self.late = [(i, row.usable_from) for i, row in rows.items() if row.usable_from > i + 1]
        self.logs, self.counts, self.wiped = [0.0], [0], [0]
        for index in range(sessions):
            row = rows.get(index)
            lost = row is not None and row.value <= -1.0
            step = 0.0 if row is None or lost else math.log1p(row.value)
            self.logs.append(self.logs[-1] + step)
            self.counts.append(self.counts[-1] + (row is not None))
            self.wiped.append(self.wiped[-1] + lost)

    def log_return(self, start: int, stop: int, session: int) -> float | None:
        """Log return of sessions ``start`` to ``stop - 1``, if all known at ``session``."""
        if start < 0 or self.counts[stop] - self.counts[start] != stop - start:
            return None
        if any(start <= index < stop and usable > session for index, usable in self.late):
            return None
        if self.wiped[stop] > self.wiped[start]:
            return -math.inf
        # Rounded so that equal returns rank as equal despite the running sum's rounding.
        return round(self.logs[stop] - self.logs[start], 12)


def factor_returns(
    rows: Iterable[Mapping[str, Any]],
    *,
    decision_time: Any,
    windows: FactorWindows = DEFAULT_WINDOWS,
) -> dict[str, Any]:
    """Factor returns by session, as a decision at ``decision_time`` could have computed them."""
    decided = parse_time(decision_time, "decision_time")
    first: dict[tuple[str, str], tuple[datetime, Mapping[str, Any]]] = {}
    releases: set[tuple[tuple[str, str], datetime]] = set()
    visible = []
    for row in check_rows(rows):
        if row.get("known_at") is None:
            raise EvaluationRefused("known_at_missing", "every factor row needs known_at")
        known = parse_time(row["known_at"], "known_at")
        if known > decided:
            continue
        visible.append(row)
        key = (check_text(row.get("instrument"), "instrument"), check_day(row.get("date")))
        if known.date().isoformat() < key[1]:
            raise EvaluationRefused("known_before_session", f"{key[0]} on {key[1]}")
        if (key, known) in releases:
            raise EvaluationRefused("duplicate_row", f"{key[0]} on {key[1]} has two equal releases")
        releases.add((key, known))
        if key not in first or known < first[key][0]:
            first[key] = (known, row)
    sessions = sorted({day for _, day in first})
    if len(sessions) < 2:
        raise EvaluationRefused("too_few_sessions", "factors need at least 2 known sessions")

    histories, unlabelled = _histories(first, sessions, windows)
    sectors = sorted({r.sector for h in histories.values() for r in h.rows.values() if r.sector})
    if unlabelled:
        sector = {"status": CONTROL_UNAVAILABLE, "reason": "sector_missing"}
        sector["rows_without_sector"] = unlabelled
    elif len(sectors) < 2:
        sector = {"status": CONTROL_UNAVAILABLE, "reason": "single_sector"}
    else:
        sector = {"status": AVAILABLE, "sectors": sectors}

    out: list[dict[str, Any]] = []
    unpriced = 0
    momentum: list[tuple[float, int] | None] = [None]
    share = fraction(windows.leg_fraction, "leg_fraction", Fraction(1, 2))
    for t in range(1, len(sessions)):
        formed = {
            name: history.rows[t - 1]
            for name, history in histories.items()
            if t - 1 in history.rows and history.rows[t - 1].usable_from <= t
        }
        unpriced += sum(t not in histories[name].rows for name in formed)

        market = _leg_return(formed, t, formed, histories)
        sizes = {name: -row.cap for name, row in formed.items()}
        size_spread = _spread(sizes, share, t, formed, histories)
        year = (t - windows.momentum_lookback, t - windows.momentum_skip)
        signal = _window_signal(year, t, formed, histories)
        momentum.append(_spread(signal, share, t, formed, histories))
        signal = _window_signal((t - windows.reversal_lookback, t), t, formed, histories)
        winners = _spread(signal, share, t, formed, histories)
        point: dict[str, Any] = {
            "date": sessions[t],
            "market": market[0] if market else None,
            "size": size_spread[0] if size_spread else None,
            "momentum": momentum[t][0] if momentum[t] else None,
            "reversal": -winners[0] if winners else None,
            "volatility_timed_momentum": _volatility_timed(momentum, t, windows),
        }
        if sector["status"] == AVAILABLE:
            point["sector"] = {}
            for label in sectors:
                members = [name for name, row in formed.items() if row.sector == label]
                part = _leg_return(members, t, formed, histories)
                known = part is not None and market is not None
                point["sector"][label] = part[0] - market[0] if known else None
        out.append(point)

    status = {}
    for name in FACTORS:
        dates = [point["date"] for point in out if point[name] is not None]
        status[name] = (
            {"status": AVAILABLE, "first_date": dates[0], "sessions": len(dates)}
            if dates
            else {"status": CONTROL_UNAVAILABLE, "reason": "insufficient_history_or_names"}
        )
    return {
        **tags(visible),
        "decision_time": utc_text(decided),
        "windows": asdict(windows),
        "factors": status,
        "sector": sector,
        "names_without_return": unpriced,
        "returns": out,
    }


def _histories(
    first: Mapping[tuple[str, str], tuple[datetime, Mapping[str, Any]]],
    sessions: list[str],
    windows: FactorWindows,
) -> tuple[dict[str, _History], int]:
    """Histories by instrument, and how many rows name no sector."""
    index = {day: i for i, day in enumerate(sessions)}
    at = windows.formation_time()
    cutoffs = [datetime.combine(datetime.fromisoformat(d), at, tzinfo=UTC) for d in sessions]
    grouped: dict[str, dict[int, _Row]] = {}
    unlabelled = 0
    for (name, day), (known, row) in sorted(first.items(), key=lambda item: item[0]):
        cap = field(row, "market_cap")
        if cap <= 0:
            raise EvaluationRefused("value_invalid", "market_cap must be greater than 0")
        label = row.get("sector")
        if label is None or label == "":
            label = None
            unlabelled += 1
        else:
            check_text(label, "sector")
        grouped.setdefault(name, {})[index[day]] = _Row(
            simple_return(row, "return"), cap, label, bisect_left(cutoffs, known)
        )
    return {name: _History(rows, len(sessions)) for name, rows in grouped.items()}, unlabelled


def _leg_return(
    names: Iterable[str],
    session: int,
    formed: Mapping[str, _Row],
    histories: Mapping[str, _History],
) -> tuple[float, int] | None:
    """A leg's cap-weighted return at ``session`` and the first session it is usable from."""
    held = [
        (formed[name].cap, histories[name].rows[session])
        for name in names
        if session in histories[name].rows
    ]
    if not held:
        return None
    total = math.fsum(cap for cap, _ in held)
    value = math.fsum(cap * row.value for cap, row in held) / total
    return value, max(row.usable_from for _, row in held)


def _window_signal(
    window: tuple[int, int],
    session: int,
    formed: Mapping[str, _Row],
    histories: Mapping[str, _History],
) -> dict[str, float]:
    """The window return of every formed name that has one."""
    found = {name: histories[name].log_return(*window, session) for name in formed}
    return {name: value for name, value in found.items() if value is not None}


def _spread(
    signal: Mapping[str, float],
    share: Fraction,
    session: int,
    formed: Mapping[str, _Row],
    histories: Mapping[str, _History],
) -> tuple[float, int] | None:
    """High-signal leg minus low-signal leg. Legs are fixed before returns are looked at."""
    ranked = sorted(signal, key=lambda name: (signal[name], name))
    size = int(len(ranked) * share)
    if size < 1:
        return None
    low = _leg_return(ranked[:size], session, formed, histories)
    high = _leg_return(ranked[-size:], session, formed, histories)
    if low is None or high is None:
        return None
    return high[0] - low[0], max(high[1], low[1])


def _volatility_timed(
    momentum: list[tuple[float, int] | None], t: int, windows: FactorWindows
) -> float | None:
    """Momentum at ``t`` scaled by its volatility in earlier sessions already known at ``t``."""
    start = t - windows.volatility_lookback
    if momentum[t] is None or start < 0:
        return None
    past = momentum[start:t]
    if any(item is None or item[1] > t for item in past):
        return None
    square = math.fsum(item[0] ** 2 for item in past) / len(past)
    volatility = math.sqrt(square * windows.periods_per_year)
    return momentum[t][0] * windows.target_volatility / volatility if volatility > 0 else None
