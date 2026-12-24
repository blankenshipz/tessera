"""Orders and their lifecycle: a small state machine that writes one report per transition.

``NEW -> ACCEPTED -> PARTIALLY_FILLED -> FILLED | CANCELED | EXPIRED``, with ``REJECTED`` from
``NEW`` or ``ACCEPTED``. Terminal states accept nothing further. Reports carry one sequence that
counts up by one, and each holds the digest of the report before it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import StrEnum

from ._common import (
    GENESIS,
    MAX_PRICE,
    ZERO,
    ExecutionRefused,
    Rejection,
    decimal,
    digest,
    invalid,
    plain,
    quantize,
    shares,
    text,
    timestamp,
)
from .modes import ExecutionMode, require_simulated_mode


class Side(StrEnum):
    """``SELL`` closes a long and ``BUY_TO_COVER`` closes a short; neither may cross zero."""

    BUY = "buy"
    SELL = "sell"
    SELL_SHORT = "sell_short"
    BUY_TO_COVER = "buy_to_cover"

    @property
    def sign(self) -> int:
        return 1 if self in (Side.BUY, Side.BUY_TO_COVER) else -1

    @property
    def closing(self) -> bool:
        """Whether the side can only shrink a position."""
        return self in (Side.SELL, Side.BUY_TO_COVER)


class OrderType(StrEnum):
    MARKET = "market"
    LIMIT = "limit"


class TimeInForce(StrEnum):
    """``DAY`` expires at its session's close. ``IOC`` gets one bar, then the rest expires.
    ``GTC`` stays until filled or canceled."""

    DAY = "day"
    IOC = "ioc"
    GTC = "gtc"


class OrderStatus(StrEnum):
    NEW = "new"
    ACCEPTED = "accepted"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELED = "canceled"
    REJECTED = "rejected"
    EXPIRED = "expired"

    @property
    def terminal(self) -> bool:
        return not TRANSITIONS[self]


TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    OrderStatus.NEW: frozenset({OrderStatus.ACCEPTED, OrderStatus.REJECTED}),
    OrderStatus.ACCEPTED: frozenset(
        {
            OrderStatus.PARTIALLY_FILLED,
            OrderStatus.FILLED,
            OrderStatus.CANCELED,
            OrderStatus.REJECTED,
            OrderStatus.EXPIRED,
        }
    ),
    OrderStatus.PARTIALLY_FILLED: frozenset(
        {
            OrderStatus.PARTIALLY_FILLED,
            OrderStatus.FILLED,
            OrderStatus.CANCELED,
            OrderStatus.EXPIRED,
        }
    ),
    OrderStatus.FILLED: frozenset(),
    OrderStatus.CANCELED: frozenset(),
    OrderStatus.REJECTED: frozenset(),
    OrderStatus.EXPIRED: frozenset(),
}


class InvalidTransition(ExecutionRefused):
    def __init__(self, detail: str) -> None:
        super().__init__("order_transition_invalid", detail)


class IdempotencyConflict(ExecutionRefused):
    def __init__(self, key: str) -> None:
        super().__init__(
            "idempotency_conflict", f"key {key!r} was already used for a different order"
        )


@dataclass(frozen=True)
class OrderIntent:
    """What the caller wants. ``submitted_at`` is the earliest time a bar may start to fill it."""

    idempotency_key: str
    symbol: str
    side: Side
    quantity: int
    submitted_at: str
    order_type: OrderType = OrderType.MARKET
    limit_price: Decimal | None = None
    time_in_force: TimeInForce = TimeInForce.DAY

    def __post_init__(self) -> None:
        text(self.idempotency_key, "idempotency_key")
        text(self.symbol, "symbol")
        shares(self.quantity, "quantity", low=1)
        timestamp(self.submitted_at, "submitted_at")
        for name, kind in (
            ("side", Side),
            ("order_type", OrderType),
            ("time_in_force", TimeInForce),
        ):
            try:
                object.__setattr__(self, name, kind(getattr(self, name)))
            except ValueError:
                raise invalid(f"{name} must be one of {', '.join(kind)}") from None
        if (self.order_type is OrderType.LIMIT) != (self.limit_price is not None):
            raise invalid("a limit order needs a limit_price and a market order has none")
        if self.limit_price is not None:
            price = decimal(self.limit_price, "limit_price", above=0, high=MAX_PRICE, exact=True)
            object.__setattr__(self, "limit_price", price)

    @property
    def terms_digest(self) -> str:
        """What a reused key must match: every field but the key and ``submitted_at``, so that a
        retry sent later is still the same order. The first submission's time stands."""
        fields = plain(self)
        del fields["idempotency_key"], fields["submitted_at"]
        return digest(fields)


