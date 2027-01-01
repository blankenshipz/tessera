"""How the simulated paper orders of each contestant went, as recorded.

Read-only. The contestants come from the latest paper season's ledger, and their days from the
``paper-days`` files beside it, read and verified as for the exposure diagnostic
(``_paper_seasons.py``). Orders are counted from the ``paper_fill`` stage of the newest completed
days, and days that were given up from their own ``.abandoned`` files.

One rule covers files that cannot be used: when any file that is read fails, the contestant is
``damaged``, the file is named and no count is given, because a count without it would be wrong.

One answer reads a limited number of bytes (``MAX_TOTAL_BYTES``), shared by all contestants. What
that leaves out is always said: by a ``truncated`` flag, and by null in place of a count of nothing.
A file counts with its size on disk even when its kept record stands in for the read. So what an
answer leaves out depends only on the files, never on what was asked before or by whom.

A paper day records neither the time of an order or a fill nor an order that was skipped, blocked
or rejected, and a day that was refused leaves no record. So no latency is reported, and those
counts are always null. Contestants compete, so nothing is added up over them.
"""

from __future__ import annotations

import math
import os
import re
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from tessera_trading import _paper_seasons
from tessera_trading._day_rollups import day_rollup
from tessera_trading._paper_seasons import (
    DAY_FORMAT,
    Damaged,
    day_names,
    newest_and_unfinished,
    open_day_folder,
    read_day,
    read_season,
    stored_text,
)
from tessera_trading.policy_history import _in_force
from tessera_trading.promotion_readiness import TradingPostureOut
from tessera_trading.risk_regime import _number, latest_season
from tessera_trading.safety import LiveExecutionOut, Mode
from tessera_trading.summary import _utc

MAX_CONTESTANTS = 20
MAX_DAYS = 30  # files of each kind read for one contestant, the newest first
MAX_READ_BYTES = 32 * 1024 * 1024  # after this much of one kind, no further file is opened
# Of all day files that one answer reads, in both looks. The first look has 112 MiB, which holds 10
# contestants with 60 days of some 140 KiB each (82 MiB) with room to spare. Larger seasons, such as
# 20 such contestants, can reach the limit, and the answer then says what it left out.
# This bounds the disk reads and the time to verify them, not the memory. While a file is verified,
# its bytes, the parsed record and its canonical text are all held, which can be over 20 times the
# file's size (at most ``MAX_DAY_BYTES``). Only one file at a time is verified in the whole process.
# What was held of a damaged file is let go when its error has been handled, which is just after the
# next file may begin. The records that are kept have limits of their own (``_paper_seasons.py``).
MAX_TOTAL_BYTES = 128 * 1024 * 1024
SECOND_LOOK_BYTES = 16 * 1024 * 1024  # of these, kept for the second look: one file always fits
MAX_ORDERS = 10_000  # in one day; a part of them would give a wrong count
MAX_ABANDONED_LISTED = 5
MAX_REASON = 500  # characters
FILL_TOLERANCE = 1e-9  # relative: a fill this close to its order's quantity is a full one

# The formats of ``tessera_trading_strategy.daily`` and the source that the tournament's simulator
# gives its orders. Neither package need be installed.
ABANDONED_FORMAT = "tessera-trading-strategy-paper-day-abandoned-v1"
SOURCE = "paper_simulated"
_SESSION = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

Problem = Literal[
    "day_folder_unreadable",
    "day_folder_too_large",
    "day_file_unreadable",
    "day_file_too_large",
    "day_record_damaged",
    "day_record_foreign",
    "day_not_committed",
    "day_orders_invalid",
    "day_orders_too_many",
]


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OrderCountsOut(_Out):
    """Simulated orders of the days read. ``submitted`` is the sum of ``filled``,
    ``partially_filled`` and ``unfilled``, and also of ``buys`` and ``sells``. A paper day does not
    record orders that were ``skipped``, ``blocked`` or ``rejected``: always null, never 0."""

    submitted: int | None = None
    filled: int | None = None
    partially_filled: int | None = None
    unfilled: int | None = None
    buys: int | None = None
    sells: int | None = None
    skipped: None = None
    blocked: None = None
    rejected: None = None


class AbandonedDayOut(_Out):
    """A committed day that the operator gave up. ``reason`` is the operator's own text and never
    empty in the record, so null means that the caller is not the owner."""

    session: str
    reason: str | None = None  # owner only
    reason_truncated: bool | None = None  # owner only
    record_digest: str | None = None  # owner only


