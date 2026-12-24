"""The evaluation record: canonical bytes, a sha256 and one evidence class.

A **record** always holds the views, in their fixed order, and may hold controls, cohorts and
relative skill. A **section** is one of those alone, for inspection, and says it is not a full
report. Both are descriptive: neither carries a verdict, and a field that looks like one is
refused. Every evidence class anywhere inside must equal the declared one, and a synthetic input
anywhere labels the whole output synthetic.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping
from typing import Any

from ._common import EvaluationRefused, check_evidence_class, one_evidence_class
from .views import REPORT_ORDER, check_report_order

RECORD_SCHEMA = "tessera.trading.evaluation/1"
SECTIONS = ("views", "controls", "cohorts", "relative_skill")
NOTICE = "Descriptive evaluation: it decides nothing."
VERDICT_KEYS = frozenset(
    {
        "approved",
        "decision",
        "gate",
        "gate_decision",
        "gate_passed",
        "gate_verdict",
        "pass",
        "pass_fail",
        "passed",
        "verdict",
    }
)


def canonical_bytes(payload: Any) -> bytes:
    """Sorted keys, compact separators, ASCII, no NaN or infinity, text keys only."""
    for key, _ in _fields(payload):
        if not isinstance(key, str):
            raise EvaluationRefused("not_canonical", f"key {key!r} is not text")
    try:
        text = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
        )
    except (TypeError, ValueError) as error:
        raise EvaluationRefused("not_canonical", str(error)) from None
    return text.encode("ascii")


def digest(payload: Any) -> str:
    """The sha256 of the canonical bytes."""
    return hashlib.sha256(canonical_bytes(payload)).hexdigest()


def seal(record: Mapping[str, Any]) -> dict[str, Any]:
    """The record beside the sha256 of its canonical bytes."""
    return {"record": dict(record), "sha256": digest(record)}


def _fields(value: Any) -> Iterator[tuple[Any, Any]]:
    """Every key and value of every mapping inside ``value``."""
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield key, item
            yield from _fields(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _fields(item)


def _label(
    kind: str, sections: Mapping[str, Any], evidence_class: str, synthetic: bool
) -> dict[str, Any]:
    declared = check_evidence_class(evidence_class)
    classes, made_up = [declared], bool(synthetic)
    for name, body in sections.items():
        if name not in SECTIONS:
            raise EvaluationRefused("section_unknown", f"{name!r} is not one of {SECTIONS}")
        if not isinstance(body, Mapping):
            raise EvaluationRefused("section_invalid", f"{name} must be a record")
        for key, value in _fields(body):
            if key in VERDICT_KEYS:
                raise EvaluationRefused("verdict_refused", f"{name} carries {key!r}")
            if key == "evidence_class":
                classes.append(value)
            made_up = made_up or (key == "synthetic" and bool(value))
    out: dict[str, Any] = {
        "schema": RECORD_SCHEMA,
        "kind": kind,
        "descriptive": True,
        "notice": NOTICE,
        "evidence_class": one_evidence_class(classes),
        "synthetic": made_up,
    }
    if made_up:
        out["label"] = "synthetic"
    return out


def build_record(
    sections: Mapping[str, Any], *, evidence_class: str, synthetic: bool = False
) -> dict[str, Any]:
    """The full record. ``sections['views']`` is required and must follow ``REPORT_ORDER``."""
    views = sections.get("views")
    check_report_order(views.get("views") if isinstance(views, Mapping) else None)
    record = {
        **_label("evaluation_record", sections, evidence_class, synthetic),
        "report_order": list(REPORT_ORDER),
        "sections_absent": [name for name in SECTIONS if name not in sections],
        **sections,
    }
    canonical_bytes(record)
    return record


def build_section(
    name: str, body: Mapping[str, Any], *, evidence_class: str, synthetic: bool = False
) -> dict[str, Any]:
    """One section alone, marked as not being a full report."""
    sections = {name: body}
    label = _label("evaluation_section", sections, evidence_class, synthetic)
    if name == "views":
        check_report_order(body.get("views"))
    section = {**label, "complete_report": False, **sections}
    canonical_bytes(section)
    return section
