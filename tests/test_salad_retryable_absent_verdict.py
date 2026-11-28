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
from tessera_control.store import Conflict

NEVER = dict(STOPPED, estimated_exposure_cents="0", actual_billed_cost_cents=0)


def test_an_absent_verdict_with_no_accrual_settles_at_zero_and_retries(tmp_path):
    world = _held_unknown(tmp_path, NEVER)
    world.guardian.verdict = "absent"
    status, grant = _reconcile_retryable(world)
    assert status == 200 and grant["settlement_cents"] == 0
    (event,) = world.events(RETRYABLE_RECONCILE_EVENT)
    assert event["settlement_basis"] == "guardian_absent_zero"
    assert event["guardian_read"]["verdict"] == "absent"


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
