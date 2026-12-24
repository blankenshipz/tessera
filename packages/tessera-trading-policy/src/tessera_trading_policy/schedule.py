"""Execution intent: each trade split over the day, with a participation cap.

A schedule is a statement of how the trades would be worked. Nothing here sends one anywhere: the
package has no broker client and no network code. TWAP splits a trade evenly, VWAP by the spec's
volume profile. A slice is at most ``schedule_max_participation`` of the volume expected in it; what
does not fit is reported as ``unscheduled_weight``, never moved to another slice.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ._canon import PolicyError, finite
from .spec import PolicySpec

SCHEDULE_INVALID = "schedule_invalid"
INTENT_ONLY = "intent_only"


@dataclass(frozen=True)
class TradeSchedule:
    symbol: str
    side: str
    weight: float
    slices: tuple[float, ...]  # weight in each slice
    unscheduled_weight: float
    max_participation: float | None  # of the busiest slice; None without capital


@dataclass(frozen=True)
class ExecutionSchedule:
    style: str
    slice_count: int
    participation_cap: float
    cap_status: str  # "applied", or "not_checked" when the limits give no capital
    trades: tuple[TradeSchedule, ...]
    kind: str = INTENT_ONLY


def build_schedule(
    orders: Iterable[Any],
    spec: PolicySpec,
    *,
    capital_usd: float | None,
    adv_usd: Mapping[str, float],
) -> ExecutionSchedule:
    """``orders`` have ``symbol``, ``side`` and a positive ``weight``, as the book's ``Order``."""
    count, cap = spec.schedule_slices, spec.schedule_max_participation
    even = (1.0 / count,) * count
    volume = spec.volume_profile or even
    trades = []
    for order in sorted(orders, key=lambda o: o.symbol):
        weight = finite(order.weight, f"the trade in {order.symbol!r}", SCHEDULE_INVALID, above=0.0)
        if order.side not in ("buy", "sell"):
            raise PolicyError(SCHEDULE_INVALID, "side must be buy or sell")
        slices = [weight * share for share in volume]
        busiest = None
        if capital_usd is not None:
            adv = finite(
                adv_usd.get(order.symbol, 0.0), f"ADV of {order.symbol!r}", SCHEDULE_INVALID, low=0
            )
            room = [cap * adv * share / capital_usd for share in volume]
            slices = [min(s, r) for s, r in zip(slices, room, strict=True)]
            busiest = 0.0
            if adv > 0.0:
                busiest = max(
                    s * capital_usd / (adv * v) for s, v in zip(slices, volume, strict=True)
                )
        left = weight - math.fsum(slices)
        trades.append(
            TradeSchedule(
                order.symbol,
                order.side,
                weight,
                tuple(slices),
                left if left > 1e-12 else 0.0,
                busiest,
            )
        )
    status = "not_checked" if capital_usd is None else "applied"
    return ExecutionSchedule(spec.schedule_style, count, cap, status, tuple(trades))
