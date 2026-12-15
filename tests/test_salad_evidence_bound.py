"""Pure rules of evidence-based Salad settlement: the bound, eligibility and the true-up split.
Synthetic values only: no database, no network, no money."""

from __future__ import annotations

import json
import math
import random
from decimal import Decimal
from fractions import Fraction

import pytest

from tessera_control.campaign_infra_retry import SALAD_INTERRUPTED
from tessera_control.campaign_salad import PROVIDER_MOVED_CLASSES, SaladStageDriver
from tessera_control.salad_evidence_bound import (
    allocate_release,
    evidence_bound_cents,
    evidence_refusal,
    trueup_target_cents,
)
from tessera_control.salad_guardian import RECONCILE_PROVIDER

BASIS = "guardian_bounded_hold"


def _bound(hold, estimate, rate="0.22", uplift=25, tail=120):
    return evidence_bound_cents(
        hold, Decimal(estimate), Decimal(rate), uplift_percent=uplift, tail_seconds=tail
    )


def _final(**changes):
    final = {
        "status": "stopped",
        "reason": "workload_exited",
        "orphan": False,
        "allocation_uncertain": False,
        "escalation_pending": False,
        "budget_fenced": False,
        "rate_unknown": False,
        "published_hourly_rate_usd": "0.22",
        "estimated_exposure_cents": "1.0",
        "observed_at": "2026-01-01T00:00:00",
    }
    final.update(changes)
    return {key: value for key, value in final.items() if value is not ...}


def _attempt(**changes):
    return {"id": "attempt-a", "hold_cents": 13, "salad_verdict": "ok", **changes}


def _row(**final):
    return {"guardian_final_json": json.dumps(_final(**final))}


def _refusal(attempt=None, row=None, **changes):
    arguments = {
        "settled_cents": 13,
        "settlement_basis": BASIS,
        "verdict_read": True,
        "termination_confirmed": True,
        "charges": (),
        **changes,
    }
    return evidence_refusal(attempt or _attempt(), row or _row(), **arguments)


def test_bound_formula_one_cent_run_is_three_cents():
    # tail = 0.22 * 100 / 3600 * 120 = 0.73 c; ceil(1.25 + 0.73) + 1 = 3 c.
    assert _bound(13, "1.0") == 3
    assert _refusal() is None


def test_bound_never_exceeds_hold():
    assert _bound(2, "1.0") == 2
    assert _bound(1, "0") == 1
    assert _bound(13, "500") == 13
    for hold in range(1, 40):
        for tenths in range(0, 400, 7):
            assert 1 <= _bound(hold, Decimal(tenths) / 10) <= hold


def test_bound_rounds_up_and_adds_one_cent():
    # No run at all still costs the tail rounded up, plus the cent: never zero.
    assert _bound(100, "0") == 2
    # 4 * 1.25 = 5 exactly and a rate whose tail is exactly 1 c: ceil(6) + 1 = 7.
    assert _bound(100, "4", rate="0.30") == 7
    # The smallest amount above a whole cent rounds up to the next one.
    assert _bound(100, "4.0000001", rate="0.30") == 8
    # A larger uplift and tail only raise the bound.
    assert _bound(100, "4", rate="0.30", uplift=50, tail=240) == 9
    for bad in (
        {"uplift": 24},
        {"tail": 119},
        {"uplift": True},
        {"rate": "0"},
        {"rate": "-1"},
        {"rate": "NaN"},
        {"estimate": "-0.1"},
        {"estimate": "Infinity"},
        {"hold": 0},
        {"hold": True},
    ):
        arguments = {"hold": 13, "estimate": "1.0", **bad}
        with pytest.raises(ValueError):
            _bound(**arguments)
    with pytest.raises(ValueError):
        evidence_bound_cents(13, 1.0, Decimal("0.22"), uplift_percent=25, tail_seconds=120)
    with pytest.raises(ValueError):
        evidence_bound_cents(13, Decimal(1), 0.22, uplift_percent=25, tail_seconds=120)


def test_bound_matches_exact_rational_arithmetic():
    shuffler = random.Random(11)
    for _ in range(2000):
        hold = shuffler.randint(1, 500)
        estimate = Decimal(shuffler.randint(0, 5_000_000)) / 10_000
        rate = Decimal(shuffler.randint(1, 50_000)) / 10_000
        uplift = shuffler.randint(25, 200)
        tail = shuffler.randint(120, 900)
        exact = Fraction(estimate) * Fraction(100 + uplift, 100) + Fraction(rate) * 100 * Fraction(
            tail, 3600
        )
        expected = min(hold, math.ceil(exact) + 1)
        assert _bound(hold, estimate, rate, uplift, tail) == expected
        # Never below the estimate itself unless the hold is.
        assert expected >= min(hold, math.ceil(estimate))


