"""Where each contestant of the latest paper season stands, and what keeps it from promotion.

Read-only. The contestants, their entries and the promotion gates come from one reading of the
season's ledger, the gates by the rules of ``promotion_readiness.py``. The paper days come from the
``paper-days`` files beside it, read and verified as for the other paper diagnostics
(``_paper_seasons.py``).

**Status.** The first that applies:

``damaged``
    A file that was read, or the folder, cannot be used. Every count is null, as the files cannot
    be relied on.
``day_missing``
    The ledger has an entry later than the newest completed day, and no file says what became of
    it. This is the rule of ``performance.py``. As there, no day file is then read.
``not_read``
    There are completed or abandoned days, but the answer's limit left no room for the latest one,
    so nothing is said about their condition. The counts are still given.
``waiting_on_paper_day``
    The latest day was started and is not finished, or there is no paper day yet.
``abandoned``
    The latest day was given up by the operator.
``active``
    The latest day is completed.

**Counts** come from the files' names and the ledger, so they cover every day even when not every
file is read. A day is pending or missing only if it is later than the newest completed one: a
``.pending`` file before that is left over from a run that never made its entry or stopped while it
cleaned up. Pending files are never opened, as they can go at any moment.

**What is verified.** Completed and abandoned days are read together, the newest first, until
``MAX_DAYS`` or the limit of one answer (``MAX_TOTAL_BYTES``, shared by all contestants) is reached.
Each completed day names the one before it by its digest, which is checked too. ``days_verified``
says how many were read, and ``verification_truncated`` that there are others. Whether a day's
orders or its book make sense is for the other diagnostics to say.

**Promotion.** The gates judge the ledger, not the day files, so this says the same as the promotion
readiness diagnostic. Live promotion is disabled whatever the gates say. Nothing here promotes,
approves or orders anything.
"""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Mapping, Sequence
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
from tessera_trading.order_health import (
    ABANDONED_FORMAT,
    MAX_CONTESTANTS,
    MAX_TOTAL_BYTES,
    SECOND_LOOK_BYTES,
    _abandoned,
)
from tessera_trading.policy_history import _in_force
from tessera_trading.promotion_readiness import (
    ContestantOut,
    GateOut,
    LiveApprovalOut,
    ReasonOut,
    Status,
    TradingPostureOut,
    _overall,
    assess,
    season_gates,
)
from tessera_trading.risk_regime import latest_season
from tessera_trading.safety import LiveExecutionOut, Mode
from tessera_trading.summary import _utc

MAX_DAYS = 400  # files read for one contestant, as for its performance

Problem = Literal[
    "day_folder_unreadable",
    "day_folder_too_large",
    "day_file_unreadable",
    "day_file_too_large",
    "day_record_damaged",
    "day_record_foreign",
    "day_not_committed",
    "day_chain_broken",  # the day does not follow the one before it: a day file is missing
]


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LivePromotionOut(_Out):
    """The fixed statement that goes with every promotion state, ``eligible`` included."""

    state: Literal["disabled"] = "disabled"
    detail: str = (
        "Live promotion is disabled. Trading is paper only, and passing every gate is a statement "
        "about the paper record: it approves and enables nothing."
    )


class ContestantPromotionOut(_Out):
    """``reasons`` is empty only when ``state`` is ``eligible``. It has the gates that are not
    passed, by their names, and then what holds for the whole season or module."""

    state: Status
    reasons: list[ReasonOut]
    gates: list[GateOut]
    live_promotion: LivePromotionOut


class PromotionSummaryOut(_Out):
    """The counts are of all contestants, listed or not, and null without a usable season."""

    state: Status
    summary: str
    reasons: list[ReasonOut]
    contestants_eligible: int | None = None
    contestants_blocked: int | None = None
    contestants_not_determined: int | None = None
    live_promotion: LivePromotionOut


