"""An unknown attempt of a cancelled campaign whose guardian verdict is ``absent`` settles at its
hold on the guardian's FRESH final when the stored final is only a stale armed capture; every
other doubt still refuses (ADR 0233 addendum 2).

Fakes only (the Salad campaign world, its guardian reader and executor doubles; no network)."""

from __future__ import annotations

import json

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_cancelled_reconciled_unknown_settle import (
    NEVER,
    _campaign,
    _cancelled,
    _first,
    _free,
    _unknown,
)

from tessera_control.campaign_infra_retry import RETRYABLE_RECONCILE_EVENT
from tessera_control.campaign_provider_salad import UNKNOWN_ROUTE_SQL
from tessera_control.campaign_reconciled_unknown import SETTLED_EVENT
from tessera_control.salad_retryable_reconcile import (
    FRESH_FINAL_BASIS,
    REFUSALS,
    SaladRetryableReconcileStore,
    absent_fresh_bound_refusal,
)
from tessera_control.store import Conflict, Forbidden, canonical_digest

STALE = dict(NEVER, status="armed", reason="armed", estimated_exposure_cents=None)
FRESH = dict(
    NEVER,
    status="reconciled",
    reason="lost_create_absent",
    estimated_exposure_cents="0",
    actual_billed_cost_cents=None,
)


def _world(tmp_path, *, stored=STALE, fresh=FRESH, effects=("create",), cancel=True):
    world = _unknown(tmp_path, final=stored)
    world.guardian.verdict = "absent"
    world.guardian.read_final = lambda reservation: None if fresh is None else dict(fresh)
    state = dict(world.route_state())
    state["effects"] = [{"id": f"effect-{i}", "action": a} for i, a in enumerate(effects)]
    world._append("remote_execution.state", state, revision=int(state.get("revision") or 1) + 1)
    if cancel:
        _cancelled(world)
    return world


def _reconcile(world, actor=None, key="retryable"):
    grant = world.row("SELECT * FROM execution_grants WHERE id=?", _first(world)["grant_id"])
    body = {"expected_revision": grant["revision"]}
    return SaladRetryableReconcileStore(world.env.state).reconcile_retryable(
        actor or world.human, grant["id"], world.key(key), canonical_digest(body), body
    )


def _refused(world, code=None):
    with pytest.raises(Conflict) as refused:
        _reconcile(world)
    if code is not None:
        assert str(refused.value) == REFUSALS[code]
    assert world.events(RETRYABLE_RECONCILE_EVENT) == []
    assert _first(world)["status"] == "unknown" and _first(world)["settled_cents"] is None


def _slot_rows(world):
    return world.env.query(UNKNOWN_ROUTE_SQL)


def test_a_stale_armed_final_with_a_fresh_absent_final_settles_at_the_hold(tmp_path):
    world = _world(tmp_path)
    held, free = _campaign(world)["held_cents"], _free(world)
    hold = _first(world)["hold_cents"]
    assert len(_slot_rows(world)) == 1
    status, grant = _reconcile(world)
    assert status == 200 and grant["settlement_cents"] == hold >= 1
    (event,) = world.events(RETRYABLE_RECONCILE_EVENT)
    assert event["settlement_basis"] == FRESH_FINAL_BASIS
    assert event["settlement_supplied_by_caller"] is False
    assert event["stored_final"] == {"status": "armed", "reason": "armed"}
    assert event["fresh_final"]["status"] == "reconciled"
    assert event["fresh_final"]["reason"] == "lost_create_absent"
    assert event["fresh_final"]["estimated_exposure_cents"] == "0"
    assert len(event["fresh_final"]["digest"]) == 64
    assert event["guardian_read"]["sequence"] == event["fresh_read"]["sequence"]
    assert event["guardian_read"]["record_digest"] == event["fresh_read"]["record_digest"]
    # The stored final is never overwritten.
    stored = json.loads(world.salad(attempt=1)["guardian_final_json"])
    assert (stored["status"], stored["reason"]) == ("armed", "armed")
    world.tick()
    assert _slot_rows(world) == []
    assert _first(world)["settled_cents"] == hold
    assert _campaign(world)["held_cents"] == held - hold
    assert _free(world) == free + 1
    assert len(world.events(SETTLED_EVENT)) == 1


def test_a_replay_with_the_same_key_returns_the_same_answer_and_one_event(tmp_path):
    world = _world(tmp_path)
    grant = world.row("SELECT * FROM execution_grants WHERE id=?", _first(world)["grant_id"])
    body = {"expected_revision": grant["revision"]}
    store = SaladRetryableReconcileStore(world.env.state)
    args = (world.human, grant["id"], world.key("retryable"), canonical_digest(body), body)
    first = store.reconcile_retryable(*args)
    assert store.reconcile_retryable(*args) == first
    assert len(world.events(RETRYABLE_RECONCILE_EVENT)) == 1


