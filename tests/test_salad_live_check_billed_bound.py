"""The live check's pre-create cost check charges the guardian's billed bound (ADR 0291).

Salad bills only while an instance runs. The guardian's reserve admission charges the running
window (workload seconds + upload grace) plus its admission gap; the live check used to charge
the whole remaining route deadline, which includes the unbilled provisioning allowance. Both now
call ``salad_safety_service.admission_billed_bound_seconds``. Fakes only: no Salad call is made.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

pytest.importorskip("cryptography")
from cryptography.hazmat.primitives.asymmetric import ec
from test_salad_safety_service import Provider, make_service
from test_salad_workload_contract import contract, workload_reservation

from tessera_control import salad_safety_service as guardian
from tessera_control.remote_execution_models import (
    SALAD_PROVISIONING_ALLOWANCE_SECONDS,
    salad_route_need_seconds,
)
from tessera_control.salad_live_check import (
    ExposureCapBelowBilledBound,
    _billed_bound_seconds,
    _error_detail,
)
from tessera_control.salad_workload_contract import RESERVED_UPLOAD_GRACE_SECONDS

NOW = 100
RTX_3090 = "0.20"  # published USD per hour seen on r3-gpu-3090 receipts
RTX_3090TI = "0.22"  # operator price on the alternate r3-gpu-3090ti


def _state(workload_seconds, elapsed=0):
    """A route state as the trusted server hands it to the live check: the proposal and the
    guardian deadline (lease issue + declared run + provisioning allowance)."""
    window = salad_route_need_seconds(workload_seconds)
    body = workload_reservation(contract(workload_seconds=workload_seconds), seconds=window)
    return dict(proposal=body["proposal"], guardian_deadline=NOW + window - elapsed), body


def _status(frames=1, **over):
    return dict(max_open_billable_frames=frames, first_running_at=None) | over


def _live_check_need(rate, workload_seconds, frames=1, exposure="0", elapsed=0):
    state, _ = _state(workload_seconds, elapsed)
    seconds = _billed_bound_seconds(state, _status(frames), NOW)
    return Decimal(exposure) + guardian.billed_bound_cents(rate, seconds)


def _guardian_need(rate, workload_seconds, frames=1):
    """The reserve admission's own charge (``SaladSafetyService.admin`` reserve)."""
    seconds = guardian.admission_billed_bound_seconds(
        "workload_v1", workload_seconds, salad_route_need_seconds(workload_seconds), frames
    )
    return guardian.billed_bound_cents(rate, seconds)


def test_the_bound_is_run_plus_upload_grace_plus_gap_not_the_route_deadline():
    state, _ = _state(600)
    assert state["guardian_deadline"] - NOW == 600 + SALAD_PROVISIONING_ALLOWANCE_SECONDS == 2100
    # Before ADR 0291 the live check charged all 2100 s; now 600 + 120 + 60.
    assert _billed_bound_seconds(state, _status(1), NOW) == 780
    assert 780 == 600 + RESERVED_UPLOAD_GRACE_SECONDS + guardian.admission_gap_seconds(1)
    # The deadline still caps the running window: with 300 s left, 300 + the gap.
    assert _billed_bound_seconds(state, _status(1), state["guardian_deadline"] - 300) == 360


def test_smoke_a4_passes_600_seconds_at_020_with_a_10_cent_hold():
    # About 35 s of the lease had elapsed when a4's check ran; the old bound gave 11.5 c > 10 c.
    old = guardian.billed_bound_cents(RTX_3090, 2065)
    assert round(old, 1) == Decimal("11.5") and old > 10
    need = _live_check_need(RTX_3090, 600, elapsed=35)
    assert round(need, 2) == Decimal("4.33") and need <= 10


# (workload seconds, hold cents) of the round-3 main plan's GPU stages.
MAIN_ROUND = [(600, 8), (1800, 15), (3600, 26)]
# Exact need in cents at the guardian's own bound, per (frames, rate, seconds). With up to 8 open
# guardian frames every main-round hold is admitted at both prices. With 16 frames the admission
# gap is 600 s and the 3090ti price (0.22) is REFUSED on all three holds, by the guardian's own
# admission as much as by the live check: that is a hold/frame-count question, not this check.
EXPECTED = {
    (1, RTX_3090): [("4.33", True), ("11.00", True), ("21.00", True)],
    (1, RTX_3090TI): [("4.77", True), ("12.10", True), ("23.10", True)],
    (8, RTX_3090): [("5.91", True), ("12.58", True), ("22.58", True)],
    (8, RTX_3090TI): [("6.50", True), ("13.84", True), ("24.84", True)],
    (16, RTX_3090): [("7.33", True), ("14.00", True), ("24.00", True)],
    (16, RTX_3090TI): [("8.07", False), ("15.40", False), ("26.40", False)],
}


