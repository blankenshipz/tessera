"""The simulated broker: orders, bars, risk checks and the ledger on one forward-only clock.

It decides with what it has been given so far. An order is checked against the last completed
bars and can fill only in a bar that starts later. Feed it events in time order: orders and
cancels at their own time, bars once they have ended.

A cancel or a trip of the kill switch by hand can come while a bar is still running. The order may
already have filled at that bar's open, which nobody knows until the bar arrives. So the cancel
waits: the bar fills the order first, and what is left is canceled when the bar ends.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from ._common import ZERO, ExecutionRefused, Rejection, invalid, quantize, timestamp
from .ledger import InvariantCheck, PortfolioLedger, ReconciliationSummary, check_invariants
from .modes import ExecutionMode, LiveGate, require_simulated_mode
from .orders import (
    ExecutionReport,
    OrderIntent,
    OrderManager,
    OrderRecord,
    Side,
    TimeInForce,
    report_problems,
)
from .risk import KillSwitch, RiskContext, RiskDecision, RiskLimits, evaluate_order
from .simulator import (
    BarUsage,
    BorrowPolicy,
    MarketBar,
    SessionCalendar,
    SimulatorConfig,
    SymbolProfile,
    simulate_fill,
)


@dataclass(frozen=True)
class KillSwitchEvent:
    timestamp: str
    action: str  # "tripped" or "reset"
    detail: str
    equity: Decimal


@dataclass(frozen=True)
class PendingCancel:
    """A cancel that waits for the bar running at ``requested_at``."""

    order_id: str
    requested_at: str
    session_close: str  # no bar can still be running then
    reasons: tuple[Rejection, ...] = ()


@dataclass(frozen=True)
class Verification:
    """Every ledger identity plus the report chain and the orders against their fills."""

    checks: tuple[InvariantCheck, ...]

    @property
    def passed(self) -> bool:
        return all(check.passed for check in self.checks)


class PaperBroker:
    """Simulates; sends nothing. ``mode`` other than paper or shadow-live is refused."""

    def __init__(
        self,
        *,
        starting_cash: Decimal | int | float | str,
        profiles: Iterable[SymbolProfile],
        calendar: SessionCalendar,
        config: SimulatorConfig,
        limits: RiskLimits,
        mode: ExecutionMode | str = ExecutionMode.PAPER,
        live_gate: LiveGate | None = None,
        settlement_days: int = 1,
    ) -> None:
        self.mode = require_simulated_mode(mode, live_gate)
        self.calendar, self.config, self.limits = calendar, config, limits
        self.profiles: dict[str, SymbolProfile] = {}
        for profile in profiles:
            if profile.symbol in self.profiles:
                raise invalid(f"{profile.symbol!r} has two profiles")
            self.profiles[profile.symbol] = profile
        self.manager = OrderManager(self.mode)
        self.ledger = PortfolioLedger(starting_cash, calendar, settlement_days=settlement_days)
        self.marks = {name: p.reference_price for name, p in sorted(self.profiles.items())}
        self.kill_switch = KillSwitch(peak_equity=self.ledger.cash)
        self.kill_switch_events: list[KillSwitchEvent] = []
        self._clock = ""
        self._session_date: str | None = None
        self._session_equity = self.ledger.cash
        self._last_bar_end = ""
        self._pending_cancels: dict[str, PendingCancel] = {}

    # -- reading ---------------------------------------------------------------------------

    @property
    def reports(self) -> tuple[ExecutionReport, ...]:
        return self.manager.reports

    @property
    def equity(self) -> Decimal:
        return self.ledger.equity(self.marks)

    @property
    def pending_cancels(self) -> tuple[PendingCancel, ...]:
        """Cancels that wait for a bar; their orders are still open."""
        return tuple(self._pending_cancels.values())

    def reconcile(self) -> ReconciliationSummary:
        return self.ledger.summary(self.marks)

    def verify(self) -> Verification:
        fills = self.manager.fills
        problems = report_problems(self.reports)
        orders = self.manager.orders
        filled: dict[str, tuple[int, Decimal]] = {}
        for fill in fills:
            quantity, notional = filled.get(fill.order_id, (0, ZERO))
            filled[fill.order_id] = quantity + fill.quantity, notional + fill.notional
        wrong = [
            order.order_id
            for order in orders
            if (order.filled_quantity, order.filled_notional)
            != filled.get(order.order_id, (0, ZERO))
        ]
        last = {report.order_id: report for report in self.reports}
        stale = [o.order_id for o in orders if not _agrees(o, last.get(o.order_id))]
        stale += sorted(set(last) - {order.order_id for order in orders})
        opened = self.calendar.opened(self._clock)
        return Verification(
            (
                *check_invariants(
                    self.ledger,
                    fills,
                    self.marks,
                    settled_through="" if opened is None else opened.date,
                ),
                InvariantCheck(
                    "report_chain",
                    not problems,
                    Decimal(len(problems)),
                    problems[0] if problems else "sequence, digests and transitions hold",
                ),
                InvariantCheck(
                    "order_fills",
                    not wrong,
                    Decimal(len(wrong)),
                    f"{wrong[0]} differs"
                    if wrong
                    else "order quantity and notional == sums of its fills",
                ),
                InvariantCheck(
                    "order_reports",
                    not stale,
                    Decimal(len(stale)),
                    f"{stale[0]} differs" if stale else "each order == its last report",
                ),
            )
        )

    # -- events ----------------------------------------------------------------------------

    def submit(self, intent: OrderIntent) -> OrderRecord:
        """Check and accept or reject an order; the record says which and why. The same key with
        the same terms returns the record it already has; with other terms it is refused."""
        found = self.manager.existing(intent)
        if found is not None:
            return found
        self.advance(intent.submitted_at)
        # Decided before the order exists, so it is not counted among the open orders.
        quantity, notes, reasons = self._pre_trade(intent)
        order, _ = self.manager.submit(intent)
        if reasons:
            return self.manager.reject(order.order_id, intent.submitted_at, reasons)
        return self.manager.accept(
            order.order_id, intent.submitted_at, quantity=quantity, reasons=notes
        )

    def cancel(self, idempotency_key: str, at: str) -> OrderRecord:
        """Cancel an open order. One that already ended is refused. While a bar may be running the
        order stays open, and the record says so: see ``pending_cancels``. If that bar fills all of
        it, the cancel came too late and does nothing."""
        order = self.manager.by_key(idempotency_key)
        if order is None:
            raise ExecutionRefused("order_unknown", f"no order with key {idempotency_key!r}")
        self.advance(at)
        return self._cancel(self.manager.get(order.order_id), at)

    def on_bars(self, bars: Iterable[MarketBar]) -> None:
        """Process one interval: every bar has the same start and end, one per symbol. Intervals
        must not overlap, whatever their symbols. Open orders fill in the order they were
        accepted."""
        found = sorted(bars, key=lambda bar: bar.symbol)
        if not found:
            return
        start, end = found[0].start, found[0].end
        if any((bar.start, bar.end) != (start, end) for bar in found):
            raise invalid("bars given together must have the same start and end")
        if len({bar.symbol for bar in found}) != len(found):
            raise invalid("an interval has two bars for one symbol")
        if unknown := [bar.symbol for bar in found if bar.symbol not in self.profiles]:
            raise ExecutionRefused("symbol_unknown", f"no profile for {unknown[0]!r}")
        if end < self._clock:
            raise ExecutionRefused("time_not_monotonic", f"the bar from {start} came too late")
        if start < self._last_bar_end:
            raise ExecutionRefused(
                "bars_overlap",
                f"the bar of {found[0].symbol} from {start} to {end} overlaps the one that ended "
                f"at {self._last_bar_end}; all symbols must share the same bar intervals",
            )
        self._last_bar_end = end
        self.advance(max(start, self._clock))
        self._apply_cancels(lambda pending: pending.requested_at <= start)
        session = self.calendar.containing(start, end)
        if session is not None:
            for bar in found:
                self._fill_from(bar, session.date)
        # Every cancel left was asked for while this bar ran.
        self._apply_cancels(lambda pending: True, end)
        if session is not None:
            self.marks.update({bar.symbol: bar.close for bar in found if not bar.halted})
            self._observe(end)
        self.advance(end)

    def advance(self, at: str) -> None:
        """Move the clock: expire orders, settle cash and start the next session as needed."""
        if timestamp(at) < self._clock:
            raise ExecutionRefused("time_not_monotonic", f"{at} is before {self._clock}")
        self._clock = at
        self._apply_cancels(lambda pending: pending.session_close <= at)
        for order in self.manager.open_orders:
            if order.intent.time_in_force is TimeInForce.GTC:
                continue
            session = self.calendar.upcoming(order.intent.submitted_at)
            if session is not None and session.close <= at:
                self.manager.expire(
                    order.order_id,
                    session.close,
                    [Rejection("session_closed", "the order's session closed")],
                )
        if (opened := self.calendar.opened(at)) is not None:
            self.ledger.settle_through(opened.date)
        upcoming = self.calendar.upcoming(at)
        if upcoming is not None and upcoming.date != self._session_date:
            self._session_date, self._session_equity = upcoming.date, self.equity

    def trip_kill_switch(self, reason: str, at: str) -> None:
        """Stop by hand. New risk is refused at once. Open orders that would add risk are canceled
        as by ``cancel``: a bar that is running may fill them first."""
        self.advance(at)
        self._set_switch(self.kill_switch.trip(reason, at), at)

    def reset_kill_switch(self, approval_ref: str, at: str) -> None:
        """``approval_ref`` names the owner's approval. It is recorded, not checked."""
        self.advance(at)
        self.kill_switch = self.kill_switch.reset(self.equity, approval_ref)
        self.kill_switch_events.append(KillSwitchEvent(at, "reset", approval_ref, self.equity))

    # -- inside ----------------------------------------------------------------------------

    def _observe(self, at: str) -> None:
        self._set_switch(self.kill_switch.observe(self.equity, self.limits, at), at)

    def _set_switch(self, switch: KillSwitch, at: str) -> None:
        fired = switch.tripped and not self.kill_switch.tripped
        self.kill_switch = switch
        if not fired:
            return
        self.kill_switch_events.append(
            KillSwitchEvent(at, "tripped", str(switch.reason), self.equity)
        )
        note = Rejection("kill_switch_tripped", "canceled when the kill switch tripped", True)
        for order in self.manager.open_orders:
            if not order.intent.side.closing:
                self._cancel(order, at, (note,))

    def _cancel(
        self, order: OrderRecord, at: str, reasons: tuple[Rejection, ...] = ()
    ) -> OrderRecord:
        """Cancel now, or once the bar that may be running at ``at`` has filled the order."""
        session = self.calendar.upcoming(at)
        if order.status.terminal or session is None:
            return self.manager.cancel(order.order_id, at, reasons)
        # The earliest start of a bar still to come that this order could fill in.
        if max(session.open, self._last_bar_end, order.intent.submitted_at) >= at:
            return self.manager.cancel(order.order_id, at, reasons)
        # The first request stands.
        self._pending_cancels.setdefault(
            order.order_id, PendingCancel(order.order_id, at, session.close, reasons)
        )
        return order

    def _apply_cancels(self, due: Callable[[PendingCancel], bool], at: str | None = None) -> None:
        """Apply the waiting cancels that are ``due``, at ``at`` or else when asked for."""
        for pending in self.pending_cancels:
            if due(pending):
                del self._pending_cancels[pending.order_id]
                if not self.manager.get(pending.order_id).status.terminal:
                    self.manager.cancel(
                        pending.order_id, at or pending.requested_at, pending.reasons
                    )

    def _fill_from(self, bar: MarketBar, trade_date: str) -> None:
        usage = BarUsage()
        for order in self.manager.open_orders:
            if order.intent.symbol != bar.symbol or bar.start < order.intent.submitted_at:
                continue
            profile = self.profiles[bar.symbol]
            got = simulate_fill(order, bar, profile, self.config, self.calendar, usage)
            if got is not None:
                usage.notional += got.reference_price * got.quantity
                usage.quantity += got.quantity
                fill = self.manager.fill(
                    order.order_id,
                    bar.end,
                    quantity=got.quantity,
                    price=got.price,
                    reference_price=got.reference_price,
                    spread_cost=got.spread_cost,
                    impact_cost=got.impact_cost,
                    fee=self.config.fee(got.quantity, got.price * got.quantity),
                    participation=got.participation,
                    trade_date=trade_date,
                )
                self.ledger.apply(fill)
            left = self.manager.get(order.order_id)
            if left.intent.time_in_force is TimeInForce.IOC and not left.status.terminal:
                note = Rejection("ioc_remainder", "what the first bar did not fill has expired")
                self.manager.expire(order.order_id, bar.end, [note])

    def _pre_trade(
        self, intent: OrderIntent
    ) -> tuple[int, tuple[Rejection, ...], tuple[Rejection, ...]]:
        """The quantity to accept, notes on it, and the reasons to reject instead."""
        profile = self.profiles.get(intent.symbol)
        if profile is None:
            return 0, (), (Rejection("symbol_unknown", f"no profile for {intent.symbol!r}"),)
        if self.calendar.upcoming(intent.submitted_at) is None:
            return 0, (), (Rejection("no_session", "the calendar has no session left to trade in"),)
        if (problem := self._side_problem(intent)) is not None:
            return 0, (), (problem,)
        quantity, notes = intent.quantity, ()
        if intent.side is Side.SELL_SHORT:
            quantity, note = self._borrowable(intent, profile)
            if note is not None and quantity == 0:
                return 0, (), (note,)
            notes = () if note is None else (note,)
        decision = self._evaluate(intent, quantity)
        return quantity, notes, decision.rejections

    def _evaluate(self, intent: OrderIntent, quantity: int) -> RiskDecision:
        today = self._session_date or ""
        context = RiskContext(
            equity=self.equity,
            session_equity=self._session_equity,
            marks=self.marks,
            adv_usd={name: p.adv_usd for name, p in self.profiles.items()},
            kill_switch=self.kill_switch,
            positions=self.ledger.positions,
            open_orders=self.manager.open_orders,
            traded_today=self.ledger.traded_by_date.get(today, ZERO),
        )
        return evaluate_order(intent, quantity, context, self.limits)

    def _open_quantity(self, symbol: str, side: Side) -> int:
        return sum(
            order.leaves_quantity
            for order in self.manager.open_orders
            if order.intent.symbol == symbol and order.intent.side is side
        )

    def _side_problem(self, intent: OrderIntent) -> Rejection | None:
        """Keep a name on one side of zero, counting its open orders."""
        symbol, side = intent.symbol, intent.side
        held = self.ledger.positions.get(symbol, 0)
        if side.closing:
            left = max(0, -held * side.sign) - self._open_quantity(symbol, side)
            if intent.quantity > left:
                return Rejection(
                    "position_insufficient",
                    f"{side} of {intent.quantity} {symbol}, but only {left} can be closed",
                )
            return None
        other = Side.SELL_SHORT if side is Side.BUY else Side.BUY
        if held * side.sign < 0 or self._open_quantity(symbol, other):
            return Rejection(
                "position_side_mismatch",
                f"{side} of {symbol} against an opposite position or open order; close that first",
            )
        return None

    def _borrowable(
        self, intent: OrderIntent, profile: SymbolProfile
    ) -> tuple[int, Rejection | None]:
        symbol, asked = intent.symbol, intent.quantity
        if not profile.locatable:
            return 0, Rejection("short_not_locatable", f"no locate for {symbol}")
        used = max(0, -self.ledger.positions.get(symbol, 0))
        left = max(0, profile.borrow_shares - used - self._open_quantity(symbol, Side.SELL_SHORT))
        if asked <= left:
            return asked, None
        sized = left if self.config.borrow_policy is BorrowPolicy.SIZE_DOWN else 0
        return sized, Rejection(
            "borrow_sized_down" if sized else "borrow_insufficient",
            f"{asked} {symbol} asked and {left} left to borrow",
            limit="borrow_shares",
            observed=quantize(Decimal(asked)),
            allowed=quantize(Decimal(left)),
        )


