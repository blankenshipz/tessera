"""The fill model: what one order gets from one market bar. Pure functions, no randomness.

An order can fill only in a bar that starts at or after its submission, inside a session, while
the name is not halted. The bar's open is the mid. A marketable order pays half the spread plus

``linear_coeff * sigma * participation + impact_coeff * sigma * sqrt(participation)``

where ``participation`` is the dollars traded in that name in that bar, this fill included, over
``adv_usd``. The square-root term is ``tessera_trading_book.impact_bps``. A limit order never
fills past its limit: it is cut to the size whose price still meets it, which can be nothing. If the
open's quote does not reach the limit but the bar trades through it by half the spread, it rests
and fills at the limit with no impact. Quantity is capped per bar by ADV participation and by a
share of bar volume.
"""

from __future__ import annotations

import bisect
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from enum import StrEnum

from tessera_trading_book import impact_bps

from ._common import (
    BPS,
    MAX_PRICE,
    ZERO,
    decimal,
    invalid,
    quantize,
    shares,
    text,
    timestamp,
)
from ._common import day as check_day
from .orders import OrderRecord


class BorrowPolicy(StrEnum):
    """What happens to a short sale larger than the shares left to borrow."""

    REJECT = "reject"
    SIZE_DOWN = "size_down"


@dataclass(frozen=True)
class SymbolProfile:
    """A name's fixed inputs. ``sigma`` is its return volatility over the trading horizon as a
    fraction and ``adv_usd`` its average daily dollar volume, as in ``tessera-trading-book``.
    ``reference_price`` marks the name until its first bar. Shorting needs both a locate and
    ``borrow_shares``, the most shares the account may be short; the default is neither."""

    symbol: str
    adv_usd: Decimal
    sigma: Decimal
    reference_price: Decimal
    spread_bps: Decimal | None = None  # overrides the config's
    locatable: bool = False
    borrow_shares: int = 0

    def __post_init__(self) -> None:
        text(self.symbol, "symbol")
        _set(self, "adv_usd", above=0)
        _set(self, "sigma", low=0, high=10)
        _set(self, "reference_price", above=0, high=MAX_PRICE)
        if self.spread_bps is not None:
            _set(self, "spread_bps", low=0, high=10_000)
        if type(self.locatable) is not bool:
            raise invalid("locatable must be true or false")
        shares(self.borrow_shares, "borrow_shares")


@dataclass(frozen=True)
class SimulatorConfig:
    """``spread_bps`` is the full bid-ask spread. ``max_participation`` caps one bar's traded
    dollars in a name as a fraction of ``adv_usd``, and ``max_volume_share`` its shares as a
    fraction of the bar's volume; all orders in the name share both. The coefficients are inputs:
    nothing here estimates them."""

    spread_bps: Decimal
    impact_coeff: Decimal
    max_participation: Decimal
    linear_coeff: Decimal = ZERO
    max_volume_share: Decimal = Decimal(1)
    fee_bps_per_side: Decimal = ZERO
    fee_per_share: Decimal = ZERO
    borrow_policy: BorrowPolicy = BorrowPolicy.REJECT

    def __post_init__(self) -> None:
        _set(self, "spread_bps", low=0, high=10_000)
        _set(self, "impact_coeff", low=0, high=1_000)
        _set(self, "linear_coeff", low=0, high=1_000)
        _set(self, "max_participation", above=0, high=1)
        _set(self, "max_volume_share", above=0, high=1)
        _set(self, "fee_bps_per_side", low=0, high=10_000)
        _set(self, "fee_per_share", low=0, high=1_000)
        try:
            object.__setattr__(self, "borrow_policy", BorrowPolicy(self.borrow_policy))
        except ValueError:
            raise invalid("borrow_policy must be reject or size_down") from None

    def fee(self, quantity: int, notional: Decimal) -> Decimal:
        return quantize(notional * self.fee_bps_per_side / BPS + self.fee_per_share * quantity)


@dataclass(frozen=True)
class MarketBar:
    """One name's prices (mids) and share volume from ``start`` to ``end``."""

    symbol: str
    start: str
    end: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    halted: bool = False

    def __post_init__(self) -> None:
        text(self.symbol, "symbol")
        if timestamp(self.start, "start") >= timestamp(self.end, "end"):
            raise invalid("a bar must end after it starts")
        for name in ("open", "high", "low", "close"):
            _set(self, name, above=0, high=MAX_PRICE)
        if not self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high:
            raise invalid("a bar's open and close must lie between its low and high")
        if type(self.volume) is not int or not 0 <= self.volume <= 10**12:
            raise invalid("volume must be a whole number, not negative")
        if type(self.halted) is not bool:
            raise invalid("halted must be true or false")


@dataclass(frozen=True)
class Session:
    """One trading session. ``date`` is the exchange's date; the times are UTC."""

    date: str
    open: str
    close: str

    def __post_init__(self) -> None:
        check_day(self.date)
        if timestamp(self.open, "open") >= timestamp(self.close, "close"):
            raise invalid("a session must close after it opens")


