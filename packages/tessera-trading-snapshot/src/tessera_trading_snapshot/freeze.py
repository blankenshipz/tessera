"""The frozen as-of snapshot: what was known at the cut, how old it was, and one digest.

A **vintage row** is a mapping with

* ``entity`` (alias ``series``): the name of the input, such as ``"AAPL/eps"``;
* ``event_time``: the day or instant the value is about;
* ``known_at`` (alias ``known_from``): the instant the value became available;
* ``value``: a finite number;
* ``release`` (alias ``revision``), optional: an integer that orders rows with one ``known_at``.
  It may not fall as ``known_at`` rises, since the latest vintage would then be unclear;
* ``known_to``, optional: the instant the row was closed.

For each (``entity``, ``event_time``) the snapshot holds the latest vintage known at the cut:
``known_at + delay <= cut_time <= as_of``. If that vintage was itself closed by the cut with
nothing after it, the value was withdrawn and the input is absent. Of a row known only after the
cut, nothing but ``known_at`` is looked at, and nothing about it (not even a count) is reported.
A ``known_to`` after the cut is ignored, even one written without its offset or time of day if it
is more than a calendar day later. A ``known_to`` that cannot be placed in time is refused: it
might be a withdrawal before the cut.

Each input carries two ages, both counted back from ``as_of``: ``age_seconds`` since ``known_at``
(how stale the vintage is) and ``event_age_seconds`` since ``event_time`` (negative for an event
still to come). Forecasts get the inputs with these ages, through :func:`model_inputs`.

The digest covers the whole manifest. It has no evidence class inside: a live snapshot and its
faithful replay must have the same digest, so the class belongs on the record around it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from ._common import (
    Clock,
    SnapshotRefused,
    aliased,
    canonical_bytes,
    check_mapping,
    check_rows,
    check_text,
    digest,
    duration,
    finite,
    seconds,
    surely_after,
)

SNAPSHOT_SCHEMA = "tessera.trading.snapshot/1"
Key = tuple[str, str]  # (entity, event_time)


@dataclass(frozen=True)
class Vintage:
    entity: str
    event_time: str
    event_moment: datetime
    known_at: datetime
    known_to: datetime | None
    value: float
    release: int | None


@dataclass(frozen=True)
class View:
    """What may be seen: the as-of time, the cut and the delay of each entity, if recorded."""

    clock: Clock
    as_of: datetime
    cut: datetime
    delays: dict[str, timedelta] | None

    def delay(self, entity: str) -> timedelta:
        if self.delays is None:
            return timedelta()
        if entity not in self.delays:
            raise SnapshotRefused("delay_missing", f"no delay is recorded for {entity!r}")
        return self.delays[entity]


def make_view(as_of: Any, cut_time: Any, delays: Any) -> View:
    clock = Clock()
    moment = clock.instant(as_of, "as_of")
    cut = moment if cut_time is None else clock.instant(cut_time, "cut_time")
    if cut > moment:
        raise SnapshotRefused("cut_after_as_of", "the snapshot cut is after the as-of time")
    if delays is not None:
        delays = {
            check_text(name, "delay entity"): duration(value, f"delay of {name}")
            for name, value in check_mapping(delays, "delays").items()
        }
    return View(clock, moment, cut, delays)


def visible_vintages(rows: Any, view: View) -> dict[Key, list[Vintage]]:
    """Every vintage known at the cut, oldest first, by input. Later rows are not read."""
    found: dict[Key, list[Vintage]] = {}
    for row in check_rows(rows):
        known_at = view.clock.instant(aliased(row, "known_at", "known_from"), "known_at")
        if known_at > view.cut:
            continue
        entity = check_text(aliased(row, "entity", "series"), "entity")
        if view.cut - known_at < view.delay(entity):
            continue
        event_time, moment = view.clock.event(row.get("event_time"), "event_time")
        where = f"{entity} at {event_time}"
        release = aliased(row, "release", "revision")
        if release is not None and (isinstance(release, bool) or not isinstance(release, int)):
            raise SnapshotRefused("release_invalid", f"release of {where} must be an integer")
        known_to = row.get("known_to")
        if known_to is not None and surely_after(known_to, view.cut):
            known_to = None
        if known_to is not None:
            known_to = view.clock.instant(known_to, "known_to")
            if known_to > view.cut:
                known_to = None  # not yet closed at the cut
            elif known_to <= known_at:
                raise SnapshotRefused("known_to_invalid", f"{where} was closed before it opened")
        value = finite(row.get("value"), f"value of {where}")
        vintage = Vintage(entity, event_time, moment, known_at, known_to, value, release)
        found.setdefault((entity, event_time), []).append(vintage)
    for (entity, event_time), vintages in found.items():
        vintages.sort(key=lambda v: (v.known_at, v.release is not None, v.release or 0))
        for earlier, later in zip(vintages, vintages[1:], strict=False):
            if earlier.known_at == later.known_at and (
                earlier.release is None or earlier.release == later.release
            ):
                raise SnapshotRefused(
                    "vintage_ambiguous",
                    f"{entity} at {event_time} has two rows with one known_at and no release order",
                )
        releases = [v.release for v in vintages if v.release is not None]
        if releases != sorted(releases):
            raise SnapshotRefused(
                "release_order_conflict",
                f"{entity} at {event_time} has a lower release known after a higher one",
            )
    return found


def freeze(
    rows: Any,
    *,
    as_of: Any,
    cut_time: Any = None,
    delays: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """The snapshot manifest, sealed by ``snapshot_digest``.

    ``cut_time`` is when the system stopped looking, at or before ``as_of`` (and is ``as_of``
    when not given). ``delays`` holds, per entity, the seconds from ``known_at`` until the
    system could use a value; every entity with a row known by the cut needs one. Without
    ``delays`` the manifest says ``null``, meaning not recorded, and cannot be replayed."""
    view = make_view(as_of, cut_time, delays)
    latest: list[Vintage] = []
    formats: dict[str, bool] = {}
    for (entity, event_time), vintages in visible_vintages(rows, view).items():
        is_day = len(event_time) == len("YYYY-MM-DD")
        if formats.setdefault(entity, is_day) != is_day:
            raise SnapshotRefused("event_time_mixed", f"{entity} has both days and instants")
        last = vintages[-1]
        if last.known_to is None or view.cut - last.known_to < view.delay(entity):
            latest.append(last)
    if not latest:
        raise SnapshotRefused("snapshot_empty", "nothing was known at the cut")
    latest.sort(key=lambda v: (v.entity, v.event_moment))
    text = view.clock.text
    recorded = view.delays
    body = {
        "schema": SNAPSHOT_SCHEMA,
        "kind": "snapshot",
        "as_of": text(view.as_of),
        "cut_time": text(view.cut),
        "cut_lead_seconds": seconds(view.as_of - view.cut),
        "delays": None if recorded is None else {k: seconds(v) for k, v in recorded.items()},
        "inputs": [
            {
                "entity": v.entity,
                "event_time": v.event_time,
                "known_at": text(v.known_at),
                "release": v.release,
                "value": v.value,
                "delay_seconds": None if recorded is None else seconds(recorded[v.entity]),
                "age_seconds": seconds(view.as_of - v.known_at),
                "event_age_seconds": seconds(view.as_of - v.event_moment),
            }
            for v in latest
        ],
    }
    return {**body, "snapshot_digest": digest(body)}


def verify(manifest: Any) -> bool:
    """Whether the manifest is exactly what :func:`freeze` makes of its own inputs.

    That recomputes the digest, and also catches a manifest resealed after an edit that breaks
    a rule: an input known after the cut, a wrong age, an extra field."""
    try:
        again = freeze(
            manifest["inputs"],
            as_of=manifest["as_of"],
            cut_time=manifest["cut_time"],
            delays=manifest["delays"],
        )
        return canonical_bytes(again) == canonical_bytes(manifest)
    except (SnapshotRefused, KeyError, TypeError):
        return False


def check_manifest(manifest: Any, name: str = "snapshot") -> Mapping[str, Any]:
    if not verify(manifest):
        raise SnapshotRefused("snapshot_invalid", f"{name} does not match its digest and rules")
    return manifest


def model_inputs(manifest: Mapping[str, Any]) -> list[dict[str, Any]]:
    """What a forecast is given: a fresh copy of every input, ages included, ordered by entity
    and then event time."""
    return [dict(item) for item in manifest["inputs"]]


def by_key(manifest: Mapping[str, Any]) -> dict[Key, dict[str, Any]]:
    return {(i["entity"], i["event_time"]): i for i in model_inputs(manifest)}


def compare(live: Any, rebuilt: Any) -> dict[str, Any]:
    """Whether a backtest rebuilt the live snapshot, and every input where it did not."""
    one = by_key(check_manifest(live, "the live snapshot"))
    two = by_key(check_manifest(rebuilt, "the rebuilt snapshot"))

    def names(keys: set[Key]) -> list[dict[str, str]]:
        return [{"entity": entity, "event_time": event} for entity, event in sorted(keys)]

    header = ("as_of", "cut_time", "cut_lead_seconds", "delays")
    return {
        "same": live["snapshot_digest"] == rebuilt["snapshot_digest"],
        "live_digest": live["snapshot_digest"],
        "rebuilt_digest": rebuilt["snapshot_digest"],
        "header_differences": [name for name in header if live[name] != rebuilt[name]],
        "only_in_live": names(one.keys() - two.keys()),
        "only_in_rebuilt": names(two.keys() - one.keys()),
        "changed": [
            {"entity": key[0], "event_time": key[1], "live": one[key], "rebuilt": two[key]}
            for key in sorted(one.keys() & two.keys())
            if one[key] != two[key]
        ],
    }
