"""Plan-supplied limits on the book, enforced so that doing nothing is always allowed.

Every limit value is an input with no default. Long-only, finite weights that sum to at most one
always hold. ``position``, ``gross`` and ``participation`` limits may be marked mandatory; the
rest are soft.

Enforcement first shapes the target to the position, sector and gross limits, putting what it
cuts in cash. It then moves from the current book towards that target as far as the
participation and turnover limits allow. A soft limit therefore never forces a trade the trade
limits forbid: in a conflict the book stays where it is, in the extreme with no trade at all, and
the report calls the limit ``relaxed``. A mandatory position or gross limit is met first, outside
the turnover limit and outside a soft participation limit.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Literal

from tessera_trading.turnover import TurnoverConvention, turnover_between

from ._canon import WEIGHT_TOLERANCE, FrozenDict, book_weights, capped_sum, number, symbols

MANDATORY_CHOICES = frozenset({"position", "gross", "participation"})


@dataclass(frozen=True)
class BookLimits:
    """``max_turnover`` is per period in ``turnover_convention``. ``max_participation`` needs
    ``capital_usd``. ``max_sector_weight`` applies only when a sector mapping is supplied."""

    max_position_weight: float | None = None
    max_gross: float | None = None
    max_sector_weight: float | None = None
    max_turnover: float | None = None
    max_participation: float | None = None
    capital_usd: float | None = None
    turnover_convention: TurnoverConvention = TurnoverConvention.HALF_SUM
    mandatory: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        for name in ("max_position_weight", "max_gross", "max_sector_weight"):
            self._check(name, low=0.0, high=1.0)
        self._check("max_turnover", low=0.0)
        self._check("max_participation", low=0.0)
        self._check("capital_usd", above=0.0)
        convention = TurnoverConvention(self.turnover_convention)
        object.__setattr__(self, "turnover_convention", convention)
        object.__setattr__(self, "mandatory", symbols(self.mandatory, "mandatory"))
        if not self.mandatory <= MANDATORY_CHOICES:
            raise ValueError(f"only {', '.join(sorted(MANDATORY_CHOICES))} can be mandatory")
        values = {
            "position": self.max_position_weight,
            "gross": self.max_gross,
            "participation": self.max_participation,
        }
        if any(values[name] is None for name in self.mandatory):
            raise ValueError("a mandatory limit needs a value")
        if self.max_participation is not None and self.capital_usd is None:
            raise ValueError("max_participation needs capital_usd")

    def _check(self, name: str, **bounds: float) -> None:
        value = getattr(self, name)
        if value is not None:
            object.__setattr__(self, name, number(value, name, **bounds))

    def mandatory_only(self) -> BookLimits:
        """The same limits without the soft ones."""
        keep = self.mandatory
        return replace(
            self,
            max_position_weight=self.max_position_weight if "position" in keep else None,
            max_gross=self.max_gross if "gross" in keep else None,
            max_sector_weight=None,
            max_turnover=None,
            max_participation=self.max_participation if "participation" in keep else None,
        )


@dataclass(frozen=True)
class LimitFinding:
    """One limit that mattered. ``bound``: it cut the target. ``mandatory_trim``: it forced a
    sale. ``relaxed``: a soft limit the final book exceeds. ``unresolved``: a mandatory limit it
    exceeds, because the names in breach could not be traded enough."""

    limit: Literal["position", "sector", "gross", "participation", "turnover"]
    subject: str  # a symbol, a sector, or "book"
    value: float
    allowed: float
    status: Literal["bound", "mandatory_trim", "relaxed", "unresolved"]


@dataclass(frozen=True)
class ConstraintReport:
    findings: tuple[LimitFinding, ...]
    do_nothing_feasible: bool  # the current book already meets every mandatory limit
    traded_fraction: float  # how far the turnover limit let discretionary trades go, 0 to 1
    cash: float
    unclassified: tuple[str, ...]  # names no sector limit covers, when sectors were supplied

    def with_status(self, status: str) -> tuple[LimitFinding, ...]:
        return tuple(finding for finding in self.findings if finding.status == status)


def shape_to_limits(
    weights: Mapping[str, float],
    limits: BookLimits,
    *,
    sectors: Mapping[str, str] | None = None,
    frozen: Iterable[str] = (),
) -> tuple[FrozenDict, tuple[LimitFinding, ...]]:
    """Cut weights to the position, sector and gross limits, in that order. Only cuts, never
    reallocates, and leaves ``frozen`` names alone."""
    out = dict(book_weights(weights, "weights"))
    fixed = symbols(frozen, "frozen")
    findings: list[LimitFinding] = []

    def cut_group(limit: str, subject: str, names: list[str], cap: float) -> None:
        total = math.fsum(out[name] for name in names)
        if total <= cap + WEIGHT_TOLERANCE:
            return
        findings.append(LimitFinding(limit, subject, total, cap, "bound"))  # type: ignore[arg-type]
        free = [name for name in names if name not in fixed]
        movable = math.fsum(out[name] for name in free)
        if movable > 0.0:
            room = max(0.0, cap - (total - movable))
            scaled = {name: out[name] * (room / movable) for name in free}
            out.update(capped_sum(scaled, room) if room > 0.0 else dict.fromkeys(free, 0.0))

    if limits.max_position_weight is not None:
        for name in out:
            cut_group("position", name, [name], limits.max_position_weight)
    if limits.max_sector_weight is not None and sectors is not None:
        for sector in sorted({sectors[name] for name in out if name in sectors}):
            members = [name for name in out if sectors.get(name) == sector]
            cut_group("sector", sector, members, limits.max_sector_weight)
    if limits.max_gross is not None:
        cut_group("gross", "book", list(out), limits.max_gross)
    return book_weights(out, "weights"), tuple(findings)


def limit_breaches(
    weights: Mapping[str, float],
    current: Mapping[str, float],
    limits: BookLimits,
    *,
    sectors: Mapping[str, str] | None = None,
    adv_usd: Mapping[str, float] | None = None,
) -> tuple[LimitFinding, ...]:
    """Every limit that moving from ``current`` to ``weights`` exceeds."""
    # Each limit alone: shaping to all of them stops at the first cut that also cures a later one.
    alone = (
        BookLimits(max_position_weight=limits.max_position_weight),
        BookLimits(max_sector_weight=limits.max_sector_weight),
        BookLimits(max_gross=limits.max_gross),
    )
    found = [f for one in alone for f in shape_to_limits(weights, one, sectors=sectors)[1]]
    if limits.max_participation is not None:
        caps = _trade_caps({*weights, *current}, limits, adv_usd)
        for name in sorted(caps):
            traded = abs(weights.get(name, 0.0) - current.get(name, 0.0))
            if traded > caps[name] + WEIGHT_TOLERANCE:
                found.append(LimitFinding("participation", name, traded, caps[name], "bound"))
    if limits.max_turnover is not None:
        turned = turnover_between(current, weights, limits.turnover_convention)
        if turned > limits.max_turnover + WEIGHT_TOLERANCE:
            found.append(LimitFinding("turnover", "book", turned, limits.max_turnover, "bound"))
    return tuple(
        replace(f, status="unresolved" if f.limit in limits.mandatory else "relaxed") for f in found
    )


def _trade_caps(
    names: Iterable[str], limits: BookLimits, adv_usd: Mapping[str, float] | None
) -> dict[str, float]:
    """The largest weight change participation allows; none for a name without a known ADV."""
    if limits.max_participation is None or limits.capital_usd is None:
        return {}
    volumes = adv_usd or {}
    return {
        name: limits.max_participation
        * number(volumes.get(name, 0.0), f"ADV of {name!r}", low=0.0)
        / limits.capital_usd
        for name in names
    }


def _mandatory_book(
    current: FrozenDict, limits: BookLimits, caps: Mapping[str, float], frozen: frozenset[str]
) -> tuple[dict[str, float], tuple[LimitFinding, ...]]:
    """The current book after only the sales the mandatory limits force."""
    trimmed, cuts = shape_to_limits(current, limits.mandatory_only(), frozen=frozen)
    book = {name: trimmed.get(name, 0.0) for name in current}
    if "participation" in limits.mandatory:
        book = {name: max(weight, current[name] - caps[name]) for name, weight in book.items()}
    return book, tuple(replace(cut, status="mandatory_trim") for cut in cuts)


def enforce_limits(
    target: Mapping[str, float],
    current: Mapping[str, float],
    limits: BookLimits,
    *,
    sectors: Mapping[str, str] | None = None,
    adv_usd: Mapping[str, float] | None = None,
    frozen: Iterable[str] = (),
) -> tuple[FrozenDict, ConstraintReport]:
    """The weights nearest the target that the limits allow, and what bound on the way.
    ``frozen`` names cannot trade and keep their current weight."""
    current = book_weights(current, "current weights")
    fixed = symbols(frozen, "frozen")
    wanted = {s: w for s, w in book_weights(target, "target weights").items() if s not in fixed}
    held_fixed = {s: w for s, w in current.items() if s in fixed}
    room = max(0.0, 1.0 - math.fsum(held_fixed.values()))
    if (total := math.fsum(wanted.values())) > room:
        # Frozen names were not sold to make room, so the rest of the target has to fit.
        wanted = {s: w * (room / total) for s, w in wanted.items()} if room > 0.0 else {}
        wanted = capped_sum(wanted, room)
    shaped, findings = shape_to_limits(wanted | held_fixed, limits, sectors=sectors, frozen=fixed)
    names = sorted({*shaped, *current})
    caps = _trade_caps(names, limits, adv_usd)
    base, forced = _mandatory_book(current, limits, caps, fixed)
    found = list(findings + forced)

    book: dict[str, float] = {}
    for name in names:
        start, now = base.get(name, 0.0), current.get(name, 0.0)
        weight = shaped.get(name, 0.0)
        if name in caps and name not in fixed:
            lowest = min(start, max(0.0, now - caps[name]))
            allowed = min(max(weight, lowest), now + caps[name])
            if abs(allowed - weight) > WEIGHT_TOLERANCE:
                found.append(
                    LimitFinding("participation", name, abs(weight - now), caps[name], "bound")
                )
                weight = allowed
        book[name] = weight

    # Sells held back by participation cannot fund the buys: cut the buys to the cash there is.
    ceiling = max(math.fsum(shaped.values()), math.fsum(base.values()))
    excess = math.fsum(book.values()) - ceiling
    if excess > WEIGHT_TOLERANCE:
        buys = {s: book[s] - base.get(s, 0.0) for s in names if book[s] > base.get(s, 0.0)}
        keep = max(0.0, 1.0 - excess / math.fsum(buys.values()))
        book.update({s: base.get(s, 0.0) + buy * keep for s, buy in buys.items()})

    traded_fraction = 1.0
    if limits.max_turnover is not None:
        convention = limits.turnover_convention
        turned = turnover_between(current, book, convention)
        if turned > limits.max_turnover + WEIGHT_TOLERANCE:
            found.append(LimitFinding("turnover", "book", turned, limits.max_turnover, "bound"))
            left = max(0.0, limits.max_turnover - turnover_between(current, base, convention))
            step = turnover_between(base, book, convention)
            traded_fraction = min(1.0, left / step) if step > 0.0 else 0.0
            book = {
                s: base.get(s, 0.0) + traded_fraction * (book[s] - base.get(s, 0.0)) for s in names
            }

    final = book_weights(capped_sum(book, 1.0, fixed=fixed), "weights")
    found.extend(limit_breaches(final, current, limits, sectors=sectors, adv_usd=adv_usd))
    unclassified: tuple[str, ...] = ()
    if limits.max_sector_weight is not None and sectors is not None:
        unclassified = tuple(name for name in final if name not in sectors)
    report = ConstraintReport(
        findings=tuple(found),
        do_nothing_feasible=do_nothing_feasible(current, limits),
        traded_fraction=traded_fraction,
        cash=max(0.0, 1.0 - math.fsum(final.values())),
        unclassified=unclassified,
    )
    return final, report


def do_nothing_feasible(current: Mapping[str, float], limits: BookLimits) -> bool:
    """Whether making no trade meets every mandatory limit. Soft limits never forbid it."""
    return not limit_breaches(current, current, limits.mandatory_only())