class SessionCalendar:
    """The sessions the caller names, in order. A time outside all of them is a closed market."""

    def __init__(self, sessions: Iterable[Session]) -> None:
        self.sessions = tuple(sessions)
        if not self.sessions:
            raise invalid("a calendar needs at least one session")
        for earlier, later in zip(self.sessions, self.sessions[1:], strict=False):
            if earlier.date >= later.date or earlier.close > later.open:
                raise invalid("sessions must be in order and must not overlap")
        self._dates = [session.date for session in self.sessions]
        self._closes = [session.close for session in self.sessions]
        self._opens = [session.open for session in self.sessions]

    def upcoming(self, at: str) -> Session | None:
        """The session open at ``at``, else the next one; None after the last close."""
        index = bisect.bisect_right(self._closes, at)
        return self.sessions[index] if index < len(self.sessions) else None

    def opened(self, at: str) -> Session | None:
        """The latest session that has opened by ``at``."""
        index = bisect.bisect_right(self._opens, at)
        return self.sessions[index - 1] if index else None

    def containing(self, start: str, end: str) -> Session | None:
        """The session a bar lies wholly inside."""
        session = self.upcoming(start)
        inside = session is not None and session.open <= start and end <= session.close
        return session if inside else None

    def settlement_date(self, trade_date: str, days: int = 1) -> str:
        """The ``days``-th session after ``trade_date``. Past the calendar's end it counts
        weekdays, which knows no holidays."""
        later = self._dates[bisect.bisect_right(self._dates, trade_date) :]
        if days <= len(later):
            return later[days - 1] if days else trade_date
        found = date.fromisoformat(later[-1] if later else trade_date)
        for _ in range(days - len(later)):
            found += timedelta(days=1)
            while found.weekday() >= 5:
                found += timedelta(days=1)
        return found.isoformat()


@dataclass
class BarUsage:
    """What a bar already gave to earlier orders in the same name."""

    notional: Decimal = ZERO  # at reference prices
    quantity: int = 0


@dataclass(frozen=True)
class SimulatedFill:
    quantity: int
    price: Decimal
    reference_price: Decimal
    spread_cost: Decimal
    impact_cost: Decimal
    participation: Decimal


def simulate_fill(
    order: OrderRecord,
    bar: MarketBar,
    profile: SymbolProfile,
    config: SimulatorConfig,
    calendar: SessionCalendar,
    usage: BarUsage | None = None,
) -> SimulatedFill | None:
    """What ``order`` gets from ``bar``, or None. Changes nothing: the caller updates ``usage``."""
    intent = order.intent
    if not intent.symbol == bar.symbol == profile.symbol:
        raise invalid("the order, bar and profile must be for the same symbol")
    if (
        order.leaves_quantity <= 0
        or bar.halted
        or bar.start < intent.submitted_at
        or calendar.containing(bar.start, bar.end) is None
    ):
        return None
    usage = usage or BarUsage()
    sign, limit = intent.side.sign, intent.limit_price
    spread = config.spread_bps if profile.spread_bps is None else profile.spread_bps
    half = spread / 2 / BPS
    volume_left = int(config.max_volume_share * bar.volume) - usage.quantity

    def capacity(reference: Decimal) -> int:
        room = config.max_participation * profile.adv_usd - usage.notional
        return max(0, min(order.leaves_quantity, volume_left, int(room // reference)))

    def rate(quantity: int, reference: Decimal) -> Decimal:
        return (usage.notional + quantity * reference) / profile.adv_usd

    def price_for(quantity: int) -> Decimal:
        """All-in price of ``quantity`` at the open, rounded against the order."""
        used, sigma = float(rate(quantity, bar.open)), float(profile.sigma)
        bps = float(config.linear_coeff) * sigma * used * float(BPS)
        bps += impact_bps(used, sigma, float(config.impact_coeff))
        moved = bar.open * (1 + sign * (half + Decimal(repr(bps)) / BPS))
        return quantize(moved, ROUND_UP if sign > 0 else ROUND_DOWN)

    def acceptable(quantity: int) -> bool:
        price = price_for(quantity)
        return price > 0 and (limit is None or (price - limit) * sign <= 0)

    # The price only worsens with size, so the acceptable sizes are 1..n for some n.
    low, high = 0, capacity(bar.open)
    while low < high:
        middle = (low + high + 1) // 2
        low, high = (middle, high) if acceptable(middle) else (low, middle - 1)
    if low:
        price = price_for(low)
        slippage = abs(price - bar.open) * low
        spread_cost = min(slippage, quantize(bar.open * half * low, ROUND_DOWN))
        return SimulatedFill(
            low,
            price,
            bar.open,
            spread_cost,
            slippage - spread_cost,
            quantize(rate(low, bar.open)),
        )
    if limit is None:
        return None
    if (bar.open * (1 + sign * half) - limit) * sign <= 0:
        return None  # marketable at the quote, but impact takes even one share past the limit
    # Resting: the far side of the spread has to come to the limit.
    reached = bar.low * (1 + half) <= limit if sign > 0 else bar.high * (1 - half) >= limit
    if not reached or half >= 1:
        return None
    reference = quantize(limit / (1 + sign * half))
    if reference <= 0 or not (quantity := capacity(reference)):
        return None
    cost = abs(limit - reference) * quantity
    return SimulatedFill(
        quantity, limit, reference, cost, ZERO, quantize(rate(quantity, reference))
    )


def _set(target: object, name: str, **bounds: Decimal | int) -> None:
    object.__setattr__(target, name, decimal(getattr(target, name), name, **bounds))
