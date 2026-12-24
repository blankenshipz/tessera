"""Vendor corrections of splits and dividends as point-in-time revisions of the event rows.

The vendor's manifest lists corrections as ``correction.{split,dividend,dividend_type}`` rows on
``historicaldata.net:xs:<SYMBOL>``. :func:`apply_corrections` adds, for each correction, a release
of the lifecycle's own event row, known when the correction was known. No row is changed or
removed, so a view at an earlier time still sees the original.

The panel package also applies the correction rows it is given (``tessera_trading_panel``'s
``corrections``). Nothing is applied twice: a correction replaces a cell, and only one known
strictly before it, which a revision made from the same correction is not.

The rules are those of ``tessera_trading_historicaldata.integrity.price_days``:

* ``""`` withdraws the event. A cell with no row takes a corrected value as it is.
* A correction applies only over a cell known strictly before it; a later vendor row wins again.
* A reused ticker is resolved by date: the lifecycle's daily rows must span the corrected day. A
  correction of a day outside every lifecycle of its symbol changes nothing.

Both the settled field and its ``.provisional`` twin are revised, because the replay policy
decides which of the two the panel reads. A provisional row carries the bar close whatever download
it came from, so, as in the panel, it counts as known at the later of its own time and that of its
settled twin. A download newer than a correction therefore gets a revision of the provisional field
too, back to the download's value from the time its settled row was known.

What ``price_days`` marks as a problem on one day is refused here: a panel row has no place for
such a mark.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from tessera_trading_historicaldata.hdnet import (
    DELIVERY_FIELD,
    ENTITY,
    EVENTS,
    PROVISIONAL_SUFFIX,
    dividend_type_has_cash,
)
from tessera_trading_historicaldata.returns import split_multiplier
from tessera_trading_panel import PitRow

from tessera_control.connector_kit import ConnectorError

from .errors import UNMAPPED_CORRECTION_SYMBOL, StrategyError

MALFORMED_CORRECTION = "malformed_correction"

_DAILY = "1d"
_SYMBOL_FIELD = "lifecycle.symbol"
_CROSS_SECTION = f"{ENTITY}xs:"
_CORRECTION = "correction."
_CORRECTED = {f"{_CORRECTION}{name}": name for name in EVENTS}

_Cell = tuple[str, str, str]  # lifecycle, event_time, event field without suffix


def apply_corrections(rows: Iterable[Any]) -> tuple[PitRow, ...]:
    """``rows`` in their order, then the revisions the corrections among them imply.

    ``rows`` are all releases of a ``vintages`` cut, in any form ``PitRow.of`` reads. Applying
    this twice adds nothing the second time. Refuses ``unmapped_correction_symbol`` when no
    lifecycle, or more than one, answers to a correction's symbol on its day, and
    ``malformed_correction`` when the corrected cells are not a valid event."""
    kept = tuple(PitRow.of(row) for row in rows)
    corrections = [row for row in kept if _is_correction(row)]
    if not corrections:
        return kept
    lifecycles = _Lifecycles(kept)
    by_cell: dict[_Cell, list[PitRow]] = {}
    for row in corrections:
        entity = lifecycles.resolve(row)
        if entity is not None:
            by_cell.setdefault((entity, row.event_time, _CORRECTED[row.field]), []).append(row)
    days = sorted({(entity, event_time) for entity, event_time, _ in by_cell})
    wanted = {
        (entity, f"{name}{suffix}", event_time, _DAILY)
        for entity, event_time in days
        for name in EVENTS
        for suffix in ("", PROVISIONAL_SUFFIX)
    }
    originals: dict[tuple[str, str, str, str], list[PitRow]] = {}
    for row in kept:
        if row.key in wanted:
            originals.setdefault(row.key, []).append(row)
    added: list[PitRow] = []
    for entity, event_time in days:
        cells = {name: by_cell.get((entity, event_time, name), []) for name in EVENTS}
        for suffix in ("", PROVISIONAL_SUFFIX):
            stored = {
                name: originals.get((entity, f"{name}{suffix}", event_time, _DAILY), [])
                for name in EVENTS
            }
            settled = {
                name: originals.get((entity, name, event_time, _DAILY), []) for name in EVENTS
            }
            added += _revise(entity, event_time, suffix, stored, settled, cells)
    return (*kept, *added)


def outside_lifecycles(rows: Iterable[PitRow]) -> int:
    """How many correction rows :func:`apply_corrections` leaves unused because their day is
    outside every lifecycle of their symbol."""
    kept = tuple(rows)
    corrections = [row for row in kept if _is_correction(row)]
    if not corrections:
        return 0
    lifecycles = _Lifecycles(kept)
    return sum(lifecycles.resolve(row) is None for row in corrections)


def _is_correction(row: PitRow) -> bool:
    return row.field in _CORRECTED and row.entity.startswith(_CROSS_SECTION)


def _latest(rows: Iterable[PitRow], moment: datetime) -> PitRow | None:
    return max((r for r in rows if r.known <= moment), key=lambda r: r.order, default=None)


class _Lifecycles:
    """Which lifecycle a symbol means on a day, from ``lifecycle.symbol`` and daily rows."""

    def __init__(self, rows: Iterable[PitRow]) -> None:
        self._releases: dict[str, list[PitRow]] = {}
        self._spans: dict[str, tuple[str, str]] = {}
        self._carriers: dict[str, set[str]] = {}
        for row in rows:
            if row.retracted:
                continue
            if row.field == _SYMBOL_FIELD:
                self._releases.setdefault(row.entity, []).append(row)
                if row.value:
                    self._carriers.setdefault(str(row.value), set()).add(row.entity)
            elif row.dimension == _DAILY and row.field != DELIVERY_FIELD:
                first, last = self._spans.get(row.entity, (row.event_time, row.event_time))
                self._spans[row.entity] = (min(first, row.event_time), max(last, row.event_time))

    def _symbol(self, entity: str, moment: datetime) -> str:
        """The symbol as known at ``moment``, or the first one known when that is later."""
        releases = self._releases[entity]
        row = _latest(releases, moment) or min(releases, key=lambda r: r.order)
        return str(row.value)

    def resolve(self, correction: PitRow) -> str | None:
        """The one lifecycle, or None when no lifecycle of the symbol has rows around the day."""
        symbol = correction.entity.removeprefix(_CROSS_SECTION)
        day = correction.event_time
        carriers = self._carriers.get(symbol)
        if not carriers:
            raise StrategyError(
                UNMAPPED_CORRECTION_SYMBOL,
                f"no {_SYMBOL_FIELD} row names {symbol}, which has a correction for {day[:10]}",
            )
        spanning = [
            entity
            for entity in sorted(carriers)
            if entity in self._spans and self._spans[entity][0] <= day <= self._spans[entity][1]
        ]
        if len(spanning) > 1:  # after a rename, the lifecycle that still has the symbol
            current = [e for e in spanning if self._symbol(e, correction.known) == symbol]
            if len(current) != 1:
                raise StrategyError(
                    UNMAPPED_CORRECTION_SYMBOL,
                    f"{symbol} on {day[:10]} could be any of {current or spanning}",
                )
            spanning = current
        return spanning[0] if spanning else None


def _revise(
    entity: str,
    event_time: str,
    suffix: str,
    stored: dict[str, list[PitRow]],
    settled: dict[str, list[PitRow]],
    corrections: dict[str, list[PitRow]],
) -> list[PitRow]:
    """The releases to add to one lifecycle day, for the settled or the provisional fields.

    ``settled`` are the settled rows in both cases: they date the download of a provisional one."""
    timeline = {name: list(rows) for name, rows in stored.items()}
    added: list[PitRow] = []
    dated = (*corrections.values(), *settled.values())
    for moment in sorted({row.known for rows in dated for row in rows}):
        in_force = False  # whether a correction changes a cell at this moment
        for name in EVENTS:
            correction = _latest(corrections[name], moment)
            if correction is None:
                continue
            source, twin = _latest(stored[name], moment), _latest(settled[name], moment)
            # The vendor's own row is as new as the correction.
            newer = source is not None and (
                source.known >= correction.known
                or (twin is not None and not twin.retracted and twin.known >= correction.known)
            )
            if newer or correction.retracted:  # or the correction itself was taken back
                value = _value(source)
            else:
                value = _parse(name, str(correction.value or ""), correction)
            in_force = in_force or value != _value(source)
            if value == _value(_latest(timeline[name], moment)):
                continue
            revision = PitRow(
                entity=entity,
                field=f"{name}{suffix}",
                event_time=event_time,
                known_at=moment.isoformat(),
                value=value,
                dimension=_DAILY,
                release=max((row.release for row in timeline[name]), default=0) + 1,
                vintage_id=twin.vintage_id if newer and twin else correction.vintage_id,
                retracted=value is None,
            )
            timeline[name].append(revision)
            added.append(revision)
        if in_force:  # also when a download restates only some of the corrected cells
            _check_dividend(entity, event_time, timeline, moment)
    return added


def _value(row: PitRow | None) -> Any:
    return None if row is None or row.retracted else row.value


def _malformed(entity: str, event_time: str, detail: str) -> StrategyError:
    return StrategyError(MALFORMED_CORRECTION, f"{entity} on {event_time[:10]}: {detail}")


def _parse(name: str, text: str, correction: PitRow) -> str | float | None:
    """The corrected cell as the event row stores it; None withdraws it."""
    if not text:
        return None
    try:
        if name == "dividend":
            amount = float(text)
            if not (math.isfinite(amount) and amount > 0):
                raise ValueError("a dividend must be positive")
            return amount
        if name == "split":
            split_multiplier(text)
        else:
            dividend_type_has_cash(text)
    except (ValueError, ConnectorError) as error:
        raise _malformed(correction.entity, correction.event_time, str(error)) from error
    return text


def _check_dividend(
    entity: str, event_time: str, timeline: dict[str, list[PitRow]], moment: datetime
) -> None:
    paid = _value(_latest(timeline["dividend"], moment)) is not None
    kind = _value(_latest(timeline["dividend_type"], moment)) or ""
    try:
        agree = dividend_type_has_cash(kind) == paid
    except ConnectorError as error:  # the stored type, which a correction left in force
        raise _malformed(entity, event_time, str(error)) from error
    if not agree:
        raise _malformed(entity, event_time, "dividend and dividend_type disagree")
