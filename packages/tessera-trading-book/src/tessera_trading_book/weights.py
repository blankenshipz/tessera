"""Long-only target weights from trailing dollar volume, and drift between plans.

Weights are fractions of NAV. What they do not cover is cash, which earns nothing here.
``TurnoverBasis`` has the two values of a plan's ``scoring.cost.turnover_basis``: whether a
period's legs and turnover are measured from the previous target or from what it drifted to. The
book itself always drifts; the basis never changes what is held.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from typing import Literal, get_args

from ._canon import FrozenDict, book_weights, capped_sum, number, numbers, symbols

TurnoverBasis = Literal["previous_target", "drifted_pre_trade"]
TURNOVER_BASES: tuple[str, ...] = get_args(TurnoverBasis)


def check_turnover_basis(value: str) -> TurnoverBasis:
    if value not in TURNOVER_BASES:
        raise ValueError(f"turnover_basis must be one of {', '.join(TURNOVER_BASES)}")
    return value  # type: ignore[return-value]


def dollar_volume_weights(
    selected: Iterable[str],
    trailing_dollar_volume: Mapping[str, float],
    *,
    budget: float = 1.0,
) -> FrozenDict:
    """``budget`` split over ``selected`` in proportion to trailing dollar volume. An empty
    selection is an all-cash book; a selected name without a positive volume is refused."""
    names = sorted(symbols(selected, "selected"))
    budget = number(budget, "budget", low=0.0, high=1.0)
    volumes = {}
    for name in names:
        if name not in trailing_dollar_volume:
            raise ValueError(f"no trailing dollar volume for {name!r}")
        volumes[name] = number(
            trailing_dollar_volume[name], f"trailing dollar volume of {name!r}", above=0.0
        )
    if not names or budget == 0.0:
        return FrozenDict()
    # Scale by the largest first, so very large volumes cannot overflow the sum.
    largest = max(volumes.values())
    shares = {name: volume / largest for name, volume in volumes.items()}
    total = math.fsum(shares.values())
    raw = {name: budget * (share / total) for name, share in shares.items()}
    return FrozenDict(capped_sum(raw, budget))


def portfolio_return(weights: Mapping[str, float], returns: Mapping[str, float]) -> float:
    """The book's gross return over the period in which its names returned ``returns``."""
    held = book_weights(weights, "weights")
    return math.fsum(weight * _return_of(name, returns) for name, weight in held.items())


def _return_of(name: str, returns: Mapping[str, float]) -> float:
    if name not in returns:
        raise ValueError(f"no realized return for held name {name!r}")
    return number(returns[name], f"realized return of {name!r}", low=-1.0)


def drift_weights(weights: Mapping[str, float], returns: Mapping[str, float]) -> FrozenDict:
    """Weights just before the next trade: ``w(1+r) / (cash + sum w(1+r))``.

    A name that lost everything leaves the book, and a book that lost everything is empty. A
    held name without a return is refused, never assumed flat."""
    held = book_weights(weights, "weights")
    grown = {name: weight * (1.0 + _return_of(name, returns)) for name, weight in held.items()}
    cash = max(0.0, 1.0 - math.fsum(held.values()))
    value = math.fsum((cash, *grown.values()))
    if value <= 0.0:
        return FrozenDict()
    drifted = {name: amount / value for name, amount in grown.items() if amount > 0.0}
    return FrozenDict(capped_sum(drifted, 1.0))


def pre_trade_weights(
    previous_target: Mapping[str, float],
    returns: Mapping[str, float],
    turnover_basis: str,
    *,
    settled: Iterable[str] = (),
) -> FrozenDict:
    """The weights a period's legs and turnover are measured from, on the declared basis.

    The physical book is always the ``drifted_pre_trade`` one.

    Names that were wiped out, and ``settled`` ones (delisted, already paid out in cash), are
    left out on both bases: there is nothing to sell. ``previous_target`` ignores price drift
    altogether, which understates or overstates real trading; it is an accounting choice."""
    check_turnover_basis(turnover_basis)
    drifted = drift_weights(previous_target, returns)
    source = drifted if turnover_basis == "drifted_pre_trade" else previous_target
    gone = symbols(settled, "settled")
    kept = {name: source[name] for name in drifted if name not in gone}
    return numbers(kept, "pre-trade weights", low=0.0)
