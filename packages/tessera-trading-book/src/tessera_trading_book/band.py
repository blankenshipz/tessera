"""The no-trade band: 10 bps of NAV by default, to suppress dust trades only.

A change of at most the band in a name that stays in the book is not traded; the name keeps its
current weight. Entries and exits are decisions, not dust, and always trade in full, so the
band can never keep a name the book left or block one it entered.

Leaving dust untraded moves cash. Suppressed buys leave a cash residual. Suppressed sells could
leave real buys unfunded; then just enough of them are traded after all, largest first, that the
book never holds more than the larger of its target and its current gross. Limits are enforced
after the band and override it.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass

from tessera_trading.turnover import BPS

from ._canon import WEIGHT_TOLERANCE, FrozenDict, book_weights, capped_sum, number

DEFAULT_BAND_WEIGHT = 10.0 / BPS


@dataclass(frozen=True)
class BandResult:
    weights: FrozenDict
    suppressed: tuple[str, ...]  # names left at their current weight
    funding_sells: tuple[str, ...]  # dust sells traded, wholly or partly, to fund buys
    cash_residual: float  # target gross left uninvested because dust was not traded


def apply_band(
    target: Mapping[str, float],
    current: Mapping[str, float],
    band_weight: float = DEFAULT_BAND_WEIGHT,
) -> BandResult:
    target = book_weights(target, "target weights")
    current = book_weights(current, "current weights")
    band = number(band_weight, "band_weight", low=0.0, high=1.0)
    weights = dict(target)
    dust = []
    for name in target:
        if name in current and target[name] != current[name]:
            # The tolerance keeps a change of exactly the band inside it despite float error.
            if abs(target[name] - current[name]) <= band + WEIGHT_TOLERANCE * (band > 0):
                weights[name] = current[name]
                dust.append(name)
    wanted = math.fsum(target.values())
    cap = max(wanted, math.fsum(current.values()))
    funding = []
    sells = sorted(
        (name for name in dust if current[name] > target[name]),
        key=lambda name: (target[name] - current[name], name),
    )
    for name in sells:
        excess = math.fsum(weights.values()) - cap
        if excess <= WEIGHT_TOLERANCE:
            break
        weights[name] = max(target[name], current[name] - excess)
        funding.append(name)
    weights = capped_sum(weights, cap)
    return BandResult(
        weights=FrozenDict(weights),
        suppressed=tuple(name for name in dust if name not in funding),
        funding_sells=tuple(sorted(funding)),
        cash_residual=max(0.0, wanted - math.fsum(weights.values())),
    )
