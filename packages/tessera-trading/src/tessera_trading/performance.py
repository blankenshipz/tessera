"""How each contestant's paper book has done since it started, as recorded.

Read-only. The contestants come from the latest paper season's ledger, and their days from the
``paper-days`` files beside it, read and verified as for the exposure diagnostic
(``_paper_seasons.py``). A day's equity is that of the exposure diagnostic: cash and the positions
at their marks, after the simulated fill and its cost. The curve starts at the starting cash that
every day's inputs record, and has one point for each completed paper day.

**All days or none.** Return, drawdown and the counts of winning, losing and flat days are given
only when every completed day was read. A curve with days missing would hide a loss or a peak in
them, so then these figures are null and only the latest equity and the number of days are given.
Days are left out when there are more than ``MAX_DAYS`` of them, or when they do not fit in what one
answer may read (``MAX_TOTAL_BYTES``, shared by all contestants); flags say which.

One rule covers files that cannot be used: when any file that is read fails, the contestant is
``damaged``, the file is named and no figure is given. Every day's record names the one before it by
its digest, so a file that is missing before a later one is noticed too, when the whole curve is
read.

**A missing newest day.** No later record names the newest day, so only the ledger can show that its
file is missing. A paper day writes its ``.pending`` file before its ledger entry and removes it
only after the day file or the ``.abandoned`` file is there. So a committed entry later than the
newest completed day that has none of the three has no known outcome: its file or the whole folder
was removed, or the forecast was committed without a paper day, which the tournament allows. These
cannot be told apart, so the contestant is ``day_missing``, not ``damaged``, and has no figure, as
an older equity could pass for the latest. A later day that is pending is named as
``unfinished_session`` and one that was abandoned left the book as it was, so neither withholds the
figures.

Contestants compete, so nothing is added up over them. Amounts are simulated, and the marks are
values of the adjusted price tape, neither prices in dollars nor current.
"""

from __future__ import annotations

import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from tessera_trading import _paper_seasons
from tessera_trading._day_rollups import day_rollup
from tessera_trading._paper_seasons import (
    Damaged,
    day_names,
    newest_and_unfinished,
    open_day_folder,
    read_day,
    read_season,
)
from tessera_trading.exposure import book_equity, recorded_book
from tessera_trading.order_health import MAX_CONTESTANTS, MAX_TOTAL_BYTES, SECOND_LOOK_BYTES
from tessera_trading.policy_history import _in_force
from tessera_trading.promotion_readiness import TradingPostureOut
from tessera_trading.risk_regime import _number, latest_season
from tessera_trading.safety import LiveExecutionOut, Mode
from tessera_trading.summary import _utc

MAX_DAYS = 400  # completed days of one contestant: more than a year of sessions
FLAT_TOLERANCE = 1e-9  # relative: two equities this close differ by float rounding only

Problem = Literal[
    "day_folder_unreadable",
    "day_folder_too_large",
    "day_file_unreadable",
    "day_file_too_large",
    "day_record_damaged",
    "day_record_foreign",
    "day_not_committed",
    "day_chain_broken",  # the day does not follow the one before it: a day file is missing
    "book_invalid",
]


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ContestantPerformanceOut(_Out):
    """One contestant. Names that end in ``_pct`` are percentages, not fractions: 5.0 is 5%.
    Equities are simulated amounts, like the exposure's ``cash``.

    ``recorded``: the latest equity is known. The return, the drawdown and the three counts are
    then null only if ``paper_days_truncated``. ``not_read``: it has completed days, but the
    answer's limit left no room for even the newest one. ``day_missing``: the ledger has an entry
    after the newest completed day, if there is one, with no file that says what became of it, so
    the latest equity is not known. ``damaged``: every figure is null, as for ``day_missing``."""

    contestant_id: str
    contestant: str
    state: Literal["recorded", "no_paper_days", "not_read", "day_missing", "damaged"]
    problem: Problem | None = None
    problem_session: str | None = None  # of the file with the problem, by its name
    paper_days: int | None = None  # all completed days, by their files' names and the ledger
    paper_days_truncated: bool = False  # not all of them were read, so there is no curve
    budget_reached: bool = False  # because of what one answer may read, not of ``MAX_DAYS``
    last_session: str | None = None  # the newest completed day
    marked_session: str | None = None  # the session of its fill, which ``latest_equity`` is at
    unfinished_session: str | None = None  # a later day that was started and has no day file
    missing_session: str | None = None  # the first later day with an entry and no file at all
    synthetic: bool | None = None  # whether the newest day says that its prices are made up
    starting_equity: float | None = None  # the starting cash
    latest_equity: float | None = None
    cumulative_return_pct: float | None = None  # 100 * (latest / starting - 1)
    max_drawdown_pct: float | None = None  # the largest fall from an earlier peak; never below 0
    winning_days: int | None = None  # days that ended above the day before, or above the start
    losing_days: int | None = None
    flat_days: int | None = None  # equal, but for float rounding
    record_digest: str | None = None  # of the newest completed day; owner only