class ContestantStatusOut(_Out):
    """One contestant. The states are explained at the top of this module.

    The ledger's own fields, ``last_entry_session`` and ``last_entry_at``, are given in every
    state. Every other figure is null if it is ``damaged``."""

    contestant_id: str
    contestant: str
    state: Literal[
        "active", "waiting_on_paper_day", "day_missing", "damaged", "abandoned", "not_read"
    ]
    problem: Problem | None = None
    problem_session: str | None = None  # of the file with the problem, by its name
    completed_days: int | None = None
    abandoned_days: int | None = None
    pending_days: int | None = None  # started after the newest completed day, and not finished
    missing_days: int | None = None  # with an entry after the newest completed day, and no file
    last_session: str | None = None  # the newest completed day
    last_abandoned_session: str | None = None
    unfinished_session: str | None = None  # the latest pending day
    missing_session: str | None = None  # the first missing day
    last_entry_session: str | None = None  # the newest session with a committed entry
    last_entry_at: str | None = None  # when the ledger recorded that entry
    days_verified: int | None = None  # completed and abandoned days whose files were read
    verification_truncated: bool = False  # there are others
    budget_reached: bool = False  # because of what one answer may read
    record_digest: str | None = None  # of the newest completed day, if it was read; owner only
    promotion: ContestantPromotionOut


class ContestantsSeasonOut(_Out):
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
    contestants: list[ContestantStatusOut] = []  # in the order they joined


class ContestantsOut(_Out):
    mode: Mode
    live_execution: LiveExecutionOut
    generated_at: str
    posture: TradingPostureOut
    live_approval: LiveApprovalOut
    promotion: PromotionSummaryOut
    latest_paper_season: ContestantsSeasonOut


def _season(ledger: Any) -> dict[str, Any]:
    """The shared reading of the season, which verifies the hash chain, and the same ledger's
    gates and newest entries."""
    found = read_season(ledger)
    entries: dict[str, Mapping[str, Any]] = {}
    for row in ledger.rows("commitments", status="committed"):
        known = entries.get(row["contestant_id"])
        if known is None or row["trading_date"] > known["trading_date"]:
            entries[row["contestant_id"]] = row
    return {**found, "entries": entries, "gates": season_gates(ledger)}


# -- one contestant ------------------------------------------------------------------------


