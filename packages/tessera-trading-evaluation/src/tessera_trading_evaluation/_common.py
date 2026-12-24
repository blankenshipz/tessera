"""Coded refusals, input checks and evidence tags shared by the evaluation modules."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, date, datetime
from fractions import Fraction
from typing import Any

# Core's vocabulary (``tessera_control.scoring_harness``), copied by value on purpose: this
# package does not import the control plane.
EVIDENCE_CLASSES = ("live", "replay", "revised")
MIXED_EVIDENCE = "mixed_evidence_class"


class EvaluationRefused(ValueError):  # noqa: N818 - condition name, as in core
    """Something this package will not compute. ``str()`` is ``code: detail``."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


class PeerPackageAbsent(EvaluationRefused, AttributeError):
    """A lazy name whose optional peer is absent. Also an ``AttributeError``, so that ``hasattr``
    is false for it."""


def finite(value: Any, name: str, code: str = "value_invalid") -> float:
    """A finite real number (a bool is not one)."""
    if not isinstance(value, bool) and isinstance(value, int | float):
        try:
            number = float(value)
        except OverflowError:  # an integer beyond the largest float
            number = math.inf
        if math.isfinite(number):
            return number
    raise EvaluationRefused(code, f"{name} is not a finite number")


def positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise EvaluationRefused("parameter_invalid", f"{name} must be a positive integer")
    return value


def fraction(value: Any, name: str, most: Fraction) -> Fraction:
    """A share in (0, ``most``], read exactly as written, so 0.1 of 30 names is 3 names."""
    exact = Fraction(str(finite(value, name, "parameter_invalid")))
    if not 0 < exact <= most:
        raise EvaluationRefused("parameter_invalid", f"{name} must be in (0, {most}]")
    return exact


def check_day(value: Any, name: str = "date") -> str:
    try:
        if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise EvaluationRefused("date_invalid", f"{name} must be a real day written YYYY-MM-DD")


def check_text(value: Any, name: str, code: str = "value_invalid") -> str:
    if not isinstance(value, str) or not value.strip():
        raise EvaluationRefused(code, f"{name} must be a non-empty string")
    return value