def _agrees(order: OrderRecord, report: ExecutionReport | None) -> bool:
    """Whether ``report``, the order's last, says what its record says."""
    return report is not None and (
        order.last_sequence,
        order.intent.idempotency_key,
        order.status,
        order.accepted_quantity,
        order.filled_quantity,
        order.leaves_quantity,
        order.average_price,
        order.reasons,
    ) == (
        report.sequence,
        report.idempotency_key,
        report.status,
        report.accepted_quantity,
        report.cumulative_quantity,
        report.leaves_quantity,
        report.average_price,
        report.reasons,
    )


def run_events(
    broker: PaperBroker,
    *,
    orders: Iterable[OrderIntent] = (),
    bars: Iterable[MarketBar] = (),
    cancels: Iterable[tuple[str, str]] = (),
    end: str | None = None,
) -> list[dict[str, Any]]:
    """Feed everything in time order, then move the clock to ``end`` (by default the last
    session's close). At one instant bars that ended come first, then cancels, then orders;
    otherwise the given order holds. ``cancels`` are ``(idempotency_key, time)``. Returns the
    requests that got no order record of their own, with their codes."""
    intervals: dict[tuple[str, str], list[MarketBar]] = {}
    for bar in bars:
        intervals.setdefault((bar.end, bar.start), []).append(bar)
    events: list[tuple[str, int, Any]] = [(key[0], 0, intervals[key]) for key in sorted(intervals)]
    events += [(timestamp(at), 1, key) for key, at in cancels]
    events += [(intent.submitted_at, 2, intent) for intent in orders]
    refused = []
    for at, kind, event in sorted(events, key=lambda item: item[:2]):
        if kind == 0:
            broker.on_bars(event)
            continue
        try:
            if kind == 1:
                broker.cancel(event, at)
            else:
                broker.submit(event)
        except ExecutionRefused as error:
            refused.append(
                {
                    "request": "cancel" if kind == 1 else "submit",
                    "idempotency_key": event if kind == 1 else event.idempotency_key,
                    "timestamp": at,
                    "rejection": error.rejection,
                }
            )
    last = max(broker.calendar.sessions[-1].close, broker._clock)
    broker.advance(last if end is None else end)
    return refused
