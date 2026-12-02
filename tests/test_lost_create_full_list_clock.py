"""A lost create the project list cannot disprove runs a bounded clock (ADR 0238).

With 100+ groups the project list is partial and never proves a name absent. A never-bound
recovering frame whose resolution keeps failing that way:

* runs ``LOST_CREATE_UNCONFIRMED_CLOCK_SECONDS`` from its first unconfirmed attempt, then enters
  the named ``needs_operator`` lost-create state (event and frame record, once);
* stays reserved, recovering and an open billable frame (nothing is released);
* backs its exact-name reads off in that state, so a full list cannot keep every pass reading
  every such frame, and the pass stays within the admitted unseen-run gap;
* is ended by the operator attestation, which a partial list accepts, and which keeps the
  frame's hold when a create may have been sent.

Real guardian service and store on a fake provider; no network.
"""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

pytest.importorskip("cryptography")
from test_salad_guardian_read_budget import ListingProvider
from test_salad_safety_concurrent_frames import _body, _close_absent, _service
from test_salad_safety_service import _kinds

from tessera_control.salad_safety_service import (
    LOST_CREATE_MARGIN_SECONDS,
    LOST_CREATE_NEEDS_OPERATOR_MAX_BACKOFF_SECONDS,
    LOST_CREATE_READ_SECONDS,
    LOST_CREATE_UNCONFIRMED_CLOCK_SECONDS,
    MAX_OPEN_BILLABLE_FRAMES_LIMIT,
)

PASS_SECONDS = 15  # one guardian pass every 15 s of the fake clock


def _lost(tmp_path, count=1, *, ready=True, watched=0, **kwargs):
    """``count`` never-bound recovering frames (a ready sent, then cancelled) whose create
    never appeared, in a project with 120 groups: the list is partial and the exact read 404s.
    ``watched`` further frames were resolved absent earlier (under the late-group watch)."""
    provider = ListingProvider()
    s, clock, provider = _service(tmp_path, provider, **kwargs)
    provider.now = clock
    provider.group_missing = True
    provider.groups = [f"leftover-{i}" for i in range(120)]
    provider.list_mode = "partial"
    for i in range(watched):
        body = _body(f"{i + 1000:032x}", clock[0])
        s.loop()
        s.admin(body)
        _close_absent(s, body)
    bodies = []
    for i in range(count):
        body = _body(f"{i + 1:032x}", clock[0])
        s.loop()
        s.admin(body)
        if ready:
            s.admin(dict(operation="ready", reservation=body["reservation"]))
        s.admin(dict(operation="cancel", reservation=body["reservation"]))
        bodies.append(body)
    return s, clock, provider, bodies


def _row(s, body):
    return s._row(body["reservation"])


def _absence(s, body):
    return s._status(_row(s, body))["lost_create_absence"]


def _events(s, kind):
    return [
        json.loads(detail)
        for (detail,) in s.db.execute("SELECT detail FROM events WHERE kind=?", (kind,))
    ]


def _name_reads(provider):
    return provider.calls.count("read_name") + provider.calls.count("read_group")


def _run(s, clock, until):
    while clock[0] < until:
        clock[0] += PASS_SECONDS
        s.loop()


def _into_needs_operator(s, clock, body):
    """Run passes from the eligible instant until the frame needs an operator."""
    clock[0] = body["deadline"] + LOST_CREATE_MARGIN_SECONDS
    s.loop()
    first = clock[0]
    while _absence(s, body)["state"] != "needs_operator":
        assert clock[0] < first + 2 * LOST_CREATE_UNCONFIRMED_CLOCK_SECONDS
        clock[0] += PASS_SECONDS
        s.loop()
    return first


# -- (a) the clock ---------------------------------------------------------------------------


