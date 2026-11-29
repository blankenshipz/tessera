"""q-2767/q-2768: the guardian's ``absent`` verdict (a frame it never reserved) lets a person
reconcile an unknown attempt as retryable infrastructure at 0 - only with no output kept and no
accrued cost; every other doubt still refuses."""

from __future__ import annotations

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_salad_limbo_exits import (
    STOPPED,
    _first,
    _held_unknown,
    _reconcile_retryable,
)

from tessera_control.campaign_infra_retry import RETRYABLE_RECONCILE_EVENT
from tessera_control.salad_control_evidence import CREATE_ACKNOWLEDGED
from tessera_control.salad_retryable_reconcile import REFUSALS
from tessera_control.store import Conflict

NEVER = dict(STOPPED, estimated_exposure_cents="0", actual_billed_cost_cents=0)


def test_an_absent_verdict_is_refused_when_control_holds_a_provider_id(tmp_path):
    # ADR 0233: this world's outcome records ``provider-group-1``; control's own record of a
    # provider group contradicts the guardian's absent verdict, so nothing is reconciled. The
    # accepted 0 settlement is covered by tests/test_absent_reconcile_control_evidence.py.
    world = _held_unknown(tmp_path, NEVER)
    world.guardian.verdict = "absent"
    with pytest.raises(Conflict) as refused:
        _reconcile_retryable(world)
    assert str(refused.value) == REFUSALS[CREATE_ACKNOWLEDGED]
    assert world.events(RETRYABLE_RECONCILE_EVENT) == []


@pytest.mark.parametrize(
    "final",
    [
        pytest.param(dict(NEVER, estimated_exposure_cents="3.2"), id="accrued_estimate"),
        pytest.param(dict(NEVER, actual_billed_cost_cents=5), id="billed"),
        pytest.param(dict(NEVER, orphan=True), id="orphan"),
        pytest.param(dict(NEVER, escalation_pending=True), id="escalation"),
        pytest.param(dict(NEVER, status="unknown", reason="running"), id="frame_unknown"),
        pytest.param(dict(NEVER, retained_before_move=True), id="output_retained"),
    ],
)
def test_an_absent_verdict_with_any_accrual_or_open_sign_is_refused(tmp_path, final):
    world = _held_unknown(tmp_path, final)
    world.guardian.verdict = "absent"
    with pytest.raises(Conflict):
        _reconcile_retryable(world)
    assert world.events(RETRYABLE_RECONCILE_EVENT) == []
    assert _first(world)["status"] == "unknown"


def test_an_absent_verdict_with_a_collected_output_is_refused(tmp_path):
    world = _held_unknown(tmp_path, NEVER, upload=True)
    world.guardian.verdict = "absent"
    with pytest.raises(Conflict):
        _reconcile_retryable(world)


@pytest.mark.parametrize("mode", ["unreachable", "open"])
def test_an_unreadable_or_open_guardian_record_is_never_absent(tmp_path, mode):
    world = _held_unknown(tmp_path, NEVER)
    if mode == "unreachable":
        world.guardian.unreachable = True
    else:
        world.guardian.verdict = "open"
    with pytest.raises(Conflict):
        _reconcile_retryable(world)
