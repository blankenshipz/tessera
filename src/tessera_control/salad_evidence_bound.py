"""Pure rules of evidence-based Salad settlement: eligibility, the bound and the true-up split.

Nothing here reads or writes state, and nothing here changes what an attempt settles at. A Salad
attempt still settles at its full hold. These rules only say (a) whether an attempt may carry an
evidence bound beside that settlement, (b) what the bound is, and (c) how a recorded billed total
for a closed period is split over the attempts it may release.

Money is integer cents or ``Decimal``; a float is refused. Every rule fails closed: an attempt
that does not pass every line of the eligibility table gets a closed refusal code and stays at its
hold, a bound never exceeds the hold, and an allocation never goes below an attempt's bound or
above its hold. The uplift, tail and margin have floors that a caller cannot lower.
"""

from __future__ import annotations

import json
import math
from collections.abc import Collection, Hashable, Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal, DivisionImpossible, Inexact, InvalidOperation, localcontext
from typing import Any

from .campaign_infra_retry import SALAD_INTERRUPTED, never_allocated_marked, safety_stop_cause
from .salad_guardian import RECONCILE_PROVIDER
from .salad_guardian_bound import _final, guardian_bound_refusal

BOUNDED_HOLD_BASIS = "guardian_bounded_hold"

# Floors, not defaults to lower: the settlement policy may raise them, nothing may go below.
MIN_UPLIFT_PERCENT = 25
MIN_TAIL_SECONDS = 120
MIN_MARGIN_PERCENT = 10

# The closed refusal codes this module adds to those of ``guardian_bound_refusal``.
NOT_FULL_HOLD_SETTLEMENT = "not_full_hold_settlement"
GUARDIAN_FINAL_NOT_CLEAN = "guardian_final_not_clean"
NOT_PLAIN_STOP = "not_plain_stop"
NO_CONTROL_VERDICT = "no_control_verdict"
STOP_NOT_TWICE_CONFIRMED = "stop_not_twice_confirmed"
HUMAN_CHARGE_PRESENT = "human_charge_present"
SPECIAL_STOP_PATH = "special_stop_path"
ESTIMATE_ABOVE_HOLD = "estimate_above_hold"
# A stored input of the evidence could not be read at all (malformed records).
EVIDENCE_UNREADABLE = "evidence_unreadable"

_DIGITS = 200


def _strict_int(value: Any, name: str, *, minimum: int) -> int:
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer of at least {minimum}")
    return value


def _decimal(value: Any, name: str) -> Decimal:
    """An exact finite Decimal from a Decimal, an int or decimal text; a float is refused."""
    if type(value) is int:
        return Decimal(value)
    if type(value) is str:
        try:
            value = Decimal(value)
        except InvalidOperation:
            raise ValueError(f"{name} must be a decimal amount") from None
    if type(value) is not Decimal or not value.is_finite():
        raise ValueError(f"{name} must be a finite decimal amount, never a float")
    return value


def _ceil_div(numerator: Decimal, divisor: int) -> int:
    """``ceil(numerator / divisor)`` for a non-negative numerator, exactly."""
    whole = numerator // divisor
    return int(whole) + (1 if numerator - whole * divisor > 0 else 0)


def evidence_bound_cents(
    hold: int,
    estimate: Decimal | int | str,
    rate_usd: Decimal | int | str,
    *,
    uplift_percent: int,
    tail_seconds: int,
) -> int:
    """``min(hold, ceil(estimate * (1 + U) + rate_cents_per_second * TAIL) + 1)`` in whole cents.

    ``estimate`` is the guardian's accrued estimate in cents, ``rate_usd`` the published hourly
    rate. The result is at least 1 and never above the hold. Exact arithmetic: a value that
    cannot be computed exactly raises instead of rounding. Raises ``ValueError`` for a hold below
    1, a negative or non-finite estimate, a non-positive rate, or constants below their floors.
    """
    hold = _strict_int(hold, "hold", minimum=1)
    uplift = _strict_int(uplift_percent, "uplift_percent", minimum=MIN_UPLIFT_PERCENT)
    tail = _strict_int(tail_seconds, "tail_seconds", minimum=MIN_TAIL_SECONDS)
    estimate = _decimal(estimate, "estimate")
    rate = _decimal(rate_usd, "rate_usd")
    if estimate < 0:
        raise ValueError("estimate must not be negative")
    if rate <= 0:
        raise ValueError("rate_usd must be positive")
    # estimate * (100 + U) / 100 + rate * 100 / 3600 * tail, over the common denominator 900.
    with localcontext() as context:
        context.prec = _DIGITS
        context.traps[Inexact] = True
        try:
            numerator = estimate * (100 + uplift) * 9 + rate * tail * 25
            covered = _ceil_div(numerator, 900)
        except (Inexact, DivisionImpossible, InvalidOperation):
            raise ValueError("the evidence bound cannot be computed exactly") from None
    return min(hold, covered + 1)