def test_a_partial_list_and_a_lost_create_reach_needs_operator_within_the_bound(tmp_path):
    s, clock, provider, (body,) = _lost(tmp_path)
    try:
        assert _absence(s, body)["state"] == "waiting"
        clock[0] = body["deadline"] + LOST_CREATE_MARGIN_SECONDS
        s.loop()
        first = clock[0]
        status = _absence(s, body)
        assert status["state"] == "unconfirmed"
        assert status["reason"] == "list_partial"
        assert status["unconfirmed_since"] == first
        assert status["clock_seconds"] == LOST_CREATE_UNCONFIRMED_CLOCK_SECONDS
        # The clock start is a status field; the frame's event log waits for the named state.
        assert "lost_create_absence_unconfirmed" not in _kinds(s)
        # Not before the clock has run, and one attempt interval after it at the latest.
        while clock[0] < first + LOST_CREATE_UNCONFIRMED_CLOCK_SECONDS:
            assert _absence(s, body)["state"] == "unconfirmed"
            assert "lost_create_needs_operator" not in _kinds(s)
            clock[0] += PASS_SECONDS
            s.loop()
        reached = clock[0]
        assert _absence(s, body)["state"] == "needs_operator"
        assert reached <= first + LOST_CREATE_UNCONFIRMED_CLOCK_SECONDS + LOST_CREATE_READ_SECONDS
        # Once: more passes add no second event, record or unconfirmed event.
        _run(s, clock, reached + 600)
        assert _kinds(s).count("lost_create_needs_operator") == 1
        assert "lost_create_absence_unconfirmed" not in _kinds(s)
        (detail,) = _events(s, "lost_create_needs_operator")
        assert detail["frame"] == body["reservation"]
        assert detail["reason"] == "list_partial"
        assert detail["unconfirmed_since"] == first
        assert detail["clock_seconds"] == LOST_CREATE_UNCONFIRMED_CLOCK_SECONDS
        records = s.db.execute(
            "SELECT detail FROM frame_records WHERE reservation=? "
            "AND kind='lost_create_needs_operator'",
            (body["reservation"],),
        ).fetchall()
        assert len(records) == 1
        # Still reserved, recovering and an open billable frame: nothing was released.
        row = _row(s, body)
        assert row["absence_needs_operator"] == 1
        assert row["recovery"] == 1 and row["provider_id"] is None
        assert row["lost_create_resolution"] is None
        assert s._open_billable_frames("z" * 32, account=False) == 1
        assert _kinds(s).count("lost_create_absent_reconciled") == 0
    finally:
        s.close()


def test_a_listed_group_runs_the_same_clock_with_its_own_reason(tmp_path):
    s, clock, provider, (body,) = _lost(tmp_path)
    try:
        provider.groups.append(body["proposal"]["selection"]["salad"]["group"])
        _into_needs_operator(s, clock, body)
        assert _absence(s, body)["reason"] == "group_listed"
        assert _events(s, "lost_create_needs_operator")[0]["reason"] == "group_listed"
        assert s._open_billable_frames("z" * 32, account=False) == 1
    finally:
        s.close()


@pytest.mark.parametrize("list_mode", ["unknown", "raise"])
def test_an_unavailable_list_runs_the_clock_too(tmp_path, list_mode):
    s, clock, provider, (body,) = _lost(tmp_path)
    try:
        provider.list_mode = list_mode
        _into_needs_operator(s, clock, body)
        assert _absence(s, body)["reason"] == "list_unavailable"
        assert _row(s, body)["lost_create_resolution"] is None
    finally:
        s.close()


def test_a_failed_exact_read_runs_the_clock_too(tmp_path):
    s, clock, provider, (body,) = _lost(tmp_path)
    try:
        provider.name_mode = "raise"
        _into_needs_operator(s, clock, body)
        assert _absence(s, body)["reason"] == "read_failed"
        assert s._open_billable_frames("z" * 32, account=False) == 1
    finally:
        s.close()


def test_a_complete_list_without_the_name_still_resolves_automatically(tmp_path):
    s, clock, provider, (body,) = _lost(tmp_path)
    try:
        provider.list_mode = "complete"
        provider.groups = [f"leftover-{i}" for i in range(20)]
        clock[0] = body["deadline"] + LOST_CREATE_MARGIN_SECONDS
        s.loop()
        assert _row(s, body)["lost_create_resolution"] is not None
        assert _row(s, body)["absence_unconfirmed_since"] is None
        assert "lost_create_absence_unconfirmed" not in _kinds(s)
    finally:
        s.close()


# -- (b) the throttle --------------------------------------------------------------------------