@dataclass(frozen=True)
class OrderRecord:
    """An order's current state. ``accepted_quantity`` is below the intent's when a short sale was
    sized down to the borrow; the order is ``FILLED`` when that many shares filled."""

    order_id: str
    intent: OrderIntent
    status: OrderStatus
    accepted_quantity: int
    filled_quantity: int = 0
    filled_notional: Decimal = ZERO
    reasons: tuple[Rejection, ...] = ()
    last_sequence: int = 0

    @property
    def leaves_quantity(self) -> int:
        """Shares that can still fill; 0 once the order is terminal."""
        return 0 if self.status.terminal else self.accepted_quantity - self.filled_quantity

    @property
    def average_price(self) -> Decimal | None:
        if not self.filled_quantity:
            return None
        return quantize(self.filled_notional / self.filled_quantity)


@dataclass(frozen=True)
class FillEvent:
    """One simulated fill. ``reference_price`` is the mid it was priced from, and
    ``abs(price - reference_price) * quantity == spread_cost + impact_cost`` exactly."""

    fill_id: str
    sequence: int
    order_id: str
    symbol: str
    side: Side
    quantity: int
    price: Decimal
    reference_price: Decimal
    spread_cost: Decimal
    impact_cost: Decimal
    fee: Decimal
    participation: Decimal
    trade_date: str
    timestamp: str

    @property
    def notional(self) -> Decimal:
        return self.price * self.quantity

    @property
    def costs_explain_price(self) -> bool:
        slippage = abs(self.price - self.reference_price) * self.quantity
        costs = self.spread_cost, self.impact_cost
        return min(costs) >= 0 and sum(costs, ZERO) == slippage

    @property
    def signed_quantity(self) -> int:
        return self.side.sign * self.quantity


@dataclass(frozen=True)
class ExecutionReport:
    """One transition of one order. ``simulated`` is always true."""

    sequence: int
    order_id: str
    idempotency_key: str
    mode: ExecutionMode
    timestamp: str
    previous_status: OrderStatus | None
    status: OrderStatus
    accepted_quantity: int
    cumulative_quantity: int
    leaves_quantity: int
    average_price: Decimal | None
    reasons: tuple[Rejection, ...] = ()
    fill: FillEvent | None = None
    simulated: bool = True
    previous_digest: str = GENESIS
    report_digest: str = ""

    def computed_digest(self) -> str:
        content = plain(self)
        del content["report_digest"]
        return digest(content)


