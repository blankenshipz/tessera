"""ADR 0233 (fail closed): an ``absent`` guardian verdict reconciles at 0 only when control's own
records name no provider group, allocation or machine for the attempt, its operations, its routes
or any of their receipts, whether or not a guardian final is stored.

Fakes only (the Salad campaign world, its guardian reader and executor doubles; no network)."""

from __future__ import annotations

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_cancelled_reconciled_unknown_settle import _first, _reconcile_absent, _unknown

from tessera_control.campaign_infra_retry import RETRYABLE_RECONCILE_EVENT
from tessera_control.salad_control_evidence import CREATE_ACKNOWLEDGED, control_contradiction
from tessera_control.salad_retryable_reconcile import REFUSALS
from tessera_control.store import Conflict


def _record_state(world, **over) -> None:
    """A later recorded state of the attempt's route (test double of the executor's record)."""
    state = dict(world.route_state(), **over)
    world._append("remote_execution.state", state, revision=int(state.get("revision") or 1) + 1)


def _refused(world) -> None:
    with pytest.raises(Conflict) as refused:
        _reconcile_absent(world)
    assert str(refused.value) == REFUSALS[CREATE_ACKNOWLEDGED]
    assert world.events(RETRYABLE_RECONCILE_EVENT) == []
    assert _first(world)["status"] == "unknown" and _first(world)["settled_cents"] is None


def test_the_refusal_is_in_the_closed_set():
    assert CREATE_ACKNOWLEDGED in REFUSALS


def test_no_stored_final_and_a_provider_id_on_the_route_state_is_refused(tmp_path):
    world = _unknown(tmp_path, final=None)
    assert world.salad(attempt=1)["guardian_final_json"] is None
    _record_state(world, provider_id="provider-group-1")
    _refused(world)


def test_an_allocation_id_on_a_route_receipt_is_refused(tmp_path):
    world = _unknown(tmp_path, final=None)
    receipts = list(world.route_state().get("receipts") or [])
    receipts.append({"provenance": "provider", "allocation_id": "allocation-1"})
    _record_state(world, receipts=receipts)
    _refused(world)


def test_a_provider_id_on_the_operation_is_refused(tmp_path):
    world = _unknown(tmp_path)
    world.env.execute(
        "UPDATE external_operations SET provider_id='provider-group-1' WHERE grant_id=?",
        _first(world)["grant_id"],
    )
    _refused(world)


def test_a_claimless_bare_refusal_with_no_ids_is_accepted(tmp_path):
    world = _unknown(tmp_path, final=None)
    status, grant = _reconcile_absent(world)
    assert status == 200 and grant["settlement_cents"] == 0
    (event,) = world.events(RETRYABLE_RECONCILE_EVENT)
    assert event["settlement_basis"] == "guardian_absent_zero"


@pytest.mark.parametrize(
    ("row", "state"),
    [
        ({"provider_id": "g"}, None),
        ({"live_receipt_json": '{"machine_id": "m"}'}, None),
        ({"live_receipt_json": "not json"}, None),
        ({}, {"allocation_id": "a"}),
        ({}, {"receipts": [{"provider_id": "g"}]}),
        ({}, {"receipts": "x"}),
        ({}, ["not", "a", "state"]),
    ],
)
def test_the_cross_check_fails_closed(row, state):
    assert control_contradiction(row, state) == CREATE_ACKNOWLEDGED


def test_the_cross_check_passes_a_bare_record():
    bare = {"provider_id": None, "receipts": [{"provenance": "provider", "provider_id": None}]}
    assert control_contradiction({"live_receipt_json": "{}"}, bare) is None
    assert control_contradiction({}, None, route_state_readable=False) == CREATE_ACKNOWLEDGED
