# ruff: noqa: F811
"""``incomplete_pull`` under parallel input pulls: the guardian starved its own heartbeats.

The loop, the unix admin socket (control's heartbeats) and the HTTPS custody server share one
thread. With two or more containers pulling inputs, the HTTPS drain served input requests back
to back, charged to the same pass budget that closes the unix door, so heartbeats went unanswered
until an input call was refused definitely (401) on a stale heartbeat and the pull ended.

(a) unix calls are drained between HTTPS requests, on a unix share HTTPS time cannot spend;
(b) an input call refused only on a stale heartbeat is answered 503 (as is begin-once since
    ADR 0336; every other path stays 401);
(c) that refusal is counted on the frame and named by control (``heartbeat_stale``);
(d) settled never-bound frames are not re-walked (``close_writers``, row reads) every pass.

Fake provider, fake clock, fake listeners only; no network."""

from __future__ import annotations

import json
from decimal import Decimal

import pytest

pytest.importorskip("cryptography")
from test_guardian_https_drain_between_frames import FakeHTTPSServer
from test_guardian_ipc_drain import PROXY_UID, FakeListener, _heartbeat, _running_frames
from test_salad_input_delivery import (  # noqa: F401 - fixtures
    ask,
    case,
    give,
    tiny_chunks,
)
from test_salad_input_pull_after_failure import RANGES, classify, fail, pull, stopped_final
from test_salad_reported_custody_failure import (
    FETCH_RECEIPT,
    PERMANENT,
    REPORTED,
    RETRYABLE,
    outcome,
)
from test_salad_safety_concurrent_frames import _body, _close_absent, _service

from tessera_control.campaign_salad_executor import project_guardian_final
from tessera_control.salad_safety_service import (
    ADMIN_ACCEPT_WINDOW_SECONDS,
    CHUNK_REQUEST_SECONDS,
    HTTPS_OWN_DRAIN_SECONDS,
    HTTPS_PASS_DRAIN_SECONDS,
    IPC_PASS_DRAIN_SECONDS,
    LOOP_PASS_ALLOWANCE_SECONDS,
    LOST_CREATE_WATCH_INTERVAL_SECONDS,
    LOST_CREATE_WATCH_SECONDS,
    UNIX_PASS_DRAIN_SECONDS,
    UNSEEN_RUN_GAP_SECONDS,
    WORKLOAD_HEARTBEAT_FRESH_SECONDS,
    custody_refusal_status,
    serve,
)

# -- (a) heartbeats are served between HTTPS requests -------------------------------------------


def test_the_split_budget_keeps_the_admitted_gap():
    # The unix guarantee plus one unix call, HTTPS's own share and its last request, and one
    # worst-case pass still fit the admitted gap, exactly as the shared budget did.
    assert (
        UNIX_PASS_DRAIN_SECONDS
        + ADMIN_ACCEPT_WINDOW_SECONDS
        + HTTPS_OWN_DRAIN_SECONDS
        + CHUNK_REQUEST_SECONDS
        + LOOP_PASS_ALLOWANCE_SECONDS
        <= UNSEEN_RUN_GAP_SECONDS
    )
    assert HTTPS_PASS_DRAIN_SECONDS + CHUNK_REQUEST_SECONDS + LOOP_PASS_ALLOWANCE_SECONDS <= (
        UNSEEN_RUN_GAP_SECONDS
    )
    assert 0 < HTTPS_OWN_DRAIN_SECONDS < HTTPS_PASS_DRAIN_SECONDS


def test_https_time_never_closes_the_unix_door(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path, latency=0.0)
    try:
        service._loop_pass()  # a fresh pass: budgets reset
        service.note_ipc(0.01)  # the pass's first (always served) unix call
        service.note_https(5.0)  # the slot
        while service.https_may_start():
            service.note_https(2.5)
        # HTTPS spent its share, and the pass's charged IPC time is past the old shared unix
        # budget that used to close the door on heartbeats for the rest of the pass.
        assert not service.https_may_start()
        for _ in range(3):
            service.note_https(CHUNK_REQUEST_SECONDS)  # even past it (a drain's last requests)
        assert service._pass_ipc_seconds >= IPC_PASS_DRAIN_SECONDS
        # A heartbeat may still start: the unix guarantee is judged on unix time only.
        assert service.ipc_may_start()
        while service.ipc_may_start():
            service.note_ipc(1.0)
        assert service._pass_unix_seconds == pytest.approx(UNIX_PASS_DRAIN_SECONDS + 0.01)
    finally:
        service.close()


