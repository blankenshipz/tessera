"""The fixed order in which every result is shown.

1. ``value_weighted_top500_net_10bps``: weights by point-in-time market cap, the 500 largest
   names, net of 10 bps.
2. ``equal_weighted``: the same names, legs and cost with equal weights, so the only thing that
   changes is the weighting.
3. ``without_least_liquid_third``: view 1 again after dropping the least liquid third (by
   ``dollar_volume``, rounded down) of view 1's own names. Dropping it from the whole market
   instead would mostly remove names already outside the top 500.

**Input.** One record per date and instrument: ``date`` (the decision day), ``instrument``,
``score`` (higher is better), ``forward_return`` (a simple return over one rebalance period, so
consecutive returns must not overlap), ``market_cap`` and ``dollar_volume``, both as known at the
decision. A missing value is refused, never dropped: a name without a return is often a failed
company. ``return_date`` (the session the return was earned in) is optional, but the factor
controls need it. With ``known_at`` and ``decision_time`` on a row, a row known after its
decision is refused; ``point_in_time_checked`` says whether every row allowed that check.

**Ties.** Equal values at a cut fall in instrument order, which is arbitrary, so the dates where
that happened are counted: ``dates_with_tied_boundary`` (score, per view),
``dates_with_tied_cap_boundary`` (the 500-name cut) and ``dates_with_tied_liquidity_boundary``
(the least liquid third).

**Portfolio.** On each date, long the top ``quantile`` of names by score and short the bottom
``quantile`` (``floor(names x quantile)`` names each). Each leg's weights sum to 1, so the book is
dollar neutral with gross exposure 2 per unit of capital.

**Cost.** 10 bps of every unit traded. Traded is the sum of absolute differences between the new
weights and the old ones after they drifted with their returns; the first date pays for building
the book, and the final book is not liquidated. ``net = gross - traded x 0.001``.

**Other costs.** Each view also has ``cost_sensitivity``: its net return at 5, 10 and 20 bps, its
break-even cost, and the same with each trade's cost scaled by the name's ``dollar_volume`` against
the median of the view's names that day (see ``costs``). A name sold after it left the
view counts at its last ``dollar_volume`` there. The numbers above it stay at 10 bps.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from fractions import Fraction
from statistics import median
from typing import Any

from ._common import (
    EvaluationRefused,
    by_date,
    check_day,
    check_rows,
    field,
    fraction,
    mean,
    parse_time,
    rank_by_score,
    simple_return,
    stdev,
    tags,
)
from .costs import CostSettings, cost_sensitivity, liquidity_scaled_sensitivity

FIRST_VIEW = "value_weighted_top500_net_10bps"
EQUAL_WEIGHTED = "equal_weighted"
WITHOUT_ILLIQUID = "without_least_liquid_third"
REPORT_ORDER = (FIRST_VIEW, EQUAL_WEIGHTED, WITHOUT_ILLIQUID)

TOP_NAMES = 500
COST_BPS = 10.0
DEFAULT_QUANTILE = 0.1

Row = Mapping[str, Any]


def check_report_order(views: Any) -> None:
    """Refuse a list of views that is not exactly ``REPORT_ORDER``."""
    if isinstance(views, str | bytes | Mapping) or not isinstance(views, Sequence):
        raise EvaluationRefused("report_view_missing", "a report carries its list of views")
    found = [item.get("view") if isinstance(item, Mapping) else None for item in views]
    missing = [name for name in REPORT_ORDER if name not in found]
    if missing:
        raise EvaluationRefused("report_view_missing", f"not reported: {', '.join(missing)}")
    if tuple(found) != REPORT_ORDER:
        raise EvaluationRefused(
            "report_order_violated", f"views must be exactly, in order: {', '.join(REPORT_ORDER)}"
        )


def evaluation_views(
    rows: Iterable[Row],
    *,
    quantile: float = DEFAULT_QUANTILE,
    costs: CostSettings | None = None,
) -> dict[str, Any]:
    """All three views of one scored panel, in ``REPORT_ORDER``. ``costs`` changes only what
    ``cost_sensitivity`` reports; the views themselves are always net of 10 bps."""
    costs = CostSettings() if costs is None else costs
    share = fraction(quantile, "quantile", Fraction(1, 2))
    records = check_rows(rows)
    days = by_date(records)
    for row in records:
        if field(row, "market_cap") <= 0:
            raise EvaluationRefused("value_invalid", "market_cap must be greater than 0")
        if field(row, "dollar_volume") < 0:
            raise EvaluationRefused("value_invalid", "dollar_volume must not be negative")
        field(row, "score")
        simple_return(row, "forward_return")
    earned = _return_dates(days)
    checked = _check_point_in_time(records)
    top: dict[str, list[Row]] = {}
    liquid: dict[str, list[Row]] = {}
    cap_ties = liquidity_ties = 0
    for day, members in days.items():
        top[day], tied = _largest(members)
        cap_ties += tied
        liquid[day], tied = _drop_least_liquid_third(top[day])
        liquidity_ties += tied
    views = [
        _view(FIRST_VIEW, top, share, _cap_weights, earned, costs),
        _view(EQUAL_WEIGHTED, top, share, _equal_weights, earned, costs),
        _view(WITHOUT_ILLIQUID, liquid, share, _cap_weights, earned, costs),
    ]
    check_report_order(views)
    return {
        **tags(records),
        "report_order": list(REPORT_ORDER),
        "views": views,
        "construction": {
            "portfolio": "long top quantile, short bottom quantile by score; each leg sums to 1",
            "quantile": float(share),
            "top_names": TOP_NAMES,
            "cost_bps": COST_BPS,
            "cost_basis": "one-way, per unit traded against drifted weights",
            "liquidity_field": "dollar_volume",
        },
        "point_in_time_checked": checked,
        "dates_below_top_names": sum(len(members) < TOP_NAMES for members in days.values()),
        "dates_with_tied_cap_boundary": cap_ties,
        "dates_with_tied_liquidity_boundary": liquidity_ties,
    }


def _return_dates(days: Mapping[str, Sequence[Row]]) -> dict[str, str] | None:
    given = [row.get("return_date") for members in days.values() for row in members]
    if all(value is None for value in given):
        return None
    out: dict[str, str] = {}
    previous = ""
    for day, members in days.items():
        found = {check_day(row.get("return_date"), "return_date") for row in members}
        if len(found) != 1:
            raise EvaluationRefused("return_date_invalid", f"{day} has several return dates")
        out[day] = found.pop()
        if out[day] < day or out[day] <= previous:
            raise EvaluationRefused(
                "return_date_invalid", "return dates must increase and not precede the decision"
            )
        previous = out[day]
    return out


def _check_point_in_time(rows: Sequence[Row]) -> bool:
    checked = True
    for row in rows:
        if row.get("known_at") is None or row.get("decision_time") is None:
            checked = False
        elif parse_time(row["known_at"], "known_at") > parse_time(
            row["decision_time"], "decision_time"
        ):
            raise EvaluationRefused(
                "not_point_in_time",
                f"{row['instrument']} on {row['date']} was known after its decision time",
            )
    return checked


def _tied_at(ranked: Sequence[Row], cut: int, key: str) -> bool:
    """Whether the last row before ``cut`` and the first one after it have the same ``key``."""
    return 0 < cut < len(ranked) and ranked[cut - 1][key] == ranked[cut][key]


def _largest(members: Sequence[Row]) -> tuple[list[Row], bool]:
    """The largest names, and whether a tie in market cap decided the last place."""
    ranked = sorted(members, key=lambda row: (-row["market_cap"], row["instrument"]))
    return ranked[:TOP_NAMES], _tied_at(ranked, TOP_NAMES, "market_cap")


def _drop_least_liquid_third(members: Sequence[Row]) -> tuple[list[Row], bool]:
    """The names left, and whether a tie in dollar volume decided the last one dropped."""
    ranked = sorted(members, key=lambda row: (row["dollar_volume"], row["instrument"]))
    dropped = len(ranked) // 3
    if dropped < 1:
        raise EvaluationRefused("too_few_names", "dropping a third needs at least 3 names a date")
    return ranked[dropped:], _tied_at(ranked, dropped, "dollar_volume")


def _cap_weights(leg: Sequence[Row]) -> dict[str, float]:
    total = math.fsum(row["market_cap"] for row in leg)
    return {row["instrument"]: row["market_cap"] / total for row in leg}


def _equal_weights(leg: Sequence[Row]) -> dict[str, float]:
    return {row["instrument"]: 1.0 / len(leg) for row in leg}


def _view(
    name: str,
    days: Mapping[str, Sequence[Row]],
    share: Fraction,
    weigh: Callable[[Sequence[Row]], dict[str, float]],
    earned: Mapping[str, str] | None,
    costs: CostSettings,
) -> dict[str, Any]:
    series: list[dict[str, Any]] = []
    held: dict[str, float] = {}
    volumes: dict[str, float] = {}  # each name's latest in this view
    trades: list[list[tuple[float, float]]] = []
    typical: list[float] = []
    tied_dates = 0
    for day, members in days.items():
        size = int(len(members) * share)
        if size < 1:
            raise EvaluationRefused(
                "too_few_names", f"{name}: {len(members)} names on {day} leave an empty leg"
            )
        bottom, top, tied = rank_by_score(members, size)
        tied_dates += tied
        weights = weigh(top)
        weights.update({key: -value for key, value in weigh(bottom).items()})
        returns = {row["instrument"]: float(row["forward_return"]) for row in members}
        gross = math.fsum(weight * returns[key] for key, weight in weights.items())
        volumes.update((row["instrument"], float(row["dollar_volume"])) for row in members)
        changes = [
            (abs(weights.get(key, 0.0) - held.get(key, 0.0)), volumes[key])
            for key in sorted({*weights, *held})
        ]
        traded = math.fsum(change for change, _ in changes)
        trades.append(changes)
        typical.append(median(float(row["dollar_volume"]) for row in members))
        net = gross - traded * COST_BPS / 10_000
        if net <= -1.0:
            raise EvaluationRefused("portfolio_wiped_out", f"{name} loses all capital on {day}")
        held = {key: w * (1 + returns[key]) / (1 + gross) for key, w in weights.items()}
        point = {
            "date": day,
            "gross_return": gross,
            "net_return": net,
            "traded": traded,
            "names": len(members),
            "names_per_leg": size,
        }
        if earned is not None:
            point["return_date"] = earned[day]
        series.append(point)
    nets = [point["net_return"] for point in series]
    grosses = [point["gross_return"] for point in series]
    grid = {"bps_grid": costs.bps_grid, "periods_per_year": costs.periods_per_year}
    return {
        "view": name,
        "position": REPORT_ORDER.index(name) + 1,
        "weighting": "equal" if name == EQUAL_WEIGHTED else "market_cap",
        "cost_bps": COST_BPS,
        "dates": len(series),
        "mean_gross_return": mean(grosses),
        "mean_net_return": mean(nets),
        "stdev_net_return": stdev(nets),
        "cumulative_net_return": math.prod(1 + value for value in nets) - 1,
        "mean_traded": mean([point["traded"] for point in series]),
        "dates_with_tied_boundary": tied_dates,
        "cost_sensitivity": {
            **cost_sensitivity(grosses, [point["traded"] for point in series], **grid),
            "liquidity_scaled": liquidity_scaled_sensitivity(
                grosses, trades, references=typical, model=costs.liquidity, **grid
            ),
        },
        "series": series,
    }
