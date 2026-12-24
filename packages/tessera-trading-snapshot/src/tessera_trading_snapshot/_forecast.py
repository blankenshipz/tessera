"""Runs a forecast callable, twice, and measures how two forecasts differ."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ._common import SnapshotRefused, check_mapping, finite

SCALAR = "forecast"  # the component name of a single-number forecast
Inputs = Sequence[Mapping[str, Any]]


def _components(output: Any) -> dict[str, float]:
    if isinstance(output, Mapping):
        if not all(isinstance(name, str) for name in output):
            raise SnapshotRefused("forecast_invalid", "forecast names must be text")
        found = {name: output[name] for name in sorted(output)}
    elif isinstance(output, list | tuple):
        found = {str(index): value for index, value in enumerate(output)}
    else:
        found = {SCALAR: output}
    if not found:
        raise SnapshotRefused("forecast_invalid", "the forecast is empty")
    return {name: finite(v, f"forecast {name}", "forecast_invalid") for name, v in found.items()}


def run_twice(forecast: Callable[..., Any], inputs: Inputs, *weights: Any) -> dict[str, float]:
    """The forecast by component: a number, a list or a mapping of numbers.

    It is run twice, each time on fresh copies of the inputs. Two different answers are refused:
    a difference between states would then be partly noise."""
    first, second = (
        _components(forecast([dict(item) for item in inputs], *weights)) for _ in range(2)
    )
    if first != second:
        raise SnapshotRefused(
            "forecast_not_repeatable", "two passes on the same inputs gave different forecasts"
        )
    return first


def difference(later: Mapping[str, float], earlier: Mapping[str, float]) -> dict[str, float]:
    if later.keys() != earlier.keys():
        raise SnapshotRefused(
            "forecast_shape_changed", "the forecasts to compare do not have the same components"
        )
    return {
        name: finite(later[name] - earlier[name], f"change of {name}", "forecast_invalid")
        for name in later
    }


def size(change: Mapping[str, float]) -> dict[str, float]:
    moves = [abs(value) for value in change.values()]
    return {
        "max_abs": max(moves),
        "mean_abs": math.fsum(value / len(moves) for value in moves),
    }


def linear_forecast(inputs: Inputs, weights: Mapping[str, Any]) -> float:
    """``intercept`` plus, per entity, its coefficient times its value at its latest event time.

    The one forecast a JSON file can describe, used by the command line. An entity without a
    coefficient is refused; a coefficient without an input adds nothing."""
    if not isinstance(weights, Mapping) or weights.keys() != {"intercept", "coefficients"}:
        raise SnapshotRefused("weights_invalid", "weights need an intercept and coefficients")
    coefficients = check_mapping(weights["coefficients"], "coefficients")
    latest = {item["entity"]: item["value"] for item in inputs}  # ordered by event time
    if missing := sorted(latest.keys() - coefficients.keys()):
        raise SnapshotRefused("weights_invalid", f"no coefficient for {missing[0]!r}")
    terms = [
        finite(finite(coefficients[name], f"coefficient of {name}") * latest[name], "a term")
        for name in sorted(latest)
    ]
    try:
        return math.fsum([finite(weights["intercept"], "intercept"), *terms])
    except OverflowError:
        raise SnapshotRefused("forecast_invalid", "the forecast is out of range") from None