def test_a_spent_unix_guarantee_still_bounds_the_pass(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path, latency=0.0)
    try:
        service._loop_pass()
        while service.ipc_may_start():
            service.note_ipc(ADMIN_ACCEPT_WINDOW_SECONDS)  # worst-case unix calls
        service.note_https(CHUNK_REQUEST_SECONDS)
        while service.https_may_start():
            service.note_https(CHUNK_REQUEST_SECONDS)
        whole = service._pass_ipc_seconds + service._pass_https_slot_seconds
        assert whole <= HTTPS_PASS_DRAIN_SECONDS + CHUNK_REQUEST_SECONDS
    finally:
        service.close()


class InputStream(FakeHTTPSServer):
    """A continuous stream of workload requests (each ``cost`` seconds), with a controller that
    beats every frame on the unix socket every ``beat`` seconds of the fake clock."""

    def __init__(self, service, clock, log, listener, bodies, cost, beat=10.0):
        super().__init__(service, clock, log)
        self.listener, self.bodies, self.cost, self.beat = listener, bodies, cost, beat
        self.next_beat, self.sent, self.oldest = clock[0], [], 0.0

    def request_pending(self, wait=0.0):
        self.waits.append(wait)
        if not self.queue:
            self.put(dict(operation="status", reservation=self.bodies[0]["reservation"]))
        return True

    def _serve(self, request):
        # The heartbeat a bound input call is judged against, at the moment it is served.
        for body in self.bodies:
            age = self.clock[0] - self.service._row(body["reservation"])["heartbeat"]
            self.oldest = max(self.oldest, age)
        request.cost = self.cost
        super()._serve(request)
        if self.clock[0] >= self.next_beat:
            for body in self.bodies:
                self.sent.append((self.clock[0], self.listener.put(_heartbeat(body))))
            self.next_beat = self.clock[0] + self.beat


def test_heartbeats_are_answered_between_back_to_back_https_requests(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path, count=3, latency=0.0)
    try:
        log, answered = [], []
        listener = FakeListener(log)
        server = InputStream(service, clock, log, listener, bodies, cost=1.5)
        real_admin = service.admin

        def admin(body, accepted_at=None):
            reply = real_admin(body, accepted_at=accepted_at)
            if body.get("operation") == "heartbeat":
                answered.append(clock[0])
            return reply

        service.admin = admin
        passes = []

        def shutdown():
            passes.append(1)
            return len(passes) > 12

        serve_started = clock[0]
        serve(service, server, shutdown=shutdown, unix_listener=listener, proxy_uid=PROXY_UID)
        # The listener never emptied: the drain ran each pass to its budget, well past the old
        # 16 s at which HTTPS time closed the unix door, over several passes.
        assert len(server.served) * server.cost > 4 * IPC_PASS_DRAIN_SECONDS
        assert clock[0] - serve_started > 2 * WORKLOAD_HEARTBEAT_FRESH_SECONDS
        # Every heartbeat the controller sent was answered, none refused, each within one
        # HTTPS request of its arrival (never held back to the next pass).
        assert server.sent
        for sent_at, connection in server.sent[: -len(bodies)]:
            assert connection.sent, sent_at
            assert "error" not in connection.reply(), connection.reply()
        waits = []
        for sent_at, connection in server.sent:
            if connection.sent:
                waits.append(min(t for t in answered if t >= sent_at) - sent_at)
        assert max(waits) <= server.cost
        # So no workload request ever met a heartbeat anywhere near the refusal age.
        assert server.oldest < server.beat + 2 * server.cost < WORKLOAD_HEARTBEAT_FRESH_SECONDS
        for body in bodies:
            assert service._row(body["reservation"])["stop_cause"] is None
    finally:
        service.close()


# -- (b) a stale-heartbeat refusal of an input call is transient --------------------------------


