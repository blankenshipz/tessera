"""Graded control of the book by regime overlap: how far today's market resembles the past.

The overlap is a share from 0 to 1 that the caller measures, for example an effective-sample share.
At or above a normal level nothing changes. Below it the no-trade band widens and target gross
falls, in a straight line, until the full adjustment applies at the floor and everywhere under it.

The control fails closed. When an overlap is required and is missing, not a finite number or
outside 0 to 1, the full floor adjustment applies. With ``required=False`` nothing is cut in that
case, and the result says ``overlap_unavailable_not_required``. It never starts a fallback such as
``hold`` or ``wind_down``.

This is not the check of held names against target names: that is ``check_name_overlap``.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from ._canon import WEIGHT_TOLERANCE, FrozenDict, book_weights, number, symbols
from .band import apply_band
from .guard import _cut_gross


@dataclass(frozen=True)
class OverlapTier:
    """The adjustment at one overlap ``level``: the band is multiplied by ``band_factor`` and
    target gross falls by the share ``gross_reduction``."""

    level: float
    band_factor: float
    gross_reduction: float

    def __post_init__(self) -> None:
        for name, bounds in (
            ("level", {"low": 0.0, "high": 1.0}),
            ("band_factor", {"low": 1.0}),
            ("gross_reduction", {"low": 0.0, "high": 1.0}),
        ):
            object.__setattr__(self, name, number(getattr(self, name), name, **bounds))


@dataclass(frozen=True)
class OverlapGuardConfig:
    """No threshold or factor has a default. ``band_factor`` and ``gross_reduction`` are the full
    adjustment, at ``floor`` and below. Optional ``tiers`` are points between ``floor`` and
    ``normal_level`` that the adjustment passes through, straight from one to the next; it may
    not shrink as overlap falls."""

    floor: float
    normal_level: float
    band_factor: float
    gross_reduction: float
    required: bool = True
    tiers: tuple[OverlapTier, ...] = ()

    def __post_init__(self) -> None:
        full = OverlapTier(self.floor, self.band_factor, self.gross_reduction)
        normal = OverlapTier(self.normal_level, 1.0, 0.0)
        object.__setattr__(self, "floor", full.level)
        object.__setattr__(self, "normal_level", normal.level)
        object.__setattr__(self, "band_factor", full.band_factor)
        object.__setattr__(self, "gross_reduction", full.gross_reduction)
        if not isinstance(self.required, bool):
            raise ValueError("required must be true or false")
        if full.level >= normal.level:
            raise ValueError("floor must be below normal_level")
        tiers = tuple(self.tiers)
        if any(not isinstance(tier, OverlapTier) for tier in tiers):
            raise ValueError("tiers must be OverlapTier values")
        tiers = tuple(sorted(tiers, key=lambda tier: tier.level))
        object.__setattr__(self, "tiers", tiers)
        points = self.points()
        for lower, upper in zip(points, points[1:], strict=False):
            if lower.level >= upper.level:
                raise ValueError("tier levels must differ and lie between floor and normal_level")
            if (
                lower.band_factor < upper.band_factor
                or lower.gross_reduction < upper.gross_reduction
            ):
                raise ValueError("the adjustment may not shrink as overlap falls")

    def points(self) -> tuple[OverlapTier, ...]:
        """The floor, the tiers and the normal level, lowest first."""
        return (
            OverlapTier(self.floor, self.band_factor, self.gross_reduction),
            *self.tiers,
            OverlapTier(self.normal_level, 1.0, 0.0),
        )


@dataclass(frozen=True)
class OverlapAdjustment:
    """What one overlap value does to the book.

    ``reasons`` starts with what was found (``overlap_at_or_above_normal``,
    ``overlap_between_levels``, ``overlap_at_or_below_floor``, ``overlap_missing`` or
    ``overlap_invalid``). For an unavailable overlap ``floor_adjustment_applied`` or
    ``overlap_unavailable_not_required`` follows. ``band_widened`` and ``gross_reduced`` say that
    the multiplier differs from 1, not that a trade changed: a band of 0 stays 0.
    :class:`OverlapBook` says what happened to a book.

    ``reduction_share`` is how much of the configured ``gross_reduction`` applies, from 0 to 1.
    It is 0 whenever gross is not reduced.

    ``lower_level`` and ``upper_level`` are the configured levels the adjustment came from: both
    when graded, only the upper (the floor) for the full adjustment, only the lower (the normal
    level) for no change, and neither when an unavailable overlap was not required."""

    overlap: float | None  # None when missing or invalid
    status: Literal["normal", "graded", "below_floor", "unavailable"]
    band_multiplier: float
    gross_multiplier: float
    reasons: tuple[str, ...]
    lower_level: float | None = None
    upper_level: float | None = None
    reduction_share: float = 1.0

    def __post_init__(self) -> None:
        number(self.band_multiplier, "band_multiplier", low=1.0)
        number(self.gross_multiplier, "gross_multiplier", low=0.0, high=1.0)
        number(self.reduction_share, "reduction_share", low=0.0, high=1.0)
        if self.gross_multiplier == 1.0:
            object.__setattr__(self, "reduction_share", 0.0)


def assess_overlap(overlap: Any, config: OverlapGuardConfig) -> OverlapAdjustment:
    """Grade one overlap value. An unusable value never raises; it is reported and handled as
    ``config.required`` says."""

    def result(status, band_factor, reduction, reasons, lower=None, upper=None):
        if band_factor > 1.0:
            reasons += ("band_widened",)
        if reduction > 0.0:
            reasons += ("gross_reduced",)
        share = reduction / config.gross_reduction if reduction > 0.0 else 0.0
        return OverlapAdjustment(
            value, status, band_factor, 1.0 - reduction, reasons, lower, upper, share
        )

    full = (config.band_factor, config.gross_reduction)
    value = None
    try:
        value = None if overlap is None else number(overlap, "overlap", low=0.0, high=1.0)
    except ValueError:
        pass
    if value is None:
        found = "overlap_missing" if overlap is None else "overlap_invalid"
        if not config.required:
            reasons = (found, "overlap_unavailable_not_required")
            return result("unavailable", 1.0, 0.0, reasons)
        reasons = (found, "floor_adjustment_applied")
        return result("unavailable", *full, reasons, upper=config.floor)
    if value >= config.normal_level:
        reasons = ("overlap_at_or_above_normal",)
        return result("normal", 1.0, 0.0, reasons, lower=config.normal_level)
    if value <= config.floor:
        return result("below_floor", *full, ("overlap_at_or_below_floor",), upper=config.floor)
    points = config.points()
    lower, upper = next(
        (low, high)
        for low, high in zip(points, points[1:], strict=False)
        if low.level <= value < high.level
    )
    depth = (upper.level - value) / (upper.level - lower.level)  # 0 at the upper level, 1 at lower

    def between(high: float, low: float) -> float:
        return min(low, high + depth * (low - high))

    return result(
        "graded",
        between(upper.band_factor, lower.band_factor),
        between(upper.gross_reduction, lower.gross_reduction),
        ("overlap_between_levels",),
        lower.level,
        upper.level,
    )


def widen_band(band_weight: float, adjustment: OverlapAdjustment) -> float:
    """The no-trade band after the adjustment, at most 1. A band of zero stays off."""
    band = number(band_weight, "band_weight", low=0.0, high=1.0)
    return min(1.0, band * adjustment.band_multiplier)


def scale_targets(weights: Mapping[str, float], adjustment: OverlapAdjustment) -> FrozenDict:
    """Every target weight times the gross multiplier. The cut goes to cash."""
    scaled = {
        s: w * adjustment.gross_multiplier
        for s, w in book_weights(weights, "target weights").items()
    }
    return book_weights(scaled, "scaled weights")


@dataclass(frozen=True)
class OverlapBook:
    """The book after an overlap adjustment, and what the adjustment did to it."""

    weights: FrozenDict
    scaled_target: FrozenDict  # the target weights times the gross multiplier
    effective_band: float  # the band after widening
    gross_limit: float  # the most gross the adjustment allows
    suppressed_buys: tuple[str, ...]  # names whose buy the band held back
    forced_cuts: FrozenDict  # name -> weight sold that the widened band alone would have kept
    untradable: tuple[str, ...]  # held names that cannot trade, left at their current weight
    shortfall: float  # gross above ``gross_limit`` because of the untradable names


def apply_overlap_adjustment(
    target: Mapping[str, float],
    current: Mapping[str, float],
    band_weight: float,
    adjustment: OverlapAdjustment,
    *,
    untradable: Iterable[str] = (),
) -> OverlapBook:
    """The book after the scaled targets and the widened band, with the gross cut really made.

    The start is the book the ordinary band leaves. With no adjustment that is the result.
    Otherwise, for each name in the target:

    * A buy up to the scaled target is held back when it is within the widened band.
    * A name above its scaled target is cut to it, however small the cut. A cut spread over many
      names would otherwise stay inside the band in each one and never be traded.
    * What the ordinary band had left above the unscaled target (drift) is not removed at once. The
      share ``adjustment.reduction_share`` of it is: none at the normal level and, when
      ``gross_reduction`` is above 0, all at the floor.
    * Gross still over ``gross_limit`` comes out of the names above their scaled target, in
      proportion to how far above they are. Only if that is not enough are all names cut in
      proportion to their weight, which only ``untradable`` names can cause.

    ``gross_limit`` is the gross of the scaled targets plus the drift not yet removed, net over the
    book. At the floor, when ``gross_reduction`` is above 0, it is the gross of the scaled targets;
    when it is 0 the drift is kept. As overlap falls, the limit and the
    gross of the book never rise, and no name weighs more than the ordinary band would leave.
    Just below the normal level the book is just below the ordinary one. The one step left is the
    band's own: a buy is traded in full or not at all.

    Without ``untradable`` names no name is sold below its scaled target. Calling this again on its
    own result may then remove more drift, but no more than that. With them, a repeat call may also
    share out the remaining room differently.

    The wider band thus holds back buys, never a sale the ordinary band would make. That is all it
    does when ``gross_reduction`` is 0.

    ``untradable`` names, such as halted or unpriced ones, keep their current weight, whatever the
    target says, and are not opened. The other names are cut to make room for them, in the
    order above; gross that is still over the limit is the ``shortfall``. Enforce limits and run
    the guard on the result, as after any band."""
    target = book_weights(target, "target weights")
    current = book_weights(current, "current weights")
    blocked = symbols(untradable, "untradable")
    fixed = {s: w for s, w in current.items() if s in blocked}
    scaled = scale_targets(target, adjustment)
    band = widen_band(band_weight, adjustment)
    slack = band + WEIGHT_TOLERANCE * (band > 0)  # as in the band itself
    wanted = math.fsum(target.values())

    def with_fixed(weights: Mapping[str, float], cap: float) -> FrozenDict:
        """The weights with the untradable names put back, the others cut to fit the cap."""
        free = {s: w for s, w in weights.items() if s not in blocked}
        return _cut_gross({**free, **fixed}, cap, blocked)

    # Untradable names can take the room of others; the band's own promise on gross still holds.
    most = max(wanted, math.fsum(current.values()))
    ordinary = with_fixed(apply_band(target, current, band_weight).weights, most)
    widened = with_fixed(apply_band(scaled, current, band).weights, most)

    drift_kept = 1.0 - adjustment.reduction_share
    drift = max(0.0, math.fsum(ordinary.values()) - wanted)
    limit = math.fsum(scaled.values()) + drift_kept * drift
    if adjustment.band_multiplier == 1.0 and adjustment.gross_multiplier == 1.0:
        book = ordinary
    else:
        moved = {}
        for name, weight in target.items():
            goal, now = scaled.get(name, 0.0), current.get(name, 0.0)
            if 0.0 < now <= goal and goal - now <= slack:
                goal = now
            elif now > goal:
                goal += drift_kept * max(0.0, ordinary.get(name, 0.0) - weight)
            moved[name] = min(goal, ordinary.get(name, 0.0))
        # Sell what is above the scaled targets first; the cut in proportion takes only the rest.
        above = {
            s: w - scaled.get(s, 0.0)
            for s, w in moved.items()
            if s not in blocked and w > scaled.get(s, 0.0)
        }
        held = math.fsum(w for s, w in moved.items() if s not in blocked)
        excess = held + math.fsum(fixed.values()) - limit
        if above and excess > WEIGHT_TOLERANCE:
            share = min(1.0, excess / math.fsum(above.values()))
            for name, extra in above.items():
                moved[name] -= share * extra
        book = with_fixed(moved, limit)
    book = book_weights(book, "adjusted weights")
    over = math.fsum(book.values()) - limit
    return OverlapBook(
        weights=book,
        scaled_target=scaled,
        effective_band=band,
        gross_limit=limit,
        suppressed_buys=tuple(
            s
            for s, goal in scaled.items()
            if s not in blocked and s in current and 0.0 < goal - current[s] <= slack
        ),
        forced_cuts=FrozenDict(
            {
                s: w - book.get(s, 0.0)
                for s, w in widened.items()
                if s not in blocked and w - book.get(s, 0.0) > WEIGHT_TOLERANCE
            }
        ),
        untradable=tuple(sorted(fixed)),
        shortfall=over if over > WEIGHT_TOLERANCE else 0.0,
    )