def test_exact_name_reads_back_off_once_an_operator_is_needed(tmp_path):
    s, clock, provider, (body,) = _lost(tmp_path)
    try:
        clock[0] = body["deadline"] + LOST_CREATE_MARGIN_SECONDS
        s.loop()
        # Before the state: the unthrottled rate over 10 minutes.
        provider.calls.clear()
        window = 600
        _run(s, clock, clock[0] + window)
        assert _absence(s, body)["state"] == "unconfirmed"
        before = _name_reads(provider)
        assert before >= window // PASS_SECONDS  # about one per 15 s
        _into_needs_operator(s, clock, body)
        provider.calls.clear()
        _run(s, clock, clock[0] + window)
        assert _absence(s, body)["state"] == "needs_operator"
        after = _name_reads(provider)
        # Doubling from 60 s to the 300 s bound: a handful of reads in 10 minutes, each of the
        # two read kinds (the bound read and the resolution read) at most once per interval.
        assert after <= 2 * (window // 60)
        assert after < before / 2
        # At the bound steady state: a few attempts per max backoff (each attempt is the bound
        # read and the resolution read, with the read's own retries), far under one per 15 s.
        provider.calls.clear()
        steady = 3 * LOST_CREATE_NEEDS_OPERATOR_MAX_BACKOFF_SECONDS
        _run(s, clock, clock[0] + steady)
        assert _name_reads(provider) <= 6 * (
            steady // LOST_CREATE_NEEDS_OPERATOR_MAX_BACKOFF_SECONDS
        )
    finally:
        s.close()


# -- (c) the operator attestation -------------------------------------------------------------


def _attest(s, body):
    return s.admin(
        dict(operation="reconcile", reservation=body["reservation"], attestation="ops"),
        accepted_at=s.clock(),
    )


def test_an_attestation_clears_needs_operator_and_keeps_the_hold_after_a_sent_create(tmp_path):
    s, clock, provider, (body,) = _lost(tmp_path)
    try:
        _into_needs_operator(s, clock, body)
        cap = Decimal(body["proposal"]["selection"]["salad"]["execution"]["max_cost_cents"])
        assert cap > 0
        assert s._committed(account=False) >= cap
        assert _row(s, body)["last_ready_at"] is not None
        provider.list_mode = "partial"  # the operator path accepts a reached partial list
        s.loop()
        _attest(s, body)
        row = _row(s, body)
        assert row["absence_unconfirmed_since"] is None
        assert row["absence_needs_operator"] == 0
        record = json.loads(row["lost_create_resolution"])
        assert record["kind"] == "operator"
        assert record["list_read"] == "absent_partial"
        assert record["needs_operator"] is True
        assert record["zero_cost_refused"] is True
        assert record["settle_floor"] == "hold"
        # Never 0 cents: the hold stays committed for the watch.
        assert s._committed(account=False) >= cap
        assert s._committed() >= cap
        shown = s._status(row).get("lost_create_absence") or {}
        assert shown.get("state") != "needs_operator"
    finally:
        s.close()


def test_an_attestation_of_a_never_ready_frame_needs_no_hold(tmp_path):
    s, clock, provider, (body,) = _lost(tmp_path, ready=False)
    try:
        clock[0] = body["deadline"] + LOST_CREATE_MARGIN_SECONDS
        s.loop()
        provider.list_mode = "partial"
        s.loop()
        assert _row(s, body)["last_ready_at"] is None
        row = _row(s, body)
        if row["lost_create_resolution"] is None:
            _attest(s, body)
        record = json.loads(_row(s, body)["lost_create_resolution"])
        assert "zero_cost_refused" not in record
        assert "settle_floor" not in record
        assert _row(s, body)["absence_unconfirmed_since"] is None
    finally:
        s.close()


def test_an_attestation_still_needs_a_reached_list_and_a_definite_404(tmp_path):
    s, clock, provider, (body,) = _lost(tmp_path)
    try:
        _into_needs_operator(s, clock, body)
        provider.list_mode = "unknown"
        s.loop()
        with pytest.raises(ValueError, match="lost_create_absence_unconfirmed"):
            _attest(s, body)
        provider.list_mode = "partial"
        provider.name_mode = "unknown"
        with pytest.raises(ValueError, match="lost_create_absence_unconfirmed"):
            _attest(s, body)
        row = _row(s, body)
        assert row["lost_create_resolution"] is None
        assert row["absence_needs_operator"] == 1
        assert s._open_billable_frames("z" * 32, account=False) == 1
    finally:
        s.close()


# -- (d) pass time under slow reads --------------------------------------------------------------


def test_pass_time_stays_within_the_unseen_run_gap_under_slow_reads(tmp_path):
    """The service admits at most MAX_OPEN_BILLABLE_FRAMES_LIMIT open frames: 4 recovering
    needs-operator frames beside 9 watched ones (13 frames under reads) at 2 s per request."""
    s, clock, provider, bodies = _lost(
        tmp_path, 4, watched=9, max_open_billable_frames=MAX_OPEN_BILLABLE_FRAMES_LIMIT
    )
    try:
        clock[0] = bodies[0]["deadline"] + LOST_CREATE_MARGIN_SECONDS
        s.loop()
        assert all(_row(s, b)["recovery"] == 1 for b in bodies)
        with s.db:
            s.db.execute(
                "UPDATE reservations SET absence_unconfirmed_since=?,"
                "absence_unconfirmed_reason='list_partial',absence_needs_operator=1 "
                "WHERE lost_create_resolution IS NULL",
                (clock[0] - LOST_CREATE_UNCONFIRMED_CLOCK_SECONDS,),
            )
        provider.latency = 2.0  # every provider request takes 2 s
        gap = s.unseen_run_gap_seconds
        assert gap > 60
        over = s.pass_metrics()["passes_over_gap"]  # the clock jump above is one such gap
        durations = []
        for _ in range(60):
            clock[0] += PASS_SECONDS
            started = clock[0]
            s.loop()
            durations.append(clock[0] - started)
        assert max(durations) <= gap
        assert s.pass_metrics()["passes_over_gap"] == over
        assert all(_absence(s, b)["state"] == "needs_operator" for b in bodies)
        assert s._open_billable_frames("z" * 32, account=False) == 4
    finally:
        s.close()