class ContestantOrdersOut(_Out):
    """One contestant. ``orders`` and the guard's figures are null unless ``state`` is
    ``recorded``; if it is ``damaged``, so is every other figure. ``not_read``: it has completed
    days, but the answer's limit left no room for the newest one."""

    contestant_id: str
    contestant: str
    state: Literal["recorded", "no_paper_days", "not_read", "damaged"]
    problem: Problem | None = None
    problem_session: str | None = None  # of the file with the problem, by its name
    paper_days: int | None = None  # completed days that were read, which all counts are of
    paper_days_truncated: bool = False  # there are older ones that were not read
    days_without_orders: int | None = None
    last_session: str | None = None  # the newest completed day
    last_fill_session: str | None = None  # the newest fill session in which an order was filled
    unfinished_session: str | None = None  # a later day that was started and has no day file
    synthetic: bool | None = None  # whether the newest day says that its prices are made up
    orders: OrderCountsOut
    guard_trimmed_days: int | None = None  # days whose plan the book guard changed
    guard_interventions: int | None = None
    abandoned_days: int | None = None  # that were read; null when there are some and none was
    abandoned_days_truncated: bool = False
    recent_abandoned: list[AbandonedDayOut] = []  # newest first
    record_digest: str | None = None  # of the newest completed day; owner only


class OrderHealthSeasonOut(_Out):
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
    contestants: list[ContestantOrdersOut] = []  # in the order they joined


class OrderHealthOut(_Out):
    mode: Mode
    live_execution: LiveExecutionOut
    generated_at: str
    posture: TradingPostureOut
    latest_paper_season: OrderHealthSeasonOut


@dataclass(frozen=True)
class _Day:
    """What is counted of one completed day."""

    session: str
    fill_session: str
    synthetic: bool | None
    counts: Counter[str]
    trimmed: bool | None
    interventions: int | None
    digest: str


# -- one day -------------------------------------------------------------------------------


def _invalid() -> Damaged:
    return Damaged("day_orders_invalid")


def _order(order: Any) -> tuple[str, str]:
    """``(side, outcome)`` of one stored order, which must be one that the simulator can leave."""
    if not isinstance(order, Mapping) or order.get("source") != SOURCE:
        raise _invalid()
    for name in ("order_id", "plan_id", "name"):
        stored_text(order.get(name))
    side = order.get("side")
    size, filled = _number(order.get("quantity")), _number(order.get("filled_quantity"))
    if side not in ("buy", "sell") or size is None or filled is None or size <= 0 or filled < 0:
        raise _invalid()
    full = math.isclose(filled, size, rel_tol=FILL_TOLERANCE)
    if filled > size and not full:
        raise _invalid()
    price = _number(order.get("fill_price"))
    if (price is None or price <= 0) if filled else order.get("fill_price") is not None:
        raise _invalid()  # a fill has a price, and only a fill does
    return side, "filled" if full else "partially_filled" if filled else "unfilled"