def _recorded(row: Mapping[str, Any]) -> Any:
    try:
        return json.loads(row.get("guardian_final_json") or "null")
    except ValueError:
        return None


def _special_stop(attempt: Mapping[str, Any], row: Mapping[str, Any]) -> bool:
    """Interrupted, provider-moved, retained-before-move, provider-closed, safety-stopped or
    never-allocated: every path that settles or closes differently from a plain stop. Anything
    unreadable counts as special."""
    recorded = _recorded(row)
    if type(recorded) is not dict:
        return True
    detail = str(attempt.get("failure_detail") or "").removeprefix("salad:")
    failure_class = attempt.get("failure_class")
    if failure_class == SALAD_INTERRUPTED or detail.startswith(SALAD_INTERRUPTED):
        return True
    if _moved(failure_class, detail):
        return True
    return (
        recorded.get("retained_before_move") is not None
        or (recorded.get("status") == "reconciled" and recorded.get("reason") == RECONCILE_PROVIDER)
        or recorded.get("safety_stop_cause") is not None
        or safety_stop_cause(recorded) is not None
        or recorded.get("never_allocated") is not None
        or never_allocated_marked(recorded)
    )


def _moved(failure_class: Any, detail: str) -> bool:
    # The driver owns the closed table of provider-moved classes; read it there so the two
    # cannot drift. Imported late: the driver imports this module.
    from .campaign_salad import PROVIDER_MOVED_CLASSES

    return failure_class in PROVIDER_MOVED_CLASSES or detail.startswith(
        tuple(PROVIDER_MOVED_CLASSES)
    )


def evidence_refusal(
    attempt: Mapping[str, Any],
    row: Mapping[str, Any],
    *,
    settled_cents: int | None,
    settlement_basis: str | None,
    verdict_read: bool,
    termination_confirmed: bool,
    charges: Collection[Any] | None,
) -> str | None:
    """``None`` when the attempt may carry an evidence bound; otherwise the closed code of the
    first line of the eligibility table that fails (E2 to E10; the caller checks the mode, E1).

    ``settled_cents`` and ``settlement_basis`` are the settlement about to be written (E2).
    ``verdict_read`` is True only when control's own read of the guardian record said ``stopped``
    and the frame's verdict digest is set (E6). ``termination_confirmed`` is True only when the
    route state confirms the stop with a provider-provenance receipt (E7). ``charges`` is the
    collection of compute charges recorded for the attempt (E8); ``None`` means it was not read
    and refuses. A refusal changes nothing about the settlement: the attempt stays at its hold.
    """
    attempt = dict(attempt)
    row = dict(row)
    hold = attempt.get("hold_cents")
    # E2: only a guardian-bounded settlement at exactly the hold.
    if (
        type(hold) is not int
        or hold < 1
        or type(settled_cents) is not int
        or settled_cents != hold
        or settlement_basis != BOUNDED_HOLD_BASIS
    ):
        return NOT_FULL_HOLD_SETTLEMENT
    # E3: the hold is a receipt-backed bound, never on an operator attestation.
    code = guardian_bound_refusal(attempt, row, attested=False)
    if code is not None:
        return code
    # E4: the strict clean final, no tolerance for any flag.
    final, code = _final(row)
    if final is None:
        return code or GUARDIAN_FINAL_NOT_CLEAN
    if attempt.get("salad_verdict") not in ("ok", "failed"):
        return GUARDIAN_FINAL_NOT_CLEAN
    try:
        rate = Decimal(final.published_hourly_rate_usd or "")
        estimate = Decimal(final.estimated_exposure_cents or "")
    except InvalidOperation:
        return GUARDIAN_FINAL_NOT_CLEAN
    if (
        final.status != "stopped"
        or final.orphan
        or final.allocation_uncertain
        or final.escalation_pending
        or final.budget_fenced
        or final.rate_unknown
        or final.actual_billed_cost_cents is not None
        or not rate.is_finite()
        or rate <= 0
        or not estimate.is_finite()
        or estimate < 0
    ):
        return GUARDIAN_FINAL_NOT_CLEAN
    # E5: a plain stop, not a stop on an allocation change.
    if final.status != "stopped" or "alloc" in final.reason.lower():
        return NOT_PLAIN_STOP
    # E6 and E7: two separate pieces of stop evidence.
    if verdict_read is not True:
        return NO_CONTROL_VERDICT
    if termination_confirmed is not True:
        return STOP_NOT_TWICE_CONFIRMED
    # E8: a person's recorded charge is better evidence than any bound.
    if (
        charges is None
        or len(charges) > 0
        or any(
            source.get(key) is not None
            for source in (attempt, row)
            for key in ("charged_cents", "settlement_confirmed_at")
        )
    ):
        return HUMAN_CHARGE_PRESENT
    # E9: none of the paths that settle or close differently.
    if _special_stop(attempt, row):
        return SPECIAL_STOP_PATH
    # E10: the estimate, rounded up, fits the hold.
    if math.ceil(estimate) > hold:
        return ESTIMATE_ABOVE_HOLD
    return None


