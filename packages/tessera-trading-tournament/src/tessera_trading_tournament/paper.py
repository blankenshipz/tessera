"""Paper execution of an approved plan at the next open, with the plan's own cost model.

The simulation is arithmetic: nothing is sent anywhere. A plan is any mapping or object with
``plan_id``, ``decision_date``, ``target_weights`` (name to share of net asset value) and
``cost_model`` (with ``bps_per_side``). Only long, unlevered plans are simulated, because the
cost of borrowing stock or cash is not modelled.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from tessera_trading_tournament.orders import OrderLog, OrderRecord, refuse_broker_source
from tessera_trading_tournament.records import (
    TournamentRefused,
    check_day,
    check_number,
    check_text,
    labelled,
)

SOURCE = "paper_simulated"


@runtime_checkable
class ApprovedPlan(Protocol):
    plan_id: str
    decision_date: str
    target_weights: Mapping[str, float]
    cost_model: Any


@dataclass(frozen=True)
class OpenPrice:
    """One name's opening price in the session after the plan's decision."""

    price: float
    session: str
    source: str

    def __post_init__(self) -> None:
        check_number(self.price, "price", positive=True)
        check_day(self.session, "session")
        check_text(self.source, "source")
        refuse_broker_source(self)


def read_field(record: Any, name: str) -> Any:
    found = record.get(name) if isinstance(record, Mapping) else getattr(record, name, None)
    if found is None:
        raise TournamentRefused("plan_invalid", f"the plan has no {name}")
    return found


def _holdings(positions: Mapping[str, float]) -> dict[str, float]:
    held = {check_text(n, "name"): check_number(q, f"position {n}") for n, q in positions.items()}
    if any(quantity < 0 for quantity in held.values()):
        raise TournamentRefused("short_not_modelled", "short positions are not simulated")
    return {name: quantity for name, quantity in held.items() if quantity}


def _weights(plan: Any) -> dict[str, float]:
    raw = read_field(plan, "target_weights")
    if not isinstance(raw, Mapping):
        raise TournamentRefused("plan_invalid", "target_weights maps names to weights")
    weights = {check_text(n, "name"): check_number(w, f"weight {n}") for n, w in raw.items()}
    if any(w < 0 for w in weights.values()) or math.fsum(weights.values()) > 1 + 1e-9:
        raise TournamentRefused(
            "short_or_levered_not_modelled", "weights must be at least 0 and sum to at most 1"
        )
    return weights


def reconcile(
    planned_weights: Mapping[str, float],
    positions: Mapping[str, float],
    prices: Mapping[str, float],
    cash: float,
    *,
    tolerance: float,
) -> dict[str, Any]:
    """Planned against simulated weights, name by name, for one period."""
    limit = check_number(tolerance, "tolerance")
    if limit < 0:
        raise TournamentRefused("invalid_number", "tolerance cannot be negative")
    names = sorted({*planned_weights, *positions})
    missing = [name for name in names if positions.get(name) and name not in prices]
    if missing:
        raise TournamentRefused("price_missing", f"no price for {missing}")
    values = {
        name: check_number(positions.get(name, 0.0), name)
        * (check_number(prices[name], name, positive=True) if positions.get(name) else 0.0)
        for name in names
    }
    nav = check_number(cash, "cash") + math.fsum(values.values())
    if nav <= 0:
        raise TournamentRefused("nav_not_positive", "net asset value must be greater than 0")
    rows = []
    for name in names:
        planned, simulated = planned_weights.get(name, 0.0), values[name] / nav
        rows.append(
            {
                "name": name,
                "planned_weight": planned,
                "simulated_weight": simulated,
                "difference": simulated - planned,
                "within_tolerance": abs(simulated - planned) <= limit,
            }
        )
    return labelled(
        {
            "reconciled": all(row["within_tolerance"] for row in rows),
            "tolerance": limit,
            "nav": nav,
            "names": rows,
        }
    )


def _target_nav(nav: float, rate: float, weights: Mapping[str, float], held: Mapping) -> float:
    """The value left after costs, when costs depend on the trades that value implies.

    ``rate`` is below 1, so the repeated substitution converges."""
    after = nav
    for _ in range(200):
        traded = math.fsum(abs(w * after - held.get(name, 0.0)) for name, w in weights.items())
        updated = nav - rate * traded
        if abs(updated - after) <= 1e-12 * nav:
            return updated
        after = updated
    raise TournamentRefused("cost_model_invalid", "costs this large cannot be solved for")


def execute_plan(
    plan: Any,
    *,
    positions: Mapping[str, float],
    cash: float,
    opens: Mapping[str, OpenPrice],
    decision_prices: Mapping[str, float],
    tolerance: float = 1e-6,
    whole_shares: bool = False,
    session: str | None = None,
) -> dict[str, Any]:
    """Simulate one period: trade from ``positions`` to the plan's weights at the next open.

    Every held or planned name needs an opening price from one session after the decision, and
    every traded name a decision price. With ``whole_shares`` targets round down, and the
    reconciliation shows what that leaves. ``session`` states the session of the opens; without
    it a period with nothing held and nothing planned has none, and is refused."""
    plan_id = check_text(read_field(plan, "plan_id"), "plan_id")
    decided = check_day(read_field(plan, "decision_date"), "decision_date")
    weights = _weights(plan)
    bps = check_number(read_field(read_field(plan, "cost_model"), "bps_per_side"), "bps_per_side")
    if not 0 <= bps < 5000:
        raise TournamentRefused("cost_model_invalid", "bps_per_side must be in [0, 5000)")
    held = _holdings(positions)
    names = sorted({*held, *weights})
    missing = [name for name in names if name not in opens]
    if missing:
        raise TournamentRefused("price_missing", f"no opening price for {missing}")
    for name in names:
        if not isinstance(opens[name], OpenPrice):
            raise TournamentRefused("price_invalid", f"{name}: an opening price is an OpenPrice")
    sessions = {opens[name].session for name in names}
    if session is not None:
        sessions.add(check_day(session, "session"))
    if len(sessions) != 1 or min(sessions) <= decided:
        raise TournamentRefused(
            "not_next_open", "prices must come from one session after the decision date"
        )
    price = {name: float(opens[name].price) for name in names}
    values = {name: quantity * price[name] for name, quantity in held.items()}
    nav = check_number(cash, "cash") + math.fsum(values.values())
    if cash < 0 or nav <= 0:
        raise TournamentRefused("nav_not_positive", "cash cannot be negative, nor value zero")

    rate = bps / 1e4
    planned = {name: weights.get(name, 0.0) for name in names}
    after = _target_nav(nav, rate, planned, values)
    log, holdings, cost, spent = OrderLog(), {}, 0.0, 0.0
    for name in names:
        target = planned[name] * after / price[name]
        if whole_shares:
            target = float(math.floor(target + 1e-9))
        if target:
            holdings[name] = target
        change = target - held.get(name, 0.0)
        if abs(change) * price[name] <= 1e-9 * nav:
            continue
        if name not in decision_prices:
            raise TournamentRefused("price_missing", f"no decision price for {name}")
        cost += rate * abs(change) * price[name]
        spent += change * price[name]
        log.append(
            OrderRecord(
                order_id=f"{plan_id}:{name}",
                plan_id=plan_id,
                name=name,
                side="buy" if change > 0 else "sell",
                quantity=abs(change),
                decision_price=decision_prices[name],
                arrival_price=price[name],
                source=SOURCE,
                filled_quantity=abs(change),
                fill_price=price[name],
            )
        )
    remaining = cash - spent - cost
    if abs(remaining) <= 1e-9 * nav:
        remaining = 0.0
    if remaining < 0:
        raise TournamentRefused("cash_negative", "rounding left no cash to pay the trading cost")
    return labelled(
        {
            "plan_id": plan_id,
            "session": sessions.pop(),
            "source": SOURCE,
            "bps_per_side": bps,
            "nav_before": nav,
            "cost": cost,
            "positions": holdings,
            "cash": remaining,
            "orders": log.records(),
            "reconciliation": reconcile(planned, holdings, price, remaining, tolerance=tolerance),
        }
    )
