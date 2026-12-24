"""A compute vendor's cost settles an attempt only once it is final.

The campaign runner drops ``Settlement.final``, so the provider itself must wait. No vendor is
contacted: the costs are made here and handed to the provider through ``vendor_cost``.
"""

from __future__ import annotations

import pytest
from campaign_runner_harness import World
from test_campaign_models_v2 import _spec2
from vendor_campaign_fixture import (  # noqa: F401
    POD,
    admitted,
    entry,
    provider_of,
    registry,
    shared,
    vendor_stage,
)

from tessera_control import campaign_provider_worker as worker
from tessera_control import campaign_providers as cp
from tessera_control import compute_vendor_bridge as bridge
from tessera_control.campaign_provider_vendor import VendorRouteProvider, register_from_config
from tessera_control.campaign_providers import Settlement, Waiting
from tessera_control.campaign_steps import StepFailed
from tessera_control.compute_vendors import CostObservation

EMPTY = CostObservation(None, None, None, None, "unknown", False, None)
NOT_FINAL = {
    "estimated_only": CostObservation(
        "0.4", 60, 80, None, "rate_times_runtime_estimate", False, False
    ),
    "billed_may_grow": CostObservation(None, None, None, 80, "vendor_billed", False, False),
    # Modal reports no bill at all: an ended Sandbox has only the quoted upper bound.
    "modal_upper_bound": CostObservation(
        "3.95", 3600, 395, None, "rate_times_runtime_estimate", False, False
    ),
    "empty": EMPTY,
}
BILLED = CostObservation(None, None, None, 120, "vendor_billed", True, False)

not_final = pytest.mark.parametrize("cost", NOT_FINAL.values(), ids=NOT_FINAL)


class _Billing(VendorRouteProvider):
    """The provider with a vendor cost to read, and able to prepare a stage."""

    cost: CostObservation | None = None
    reads = 0

    def prepare(self, rt, ctx, key):
        return "ready"

    def vendor_cost(self, rt, attempt):
        self.reads += 1
        return self.cost


class _Grant:
    """Just enough of the runner for ``settle``: the attempt's grant."""

    def __init__(self, status="active", cents=None):
        self.grant = {"status": status, "settlement_cents": cents}

    def one(self, sql, params=()):
        return self.grant


# -- the bridge ---------------------------------------------------------------------------------


@not_final
def test_a_cost_that_is_not_final_waits(cost):
    with pytest.raises(Waiting):
        bridge.final_settlement_of(cost, launched=True)


def test_a_final_bill_settles():
    settled = bridge.final_settlement_of(BILLED, launched=True)
    assert settled == Settlement(120, "provider_billed", True)


def test_nothing_launched_settles_at_zero():
    settled = bridge.final_settlement_of(EMPTY, launched=False)
    assert settled == Settlement(0, "unclaimed_zero", True)


# -- the provider -------------------------------------------------------------------------------


def _billing(cost):
    provider = _Billing(provider_of().descriptor, "runpod")
    provider.cost = cost
    return provider


@not_final
@pytest.mark.parametrize("grant", [_Grant(), _Grant("reconciled", 7)], ids=["active", "reconciled"])
def test_settle_waits_for_the_final_bill(cost, grant):
    with pytest.raises(Waiting):
        _billing(cost).settle(grant, {"grant_id": "g1"})


@pytest.mark.parametrize(
    ("grant", "expected"),
    [
        (_Grant(), Settlement(120, "provider_billed", True)),
        # The runner reconciles the grant at the bill; the basis must not turn into a person's.
        (_Grant("reconciled", 120), Settlement(120, "provider_billed", True)),
        (_Grant("reconciled", 7), Settlement(120, "provider_billed", True)),
        # A bill never lowers what a person recorded.
        (_Grant("reconciled", 300), Settlement(300, "human_reconcile", True)),
    ],
)
def test_settle_with_a_final_bill(grant, expected):
    assert _billing(BILLED).settle(grant, {"grant_id": "g1"}) == expected


# -- through the runner -------------------------------------------------------------------------


@pytest.fixture
def placed(shared, tmp_path_factory):  # noqa: F811
    """A real runner with one admitted attempt on the provider; no test changes its rows."""
    return admitted(shared, tmp_path_factory, _Billing)


@not_final
def test_the_runner_never_gets_an_estimate_to_settle(placed, cost):
    world, provider, campaign_id = placed
    stage = world.runner._load(campaign_id).spec.stage("a")
    (attempt,) = world.attempts(campaign_id)
    provider.cost = cost
    with pytest.raises(Waiting):
        world.runner._settlement_for(stage, attempt)
    provider.cost = BILLED
    assert world.runner._settlement_for(stage, attempt) == (120, "provider_billed")


class _Worked(_Billing):
    """The stage runs on the fake local worker, so the attempt reaches a verified exit; only the
    settlement is the vendor provider's own."""

    def __init__(self, descriptor, vendor_id):
        super().__init__(descriptor, vendor_id)
        self.worker = worker.WorkerGrantProvider(
            worker._descriptor("near-cpu", descriptor.worker_principal_id, None, 1)
        )

    def execution_spec(self, stage, input_digest):
        return self.worker.execution_spec(stage, input_digest)

    def advance(self, rt, ctx, stage_row, attempt):
        return self.worker.advance(rt, ctx, stage_row, attempt)

    def observe(self, rt, attempt):
        return self.worker.observe(rt, attempt)


def test_a_finished_run_settles_only_at_the_final_bill(tmp_path):
    world = World(tmp_path)
    register_from_config({"providers": [entry(worker=world.env.worker["id"])]})
    world.env.trust(provider=POD)
    provider = cp.replace_provider(_Worked(cp.get_provider(POD).descriptor, "runpod"))
    provider.cost = EMPTY
    campaign_id = world.campaign(_spec2(vendor_stage(world.env)))["id"]
    world.tick_until(lambda: provider.reads > 0)
    for cost in NOT_FINAL.values():
        provider.cost, reads = cost, provider.reads
        world.runner.tick()
        assert provider.reads > reads  # the runner did ask, and was told to wait
        (attempt,) = world.attempts(campaign_id)
        assert attempt["settled_cents"] is None and attempt["settlement_basis"] is None
        assert world.status(campaign_id) == "running"
    # Within the stage's 5 cent hold.
    provider.cost = CostObservation(None, None, None, 4, "vendor_billed", True, False)
    world.tick_all(campaign_id)
    (attempt,) = world.attempts(campaign_id)
    assert (attempt["settled_cents"], attempt["settlement_basis"]) == (4, "provider_billed")
    assert world.status(campaign_id) == "succeeded"


def test_a_bill_does_not_settle_a_run_whose_outcome_is_unknown(placed):
    """ADR 0041: ``provider_billed`` on a lost billable frame needs a guardian verdict. Without
    the one the provider records with its bill, a final bill leaves the attempt at its hold."""
    world, provider, campaign_id = placed
    (attempt,) = world.attempts(campaign_id)
    with (
        pytest.raises(StepFailed, match="needs a guardian verdict"),
        world.runner.store.runner_connection() as connection,
    ):
        world.runner._settle(connection, attempt["id"], 4, "provider_billed")
    (after,) = world.attempts(campaign_id)
    assert after["settled_cents"] is None and after["hold_cents"] == attempt["hold_cents"]
