"""Prices, returns and splits as known at ``as_of``, from market rows or from a ``Panel``.

A price or return counts only when its session is on or before the ``as_of`` day and its row is
known. From a ``Panel`` the returns and splits are the panel package's own, under the panel's
replay policy: a return that spans a halt, is refused, or whose events have not settled is not
used, as in the panel's label betas. Nor is a return across an unresolved split: a null one, or
one dated on a day that is not a session.
"""

from __future__ import annotations

import math
from bisect import bisect_left
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from functools import cached_property
from typing import Any

from tessera_trading_panel import (
    BetaRule,
    Panel,
    PanelRefused,
    PitRow,
    SessionView,
    as_of_view,
    session_return,
)
from tessera_trading_panel.pit import DAILY
from tessera_trading_panel.returns_view import (
    events_on,
    events_settled,
    replay_fields,
    split_multiplier,
)

from ._common import DescriptorRefused, Missing, number
from .inputs import CLOSE, MARKET_FIELDS, SPLIT, TOTAL_RETURN

MIN_BASKET = 2  # a one-name basket would give that name a beta of exactly 1


@dataclass(frozen=True)
class Price:
    session: date
    value: float
    row: PitRow


@dataclass(frozen=True)
class SplitFactor:
    multiplier: float
    rows: tuple[PitRow, ...]
    unsettled: bool  # a split in the span may not be recorded yet
    short: bool = False  # the span goes beyond the security's first or last market row


@dataclass(frozen=True)
class BetaFit:
    value: float
    observations: int
    first: str
    last: str


