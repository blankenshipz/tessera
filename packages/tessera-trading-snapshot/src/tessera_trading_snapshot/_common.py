"""Coded refusals, input checks, clocks and canonical digests shared by the snapshot modules."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

# Core's vocabulary (``tessera_control.scoring_harness``), copied by value on purpose: this
# package does not import the control plane.
EVIDENCE_CLASSES = ("live", "replay", "revised")
MIXED_EVIDENCE = "mixed_evidence_class"
# Input fields whose keys are names the caller chose (entities, symbols, periods), not fields.
NAME_KEYED = frozenset(
    {"actual", "coefficients", "delays", "families", "live", "planned", "target_weights"}
)


class SnapshotRefused(ValueError):  # noqa: N818 - condition name, as in core
    """Something this package will not compute. ``str()`` is ``code: detail``."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


# -- values -------------------------------------------------------------------------------


def finite(value: Any, name: str, code: str = "value_invalid") -> float:
    """A finite real number as a float (a bool is not one; -0.0 becomes 0.0). An integer a
    float cannot hold exactly is refused, so two different values never share a digest."""
    if not isinstance(value, bool) and isinstance(value, int | float):
        try:
            number = float(value)
        except OverflowError:
            number = math.inf
        if math.isfinite(number) and number == value:
            return number + 0.0
    raise SnapshotRefused(code, f"{name} is not a finite number a float can hold")


def parameter(
    value: Any, name: str, *, low: float | None = None, high: float | None = None
) -> float:
    """A required policy number. There is never a default: ``None`` is refused."""
    if value is None:
        raise SnapshotRefused("parameter_missing", f"{name} is required and has no default")
    number = finite(value, name, "parameter_invalid")
    if (low is not None and number < low) or (high is not None and number > high):
        raise SnapshotRefused("parameter_invalid", f"{name} must be in [{low}, {high}]")
    return number


def count_parameter(value: Any, name: str, least: int = 1) -> int:
    if value is None:
        raise SnapshotRefused("parameter_missing", f"{name} is required and has no default")
    if isinstance(value, bool) or not isinstance(value, int) or value < least:
        raise SnapshotRefused("parameter_invalid", f"{name} must be an integer from {least}")
    return value


def check_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SnapshotRefused("value_invalid", f"{name} must be a non-empty string")
    return value


def check_day(value: Any, name: str) -> str:
    try:
        if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise SnapshotRefused("date_invalid", f"{name} must be a real day written YYYY-MM-DD")


def check_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise SnapshotRefused("value_invalid", f"{name} must be a mapping")
    return value


def check_rows(rows: Any, name: str = "rows") -> list[Mapping[str, Any]]:
    if isinstance(rows, str | bytes | Mapping) or not isinstance(rows, Iterable):
        raise SnapshotRefused("rows_invalid", f"{name} must be a list of records")
    found = list(rows)
    if not all(isinstance(row, Mapping) for row in found):
        raise SnapshotRefused("rows_invalid", f"each of {name} must be a record")
    return found


def by_period(rows: Any) -> list[tuple[str, Mapping[str, Any]]]:
    """Records with a ``period`` day, in day order. None at all, or a repeat, is refused."""
    found: dict[str, Mapping[str, Any]] = {}
    for row in check_rows(rows, "periods"):
        period = check_day(row.get("period"), "period")
        if period in found:
            raise SnapshotRefused("duplicate_period", f"{period} appears twice")
        found[period] = row
    if not found:
        raise SnapshotRefused("rows_empty", "there are no periods")
    return sorted(found.items())


def aliased(row: Mapping[str, Any], name: str, alias: str) -> Any:
    """The field under either of its two names; both with different values is refused."""
    first, second = row.get(name), row.get(alias)
    if first is not None and second is not None and first != second:
        raise SnapshotRefused("field_conflict", f"{name} and {alias} disagree")
    return second if first is None else first


def quantile(values: Sequence[float], share: float) -> float:
    """The linearly interpolated quantile (position ``share * (n - 1)`` of the sorted values)."""
    ordered = sorted(values)
    position = share * (len(ordered) - 1)
    below = math.floor(position)
    above = min(below + 1, len(ordered) - 1)
    part = position - below
    return ordered[below] * (1.0 - part) + ordered[above] * part


# -- time ---------------------------------------------------------------------------------


def seconds(delta: timedelta) -> float:
    return delta.total_seconds()


def duration(value: Any, name: str) -> timedelta:
    """A length of time in seconds, zero or more, to the microsecond."""
    number = finite(value, name, "delay_invalid")
    try:
        if number >= 0:
            return timedelta(seconds=number)
    except OverflowError:
        pass
    raise SnapshotRefused("delay_invalid", f"{name} must be zero or more seconds")