@pytest.mark.parametrize(
    "flag",
    [
        {"orphan": True},
        {"allocation_uncertain": True},
        {"escalation_pending": True},
        {"budget_fenced": True},
        {"rate_unknown": True},
        {"actual_billed_cost_cents": 1},
        {"published_hourly_rate_usd": ...},
        {"published_hourly_rate_usd": "0"},
        {"estimated_exposure_cents": ...},
    ],
)
def test_refusal_for_each_unclean_flag(flag):
    row = _row(**flag)
    code = _refusal(row=row)
    assert code in {"guardian_final_not_clean", "allocation_uncertain"}
    # Never looser than the driver's own strict read of the same final.
    assert SaladStageDriver._clean_guardian(None, _attempt(), row) is None


def test_refusal_for_reconciled_final_even_when_provider_confirmed():
    row = _row(status="reconciled", reason=RECONCILE_PROVIDER)
    assert _refusal(row=row) == "guardian_final_not_clean"
    row = _row(status="reconciled", reason=RECONCILE_PROVIDER, allocation_uncertain=True)
    assert _refusal(row=row) == "guardian_final_not_clean"
    assert _refusal(row=_row(status="armed")) == "guardian_frame_not_closed"
    assert _refusal(row=_row(reason="allocation_changed")) == "not_plain_stop"
    assert _refusal(row={"guardian_final_json": None}) == "no_guardian_final"
    assert _refusal(row={"guardian_final_json": "{"}) == "guardian_final_unreadable"


def test_refusal_without_control_verdict_read():
    assert _refusal(verdict_read=False) == "no_control_verdict"
    assert _refusal(verdict_read=None) == "no_control_verdict"
    assert _refusal(verdict_read=1) == "no_control_verdict"


def test_refusal_without_provider_termination_receipt():
    assert _refusal(termination_confirmed=False) == "stop_not_twice_confirmed"
    assert _refusal(termination_confirmed=None) == "stop_not_twice_confirmed"


def test_refusal_for_interrupted_moved_and_safety_stopped_attempts():
    special = "special_stop_path"
    assert _refusal(attempt=_attempt(failure_class=SALAD_INTERRUPTED)) == special
    assert _refusal(attempt=_attempt(failure_detail=f"salad:{SALAD_INTERRUPTED}")) == special
    for moved in PROVIDER_MOVED_CLASSES:
        assert _refusal(attempt=_attempt(failure_class=moved)) == special
        assert _refusal(attempt=_attempt(failure_detail=f"salad:{moved}: detail")) == special
    assert _refusal(row=_row(safety_stop_cause="heartbeat_silence")) == special
    assert _refusal(row=_row(retained_before_move=True)) == special


def test_refusal_for_settlement_charge_and_estimate_lines():
    assert _refusal(settled_cents=12) == "not_full_hold_settlement"
    assert _refusal(settlement_basis="recorded_charge") == "not_full_hold_settlement"
    assert _refusal(settled_cents=None) == "not_full_hold_settlement"
    assert _refusal(attempt=_attempt(hold_cents=0), settled_cents=0) == "not_full_hold_settlement"
    assert _refusal(charges=None) == "human_charge_present"
    assert _refusal(charges=[{"cents": 2}]) == "human_charge_present"
    assert _refusal(attempt=_attempt(charged_cents=0)) == "human_charge_present"
    confirmed = {**_row(), "settlement_confirmed_at": "2026-01-01T00:00:00"}
    assert _refusal(row=confirmed) == "human_charge_present"
    assert _refusal(row=_row(estimated_exposure_cents="13.01")) == "estimate_above_hold"
    assert _refusal(attempt=_attempt(salad_verdict=None)) == "guardian_final_not_clean"


def _rows(count, hold=13, bound=3, group="g"):
    return [
        {"attempt_id": f"attempt-{group}-{i:02d}", "hold_cents": hold, "bound_cents": bound}
        | {"group": group}
        for i in range(count)
    ]


def _total(allocations):
    return sum(a.released_to_cents for a in allocations)


