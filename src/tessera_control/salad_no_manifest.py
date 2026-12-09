"""The closed terminal signal of a Salad attempt whose run ended without a manifest (ADR 0263).

A run that ends normally is journaled by the executor as ``outcome_recorded`` with the detail
``manifest``. A run that ends without one (an early container exit, a live check that exited
without a receipt, a route the guardian stopped or reconciled after the executor lost it) is also
journaled once, as ``NO_MANIFEST_ACTION`` with one ``NO_MANIFEST_REASONS`` token as its detail,
so a watcher that reads only the executor's journal sees every such end.

Only closed tokens are produced here: nothing from stderr, the container log, provider text or
an exception message. The token describes how the run ended as the executor saw it; it is not
the attempt's failure class (the campaign runner still decides that from control's own records)
and it changes nothing about leases, fences, custody, budget or the verdict.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .salad_exit_watch import nonzero_exit_codes

NO_MANIFEST_ACTION = "attempt_ended_without_manifest"
# The event field carrying the same token on ``campaign.salad_outcome_recorded`` (present only
# when that outcome links no manifest, so every manifest-bearing outcome event keeps its shape).
NO_MANIFEST_EVENT_FIELD = "no_manifest_reason"
NO_MANIFEST_REASONS = (
    # A receipt was recorded with no manifest, and the guardian's final names the workload's own
    # non-zero container exit (``salad_exit_watch``): the early-crash case.
    "container_exited_nonzero",
    # The provider moved the group after custody began; no manifest was linked.
    "interrupted_after_custody",
    # The guardian reconciled the route (a crash or orphan) and no exit code was recorded.
    "guardian_reconciled",
    # A receipt was recorded with no manifest; its own status, closed. A passed receipt with no
    # manifest is an import or upload that failed (or a lease that was lost) after the run.
    "receipt_passed",
    "receipt_inconclusive",
    "receipt_other",
    # The live check exited on its own without any receipt (reported to control).
    "live_check_no_receipt",
    # The executor lost the route with no receipt on disk; the guardian's terminal final status.
    "route_lost_stopped",
    "route_lost_reconciled",
)
_RECEIPT_STATUSES = frozenset({"passed", "inconclusive"})


def outcome_reason(receipt: Mapping[str, Any] | None, guardian_final: Any) -> str:
    """The closed reason for an outcome recorded without a manifest.

    The one reason function: the journal action, the ``no_manifest_reason`` event field and the
    terminal feed all use it, from only what control also holds (the receipt and the guardian's
    final), so one attempt has one reason everywhere."""
    final = guardian_final if isinstance(guardian_final, Mapping) else {}
    if nonzero_exit_codes(final.get("start_events")):
        return "container_exited_nonzero"
    receipt = receipt if isinstance(receipt, Mapping) else {}
    if (
        receipt.get("guardian_stop_cause") == "allocation_changed"
        and receipt.get("custody_work_begun") is True
    ):
        return "interrupted_after_custody"
    if final.get("status") == "reconciled":
        return "guardian_reconciled"
    status = receipt.get("status")
    return f"receipt_{status}" if status in _RECEIPT_STATUSES else "receipt_other"


def route_lost_reason(guardian_status: Any) -> str:
    """The closed reason for a lost route the guardian stopped or reconciled."""
    return "route_lost_reconciled" if guardian_status == "reconciled" else "route_lost_stopped"