def _outputs(record: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    stages = record.get("stages")
    if not isinstance(stages, list):
        raise _invalid()
    found: dict[str, Mapping[str, Any]] = {}
    for stage in stages:
        if not isinstance(stage, Mapping) or not isinstance(stage.get("output"), Mapping):
            raise _invalid()
        name = stored_text(stage.get("stage"))
        if name in found:
            raise _invalid()
        found[name] = stage["output"]
    return found


def _guard(output: Mapping[str, Any] | None) -> tuple[bool | None, int | None]:
    """``(whether the plan was trimmed, interventions)``; None for what the day does not say."""
    if output is None:
        return None, None
    trimmed, made = output.get("trimmed"), output.get("interventions")
    if not isinstance(trimmed, bool | None) or not isinstance(made, list | None):
        raise _invalid()
    return trimmed, None if made is None else len(made)


def _completed(record: Mapping[str, Any]) -> _Day:
    outputs, session = _outputs(record), record["session"]
    execution = outputs.get("paper_fill", {}).get("execution")
    orders = execution.get("orders") if isinstance(execution, Mapping) else None
    if not isinstance(orders, list):
        raise _invalid()
    if len(orders) > MAX_ORDERS:
        raise Damaged("day_orders_too_many")
    counts: Counter[str] = Counter()
    for order in orders:
        counts.update(_order(order))
    if len({order["order_id"] for order in orders}) != len(orders):
        raise _invalid()
    if "reconcile" in outputs and outputs["reconcile"].get("orders") != len(orders):
        raise _invalid()  # the day's own count
    fill = stored_text(record.get("fill_session"))
    if not _SESSION.fullmatch(fill) or fill <= session:
        raise _invalid()
    trimmed, interventions = _guard(outputs.get("guard"))
    synthetic = record.get("synthetic")
    return _Day(
        session=session,
        fill_session=fill,
        synthetic=synthetic if isinstance(synthetic, bool) else None,
        counts=counts,
        trimmed=trimmed,
        interventions=interventions,
        digest=record["record_digest"],
    )


def _abandoned(record: Mapping[str, Any], owner: bool) -> AbandonedDayOut:
    """Like an account or a plan in the policy history, the operator's words are the owner's."""
    try:
        reason = stored_text(record.get("reason"))
    except Damaged:
        raise Damaged("day_record_damaged") from None
    if not owner:
        return AbandonedDayOut(session=record["session"])
    return AbandonedDayOut(
        session=record["session"],
        reason=reason[:MAX_REASON],
        reason_truncated=len(reason) > MAX_REASON,
        record_digest=record["record_digest"],
    )


# -- one contestant ------------------------------------------------------------------------


@dataclass(eq=False)
class _Files:
    """The files of one kind of one contestant, which are read from the newest on."""

    waiting: list[str]  # sessions that were not read, the newest last
    use: Callable[[Mapping[str, Any]], Any]
    suffix: str = ""
    kind: str = DAY_FORMAT
    status: str = "completed"
    found: list[Any] = field(default_factory=list)
    size: int = 0  # bytes read
    following: int | None = None  # the next file's size; None when it is too large to be read

    def look(self, folder: int) -> bool:
        """Whether one more file is to be read, whose size is then ``following``."""
        if not self.waiting or len(self.found) == MAX_DAYS or self.size >= MAX_READ_BYTES:
            return False
        try:
            size = os.stat(self._name(), dir_fd=folder, follow_symlinks=False).st_size
        except OSError:
            size = 0  # the read says what is wrong
        self.following = size if size <= _paper_seasons.MAX_DAY_BYTES else None
        return True

    def read(self, folder: int, season: Mapping[str, Any], holder: Mapping[str, str]) -> None:
        if self.following is None:
            raise Damaged("day_file_too_large")
        session = self.waiting[-1]

        def use(record: Mapping[str, Any]) -> Any:
            if (holder["contestant_id"], session) not in season["committed"]:
                raise Damaged("day_not_committed")
            return self.use(record)

        found = read_day(
            folder,
            self._name(),
            session,
            holder,
            use,
            size=self.following,
            kind=self.kind,
            status=self.status,
        )
        self.found.append(found)
        self.size += self.following  # a file of another size is refused
        self.waiting.pop()

    def _name(self) -> str:
        return f"{self.waiting[-1]}{self.suffix}.json"


def _total(values: Iterable[int | None]) -> int | None:
    """None when a day does not say."""
    parts = list(values)
    return None if None in parts else sum(parts)


def _figures(days: list[_Day], owner: bool) -> dict[str, Any]:
    counts: Counter[str] = Counter()
    for day in days:
        counts.update(day.counts)
    filled = [
        day.fill_session for day in days if day.counts["filled"] + day.counts["partially_filled"]
    ]
    return {
        "days_without_orders": sum(not day.counts for day in days),
        "last_session": days[0].session,
        "last_fill_session": max(filled, default=None),
        "synthetic": days[0].synthetic,
        "orders": OrderCountsOut(
            submitted=counts["buy"] + counts["sell"],
            filled=counts["filled"],
            partially_filled=counts["partially_filled"],
            unfilled=counts["unfilled"],
            buys=counts["buy"],
            sells=counts["sell"],
        ),
        "guard_trimmed_days": _total(day.trimmed for day in days),
        "guard_interventions": _total(day.interventions for day in days),
        "record_digest": days[0].digest if owner else None,
    }


class _Contestant:
    """One contestant while its files are read. ``damage`` ends that."""

    def __init__(self, season: Mapping[str, Any], row: Mapping[str, Any], owner: bool) -> None:
        self.season, self.row, self.owner = season, row, owner
        self.holder = {"season_id": season["season_id"], "contestant_id": row["contestant_id"]}
        self.folder: int | None = None
        self.damage: dict[str, Any] | None = None
        self.unfinished: str | None = None
        self.days = _Files([], _completed)
        self.given_up = _Files(
            [],
            lambda record: _abandoned(record, owner),
            suffix=".abandoned",
            kind=ABANDONED_FORMAT,
            status="abandoned",
        )

    def open(self) -> None:
        try:
            self.folder = open_day_folder(self.season["folder"], self.row["contestant_id"])
            if self.folder is None:
                return
            names = day_names(self.folder)
        except Damaged as damaged:
            self._damaged(damaged.problem)
            return
        if both := names[None] & names[".abandoned"]:  # a finished day cannot be given up
            self._damaged("day_record_damaged", max(both))
            return
        self.unfinished = newest_and_unfinished(names)[1]
        self.days.waiting = sorted(names[None])
        self.given_up.waiting = sorted(names[".abandoned"])

    def close(self) -> None:
        if self.folder is not None:
            os.close(self.folder)

    def look(self, files: _Files) -> bool:
        return self.folder is not None and self.damage is None and files.look(self.folder)

    def read(self, files: _Files) -> None:
        assert self.folder is not None
        session = files.waiting[-1]
        try:
            files.read(self.folder, self.season, self.holder)
        except Damaged as damaged:
            # The shared check of a text reports it as a part of a book.
            wrong = damaged.problem == "book_invalid"
            self._damaged("day_orders_invalid" if wrong else damaged.problem, session)

    def _damaged(self, problem: str, session: str | None = None) -> None:
        self.damage = {"state": "damaged", "problem": problem, "problem_session": session}

    def out(self) -> ContestantOrdersOut:
        found = self.damage or self._history()
        about = {"contestant_id": self.row["contestant_id"], "contestant": self.row["label"]}
        return ContestantOrdersOut(**{**about, "orders": OrderCountsOut(), **found})

    def _history(self) -> dict[str, Any]:
        days, given_up = self.days.found, self.given_up.found
        more_days, more_given_up = bool(self.days.waiting), bool(self.given_up.waiting)
        return {
            "state": "recorded" if days else "not_read" if more_days else "no_paper_days",
            "paper_days": len(days) if days or not more_days else None,
            "paper_days_truncated": more_days,
            "unfinished_session": self.unfinished,
            "abandoned_days": len(given_up) if given_up or not more_given_up else None,
            "abandoned_days_truncated": more_given_up,
            "recent_abandoned": given_up[:MAX_ABANDONED_LISTED],
            **(_figures(days, self.owner) if days else {}),
        }


def _contestants(
    season: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], owner: bool, budget: int
) -> tuple[list[ContestantOrdersOut], int]:
    """``(the contestants, what is left of the budget)``. At most ``budget`` bytes are read.

    The next file is always the one that leaves its contestant with the fewest bytes read of its
    kind. So each kind of each contestant can count on an equal share of the budget, whatever the
    order they joined in, and what one does not need goes to the others."""
    everyone = [_Contestant(season, row, owner) for row in rows]
    try:
        for one in everyone:
            one.open()
        waiting = [(one, files) for one in everyone for files in (one.days, one.given_up)]
        waiting = [(one, files) for one, files in waiting if one.look(files)]
        while waiting:
            turn = min(waiting, key=lambda item: item[1].size + (item[1].following or 0))
            one, files = turn
            size = files.following or 0
            if one.damage is None and size <= budget:
                budget -= size
                one.read(files)
                if one.look(files):
                    continue
            waiting.remove(turn)  # no older file stands in for one that does not fit
        return [one.out() for one in everyone], budget
    finally:
        for one in everyone:
            one.close()


