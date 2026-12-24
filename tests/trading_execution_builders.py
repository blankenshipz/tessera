"""Synthetic inputs shared by the execution tests. Every name, price and volume is invented."""

import sys
from decimal import Decimal as D
from pathlib import Path

# Importing this module makes the package and the two it needs importable from a plain checkout.
PACKAGES = Path(__file__).resolve().parents[1] / "packages"
for _name in ("tessera-trading", "tessera-trading-book", "tessera-trading-execution"):
    if (_path := str(PACKAGES / _name / "src")) not in sys.path:
        sys.path.insert(0, _path)

from tessera_trading_execution import (  # noqa: E402
    MarketBar,
    OrderIntent,
    PaperBroker,
    RiskLimits,
    Session,
    SessionCalendar,
    SimulatorConfig,
    SymbolProfile,
)

DAYS = ("2030-01-02", "2030-01-03", "2030-01-04", "2030-01-07")
PRE = "14:00:00"
SLOTS = (("14:30:00", "16:30:00"), ("16:30:00", "18:30:00"), ("18:30:00", "21:00:00"))


def at(day: int, clock: str = PRE) -> str:
    return f"{DAYS[day]}T{clock}Z"


def calendar() -> SessionCalendar:
    return SessionCalendar([Session(d, f"{d}T14:30:00Z", f"{d}T21:00:00Z") for d in DAYS])


def bar(day=0, slot=0, symbol="SYNA", price=100, *, low=None, high=None, close=None, **changes):
    start, end = SLOTS[slot]
    close = price if close is None else close
    fields = {
        "open": price,
        "high": max(D(str(price)), D(str(close))) if high is None else high,
        "low": min(D(str(price)), D(str(close))) if low is None else low,
        "close": close,
        "volume": 10**7,
    }
    return MarketBar(symbol, at(day, start), at(day, end), **{**fields, **changes})


def profile(symbol="SYNA", **changes) -> SymbolProfile:
    fields = {"adv_usd": 10**8, "sigma": "0.02", "reference_price": 100}
    return SymbolProfile(symbol, **{**fields, **changes})


def config(**changes) -> SimulatorConfig:
    """No cost and no cap unless asked for."""
    fields = {"spread_bps": 0, "impact_coeff": 0, "max_participation": 1}
    return SimulatorConfig(**{**fields, **changes})


def order(key="k1", side="buy", quantity=100, submitted_at=None, symbol="SYNA", **changes):
    if "limit_price" in changes:
        changes.setdefault("order_type", "limit")
        changes["limit_price"] = D(str(changes["limit_price"]))
    return OrderIntent(key, symbol, side, quantity, submitted_at or at(0), **changes)


def broker(*profiles, cash=1_000_000, limits=None, settlement_days=1, mode="paper", **costs):
    return PaperBroker(
        starting_cash=cash,
        profiles=profiles or [profile()],
        calendar=calendar(),
        config=config(**costs),
        limits=RiskLimits(**(limits or {})),
        settlement_days=settlement_days,
        mode=mode,
    )


def codes(record) -> list[str]:
    return [reason.code for reason in record.reasons]
