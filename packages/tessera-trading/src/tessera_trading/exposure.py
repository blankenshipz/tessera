"""The open paper positions and exposure of each contestant's book, as last recorded.

Read-only. The contestants come from the latest paper season's ledger, whose hash chain is verified
first. A contestant's book comes from its newest completed ``paper-days`` file beside that ledger,
which must be the canonical JSON that its own digest describes, name this season and contestant, and
have a committed entry in the ledger. A file that fails is reported as damaged: neither it nor an
earlier day stands in for the book. Marks are values of the
adjusted price tape at the simulated fill: an index, neither prices in dollars nor current.
Contestants compete, so their books are never added up. What was not recorded is null.
"""

from __future__ import annotations

import math
import os
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from tessera_trading._day_rollups import day_rollup
from tessera_trading._paper_seasons import (
    MAX_DAY_BYTES,
    MAX_DAY_ENTRIES,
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

MAX_BOOKS = 20
MAX_POSITIONS = 50  # listed for each book; its totals cover all of them
# The book guard's own slack (``WEIGHT_TOLERANCE`` of ``tessera_trading_book``, which need not be
# installed): weights that differ by no more than this differ by float rounding only.
WEIGHT_TOLERANCE = 1e-12

Problem = Literal[
    "day_folder_unreadable",
    "day_folder_too_large",
    "day_file_unreadable",
    "day_file_too_large",
    "day_record_damaged",
    "day_record_foreign",
    "day_not_committed",
    "book_invalid",
]


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PositionOut(_Out):
    """``quantity`` is signed and in units of the adjusted price tape, not shares, and ``mark`` is
    that tape's value, not a price in dollars. ``notional``, their product, is an amount like
    ``cash``. A paper day stores no cost basis, so it is always null."""

    symbol: str
    side: Literal["long", "short"]
    quantity: float
    mark: float | None = None
    notional: float | None = None
    cost_basis: None = None


class BookLimitOut(_Out):
    """One guard limit that the day ran with, as a fraction of equity. ``headroom`` is the limit
    less ``used``, and below zero is a breach. It is exactly 0 when the two differ by float rounding
    only (``WEIGHT_TOLERANCE``). ``not_set``: the day ran without this limit."""

    state: Literal["recorded", "not_set", "owner_only", "not_recorded"]
    limit: float | None = None
    used: float | None = None
    headroom: float | None = None


class BookOut(_Out):
    """One contestant's book after its newest completed paper day. Every figure is null unless
    ``state`` is ``recorded``, and the totals also when a mark they need is missing."""

    contestant_id: str
    contestant: str
    state: Literal["recorded", "no_paper_days", "damaged"]
    problem: Problem | None = None
    session: str | None = None  # the session that decided; of a damaged file, by its name
    marked_session: str | None = None  # the session of the simulated fill and of its marks
    unfinished_session: str | None = None  # a later day that was started and has no day file
    price_basis: Literal["adjusted_tape"] = "adjusted_tape"  # what quantities and marks are in
    synthetic: bool | None = None  # whether the day says that its prices are made up
    positions_total: int | None = None
    positions_without_mark: int | None = None
    gross_exposure: float | None = None
    net_exposure: float | None = None
    cash: float | None = None
    equity: float | None = None
    max_gross: BookLimitOut
    max_position_weight: BookLimitOut
    truncated: bool = False  # more positions than are listed
    positions: list[PositionOut] = []  # the largest absolute notional first
    record_digest: str | None = None  # owner only


class ExposureSeasonOut(_Out):
    state: Literal[
        "ok", "no_paper_runs", "data_not_configured", "config_invalid", "not_installed", "refused"
    ]
    problem: str | None = None  # the ledger's refusal code, or the missing package
    season_id: str | None = None
    last_recorded_at: str | None = None
    unreadable_seasons: int = 0  # any of them could be later than the one shown
    truncated: bool = False
    contestants_total: int | None = None
    books_truncated: bool = False
    books: list[BookOut] = []  # in the order the contestants joined


class ExposureOut(_Out):
    mode: Mode
    live_execution: LiveExecutionOut
    generated_at: str
    posture: TradingPostureOut
    latest_paper_season: ExposureSeasonOut


# -- the book ------------------------------------------------------------------------------


def _stored(value: Any, *, positive: bool = False) -> float | None:
    """A stored number, or None when there is none. Anything else is not a book."""
    number = _number(value)
    if value is not None and (number is None or (positive and number <= 0)):
        raise Damaged("book_invalid")
    return number


def _sum(values: Iterable[float | None]) -> float | None:
    """None when a part is missing, or when the sum is too large for a float."""
    parts = list(values)
    if None in parts:
        return None
    try:
        return _number(math.fsum(parts))
    except OverflowError:
        return None


def _positions(book: Mapping[str, Any]) -> list[PositionOut]:
    sizes, marks = book.get("positions"), book.get("marks")
    if not isinstance(sizes, Mapping) or not isinstance(marks, Mapping):
        raise Damaged("book_invalid")
    found = []
    for symbol, stored in sizes.items():
        size, mark = _stored(stored), _stored(marks.get(symbol), positive=True)
        if size is None:
            raise Damaged("book_invalid")
        if size == 0:
            continue
        found.append(
            PositionOut(
                symbol=stored_text(symbol),
                side="long" if size > 0 else "short",
                quantity=size,
                mark=mark,
                notional=None if mark is None else _number(size * mark),
            )
        )
    # Those without a notional cannot be ranked, so they come last.
    return sorted(found, key=lambda p: (p.notional is None, -abs(p.notional or 0.0), p.symbol))


def _limit(record: Mapping[str, Any], name: str, used: float | None, owner: bool) -> BookLimitOut:
    """Like the locked plan's limits, the operator's guard limits are the owner's to read."""
    if not owner:
        return BookLimitOut(state="owner_only")
    try:
        stored = record["inputs"]["settings"]["guard_limits"][name]
    except (LookupError, TypeError):
        return BookLimitOut(state="not_recorded")
    if stored is None:
        return BookLimitOut(state="not_set", used=used)
    limit = _number(stored)
    if limit is None:
        return BookLimitOut(state="not_recorded")
    headroom = None if used is None else limit - used
    if headroom is not None and abs(headroom) <= WEIGHT_TOLERANCE:
        headroom = 0.0  # a book filled exactly at its limit is not a breach
    return BookLimitOut(state="recorded", limit=limit, used=used, headroom=headroom)


def recorded_book(record: Mapping[str, Any]) -> tuple[str, list[PositionOut], float | None]:
    """``(the session of the fill and its marks, positions, cash)`` of a day's ``book_after``."""
    book = record.get("book_after")
    if not isinstance(book, Mapping):
        raise Damaged("book_invalid")
    marked = stored_text(book.get("session"))
    if marked != record.get("fill_session"):
        raise Damaged("book_invalid")
    return marked, _positions(book), _stored(book.get("cash"))


def book_equity(positions: Iterable[PositionOut], cash: float | None) -> float | None:
    """Cash and the marked positions; None when a part is missing."""
    return _sum([cash, *(position.notional for position in positions)])


def _figures(record: Mapping[str, Any], owner: bool) -> dict[str, Any]:
    marked, positions, cash = recorded_book(record)
    values = [position.notional for position in positions]
    sizes = [None if value is None else abs(value) for value in values]
    gross, equity = _sum(sizes), book_equity(positions, cash)

    def weight(value: float | None) -> float | None:
        if value is None or equity is None or equity <= 0:
            return None
        return _number(value / equity)

    largest = None if None in sizes else max(sizes, default=0.0)
    synthetic = record.get("synthetic")
    return {
        "marked_session": marked,
        "synthetic": synthetic if isinstance(synthetic, bool) else None,
        "positions_total": len(positions),
        "positions_without_mark": sum(position.mark is None for position in positions),
        "gross_exposure": gross,
        "net_exposure": _sum(values),
        "cash": cash,
        "equity": equity,
        "max_gross": _limit(record, "max_gross", weight(gross), owner),
        "max_position_weight": _limit(record, "max_position_weight", weight(largest), owner),
        "truncated": len(positions) > MAX_POSITIONS,
        "positions": positions[:MAX_POSITIONS],
        "record_digest": record["record_digest"] if owner else None,
    }


def _book(season: Mapping[str, Any], row: Mapping[str, Any], owner: bool) -> BookOut:
    ident = row["contestant_id"]
    holder = {"season_id": season["season_id"], "contestant_id": ident}
    unset = BookLimitOut(state="not_recorded" if owner else "owner_only")
    about: dict[str, Any] = {"contestant_id": ident, "contestant": row["label"]}
    figures: dict[str, Any] = {"max_gross": unset, "max_position_weight": unset}
    state, folder = "no_paper_days", None
    try:
        folder = open_day_folder(season["folder"], ident)
        if folder is not None:
            session, about["unfinished_session"] = newest_and_unfinished(day_names(folder))
            if session is not None:
                about["session"] = session
                committed = (ident, session) in season["committed"]

                def use(record: Mapping[str, Any]) -> dict[str, Any]:
                    if not committed:
                        raise Damaged("day_not_committed")
                    return _figures(record, owner)

                figures = read_day(folder, f"{session}.json", session, holder, use)
                state = "recorded"
    except Damaged as damaged:
        state, about["problem"] = "damaged", damaged.problem
    finally:
        if folder is not None:
            os.close(folder)
    return BookOut(state=state, **about, **figures)


def _books(
    season: Mapping[str, Any], rows: Sequence[Mapping[str, Any]], owner: bool
) -> list[BookOut]:
    """One file is read for each book, so there is no limit that they share."""

    def read() -> tuple[list[BookOut], int]:
        return [_book(season, row, owner) for row in rows], 0

    settings = (MAX_POSITIONS, MAX_DAY_BYTES, MAX_DAY_ENTRIES)
    return day_rollup("exposure", season, rows, owner, 0, read, settings)[0]


def exposure(
    store: Any, *, owner: bool, mode: Mode = "paper", now: datetime | None = None
) -> ExposureOut:
    """The whole answer. Without a usable season it has no books. ``owner`` says whether the
    caller may read the day's guard limits and digest."""
    found, _policy = _in_force(store.database_path, owner)
    # The ledger is read before the day files, so a day that finishes in between has a file and no
    # entry yet. Its entry was written before its file: a second look at the ledger finds it.
    for _look in range(2):
        state, about, season = latest_season(store, read_season)
        rows = season.get("contestants", [])
        listed = _books(season, rows[:MAX_BOOKS], owner)
        if not any(book.problem == "day_not_committed" for book in listed):
            break
    books: dict[str, Any] = {}
    if season:
        books = {
            "contestants_total": len(rows),
            "books_truncated": len(rows) > MAX_BOOKS,
            "books": listed,
        }
    return ExposureOut(
        mode=mode,
        live_execution=LiveExecutionOut(),
        generated_at=_utc(now or datetime.now(UTC)),
        posture=found,
        latest_paper_season=ExposureSeasonOut(state=state, **about, **books),
    )