class MarketView:
    """The market data knowable at ``as_of``."""

    def __init__(self, market: Panel | Iterable[PitRow], as_of: datetime) -> None:
        self._as_of = as_of
        self._today = as_of.date()
        self._view: SessionView | None = None
        rows: Mapping[tuple[str, str, str, str], PitRow]
        if isinstance(market, Panel):
            if as_of > market.as_of:
                raise DescriptorRefused("after_cut", "as_of is after the panel's cut")
            past = [s for s in market.stamps if s.decision_time <= as_of]
            if past:
                self._view = market.view(past[-1].session, at=as_of)
            rows = {} if self._view is None else self._view.rows
            allowed = {stamp.session for stamp in past}
        else:
            rows = as_of_view((row for row in market if row.field in MARKET_FIELDS), as_of)
            allowed = None
        self._cells: dict[str, dict[str, dict[str, PitRow]]] = {f: {} for f in MARKET_FIELDS}
        days: set[str] = set()
        for (entity, name, event_time, dimension), row in rows.items():
            day = event_time[:10]
            if name not in MARKET_FIELDS or dimension != DAILY:
                continue
            if row.value is None and name != SPLIT:  # a null split is unknown, not "no split"
                continue
            if day > self._today.isoformat() or (allowed is not None and day not in allowed):
                continue
            self._cells[name].setdefault(entity, {})[day] = row
            if name != SPLIT:
                days.add(day)
        if self._view is not None:  # returns and splits come from the panel package instead
            self._cells[TOTAL_RETURN], self._cells[SPLIT] = {}, {}
            days = allowed or set()
        self._sessions = sorted(days)
        # From a panel, by security: every day with a split cell, and why a day is unresolved.
        self._split_days: dict[str, set[str]] = {}
        self._unresolved: dict[str, dict[str, str]] = {}
        if self._view is not None:
            self._index_panel_splits(self._view)
        self._returns: dict[str, dict[str, float]] = {}

    @staticmethod
    def check_benchmark(market: Panel | Iterable[PitRow], benchmark: str) -> None:
        """Refuse a benchmark that could never have a return, such as a mistyped one. All rows
        count, whenever known: one whose returns only start later is a gap, not a mistake."""
        field = CLOSE if isinstance(market, Panel) else TOTAL_RETURN
        rows = market.rows if isinstance(market, Panel) else market
        if not any((r.entity, r.field, r.dimension) == (benchmark, field, DAILY) for r in rows):
            raise DescriptorRefused(
                "missing_benchmark", f"{benchmark!r} has no {field} row in the market data"
            )

    @property
    def securities(self) -> frozenset[str]:
        return frozenset(self._cells[CLOSE]) | frozenset(self._cells[TOTAL_RETURN])

    # -- price and splits ------------------------------------------------------------------

    def price(self, security: str, max_age_days: int) -> Price:
        cells = self._cells[CLOSE].get(security)
        if not cells:
            raise Missing("missing_price", f"{security} has no close known")
        day = max(cells)
        age = (self._today - date.fromisoformat(day)).days
        if age > max_age_days:
            raise Missing(
                "price_stale", f"the last close is {day}, {age} days before; {max_age_days} allowed"
            )
        value = number(cells[day], "price_invalid")
        if value <= 0:
            raise Missing("price_invalid", f"the close on {day} is not positive")
        return Price(date.fromisoformat(day), value, cells[day])

    def split_factor(self, security: str, counted: date, priced: date) -> SplitFactor:
        """What turns a share count of ``counted`` into shares as of ``priced``: the product of
        the splits with an ex-date after the first day and up to the second (inverted when the
        price is the older of the two).

        A panel holds no split from before its first session, so a span that starts earlier is
        ``split_history_short``. Otherwise the result is marked ``short`` when the span starts
        before the security's own first market row or ends after its last one (in a panel, its
        closes and splits), whichever of the two days is the later."""
        first, last = sorted((counted.isoformat(), priced.isoformat()))
        used: list[PitRow] = []
        unsettled = short = False
        factor = 1.0
        if self._view is None:
            known = {day for cells in self._cells.values() for day in cells.get(security, ())}
            short = first < min(known, default=last) or last > max(known, default=first)
            for day, row in sorted(self._cells[SPLIT].get(security, {}).items()):
                if first < day <= last:
                    factor *= number(row, "split_unresolved")
                    used.append(row)
        else:
            start = self._view.stamps[0].session
            if first < start:
                raise Missing(
                    "split_history_short",
                    f"the panel starts on {start}; splits since {first} are not known",
                )
            for day, why in sorted(self._unresolved.get(security, {}).items()):
                if first < day <= last:
                    raise Missing("split_unresolved", why)
            # A split announced for after the last session does not show the days before it.
            splits = {d for d in self._split_days.get(security, ()) if d <= self._sessions[-1]}
            known = splits | set(self._cells[CLOSE].get(security, ()))
            short = first < min(known, default=last) or last > max(known, default=first)
            for day in self._sessions:
                if not first < day <= last:
                    continue
                try:
                    split = events_on(self._view, security, day).split
                    factor *= split_multiplier(split) if split else 1.0
                except PanelRefused as error:
                    if error.code == "returns_package_absent":
                        raise
                    raise Missing("split_unresolved", str(error)) from None
                unsettled = unsettled or not events_settled(self._view, security, day)
        if factor <= 0:
            raise Missing("split_unresolved", f"{security} has a split that is not positive")
        return SplitFactor(
            factor if counted <= priced else 1 / factor, tuple(used), unsettled, short
        )

    def _index_panel_splits(self, view: SessionView) -> None:
        """Find, in one pass, the splits a walk over the sessions would pass over: a null one, and
        one dated on a day that is not a session.

        ``view.corrected`` has each security with a row on a corrected day, also when the
        correction is of another security or only of the dividend. So a null split is replaced
        only by an actual split there; no split there leaves it unknown."""
        field = replay_fields(view.replay_policy).split
        found: dict[str, dict[str, Any]] = {}
        for (entity, name, event_time, dimension), row in view.rows.items():
            if (name, dimension) == (field, DAILY):
                found.setdefault(entity, {})[event_time[:10]] = row.value
        for (entity, day), corrected in view.corrected.items():
            if corrected.event_problem:
                found.setdefault(entity, {})[day] = "unknown"
            elif corrected.split:
                found.setdefault(entity, {})[day] = corrected.split
            elif found.get(entity, {}).get(day) is not None:  # withdrawn
                found[entity][day] = ""
        for entity, splits in found.items():
            self._split_days[entity] = set(splits)
            for day, value in splits.items():
                if value is None:
                    why = f"the split of {entity} on {day} is null"
                elif value != "" and day not in view.position:
                    why = f"{entity} has a split on {day}, which is not a session"
                else:
                    continue
                self._unresolved.setdefault(entity, {})[day] = why

    @cached_property
    def _broken(self) -> frozenset[tuple[str, str]]:
        """Each security and session whose return from the session before spans an unresolved
        split."""
        out = set()
        for security, days in self._unresolved.items():
            for day in days:
                at = bisect_left(self._sessions, day)
                if at < len(self._sessions):
                    out.add((security, self._sessions[at]))
        return frozenset(out)

    # -- beta ------------------------------------------------------------------------------

    def _returns_on(self, day: str) -> dict[str, float]:
        """Each security's usable return into ``day``. One across an unresolved split is not
        usable, so it enters neither the security's own beta nor the market. In market rows
        ``total_return`` is given, not derived, so no split row can change it."""
        if day not in self._returns:
            found: dict[str, float] = {}
            if self._view is None:
                for security, cells in self._cells[TOTAL_RETURN].items():
                    if day in cells:
                        value = cells[day].value
                        if isinstance(value, bool) or not isinstance(value, int | float):
                            continue
                        if math.isfinite(value) and value >= -1:
                            found[security] = float(value)
            else:
                for security in self._cells[CLOSE]:
                    if (security, day) in self._broken:
                        continue
                    try:
                        item = session_return(self._view, security, day)
                    except PanelRefused as error:
                        if error.code == "returns_package_absent":
                            raise
                        continue
                    if item is not None and item.adjacent and item.events_settled:
                        found[security] = item.value
            self._returns[day] = found
        return self._returns[day]

    def _market_return(self, day: str, benchmark: str | None) -> float | None:
        found = self._returns_on(day)
        if benchmark is not None:
            return found.get(benchmark)
        if len(found) < MIN_BASKET:
            return None
        return math.fsum(found.values()) / len(found)

    def window(self, rule: BetaRule, benchmark: str | None) -> dict[str, float]:
        """The market return of the latest ``rule.window`` sessions that have one, looking back
        at most ``rule.lookback`` sessions."""
        out: dict[str, float] = {}
        for day in reversed(self._sessions[-rule.lookback :]):
            value = self._market_return(day, benchmark)
            if value is not None:
                out[day] = value
            if len(out) == rule.window:
                break
        return out

    def beta(
        self, security: str, window: Mapping[str, float], rule: BetaRule, max_age_days: int
    ) -> BetaFit:
        """The slope of the security's returns on the market's over ``window``."""
        days = sorted(day for day in window if security in self._returns_on(day))
        if len(days) < rule.min_observations:
            raise Missing(
                "insufficient_beta_observations",
                f"{len(days)} returns, {rule.min_observations} needed",
            )
        # Measured on the calendar, not on the returns: under ``strict_settled`` the usable
        # returns end about 90 days back by design.
        last = self._sessions[-1]
        age = (self._today - date.fromisoformat(last)).days
        if age > max_age_days:
            raise Missing("returns_stale", f"the last session known is {last}, {age} days before")
        ours = [self._returns_on(day)[security] for day in days]
        market = [window[day] for day in days]
        mean_ours, mean_market = math.fsum(ours) / len(days), math.fsum(market) / len(days)
        variance = math.fsum((m - mean_market) ** 2 for m in market)
        if variance <= 0 or min(market) == max(market):  # the second: rounding of a constant
            raise Missing("beta_undefined", "the market return did not move")
        joint = math.fsum(
            (r - mean_ours) * (m - mean_market) for r, m in zip(ours, market, strict=True)
        )
        return BetaFit(joint / variance, len(days), days[0], days[-1])