class PerformanceSeasonOut(_Out):
    state: Literal[
        "ok", "no_paper_runs", "data_not_configured", "config_invalid", "not_installed", "refused"
    ]
    problem: str | None = None  # the ledger's refusal code, or the missing package
    season_id: str | None = None
    last_recorded_at: str | None = None
    unreadable_seasons: int = 0  # any of them could be later than the one shown
    truncated: bool = False
    contestants_total: int | None = None
    contestants_truncated: bool = False
    contestants: list[ContestantPerformanceOut] = []  # in the order they joined


class PerformanceOut(_Out):
    mode: Mode
    live_execution: LiveExecutionOut
    generated_at: str
    posture: TradingPostureOut
    latest_paper_season: PerformanceSeasonOut


@dataclass(frozen=True)
class _Day:
    """What is kept of one completed day."""

    session: str
    marked: str
    start: float
    equity: float
    synthetic: bool | None
    digest: str
    previous: Any  # the digest of the day before, as this one records it


# -- the figures ---------------------------------------------------------------------------


def _day(record: Mapping[str, Any]) -> _Day:
    marked, positions, cash = recorded_book(record)
    equity = book_equity(positions, cash)
    try:
        start = _number(record["inputs"]["settings"]["starting_cash"])
    except (LookupError, TypeError):
        start = None
    if equity is None or start is None or start <= 0:
        raise Damaged("book_invalid")
    synthetic = record.get("synthetic")
    return _Day(
        session=record["session"],
        marked=marked,
        start=start,
        equity=equity,
        synthetic=synthetic if isinstance(synthetic, bool) else None,
        digest=record["record_digest"],
        previous=record.get("previous_record"),
    )


def _curve(days: Sequence[_Day]) -> dict[str, Any]:
    """The figures of the whole curve. ``days`` are all completed days, the oldest first."""
    start = peak = before = days[0].start
    fall, winning, losing, flat = 0.0, 0, 0, 0
    for day in days:
        if math.isclose(day.equity, before, rel_tol=FLAT_TOLERANCE):
            flat += 1
        elif day.equity > before:
            winning += 1
        else:
            losing += 1
        peak, before = max(peak, day.equity), day.equity
        fall = max(fall, 1.0 - day.equity / peak)
    gain, fall = _number(100.0 * (before / start - 1.0)), _number(100.0 * fall)
    if gain is None or fall is None:  # too large for a float
        raise Damaged("book_invalid")
    return {
        "cumulative_return_pct": gain,
        "max_drawdown_pct": fall,
        "winning_days": winning,
        "losing_days": losing,
        "flat_days": flat,
    }


# -- one contestant ------------------------------------------------------------------------