@dataclass(frozen=True)
class ReleaseAllocation:
    """What one attempt counts after a true-up: ``bound <= released_to <= hold``."""

    attempt_id: str
    group: Hashable
    hold_cents: int
    bound_cents: int
    released_to_cents: int


def trueup_target_cents(billed_cents: int, attempts: int, *, margin_percent: int) -> int:
    """``T = B + ceil(B * M) + 1 cent per attempt``: what each group must carry in full."""
    billed = _strict_int(billed_cents, "billed_cents", minimum=0)
    count = _strict_int(attempts, "attempts", minimum=0)
    margin = _strict_int(margin_percent, "margin_percent", minimum=MIN_MARGIN_PERCENT)
    return billed + -(-billed * margin // 100) + count


def allocate_release(
    rows: Iterable[Mapping[str, Any]], billed_cents: int, *, margin_percent: int
) -> list[ReleaseAllocation]:
    """Split a period's billed total over the release set; one allocation per row, by attempt id.

    Each row carries ``attempt_id``, ``hold_cents``, ``bound_cents`` and ``group`` (the hashable
    key of its cap group: project, delegation set, finished month). With ``T`` the target of
    ``trueup_target_cents`` over the whole set, every group carries the whole ``T``, never a
    share: ``G = min(holds of the group, max(T, bounds of the group))``. Inside a group the
    amount above the bounds is shared by each attempt's room (hold minus bound), largest
    remainder first, ties by attempt id, so the result does not depend on row order.

    The split never lowers a group below its bounds or raises it above its holds. Whether the
    billed total exceeds the bounds (the mismatch latch) or everything known (the excess path)
    is the caller's decision; a group whose ``T`` is at or above its holds is returned unchanged
    at its holds. Raises ``ValueError`` for a malformed row or a duplicate attempt.
    """
    groups: dict[Hashable, list[tuple[str, int, int]]] = {}
    seen: set[str] = set()
    for row in rows:
        attempt_id = row["attempt_id"]
        if type(attempt_id) is not str or not attempt_id or attempt_id in seen:
            raise ValueError("attempt_id must be a unique non-empty string")
        seen.add(attempt_id)
        hold = _strict_int(row["hold_cents"], "hold_cents", minimum=1)
        bound = _strict_int(row["bound_cents"], "bound_cents", minimum=1)
        if bound > hold:
            raise ValueError("bound_cents must not exceed hold_cents")
        groups.setdefault(row["group"], []).append((attempt_id, hold, bound))
    target = trueup_target_cents(billed_cents, len(seen), margin_percent=margin_percent)
    result: list[ReleaseAllocation] = []
    for key, members in groups.items():
        members.sort()
        holds = sum(hold for _, hold, _ in members)
        bounds = sum(bound for _, _, bound in members)
        counted = min(holds, max(target, bounds))
        extra = counted - bounds
        room = holds - bounds
        shares = {
            attempt_id: (extra * (hold - bound) // room if room else 0)
            for attempt_id, hold, bound in members
        }
        left = extra - sum(shares.values())
        # Largest remainder first, ties by attempt id (members are already in id order).
        by_remainder = sorted(
            members, key=lambda m: -((extra * (m[1] - m[2]) % room) if room else 0)
        )
        for attempt_id, _, _ in by_remainder[:left]:
            shares[attempt_id] += 1
        group_total = 0
        for attempt_id, hold, bound in members:
            amount = bound + shares[attempt_id]
            if not bound <= amount <= hold:
                raise ValueError("release allocation left its bound and hold")
            group_total += amount
            result.append(ReleaseAllocation(attempt_id, key, hold, bound, amount))
        if group_total != counted:
            raise ValueError("release allocation does not sum to its group amount")
    result.sort(key=lambda allocation: allocation.attempt_id)
    return result
