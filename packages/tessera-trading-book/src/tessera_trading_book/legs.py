"""A period's buys and sells, and the turnover they make, in ``tessera_trading.turnover`` terms.

``buys = sum(max(dw, 0))``, ``sells = sum(max(-dw, 0))`` and turnover is ``k * (buys + sells)``
with k = 0.5 for ``half_sum`` and 1 for ``sum_abs``. All three come from the same trades, so a
scorer's check of declared turnover against the leg series holds by construction.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from tessera_trading.turnover import TurnoverConvention, convert_turnover

from ._canon import FrozenDict, numbers

CROSS_CHECK_TOLERANCE = 1e-9
# Names a replay summary uses for its own series; a leg under one would overwrite it.
RESERVED_SERIES = frozenset(
    {"turnover", "gross_return", "net_return", "max_participation", "buys_cost", "sells_cost"}
)


@dataclass(frozen=True)
class LegNames:
    """The evidence series names a plan declares in ``scoring.cost.legs``."""

    buys: str = "legs_buys"
    sells: str = "legs_sells"

    def __post_init__(self) -> None:
        if any(not isinstance(name, str) or not name for name in (self.buys, self.sells)):
            raise ValueError("leg series names must be non-empty strings")
        if self.buys == self.sells:
            raise ValueError("the buys and sells legs must be two different series")
        if taken := sorted(RESERVED_SERIES & {self.buys, self.sells}):
            raise ValueError(f"{taken[0]!r} is a reserved series name")


@dataclass(frozen=True)
class Legs:
    buys: float
    sells: float
    turnover: float
    convention: TurnoverConvention


def weight_changes(
    previous: Mapping[str, float] | None, current: Mapping[str, float]
) -> FrozenDict:
    """``current - previous`` for each name that changed. ``None`` is an empty book."""
    before = numbers(previous or {}, "previous weights")
    after = numbers(current, "current weights")
    changes = {s: after.get(s, 0.0) - before.get(s, 0.0) for s in sorted({*before, *after})}
    return FrozenDict({s: change for s, change in changes.items() if change != 0.0})


def period_legs(
    previous: Mapping[str, float] | None,
    current: Mapping[str, float],
    convention: TurnoverConvention | str,
) -> Legs:
    convention = TurnoverConvention(convention)
    changes = weight_changes(previous, current).values()
    buys = math.fsum(change for change in changes if change > 0)
    sells = math.fsum(-change for change in changes if change < 0)
    turnover = convert_turnover(buys + sells, TurnoverConvention.SUM_ABS, convention)
    return Legs(buys, sells, turnover, convention)


def legs_agree(
    turnover: float, buys: float, sells: float, convention: TurnoverConvention | str
) -> bool:
    """``|turnover - k * (buys + sells)| <= 1e-9 * max(1, buys + sells)``."""
    traded = buys + sells
    implied = convert_turnover(traded, TurnoverConvention.SUM_ABS, convention)
    return abs(turnover - implied) <= CROSS_CHECK_TOLERANCE * max(1.0, traded)


def bucket_legs(
    previous: Mapping[str, float] | None,
    current: Mapping[str, float],
    bucket_of: Mapping[str, str],
    bucket_ids: Iterable[str],
    names: LegNames | None = None,
) -> FrozenDict:
    """``{"<leg>__<bucket>": value}`` for every declared bucket, traded in or not. A traded name
    outside the declared buckets is refused, so the buckets always add up to the totals."""
    names = names or LegNames()
    ids = tuple(bucket_ids)
    if len(set(ids)) != len(ids) or any(not isinstance(b, str) or not b for b in ids):
        raise ValueError("bucket ids must be distinct non-empty strings")
    parts: dict[str, list[float]] = {
        f"{leg}__{bucket}": [] for bucket in ids for leg in (names.buys, names.sells)
    }
    for symbol, change in weight_changes(previous, current).items():
        bucket = bucket_of.get(symbol)
        if bucket not in ids:
            raise ValueError(f"traded name {symbol!r} is in no declared bucket")
        parts[f"{names.buys if change > 0 else names.sells}__{bucket}"].append(abs(change))
    return FrozenDict({name: math.fsum(values) for name, values in parts.items()})


def leg_values(legs: Legs, names: LegNames | None = None) -> FrozenDict:
    names = names or LegNames()
    return FrozenDict({names.buys: legs.buys, names.sells: legs.sells})


def leg_series(
    periods: Sequence[Mapping[str, float]],
) -> dict[str, list[float]]:
    """One list per series name from each period's values. Every period must have every series."""
    if not periods:
        return {}
    expected = set(periods[0])
    if any(set(values) != expected for values in periods):
        raise ValueError("every period must report the same leg series")
    return {name: [values[name] for values in periods] for name in sorted(expected)}
