"""The long-only rank-buffer book: enter in the top 50% by predicted rank, keep to the top 70%.

This is a rule, not an optimizer. The book is one continuous record: ``BookState`` carries each
name's weight, the period it entered and how many sessions it has been held, and the next plan
starts from there.

A decision is about a name's place in the book under the rank rule:

* ``entry``: not held, ranked inside the entry fraction;
* ``retain``: held, ranked inside the retain fraction (or frozen, so it cannot be sold);
* ``exit``: held, and no longer retained.

A name that is not held and does not enter has no decision and is not listed. Limits may leave
an exit partly sold or an entry unbought; holdings follow the achieved weights, so such a name
gets the same decision again next period.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum

from ._canon import FrozenDict, book_weights, digest, number, numbers, session, symbols


class Decision(StrEnum):
    ENTRY = "entry"
    RETAIN = "retain"
    EXIT = "exit"


@dataclass(frozen=True)
class RankBufferConfig:
    enter_top_fraction: float = 0.50
    retain_top_fraction: float = 0.70

    def __post_init__(self) -> None:
        for name in ("enter_top_fraction", "retain_top_fraction"):
            object.__setattr__(self, name, number(getattr(self, name), name, above=0.0, high=1.0))
        if self.retain_top_fraction < self.enter_top_fraction:
            raise ValueError("retain_top_fraction must be at least enter_top_fraction")


@dataclass(frozen=True)
class Holding:
    """One held name. ``holding_sessions`` is the sessions since entry: 0 in the entry period."""

    symbol: str
    weight: float
    entry_period: str
    holding_sessions: int


@dataclass(frozen=True)
class BookState:
    """The book after a period's trades. ``fallback_*`` tracks a running envelope wind-down."""

    period: str | None = None
    holdings: tuple[Holding, ...] = ()
    fallback_step: int = 0
    fallback_start_gross: float | None = None

    def __post_init__(self) -> None:
        if self.period is not None:
            session(self.period)
        elif self.holdings:
            raise ValueError("a book with holdings needs its period")
        ordered = tuple(sorted(self.holdings, key=lambda h: h.symbol))
        if len({h.symbol for h in ordered}) != len(ordered):
            raise ValueError("a book holds each name once")
        for held in ordered:
            number(held.weight, f"weight of {held.symbol!r}", above=0.0)
            if session(held.entry_period, "entry_period") > self.period:
                raise ValueError(f"{held.symbol!r} entered after the book's period")
            if type(held.holding_sessions) is not int or held.holding_sessions < 0:
                raise ValueError("holding_sessions must be a whole number, not negative")
        book_weights({h.symbol: h.weight for h in ordered}, "holdings")
        object.__setattr__(self, "holdings", ordered)

    @property
    def weights(self) -> FrozenDict:
        return FrozenDict({h.symbol: h.weight for h in self.holdings})

    @property
    def cash(self) -> float:
        return max(0.0, 1.0 - math.fsum(h.weight for h in self.holdings))

    def share_by_holding_sessions(self) -> dict[int, float]:
        """Share of the invested book held for k sessions (sums to 1; empty for no holdings)."""
        gross = math.fsum(h.weight for h in self.holdings)
        ages = sorted({h.holding_sessions for h in self.holdings})
        return {
            age: math.fsum(h.weight for h in self.holdings if h.holding_sessions == age) / gross
            for age in ages
        }

    def advance(
        self,
        period: str,
        weights: Mapping[str, float],
        *,
        fallback_step: int = 0,
        fallback_start_gross: float | None = None,
    ) -> BookState:
        """The book one session later, holding ``weights``. Names kept age by one session."""
        if self.period is not None and session(period) <= self.period:
            raise ValueError(f"period {period} is not after the book's period {self.period}")
        before = {h.symbol: h for h in self.holdings}
        holdings = tuple(
            replace(before[s], weight=w, holding_sessions=before[s].holding_sessions + 1)
            if s in before
            else Holding(s, w, period, 0)
            for s, w in book_weights(weights, "weights").items()
        )
        return BookState(period, holdings, fallback_step, fallback_start_gross)

    def settle(self, weights: Mapping[str, float]) -> BookState:
        """The same period's book after the guard cut it. It can only shrink."""
        after = book_weights(weights, "weights")
        for name, weight in after.items():
            if weight > self.weights.get(name, 0.0):
                raise ValueError(f"settling may not raise the weight of {name!r}")
        kept = tuple(replace(h, weight=after[h.symbol]) for h in self.holdings if h.symbol in after)
        return replace(self, holdings=kept)

    def state_digest(self) -> str:
        return digest(self)


def rank_names(scores: Mapping[str, float]) -> tuple[str, ...]:
    """Names from best to worst: score descending, then symbol ascending."""
    checked = numbers(scores, "scores")
    return tuple(sorted(checked, key=lambda name: (-checked[name], name)))


def names_in_top(count: int, fraction: float) -> int:
    """How many of ``count`` ranked names have ``rank / count <= fraction`` (rounded down)."""
    return min(count, math.floor(count * fraction + 1e-9))


def decide(
    scores: Mapping[str, float],
    held: Iterable[str],
    config: RankBufferConfig | None = None,
    *,
    barred: Iterable[str] = (),
    frozen: Iterable[str] = (),
) -> FrozenDict:
    """``{symbol: Decision}`` for the names that enter, stay or leave.

    Cutoffs count every scored name, so barring one name never changes another's decision.
    ``barred`` names may not be in the book: held ones exit. ``frozen`` names cannot trade: held
    ones are retained whatever their rank, others do not enter. A held name without a score
    exits unless it is frozen."""
    config = config or RankBufferConfig()
    barred, frozen = symbols(barred, "barred"), symbols(frozen, "frozen")
    held = symbols(held, "held")
    ranked = rank_names(scores)
    enter = frozenset(ranked[: names_in_top(len(ranked), config.enter_top_fraction)])
    retain = frozenset(ranked[: names_in_top(len(ranked), config.retain_top_fraction)])
    decisions: dict[str, Decision] = {}
    for name in sorted(held | enter):
        if name in held:
            stays = name in frozen or (name in retain and name not in barred)
            decisions[name] = Decision.RETAIN if stays else Decision.EXIT
        elif name not in barred and name not in frozen:
            decisions[name] = Decision.ENTRY
    return FrozenDict(decisions)