def _stale(case):
    """The platform's last heartbeat is just past the refusal age; nothing else changes (the
    loop stays live and the stop deadline is not reached)."""
    with case.service.db:
        case.service.db.execute(
            "UPDATE reservations SET heartbeat=? WHERE reservation=?",
            (case.clock[0] - WORKLOAD_HEARTBEAT_FRESH_SECONDS - 1, case.body["reservation"]),
        )


def _beat(case):
    case.service.admin(dict(operation="heartbeat", reservation=case.body["reservation"]))


def _refusals(case):
    return case.service._row(case.body["reservation"])["input_heartbeat_refusals"]


def test_a_stale_heartbeat_refuses_an_input_call_503_and_other_paths_401(case):
    give(case)
    _stale(case)
    with pytest.raises(ValueError, match="workload_rejected") as raised:
        ask(case)
    assert getattr(raised.value, "custody_transient", False) is True
    assert custody_refusal_status(raised.value, 401) == 503
    # A write path refused on the same stale heartbeat stays a definite 401 (begin-once is
    # answered 503 there too, ADR 0336: tests/test_guardian_begin_once_transient.py).
    with pytest.raises(ValueError, match="workload_rejected") as raised:
        case.service.workload("/v1/workload/output", {"binding": case.request}, case.token)
    assert getattr(raised.value, "custody_transient", False) is False
    assert custody_refusal_status(raised.value, 401) == 401
    # Only the input call is counted.
    assert _refusals(case) == 1
    # The runtime's retry after a fresh heartbeat is served.
    _beat(case)
    assert ask(case)["digest"] == case.snapshot.digest


def test_an_input_call_with_a_bad_token_stays_401_and_is_not_counted(case):
    give(case)
    _stale(case)
    with pytest.raises(ValueError) as raised:
        ask(case, token=case.token[:-4] + "AAAA")
    assert custody_refusal_status(raised.value, 401) == 401
    assert not _refusals(case)


def test_an_input_call_past_its_stop_deadline_stays_401_even_on_a_stale_heartbeat(case):
    give(case)
    _stale(case)
    with case.service.db:
        case.service.db.execute(
            "UPDATE reservations SET deadline=? WHERE reservation=?",
            (case.clock[0] - 1, case.body["reservation"]),
        )
    with pytest.raises(ValueError, match="workload_rejected") as raised:
        ask(case)
    # The deadline is checked first: a definite refusal, never the transient one, not counted.
    assert getattr(raised.value, "custody_transient", False) is False
    assert custody_refusal_status(raised.value, 401) == 401
    assert not _refusals(case)


# -- (c) the refusal is recorded on the frame and named by control ------------------------------


def test_the_refusal_is_counted_projected_and_named_instead_of_incomplete_pull(case):
    pull(case, 1)
    _stale(case)
    for _ in range(2):
        with pytest.raises(ValueError):
            ask(case, "chunk", seq=1)
    status = case.service.admin(dict(operation="status", reservation=case.body["reservation"]))
    assert status["input_heartbeat_refusals"] == 2
    _beat(case)
    fail(case, "input_fetch")
    stored = stopped_final(case)
    assert stored["input_heartbeat_refusals"] == 2
    assert stored["input_pull"] == {"served": 1, "planned": RANGES}
    result = classify(stored)
    assert result[:2] == RETRYABLE
    assert (
        f"heartbeat_stale (1 of {RANGES} input ranges served, 2 input call(s) refused on the "
        "platform's stale controller heartbeat)"
    ) in result[2]
    assert "incomplete_pull" not in result[2]


def test_a_run_without_the_refusal_keeps_its_stored_shape(case):
    pull(case, 1)
    fail(case, "input_fetch")
    stored = stopped_final(case)
    assert "input_heartbeat_refusals" not in stored
    assert "incomplete_pull (1 of" in classify(stored)[2]


@pytest.mark.parametrize("value", [0, -1, "2", True, 1_000_001, None])
def test_the_projection_keeps_only_a_closed_count(value):
    base = dict(REPORTED, stop_cause="workload_failed:input_fetch")
    projected = project_guardian_final(dict(base, input_heartbeat_refusals=value))
    assert "input_heartbeat_refusals" not in projected