def order_health(
    store: Any, *, owner: bool, mode: Mode = "paper", now: datetime | None = None
) -> OrderHealthOut:
    """The whole answer. Without a usable season it has no contestants. ``owner`` says whether the
    caller may read the reasons of abandoned days and the records' digests."""
    found, _policy = _in_force(store.database_path, owner)
    state, about, season = latest_season(store, read_season)
    rows = season.get("contestants", [])
    first = MAX_TOTAL_BYTES - SECOND_LOOK_BYTES
    shown = rows[:MAX_CONTESTANTS]
    listed, left = day_rollup(
        "order_health",
        season,
        shown,
        owner,
        first,
        lambda: _contestants(season, shown, owner, first),
        (
            MAX_DAYS,
            MAX_READ_BYTES,
            MAX_ORDERS,
            MAX_ABANDONED_LISTED,
            MAX_REASON,
            FILL_TOLERANCE,
            _paper_seasons.MAX_DAY_BYTES,
            _paper_seasons.MAX_DAY_ENTRIES,
        ),
    )
    # As for the exposure: a day that finishes between the read of the ledger and that of its file
    # has an entry that only a second look at the ledger finds.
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
    return OrderHealthOut(
        mode=mode,
        live_execution=LiveExecutionOut(),
        generated_at=_utc(now or datetime.now(UTC)),
        posture=found,
        latest_paper_season=OrderHealthSeasonOut(state=state, **about, **contestants),
    )
