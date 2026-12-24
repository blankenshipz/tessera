"""A history tape: dated cross-sections of returns or prices.

Each row has the ``session`` it is played on, the ``as_of`` session its values describe (earlier
than ``session`` when the data is stale) and the ``source_session`` they were taken from (another
date once a tape is resampled). A value is ``None`` when the name has none that day.

``returns`` are simple returns into the session. ``prices`` must be adjusted for splits and
distributions. No row may be dated in the sealed holdout, whichever date is meant.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any

from ._common import StressRefused, fields, number, session, text
from .record import RESAMPLED, SYNTHETIC

RETURNS = "returns"
PRICES = "prices"
#: Where a tape came from: supplied by the caller, block-resampled, or perturbed by a fault.
ORIGINS = ("input", RESAMPLED, SYNTHETIC)


@dataclass(frozen=True)
class TapeRow:
    session: str
    values: Mapping[str, float | None]
    as_of: str = ""  # defaults to ``session``
    source_session: str = ""  # defaults to ``session``

    def __post_init__(self) -> None:
        session(self.session)
        for name in ("as_of", "source_session"):
            object.__setattr__(self, name, session(getattr(self, name) or self.session, name))
        if self.as_of > self.session:
            raise StressRefused("tape_invalid", f"{self.session}: as_of is later than the session")
        if not isinstance(self.values, Mapping):
            raise StressRefused("tape_invalid", f"{self.session}: values must be an object")
        for name in self.values:
            text(name, f"{self.session}: a name")
        checked = {
            name: None
            if self.values[name] is None
            else number(self.values[name], f"{self.session} {name}")
            for name in sorted(self.values)
        }
        object.__setattr__(self, "values", MappingProxyType(checked))


@dataclass(frozen=True)
class Tape:
    rows: tuple[TapeRow, ...]
    kind: str = RETURNS
    origin: str = "input"

    def __post_init__(self) -> None:
        object.__setattr__(self, "rows", tuple(self.rows))
        if not self.rows:
            raise StressRefused("tape_empty", "a tape needs at least one session")
        if self.kind not in (RETURNS, PRICES):
            raise StressRefused("tape_invalid", "kind must be returns or prices")
        if self.origin not in ORIGINS:
            raise StressRefused("tape_invalid", f"origin must be one of {list(ORIGINS)}")
        for before, after in zip(self.rows, self.rows[1:], strict=False):
            if after.session <= before.session:
                raise StressRefused(
                    "tape_dates_not_increasing", f"{after.session} follows {before.session}"
                )
        for row in self.rows:
            for name, value in row.values.items():
                if value is None:
                    continue
                if self.kind == PRICES and value <= 0.0:
                    raise StressRefused("tape_invalid", f"{row.session} {name}: price not above 0")
                if self.kind == RETURNS and value < -1.0:
                    raise StressRefused("tape_invalid", f"{row.session} {name}: return below -1")

    @property
    def sessions(self) -> tuple[str, ...]:
        return tuple(row.session for row in self.rows)

    @property
    def label(self) -> str:
        """The label of anything computed from this tape. A policy replayed over supplied history
        still has simulated fills, so only a resampled tape is called anything but synthetic."""
        return RESAMPLED if self.origin == RESAMPLED else SYNTHETIC

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "origin": self.origin,
            "label": self.label,
            "rows": [
                {
                    "session": row.session,
                    "as_of": row.as_of,
                    "source_session": row.source_session,
                    "values": dict(row.values),
                }
                for row in self.rows
            ],
        }


def make_tape(
    days: Iterable[tuple[str, Mapping[str, float | None]]], *, kind: str = RETURNS
) -> Tape:
    """A tape from ``(session, {name: value})`` pairs, already in date order."""
    return Tape(tuple(TapeRow(day, values) for day, values in days), kind)


def tape_from_mapping(value: Any) -> Tape:
    """A caller's tape from JSON: ``{"kind": ..., "rows": [{"session", "values"}, ...]}``."""
    found = fields(value, "tape", {"kind", "rows"}, {"kind", "rows"})
    if not isinstance(found["rows"], list):
        raise StressRefused("tape_invalid", "tape.rows must be a list")
    names = {"session", "values"}
    rows = [
        fields(row, f"tape.rows[{index}]", names, names) for index, row in enumerate(found["rows"])
    ]
    return make_tape(((row["session"], row["values"]) for row in rows), kind=found["kind"])


def returns_from_prices(tape: Tape) -> Tape:
    """Returns against each name's last known price; the first session is dropped.

    A name that prices again after a gap shows its whole move on that day.
    """
    if tape.kind != PRICES:
        raise StressRefused("tape_kind", "this needs a price tape")
    if len(tape.rows) < 2:
        raise StressRefused("tape_too_short", "returns need at least two sessions")
    last: dict[str, float] = {}
    rows = []
    for row in tape.rows:
        moves = {
            name: None if price is None or name not in last else price / last[name] - 1.0
            for name, price in row.values.items()
        }
        last.update({name: price for name, price in row.values.items() if price is not None})
        rows.append(replace(row, values=moves))
    return Tape(tuple(rows[1:]), RETURNS, tape.origin)


def prices_from_returns(tape: Tape, *, base: float = 100.0) -> Tape:
    """Price levels that start from ``base`` and compound the returns, for an engine that reads
    prices. A name without a return that day has no price that day."""
    if tape.kind != RETURNS:
        raise StressRefused("tape_kind", "this needs a return tape")
    levels: dict[str, float] = {}
    start = number(base, "base", above=0.0)
    rows = []
    for row in tape.rows:
        for name, move in row.values.items():
            if move is not None:
                levels[name] = levels.get(name, start) * (1.0 + move)
        prices = {name: None if v is None else levels[name] for name, v in row.values.items()}
        rows.append(replace(row, values=prices))
    return Tape(tuple(rows), PRICES, tape.origin)
