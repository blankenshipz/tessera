"""Proposes how much tighter than the guard's limits the optimizer should plan.

Each period is a mapping with ``period`` (a day), ``planned`` and ``actual``: positions by name,
as fractions of net asset value. A name missing from one side is a position of zero there. A
plan-against-actual record may give its ``plan`` (with ``target_weights``) instead of ``planned``;
if it has both, they must be the same positions. The actual positions must always be added, as they
are not in the plan. Once one period declares an ``evidence_class``, every period must, and it must
be the same.

The gap of a period is the largest absolute difference of any one name, because a limit has to
hold for every name at once. The margin is the ``quantile`` point of those gaps times
``multiplier``. It is sized for a limit on single positions, not for one on gross or net.

The result is a proposal. This module applies nothing and writes nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ._common import (
    SnapshotRefused,
    by_period,
    check_text,
    count_parameter,
    digest,
    finite,
    parameter,
    row_labels,
)
from ._common import quantile as quantile_of

METHOD = "quantile over periods of the largest absolute single-name gap, times the multiplier"


def _positions(value: Any, name: str, period: str) -> dict[str, float]:
    if value is None:
        raise SnapshotRefused(f"{name}_missing", f"{name} positions are missing for {period}")
    if not isinstance(value, Mapping):
        raise SnapshotRefused("value_invalid", f"{name} for {period} must be a mapping")
    return {
        check_text(symbol, "position name"): finite(weight, f"{name} {symbol} on {period}")
        for symbol, weight in value.items()
    }


def _held(positions: Mapping[str, float]) -> dict[str, float]:
    return {symbol: weight for symbol, weight in positions.items() if weight}


def _planned(row: Mapping[str, Any], period: str) -> dict[str, float]:
    plan, planned = row.get("plan"), row.get("planned")
    targets = plan.get("target_weights") if isinstance(plan, Mapping) else None
    found = _positions(targets if planned is None else planned, "planned", period)
    if planned is not None and targets is not None:
        if _held(found) != _held(_positions(targets, "target_weights", period)):
            raise SnapshotRefused(
                "field_conflict", f"planned and plan.target_weights disagree for {period}"
            )
    return found


def propose_margin(
    periods: Any, *, quantile: float, multiplier: float, min_periods: int
) -> dict[str, Any]:
    share = parameter(quantile, "quantile", low=0.0, high=1.0)
    factor = parameter(multiplier, "multiplier", low=0.0)
    least = count_parameter(min_periods, "min_periods")
    given = by_period(periods)
    tags = row_labels(given)
    if len(given) < least:
        raise SnapshotRefused("too_few_periods", f"{len(given)} periods, {least} needed")
    used, gaps = [], []
    for period, row in given:
        planned = _planned(row, period)
        actual = _positions(row.get("actual"), "actual", period)
        used.append({"period": period, "planned": planned, "actual": actual})
        worst, name = 0.0, None
        for symbol in sorted(planned.keys() | actual.keys()):
            gap = abs(actual.get(symbol, 0.0) - planned.get(symbol, 0.0))
            if gap > worst:
                worst, name = finite(gap, f"gap of {symbol} on {period}"), symbol
        gaps.append({"period": period, "largest_gap": worst, "name": name})
    point = quantile_of([gap["largest_gap"] for gap in gaps], share)
    return {
        "kind": "margin_proposal",
        **tags,
        "status": "proposal",
        "applied": False,
        "method": METHOD,
        "quantile": share,
        "multiplier": factor,
        "min_periods": least,
        "inputs_digest": digest(used),
        "gaps": gaps,
        "gap_at_quantile": point,
        "proposed_margin": finite(point * factor, "margin"),
    }
