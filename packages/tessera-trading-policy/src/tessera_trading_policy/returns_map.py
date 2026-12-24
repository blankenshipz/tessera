"""Expected returns and uncertainty per planning period, from direct forecasts.

Three sources, named by the spec:

* ``quantile_median``: the 50% quantile, which is already a return;
* ``pinned_rank``: the centred rank, from -1 to 1, times a scale fixed in the spec;
* ``calibrated_rank``: the centred rank times a slope fitted on outcomes known at the cutoff. The
  slope is shrunk towards 0, and a negative one becomes 0: the engine never bets against a rank.

Planning period 1 takes the 1-session forecast. Later periods share what the 5-session forecast
adds, ``(five - one) / 4`` each. Without 5-session rows of the kind the source reads (quantiles for
``quantile_median``, rank scores for the others) nothing is known about them and their expected
return is 0. Both horizons are read as given; no output is fed back into a model.

Uncertainty is the standard deviation a normal distribution would need for the forecast's 10% to
90% range, per session.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass

from ._canon import CannotPlan, FrozenDict, PolicyError
from .inputs import DecisionInputs
from .spec import PolicySpec

RETURNS_UNAVAILABLE = "return_source_unavailable"
UNCERTAINTY_MISSING = "uncertainty_missing"
_RANGE_IN_SIGMAS = 2.0 * 1.2815515655446004  # 10% to 90% of a normal distribution


@dataclass(frozen=True)
class ReturnMap:
    """Per name, one value a planning period. ``uncertainty`` is empty without quantiles."""

    expected: FrozenDict
    uncertainty: FrozenDict
    slopes: FrozenDict  # horizon -> slope used, for the rank sources

    @property
    def is_zero(self) -> bool:
        """Whether the forecast says nothing about any name."""
        return not any(value for path in self.expected.values() for value in path)


def centred_ranks(scores: Mapping[str, float]) -> dict[str, float]:
    """Ranks scaled to [-1, 1], highest score 1. Tied names share their mean rank, so equal scores
    all give 0."""
    if len(scores) < 2:
        return dict.fromkeys(scores, 0.0)
    ordered = sorted(scores, key=lambda name: (scores[name], name))
    out: dict[str, float] = {}
    start = 0
    while start < len(ordered):
        end = start
        while end + 1 < len(ordered) and scores[ordered[end + 1]] == scores[ordered[start]]:
            end += 1
        for name in ordered[start : end + 1]:
            out[name] = (start + end) / (len(ordered) - 1) - 1.0
        start = end + 1
    return out


def fitted_slope(inputs: DecisionInputs, horizon: int, spec: PolicySpec) -> float:
    """The shrunk slope of cross-sectionally demeaned returns on centred ranks."""
    dates: dict[str, list] = {}
    for outcome in inputs.outcomes:
        if outcome.horizon == horizon:
            dates.setdefault(outcome.as_of, []).append(outcome)
    if len(dates) < spec.calibration_min_dates:
        raise CannotPlan("calibration_insufficient")
    products, squares = [], []
    for day in dates.values():
        ranks = centred_ranks({o.instrument: o.score for o in day})
        mean = math.fsum(o.realized_return for o in day) / len(day)
        products += [ranks[o.instrument] * (o.realized_return - mean) for o in day]
        squares += [ranks[o.instrument] ** 2 for o in day]
    total = math.fsum(squares)
    if total == 0.0:
        return 0.0
    shrink = len(dates) / (len(dates) + spec.calibration_half_weight_dates)
    return max(0.0, math.fsum(products) / total * shrink)


def _horizon_returns(
    inputs: DecisionInputs, horizon: int, spec: PolicySpec
) -> tuple[dict[str, float], float | None]:
    if spec.return_source == "quantile_median":
        found = {name: q[1] for name, q in inputs.quantiles(horizon).items()}
        slope = None
    else:
        found = centred_ranks(inputs.scores(horizon))
        if spec.return_source == "calibrated_rank":
            slope = fitted_slope(inputs, horizon, spec) if found else 0.0
        else:
            slope = spec.rank_scale_1d if horizon == 1 else spec.rank_scale_5d
            if slope is None:
                raise PolicyError(RETURNS_UNAVAILABLE, "a 5-session rank needs rank_scale_5d")
        found = {name: rank * slope + 0.0 for name, rank in found.items()}
    if not found:
        raise PolicyError(
            RETURNS_UNAVAILABLE, f"{spec.return_source} has no {horizon}-session rows to read"
        )
    return found, slope


def map_returns(inputs: DecisionInputs, spec: PolicySpec) -> ReturnMap:
    later = spec.planning_periods - 1
    one, slope = _horizon_returns(inputs, 1, spec)
    slopes = {} if slope is None else {"1": slope}
    rest = dict.fromkeys(one, 0.0)
    reads = inputs.quantiles if spec.return_source == "quantile_median" else inputs.scores
    if reads(5):
        five, slope = _horizon_returns(inputs, 5, spec)
        rest = {name: (five[name] - one[name]) / 4.0 for name in one}
        if slope is not None:
            slopes["5"] = slope

    near, far = inputs.quantiles(1), inputs.quantiles(5)
    if not near and (spec.uncertainty_aversion > 0.0 or spec.band_per_uncertainty > 0.0):
        raise PolicyError(
            UNCERTAINTY_MISSING,
            "the forecast has no quantiles; set uncertainty_aversion and band_per_uncertainty to 0 "
            "to plan without them",
        )
    uncertainty = {}
    for name in sorted(near):
        first = (near[name][2] - near[name][0]) / _RANGE_IN_SIGMAS
        after = first
        if far:
            after = (far[name][2] - far[name][0]) / _RANGE_IN_SIGMAS / math.sqrt(5.0)
        uncertainty[name] = (first, *(after,) * later)
    return ReturnMap(
        FrozenDict({name: (one[name], *(rest[name],) * later) for name in sorted(one)}),
        FrozenDict(uncertainty),
        FrozenDict(slopes),
    )
