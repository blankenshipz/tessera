"""Pure mappings from vendor results to campaign types.

Nothing here registers a provider or reads a database; the opt-in provider plugin
(``campaign_provider_vendor``) applies these mappings. They are kept beside the vendor contract
so that the two rules that matter are tested on their own: a vendor state alone is never success,
and an estimate is never a bill.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Literal

from .campaign_providers import (
    Observation,
    Outcome,
    PlacementCapability,
    Settlement,
    Waiting,
)
from .compute_vendor_errors import CapExceeded
from .compute_vendor_money import SpendCaps
from .compute_vendors import ACTIVE_STATES, CostObservation, WorkloadObservation, parse_utc

# A receipt chain's ``observe`` receipt made over the real transport (evidence class ``live``).
VENDOR_EVIDENCE_KIND: Literal["vendor_live_receipt"] = "vendor_live_receipt"
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")


def outcome_of(observation: WorkloadObservation) -> Outcome:
    if observation.state in ACTIVE_STATES:
        return "running"
    if observation.state in ("interrupted", "failed"):
        return "failed_transient"
    ended = observation.termination
    if observation.state == "exited" and ended is not None:
        if ended.reason == "completed" and ended.exit_code == 0:
            return "succeeded"
        if ended.reason == "nonzero_exit":
            return "failed_permanent"
    return "unknown"


def observation_of(
    observation: WorkloadObservation,
    *,
    evidence_kind: Literal["vendor_live_receipt"] | None = None,
    evidence_digest: str | None = None,
) -> Observation:
    """The evidence is the caller's to name: an observation alone does not say whether a live
    receipt of it was recorded, so without one both fields stay None."""
    if (evidence_kind is None) != (evidence_digest is None):
        raise ValueError("vendor evidence needs both a kind and a digest")
    if evidence_digest is not None and (
        evidence_kind != VENDOR_EVIDENCE_KIND or not _DIGEST_RE.fullmatch(evidence_digest)
    ):
        raise ValueError("vendor evidence is malformed")
    outcome, ended = outcome_of(observation), observation.termination
    failed = outcome not in ("running", "succeeded")
    return Observation(
        outcome=outcome,
        failure_class=f"vendor_{ended.reason if ended else 'unknown'}" if failed else None,
        detail=f"{observation.vendor_id} {observation.state}",
        exit_code=None if ended is None else ended.exit_code,
        evidence_kind=evidence_kind,
        evidence_digest=evidence_digest,
    )


def settlement_of(cost: CostObservation, *, launched: bool) -> Settlement:
    """``launched`` False only when an empty reconcile proved that nothing was created.

    The result may be an estimate (``final`` False). The campaign runner keeps only the cents
    and the basis, so a provider's ``settle`` must use ``final_settlement_of`` instead."""
    if not launched:
        return Settlement(0, "unclaimed_zero", True)
    if cost.basis == "vendor_billed" and cost.final and cost.billed_cents is not None:
        return Settlement(cost.billed_cents, "provider_billed", True)
    # A billed amount that may still grow is only an estimate of the final one.
    amounts = [cents for cents in (cost.estimated_cents, cost.billed_cents) if cents is not None]
    if not amounts:
        raise Waiting("the vendor cost is not known yet")
    estimate = max(amounts)
    return Settlement(estimate, "human_reconcile", False, estimate_cents=estimate)


def final_settlement_of(cost: CostObservation, *, launched: bool) -> Settlement:
    """``settlement_of``, or Waiting while the cost is unknown, estimated or may still grow."""
    settlement = settlement_of(cost, launched=launched)
    if not settlement.final:
        raise Waiting("the vendor cost is not final yet")
    return settlement


def placement_capability() -> PlacementCapability:
    return PlacementCapability("remote", "gpu")


def caps_from_budget(
    status: Mapping[str, Any],
    *,
    per_launch_cents: int,
    per_arm_cents: int | None = None,
    arm_committed_cents: int = 0,
    now: datetime | None = None,
    vendor_id: str = "any",
) -> SpendCaps:
    """Caps from ``experiment_budgets.budget_status``. A budget that is not active, has expired
    or holds unknown exposure gives no cap, so nothing may launch under it."""
    ceiling, accounted = status.get("ceiling_cents"), status.get("accounted_exposure_cents")
    expires = parse_utc(status.get("expires_at"))
    if (
        status.get("state") != "active"
        or status.get("exposure_unknown") is not False
        or expires is None
        or expires <= (now or datetime.now(UTC))
        or type(ceiling) is not int
        or type(accounted) is not int
    ):
        raise CapExceeded("cap_missing", vendor_id=vendor_id, operation="caps_from_budget")
    return SpendCaps(
        per_launch_cents=per_launch_cents,
        remaining_budget_cents=max(0, ceiling - accounted),
        per_arm_cents=per_arm_cents,
        arm_committed_cents=arm_committed_cents,
    )