def test_the_evidence_is_for_a_short_input_fetch_only():
    final = dict(
        REPORTED,
        stop_cause="workload_failed:input_fetch",
        input_pull=dict(served=5, planned=30),
        input_heartbeat_refusals=3,
    )
    result = outcome(final, FETCH_RECEIPT)
    assert result[:2] == RETRYABLE
    assert "heartbeat_stale (5 of 30 input ranges served, 3 input call(s)" in result[2]
    # ``input`` may be a corrupt chunk the runtime caught itself: never made retryable by it.
    assert outcome(dict(final, stop_cause="workload_failed:input"))[:2] == PERMANENT


@pytest.mark.parametrize("pulled", [dict(served=30, planned=30), dict(served=31, planned=30), None])
def test_the_evidence_never_makes_a_complete_or_unrecorded_pull_retryable(pulled):
    # ADR 0317's proof (the entry starts only after a complete pull) holds only for a short
    # pull: a refusal the runtime retried through earlier names nothing once every range was
    # served, or when the guardian recorded no pull at all.
    final = dict(REPORTED, stop_cause="workload_failed:input_fetch", input_heartbeat_refusals=3)
    if pulled is not None:
        final["input_pull"] = pulled
    assert outcome(final, FETCH_RECEIPT)[:2] == PERMANENT


# -- (d) settled never-bound frames are not re-walked every pass --------------------------------


def _settled_never_bound(tmp_path, count=3):
    service, clock, _ = _service(tmp_path, max_open_billable_frames=1, total_cap_cents=10_000)
    bodies = []
    for index in range(count):
        body = _body(f"{index + 1:032x}", clock[0])
        service.loop()
        service.admin(body)
        _close_absent(service, body)  # resolved absent at t=100 (``automatic``: watch holds)
        bodies.append(body)
    return service, clock, bodies


def _spy(service, bodies):
    names = {body["reservation"] for body in bodies}
    closed, rows = [], []
    real_close, real_row = service.custody.close_writers, service._row

    def close_writers(binding):
        closed.append(binding.operation)
        return real_close(binding)

    def row(reservation=None, **kwargs):
        if reservation in names:
            rows.append(reservation)
        return real_row(reservation, **kwargs)

    service.custody.close_writers = close_writers
    service._row = row
    return closed, rows


def test_close_writers_runs_once_per_settled_never_bound_frame(tmp_path):
    service, clock, bodies = _settled_never_bound(tmp_path)
    try:
        closed, rows = _spy(service, bodies)
        for _ in range(40):
            clock[0] += 2
            service.loop()
        # Closed once by this process (the last frame only now: the others were closed by the
        # passes that admitted the next one), never re-written on later passes.
        last = json.loads(service._row(bodies[-1]["reservation"])["binding"])["operation"]
        assert closed == [last]
    finally:
        service.close()


def test_a_frame_is_visited_only_when_its_watch_read_is_due(tmp_path):
    service, clock, bodies = _settled_never_bound(tmp_path)
    try:
        service.loop()  # every frame judged once: due times known
        closed, rows = _spy(service, bodies)
        seen = []
        real = service._loop_frame

        def frame(reservation, now):
            seen.append(reservation)
            return real(reservation, now)

        service._loop_frame = frame
        passes = 40
        per_pass = []
        for _ in range(passes):
            clock[0] += 2
            seen_before, rows_before = len(seen), len(rows)
            service.loop()
            per_pass.append((seen[seen_before:], rows[rows_before:]))
        assert closed == []
        # Each frame's watch reads every LOST_CREATE_WATCH_INTERVAL_SECONDS (80 s here) and the
        # passes span 80 s: one or two visits each, never one a pass.
        for body in bodies:
            assert 1 <= seen.count(body["reservation"]) <= 2
        assert len(seen) < passes
        # A frame's row is read only in a pass that visits it (the total-cap sum reads none,
        # although these ``automatic`` frames still hold their caps): an idle pass reads none.
        for visited, read in per_pass:
            assert set(read) <= set(visited)
        assert sum(1 for visited, read in per_pass if not visited and not read) >= passes // 2
    finally:
        service.close()


def _writes(service):
    """Every reservation write (the loop's own liveness write to ``service_state`` aside)."""
    statements = []

    def trace(sql):
        if "reservations" in sql and not sql.lstrip().upper().startswith("SELECT"):
            statements.append(sql)

    service.db.set_trace_callback(trace)
    return statements


