"""Rebuilds the live snapshots in a backtest, under the delays recorded live.

A **delay schedule** has one entry per period: ``period`` (a label), ``as_of``,
``cut_lead_seconds`` (how long before the as-of time the system stopped looking) and ``delays``
(per entity, the seconds from availability until the system could use a value). In the backtest a
vintage is visible only if ``known_at + delay <= as_of - cut_lead``.

A delay that was not recorded is refused. It is never taken as zero, which would show the
backtest data earlier than the live system had it.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ._common import (
    Clock,
    SnapshotRefused,
    canonical_bytes,
    check_mapping,
    check_rows,
    check_text,
    digest,
    duration,
    seconds,
)
from .freeze import check_manifest, compare, freeze

SCHEDULE_SCHEMA = "tessera.trading.delay_schedule/1"
_FIELDS = ("period", "as_of", "cut_lead_seconds", "delays")


def record_period(snapshot: Any, period: str) -> dict[str, Any]:
    """The schedule entry of one live snapshot, which must have been frozen with its delays."""
    check_manifest(snapshot)
    if snapshot["delays"] is None:
        raise SnapshotRefused("delay_missing", f"the snapshot of {period} records no delays")
    return {
        "period": check_text(period, "period"),
        "as_of": snapshot["as_of"],
        "cut_lead_seconds": snapshot["cut_lead_seconds"],
        "delays": dict(snapshot["delays"]),
    }


def build_schedule(entries: Any) -> dict[str, Any]:
    """The entries in as-of order, sealed by ``schedule_digest``."""
    clock = Clock()
    found: dict[str, tuple[Any, dict[str, Any]]] = {}
    for entry in check_rows(entries, "schedule"):
        period = check_text(entry.get("period"), "period")
        absent = [name for name in _FIELDS if entry.get(name) is None]
        if absent:
            raise SnapshotRefused("delay_missing", f"{period} does not record {absent}")
        if unknown := sorted(str(name) for name in entry.keys() - set(_FIELDS)):
            raise SnapshotRefused("schedule_invalid", f"{period} has unknown fields {unknown}")
        if period in found:
            raise SnapshotRefused("schedule_inconsistent", f"{period} is recorded twice")
        moment = clock.instant(entry["as_of"], f"as_of of {period}")
        found[period] = (
            moment,
            {
                "period": period,
                "as_of": clock.text(moment),
                "cut_lead_seconds": seconds(
                    duration(entry["cut_lead_seconds"], f"cut_lead_seconds of {period}")
                ),
                "delays": {
                    check_text(name, "delay entity"): seconds(
                        duration(value, f"delay of {name} in {period}")
                    )
                    for name, value in check_mapping(entry["delays"], "delays").items()
                },
            },
        )
    if not found:
        raise SnapshotRefused("delay_missing", "the schedule records no period")
    if len({moment for moment, _ in found.values()}) != len(found):
        raise SnapshotRefused("schedule_inconsistent", "two periods have the same as-of time")
    ordered = sorted(found.values(), key=lambda item: item[0])
    body = {
        "schema": SCHEDULE_SCHEMA,
        "kind": "delay_schedule",
        "periods": [entry for _, entry in ordered],
    }
    return {**body, "schedule_digest": digest(body)}


def check_schedule(schedule: Any) -> dict[str, Any]:
    """A sealed schedule that still matches its digest, or a list of entries, now sealed."""
    if not isinstance(schedule, Mapping):
        return build_schedule(schedule)
    again = build_schedule(schedule.get("periods"))
    if canonical_bytes(again) != canonical_bytes(schedule):
        raise SnapshotRefused("schedule_invalid", "the schedule does not match its digest")
    return again


def _entry(schedule: Mapping[str, Any], period: str) -> Mapping[str, Any]:
    for entry in schedule["periods"]:
        if entry["period"] == period:
            return entry
    raise SnapshotRefused("delay_missing", f"no delays are recorded for {period}")


def _rebuild(rows: Any, entry: Mapping[str, Any]) -> dict[str, Any]:
    as_of = Clock().instant(entry["as_of"], "as_of")
    try:
        cut = as_of - duration(entry["cut_lead_seconds"], "cut_lead_seconds")
    except OverflowError:
        raise SnapshotRefused("delay_invalid", "cut_lead_seconds is out of range") from None
    return freeze(rows, as_of=as_of, cut_time=cut, delays=entry["delays"])


def rebuild(rows: Any, schedule: Any, period: str) -> dict[str, Any]:
    """The backtest's snapshot of ``period`` under the recorded delays."""
    return _rebuild(rows, _entry(check_schedule(schedule), period))


def replay(rows: Any, schedule: Any, live: Mapping[str, Any]) -> dict[str, Any]:
    """Rebuild every scheduled period and compare it with its live snapshot.

    ``live`` maps each period to its live manifest. The schedule and the manifests must cover
    the same periods and agree on the as-of time, the cut and the delays."""
    checked = check_schedule(schedule)
    check_mapping(live, "live")
    for period in live:
        _entry(checked, period)
    results = []
    for entry in checked["periods"]:
        period = entry["period"]
        if period not in live:
            raise SnapshotRefused("live_snapshot_missing", f"no live snapshot for {period}")
        if record_period(live[period], period) != entry:
            raise SnapshotRefused(
                "schedule_inconsistent", f"{period}: the schedule and the live snapshot disagree"
            )
        results.append({"period": period, **compare(live[period], _rebuild(rows, entry))})
    return {
        "kind": "delay_replay",
        "schedule_digest": checked["schedule_digest"],
        "all_same": all(result["same"] for result in results),
        "periods": results,
    }
