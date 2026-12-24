"""Point-in-time selection from a ``vintages`` cut of dated rows.

A cut taken at ``T`` holds every release known by ``T``. A decision at an earlier time ``d`` may
use only the releases with ``known_at <= d``, and of those the latest per key. So a value
restated in the middle of the year is the original before the restatement's ``known_at`` and the
restated one from that instant on.

A cut's own ``superseded_at`` is relative to the *cut's* time: at ``d`` it would tell the reader
that a later correction exists. It is dropped here and never reaches a view.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime, timedelta
from typing import Any

from ._common import PanelRefused, parse_utc, utc_text

DAILY = "1d"

Key = tuple[str, str, str, str]  # entity, field, event_time, dimension


@dataclass(frozen=True)
class PitRow:
    """One release of one keyed value. Times are normalised to ``...Z`` text."""

    entity: str
    field: str
    event_time: str
    known_at: str
    value: str | int | float | bool | None = None
    dimension: str = ""
    release: int = 0
    vintage_id: str = ""
    retracted: bool = False
    known: datetime = dataclass_field(init=False, repr=False, compare=False)
    key: Key = dataclass_field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        for name in ("entity", "field"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name):
                raise PanelRefused("row_malformed", f"{name} must be non-empty text")
        if isinstance(self.release, bool) or not isinstance(self.release, int) or self.release < 0:
            raise PanelRefused("row_malformed", "release must be a non-negative integer")
        for name in ("dimension", "vintage_id"):
            if not isinstance(getattr(self, name), str):
                raise PanelRefused("row_malformed", f"{name} must be text")
        if not isinstance(self.retracted, bool):
            raise PanelRefused("row_malformed", "retracted must be a boolean")
        known = parse_utc(self.known_at, "known_at")
        event = utc_text(parse_utc(self.event_time, "event_time"))
        object.__setattr__(self, "known_at", utc_text(known))
        object.__setattr__(self, "event_time", event)
        object.__setattr__(self, "known", known)
        object.__setattr__(self, "key", (self.entity, self.field, event, self.dimension))

    @property
    def order(self) -> tuple[datetime, int, str]:
        """Later releases sort last: by ``known_at``, then release number, then vintage id."""
        return (self.known, self.release, self.vintage_id)

    @classmethod
    def of(cls, item: Any) -> PitRow:
        """From a ``PitRow``, a mapping (a cut's JSON line) or an object with the dated-row
        attributes, such as core's ``DatedRow`` and ``DatedRowView``. The release number is
        ``release`` or ``release_seq``."""
        if isinstance(item, PitRow):
            return item
        item = getattr(item, "row", item)

        def read(name: str, default: Any = None) -> Any:
            if isinstance(item, Mapping):
                return item.get(name, default)
            return getattr(item, name, default)

        release = read("release")
        if release is None:
            release = read("release_seq")
        return cls(
            entity=read("entity"),
            field=read("field"),
            event_time=read("event_time"),
            known_at=read("known_at"),
            value=read("value"),
            dimension=read("dimension", ""),
            release=0 if release is None else release,
            vintage_id=read("vintage_id") or "",
            retracted=read("retracted", False),
        )

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "entity": self.entity,
            "field": self.field,
            "event_time": self.event_time,
            "known_at": self.known_at,
            "value": self.value,
        }
        if self.dimension:
            out["dimension"] = self.dimension
        if self.release:
            out["release"] = self.release
        if self.vintage_id:
            out["vintage_id"] = self.vintage_id
        if self.retracted:
            out["retracted"] = True
        return out


def ambiguous(row: PitRow) -> PanelRefused:
    return PanelRefused(
        "release_ambiguous",
        f"{row.key} has two different rows known at {row.known_at} with the same release",
    )


class AsOfView(Mapping[Key, PitRow]):
    """What was knowable at ``decision_time``: one row per key, retracted keys absent."""

    def __init__(self, rows: Mapping[Key, PitRow], decision_time: datetime) -> None:
        self._rows = {key: rows[key] for key in rows if not rows[key].retracted}
        self.decision_time = decision_time

    def __getitem__(self, key: Key) -> PitRow:
        return self._rows[key]

    def __iter__(self) -> Iterator[Key]:
        return iter(self._rows)

    def __len__(self) -> int:
        return len(self._rows)

    def value(self, entity: str, field: str, day: str, dimension: str = DAILY) -> Any:
        """The value dated ``day`` (``YYYY-MM-DD``), or ``None`` when none is knowable."""
        row = self._rows.get((entity, field, f"{day}T00:00:00Z", dimension))
        return None if row is None else row.value

    def entities(self, field: str, day: str, dimension: str = DAILY) -> list[str]:
        """The entities with a knowable ``field`` dated ``day``, sorted."""
        wanted = (field, f"{day}T00:00:00Z", dimension)
        return sorted(key[0] for key in self._rows if key[1:] == wanted)


def as_of_view(rows: Iterable[Any], decision_time: str | datetime) -> AsOfView:
    """Per key, the latest release with ``known_at <= decision_time``.

    The result does not depend on the order of ``rows``. Two different rows of one key that tie
    on ``known_at``, release and vintage id have no defined order, so that is refused."""
    moment = parse_utc(decision_time, "decision_time")
    best: dict[Key, PitRow] = {}
    tied: set[Key] = set()
    for item in rows:
        row = PitRow.of(item)
        if row.known > moment:
            continue
        held = best.get(row.key)
        if held is None or row.order > held.order:
            best[row.key] = row
            tied.discard(row.key)
        elif row.order == held.order and row != held:
            tied.add(row.key)
    if tied:
        raise ambiguous(best[min(tied)])
    return AsOfView(best, moment)


def input_ages(
    view: Mapping[Key, Any] | Iterable[Any], decision_time: str | datetime
) -> dict[Key, timedelta]:
    """How long each input had been known at ``decision_time``. A row known later is refused, so
    an age is never negative."""
    moment = parse_utc(decision_time, "decision_time")
    ages: dict[Key, timedelta] = {}
    for item in view.values() if isinstance(view, Mapping) else view:
        row = PitRow.of(item)
        if row.known > moment:
            raise PanelRefused(
                "known_after_decision",
                f"{row.key} is known at {row.known_at}, after {utc_text(moment)}",
            )
        if row.key in ages:
            raise PanelRefused("view_not_unique", f"{row.key} appears twice: pass an as-of view")
        ages[row.key] = moment - row.known
    return ages