@pytest.mark.parametrize(
    "fresh",
    [
        pytest.param(dict(FRESH, reason="operator_lost_create_absent"), id="operator_reason"),
        pytest.param(dict(FRESH, reason="operator_lost_create_held"), id="operator_held"),
        pytest.param(dict(FRESH, status="stopped", reason="cost_cap"), id="not_reconciled"),
        pytest.param(dict(FRESH, estimated_exposure_cents="2.5"), id="fresh_exposure"),
        pytest.param(dict(FRESH, actual_billed_cost_cents=3), id="fresh_billed"),
        pytest.param(dict(FRESH, orphan=True), id="orphan"),
        pytest.param(dict(FRESH, escalation_pending=True), id="escalation"),
        pytest.param(dict(FRESH, allocation_uncertain=True), id="allocation_uncertain"),
    ],
)
def test_a_fresh_final_that_does_not_prove_absence_refuses(tmp_path, fresh):
    _refused(_world(tmp_path, fresh=fresh), "absent_fresh_final_unproven")


def test_an_unreadable_fresh_final_refuses(tmp_path):
    _refused(_world(tmp_path, fresh=None), "absent_fresh_final_unreadable")


@pytest.mark.parametrize("effects", [("create", "start"), (), ("create", "create")])
def test_a_route_with_other_than_one_create_effect_refuses(tmp_path, effects):
    _refused(_world(tmp_path, effects=effects), "absent_fresh_final_unproven")


def test_a_campaign_that_is_not_cancelled_refuses(tmp_path):
    _refused(_world(tmp_path, cancel=False))


def test_a_provider_id_on_a_receipt_refuses(tmp_path):
    world = _world(tmp_path)
    state = dict(world.route_state())
    state["receipts"] = [{"provenance": "provider", "provider_id": "provider-group-1"}]
    world._append("remote_execution.state", state, revision=int(state.get("revision") or 1) + 1)
    _refused(world, "create_acknowledged")


def test_a_stored_final_that_shows_accrual_never_takes_the_fresh_path(tmp_path):
    world = _world(tmp_path, stored=dict(STALE, estimated_exposure_cents="3.2"))
    _refused(world, "absent_accrual_unproven")


def test_a_never_zero_marker_never_takes_the_fresh_path(tmp_path):
    world = _world(tmp_path, stored=dict(STALE, reason="operator_lost_create_held"))
    _refused(world)


def test_a_sequence_moved_between_the_reads_refuses(tmp_path):
    world = _world(tmp_path)
    world.guardian.read_final = lambda reservation: (
        setattr(world.guardian, "sequence", 5) or dict(FRESH)
    )
    _refused(world, "absent_fresh_final_moved")


def test_a_frame_that_reads_open_on_the_second_read_refuses(tmp_path):
    world = _world(tmp_path)
    world.guardian.read_final = lambda reservation: (
        setattr(world.guardian, "verdict", "open") or dict(FRESH)
    )
    _refused(world)


def test_the_wrong_tenant_and_a_non_person_are_refused(tmp_path):
    world = _world(tmp_path)
    with pytest.raises(Forbidden):
        _reconcile(world, actor=world.worker)
    stranger = dict(world.human, org_id="org_other", id="user_other")
    with pytest.raises(Exception) as refused:  # noqa: PT011 - not found / forbidden by tenant
        _reconcile(world, actor=stranger)
    assert not isinstance(refused.value, AssertionError)
    assert world.events(RETRYABLE_RECONCILE_EVENT) == []
    assert _first(world)["settled_cents"] is None


def test_the_zero_cent_path_is_unchanged_with_a_clean_stored_final(tmp_path):
    world = _unknown(tmp_path)
    world.guardian.verdict = "absent"
    world.guardian.read_final = lambda reservation: pytest.fail("no fresh read is needed")
    _cancelled(world)
    assert _reconcile(world)[1]["settlement_cents"] == 0
    (event,) = world.events(RETRYABLE_RECONCILE_EVENT)
    assert event["settlement_basis"] == "guardian_absent_zero"


def _verdict(**over):
    args = dict(
        campaign_status="cancelled",
        floor=False,
        kept=None,
        acknowledged=None,
        effects=["create"],
        fresh=dict(FRESH),
        hold=20,
        grant_max_cents=20,
    )
    args.update(over)
    return absent_fresh_bound_refusal(**args)


def test_the_pure_bound_accepts_only_the_proved_shape():
    assert _verdict() is None
    assert _verdict(campaign_status="blocked") == "absent_fresh_final_unproven"
    assert _verdict(floor=True) == "absent_fresh_final_unproven"
    assert _verdict(hold=0) == "no_hold"
    assert _verdict(hold=21) == "hold_above_grant"
    assert _verdict(fresh=None) == "absent_fresh_final_unreadable"
    assert (
        _verdict(fresh=dict(FRESH, estimated_exposure_cents="x")) == "absent_fresh_final_unproven"
    )
    assert _verdict(kept="output_retained") == "output_retained"
    assert _verdict(acknowledged="create_acknowledged") == "create_acknowledged"
    assert _verdict(effects=None) == "absent_fresh_final_unproven"