class _Contestant:
    """One contestant while its files are read, from the newest day back. ``damage`` ends that."""

    def __init__(self, season: Mapping[str, Any], row: Mapping[str, Any], owner: bool) -> None:
        self.season, self.row, self.owner = season, row, owner
        self.holder = {"season_id": season["season_id"], "contestant_id": row["contestant_id"]}
        self.folder: int | None = None
        self.damage: dict[str, Any] | None = None
        self.names: dict[str | None, set[str]] = {None: set(), ".pending": set()}
        self.names[".abandoned"] = set()
        self.unfinished: str | None = None
        self.missing: list[str] = []
        self.waiting: list[tuple[str, str]] = []  # (session, suffix) not read, the newest last
        self.following = 0  # the size of the next file
        self.size = 0  # bytes read
        self.verified = 0
        self.budget_reached = False
        self.digest: str | None = None
        self.later: tuple[str, Any] | None = None  # the completed day read last, and its link

    def open(self) -> None:
        ident = self.row["contestant_id"]
        try:
            self.folder = open_day_folder(self.season["folder"], ident)
            if self.folder is not None:
                self.names = day_names(self.folder)
                # As for the performance: a day that finishes during the listing can be left out
                # of it under both names, and a second listing has it.
                if self._missing():
                    self.names = day_names(self.folder)
        except Damaged as damaged:
            self._damaged(damaged.problem)
            return
        completed, abandoned = self.names[None], self.names[".abandoned"]
        if both := completed & abandoned:  # a finished day cannot be given up
            self._damaged("day_record_damaged", max(both))
            return
        committed = self.season["committed"]
        if unknown := [day for day in completed | abandoned if (ident, day) not in committed]:
            self._damaged("day_not_committed", max(unknown))
            return
        self.unfinished = newest_and_unfinished(self.names)[1]
        self.missing = self._missing()
        self.waiting = sorted(
            [(day, "") for day in completed] + [(day, ".abandoned") for day in abandoned]
        )

    def _missing(self) -> list[str]:
        """The committed days after the newest completed one that have no file of any kind."""
        newest = max(self.names[None], default="")
        ident, known = self.row["contestant_id"], self.names[".pending"] | self.names[".abandoned"]
        entries = (day for holder, day in self.season["committed"] if holder == ident)
        return sorted(day for day in entries if day > newest and day not in known)

    def close(self) -> None:
        if self.folder is not None:
            os.close(self.folder)

    def look(self) -> bool:
        """Whether one more file is to be read, whose size is then ``following``."""
        if self.damage or self.missing or not self.waiting or self.verified >= MAX_DAYS:
            return False
        session, suffix = self.waiting[-1]
        try:
            name = f"{session}{suffix}.json"
            size = os.stat(name, dir_fd=self.folder, follow_symlinks=False).st_size
        except OSError:
            size = 0  # the read says what is wrong
        if size > _paper_seasons.MAX_DAY_BYTES:
            self._damaged("day_file_too_large", session)
            return False
        self.following = size
        return True

    def total(self) -> int:
        """All that will have been read of this contestant after the next file."""
        return self.size + self.following

    def read(self) -> None:
        session, suffix = self.waiting.pop()
        self.size += self.following
        try:
            self._read(session, suffix)
        except Damaged as damaged:
            # A link that does not fit is named by the later day, which records it.
            broken = damaged.problem == "day_chain_broken" and self.later is not None
            self._damaged(damaged.problem, self.later[0] if broken else session)
        else:
            self.verified += 1

    def _read(self, session: str, suffix: str) -> None:
        assert self.folder is not None
        file = (self.folder, f"{session}{suffix}.json", session, self.holder)
        if suffix:
            read_day(
                *file,
                lambda found: _abandoned(found, False),  # it must say why
                size=self.following,
                kind=ABANDONED_FORMAT,
                status="abandoned",
            )
            return
        digest, previous = read_day(*file, _links, size=self.following)
        if self.later is None:
            self.digest = digest
        elif self.later[1] != digest:
            raise Damaged("day_chain_broken")
        self.later = (session, previous)
        if session == min(self.names[None]) and previous is not None:
            raise Damaged("day_chain_broken")

    def _damaged(self, problem: str, session: str | None = None) -> None:
        self.damage = {"state": "damaged", "problem": problem, "problem_session": session}

    def out(self, promotion: ContestantPromotionOut) -> ContestantStatusOut:
        return ContestantStatusOut(**self.about(), promotion=promotion)

    def about(self) -> dict[str, Any]:
        """The whole answer but for the promotion, which does not depend on the files."""
        ident = self.row["contestant_id"]
        entry = self.season["entries"].get(ident, {})
        return {
            "contestant_id": ident,
            "contestant": self.row["label"],
            "last_entry_session": entry.get("trading_date"),
            "last_entry_at": entry.get("recorded_at"),
            **(self.damage or self._history()),
        }

    def _history(self) -> dict[str, Any]:
        completed, abandoned = self.names[None], self.names[".abandoned"]
        last, given_up = max(completed, default=None), max(abandoned, default=None)
        pending = {day for day in self.names[".pending"] - abandoned if last is None or day > last}
        return {
            "state": self._state(last, given_up),
            "completed_days": len(completed),
            "abandoned_days": len(abandoned),
            "pending_days": len(pending),
            "missing_days": len(self.missing),
            "last_session": last,
            "last_abandoned_session": given_up,
            "unfinished_session": self.unfinished,
            "missing_session": min(self.missing, default=None),
            "days_verified": self.verified,
            "verification_truncated": bool(self.waiting),
            "budget_reached": self.budget_reached,
            "record_digest": self.digest if self.owner else None,
        }

    def _state(self, last: str | None, given_up: str | None) -> str:
        if self.missing:
            return "day_missing"
        if self.waiting and not self.verified:
            return "not_read"
        latest = max(last or "", given_up or "", self.unfinished or "")
        if not latest or latest == self.unfinished:
            return "waiting_on_paper_day"
        return "abandoned" if latest == given_up else "active"


def _links(record: Mapping[str, Any]) -> tuple[Any, Any]:
    """The digests of a day's record and of the one before it."""
    return record["record_digest"], record.get("previous_record")


def _contestants(
    season: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], owner: bool, budget: int
) -> tuple[list[_Contestant], int]:
    """``(the contestants, what is left of the budget)``. At most ``budget`` bytes are read.

    The next file is always the one that leaves its contestant with the fewest bytes read. So each
    contestant can count on an equal share of the budget, whatever the order they joined in, and
    what one does not need goes to the others."""
    everyone = [_Contestant(season, row, owner) for row in rows]
    try:
        for one in everyone:
            one.open()
        waiting = [one for one in everyone if one.look()]
        while waiting:
            one = min(waiting, key=_Contestant.total)
            if one.following <= budget:
                budget -= one.following
                one.read()
                if one.look():
                    continue
            else:  # no older file stands in for one that does not fit
                one.budget_reached = True
            waiting.remove(one)
        return everyone, budget
    finally:
        for one in everyone:
            one.close()


