"""Pure mappings from vendor results to campaign types."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import get_args

import pytest

from tessera_control import compute_vendor_bridge as bridge
from tessera_control.campaign_providers import PlacementCapability, Settlement, Waiting
from tessera_control.compute_vendor_errors import CapExceeded
from tessera_control.compute_vendors import (
    CostObservation,
    LifecycleState,
    Termination,
    WorkloadObservation,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
UNKNOWN_COST = CostObservation(None, None, None, None, "unknown", False, None)


def observed(state, termination=None):
    return WorkloadObservation(
        vendor_id="runpod",
        external_id="pod1",
        workload_name=None,
        state=state,
        vendor_state="x",
        termination=termination,
        cost=UNKNOWN_COST,
        started_at=None,
        observed_at="2026-01-01T00:00:00Z",
        deadline_at=None,
        raw_status={},
        raw_digest="0" * 64,
    )


CASES = [
    ("pending", None, "running", None),
    ("provisioning", None, "running", None),
    ("running", None, "running", None),
    ("stopping", None, "running", None),
    ("exited", Termination("completed", 0), "succeeded", None),
    ("exited", Termination("nonzero_exit", 2), "failed_permanent", "vendor_nonzero_exit"),
    ("exited", Termination("completed"), "unknown", "vendor_completed"),
    ("exited", Termination("stopped"), "unknown", "vendor_stopped"),
    ("exited", Termination("deadline"), "unknown", "vendor_deadline"),
    ("exited", Termination("unknown"), "unknown", "vendor_unknown"),
    ("exited", None, "unknown", "vendor_unknown"),
    ("failed", Termination("vendor_failure"), "failed_transient", "vendor_vendor_failure"),
    ("interrupted", Termination("interrupted"), "failed_transient", "vendor_interrupted"),
    ("terminated", Termination("unknown"), "unknown", "vendor_unknown"),
    ("unknown", None, "unknown", "vendor_unknown"),
]


def test_the_cases_cover_every_state():
    assert {case[0] for case in CASES} == set(get_args(LifecycleState))


@pytest.mark.parametrize(("state", "termination", "outcome", "failure"), CASES)
def test_outcomes(state, termination, outcome, failure):
    one = observed(state, termination)
    assert bridge.outcome_of(one) == outcome
    mapped = bridge.observation_of(one)
    assert (mapped.outcome, mapped.failure_class) == (outcome, failure)
    assert mapped.evidence_kind is None and mapped.evidence_digest is None
    assert mapped.exit_code == (termination.exit_code if termination else None)


def test_only_a_reported_zero_is_success():
    for state in get_args(LifecycleState):
        for termination in (None, Termination("completed"), Termination("unknown", 0)):
            assert bridge.outcome_of(observed(state, termination)) != "succeeded"


def test_settlement():
    billed = CostObservation(None, None, None, 120, "vendor_billed", True, False)
    assert bridge.settlement_of(billed, launched=True) == Settlement(120, "provider_billed", True)
    assert bridge.settlement_of(UNKNOWN_COST, launched=False) == Settlement(
        0, "unclaimed_zero", True
    )
    with pytest.raises(Waiting):
        bridge.settlement_of(UNKNOWN_COST, launched=True)


@pytest.mark.parametrize(
    "cost",
    [
        CostObservation("0.4", 60, 80, None, "rate_times_runtime_estimate", False, False),
        CostObservation(None, None, None, 80, "vendor_billed", False, False),
    ],
)
def test_an_estimate_is_never_a_bill(cost):
    settled = bridge.settlement_of(cost, launched=True)
    assert settled == Settlement(80, "human_reconcile", False, estimate_cents=80)


def test_placement():
    assert bridge.placement_capability() == PlacementCapability("remote", "gpu")


BUDGET = {
    "state": "active",
    "exposure_unknown": False,
    "expires_at": "2026-01-02T00:00:00Z",
    "ceiling_cents": 1000,
    "accounted_exposure_cents": 400,
}


def test_caps_from_an_active_budget():
    caps = bridge.caps_from_budget(
        BUDGET, per_launch_cents=300, per_arm_cents=500, arm_committed_cents=50, now=NOW
    )
    assert (caps.per_launch_cents, caps.remaining_budget_cents) == (300, 600)
    assert (caps.per_arm_cents, caps.arm_committed_cents) == (500, 50)
    spent = bridge.caps_from_budget(
        BUDGET | {"accounted_exposure_cents": 1200}, per_launch_cents=1, now=NOW
    )
    assert spent.remaining_budget_cents == 0


@pytest.mark.parametrize(
    "change",
    [
        {"state": "fenced"},
        {"exposure_unknown": True},
        {"exposure_unknown": None},
        {"expires_at": "2026-01-01T00:00:00Z"},
        {"expires_at": None},
        {"accounted_exposure_cents": None},
        {"ceiling_cents": None},
    ],
)
def test_an_unusable_budget_gives_no_cap(change):
    with pytest.raises(CapExceeded, match="cap_missing"):
        bridge.caps_from_budget(BUDGET | change, per_launch_cents=300, now=NOW)