class OrderManager:
    """Owns the order records, the report sequence and the idempotency keys."""

    def __init__(self, mode: ExecutionMode | str = ExecutionMode.PAPER) -> None:
        self.mode = require_simulated_mode(mode)
        self._orders: dict[str, OrderRecord] = {}
        self._keys: dict[str, str] = {}
        self._reports: list[ExecutionReport] = []
        self._fills = 0

    @property
    def reports(self) -> tuple[ExecutionReport, ...]:
        return tuple(self._reports)

    @property
    def orders(self) -> tuple[OrderRecord, ...]:
        """In submission order."""
        return tuple(self._orders.values())

    @property
    def open_orders(self) -> tuple[OrderRecord, ...]:
        return tuple(order for order in self._orders.values() if not order.status.terminal)

    @property
    def fills(self) -> tuple[FillEvent, ...]:
        return tuple(report.fill for report in self._reports if report.fill is not None)

    def get(self, order_id: str) -> OrderRecord:
        if order_id not in self._orders:
            raise ExecutionRefused("order_unknown", f"no order {order_id!r}")
        return self._orders[order_id]

    def by_key(self, idempotency_key: str) -> OrderRecord | None:
        order_id = self._keys.get(idempotency_key)
        return None if order_id is None else self._orders[order_id]

    def existing(self, intent: OrderIntent) -> OrderRecord | None:
        """The record this intent already has. A key reused for other terms is refused."""
        found = self.by_key(intent.idempotency_key)
        if found is not None and found.intent.terms_digest != intent.terms_digest:
            raise IdempotencyConflict(intent.idempotency_key)
        return found

    def submit(self, intent: OrderIntent) -> tuple[OrderRecord, bool]:
        """The record, and whether this call created it. A new one starts as ``NEW``."""
        found = self.existing(intent)
        if found is not None:
            return found, False
        order_id = f"order-{len(self._orders) + 1:06d}"
        record = OrderRecord(order_id, intent, OrderStatus.NEW, intent.quantity)
        self._keys[intent.idempotency_key] = order_id
        return self._write(record, None, intent.submitted_at), True

    def accept(
        self,
        order_id: str,
        at: str,
        *,
        quantity: int | None = None,
        reasons: Sequence[Rejection] = (),
    ) -> OrderRecord:
        """``quantity`` sizes the order down and never up; ``reasons`` should then say why."""
        order = self.get(order_id)
        accepted = shares(
            order.intent.quantity if quantity is None else quantity, "accepted quantity", low=1
        )
        if accepted > order.intent.quantity:
            raise invalid("an order cannot be accepted for more than its quantity")
        return self._move(
            order, OrderStatus.ACCEPTED, at, accepted_quantity=accepted, reasons=tuple(reasons)
        )

    def reject(self, order_id: str, at: str, reasons: Sequence[Rejection]) -> OrderRecord:
        if not reasons:
            raise invalid("a rejection needs at least one reason")
        return self._move(self.get(order_id), OrderStatus.REJECTED, at, reasons=tuple(reasons))

    def cancel(self, order_id: str, at: str, reasons: Sequence[Rejection] = ()) -> OrderRecord:
        return self._end(order_id, OrderStatus.CANCELED, at, reasons)

    def expire(self, order_id: str, at: str, reasons: Sequence[Rejection] = ()) -> OrderRecord:
        return self._end(order_id, OrderStatus.EXPIRED, at, reasons)

    def _end(
        self, order_id: str, status: OrderStatus, at: str, reasons: Sequence[Rejection]
    ) -> OrderRecord:
        order = self.get(order_id)
        return self._move(order, status, at, reasons=(*order.reasons, *reasons))

    def fill(
        self,
        order_id: str,
        at: str,
        *,
        quantity: int,
        price: Decimal,
        reference_price: Decimal,
        spread_cost: Decimal = ZERO,
        impact_cost: Decimal = ZERO,
        fee: Decimal = ZERO,
        participation: Decimal = ZERO,
        trade_date: str | None = None,
    ) -> FillEvent:
        """Record a fill; the last share moves the order to ``FILLED``."""
        order = self.get(order_id)
        total = order.filled_quantity + shares(quantity, "fill quantity", low=1)
        full = total == order.accepted_quantity
        status = OrderStatus.FILLED if full else OrderStatus.PARTIALLY_FILLED
        self._check(order, status)
        if total > order.accepted_quantity:
            raise ExecutionRefused("order_overfill", f"{order_id} has fewer shares left")
        price = decimal(price, "fill price", above=0, exact=True)
        reference = decimal(reference_price, "reference price", above=0, exact=True)
        limit = order.intent.limit_price
        if limit is not None and (price - limit) * order.intent.side.sign > 0:
            raise ExecutionRefused("limit_price_violated", f"{order_id} cannot fill at {price}")
        event = FillEvent(
            fill_id=f"fill-{self._fills + 1:06d}",
            sequence=len(self._reports) + 1,
            order_id=order_id,
            symbol=order.intent.symbol,
            side=order.intent.side,
            quantity=quantity,
            price=price,
            reference_price=reference,
            spread_cost=decimal(spread_cost, "spread_cost", low=0, exact=True),
            impact_cost=decimal(impact_cost, "impact_cost", low=0, exact=True),
            fee=decimal(fee, "fee", low=0, exact=True),
            participation=decimal(participation, "participation", low=0),
            trade_date=trade_date or timestamp(at)[:10],
            timestamp=timestamp(at),
        )
        if not event.costs_explain_price:
            raise ExecutionRefused(
                "fill_cost_mismatch",
                f"{order_id}: spread and impact costs do not add up to the fill's slippage",
            )
        self._move(
            order,
            status,
            at,
            event,
            filled_quantity=total,
            filled_notional=order.filled_notional + event.notional,
        )
        self._fills += 1
        return event

    @staticmethod
    def _check(order: OrderRecord, status: OrderStatus) -> None:
        if status not in TRANSITIONS[order.status]:
            raise InvalidTransition(f"{order.order_id} cannot go from {order.status} to {status}")

    def _move(
        self,
        order: OrderRecord,
        status: OrderStatus,
        at: str,
        fill: FillEvent | None = None,
        **changes,
    ) -> OrderRecord:
        self._check(order, status)
        return self._write(replace(order, status=status, **changes), order.status, at, fill)

    def _write(
        self,
        order: OrderRecord,
        previous: OrderStatus | None,
        at: str,
        fill: FillEvent | None = None,
    ) -> OrderRecord:
        order = replace(order, last_sequence=len(self._reports) + 1)
        report = ExecutionReport(
            sequence=order.last_sequence,
            order_id=order.order_id,
            idempotency_key=order.intent.idempotency_key,
            mode=self.mode,
            timestamp=timestamp(at),
            previous_status=previous,
            status=order.status,
            accepted_quantity=order.accepted_quantity,
            cumulative_quantity=order.filled_quantity,
            leaves_quantity=order.leaves_quantity,
            average_price=order.average_price,
            reasons=order.reasons,
            fill=fill,
            previous_digest=self._reports[-1].report_digest if self._reports else GENESIS,
        )
        self._reports.append(replace(report, report_digest=report.computed_digest()))
        self._orders[order.order_id] = order
        return order