class Clock:
    """Reads times that are either all UTC-convertible or all without an offset.

    The first instant read decides which; an instant of the other kind is refused, because the
    two cannot be put in order. Instants need a time of day: a bare day would silently mean its
    first moment, which for an availability time is hours too early."""

    def __init__(self) -> None:
        self.aware: bool | None = None

    def instant(self, value: Any, name: str) -> datetime:
        moment = value
        if isinstance(value, str) and _day(value) is None:
            try:
                moment = datetime.fromisoformat(value)
            except ValueError:
                moment = None
        if not isinstance(moment, datetime):
            raise SnapshotRefused("time_invalid", f"{name} must be an ISO 8601 date and time")
        aware = moment.utcoffset() is not None
        if self.aware is None:
            self.aware = aware
        if aware != self.aware:
            raise SnapshotRefused("time_mixed", f"{name}: times with and without an offset")
        try:
            return moment.astimezone(UTC) if aware else moment.replace(tzinfo=None, fold=0)
        except OverflowError:
            raise SnapshotRefused("time_invalid", f"{name} is out of range") from None

    def event(self, value: Any, name: str) -> tuple[str, datetime]:
        """An event time and the moment ages count from. A plain day stays a day, and counts
        from its midnight on this clock."""
        day = _day(value)
        if day is not None:
            return day.isoformat(), datetime.combine(day, time(), UTC if self.aware else None)
        moment = self.instant(value, name)
        return self.text(moment), moment

    @staticmethod
    def text(moment: datetime) -> str:
        suffix = "" if moment.tzinfo is None else "Z"
        return moment.replace(tzinfo=None).isoformat() + suffix


def surely_after(value: Any, moment: datetime) -> bool:
    """Whether a time is after ``moment`` however it is read: even as a bare day, without its
    offset or out of range in UTC. An offset is under a day, so two calendar days are enough."""
    day = _day(value)
    if day is None:
        try:
            day = (datetime.fromisoformat(value) if isinstance(value, str) else value).date()
        except (AttributeError, ValueError):
            return False
    return (day - moment.date()).days > 1


def _day(value: Any) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


# -- canonical form -----------------------------------------------------------------------


def _fields(value: Any) -> Iterator[tuple[Any, Any]]:
    """Every key and value of every mapping inside ``value``."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield key, item
            yield from _fields(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _fields(item)


def canonical_bytes(payload: Any) -> bytes:
    """Sorted keys, compact separators, ASCII, shortest exact floats, no NaN or infinity."""
    for key, _ in _fields(payload):
        if not isinstance(key, str):
            raise SnapshotRefused("not_canonical", f"key {key!r} is not text")
    try:
        text = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        )
    except (TypeError, ValueError) as error:
        raise SnapshotRefused("not_canonical", str(error)) from None
    return text.encode("ascii")


def digest(payload: Any) -> str:
    """The sha256 of the canonical bytes."""
    return hashlib.sha256(canonical_bytes(payload)).hexdigest()


def seal(record: Mapping[str, Any]) -> dict[str, Any]:
    """The record beside the sha256 of its canonical bytes."""
    return {"record": dict(record), "sha256": digest(record)}


def _label_fields(value: Any, names: bool = False) -> Iterator[tuple[Any, Any]]:
    """As :func:`_fields`, without the keys of ``NAME_KEYED`` mappings: an entity called
    "synthetic" is not a label. What those keys hold is still searched."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not names:
                yield key, item
            yield from _label_fields(item, not names and key in NAME_KEYED)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _label_fields(item)


def labels(payload: Any, *, evidence_class: Any = None, synthetic: bool = False) -> dict[str, Any]:
    """The one evidence class and the synthetic label of everything inside ``payload``.

    Live, replay and revised data are never pooled, so a second class anywhere is refused."""
    classes = [] if evidence_class is None else [evidence_class]
    for key, value in _label_fields(payload):
        if key == "evidence_class" and value is not None:
            classes.append(value)
        synthetic = synthetic or (key == "synthetic" and bool(value))
    for value in classes:
        if value not in EVIDENCE_CLASSES:
            raise SnapshotRefused(
                "evidence_class_invalid", f"must be one of {', '.join(EVIDENCE_CLASSES)}"
            )
    if len(set(classes)) > 1:
        raise SnapshotRefused(MIXED_EVIDENCE, "live, replay and revised data cannot be pooled")
    out: dict[str, Any] = {"synthetic": synthetic}
    if classes:
        out["evidence_class"] = classes[0]
    if synthetic:
        out["label"] = "synthetic"
    return out


def row_labels(rows: Iterable[tuple[Any, Any]], *, evidence_class: Any = None) -> dict[str, Any]:
    """The :func:`labels` of named records. Once one of them, or the record around them, declares
    an evidence class, each must: a record without one could be of any class."""
    named = list(rows)
    out = labels([row for _, row in named], evidence_class=evidence_class)
    if "evidence_class" in out:
        for name, row in named:
            if "evidence_class" not in labels(row):
                raise SnapshotRefused(
                    "evidence_class_missing", f"{name} declares no evidence class, others do"
                )
    return out