def test_watch_held_frames_cost_no_row_read_or_write_on_idle_passes(tmp_path):
    # ``total_cap_cents`` is set (``_settled_never_bound``), so every pass sums the total. Frame 0
    # is a hold floor (held forever), frames 1 and 2 ``automatic`` (held for the 24 h watch).
    service, clock, bodies = _settled_never_bound(tmp_path)
    names = [body["reservation"] for body in bodies]
    try:
        floor = json.dumps({"kind": "operator", "resolved_at": 100.0, "settle_floor": "hold"})
        with service.db:
            service.db.execute(
                "UPDATE reservations SET lost_create_resolution=? WHERE reservation=?",
                (floor, names[0]),
            )
        service.loop()  # every frame judged once
        caps = {name: Decimal(service._reserved_cap(service._row(name))) for name in names}
        accrued = {name: Decimal(service._row(name)["accrued_cents"]) for name in names}
        held = sum(max(accrued[name], caps[name]) for name in names)
        assert service._committed() == held
        closed, rows = _spy(service, bodies)
        seen = []
        real = service._loop_frame

        def frame(reservation, now):
            seen.append(reservation)
            return real(reservation, now)

        service._loop_frame = frame
        writes = _writes(service)
        idle = 0
        for _ in range(40):
            clock[0] += 2
            seen_before, rows_before, writes_before = len(seen), len(rows), len(writes)
            service.loop()
            if len(seen) == seen_before:
                idle += 1
                assert rows[rows_before:] == []
                assert writes[writes_before:] == []
        assert idle >= 20 and closed == []
        # Still the held total, from the cache: no row read, no write.
        rows.clear()
        writes.clear()
        assert service._committed() == held
        assert rows == [] and writes == []
        # Once the watch has ended the ``automatic`` holds are released; the floor's never is.
        clock[0] = 100.0 + LOST_CREATE_WATCH_SECONDS + 1
        released = max(accrued[names[0]], caps[names[0]]) + accrued[names[1]] + accrued[names[2]]
        assert service._committed() == released
        rows.clear()
        assert service._committed() == released and rows == []
        # A re-resolved row is judged again at once (the cache is keyed on the resolution).
        with service.db:
            service.db.execute(
                "UPDATE reservations SET lost_create_resolution=? WHERE reservation=?",
                (json.dumps({"kind": "create_rejected", "resolved_at": 100.0}), names[0]),
            )
        assert service._committed() == sum(accrued.values())
        assert rows == [names[0]]
    finally:
        service.db.set_trace_callback(None)
        service.close()


def test_a_frame_whose_watch_ended_costs_no_row_read_and_still_counts(tmp_path):
    service, clock, bodies = _settled_never_bound(tmp_path)
    try:
        clock[0] = 100.0 + LOST_CREATE_WATCH_SECONDS + 1  # the watch and its hold have ended
        service.resolver.expires_at = clock[0] + 86400
        service.loop()
        service.loop()
        committed = service._committed()
        closed, rows = _spy(service, bodies)
        for _ in range(5):
            clock[0] += LOST_CREATE_WATCH_INTERVAL_SECONDS
            service.loop()
        assert closed == [] and rows == []
        assert service._committed() == committed  # the frozen accrual still counted
        assert rows == []
        assert service.pass_metrics()["open_frames"] == 0
        # A changed row (a late group voided the resolution) is judged again at once.
        with service.db:
            service.db.execute(
                "UPDATE reservations SET lost_create_resolution=NULL WHERE reservation=?",
                (bodies[0]["reservation"],),
            )
        clock[0] += 1
        service.loop()
        assert bodies[0]["reservation"] in rows
        assert all(body["reservation"] not in rows for body in bodies[1:])
    finally:
        service.close()


def test_a_needs_operator_frame_still_counts_open_while_skipped(tmp_path):
    service, clock, bodies = _settled_never_bound(tmp_path, count=1)
    try:
        service.loop()
        with service.db:
            service.db.execute(
                "UPDATE reservations SET watch_needs_operator=1 WHERE reservation=?",
                (bodies[0]["reservation"],),
            )
        clock[0] += 1
        service.loop()
        # Skipped (its watch read is not due), yet counted open as ``_counts_open`` counts it.
        assert bodies[0]["reservation"] in service._pass_idle
        assert service.pass_metrics()["open_frames"] == 1
    finally:
        service.close()
