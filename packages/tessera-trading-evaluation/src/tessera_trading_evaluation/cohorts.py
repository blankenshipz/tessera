"""Top-to-bottom tenth return gap, worst drawdown and IC stability.

* **Decile gap.** On each date, the equal-weighted mean forward return of the highest-scored
  tenth less that of the lowest-scored tenth (``floor(names / 10)`` names each, so at least 10
  names a date), then the plain mean over dates. Gross of cost.
* **Worst drawdown.** The largest loss from a running peak as a share of that peak (0.25 is a 25%
  loss). A return series starts from a capital of 1, which counts as the first peak.
* **IC stability.** Of a daily IC series given as input: mean, sample standard deviation, their
  ratio, the share of days above 0, and the same share over rolling ``window``-day means
  (default 63) with their range.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from ._common import (
    EvaluationRefused,
    by_date,
    check_rows,
    check_series,
    field,
    mean,
    positive_int,
    rank_by_score,
    simple_return,
    stdev,
    tags,
)

DEFAULT_IC_WINDOW = 63


def decile_gap(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The gap by date and averaged, from ``date, instrument, score, forward_return`` records."""
    records = check_rows(rows)
    series = []
    tied_dates = 0
    for day, members in by_date(records).items():
        for row in members:
            field(row, "score")
        size = len(members) // 10
        if size < 1:
            raise EvaluationRefused(
                "too_few_names", f"{len(members)} names on {day}; a tenth needs at least 10"
            )
        bottom, top, tied = rank_by_score(members, size)
        tied_dates += tied
        returns = {row["instrument"]: simple_return(row, "forward_return") for row in members}
        high = mean([returns[row["instrument"]] for row in top])
        low = mean([returns[row["instrument"]] for row in bottom])
        series.append(
            {
                "date": day,
                "gap": high - low,
                "top_mean": high,
                "bottom_mean": low,
                "names": len(members),
                "names_per_tenth": size,
            }
        )
    gaps = [point["gap"] for point in series]
    return {
        **tags(records),
        "mean_gap": mean(gaps),
        "stdev_gap": stdev(gaps),
        "share_of_dates_positive": sum(gap > 0 for gap in gaps) / len(gaps),
        "dates": len(gaps),
        "dates_with_tied_boundary": tied_dates,
        "series": series,
    }


def worst_drawdown(series: Iterable[Any], *, kind: str = "returns") -> dict[str, Any]:
    """The worst peak-to-trough loss of simple ``returns`` or of an ``equity`` curve.

    ``peak`` and ``trough`` are the dates (or positions) of the loss. ``peak`` is ``None`` when it
    is the starting capital, and both are ``None`` when nothing was ever lost."""
    if kind not in ("returns", "equity"):
        raise EvaluationRefused("parameter_invalid", "kind must be returns or equity")
    items = list(series) if isinstance(series, Iterable) else series
    labels, values = check_series(items, kind)
    if kind == "returns":
        if min(values) < -1.0:
            raise EvaluationRefused("value_invalid", "a return loses more than 100%")
        level, curve = 1.0, []
        for value in values:
            level *= 1.0 + value
            curve.append(level)
        high, high_label = 1.0, None
    else:
        if min(values) <= 0:
            raise EvaluationRefused("value_invalid", "equity must be greater than 0")
        curve = values
        high, high_label = values[0], labels[0]
    worst, peak, trough = 0.0, None, None
    for label, level in zip(labels, curve, strict=True):
        if level > high:
            high, high_label = level, label
        loss = 1.0 - level / high
        if loss > worst:
            worst, peak, trough = loss, high_label, label
    return {
        **tags(items),
        "worst_drawdown": worst,
        "peak": peak,
        "trough": trough,
        "kind": kind,
        "observations": len(values),
    }


def ic_stability(series: Iterable[Any], *, window: int = DEFAULT_IC_WINDOW) -> dict[str, Any]:
    """How steady a daily IC series is. With fewer days than ``window`` the rolling part says
    ``series_too_short`` and holds no numbers."""
    positive_int(window, "window")
    items = list(series) if isinstance(series, Iterable) else series
    _, values = check_series(items, "ic")
    if len(values) < 2:
        raise EvaluationRefused("too_few_observations", "IC stability needs at least 2 days")
    if any(abs(value) > 1.0 for value in values):
        raise EvaluationRefused("value_invalid", "an IC lies in [-1, 1]")
    centre, spread = mean(values), stdev(values)
    rolling: dict[str, Any] = {"window": window}
    if len(values) < window:
        rolling["status"] = "series_too_short"
    else:
        means = [mean(values[i : i + window]) for i in range(len(values) - window + 1)]
        rolling |= {
            "status": "available",
            "windows": len(means),
            "lowest_mean": min(means),
            "highest_mean": max(means),
            "latest_mean": means[-1],
            "share_positive": sum(value > 0 for value in means) / len(means),
        }
    return {
        **tags(items),
        "mean_ic": centre,
        "stdev_ic": spread,
        "mean_over_stdev": centre / spread if spread else None,
        "share_positive": sum(value > 0 for value in values) / len(values),
        "days": len(values),
        "rolling": rolling,
    }