@pytest.mark.parametrize(("frames", "rate"), sorted(EXPECTED))
def test_main_round_holds_match_the_guardian_admission(frames, rate):
    for (seconds, hold), (cents, admitted) in zip(MAIN_ROUND, EXPECTED[frames, rate], strict=True):
        need = _live_check_need(rate, seconds, frames)
        assert need == _guardian_need(rate, seconds, frames)
        assert round(need, 2) == Decimal(cents)
        assert (need <= hold) is admitted
        # The pre-ADR-0291 bound (the whole route window) refused every one of them.
        assert guardian.billed_bound_cents(rate, salad_route_need_seconds(seconds)) > hold


@pytest.mark.parametrize("frames", [1, 2, 4, 5, 8, 16])
@pytest.mark.parametrize("rate", ["0.014", "0.20", "0.22", "0.30", "1.00", "2.5"])
@pytest.mark.parametrize("seconds", [60, 300, 600, 1800, 3599, 3600])
def test_guardian_and_live_check_agree_on_a_table(frames, rate, seconds):
    need = _live_check_need(rate, seconds, frames)
    assert need == _guardian_need(rate, seconds, frames)
    for hold in (1, 8, 10, 15, 26, 100):
        assert (need > hold) == (_guardian_need(rate, seconds, frames) > hold)
    # Later in the lease the live check never needs more than the admission charged.
    assert _live_check_need(rate, seconds, frames, elapsed=1400 + seconds) <= need


@pytest.mark.parametrize(
    ("rate", "admitted"),
    # workload 600 s, 10-cent hold: 780 billed seconds. 46.15 USD/h is exactly 10 c.
    [("0.20", True), ("0.22", True), ("0.46", True), ("0.47", False), ("1.00", False)],
)
def test_the_real_reserve_and_the_live_check_decide_alike(tmp_path, rate, admitted):
    tmp_path.chmod(0o700)
    provider = Provider()
    provider.rate = rate
    service = make_service(
        tmp_path, lambda: float(NOW), ec.generate_private_key(ec.SECP256R1()), provider
    )
    state, body = _state(600)
    hold = body["proposal"]["selection"]["salad"]["execution"]["max_cost_cents"]
    try:
        service.loop()
        if admitted:
            service.admin(body)
            status = service.admin(dict(operation="status", reservation=body["reservation"]))
            assert status["max_open_billable_frames"] == 1 and status["first_running_at"] is None
            assert service._row(body["reservation"])["running_seconds"] == 720
        else:
            with pytest.raises(ValueError, match="budget_insufficient"):
                service.admin(body)
            status = _status(1, published_hourly_rate_usd=rate)
        need = guardian.billed_bound_cents(
            status["published_hourly_rate_usd"], _billed_bound_seconds(state, status, NOW)
        )
        assert (need <= hold) is admitted
    finally:
        service.close()


def test_a_run_already_seen_or_an_unreadable_frame_count_charges_the_whole_deadline():
    state, _ = _state(600)
    for status in (
        _status(1, first_running_at=90.0),
        _status(0),
        _status(17),
        _status(True),
        _status("1"),
        {},
    ):
        assert _billed_bound_seconds(state, status, NOW) == 2100
    assert _billed_bound_seconds(dict(state, proposal={}), _status(1), NOW) == 2100
    assert _billed_bound_seconds(state, _status(1), state["guardian_deadline"] + 5) == 60


def test_the_shortfall_error_is_readable_and_survives_the_receipt_sanitizer():
    error = ExposureCapBelowBilledBound(Decimal("4.33"), 4)
    assert str(error) == "exposure cap below billed bound: need 5 c, hold 4 c"
    assert isinstance(error, ValueError)
    detail = _error_detail(error)
    assert detail["message"] == str(error)
    assert detail["detail"] == "exposure_cap_below_billed_bound"
    assert detail["exception"] == "ExposureCapBelowBilledBound"
