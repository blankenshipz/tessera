"""Per-name no-trade bands that widen with uncertainty.

The rules are the book's (:func:`tessera_trading_book.apply_band`) with one width a name: a change
inside the band is not traded, entries and exits always are, and suppressed sells are traded after
all when real buys would otherwise be unfunded. With equal widths the book's function is used.
"""

from __future__ import annotations

import math
from collections.abc import Mapping

from tessera_trading_book import BandResult, apply_band

from ._canon import FrozenDict
from .spec import PolicySpec

_SLACK = 1e-12


def band_widths(
    names: Mapping[str, float] | tuple[str, ...], uncertainty: Mapping[str, float], spec: PolicySpec
) -> FrozenDict:
    """``band_weight + band_per_uncertainty * uncertainty``, at most ``max_band_weight``."""
    return FrozenDict(
        {
            name: min(
                spec.max_band_weight,
                spec.band_weight + spec.band_per_uncertainty * uncertainty.get(name, 0.0),
            )
            for name in sorted(names)
        }
    )


def apply_name_bands(
    target: Mapping[str, float], current: Mapping[str, float], widths: Mapping[str, float]
) -> BandResult:
    """``target`` and ``current`` are long-only weights; every name in both needs a width."""
    staying = sorted(set(target) & set(current))
    if len({widths[name] for name in staying}) <= 1:
        width = widths[staying[0]] if staying else 0.0
        return apply_band(target, current, width)
    weights = {name: target[name] for name in sorted(target)}
    dust = [
        name
        for name in staying
        if target[name] != current[name]
        and abs(target[name] - current[name]) <= widths[name] + _SLACK * (widths[name] > 0.0)
    ]
    weights.update({name: current[name] for name in dust})
    wanted = math.fsum(target.values())
    cap = max(wanted, math.fsum(current.values()))
    funding = []
    sells = (name for name in dust if current[name] > target[name])
    for name in sorted(sells, key=lambda s: (target[s] - current[s], s)):
        excess = math.fsum(weights.values()) - cap
        if excess <= _SLACK:
            break
        weights[name] = max(target[name], current[name] - excess)
        funding.append(name)
    return BandResult(
        weights=FrozenDict(trim_excess(weights, cap, current)),
        suppressed=tuple(name for name in dust if name not in funding),
        funding_sells=tuple(sorted(funding)),
        cash_residual=max(0.0, wanted - math.fsum(weights.values())),
    )


def trim_excess(
    weights: Mapping[str, float], cap: float, current: Mapping[str, float]
) -> dict[str, float]:
    """Take rounding or solver slack above ``cap`` out of the largest buys, then the largest
    weights, so that a tiny excess never becomes a trade in a name nobody chose to trade."""
    out = dict(weights)
    while (excess := math.fsum(out.values()) - cap) > 0.0:
        bought = [s for s, w in out.items() if w > current.get(s, 0.0)]
        pool = bought or [s for s, w in out.items() if w > 0.0]
        if not pool:
            break
        name = min(pool, key=lambda s: (-(out[s] - (current.get(s, 0.0) if bought else 0.0)), s))
        floor = current.get(name, 0.0) if bought else 0.0
        out[name] = max(floor, min(out[name] - excess, math.nextafter(out[name], 0.0)))
    return out