def report_problems(reports: Sequence[ExecutionReport]) -> list[str]:
    """What is wrong with a report chain; empty when it is whole. As with any hash chain, a
    missing tail does not show: compare the last digest with one kept elsewhere."""
    problems = []
    head, last = GENESIS, {}
    for number, report in enumerate(reports, 1):
        name = f"report {number}"
        if report.sequence != number:
            problems.append(f"{name}: the sequence is {report.sequence}")
        if report.previous_digest != head:
            problems.append(f"{name}: it does not follow the report before it")
        if report.report_digest != report.computed_digest():
            problems.append(f"{name}: it was changed")
        head = report.report_digest
        before = last.get(report.order_id)
        if before is None:
            if report.status is not OrderStatus.NEW or report.previous_status is not None:
                problems.append(f"{name}: an order must start as new")
        else:
            legal = report.status in TRANSITIONS[before.status]
            if report.previous_status is not before.status or not legal:
                problems.append(f"{name}: illegal transition to {report.status}")
            if report.timestamp < before.timestamp:
                problems.append(f"{name}: time runs backwards")
        filled = (before.cumulative_quantity if before else 0) + (
            report.fill.quantity if report.fill else 0
        )
        if report.cumulative_quantity != filled or filled > report.accepted_quantity:
            problems.append(f"{name}: the cumulative quantity is not the sum of its fills")
        if report.fill is not None:
            if report.fill.order_id != report.order_id:
                problems.append(f"{name}: its fill belongs to another order")
            if not report.fill.costs_explain_price:
                problems.append(f"{name}: spread and impact costs are not the fill's slippage")
        last[report.order_id] = report
    return problems