def test_allocate_single_group_sums_to_target_and_stays_within_bound_and_hold():
    rows = _rows(10)
    # Billed 12 c: T = 12 + 2 + 10 = 24, below the bounds, so the bounds are the floor.
    low = allocate_release(rows, 12, margin_percent=10)
    assert trueup_target_cents(12, 10, margin_percent=10) == 24
    assert _total(low) == 30 and all(a.released_to_cents == 3 for a in low)
    # Billed 45 c: T = 45 + 5 + 10 = 60.
    mid = allocate_release(rows, 45, margin_percent=10)
    assert _total(mid) == 60 and all(a.released_to_cents == 6 for a in mid)
    # Billed above all holds: nothing is lowered.
    high = allocate_release(rows, 150, margin_percent=10)
    assert trueup_target_cents(150, 10, margin_percent=10) == 175
    assert _total(high) == 130 and all(a.released_to_cents == 13 for a in high)
    # Uneven rooms and a target that does not divide: exact sum, every amount in range.
    uneven = [
        {"attempt_id": "attempt-a", "hold_cents": 13, "bound_cents": 3, "group": "g"},
        {"attempt_id": "attempt-b", "hold_cents": 7, "bound_cents": 7, "group": "g"},
        {"attempt_id": "attempt-c", "hold_cents": 40, "bound_cents": 5, "group": "g"},
        {"attempt_id": "attempt-d", "hold_cents": 9, "bound_cents": 2, "group": "g"},
    ]
    for billed in range(0, 80):
        result = allocate_release(uneven, billed, margin_percent=10)
        target = trueup_target_cents(billed, 4, margin_percent=10)
        assert _total(result) == min(69, max(target, 17))
        assert _total(result) >= min(69, billed)
        assert all(a.bound_cents <= a.released_to_cents <= a.hold_cents for a in result)
        assert [a.attempt_id for a in result] == sorted(a.attempt_id for a in result)
    assert allocate_release([], 12, margin_percent=10) == []
    for bad in (
        [{"attempt_id": "attempt-a", "hold_cents": 3, "bound_cents": 4, "group": "g"}],
        [{"attempt_id": "attempt-a", "hold_cents": 3, "bound_cents": 0, "group": "g"}],
        [{"attempt_id": "attempt-a", "hold_cents": 3.0, "bound_cents": 1, "group": "g"}],
        _rows(1) + _rows(1),
    ):
        with pytest.raises(ValueError):
            allocate_release(bad, 12, margin_percent=10)
    with pytest.raises(ValueError):
        allocate_release(rows, 12, margin_percent=9)
    with pytest.raises(ValueError):
        allocate_release(rows, -1, margin_percent=10)
    with pytest.raises(ValueError):
        allocate_release(rows, 12.0, margin_percent=10)


def test_allocate_each_group_carries_whole_billed_total():
    rows = _rows(5, group="one") + _rows(5, group="two")
    result = allocate_release(rows, 12, margin_percent=10)
    for group in ("one", "two"):
        # T = 24 for each group, not a share of it.
        assert _total([a for a in result if a.group == group]) == 24
    assert _total(result) == 48
    # A group too small to hold the whole total stays at its holds.
    rows = _rows(1, group="small") + _rows(9, group="large")
    result = allocate_release(rows, 45, margin_percent=10)
    assert _total([a for a in result if a.group == "small"]) == 13
    assert _total([a for a in result if a.group == "large"]) == 60


def test_allocate_is_deterministic_under_row_order():
    rows = [
        {
            "attempt_id": f"attempt-{i:02d}",
            "hold_cents": 10 + i % 4,
            "bound_cents": 2 + i % 3,
            "group": ("project-a", i % 2),
        }
        for i in range(11)
    ]
    expected = allocate_release(rows, 37, margin_percent=10)
    shuffler = random.Random(7)
    for _ in range(25):
        shuffled = list(rows)
        shuffler.shuffle(shuffled)
        assert allocate_release(shuffled, 37, margin_percent=10) == expected
    # Equal rooms and one spare cent: the lowest attempt id takes it.
    tied = allocate_release(_rows(3), 2, margin_percent=10)
    assert trueup_target_cents(2, 3, margin_percent=10) == 6
    assert [a.released_to_cents for a in tied] == [3, 3, 3]
    tied = allocate_release(_rows(3), 6, margin_percent=10)
    assert [a.released_to_cents for a in tied] == [4, 3, 3]
