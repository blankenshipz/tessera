"""The strategy's scores as rows for the evaluation package's views, weighted by dollar volume.

``tessera-trading-evaluation`` (optional) ranks and weights by a ``market_cap`` column, and there
is no point-in-time market cap here. That column is filled with trailing dollar volume, the
weight basis of the universe and the book. This is a stated proxy: every result carries
``weight_basis`` and a title that names dollar volume.

**What the proxy changes.** The evaluation package's first view keeps its fixed id,
``value_weighted_top500_net_10bps``, because that package refuses a report under any other; show
each view's ``title``, not its id. Its third view drops the least liquid third by the same number
the first weights by, so it drops the smallest weights and is not an independent liquidity check.

**Names without a usable proxy.** A name with no trailing volume, or none above 0, cannot be
weighted. It is left out, as in the panel's universe, and listed in ``proxy_exclusions``. That is
known at the decision. A missing forward return is not, so it is refused and never dropped.
"""

from __future__ import annotations

import importlib
import math
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from types import ModuleType
from typing import Any

from .book_step import SessionForecast
from .errors import OPTIONAL_PACKAGE_ABSENT, StrategyError
from .returns_writer import WEIGHT_BASIS

INVALID_EVALUATION_INPUTS = "invalid_evaluation_inputs"
EVALUATION_RETURN_MISSING = "evaluation_return_missing"
EVALUATION_SESSION_EMPTY = "evaluation_session_empty"

# Why a name was left out.
NO_TRAILING_VOLUME = "no_trailing_dollar_volume"
NON_POSITIVE_VOLUME = "non_positive_dollar_volume"

EVALUATION_PACKAGE = "tessera_trading_evaluation"
REPORT_TITLE = "Dollar-volume-weighted top 500"
WEIGHT_BASIS_NOTE = (
    "Weights and the top-500 cut use trailing dollar volume, passed in the evaluation package's "
    "market_cap column as a stand-in. No market capitalization was used."
)
VIEW_TITLES = {
    "value_weighted_top500_net_10bps": f"{REPORT_TITLE}, net of 10 bps",
    "equal_weighted": "Equal-weighted, same names (top 500 by dollar volume), net of 10 bps",
    "without_least_liquid_third": f"{REPORT_TITLE} without the least liquid third, net of 10 bps",
}


@dataclass(frozen=True)
class ProxyExclusion:
    session: str
    entity: str
    reason: str


@dataclass(frozen=True)
class EvaluationRows:
    """``rows`` in the evaluation package's input shape, and the scored names left out of them."""

    rows: tuple[dict[str, Any], ...]
    exclusions: tuple[ProxyExclusion, ...]


def _invalid(detail: str) -> StrategyError:
    return StrategyError(INVALID_EVALUATION_INPUTS, detail)


def _load_evaluation() -> ModuleType:
    try:
        return importlib.import_module(EVALUATION_PACKAGE)
    except ModuleNotFoundError as error:
        if error.name != EVALUATION_PACKAGE:
            raise  # installed but broken, which is not the same as absent
        raise StrategyError(
            OPTIONAL_PACKAGE_ABSENT,
            "the evaluation views need the optional package tessera-trading-evaluation",
        ) from None


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise _invalid(f"{name} is not a finite number")
    return float(value)


def evaluation_rows(
    forecasts: Iterable[SessionForecast],
    forward_returns: Mapping[str, Mapping[str, float]],
    dollar_volume: Mapping[str, Mapping[str, float]],
    *,
    return_dates: Mapping[str, str] | None = None,
    evidence_class: str | None = None,
    synthetic: bool = False,
) -> EvaluationRows:
    """One row per scored name and decision session.

    Every mapping is keyed by the forecast's own session. ``dollar_volume`` is
    ``price_tape.trailing_volume(...).dollar_volume``. ``forward_returns`` are simple returns over
    one rebalance period, session -> entity. ``return_dates`` maps a session to the one its return
    was earned in; the evaluation package's factor controls need it."""
    rows: list[dict[str, Any]] = []
    exclusions: list[ProxyExclusion] = []
    seen: set[str] = set()
    for forecast in sorted(forecasts, key=lambda item: item.session):
        session = forecast.session
        if session in seen:
            raise _invalid(f"{session} has two forecasts")
        seen.add(session)
        if session not in dollar_volume:
            raise _invalid(f"no trailing dollar volume was computed for {session}")
        if return_dates is not None and session not in return_dates:
            raise _invalid(f"{session} has no return date")
        levels, returns = dollar_volume[session], forward_returns.get(session, {})
        kept = len(rows)
        for entity, score in sorted(forecast.scores.items()):
            where = f"{entity} on {session}"
            level = levels.get(entity)
            if level is None:
                exclusions.append(ProxyExclusion(session, entity, NO_TRAILING_VOLUME))
                continue
            level = _number(level, f"the trailing dollar volume of {where}")
            if level <= 0:
                exclusions.append(ProxyExclusion(session, entity, NON_POSITIVE_VOLUME))
                continue
            if returns.get(entity) is None:
                raise StrategyError(EVALUATION_RETURN_MISSING, f"{where} has no forward return")
            row = {
                "date": session,
                "instrument": entity,
                "score": _number(score, f"the score of {where}"),
                "forward_return": _number(returns[entity], f"the forward return of {where}"),
                "market_cap": level,  # the stand-in; see WEIGHT_BASIS_NOTE
                "dollar_volume": level,
                "weight_basis": WEIGHT_BASIS,
            }
            if return_dates is not None:
                row["return_date"] = return_dates[session]
            if evidence_class is not None:
                row["evidence_class"] = evidence_class
            if synthetic:
                row["synthetic"] = True
            rows.append(row)
        if len(rows) == kept:
            raise StrategyError(
                EVALUATION_SESSION_EMPTY,
                f"no scored name on {session} has a trailing dollar volume above 0",
            )
    if not rows:
        raise _invalid("there are no forecasts to evaluate")
    return EvaluationRows(tuple(rows), tuple(exclusions))


def dollar_volume_views(
    table: EvaluationRows, *, quantile: float | None = None, costs: Any = None
) -> dict[str, Any]:
    """The evaluation package's ``evaluation_views`` of ``table``, labelled with the real weights.

    The result is still a valid ``views`` section for that package's ``build_record`` and
    ``strategy_from_view``. ``quantile`` and ``costs`` (its ``CostSettings``, for each view's
    ``cost_sensitivity``) default to that package's own. Its refusals are raised as this package's,
    with their own codes."""
    evaluation = _load_evaluation()
    options = {} if quantile is None else {"quantile": quantile}
    if costs is not None:
        options["costs"] = costs
    try:
        section = evaluation.evaluation_views(table.rows, **options)
    except evaluation.EvaluationRefused as error:
        raise StrategyError(error.code, error.detail) from error
    views = [
        {
            **view,
            "title": VIEW_TITLES[view["view"]],
            # The evaluation package names its column here, which would claim a market cap.
            "weighting": WEIGHT_BASIS if view["weighting"] == "market_cap" else view["weighting"],
        }
        for view in section["views"]
    ]
    return {
        **section,
        "title": REPORT_TITLE,
        "weight_basis": WEIGHT_BASIS,
        "weight_basis_note": WEIGHT_BASIS_NOTE,
        "views": views,
        "proxy_exclusions": [asdict(item) for item in table.exclusions],
    }
