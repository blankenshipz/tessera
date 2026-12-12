"""The guardian closes a frame whose run outcome control left unknown (ADR 0288).

A never-bound frame that admitted ``ready`` and was then cancelled (control could not learn its
group: the attempt ended ``unknown``) used to stay open until route deadline +
``LOST_CREATE_MARGIN_SECONDS``, and for ever when its absence could not be proven. On the
guardian's own clock and reads only:

* provider-confirmed gone: ``ready`` is refused once recovery is set, so the frame's last
  ``ready`` is its last possible create admission; the exact-name 404 and a complete project
  list close it at last ready + the margin, not at the route deadline + the margin;
* unprovable past route deadline + ``UNCONFIRMED_HELD_CLOSE_MARGIN_SECONDS``: closed
  ``reconciled`` as ``unconfirmed_deadline_held``, billed at its per-run cap (its hold), never at
  0 cents, the hold still committed for the late-group watch;
* never when a group was seen or listed under its name, before the needs-operator clock has
  run, before the margin, or when a sighting voided its fast release.

Real guardian service and store on a fake provider; no network.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

pytest.importorskip("cryptography")
from test_lost_create_full_list_clock import _absence, _into_needs_operator, _lost, _row
from test_salad_safety_service import _kinds

from tessera_control.salad_guardian import (
    HELD_REASONS,
    REASON_OPERATOR_LOST_CREATE_HELD,
    REASON_UNCONFIRMED_DEADLINE_HELD,
)
from tessera_control.salad_retryable_reconcile import hold_floor
from tessera_control.salad_safety_service import (
    LOST_CREATE_MARGIN_SECONDS,
    LOST_CREATE_UNCONFIRMED_CLOCK_SECONDS,
    UNCONFIRMED_HELD_CLOSE_MARGIN_SECONDS,
    SaladSafetyService,
)


def _open(s):
    return s._open_billable_frames("z" * 32, account=False)


def _resolution(s, body):
    value = _row(s, body)["lost_create_resolution"]
    return None if value is None else json.loads(value)


def _long_window(s, body, seconds=6 * 3600):
    """The fixture's route window is 30 s; give this frame a long one (a long training stage)."""
    body["deadline"] = _row(s, body)["last_ready_at"] + seconds
    with s.db:
        s.db.execute(
            "UPDATE reservations SET deadline=? WHERE reservation=?",
            (body["deadline"], body["reservation"]),
        )


def _cap(body):
    return body["proposal"]["selection"]["salad"]["execution"]["max_cost_cents"]


# -- eligibility anchor ----------------------------------------------------------------------


def test_eligibility_is_anchored_on_the_last_ready_only_while_recovering():
    row = dict(deadline=10_000.0, recovery=1, last_ready_at=500.0)
    assert SaladSafetyService._lost_create_eligible_at(row) == 500.0 + LOST_CREATE_MARGIN_SECONDS
    # Not recovering: a later ready is still possible, so the route deadline bounds it.
    row.update(recovery=0)
    assert SaladSafetyService._lost_create_eligible_at(row) == 10_000 + LOST_CREATE_MARGIN_SECONDS
    # Never ready: the deadline path (the never-ready fast path is separate, ADR 0205).
    row.update(recovery=1, last_ready_at=None)
    assert SaladSafetyService._lost_create_eligible_at(row) == 10_000 + LOST_CREATE_MARGIN_SECONDS
    # Never later than the deadline path.
    row.update(last_ready_at=20_000.0)
    assert SaladSafetyService._lost_create_eligible_at(row) == 10_000 + LOST_CREATE_MARGIN_SECONDS


# -- (1) provider-confirmed gone -------------------------------------------------------------


def test_a_cancelled_ready_frame_closes_absent_at_last_ready_plus_margin(tmp_path):
    s, clock, provider, (body,) = _lost(tmp_path)
    try:
        provider.list_mode = "complete"
        provider.groups = [f"leftover-{i}" for i in range(20)]
        _long_window(s, body)
        ready_at = _row(s, body)["last_ready_at"]
        eligible = ready_at + LOST_CREATE_MARGIN_SECONDS
        # The route window is still open: the old rule would wait for the deadline.
        assert eligible < body["deadline"]
        assert s._status(_row(s, body))["lost_create_eligible_at"] == eligible
        clock[0] = eligible - 1
        s.loop()
        assert _resolution(s, body) is None
        assert _open(s) == 1
        clock[0] = eligible + 1
        s.loop()
        record = _resolution(s, body)
        assert record is not None and record["kind"] == "automatic"
        status = s._status(_row(s, body))
        assert status["status"] == "reconciled" and status["reason"] == "lost_create_absent"
        assert _open(s) == 0
    finally:
        s.close()


def test_a_name_still_listed_never_closes_absent_early(tmp_path):
    s, clock, provider, (body,) = _lost(tmp_path)
    try:
        provider.list_mode = "complete"
        provider.groups = [body["proposal"]["selection"]["salad"]["group"]]
        _long_window(s, body)
        clock[0] = _row(s, body)["last_ready_at"] + LOST_CREATE_MARGIN_SECONDS + 1
        s.loop()
        assert _resolution(s, body) is None
        assert _open(s) == 1
    finally:
        s.close()


