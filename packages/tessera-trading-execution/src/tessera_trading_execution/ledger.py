"""Cash, positions, lots and PnL from fills, and the identities that must hold between them.

**Cash** moves on the trade date. The same amount settles ``settlement_days`` sessions later, and
until then it is unsettled: positive for sale proceeds, negative for purchases.
``settled_cash + unsettled_cash == cash`` always. Fees settle with their trade.

**PnL** is kept twice. ``realized_pnl`` and ``unrealized_pnl`` use fill prices, so they include
slippage but not fees. ``reference_pnl`` uses the mid each fill was priced from, so it is the PnL
of the same trades with no cost, and ``equity change == reference_pnl - slippage - fees``.

Lots close first in, first out. A short lot has a negative quantity. There is no margin model,
financing, borrow fee, dividend or split here.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal

from ._common import QUANTUM, ZERO, ExecutionRefused, decimal, invalid
from .orders import FillEvent
from .simulator import SessionCalendar

# Amounts are exact, so this only allows for the last decimal place.
TOLERANCE = QUANTUM


@dataclass(frozen=True)
class Lot:
    lot_id: str  # the fill that opened it
    symbol: str
    quantity: int  # signed
    price: Decimal
    reference_price: Decimal
    trade_date: str


@dataclass(frozen=True)
class ClosedLot:
    lot_id: str
    closing_fill_id: str
    symbol: str
    quantity: int  # shares closed, signed like the lot
    open_price: Decimal
    close_price: Decimal
    realized_pnl: Decimal


@dataclass(frozen=True)
class PendingSettlement:
    fill_id: str
    settles_on: str
    amount: Decimal  # signed cash, fee included


@dataclass(frozen=True)
class ReconciliationSummary:
    starting_cash: Decimal
    cash: Decimal
    settled_cash: Decimal
    unsettled_cash: Decimal
    positions: Mapping[str, int]
    holdings_value: Decimal
    equity: Decimal
    equity_change: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    reference_pnl: Decimal
    buy_notional: Decimal
    sell_notional: Decimal
    traded_by_date: Mapping[str, Decimal]  # dollars bought plus sold
    fees: Decimal
    spread_cost: Decimal
    impact_cost: Decimal
    slippage: Decimal


@dataclass(frozen=True)
class InvariantCheck:
    name: str
    passed: bool
    difference: Decimal
    detail: str


class PortfolioLedger:
    def __init__(
        self,
        starting_cash: Decimal | int | float | str,
        calendar: SessionCalendar,
        *,
        settlement_days: int = 1,
    ) -> None:
        if type(settlement_days) is not int or not 0 <= settlement_days <= 10:
            raise invalid("settlement_days must be a whole number from 0 to 10")
        self.starting_cash = decimal(starting_cash, "starting_cash", low=0, exact=True)
        self.cash = self.settled_cash = self.starting_cash
        self.realized_pnl = self.reference_realized_pnl = ZERO
        self.buy_notional = self.sell_notional = ZERO
        self.fees = self.spread_cost = self.impact_cost = ZERO
        self.closed_lots: list[ClosedLot] = []
        self.traded_by_date: dict[str, Decimal] = {}
        self._calendar = calendar
        self._settlement_days = settlement_days
        self._settled_through = ""
        self._pending: list[PendingSettlement] = []
        self._lots: dict[str, deque[Lot]] = {}
        self._seen: set[str] = set()
        self._last_sequence = 0

    # -- reading ---------------------------------------------------------------------------

    @property
    def positions(self) -> dict[str, int]:
        """Signed shares by symbol, sorted, without flat names."""
        return {name: sum(lot.quantity for lot in self._lots[name]) for name in sorted(self._lots)}

    @property
    def lots(self) -> tuple[Lot, ...]:
        return tuple(lot for name in sorted(self._lots) for lot in self._lots[name])

    @property
    def pending(self) -> tuple[PendingSettlement, ...]:
        return tuple(self._pending)

    @property
    def unsettled_cash(self) -> Decimal:
        return sum((item.amount for item in self._pending), ZERO)

    @property
    def slippage(self) -> Decimal:
        return self.spread_cost + self.impact_cost

    def holdings_value(self, marks: Mapping[str, Decimal]) -> Decimal:
        return sum((q * _mark(marks, name) for name, q in self.positions.items()), ZERO)

    def equity(self, marks: Mapping[str, Decimal]) -> Decimal:
        return self.cash + self.holdings_value(marks)

    def unrealized_pnl(self, marks: Mapping[str, Decimal]) -> Decimal:
        return sum(
            (lot.quantity * (_mark(marks, lot.symbol) - lot.price) for lot in self.lots), ZERO
        )

    def reference_pnl(self, marks: Mapping[str, Decimal]) -> Decimal:
        open_pnl = (
            lot.quantity * (_mark(marks, lot.symbol) - lot.reference_price) for lot in self.lots
        )
        return self.reference_realized_pnl + sum(open_pnl, ZERO)

    def summary(self, marks: Mapping[str, Decimal]) -> ReconciliationSummary:
        equity = self.equity(marks)
        return ReconciliationSummary(
            starting_cash=self.starting_cash,
            cash=self.cash,
            settled_cash=self.settled_cash,
            unsettled_cash=self.unsettled_cash,
            positions=self.positions,
            holdings_value=equity - self.cash,
            equity=equity,
            equity_change=equity - self.starting_cash,
            realized_pnl=self.realized_pnl,
            unrealized_pnl=self.unrealized_pnl(marks),
            reference_pnl=self.reference_pnl(marks),
            buy_notional=self.buy_notional,
            sell_notional=self.sell_notional,
            traded_by_date=dict(sorted(self.traded_by_date.items())),
            fees=self.fees,
            spread_cost=self.spread_cost,
            impact_cost=self.impact_cost,
            slippage=self.slippage,
        )

    # -- writing ---------------------------------------------------------------------------

    def apply(self, fill: FillEvent) -> None:
        """Post one fill. A repeated or out-of-order fill, or a side that does not match the
        position, is refused and changes nothing."""
        if fill.fill_id in self._seen or fill.sequence <= self._last_sequence:
            raise ExecutionRefused("fill_out_of_order", f"{fill.fill_id} was already passed")
        held = self.positions.get(fill.symbol, 0)
        if fill.side.closing:
            if held * fill.side.sign >= 0 or fill.quantity > abs(held):
                raise ExecutionRefused(
                    "position_mismatch", f"{fill.fill_id} closes more {fill.symbol} than is held"
                )
        elif held * fill.side.sign < 0:
            raise ExecutionRefused(
                "position_mismatch", f"{fill.fill_id} opens against a held {fill.symbol} position"
            )
        self._seen.add(fill.fill_id)
        self._last_sequence = fill.sequence
        if fill.side.closing:
            self._close(fill)
        else:
            self._lots.setdefault(fill.symbol, deque()).append(
                Lot(
                    fill.fill_id,
                    fill.symbol,
                    fill.signed_quantity,
                    fill.price,
                    fill.reference_price,
                    fill.trade_date,
                )
            )
        amount = -fill.side.sign * fill.notional - fill.fee
        self.cash += amount
        if fill.side.sign > 0:
            self.buy_notional += fill.notional
        else:
            self.sell_notional += fill.notional
        self.fees += fill.fee
        self.spread_cost += fill.spread_cost
        self.impact_cost += fill.impact_cost
        traded = self.traded_by_date.get(fill.trade_date, ZERO)
        self.traded_by_date[fill.trade_date] = traded + fill.notional
        settles_on = self._calendar.settlement_date(fill.trade_date, self._settlement_days)
        self._pending.append(PendingSettlement(fill.fill_id, settles_on, amount))
        if settles_on <= self._settled_through:
            self.settle_through(self._settled_through)

    def _close(self, fill: FillEvent) -> None:
        lots, left = self._lots[fill.symbol], fill.quantity
        while left:
            lot = lots[0]
            taken = min(left, abs(lot.quantity))
            signed = taken if lot.quantity > 0 else -taken
            pnl = signed * (fill.price - lot.price)
            self.realized_pnl += pnl
            self.reference_realized_pnl += signed * (fill.reference_price - lot.reference_price)
            self.closed_lots.append(
                ClosedLot(lot.lot_id, fill.fill_id, lot.symbol, signed, lot.price, fill.price, pnl)
            )
            left -= taken
            if signed == lot.quantity:
                lots.popleft()
            else:
                lots[0] = replace(lot, quantity=lot.quantity - signed)
        if not lots:
            del self._lots[fill.symbol]

    def settle_through(self, date: str) -> None:
        """Settle everything due on or before ``date``."""
        self._settled_through = max(self._settled_through, date)
        due = [item for item in self._pending if item.settles_on <= self._settled_through]
        self.settled_cash += sum((item.amount for item in due), ZERO)
        self._pending = [i for i in self._pending if i.settles_on > self._settled_through]


def check_invariants(
    ledger: PortfolioLedger,
    fills: Sequence[FillEvent],
    marks: Mapping[str, Decimal],
    *,
    settled_through: str | None = None,
) -> tuple[InvariantCheck, ...]:
    """Recompute the ledger from ``fills`` and check every identity, in a fixed order.

    ``settled_through`` is the date of the latest session that has opened. ``PaperBroker`` takes it
    from its clock; left out, the ledger's own is used, which cannot show cash settled early."""
    now = ledger.summary(marks)
    bought = sum((f.notional for f in fills if f.side.sign > 0), ZERO)
    sold = sum((f.notional for f in fills if f.side.sign < 0), ZERO)
    fees = sum((f.fee for f in fills), ZERO)
    slippage = sum((abs(f.price - f.reference_price) * f.quantity for f in fills), ZERO)
    signed: dict[str, int] = {}
    for fill in fills:
        signed[fill.symbol] = signed.get(fill.symbol, 0) + fill.signed_quantity
    names = set(signed) | set(now.positions)
    share_gap = sum(abs(signed.get(n, 0) - now.positions.get(n, 0)) for n in names)
    traded: dict[str, Decimal] = {}
    for fill in fills:
        traded[fill.trade_date] = traded.get(fill.trade_date, ZERO) + fill.notional
    dates = set(traded) | set(now.traded_by_date)
    traded_gap = sum(
        (abs(traded.get(d, ZERO) - now.traded_by_date.get(d, ZERO)) for d in dates), ZERO
    )
    schedule_gap = _schedule_gap(ledger, fills, settled_through)
    pnl = now.realized_pnl + now.unrealized_pnl
    rows = [
        (
            "cash_conservation",
            now.cash - ledger.starting_cash - (sold - bought - fees),
            "cash change == sells - buys - fees",
        ),
        (
            "settlement",
            now.settled_cash + now.unsettled_cash - now.cash,
            "settled cash + unsettled cash == cash",
        ),
        (
            "settlement_schedule",
            schedule_gap,
            "each fill's cash is pending until its due session opens, and settled from then on",
        ),
        ("positions", Decimal(share_gap), "position == sum of signed fills"),
        (
            "equity_from_fill_prices",
            now.equity_change - (pnl - now.fees),
            "equity change == realized PnL + unrealized PnL - fees",
        ),
        (
            "equity_from_reference_prices",
            now.equity_change - (now.reference_pnl - now.slippage - now.fees),
            "equity change == reference PnL - slippage - fees",
        ),
        ("slippage_attribution", now.slippage - slippage, "spread + impact == slippage of fills"),
        ("fees", now.fees - fees, "fees == sum of fill fees"),
        (
            "turnover",
            abs(now.buy_notional - bought) + abs(now.sell_notional - sold) + traded_gap,
            "buys and sells, and traded dollars on each date, == those of the fills",
        ),
    ]
    return tuple(
        InvariantCheck(name, abs(difference) <= TOLERANCE, difference, detail)
        for name, difference, detail in rows
    )


def _schedule_gap(
    ledger: PortfolioLedger, fills: Sequence[FillEvent], settled_through: str | None
) -> Decimal:
    """Dollars settled or pending at another time than the fills and the calendar say."""
    through = ledger._settled_through if settled_through is None else settled_through
    settled = ledger.starting_cash
    gaps: dict[tuple[str, str], Decimal] = {}
    for fill in fills:
        due = ledger._calendar.settlement_date(fill.trade_date, ledger._settlement_days)
        amount = -fill.side.sign * fill.notional - fill.fee
        if due <= through:
            settled += amount
        else:
            gaps[fill.fill_id, due] = gaps.get((fill.fill_id, due), ZERO) + amount
    for item in ledger.pending:
        key = item.fill_id, item.settles_on
        gaps[key] = gaps.get(key, ZERO) - item.amount
    return abs(ledger.settled_cash - settled) + sum(map(abs, gaps.values()), ZERO)


def _mark(marks: Mapping[str, Decimal], name: str) -> Decimal:
    if name not in marks:
        raise ExecutionRefused("mark_missing", f"no price to value {name!r}")
    return marks[name]
