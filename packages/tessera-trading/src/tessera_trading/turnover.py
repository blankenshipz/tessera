"""One-way and round-trip turnover costs, made explicit (pure; no scoring behaviour).

Scoring charges ``turnover * bps_per_turn / 10000`` and takes both numbers as given. What one
"turn" means is a convention, and a trading cost is usually quoted on another basis:

* ``TurnoverConvention.HALF_SUM``: ``0.5 * sum|w_t - w_(t-1)|``, one-way turnover. A full switch
  from one name to another is 1.0. The framework's convention.
* ``TurnoverConvention.SUM_ABS``: ``sum|w_t - w_(t-1)|``, traded notional (two-way). The same
  switch is 2.0: one unit sold and one bought.
* ``CostBasis.PER_SIDE``: basis points of each unit of traded notional, one buy or one sell.
* ``CostBasis.ROUND_TRIP``: basis points of a buy and the matching sell together, twice a side.

One unit of half-sum turnover is two sides, so a cost of 10 bps per side is 20 bps per half-sum
turn; locking ``bps_per_turn = 10`` would halve the cost. ``check_cost_declaration`` refuses that.

This module reads no plan and changes none: a plan's ``portfolio.turnover_definition`` is free
text, which cannot be checked reliably, so the author names the convention in the call.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from enum import StrEnum

# Relative tolerance when a declared cost is compared with the one its quote implies.
COST_TOLERANCE = 1e-9
BPS = 10_000.0


class TurnoverConvention(StrEnum):
    HALF_SUM = "half_sum"
    SUM_ABS = "sum_abs"


class CostBasis(StrEnum):
    PER_SIDE = "per_side"
    ROUND_TRIP = "round_trip"


class TurnoverCostMismatch(ValueError):
    """The locked ``bps_per_turn`` is not what the quoted cost implies."""


# Traded sides in one unit of turnover, and in one unit of the quoted cost's basis.
_SIDES_PER_TURN = {TurnoverConvention.HALF_SUM: 2.0, TurnoverConvention.SUM_ABS: 1.0}
_SIDES_PER_QUOTE = {CostBasis.PER_SIDE: 1.0, CostBasis.ROUND_TRIP: 2.0}


def _amount(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be finite and not negative")
    return float(value)


def turnover_between(
    previous: Mapping[str, float] | None,
    current: Mapping[str, float],
    convention: TurnoverConvention | str,
) -> float:
    """Turnover from one weight vector to the next. A name absent from a book weighs zero;
    ``previous=None`` is an empty book, so the first period pays for building the position."""
    convention = TurnoverConvention(convention)
    before = {} if previous is None else previous
    for name, weight in (*before.items(), *current.items()):
        if isinstance(weight, bool) or not isinstance(weight, (int, float)):
            raise ValueError(f"the weight of {name!r} must be a number")
        if not math.isfinite(weight):
            raise ValueError(f"the weight of {name!r} must be finite")
    traded = math.fsum(
        abs(current.get(name, 0.0) - before.get(name, 0.0))
        for name in sorted(set(before) | set(current))
    )
    return traded / _SIDES_PER_TURN[convention]


def convert_turnover(
    turnover: float, source: TurnoverConvention | str, target: TurnoverConvention | str
) -> float:
    """The same trades' turnover under another convention."""
    traded = _amount(turnover, "turnover") * _SIDES_PER_TURN[TurnoverConvention(source)]
    return traded / _SIDES_PER_TURN[TurnoverConvention(target)]


def convert_cost(quoted_bps: float, source: CostBasis | str, target: CostBasis | str) -> float:
    """The same cost quoted on another basis."""
    per_side = _amount(quoted_bps, "quoted_bps") / _SIDES_PER_QUOTE[CostBasis(source)]
    return per_side * _SIDES_PER_QUOTE[CostBasis(target)]


def required_bps_per_turn(
    quoted_bps: float, basis: CostBasis | str, convention: TurnoverConvention | str
) -> float:
    """The ``bps_per_turn`` that charges the quoted cost on turnover of this convention."""
    return (
        convert_cost(quoted_bps, basis, CostBasis.PER_SIDE)
        * _SIDES_PER_TURN[TurnoverConvention(convention)]
    )


def check_cost_declaration(
    *,
    convention: TurnoverConvention | str,
    basis: CostBasis | str,
    quoted_bps: float,
    bps_per_turn: float,
) -> float:
    """Return ``bps_per_turn`` if it charges the quoted cost, else raise
    ``TurnoverCostMismatch`` naming the value required and how far off the declared one is."""
    convention, basis = TurnoverConvention(convention), CostBasis(basis)
    declared = _amount(bps_per_turn, "bps_per_turn")
    required = required_bps_per_turn(quoted_bps, basis, convention)
    if math.isclose(declared, required, rel_tol=COST_TOLERANCE, abs_tol=0.0):
        return declared
    charged = "" if required == 0 else f"; it would charge {declared / required:g}x the quoted cost"
    raise TurnoverCostMismatch(
        f"turnover_cost_mismatch: {float(quoted_bps):g} bps {basis.value} with {convention.value} "
        f"turnover requires bps_per_turn {required:g}, not {declared:g}{charged}"
    )


def turnover_cost(turnover: float, bps_per_turn: float) -> float:
    """The return charged for a period: the scorer's own ``turnover * bps_per_turn / 10000``."""
    return _amount(turnover, "turnover") * (_amount(bps_per_turn, "bps_per_turn") / BPS)
