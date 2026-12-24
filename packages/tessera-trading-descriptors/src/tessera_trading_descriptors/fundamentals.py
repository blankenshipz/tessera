"""Company facts as known at ``as_of``: the latest balance, and flows over one full year.

**Balances** (equity, shares) use the latest period end on or before the ``as_of`` day.

**Flows** (income statement) cover one year ending on the latest possible day, from either:

* ``annual``: one fact of 350 to 380 days (a 52 or 53 week year included); or
* ``ttm``: four facts of 80 to 100 days each, of the same field, each starting the day after the
  one before it ends, 350 to 380 days together.

For one period end the annual fact is preferred, then the amount that became known last, so a
restatement wins even if it moves the first day or is filed under another field. Many companies
never report the fourth quarter on its own; no quarter is derived by subtraction, so for them the
latest annual fact is used until the next one.

A restated quarter may no longer adjoin its neighbours. Then an older version that does is used and
named in ``superseded``; if there is none, the year is ``quarters_inconsistent`` rather than passed
over for an older one.

A fact whose period ends after the day it became known is mistyped and never used.

A fact's value is checked only when it is used: an old fact that is not a number blanks nothing.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from functools import cached_property

from tessera_trading_panel import PitRow, as_of_view

from ._common import Missing, day_of, number
from .inputs import FactRow, split_dimension
from .rules import DescriptorRule

ANNUAL_DAYS = (350, 380)
QUARTER_DAYS = (80, 100)
MAX_SHIFT_DAYS = 40  # quarters further apart than this have an unreported one between them
_DAY = timedelta(days=1)


@dataclass(frozen=True)
class Amount:
    """A number, the period it covers and the rows it came from. ``start`` is ``None`` for a
    balance."""

    field: str
    basis: str  # instant, member_sum, annual or ttm
    start: date | None
    end: date
    rows: tuple[PitRow, ...]
    ignored_members: tuple[str, ...] = ()  # newer per-class rows that were not used
    superseded: tuple[date, ...] = ()  # ends of quarters used in an older version that adjoins

    @cached_property
    def value(self) -> float:
        return math.fsum(number(row, "fact_not_numeric") for row in self.rows)

    @property
    def known(self) -> datetime:
        return max(row.known for row in self.rows)

    @property
    def members(self) -> tuple[str, ...]:
        return tuple(row.dimension for row in self.rows) if self.basis == "member_sum" else ()


Period = tuple[date, date, str]  # first day, last day, basis


def _days(start: date, end: date) -> int:
    return (end - start).days + 1


def _within(days: int, bounds: tuple[int, int]) -> bool:
    return bounds[0] <= days <= bounds[1]


class FactsView:
    """The facts knowable at ``as_of``, by entity and field."""

    def __init__(self, facts: Iterable[FactRow], as_of: datetime, rule: DescriptorRule) -> None:
        self._rule = rule
        self._today = as_of.date()
        self._rows: dict[tuple[str, str], list[PitRow]] = {}
        wanted = rule.fact_fields
        usable = (fact.pit for fact in facts if fact.field in wanted and not fact.unusable)
        view = as_of_view(usable, as_of)
        for key in sorted(view):
            row = view[key]
            if day_of(row.event_time) <= self._today:  # a period that has not ended has no result
                self._rows.setdefault((row.entity, row.field), []).append(row)

    def _fresh(self, end: date, what: str) -> None:
        age = (self._today - end).days
        if age > self._rule.max_fact_age_days:
            raise Missing(
                "facts_stale",
                f"the latest {what} is dated {end}, {age} days before; "
                f"at most {self._rule.max_fact_age_days} allowed",
            )

    def _usable(self, amount: Amount, what: str) -> Amount:
        self._fresh(amount.end, what)
        _ = amount.value  # raises when a row behind it is not a number
        return amount

    def balance(
        self, entity: str, names: tuple[str, ...], what: str, *, members: bool = False
    ) -> Amount:
        """The latest whole-company balance. With ``members``, a company that has none at all
        uses the sum of its member rows (share classes) of the latest day.

        Member rows never replace a whole-company balance, even a newer one: nothing says that
        they are all there. Newer ones are named in ``ignored_members``."""
        whole: list[Amount] = []
        parts: dict[tuple[date, str], list[PitRow]] = {}
        for name in names:
            for row in self._rows.get((entity, name), ()):
                start, member = split_dimension(row.dimension)
                if start:
                    continue
                end = day_of(row.event_time)
                if not member:
                    whole.append(Amount(name, "instant", None, end, (row,)))
                elif members:
                    parts.setdefault((end, name), []).append(row)
        latest = max((end for end, _ in parts), default=None)
        if whole:  # ``max`` keeps the first of equals, so the order of ``names`` breaks a tie
            best = max(whole, key=lambda amount: (amount.end, amount.known))
            if latest is not None and latest > best.end:
                newer = {
                    r.dimension for (end, _), rows in parts.items() if end > best.end for r in rows
                }
                best = replace(best, ignored_members=tuple(sorted(newer)))
            return self._usable(best, what)
        if latest is None:
            raise Missing(f"missing_{what}", f"{entity} has no {what} fact known")
        name = next(name for name in names if (latest, name) in parts)
        amount = Amount(name, "member_sum", None, latest, tuple(parts[latest, name]))
        self._fresh(latest, what)
        since = self._today - timedelta(days=self._rule.max_fact_age_days)
        expected = {r.dimension for (end, _), rows in parts.items() if end >= since for r in rows}
        absent = sorted(expected - set(amount.members))
        if absent or len(amount.members) < 2:
            raise Missing(
                f"{what}_incomplete",
                f"{latest} has only {', '.join(amount.members)}"
                + (f", without {', '.join(absent)}" if absent else ", one class")
                + ", and no whole-company count is known",
            )
        return self._usable(amount, what)

    def flows(
        self, entity: str, names: tuple[str, ...]
    ) -> tuple[dict[Period, Amount], frozenset[date]]:
        """Every one-year amount, by its days and basis, and the ends of the years whose four
        quarters are known but do not fit together. Of two fields with one period the amount known
        last is used, then the earlier field in ``names``."""
        out: dict[Period, Amount] = {}
        torn: set[date] = set()
        for name in names:
            found: list[Amount] = []
            quarters: dict[date, list[tuple[date, PitRow]]] = {}
            for row in self._rows.get((entity, name), ()):
                start_text, member = split_dimension(row.dimension)
                if not start_text or member:
                    continue
                start, end = day_of(start_text), day_of(row.event_time)
                if _within(_days(start, end), ANNUAL_DAYS):
                    found.append(Amount(name, "annual", start, end, (row,)))
                elif _within(_days(start, end), QUARTER_DAYS):
                    quarters.setdefault(end, []).append((start, row))
            trailing, unfit = _trailing(name, quarters)
            torn |= unfit
            for amount in (*found, *trailing):
                assert amount.start is not None
                period = (amount.start, amount.end, amount.basis)
                held = out.get(period)
                if held is None or amount.known > held.known:
                    out[period] = amount
        return out, frozenset(torn)

    def _check_torn(self, torn: Iterable[date], used: date | None, what: str) -> None:
        """Refuse to pass over a year that is later than the one that would be used."""
        end = max(torn, default=None)
        if end is None or (used is not None and used >= end):
            return
        self._fresh(end, what)
        raise Missing(
            "quarters_inconsistent",
            f"the four quarters of {what} to {end} are known, but no versions of them adjoin and "
            "make one year",
        )

    def flow(self, entity: str, names: tuple[str, ...], what: str) -> Amount:
        found, torn = self.flows(entity, names)
        best = max(found.values(), key=_preference, default=None)
        self._check_torn(torn, None if best is None else best.end, what)
        if best is None:
            raise Missing(f"missing_{what}", f"{entity} has no full year of {what} known")
        return self._usable(best, what)

    def ratio(self, entity: str, names: tuple[str, ...], what: str) -> tuple[Amount, Amount]:
        """The latest ``what`` and revenue that cover exactly the same days, made the same way.

        Only the current period of each end and basis counts. If the two differ there, a restated
        amount has no counterpart: that is a mismatch, not a reason to use a superseded amount or
        an older year."""
        top, top_torn = self.flows(entity, names)
        revenue, revenue_torn = self.flows(entity, self._rule.revenue_fields)
        for found, torn, name in ((revenue, revenue_torn, "revenue"), (top, top_torn, what)):
            if not found:
                self._check_torn(torn, None, name)
                raise Missing(f"missing_{name}", f"{entity} has no full year of {name} known")
        label = f"year with both {what} and revenue"
        ours, theirs = _current(top), _current(revenue)
        latest = max(ours.keys() & theirs.keys(), default=None)
        # A torn year counts only if the other amount has that year as well.
        both = ({end for _, end, _ in top} | top_torn) & (
            {end for _, end, _ in revenue} | revenue_torn
        )
        self._check_torn(
            both & (top_torn | revenue_torn), None if latest is None else latest[0], label
        )
        if latest is None:
            raise Missing("period_mismatch", f"no year has both {what} and revenue")
        self._fresh(latest[0], label)
        shared = ours[latest].keys() & theirs[latest].keys()
        if not shared:
            raise Missing(
                "period_mismatch",
                f"the current {what} and revenue to {latest[0]} start on different days",
            )
        start = max(shared, key=lambda day: _preference(ours[latest][day]))
        pair = ours[latest][start], theirs[latest][start]
        if pair[0].superseded != pair[1].superseded:
            raise Missing(
                "period_mismatch",
                f"a quarter of the year to {latest[0]} was restated for other days in only one of "
                f"{what} and revenue",
            )
        chosen = self._usable(pair[0], label), self._usable(pair[1], label)
        if chosen[1].value <= 0:
            raise Missing("revenue_not_positive", f"revenue to {latest[0]} is not positive")
        return chosen


def _preference(amount: Amount) -> tuple[date, bool, datetime, int, date]:
    """Latest end, then annual, then known last, then the length nearest 365 days, then the
    later start."""
    assert amount.start is not None
    off = abs(_days(amount.start, amount.end) - 365)
    return amount.end, amount.basis == "annual", amount.known, -off, amount.start


def _current(flows: Mapping[Period, Amount]) -> dict[tuple[date, bool], dict[date, Amount]]:
    """By end and whether annual: the amounts known last, by first day. Several remain only when
    they became known together."""
    out: dict[tuple[date, bool], dict[date, Amount]] = {}
    for (start, end, basis), amount in flows.items():
        out.setdefault((end, basis == "annual"), {})[start] = amount
    for key, versions in out.items():
        known = max(amount.known for amount in versions.values())
        out[key] = {start: a for start, a in versions.items() if a.known == known}
    return out


def _trailing(
    name: str, quarters: Mapping[date, list[tuple[date, PitRow]]]
) -> tuple[list[Amount], set[date]]:
    """Four adjoining quarters ending on each quarter end that has them, and the ends where all
    four are known but do not fit.

    Of facts that end on one day, the one known last is preferred, then the one nearest 91 days,
    then the later start. When that one does not fit its neighbours, as after a restatement that
    moves its first day, the next is tried; ``superseded`` then names the quarter."""
    ranked = {
        end: sorted(
            options,
            key=lambda o, end=end: (o[1].known, -abs(_days(o[0], end) - 91), o[0]),
            reverse=True,
        )
        for end, options in quarters.items()
    }

    def chains(end: date, count: int) -> Iterator[tuple[tuple[date, date, PitRow], ...]]:
        """Runs of ``count`` adjoining quarters up to ``end``, oldest first, best run first."""
        for start, row in ranked.get(end, ()):
            if count == 1:
                yield ((start, end, row),)
            else:
                for before in chains(start - _DAY, count - 1):
                    yield (*before, (start, end, row))

    out: list[Amount] = []
    torn: set[date] = set()
    for end in ranked:
        for chain in chains(end, 4):
            start = chain[0][0]
            if _within(_days(start, end), ANNUAL_DAYS):
                old = tuple(e for _, e, row in chain if row.known < ranked[e][0][1].known)
                rows = tuple(row for _, _, row in chain)
                out.append(Amount(name, "ttm", start, end, rows, superseded=old))
                break
        else:
            if _all_known(ranked, end):
                torn.add(end)
    return out, torn


def _all_known(ranked: Mapping[date, list[tuple[date, PitRow]]], end: date) -> bool:
    """Whether each of the three quarters before the one to ``end`` is known, though perhaps some
    days off. A quarter that was never reported leaves a hole of about 91 days instead."""
    for _ in range(3):
        cursor = ranked[end][0][0] - _DAY
        end = min(ranked, key=lambda e: (abs((e - cursor).days), e))
        if abs((end - cursor).days) > MAX_SHIFT_DAYS:
            return False
    return True
