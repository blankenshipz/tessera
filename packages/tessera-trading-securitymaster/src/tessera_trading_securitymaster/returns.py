"""``final_return(security, as_of)``: what a holder ended up with, under a pinned policy.

Only rows knowable at ``as_of`` are read (the master is rebuilt from ``as_of`` views), so a
merger term, filing or owner decision recorded later can never change an earlier answer.
The answer carries the ``policy_ref`` it used and ``inputs_known_at``, the latest
``known_at`` among the facts it used (never later than ``as_of``).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tessera_control.dated_rows import DatedRowLog

from ._scope import later
from .master import FAR_FUTURE, Security, SecurityMaster
from .policy import FinalReturnPolicy

# (security, day, as_of) -> close on that day, or None.
PriceLookup = Callable[[Security, str, str | None], float | None]


class HistoricalDataPrices:
    """Closes from the historicaldata archive log (raw daily ``close``, dimension ``1d``)."""

    def __init__(self, log: DatedRowLog | None):
        self.log = log

    def __call__(self, security: Security, day: str, as_of: str | None) -> float | None:
        if self.log is None:
            return None
        for lc in reversed(security.lifecycles):
            # A piece of a split vendor file reads only its own days: never a close from the
            # other security that shares the file.
            if not lc.covers_prices_on(day):
                continue
            row = self.log.visible(
                (lc.source_entity, "close", f"{day}T00:00:00Z", "1d"), at=as_of or FAR_FUTURE
            )
            if row is not None and not row.retracted and isinstance(row.value, int | float):
                return float(row.value)
        return None


def _no_prices(security: Security, day: str, as_of: str | None) -> float | None:
    return None


def final_return(
    master: SecurityMaster,
    sid: str,
    *,
    policy: FinalReturnPolicy,
    prices: PriceLookup = _no_prices,
) -> dict[str, Any]:
    security = master.get(sid)
    terminal = security.terminal
    base: dict[str, Any] = {
        "security_id": sid,
        "as_of": master.as_of,
        "policy_ref": policy.ref,
    }
    if terminal is None:
        return base | {
            "status": "listed",
            "final_return": None,
            "basis": None,
            "needs_review": False,
            "inputs_known_at": security.known_at,
        }
    details = terminal.details
    reason = details["reason"]
    last_close = details.get("last_close")
    known = terminal.known_at
    out = base | {
        "reason": reason,
        "end_date": terminal.day,
        "last_trade_date": details.get("last_trade_date"),
        "last_close": last_close,
        "cites": list(terminal.cites),
        "delisting_confidence": terminal.confidence,
    }
    review = terminal.needs_review
    notes = list(terminal.notes)

    def done(value: float | None, basis: str, status: str = "final", **extra: Any):
        return (
            out
            | extra
            | {
                "status": "needs_review" if (review and status == "final") else status,
                "final_return": value,
                "basis": basis,
                "needs_review": review or status == "needs_review",
                "notes": notes,
                "inputs_known_at": known,
            }
        )

    final_price = details.get("final_price")
    if isinstance(final_price, int | float) and isinstance(last_close, int | float) and last_close:
        known = later(known, terminal.known_at)
        return done(final_price / last_close - 1.0, "owner_final_price")
    if reason == "exchange_move":
        return done(None, "not_terminal", status="continuing")
    if not isinstance(last_close, int | float) or last_close <= 0:
        notes.append("no_last_close")
        if reason == "acquired":
            return done(None, "no_last_close", status="needs_review")
    if reason == "acquired":
        merger = next((e for e in security.events if e.kind == "merger"), None)
        terms_ok = merger is not None and (not merger.needs_review or merger.confidence == "owner")
        if merger is not None:
            known = later(known, merger.known_at)
            out["cites"] = sorted(set(out["cites"]) | set(merger.cites))
        consideration = details.get("consideration", "unknown")
        cash = details.get("cash_per_share")
        ratio = details.get("exchange_ratio")
        if not terms_ok and policy.require_high_confidence_terms:
            notes.append("terms_not_confident")
            return done(
                policy.acquired_terms_unknown_return,
                "assumed_acquired_terms_unknown",
                status="assumed",
            )
        if consideration == "cash" and isinstance(cash, int | float):
            return done(cash / last_close - 1.0, "deal_cash", cash_per_share=cash)
        if consideration in ("stock", "mixed") and isinstance(ratio, int | float):
            acquirer_id = details.get("acquirer_security")
            acquirer = master.securities.get(acquirer_id) if acquirer_id else None
            if acquirer is None:
                notes.append("acquirer_unresolved")
                return done(None, "deal_stock_acquirer_unresolved", status="needs_review")
            price = prices(acquirer, terminal.day, master.as_of)
            if price is None:
                notes.append("acquirer_price_unavailable")
                return done(
                    None,
                    "deal_stock_price_unavailable",
                    status="needs_review",
                    acquirer_security=acquirer_id,
                )
            value = ratio * price + (
                cash if consideration == "mixed" and isinstance(cash, int | float) else 0.0
            )
            if consideration == "mixed" and not isinstance(cash, int | float):
                notes.append("mixed_without_cash_leg")
                return done(None, "deal_mixed_incomplete", status="needs_review")
            return done(
                value / last_close - 1.0,
                f"deal_{consideration}",
                acquirer_security=acquirer_id,
                acquirer_close=price,
                exchange_ratio=ratio,
                cash_per_share=cash,
            )
        notes.append("terms_unknown")
        return done(
            policy.acquired_terms_unknown_return, "assumed_acquired_terms_unknown", status="assumed"
        )
    if reason == "bankruptcy_or_for_cause":
        value = policy.performance_return
        if (
            policy.nasdaq_performance_return is not None
            and "nasdaq" in str(details.get("exchange", "")).lower()
        ):
            value = policy.nasdaq_performance_return
        return done(value, "assumed_performance", status="assumed")
    if reason == "voluntary":
        return done(policy.voluntary_return, "assumed_voluntary", status="assumed")
    return done(policy.unknown_return, "assumed_unknown", status="assumed")
