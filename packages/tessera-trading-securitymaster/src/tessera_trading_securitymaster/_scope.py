"""Trading scope, identifiers and the small shared vocabulary of the security master.

The security master belongs to the Trading platform: every way in (connectors, the service,
the API router, MCP tools, the CLI) refuses unless the ``trading`` research module is
registered on the instance, the same rule as the historicaldata wrappers.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, date, datetime
from typing import Any

from tessera_control.connector_kit import ConnectorError

TRADING_MODULE_ID = "tessera.trading"
MODULE_SCOPE = "trading"
# Derived from licensed vendor files: never public.
DATA_CLASS = "private_derived"
LICENCE_LABEL = "secmaster-experimental"

VENDOR_CONNECTOR_ID = "trading.secmaster.vendor"
EDGAR_CONNECTOR_ID = "trading.secmaster.edgar"
REVIEW_CONNECTOR_ID = "trading.secmaster.review"
MASTER_CONNECTOR_ID = "trading.secmaster.master"
CONNECTOR_IDS = (VENDOR_CONNECTOR_ID, EDGAR_CONNECTOR_ID, REVIEW_CONNECTOR_ID, MASTER_CONNECTOR_ID)

SECURITY_PREFIX = "sm_"
_SECURITY_ID = re.compile(r"^sm_[0-9a-f]{16}$")
_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")

# Why a listing ended (closed vocabulary).
REASONS = ("acquired", "bankruptcy_or_for_cause", "voluntary", "exchange_move", "unknown")
# How an acquisition was paid for.
CONSIDERATIONS = ("cash", "stock", "mixed", "unknown")
CONFIDENCES = ("high", "medium", "low")
EVENT_KINDS = (
    "listing",
    "ticker_change",
    "merger",
    "spinoff",
    "delisting",
    "deregistration",
    "bankruptcy",
    "delisting_notice",
    "exchange_move",
)


class ScopeError(ConnectorError):
    """The trading module is not enabled here."""


def trading_scope_problem() -> str | None:
    """Why the security master may not run here, or None inside the trading scope."""
    try:
        from tessera_control.trading_plugins import trading_enabled
    except Exception:  # noqa: BLE001 - a broken control plane is out of scope too
        return "the Tessera research module registry is unavailable"
    if not trading_enabled():  # the one registry check, owned by core's plugin hooks
        return (
            "the security master runs only in the trading platform scope: "
            "the trading module is not enabled on this instance"
        )
    return None


def require_trading_scope() -> None:
    problem = trading_scope_problem()
    if problem is not None:
        raise ScopeError(problem)


def security_id(anchor: str) -> str:
    """A stable internal id from a listing anchor ``SYMBOL:YYYY-MM-DD`` (first symbol, first
    day). Two companies that reuse one symbol at different times get different ids."""
    return SECURITY_PREFIX + hashlib.sha256(f"secmaster-v1|{anchor}".encode()).hexdigest()[:16]


def check_security_id(value: str) -> str:
    if not isinstance(value, str) or not _SECURITY_ID.match(value):
        raise ValueError("a security id looks like sm_ followed by 16 hex digits")
    return value


def day(text: str, where: str = "date") -> str:
    if not isinstance(text, str) or not _DATE.match(text):
        raise ConnectorError(f"{where}: {text!r} is not YYYY-MM-DD")
    try:
        date.fromisoformat(text)
    except ValueError:
        raise ConnectorError(f"{where}: {text!r} is not a real date") from None
    return text


def day_time(text: str) -> str:
    """The dated-row ``event_time`` for a calendar day."""
    return f"{day(text)}T00:00:00Z"


def event_day(event_time: str) -> str:
    return event_time[:10]


def canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(payload: Any) -> str:
    return hashlib.sha256(canonical(payload).encode("utf-8")).hexdigest()


def utc_text(instant: datetime) -> str:
    return instant.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def later(a: str | None, b: str | None) -> str | None:
    """The later of two UTC ``...Z`` texts (same format sorts lexically)."""
    if a is None:
        return b
    if b is None:
        return a
    return max(a, b)
