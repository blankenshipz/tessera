"""A partial-list lost-create attestation never settles at 0 cents (ADR 0238, sent-create rule).

An operator may attest a lost create over a partial project list (100+ groups). When the frame
answered ``ready`` a create may have been sent and billed, so the attestation is never an
absence: the guardian's reason is ``operator_lost_create_held`` (verdict ``reconciled``), its
hold stays committed past the late-resource watch, and control settles the unknown attempt at
the hold through ``reconcile_retryable`` or refuses it, never at 0 cents.

Real guardian service on a fake provider, and the Salad campaign world for control; no network.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

pytest.importorskip("cryptography")
from salad_campaign_fixture import HOLD, salad_provider_reset  # noqa: F401
from test_lost_create_full_list_clock import _attest, _into_needs_operator, _lost, _row
from test_salad_limbo_exits import STOPPED, _first, _held_unknown, _reconcile_retryable

from tessera_control.campaign_infra_retry import RETRYABLE_RECONCILE_EVENT
from tessera_control.campaign_salad_executor import project_guardian_final
from tessera_control.salad_guardian import REASON_OPERATOR_LOST_CREATE_HELD
from tessera_control.salad_control_evidence import CREATE_ACKNOWLEDGED  # noqa: F401
from tessera_control.salad_retryable_reconcile import REFUSALS, hold_floor
from tessera_control.salad_safety_service import (
    ABSENT_REASONS,
    LOST_CREATE_WATCH_SECONDS,
    frame_verdict,
)
from tessera_control.store import Conflict

# A guardian final carrying the marker, otherwise as clean as an absent frame's final.
HELD = dict(
    STOPPED,
    status="reconciled",
    reason=REASON_OPERATOR_LOST_CREATE_HELD,
    estimated_exposure_cents="0",
    actual_billed_cost_cents=0,
)


def _partial_attestation(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    s, clock, provider, (body,) = _lost(tmp_path)
    _into_needs_operator(s, clock, body)
    provider.list_mode = "partial"
    s.loop()
    _attest(s, body)
    return s, clock, body


def test_the_held_reason_is_never_an_absence():
    assert REASON_OPERATOR_LOST_CREATE_HELD not in ABSENT_REASONS
    assert frame_verdict("reconciled", REASON_OPERATOR_LOST_CREATE_HELD) == "reconciled"


def test_a_partial_list_attestation_reads_reconciled_and_keeps_the_hold_past_the_watch(tmp_path):
    s, clock, body = _partial_attestation(tmp_path / "guardian")
    try:
        record = json.loads(_row(s, body)["lost_create_resolution"])
        assert record["list_read"] == "absent_partial" and record["zero_cost_refused"] is True
        status = s._status(_row(s, body))
        assert status["status"] == "reconciled"
        assert status["reason"] == REASON_OPERATOR_LOST_CREATE_HELD
        assert status["frame_record"]["verdict"] == "reconciled"
        cap = Decimal(body["proposal"]["selection"]["salad"]["execution"]["max_cost_cents"])
        # The hold is the settled bound: still committed after the 24 h late-resource watch.
        clock[0] += LOST_CREATE_WATCH_SECONDS + 60
        assert s._committed(account=False) >= cap
    finally:
        s.close()


def test_a_partial_list_attestation_settles_at_the_hold_through_reconcile_retryable(tmp_path):
    """End to end: the guardian's own status after the attestation, projected as the executor
    records it, and control's read of its frame record. Never 0 cents."""
    s, _clock, body = _partial_attestation(tmp_path / "guardian")
    try:
        status = s._status(_row(s, body))
    finally:
        s.close()
    final = project_guardian_final(status)
    assert final is not None and hold_floor(json.dumps(final))
    (tmp_path / "control").mkdir()
    world = _held_unknown(tmp_path / "control", final)
    world.guardian.verdict = status["frame_record"]["verdict"]
    code, grant = _reconcile_retryable(world)
    assert code == 200
    assert grant["settlement_cents"] == HOLD > 0
    (event,) = world.events(RETRYABLE_RECONCILE_EVENT)
    assert event["settlement_basis"] == "guardian_bound"
    assert event["guardian_read"]["verdict"] == "reconciled"


@pytest.mark.parametrize("verdict", ["absent", "reconciled"])
def test_control_never_settles_a_marked_attestation_at_zero(tmp_path, verdict):
    """Even a guardian record that reads ``absent`` (an older or inconsistent guardian) cannot
    take a marked attempt down the 0-cent path: it settles at the hold or is refused."""
    world = _held_unknown(tmp_path, HELD)
    world.guardian.verdict = verdict
    try:
        code, grant = _reconcile_retryable(world)
    except Conflict:
        assert world.events(RETRYABLE_RECONCILE_EVENT) == []
        assert _first(world)["status"] == "unknown"
        return
    assert code == 200 and grant["settlement_cents"] == HOLD > 0
    (event,) = world.events(RETRYABLE_RECONCILE_EVENT)
    assert event["settlement_basis"] == "guardian_bound"


def _clear_provider(world) -> None:
    """Drop the provider id the fixture records on the attempt, so control's own records show no
    acknowledged create (the case ADR 0233 lets settle at 0 cents)."""
    world.env.execute("UPDATE campaign_salad_attempts SET provider_id=NULL")


def test_without_the_marker_an_absent_verdict_still_settles_at_zero(tmp_path):
    """The marker is the only change: a clean absent frame with no acknowledged create keeps its
    0-cent settlement."""
    world = _held_unknown(tmp_path, dict(HELD, reason="operator_lost_create_absent"))
    _clear_provider(world)
    world.guardian.verdict = "absent"
    code, grant = _reconcile_retryable(world)
    assert code == 200 and grant["settlement_cents"] == 0


def test_an_acknowledged_create_still_refuses_an_absent_verdict(tmp_path):
    """ADR 0233 is not weakened: the fixture's attempt holds a provider id, so an absent
    verdict is refused and nothing settles."""
    world = _held_unknown(tmp_path, dict(HELD, reason="operator_lost_create_absent"))
    world.guardian.verdict = "absent"
    with pytest.raises(Conflict) as refused:
        _reconcile_retryable(world)
    assert str(refused.value) == REFUSALS[CREATE_ACKNOWLEDGED]
    assert world.events(RETRYABLE_RECONCILE_EVENT) == []
    assert _first(world)["status"] == "unknown"