# -- (2) bounded deadline with the billing bound --------------------------------------------


@pytest.mark.parametrize(
    ("mode", "reason"),
    [("partial", "list_partial"), ("unknown", "list_unavailable"), ("raise_name", "read_failed")],
)
def test_an_unprovable_absence_closes_held_at_the_cap_past_the_deadline_margin(
    tmp_path, mode, reason
):
    s, clock, provider, (body,) = _lost(tmp_path)
    try:
        if mode == "raise_name":
            provider.name_mode = "raise"
        else:
            provider.list_mode = mode
        _into_needs_operator(s, clock, body)
        assert _absence(s, body)["reason"] == reason
        held_at = body["deadline"] + UNCONFIRMED_HELD_CLOSE_MARGIN_SECONDS
        assert _absence(s, body)["held_close_eligible_at"] == held_at
        # Not before the margin, however long the frame has needed an operator.
        clock[0] = held_at - 1
        s.loop()
        assert _resolution(s, body) is None
        assert _open(s) == 1
        clock[0] = held_at + 400  # past any needs-operator read backoff
        s.loop()
        record = _resolution(s, body)
        assert record is not None
        assert record["kind"] == "unconfirmed_deadline_held"
        assert record["unconfirmed_reason"] == reason
        assert record["settle_floor"] == "hold" and record["zero_cost_refused"] is True
        assert record["billing_bound"] == "per_run_cap"
        assert Decimal(record["billing_bound_cents"]) == Decimal(_cap(body))
        status = s._status(_row(s, body))
        assert status["status"] == "reconciled"
        assert status["reason"] == REASON_UNCONFIRMED_DEADLINE_HELD
        assert status["orphan"] is False and status["escalation_pending"] is False
        assert _kinds(s).count("unconfirmed_deadline_held") == 1
        assert "lost_create_absent_reconciled" not in _kinds(s)
        # The frame no longer holds a slot, but its hold stays committed (never 0 cents).
        assert _open(s) == 0
        assert s._late_watch_held(_row(s, body)) is True
        assert s._committed(account=False) >= Decimal(_cap(body))
        # Once: later passes change nothing.
        clock[0] += 600
        s.loop()
        assert _kinds(s).count("unconfirmed_deadline_held") == 1
    finally:
        s.close()


def test_a_listed_group_is_never_closed_held(tmp_path):
    s, clock, provider, (body,) = _lost(tmp_path)
    try:
        provider.groups.append(body["proposal"]["selection"]["salad"]["group"])
        _into_needs_operator(s, clock, body)
        assert _absence(s, body)["reason"] == "group_listed"
        clock[0] = body["deadline"] + UNCONFIRMED_HELD_CLOSE_MARGIN_SECONDS + 400
        s.loop()
        clock[0] += 400
        s.loop()
        assert _resolution(s, body) is None
        assert "unconfirmed_deadline_held" not in _kinds(s)
        assert _open(s) == 1
    finally:
        s.close()


def test_no_held_close_before_the_needs_operator_clock_has_run(tmp_path):
    s, clock, provider, (body,) = _lost(tmp_path)
    try:
        held_at = body["deadline"] + UNCONFIRMED_HELD_CLOSE_MARGIN_SECONDS
        # First unconfirmed attempt only after the held margin: the clock must still run.
        clock[0] = held_at + 1
        s.loop()
        assert _absence(s, body)["state"] == "unconfirmed"
        clock[0] += LOST_CREATE_UNCONFIRMED_CLOCK_SECONDS / 2
        s.loop()
        assert _resolution(s, body) is None
        assert _open(s) == 1
    finally:
        s.close()


def test_a_voided_fast_release_is_never_closed_held(tmp_path):
    s, clock, provider, (body,) = _lost(tmp_path)
    try:
        _into_needs_operator(s, clock, body)
        with s.db:
            s.db.execute(
                "UPDATE reservations SET create_rejection_voided=1 WHERE reservation=?",
                (body["reservation"],),
            )
        clock[0] = body["deadline"] + UNCONFIRMED_HELD_CLOSE_MARGIN_SECONDS + 400
        s.loop()
        assert _resolution(s, body) is None
        assert _open(s) == 1
    finally:
        s.close()


def test_a_bound_frame_is_not_applicable(tmp_path):
    s, clock, provider, (body,) = _lost(tmp_path)
    try:
        row = dict(_row(s, body))
        row["provider_id"] = "00000000-0000-0000-0000-000000000001"
        assert s._unconfirmed_held_refusal(row, 1e12) == "held_close_not_applicable"
    finally:
        s.close()


# -- control's never-0-cent marker -----------------------------------------------------------


def test_control_settles_a_held_close_at_its_hold_never_zero():
    assert REASON_OPERATOR_LOST_CREATE_HELD in HELD_REASONS
    assert hold_floor(json.dumps({"status": "reconciled", "reason": "unconfirmed_deadline_held"}))
    assert hold_floor(json.dumps({"status": "reconciled", "reason": "operator_lost_create_held"}))
    assert not hold_floor(json.dumps({"status": "reconciled", "reason": "lost_create_absent"}))
    assert not hold_floor("not json")