class _Contestant:
    """One contestant while its files are read. ``damage`` ends that.

    It is read in two steps: the newest day, for the latest equity, and then all the others, from
    the oldest on. A step is taken as a whole or not at all."""

    def __init__(self, season: Mapping[str, Any], row: Mapping[str, Any], owner: bool) -> None:
        self.season, self.row, self.owner = season, row, owner
        self.holder = {"season_id": season["season_id"], "contestant_id": row["contestant_id"]}
        self.folder: int | None = None
        self.damage: dict[str, Any] | None = None
        self.unfinished: str | None = None
        self.missing: str | None = None
        self.sessions: list[str] = []  # all completed days, the oldest first
        self.sizes: dict[str, int] = {}  # of the files that may be read
        self.steps: list[list[str]] = []  # that were not taken
        self.newest: _Day | None = None
        self.curve: dict[str, Any] | None = None

    def open(self) -> None:
        ident = self.row["contestant_id"]
        names: dict[str | None, set[str]] = {None: set(), ".pending": set(), ".abandoned": set()}
        try:
            self.folder = open_day_folder(self.season["folder"], ident)
            if self.folder is not None:
                names = day_names(self.folder)
                # A day that finishes during the listing can be left out of it under both names.
                # Its file was there before its pending one went, so a second listing has it.
                if self._missing(names):
                    names = day_names(self.folder)
        except Damaged as damaged:
            self._damaged(damaged.problem)
            return
        if both := names[None] & names[".abandoned"]:  # a finished day cannot be given up
            self._damaged("day_record_damaged", max(both))
            return
        # The ledger is asked about every day, so that the number of days is right even when not
        # all of them are read.
        committed = self.season["committed"]
        if unknown := [day for day in names[None] if (ident, day) not in committed]:
            self._damaged("day_not_committed", max(unknown))
            return
        self.unfinished = newest_and_unfinished(names)[1]
        self.missing = self._missing(names)
        self.sessions = sorted(names[None])
        if self.sessions and self.missing is None:  # else no file could give the latest equity
            self.steps = [self.sessions[-1:]]
            if len(self.sessions) <= MAX_DAYS:
                self.steps.append(self.sessions[:-1])
            self._measure([session for step in self.steps for session in step])

    def _missing(self, names: Mapping[str | None, set[str]]) -> str | None:
        """The first committed day after the newest completed one that has no file of any kind."""
        newest = max(names[None], default="")
        ident, known = self.row["contestant_id"], names[".pending"] | names[".abandoned"]
        entries = (day for holder, day in self.season["committed"] if holder == ident)
        return min((day for day in entries if day > newest and day not in known), default=None)

    def _measure(self, sessions: Sequence[str]) -> None:
        assert self.folder is not None
        for session in sessions:
            name = f"{session}.json"
            try:
                size = os.stat(name, dir_fd=self.folder, follow_symlinks=False).st_size
            except OSError:
                size = 0  # the read says what is wrong
            if size > _paper_seasons.MAX_DAY_BYTES:
                self._damaged("day_file_too_large", session)
                return
            self.sizes[session] = size

    def close(self) -> None:
        if self.folder is not None:
            os.close(self.folder)

    def waits(self) -> bool:
        return self.damage is None and bool(self.steps)

    def needs(self) -> int:
        """The bytes of the next step."""
        return sum(self.sizes[session] for session in self.steps[0])

    def total(self) -> int:
        """All that will have been read of this contestant after the next step."""
        return self.needs() + (0 if self.newest is None else self.sizes[self.newest.session])

    def read(self) -> int:
        """Take the next step. Returns the bytes that it used, of what it needed."""
        used, days = 0, []
        step = self.steps.pop(0)
        at: str | None = None
        try:
            for at in step:
                used += self.sizes[at]
                days.append(self._read(at))
            if self.newest is None:
                [self.newest] = days
                return used
            days.append(self.newest)
            before = None
            for day in days:
                at = day.session
                if day.previous != before:
                    raise Damaged("day_chain_broken")
                if day.start != self.newest.start:  # a contestant's settings cannot change
                    raise Damaged("book_invalid")
                before = day.digest
            self.curve = _curve(days)
        except Damaged as damaged:
            self._damaged(damaged.problem, at)
        return used

    def _read(self, session: str) -> _Day:
        assert self.folder is not None
        size = self.sizes[session]
        return read_day(self.folder, f"{session}.json", session, self.holder, _day, size=size)

    def _damaged(self, problem: str, session: str | None = None) -> None:
        self.damage = {"state": "damaged", "problem": problem, "problem_session": session}

    def out(self) -> ContestantPerformanceOut:
        about = {"contestant_id": self.row["contestant_id"], "contestant": self.row["label"]}
        return ContestantPerformanceOut(**about, **(self.damage or self._history()))

    def _history(self) -> dict[str, Any]:
        about = {
            "paper_days": len(self.sessions),
            "last_session": max(self.sessions, default=None),
            "unfinished_session": self.unfinished,
        }
        if self.missing is not None:
            return {**about, "state": "day_missing", "missing_session": self.missing}
        found: dict[str, Any] = {
            **about,
            "state": "not_read" if self.sessions else "no_paper_days",
            "paper_days_truncated": bool(self.sessions) and self.curve is None,
            "budget_reached": bool(self.steps),  # a step was left that did not fit
        }
        if (newest := self.newest) is None:
            return found
        return {
            **found,
            "state": "recorded",
            "marked_session": newest.marked,
            "synthetic": newest.synthetic,
            "starting_equity": newest.start,
            "latest_equity": newest.equity,
            "record_digest": newest.digest if self.owner else None,
            **(self.curve or {}),
        }