def _statuses(
    season: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], owner: bool, budget: int
) -> tuple[list[dict[str, Any]], int]:
    found, left = _contestants(season, rows, owner, budget)
    return [one.about() for one in found], left


# -- promotion -----------------------------------------------------------------------------


_SUMMARIES: dict[Status, str] = {
    "eligible": "At least one contestant passes every promotion gate on its paper record.",
    "blocked": "No contestant can be promoted.",
    "not_determined": "Whether a contestant could be promoted cannot be determined.",
}


def _contestant_promotion(
    found: ContestantOut, shared: Sequence[ReasonOut]
) -> ContestantPromotionOut:
    """``shared`` are the reasons that hold for every contestant."""
    reasons = [
        ReasonOut(
            effect="blocks" if gate.state == "failed" else "unknown",
            code=gate.gate,
            detail=gate.detail,
        )
        for gate in found.gates
        if gate.state != "passed"
    ]
    return ContestantPromotionOut(
        state=found.state,
        reasons=[*reasons, *shared],
        gates=found.gates,
        live_promotion=LivePromotionOut(),
    )


def _promotion(
    state: str, reasons: list[ReasonOut], assessed: Sequence[ContestantOut]
) -> PromotionSummaryOut:
    overall, live = _overall(reasons), LivePromotionOut()
    counts: dict[str, int] = {}
    if state == "ok":
        found = Counter(contestant.state for contestant in assessed)
        counts = {
            f"contestants_{name}": found[name] for name in ("eligible", "blocked", "not_determined")
        }
    return PromotionSummaryOut(
        state=overall,
        summary=f"{_SUMMARIES[overall]} {live.detail}",
        reasons=reasons,
        live_promotion=live,
        **counts,
    )


# -- the answer ----------------------------------------------------------------------------


def contestants(
    store: Any, *, owner: bool, mode: Mode = "paper", now: datetime | None = None
) -> ContestantsOut:
    """The whole answer. Without a usable season it has no contestants. ``owner`` says whether the
    caller may read the records' digests."""
    found, _policy = _in_force(store.database_path, owner)
    state, about, season = latest_season(store, _season)
    rows = season.get("contestants", [])
    first = MAX_TOTAL_BYTES - SECOND_LOOK_BYTES
    shown = rows[:MAX_CONTESTANTS]
    listed, left = day_rollup(
        "contestants",
        season,
        shown,
        owner,
        first,
        lambda: _statuses(season, shown, owner, first),
        (MAX_DAYS, _paper_seasons.MAX_DAY_BYTES, _paper_seasons.MAX_DAY_ENTRIES),
    )

    def unknown(one: Mapping[str, Any]) -> bool:
        return one.get("problem") == "day_not_committed"

    # As for the order health: a day that finishes between the read of the ledger and that of its
    # file has an entry that only a second look at the ledger finds.
    if any(unknown(one) for one in listed):
        before = season
        state, about, season = latest_season(store, _season)
        rows = season.get("contestants", [])
        # The others stay as they were read if the ledger still has all that they were checked by.
        same = bool(season) and season["season_id"] == before["season_id"]
        same = same and before["committed"] <= season["committed"]
        kept = {one["contestant_id"]: one for one in listed if same and not unknown(one)}
        again = [row for row in rows[:MAX_CONTESTANTS] if row["contestant_id"] not in kept]
        read, _left = _statuses(season, again, owner, left + SECOND_LOOK_BYTES)
        kept |= {one["contestant_id"]: one for one in read}
        listed = [kept[row["contestant_id"]] for row in rows[:MAX_CONTESTANTS]]
    reasons, assessed, shared = assess(found, state, about, season.get("gates", {}))
    answer: dict[str, Any] = {}
    if season:
        gates = {one.contestant_id: one for one in assessed}
        answer = {
            "contestants_total": len(rows),
            "contestants_truncated": len(rows) > MAX_CONTESTANTS,
            "contestants": [
                ContestantStatusOut(
                    **one, promotion=_contestant_promotion(gates[one["contestant_id"]], shared)
                )
                for one in listed
            ],
        }
    return ContestantsOut(
        mode=mode,
        live_execution=LiveExecutionOut(),
        generated_at=_utc(now or datetime.now(UTC)),
        posture=found,
        live_approval=LiveApprovalOut(),
        promotion=_promotion(state, reasons, assessed),
        latest_paper_season=ContestantsSeasonOut(state=state, **about, **answer),
    )