def parse_time(value: Any, name: str) -> datetime:
    """An ISO 8601 time with an offset (or an aware ``datetime``), in UTC."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            value = None
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise EvaluationRefused("time_invalid", f"{name} must be an ISO 8601 time with an offset")
    return value.astimezone(UTC)


def utc_text(moment: datetime) -> str:
    return moment.astimezone(UTC).replace(tzinfo=None).isoformat() + "Z"


def check_rows(rows: Any, name: str = "rows") -> list[Mapping[str, Any]]:
    """The rows as a list of mappings; an empty list is refused."""
    if isinstance(rows, str | bytes | Mapping) or not isinstance(rows, Iterable):
        raise EvaluationRefused("rows_invalid", f"{name} must be a list of records")
    found = list(rows)
    if not found:
        raise EvaluationRefused("rows_empty", f"{name} has no records")
    if not all(isinstance(row, Mapping) for row in found):
        raise EvaluationRefused("rows_invalid", f"each of {name} must be a record")
    return found


def field(row: Mapping[str, Any], key: str) -> float:
    """A required number. Absent or null is refused as ``<key>_missing``, never skipped."""
    where = f"{row.get('instrument')} on {row.get('date')}"
    if row.get(key) is None:
        raise EvaluationRefused(f"{key}_missing", f"{key} is missing for {where}")
    return finite(row[key], f"{key} for {where}")


def simple_return(row: Mapping[str, Any], key: str) -> float:
    value = field(row, key)
    if value < -1.0:
        raise EvaluationRefused("value_invalid", f"{key} loses more than 100%")
    return value


def by_date(rows: Sequence[Mapping[str, Any]]) -> dict[str, list[Mapping[str, Any]]]:
    """Rows grouped by day, in day then instrument order. A repeated pair is refused."""
    found: dict[tuple[str, str], Mapping[str, Any]] = {}
    for row in rows:
        key = (check_day(row.get("date")), check_text(row.get("instrument"), "instrument"))
        if key in found:
            raise EvaluationRefused("duplicate_row", f"{key[1]} appears twice on {key[0]}")
        found[key] = row
    days: dict[str, list[Mapping[str, Any]]] = {}
    for key in sorted(found):
        days.setdefault(key[0], []).append(found[key])
    return days


def check_series(series: Any, name: str) -> tuple[list[str | int], list[float]]:
    """Labels and values of a series given as plain numbers in time order (labels are then
    positions from 0) or as ``{date, value}`` records (sorted by day)."""
    if isinstance(series, str | bytes | Mapping) or not isinstance(series, Iterable):
        raise EvaluationRefused("series_invalid", f"{name} must be a list")
    items = list(series)
    if not items:
        raise EvaluationRefused("series_empty", f"{name} has no values")
    if not any(isinstance(item, Mapping) for item in items):
        return list(range(len(items))), [finite(item, name) for item in items]
    if not all(isinstance(item, Mapping) for item in items):
        raise EvaluationRefused("series_invalid", f"{name} mixes numbers and records")
    points = sorted((check_day(p.get("date")), finite(p.get("value"), name)) for p in items)
    days = [day for day, _ in points]
    if len(set(days)) != len(days):
        raise EvaluationRefused("duplicate_row", f"{name} has a day twice")
    return list(days), [value for _, value in points]


def rank_by_score(rows: Sequence[Mapping[str, Any]], size: int) -> tuple[list, list, bool]:
    """(bottom ``size`` rows, top ``size`` rows, whether a tie crossed a leg boundary).

    Lowest score first; equal scores fall in instrument order, so the result is deterministic
    but arbitrary at a tied boundary, which is why the tie is reported."""
    ranked = sorted(rows, key=lambda row: (field(row, "score"), row["instrument"]))
    scores = [row["score"] for row in ranked]
    if scores[0] == scores[-1]:
        raise EvaluationRefused("scores_constant", f"every score is equal on {rows[0]['date']}")
    count = len(ranked)
    tied = scores[size - 1] == scores[size] or scores[count - size] == scores[count - size - 1]
    return ranked[:size], ranked[count - size :], tied


def mean(values: Sequence[float]) -> float:
    return math.fsum(values) / len(values)


def stdev(values: Sequence[float]) -> float | None:
    """The sample standard deviation (n - 1), or ``None`` for a single value."""
    if len(values) < 2:
        return None
    centre = mean(values)
    return math.sqrt(math.fsum((v - centre) ** 2 for v in values) / (len(values) - 1))


def check_evidence_class(value: Any) -> str:
    if value is None:
        raise EvaluationRefused("evidence_class_missing", "an evidence class is required")
    if value not in EVIDENCE_CLASSES:
        raise EvaluationRefused(
            "evidence_class_invalid", f"evidence_class must be one of {', '.join(EVIDENCE_CLASSES)}"
        )
    return value


def one_evidence_class(values: Iterable[Any]) -> str:
    """The single class of ``values``. Live, replay and revised are never pooled."""
    found = {check_evidence_class(value) for value in values}
    if not found:
        raise EvaluationRefused("evidence_class_missing", "an evidence class is required")
    if len(found) > 1:
        raise EvaluationRefused(
            MIXED_EVIDENCE, "inputs tagged live, replay or revised cannot be pooled with each other"
        )
    return found.pop()


def tags(rows: Iterable[Any]) -> dict[str, Any]:
    """What the rows say about themselves, to carry on the result: their one evidence class if
    they are tagged (then every row must be), and ``synthetic`` if any row is."""
    records = [row for row in rows if isinstance(row, Mapping)]
    out: dict[str, Any] = {}
    if any(row.get("evidence_class") is not None for row in records):
        out["evidence_class"] = one_evidence_class(row.get("evidence_class") for row in records)
    if any(row.get("synthetic") for row in records):
        out["synthetic"] = True
    return out


def merge_tags(*results: Mapping[str, Any]) -> dict[str, Any]:
    """The tags of several results as one; results of different classes are refused."""
    out: dict[str, Any] = {}
    classes = [r["evidence_class"] for r in results if r.get("evidence_class") is not None]
    if classes:
        out["evidence_class"] = one_evidence_class(classes)
    if any(result.get("synthetic") for result in results):
        out["synthetic"] = True
    return out
