"""Pre-trade limits and the drawdown kill switch.

:func:`evaluate_order` returns every limit an order breaks, always in the same order. A value
equal to its limit passes. Exposures assume the worst case for open orders: those that add
exposure are counted as filled and those that reduce it are not.

Closing orders (``sell``, ``buy_to_cover``) can only shrink a position, so exposure limits and
the kill switch never block them. The order-size limits always apply. The turnover cap applies to
closing orders too, except while the kill switch is tripped, so a stopped book can be unwound.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from decimal import ROUND_UP, Decimal

from tessera_trading.turnover import TurnoverConvention

from ._common import QUANTUM, ZERO, Rejection, decimal, invalid, quantize, text
from .orders import OrderIntent, OrderRecord

KILL_SWITCH = "kill_switch_tripped"
EQUITY_NOT_POSITIVE = "equity_not_positive"
MAX_ORDER_NOTIONAL = "max_order_notional_exceeded"
MAX_ORDER_PARTICIPATION = "max_order_participation_exceeded"
MAX_POSITION_WEIGHT = "max_position_weight_exceeded"
MAX_GROSS = "max_gross_exceeded"
MAX_NET = "max_net_exceeded"
MAX_DAILY_TURNOVER = "max_daily_turnover_exceeded"
# The order in which reasons are reported.
RISK_CODES = (
    KILL_SWITCH,
    EQUITY_NOT_POSITIVE,
    MAX_ORDER_NOTIONAL,
    MAX_ORDER_PARTICIPATION,
    MAX_POSITION_WEIGHT,
    MAX_GROSS,
    MAX_NET,
    MAX_DAILY_TURNOVER,
)


@dataclass(frozen=True)
class RiskLimits:
    """Each limit is optional and none has a default value. ``max_position_weight``,
    ``max_gross`` and ``max_net`` are fractions of equity; ``max_net`` bounds the net either way.
    ``max_daily_turnover`` is a fraction of the equity at the start of the session, counted in
    ``turnover_convention`` (half-sum halves the traded dollars). ``max_order_participation`` is
    order dollars over ``adv_usd``. The switch trips when the drawdown is above
    ``max_drawdown``."""

    max_gross: Decimal | None = None
    max_net: Decimal | None = None
    max_position_weight: Decimal | None = None
    max_daily_turnover: Decimal | None = None
    max_order_notional: Decimal | None = None
    max_order_participation: Decimal | None = None
    max_drawdown: Decimal | None = None
    turnover_convention: TurnoverConvention = TurnoverConvention.HALF_SUM

    def __post_init__(self) -> None:
        for name in (
            "max_gross",
            "max_net",
            "max_position_weight",
            "max_daily_turnover",
            "max_order_notional",
            "max_order_participation",
            "max_drawdown",
        ):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, decimal(value, name, low=0))
        if self.max_drawdown is not None and self.max_drawdown > 1:
            raise invalid("max_drawdown must be at most 1")
        try:
            convention = TurnoverConvention(self.turnover_convention)
        except ValueError:
            raise invalid("turnover_convention must be half_sum or sum_abs") from None
        object.__setattr__(self, "turnover_convention", convention)


@dataclass(frozen=True)
class KillSwitch:
    """Latched: once tripped it stays so until :meth:`reset`, even if equity recovers."""

    peak_equity: Decimal
    tripped: bool = False
    reason: str | None = None
    tripped_at: str | None = None

    def observe(self, equity: Decimal, limits: RiskLimits, at: str) -> KillSwitch:
        """Move the peak, and trip when equity is too far under it."""
        seen = replace(self, peak_equity=max(self.peak_equity, equity))
        if self.tripped or limits.max_drawdown is None:
            return seen
        floor = seen.peak_equity * (1 - limits.max_drawdown)
        return seen.trip("max_drawdown", at) if equity < floor else seen

    def trip(self, reason: str, at: str) -> KillSwitch:
        if self.tripped:
            return self
        return replace(self, tripped=True, reason=text(reason, "reason"), tripped_at=at)

    def reset(self, equity: Decimal, approval_ref: str) -> KillSwitch:
        """A fresh switch whose peak is today's equity. ``approval_ref`` names the owner's
        approval; it is required but not checked, so check it before calling."""
        text(approval_ref, "approval_ref")
        return KillSwitch(peak_equity=equity)


@dataclass(frozen=True)
class RiskContext:
    """The portfolio an order is checked against. ``traded_today`` is dollars bought plus sold
    in the session and ``session_equity`` the equity it started with."""

    equity: Decimal
    session_equity: Decimal
    marks: Mapping[str, Decimal]
    adv_usd: Mapping[str, Decimal]
    kill_switch: KillSwitch
    positions: Mapping[str, int] = field(default_factory=dict)
    open_orders: Sequence[OrderRecord] = ()
    traded_today: Decimal = ZERO


@dataclass(frozen=True)
class RiskDecision:
    rejections: tuple[Rejection, ...]

    @property
    def allowed(self) -> bool:
        return not self.rejections

    @property
    def requires_escalation(self) -> bool:
        return any(rejection.requires_escalation for rejection in self.rejections)


def order_price(intent: OrderIntent, marks: Mapping[str, Decimal]) -> Decimal:
    """The price limits are checked at: the mark, or the limit price when that is higher."""
    mark = marks[intent.symbol]
    return mark if intent.limit_price is None else max(mark, intent.limit_price)


def evaluate_order(
    intent: OrderIntent, quantity: int, context: RiskContext, limits: RiskLimits
) -> RiskDecision:
    """Check ``quantity`` shares of ``intent``, which may be fewer than it asked for."""
    found: dict[str, Rejection] = {}
    notional = quantity * order_price(intent, context.marks)
    closing, equity = intent.side.closing, context.equity

    def limit_check(
        code: str, name: str, value: Decimal, base: Decimal, subject: str, escalate: bool = True
    ) -> None:
        """Refuse when ``value`` is over ``limit * base``."""
        allowed = getattr(limits, name)
        if allowed is None or value <= allowed * base:
            return
        # Rounded away from the limit, so that the smallest breach still shows as one.
        observed = max(quantize(value / base, ROUND_UP), allowed + QUANTUM)
        found[code] = Rejection(
            code,
            f"{subject} would be {observed}, over the {name} limit of {allowed}",
            escalate,
            name,
            observed,
            allowed,
        )

    if context.kill_switch.tripped and not closing:
        found[KILL_SWITCH] = Rejection(
            KILL_SWITCH,
            f"the kill switch is tripped ({context.kill_switch.reason}); only orders that close "
            "a position are allowed until an owner resets it",
            True,
            "max_drawdown" if context.kill_switch.reason == "max_drawdown" else None,
        )
    one = Decimal(1)
    limit_check(MAX_ORDER_NOTIONAL, "max_order_notional", notional, one, "order notional")
    limit_check(
        MAX_ORDER_PARTICIPATION,
        "max_order_participation",
        notional,
        context.adv_usd[intent.symbol],
        "order participation of ADV",
    )
    # A turnover cap has no meaning on a session that started with nothing, so it blocks too.
    no_base = limits.max_daily_turnover is not None and context.session_equity <= 0
    if not closing and (equity <= 0 or no_base):
        found[EQUITY_NOT_POSITIVE] = Rejection(
            EQUITY_NOT_POSITIVE,
            "equity is, or began the session, at zero or less; nothing can be opened",
            True,
        )
    elif not closing:
        values = {n: q * context.marks[n] for n, q in context.positions.items()}
        opening = {name: abs(value) for name, value in values.items()}
        opening[intent.symbol] = opening.get(intent.symbol, ZERO) + notional
        # Open orders that would push the net the same way as this one.
        net = sum(values.values(), ZERO) * intent.side.sign + notional
        for order in context.open_orders:
            pending = order.leaves_quantity * order_price(order.intent, context.marks)
            if not order.intent.side.closing:
                name = order.intent.symbol
                opening[name] = opening.get(name, ZERO) + pending
            if order.intent.side.sign == intent.side.sign:
                net += pending
        limit_check(
            MAX_POSITION_WEIGHT,
            "max_position_weight",
            opening[intent.symbol],
            equity,
            f"the weight of {intent.symbol}",
        )
        limit_check(MAX_GROSS, "max_gross", sum(opening.values(), ZERO), equity, "gross exposure")
        limit_check(MAX_NET, "max_net", net, equity, "net exposure")
    if not (closing and context.kill_switch.tripped):
        traded = context.traded_today + notional
        for order in context.open_orders:
            traded += order.leaves_quantity * order_price(order.intent, context.marks)
        if limits.turnover_convention is TurnoverConvention.HALF_SUM:
            traded /= 2
        if context.session_equity > 0:
            limit_check(
                MAX_DAILY_TURNOVER,
                "max_daily_turnover",
                traded,
                context.session_equity,
                "session turnover",
            )
    return RiskDecision(tuple(found[code] for code in RISK_CODES if code in found))
