"""ADR 0239: a stage succeeds only if it produced the metrics its spec declares.

Pure and read-only: it judges the measurements the evidence step recorded on an attempt
against the stage's declarations. It never reads artifacts and never changes a stored result,
so the runner's conclusion step and the backfill check share one predicate.
"""

from __future__ import annotations

import json
import math
from typing import Any

from .campaign_models import required_metric_names

METRICS_INCOMPLETE = "metrics_incomplete"

_COMPARE = {
    "lt": lambda a, b: a < b,
    "le": lambda a, b: a <= b,
    "gt": lambda a, b: a > b,
    "ge": lambda a, b: a >= b,
    "eq": lambda a, b: a == b,
}


def _number(value: Any) -> float | None:
    """A finite, non-boolean number, else ``None`` (NaN, inf, strings and bools never count)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:  # an integer too large for a float is not a usable measurement
        return None
    return number if math.isfinite(number) else None


def recorded_values(measurements_json: str | None) -> dict[str, Any]:
    """Name to recorded value; a malformed or absent record yields no values (fail closed)."""
    try:
        items = json.loads(measurements_json or "[]")
    except ValueError:
        return {}
    if not isinstance(items, list):
        return {}
    return {
        item["name"]: item.get("value")
        for item in items
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    }


def metric_problems(stage: Any, measurements_json: str | None) -> list[str]:
    """Every reason the recorded measurements do not satisfy the stage's declarations.

    Empty means the stage may succeed. ``stage`` is a normalised or spec stage (``metrics``,
    ``completion``, ``stop_when``, ``retry``, ``gate_evidence``, ``evaluation``)."""
    values = recorded_values(measurements_json)
    required = required_metric_names(stage)
    problems: list[str] = []
    for metric in stage.metrics:
        raw = values.get(metric.name)
        number = _number(raw)
        if metric.name in required and number is None:
            why = "not recorded" if raw is None else "not a finite number"
            problems.append(f"required metric {metric.name} {why}")
            continue
        if number is None:
            continue  # optional and absent
        if metric.minimum is not None and number < metric.minimum:
            problems.append(f"metric {metric.name}={number:g} is below minimum {metric.minimum:g}")
        if metric.maximum is not None and number > metric.maximum:
            problems.append(f"metric {metric.name}={number:g} is above maximum {metric.maximum:g}")
    for check in stage.completion:
        left = _number(values.get(check.metric))
        right = check.value if check.other is None else _number(values.get(check.other))
        label = f"{check.metric} {check.op} {check.value if check.other is None else check.other}"
        if left is None or right is None:
            problems.append(f"completion check {label} has no recorded value to test")
        elif not _COMPARE[check.op](left, float(right)):
            problems.append(f"completion check {label} failed ({left:g} vs {float(right):g})")
    return problems


def metric_failure_detail(problems: list[str]) -> str:
    """The attempt's ``failure_detail``: bounded, with the first reasons named."""
    head = "; ".join(problems[:4])
    more = f" (+{len(problems) - 4} more)" if len(problems) > 4 else ""
    return f"{METRICS_INCOMPLETE}: {head}{more}"[:500]
