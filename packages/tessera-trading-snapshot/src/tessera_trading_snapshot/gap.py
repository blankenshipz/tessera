"""The exploitation gap: the return the optimizer expected against the return it got.

Each period is a mapping with ``period`` (a day), ``predicted_return``, ``realized_return`` and
``disagreement`` (the ensemble's, zero or more, in any one unit). Other fields are ignored, so a
plan-against-actual record with these fields added can be passed as it is.

* ``ratio`` is realized over predicted. It is undefined (``None``) unless the predicted return is
  above ``min_predicted_return``: near zero it explodes and below zero its sign means the reverse.
* ``total_ratio`` is the summed realized over the summed predicted return of the periods whose own
  ratio is defined, and only those. It is ``None`` when there are none.
* ``gap`` is predicted minus realized, so a positive gap is a shortfall.

**Stuck below the floor** means the latest ``persistence`` defined ratios are all below ``floor``.
Undefined periods are skipped: they neither extend a run nor end it. **Growing with disagreement**
means the correlation of gap and disagreement is at least ``correlation_threshold``. The relation
is unknown (``None``) with fewer than ``min_periods`` periods. That is at least 3, because two
points always correlate perfectly. A flag is ``None`` when there is too little data to say. The
numbers are the caller's, fixed in advance.

Once one period declares an ``evidence_class``, every period must, and it must be the same.

Descriptive only. The design's response to either flag is to shrink forecasts further, which is
named in the result and never done here.
"""

from __future__ import annotations

import math
import statistics
from typing import Any

from ._common import (
    SnapshotRefused,
    by_period,
    count_parameter,
    digest,
    finite,
    parameter,
    row_labels,
)

RESPONSE = "The design's response is to shrink forecasts further. Nothing is applied here."
_NUMBERS = ("predicted_return", "realized_return", "disagreement")


def _number(row: Any, name: str, period: str) -> float:
    if row.get(name) is None:
        raise SnapshotRefused(f"{name}_missing", f"{name} is missing for {period}")
    return finite(row[name], f"{name} for {period}")


def _ratio(realized: float, predicted: float, above: float) -> float | None:
    return finite(realized / predicted, "ratio") if predicted > above else None


def _relation(records: list[dict[str, Any]], least: int) -> dict[str, Any]:
    out: dict[str, Any] = dict.fromkeys(
        ("correlation", "slope", "low_disagreement_mean_gap", "high_disagreement_mean_gap")
    )
    gaps = [record["gap"] for record in records]
    spread = [record["disagreement"] for record in records]
    if len(records) < least or min(spread) == max(spread):
        return out
    out["slope"] = finite(statistics.linear_regression(spread, gaps).slope, "slope")
    if min(gaps) != max(gaps):
        out["correlation"] = finite(statistics.correlation(spread, gaps), "correlation")
    ranked = sorted(records, key=lambda record: (record["disagreement"], record["period"]))
    half = len(ranked) // 2
    for name, part in (("low", ranked[:half]), ("high", ranked[-half:])):
        out[f"{name}_disagreement_mean_gap"] = math.fsum(r["gap"] for r in part) / half
    return out


def exploitation_gap(
    periods: Any,
    *,
    floor: float,
    persistence: int,
    min_predicted_return: float,
    correlation_threshold: float,
    min_periods: int,
) -> dict[str, Any]:
    """The ratio and gap of each period, the two flags and what they rest on."""
    least = parameter(floor, "floor")
    needed = count_parameter(persistence, "persistence")
    above = parameter(min_predicted_return, "min_predicted_return", low=0.0)
    threshold = parameter(correlation_threshold, "correlation_threshold", low=0.0, high=1.0)
    enough = count_parameter(min_periods, "min_periods", 3)

    given = by_period(periods)
    tags = row_labels(given)
    records = []
    for period, row in given:
        numbers = {name: _number(row, name, period) for name in _NUMBERS}
        if numbers["disagreement"] < 0:
            raise SnapshotRefused("value_invalid", f"disagreement for {period} is negative")
        predicted, realized = numbers["predicted_return"], numbers["realized_return"]
        records.append(
            {
                "period": period,
                **numbers,
                "gap": finite(predicted - realized, f"gap for {period}"),
                "ratio": _ratio(realized, predicted, above),
            }
        )

    defined = [record for record in records if record["ratio"] is not None]
    run = longest = 0
    for record in defined:
        run = run + 1 if record["ratio"] < least else 0
        longest = max(longest, run)
    stuck = run >= needed if len(defined) >= needed else None
    try:
        total = _ratio(
            math.fsum(record["realized_return"] for record in defined),
            math.fsum(record["predicted_return"] for record in defined),
            0.0,  # each of these is above min_predicted_return already
        )
        relation = _relation(records, enough)
    except (OverflowError, statistics.StatisticsError):
        raise SnapshotRefused("value_invalid", "the returns are out of range") from None
    correlation = relation["correlation"]
    grows = None if correlation is None else correlation >= threshold
    return {
        "kind": "exploitation_gap",
        **tags,
        "inputs_digest": digest(
            [{name: record[name] for name in ("period", *_NUMBERS)} for record in records]
        ),
        "floor": least,
        "persistence": needed,
        "min_predicted_return": above,
        "correlation_threshold": threshold,
        "min_periods": enough,
        "periods": records,
        "periods_with_ratio": len(defined),
        "total_ratio": total,
        "current_run_below_floor": run,
        "longest_run_below_floor": longest,
        "disagreement_relation": relation,
        "flags": {"stuck_below_floor": stuck, "gap_grows_with_disagreement": grows},
        "design_response": RESPONSE if stuck or grows else None,
    }
