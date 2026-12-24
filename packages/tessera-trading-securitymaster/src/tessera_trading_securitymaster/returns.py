"""``final_return(security, as_of)``: what a holder ended up with, under a pinned policy.

Only rows knowable at ``as_of`` are read (the master is rebuilt from ``as_of`` views), so a
merger term, filing or owner decision recorded later can never change an earlier answer.
The answer carries the ``policy_ref`` it used and ``inputs_known_at``, the latest
``known_at`` among the facts it used, an acquirer's close included (never later than ``as_of``).

A deal return beyond ``terms.MAX_PLAUSIBLE_DEAL_RETURN`` is withheld for review unless the
owner's resolution of the merger states every term the return uses (``_owner_stated``).
The acquirer of a stock deal is priced at its close on the end date or, when it has none (not
a trading day), at its latest close within ``ACQUIRER_CLOSE_FALLBACK_DAYS`` before it; the day
used is always in the answer.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from tessera_control.dated_rows import DatedRowLog

from ._scope import later
from .identity import shift
from .master import FAR_FUTURE, Event, Security, SecurityMaster
from .policy import FinalReturnPolicy
from .terms import DEAL_RETURN_IMPLAUSIBLE, implausible_deal_return

# (security, day, as_of) -> close on that day, or None.
# A lookup with a ``quote`` method (same arguments) also says when the close became known.
PriceLookup = Callable[[Security, str, str | None], float | None]
# Calendar days before the end date an acquirer's close may come from: a long weekend.
# Only earlier days, so the answer never uses a price from after the deal.
ACQUIRER_CLOSE_FALLBACK_DAYS = 5


class HistoricalDataPrices:
    """Closes from the historicaldata archive log (raw daily ``close``, dimension ``1d``).

    A lifecycle's closes are read from its legacy vendor entity (archive connector versions
    1-2) or its opaque lifecycle entity (version 3, ``Lifecycle.price_entities``), so a log
    written by either version prices the same securities; security ids never change.

    With a ``guard`` (``identity_feed.IdentityGuard``), a security built from a vendor piece
    the identity check has not cleared reads no close at all."""

    def __init__(self, log: DatedRowLog | None, guard: Any = None):
        self.log = log
        self.guard = guard

    def __call__(self, security: Security, day: str, as_of: str | None) -> float | None:
        hit = self._close(security, day, as_of)
        return None if hit is None else hit[0]

    def quote(self, security: Security, day: str, as_of: str | None) -> tuple[float, str] | None:
        """The close on ``day`` and the ``known_at`` of its row."""
        hit = self._close(security, day, as_of)
        return None if hit is None else (hit[0], hit[2])

    def pair(
        self, security: Security, first: str, second: str, as_of: str | None
    ) -> tuple[float, float] | None:
        """Closes on two days, or None when either is missing or the two come from
        different pieces of one split vendor file (a pair never crosses a split boundary)."""
        a, b = self._close(security, first, as_of), self._close(security, second, as_of)
        if a is None or b is None:
            return None
        if a[1] is not b[1] and a[1].source_entity == b[1].source_entity:
            return None
        return a[0], b[0]

    def _close(self, security: Security, day: str, as_of: str | None):
        if self.log is None:
            return None
        if self.guard is not None and self.guard.refusal(security) is not None:
            return None
        for lc in reversed(security.lifecycles):
            # A piece of a split vendor file reads only its own days: never a close from the
            # other security that shares the file.
            if not lc.covers_prices_on(day):
                continue
            for entity in lc.price_entities:
                row = self.log.visible(
                    (entity, "close", f"{day}T00:00:00Z", "1d"), at=as_of or FAR_FUTURE
                )
                if row is not None and not row.retracted and isinstance(row.value, int | float):
                    return float(row.value), lc, row.known_at
        return None


def _no_prices(security: Security, day: str, as_of: str | None) -> float | None:
    return None


def _acquirer_close(
    prices: PriceLookup, acquirer: Security, end: str, as_of: str | None
) -> tuple[float, str, str | None, int] | None:
    """The acquirer's close on ``end`` or the latest one in the days before it that the
    fallback allows: (close, its day, its ``known_at`` if the lookup gives one, days back)."""
    quote = getattr(prices, "quote", None)
    for back in range(ACQUIRER_CLOSE_FALLBACK_DAYS + 1):
        day = shift(end, -back)
        if quote is not None:
            hit = quote(acquirer, day, as_of)
        else:
            close = prices(acquirer, day, as_of)
            hit = None if close is None else (close, None)
        if hit is not None:
            return hit[0], day, hit[1], back
    return None


def _owner_stated(master: SecurityMaster, merger: Event | None, used: dict[str, Any]) -> bool:
    """Whether the owner's resolution of the merger itself states every term in ``used``, with
    the value used. One that only names the acquirer, say, confirms no price."""
    resolution = None if merger is None else master.resolutions.get(merger.item_id)
    return resolution is not None and all(
        key in resolution.values and resolution.values[key] == value for key, value in used.items()
    )


def final_return(
    master: SecurityMaster,
    sid: str,
    *,
    policy: FinalReturnPolicy,
    prices: PriceLookup = _no_prices,
    guard: Any = None,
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

    # The vendor identity check (identity_feed.py): no number from an uncleared vendor piece.
    refused = guard.refusal(security) if guard is not None else None
    if refused is not None:
        notes.append(refused[0])
        return done(None, refused[0], status="needs_review", identity_detail=refused[1])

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
        confirmed = merger is not None and merger.confidence == "owner"
        # Terms the master sent to review only for the return they imply are refused below with
        # that return, not replaced by the assumption for unknown terms.
        terms_ok = merger is not None and (
            confirmed or not merger.needs_review or DEAL_RETURN_IMPLAUSIBLE in merger.notes
        )

        def deal(value: float, basis: str, used: dict[str, Any], **extra: Any):
            result = value / last_close - 1.0
            if not implausible_deal_return(result) or _owner_stated(master, merger, used):
                return done(result, basis, **extra)
            notes.append(DEAL_RETURN_IMPLAUSIBLE)
            return done(
                None,
                DEAL_RETURN_IMPLAUSIBLE,
                status="needs_review",
                implausible_deal_return=result,
                review_item_id=None if merger is None else merger.item_id,
                **extra,
            )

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
            return deal(cash, "deal_cash", {"cash_per_share": cash}, cash_per_share=cash)
        if consideration in ("stock", "mixed") and isinstance(ratio, int | float):
            acquirer_id = details.get("acquirer_security")
            acquirer = master.securities.get(acquirer_id) if acquirer_id else None
            if acquirer is None:
                notes.append("acquirer_unresolved")
                return done(None, "deal_stock_acquirer_unresolved", status="needs_review")
            refused = guard.refusal(acquirer) if guard is not None else None
            if refused is not None:
                notes.append(refused[0])
                return done(
                    None,
                    refused[0],
                    status="needs_review",
                    acquirer_security=acquirer_id,
                    identity_detail=refused[1],
                )
            hit = _acquirer_close(prices, acquirer, terminal.day, master.as_of)
            if hit is None:
                notes.append("acquirer_price_unavailable")
                return done(
                    None,
                    "deal_stock_price_unavailable",
                    status="needs_review",
                    acquirer_security=acquirer_id,
                )
            price, price_day, price_known, days_back = hit
            known = later(known, price_known)
            if price_known is None:
                notes.append("acquirer_price_known_at_unknown")
            if days_back:
                notes.append("acquirer_close_from_earlier_day")
            value = ratio * price + (
                cash if consideration == "mixed" and isinstance(cash, int | float) else 0.0
            )
            if consideration == "mixed" and not isinstance(cash, int | float):
                notes.append("mixed_without_cash_leg")
                return done(None, "deal_mixed_incomplete", status="needs_review")
            used = {"exchange_ratio": ratio, "acquirer_security": acquirer_id}
            if consideration == "mixed":
                used["cash_per_share"] = cash
            return deal(
                value,
                f"deal_{consideration}",
                used,
                acquirer_security=acquirer_id,
                acquirer_close=price,
                acquirer_close_date=price_day,
                acquirer_close_days_back=days_back,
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