def _contestants(
    season: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], owner: bool, budget: int
) -> tuple[list[ContestantPerformanceOut], int]:
    """``(the contestants, what is left of the budget)``. At most ``budget`` bytes are read.

    The next step is always the one that leaves its contestant with the fewest bytes read. So a
    contestant whose days fit in an equal share of the budget always has its whole curve, whatever
    the order they joined in, and what one does not need goes to the others. A step that does not
    fit is not begun, as a part of a curve is of no use."""
    everyone = [_Contestant(season, row, owner) for row in rows]
    try:
        for one in everyone:
            one.open()
        waiting = [one for one in everyone if one.waits()]
        while waiting:
            one = min(waiting, key=_Contestant.total)
            if one.needs() <= budget:
                budget -= one.read()
                if one.waits():
                    continue
            waiting.remove(one)
        return [one.out() for one in everyone], budget
    finally:
        for one in everyone:
            one.close()


def performance(
    store: Any, *, owner: bool, mode: Mode = "paper", now: datetime | None = None
) -> PerformanceOut:
    """The whole answer. Without a usable season it has no contestants. ``owner`` says whether the
    caller may read the records' digests."""
    found, _policy = _in_force(store.database_path, owner)
    state, about, season = latest_season(store, read_season)
    rows = season.get("contestants", [])
    first = MAX_TOTAL_BYTES - SECOND_LOOK_BYTES
    shown = rows[:MAX_CONTESTANTS]
    listed, left = day_rollup(
        "performance",
        season,
        shown,
        owner,
        first,
        lambda: _contestants(season, shown, owner, first),
        (MAX_DAYS, FLAT_TOLERANCE, _paper_seasons.MAX_DAY_BYTES, _paper_seasons.MAX_DAY_ENTRIES),
    )
    # As for the order health: a day that finishes between the read of the ledger and that of its
    # file has an entry that only a second look at the ledger finds.
    if any(one.problem == "day_not_committed" for one in listed):
        before = season
        state, about, season = latest_season(store, read_season)
        rows = season.get("contestants", [])
        # The others stay as they were read if the ledger still has all that they were checked by.
        same = bool(season) and season["season_id"] == before["season_id"]
        same = same and before["committed"] <= season["committed"]
        kept = {
            one.contestant_id: one for one in listed if same and one.problem != "day_not_committed"
        }
        again = [row for row in rows[:MAX_CONTESTANTS] if row["contestant_id"] not in kept]
        read, _left = _contestants(season, again, owner, left + SECOND_LOOK_BYTES)
        kept |= {one.contestant_id: one for one in read}
        listed = [kept[row["contestant_id"]] for row in rows[:MAX_CONTESTANTS]]
    contestants: dict[str, Any] = {}
    if season:
        contestants = {
            "contestants_total": len(rows),
            "contestants_truncated": len(rows) > MAX_CONTESTANTS,
            "contestants": listed,
        }
    return PerformanceOut(
        mode=mode,
        live_execution=LiveExecutionOut(),
        generated_at=_utc(now or datetime.now(UTC)),
        posture=found,
        latest_paper_season=PerformanceSeasonOut(state=state, **about, **contestants),
    )
