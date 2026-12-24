"""Order records: the per-order log (change 25) and the R6 execution-slice format.

Only the slice format and its validator ship. No randomized probe is built.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from tessera_trading_tournament.records import (
    EVIDENCE_CLASS,
    NOTICE,
    TournamentRefused,
    check_number,
    check_text,
    check_time,
    labelled,
    omit_unset,
)

SLICE_FORMAT = "tessera-trading-execution-slice-v1"
SIDES = {"buy": 1.0, "sell": -1.0}
_BROKER_FLAGS = ("broker_paper", "broker_fill", "is_broker_paper", "is_broker_fill")


def refuse_broker_source(record: Any) -> None:
    """Refuse a price or fill that came from a broker, paper accounts included."""
    get = record.get if isinstance(record, Mapping) else lambda key: getattr(record, key, None)
    if any(get(flag) for flag in _BROKER_FLAGS) or "broker" in str(get("source") or "").lower():
        raise TournamentRefused(
            "broker_paper_not_evidence", "a broker's paper fill is never evidence here"
        )


@dataclass(frozen=True)
class OrderRecord:
    """One order with the three prices that separate delay cost from execution cost."""

    order_id: str
    plan_id: str
    name: str
    side: str
    quantity: float
    decision_price: float
    arrival_price: float
    source: str
    filled_quantity: float = 0.0
    fill_price: float | None = None

    def __post_init__(self) -> None:
        for field in ("order_id", "plan_id", "name", "source"):
            check_text(getattr(self, field), field)
        refuse_broker_source(self)
        if self.side not in SIDES:
            raise TournamentRefused("invalid_field", f"side must be one of {sorted(SIDES)}")
        for field in ("quantity", "decision_price", "arrival_price"):
            check_number(getattr(self, field), field, positive=True)
        filled = check_number(self.filled_quantity, "filled_quantity")
        if not 0.0 <= filled <= self.quantity:
            raise TournamentRefused("invalid_field", "filled_quantity must be within the order")
        if (filled > 0.0) != (self.fill_price is not None):
            raise TournamentRefused("invalid_field", "a fill has a price, and only a fill does")
        if self.fill_price is not None:
            check_number(self.fill_price, "fill_price", positive=True)

    def _bps(self, start: float, end: float) -> float:
        return SIDES[self.side] * (end - start) / start * 1e4

    def to_dict(self) -> dict[str, Any]:
        """The record with its slippage in basis points; a positive number is a cost."""
        filled = self.fill_price is not None
        body = asdict(self) | {
            "delay_bps": self._bps(self.decision_price, self.arrival_price),
            "slippage_vs_arrival_bps": (
                self._bps(self.arrival_price, self.fill_price) if filled else None
            ),
            "slippage_vs_decision_bps": (
                self._bps(self.decision_price, self.fill_price) if filled else None
            ),
        }
        return labelled(
            omit_unset(body, "fill_price", "slippage_vs_arrival_bps", "slippage_vs_decision_bps")
        )


class OrderLog:
    """An append-only list of orders with unique ids."""

    def __init__(self) -> None:
        self._orders: dict[str, OrderRecord] = {}

    def append(self, order: OrderRecord) -> None:
        if order.order_id in self._orders:
            raise TournamentRefused("order_exists", f"order {order.order_id} is already logged")
        self._orders[order.order_id] = order

    def records(self) -> list[dict[str, Any]]:
        return [order.to_dict() for order in self._orders.values()]


# -- the R6 slice format -----------------------------------------------------------------------

_REQUIRED = {
    "format",
    "slice_id",
    "order_id",
    "name",
    "side",
    "clock_id",
    "timestamp",
    "known",
    "sent",
    "filled",
    "randomized",
}
_OPTIONAL = {"propensity", "action", "evidence_class", "notice"}


def _part(record: Mapping[str, Any], part: str, required: set[str], optional: set[str]) -> dict:
    value = record[part]
    if not isinstance(value, Mapping) or not required <= set(value) <= required | optional:
        raise TournamentRefused(
            "slice_invalid",
            f"{part} needs {sorted(required)} and may have {sorted(optional)}",
        )
    return dict(value)


def validate_slice(record: Mapping[str, Any]) -> dict[str, Any]:
    """Check one execution slice and return it with normalized times and the evidence label.

    Every time in a record is read from the one clock named by ``clock_id``. ``known.as_of``
    may not be later than ``timestamp`` (the moment of sending), and no fill may be earlier.
    A randomized slice names the ``action`` drawn and its ``propensity`` in (0, 1]; a slice that
    was not randomized carries neither."""
    if not isinstance(record, Mapping):
        raise TournamentRefused("slice_invalid", "a slice is a JSON object")
    unknown = sorted(set(record) - _REQUIRED - _OPTIONAL)
    missing = sorted(_REQUIRED - set(record))
    if unknown or missing:
        raise TournamentRefused("slice_invalid", f"unknown {unknown}, missing {missing}")
    if record["format"] != SLICE_FORMAT:
        raise TournamentRefused("slice_invalid", f"format must be {SLICE_FORMAT}")
    if (
        record.get("evidence_class", EVIDENCE_CLASS) != EVIDENCE_CLASS
        or record.get("notice", NOTICE) != NOTICE
    ):
        raise TournamentRefused("slice_invalid", "the evidence label cannot be changed")
    for field in ("slice_id", "order_id", "name", "clock_id"):
        check_text(record[field], field)
    if record["side"] not in SIDES:
        raise TournamentRefused("slice_invalid", f"side must be one of {sorted(SIDES)}")
    sent_at = check_time(record["timestamp"], "timestamp")

    known = _part(record, "known", {"as_of", "bid", "ask"}, {"bid_size", "ask_size", "volume"})
    known["as_of"] = check_time(known["as_of"], "known.as_of")
    if known["as_of"] > sent_at:
        raise TournamentRefused("slice_clock", "known.as_of is later than the slice was sent")
    for field in set(known) - {"as_of"}:
        value = check_number(known[field], f"known.{field}", positive=field in ("bid", "ask"))
        if value < 0:
            raise TournamentRefused("slice_invalid", f"known.{field} cannot be negative")
    if known["bid"] > known["ask"]:
        raise TournamentRefused("slice_invalid", "known.bid is above known.ask")

    sent = _part(record, "sent", {"quantity", "order_type"}, {"limit_price"})
    quantity = check_number(sent["quantity"], "sent.quantity", positive=True)
    if sent["order_type"] not in ("market", "limit"):
        raise TournamentRefused("slice_invalid", "sent.order_type is market or limit")
    if (sent["order_type"] == "limit") != ("limit_price" in sent):
        raise TournamentRefused("slice_invalid", "a limit order, and only that, has a limit_price")
    if "limit_price" in sent:
        check_number(sent["limit_price"], "sent.limit_price", positive=True)

    if not isinstance(record["filled"], list):
        raise TournamentRefused("slice_invalid", "filled is a list, empty when nothing filled")
    fills, total = [], 0.0
    for index in range(len(record["filled"])):
        fill = _part(
            {"filled": record["filled"][index]}, "filled", {"quantity", "price", "at"}, {"source"}
        )
        refuse_broker_source(fill)
        total += check_number(fill["quantity"], "filled.quantity", positive=True)
        check_number(fill["price"], "filled.price", positive=True)
        fill["at"] = check_time(fill["at"], "filled.at")
        if fill["at"] < sent_at:
            raise TournamentRefused("slice_clock", "a fill is earlier than the slice was sent")
        fills.append(fill)
    if total > quantity * (1 + 1e-9):
        raise TournamentRefused("slice_invalid", "more was filled than was sent")

    if not isinstance(record["randomized"], bool):
        raise TournamentRefused("slice_invalid", "randomized is true or false")
    drawn = {"propensity", "action"} & set(record)
    if record["randomized"]:
        if len(drawn) != 2:
            raise TournamentRefused(
                "slice_propensity", "a randomized slice records its action and propensity"
            )
        check_text(record["action"], "action")
        if not 0.0 < check_number(record["propensity"], "propensity") <= 1.0:
            raise TournamentRefused("slice_propensity", "propensity must be in (0, 1]")
    elif drawn:
        raise TournamentRefused(
            "slice_propensity", "only a randomized slice has an action and a propensity"
        )
    return labelled({**record, "timestamp": sent_at, "known": known, "sent": sent, "filled": fills})
