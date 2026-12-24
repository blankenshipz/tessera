"""Final returns of the security master, renamed to the price entities the panel uses.

The master (``tessera-trading-securitymaster``) knows a security as ``sm_...``; the panel's
labels (``tessera-trading-panel``) know it by the entity its bars sit under
(``historicaldata.net:lc:...``). A final return that cannot be used is listed with its reason,
never dropped silently: the panel then excludes that name's last label, and the run refuses
when too many labels are excluded.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from tessera_trading_panel.labels import FinalReturn
from tessera_trading_securitymaster.returns import final_return

from .errors import EXCLUDED_LABEL_SHARE_EXCEEDED, INVALID_STRATEGY_SPEC, StrategyError

NEEDS_REVIEW = "needs_review"
UNKNOWN_PRICE_ENTITY = "unknown_price_entity"  # none, or not one the panel has
# Pieces of one split vendor file are different securities under one entity. The panel cannot
# tell them apart, so a final return of one would be applied to the other.
SHARED_PRICE_ENTITY = "shared_price_entity"
INVALID_FINAL_RETURN = "invalid_final_return"  # no finite value of at least -1
MISSING_LAST_TRADE_DATE = "missing_last_trade_date"

_NOT_ENDED = frozenset({"listed", "continuing"})
_USABLE = frozenset({"final", "assumed"})


@dataclass(frozen=True)
class FinalReturnExclusion:
    """An ended security without a usable final return. ``detail`` is the master's basis, or
    the price entity at fault; ``entity`` is None when the security has none."""

    security_id: str
    entity: str | None
    reason: str
    detail: str


@dataclass(frozen=True)
class MasterFinalReturns:
    """``returns`` (for ``build_labels``) by entity, and ``exclusions`` by security id."""

    returns: tuple[FinalReturn, ...]
    exclusions: tuple[FinalReturnExclusion, ...]

    @property
    def excluded_count(self) -> int:
        return len(self.exclusions)

    @property
    def exclusion_counts(self) -> dict[str, int]:
        return dict(sorted(Counter(item.reason for item in self.exclusions).items()))


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value)


def check_excluded_label_share(
    excluded_count: int, total_label_count: int, max_excluded_label_share: float
) -> None:
    """Refuse ``excluded_label_share_exceeded`` when the share is above the maximum. A share
    equal to it is accepted. Any exclusion out of zero labels is above it."""
    if not _number(max_excluded_label_share) or not 0 <= max_excluded_label_share <= 1:
        raise StrategyError(
            INVALID_STRATEGY_SPEC, "max_excluded_label_share must be a number from 0 to 1"
        )
    for name, count in (("excluded", excluded_count), ("total label", total_label_count)):
        if type(count) is not int or count < 0:
            raise ValueError(f"the {name} count must be a whole number, 0 or more")
    if excluded_count == 0:
        return
    if total_label_count == 0 or excluded_count / total_label_count > max_excluded_label_share:
        raise StrategyError(
            EXCLUDED_LABEL_SHARE_EXCEEDED,
            f"{excluded_count} of {total_label_count} labels are excluded, "
            f"above the maximum share {max_excluded_label_share:g}",
        )


def _price_entity(security: Any) -> str | None:
    """The entity of the security's last lifecycle, the one its final return belongs to, in its
    newest form (``Lifecycle.price_entities`` lists that first)."""
    if not security.lifecycles:
        return None
    return next(iter(security.lifecycles[-1].price_entities), None) or None


def _owners(securities: Mapping[str, Any]) -> dict[str, set[str]]:
    """Price entity -> every security, listed ones included, with bars under it."""
    owners: dict[str, set[str]] = {}
    for sid, security in securities.items():
        for lifecycle in security.lifecycles:
            for entity in lifecycle.price_entities[:1]:
                owners.setdefault(entity, set()).add(sid)
    return owners


def final_returns_from_master(
    master: Any,
    policy: Any,
    entities: Iterable[str],
    *,
    prices: Any = None,
    guard: Any = None,
    max_excluded_label_share: float | None = None,
    total_label_count: int | None = None,
) -> MasterFinalReturns:
    """The final return of every ended security in ``master``, under the panel's entity names.

    ``entities`` are the price entities the panel has. ``prices`` and ``guard`` go to the
    master's ``final_return`` unchanged. Listed securities and exchange moves have no final
    return and are neither returned nor counted.

    Give ``max_excluded_label_share`` and ``total_label_count`` together to have the share
    checked here. When the label count is not known yet, leave both out and call
    :func:`check_excluded_label_share` later: without them nothing is refused.
    """
    if (max_excluded_label_share is None) != (total_label_count is None):
        raise ValueError("max_excluded_label_share and total_label_count go together")
    known = frozenset(entities)
    owners = _owners(master.securities)
    # Left out when absent, so the master's own "no prices" default applies.
    lookup = {} if prices is None else {"prices": prices}
    returns: list[FinalReturn] = []
    exclusions: list[FinalReturnExclusion] = []
    for sid, security in sorted(master.securities.items()):
        answer = final_return(master, sid, policy=policy, guard=guard, **lookup)
        status, value, basis = answer["status"], answer["final_return"], str(answer["basis"])
        if status in _NOT_ENDED:
            continue
        entity = _price_entity(security)
        last = answer.get("last_trade_date")
        if status not in _USABLE:
            reason, detail = NEEDS_REVIEW, basis
        elif entity is None or entity not in known:
            reason, detail = UNKNOWN_PRICE_ENTITY, entity or "no price entity"
        elif len(owners[entity]) > 1:
            reason, detail = SHARED_PRICE_ENTITY, entity
        elif not _number(value) or value < -1:
            reason, detail = INVALID_FINAL_RETURN, basis
        elif not last:
            reason, detail = MISSING_LAST_TRADE_DATE, basis
        else:
            returns.append(FinalReturn(entity, last, float(value), basis))
            continue
        exclusions.append(FinalReturnExclusion(sid, entity, reason, detail))
    result = MasterFinalReturns(
        tuple(sorted(returns, key=lambda item: item.entity)), tuple(exclusions)
    )
    if max_excluded_label_share is not None and total_label_count is not None:
        check_excluded_label_share(
            result.excluded_count, total_label_count, max_excluded_label_share
        )
    return result


def delisted_final_price(last_tape_price: float, final_return_value: float) -> float:
    """What a holder was paid, on the scale of the tape, for the book's ``ReplayPeriod.delisted``.

    ``last_tape_price`` must be the last *adjusted* price the replay saw for the name. 0 is a
    total loss."""
    if not _number(last_tape_price) or last_tape_price <= 0:
        raise ValueError("the last tape price must be a finite number above 0")
    if not _number(final_return_value) or final_return_value < -1:
        raise ValueError("a final return must be a finite number of at least -1")
    return last_tape_price * (1.0 + final_return_value)
