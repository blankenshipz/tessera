"""Split and dividend cells after the vendor manifest's ``correction.*`` rows.

The corporate-action audit reads its events through ``integrity.price_days``, which applies those
rows. A return computed from the stored cells alone could then be wrong on a day the audit calls
clean, so the same function decides here which cells are in force; no rule is repeated.

Only the rows of one as-of view go in: a correction counts from its own ``known_at`` on. It changes
a cell only when it became known after the cell did. A ``.provisional`` cell is stamped with the bar
close whatever file it came from, while the settled row of the same download carries the download's
time, so a provisional cell counts as known at the later of the two. Otherwise a correction would
override a newer download that the audit already prefers.
"""

from __future__ import annotations

import importlib
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from ._common import PanelRefused
from .pit import DAILY, AsOfView, PitRow

PROVISIONAL = ".provisional"
EVENT_FIELDS = ("split", "dividend", "dividend_type")
_PRICES = ("close", "adj_close")  # with the events, what spans a lifecycle in ``price_days``
_CORRECTIONS = tuple(f"correction.{field}" for field in EVENT_FIELDS)
_SYMBOL = "lifecycle.symbol"
_MIDNIGHT = "T00:00:00Z"


def vendor_module(name: str) -> Any:
    """A module of the optional peer package, or the refusal ``returns_package_absent``."""
    package = "tessera_trading_historicaldata"
    try:
        importlib.import_module(package)
        return importlib.import_module(f"{package}.{name}")
    except ImportError as error:
        raise PanelRefused(
            "returns_package_absent",
            f"tessera-trading-historicaldata is needed for returns and is not importable ({error})",
        ) from None


def corrected_days(rows: AsOfView, *, provisional: bool) -> Mapping[tuple[str, str], Any]:
    """The audit's ``PriceDay`` for each ``(entity, day)`` that has a correction dated on it. Any
    other day keeps its stored cells. Without corrections the peer package is not needed."""
    corrections = [row for row in rows.values() if row.field in _CORRECTIONS]
    if not corrections:
        return {}
    dates = {row.event_time[:10] for row in corrections}
    suffix = PROVISIONAL if provisional else ""
    events = {f"{field}{suffix}": field for field in EVENT_FIELDS}
    symbols: list[PitRow] = []
    cells: list[PitRow] = []
    spans: dict[str, tuple[str, str]] = {}
    for row in rows.values():
        if row.field == _SYMBOL:
            symbols.append(row)
        elif (
            row.dimension == DAILY
            and (row.field in _PRICES or row.field in events)
            and row.event_time.endswith(_MIDNIGHT)
        ):
            day = row.event_time[:10]
            first, last = spans.get(row.entity, (day, day))
            spans[row.entity] = (min(first, day), max(last, day))
            cells.append(row)
    # A correction is decided by its own day and by the first and last day of each lifecycle.
    chosen = [
        _as_settled(rows, row, events[row.field]) if row.field in events else row
        for row in cells
        if row.event_time[:10] in dates or row.event_time[:10] in spans[row.entity]
    ]
    # Sorted, so that the result does not depend on the order the view was filled in.
    given = sorted([*symbols, *corrections, *chosen], key=lambda row: row.key)
    days = vendor_module("integrity").price_days(given)
    return {(day.lifecycle, day.day): day for day in days if day.day in dates}


def _as_settled(rows: AsOfView, row: PitRow, field: str) -> PitRow:
    """An event cell under the settled name ``price_days`` reads."""
    if row.field == field:
        return row
    settled = rows.get((row.entity, field, row.event_time, row.dimension))
    known = row if settled is None or settled.known <= row.known else settled
    return replace(row, field=field, known_at=known.known_at)
