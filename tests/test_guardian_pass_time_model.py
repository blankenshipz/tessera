"""v0.150.0 lane 3: the pass-time model (``EXTRA_FRAME_PASS_REQUESTS``) is true again.

The re-derivation harness: every frame turn of ``_loop_frame`` is run against the shared fake
provider, each provider action is weighted by the HTTP requests it makes on the wire (a stop is
an identity GET plus the POST; an instance observe is a group GET plus an instances GET), and
every request is charged its full transport deadline. A later change to a deadline or to what a
turn does must keep this file green. Fake provider and clock only; no network."""

from __future__ import annotations

import threading

import pytest

pytest.importorskip("cryptography")
from test_salad_safety_concurrent_frames import (
    TwoGroupProvider,
    _bind,
    _reserve,
    _service,
)
from test_salad_safety_service import GROUP

from tessera_control import salad_safety_service as service_module
from tessera_control.salad_safety_service import (
    CHUNK_REQUEST_SECONDS,
    EXTRA_FRAME_BATCH_REQUESTS,
    EXTRA_FRAME_PASS_REQUESTS,
    EXTRA_FRAME_PASS_SECONDS,
    EXTRA_FRAME_SERIAL_REQUESTS,
    FRAME_READ_CONCURRENCY_LIMIT,
    LOOP_PASS_ALLOWANCE_SECONDS,
    MAX_OPEN_BILLABLE_FRAMES_LIMIT,
    PROVIDER_READ_SECONDS,
    UNIX_ADMIN_BUDGET_SECONDS,
    UNIX_ADMIN_FRAME_SECONDS,
    UNSEEN_RUN_GAP_SECONDS,
    concurrent_run_gap_seconds,
    unseen_run_gap_seconds,
)

# HTTP requests each provider action makes on the wire (salad_http): a stop is the identity GET
# plus the POST; read_instance is the group GET plus the instances GET; read_absence is the
# exact-name GET plus the list GET.
WIRE_REQUESTS = {
    "gpu_class": 1,
    "read_group": 1,
    "read_instance": 2,
    "stop": 2,
    "read_absence": 2,
    "list_groups": 1,
    "read_name": 1,
}
# Off the loop thread (a short-lived daemon thread under its own deadline): not pass time.
OFF_LOOP = {"read_events", "read_logs"}
FRAMES = range(1, MAX_OPEN_BILLABLE_FRAMES_LIMIT + 1)


def _requests(calls, *, price=False):
    """Wire requests of a turn's loop-thread calls; with ``price`` the turn is charged its own
    price read even when the fake took the price from elsewhere (the worst mix)."""
    loop = [call for call in calls if call not in OFF_LOOP]
    return sum(WIRE_REQUESTS[call] for call in loop) + (price and "gpu_class" not in loop)


def _cold(service, reservation):
    """The worst mix: this frame's price read is due and no shared price is cached."""
    service.next_rate[reservation] = 0
    service._shared_prices.clear()
    service.next_poll[reservation] = 0
    service.next_close_check.pop(reservation, None)


def _stopping_turn(tmp_path):
    """A bound frame whose tick observes and stops while its allocation is uncertain: the
    turn that used to add the close check's reads on top of the stop."""
    service, clock, provider = _service(tmp_path)
    body = _reserve(service, clock, "a" * 32)
    _bind(service, body)
    reservation = body["reservation"]
    row = service._row(reservation)
    status = dict(status="unknown", allocation_uncertain=True)
    closes = []

    def tick(operation):
        # The guardian's worst tick: an exact observe, then the stop it decides on.
        service._send(service._row(reservation), "read_instance", GROUP)
        service._send(service._row(reservation), "stop", GROUP)

    service.guardian.tick = tick
    service.guardian.status = lambda operation: dict(status)
    service.guardian.arm = lambda *args, **kwargs: None
    service._close_uncertain_stopped = lambda row: closes.append(row["reservation"])
    service._watch_container_exit = lambda reservation: None
    service._read_start_events = lambda reservation: None
    return service, clock, provider, reservation, row, closes


def _turn(service, clock, provider, reservation):
    _cold(service, reservation)
    del provider.calls[:]
    service._loop_frame(reservation, clock[0])
    return list(provider.calls)


def test_the_model_is_five_requests_inside_the_pinned_sixteen_seconds():
    assert EXTRA_FRAME_PASS_REQUESTS == 5
    assert EXTRA_FRAME_PASS_SECONDS == 16.0
    assert EXTRA_FRAME_PASS_REQUESTS * PROVIDER_READ_SECONDS <= EXTRA_FRAME_PASS_SECONDS
    assert [unseen_run_gap_seconds(n) for n in FRAMES] == [60 + 16 * (n - 1) for n in FRAMES]


def test_a_close_check_never_shares_a_turn_with_a_stop(tmp_path):
    service, clock, provider, reservation, _, closes = _stopping_turn(tmp_path)
    try:
        calls = _turn(service, clock, provider, reservation)
        assert "stop" in calls and closes == []
        # No stop in the next turn: the throttled close check runs then.
        service.guardian.tick = lambda operation: service._send(
            service._row(reservation), "read_instance", GROUP
        )
        clock[0] += 5
        calls = _turn(service, clock, provider, reservation)
        assert "stop" not in calls and closes == [reservation]
    finally:
        service.close()


def test_no_turn_makes_more_than_the_modelled_requests(tmp_path):
    service, clock, provider, reservation, _, _ = _stopping_turn(tmp_path)
    try:
        calls = _turn(service, clock, provider, reservation)
        assert calls.count("gpu_class") <= 1
        assert _requests(calls, price=True) <= EXTRA_FRAME_PASS_REQUESTS
    finally:
        service.close()


def _unbound_recovering(tmp_path):
    service, clock, provider = _service(tmp_path)
    body = _reserve(service, clock, "b" * 32)
    reservation = body["reservation"]
    with service.db:
        service.db.execute("UPDATE reservations SET recovery=1 WHERE reservation=?", (reservation,))
    ticks = []
    real_tick = service.guardian.tick

    def tick(operation):
        ticks.append(operation)
        return real_tick(operation)

    service.guardian.tick = tick
    return service, clock, provider, reservation, ticks


def test_a_probe_that_binds_leaves_the_tick_to_the_next_pass(tmp_path):
    service, clock, provider, reservation, ticks = _unbound_recovering(tmp_path)
    try:
        calls = _turn(service, clock, provider, reservation)
        assert service._row(reservation)["provider_id"]  # the probe bound the group
        assert ticks == [] and service.next_poll[reservation] == 0
        assert _requests(calls, price=True) <= 3  # price read plus the probe's exact read
        clock[0] += 5
        service.next_rate[reservation] = clock[0] + 5  # the price is fresh now
        del provider.calls[:]
        service._loop_frame(reservation, clock[0])
        assert len(ticks) == 1  # the next pass ticks it
        assert _requests(provider.calls, price=True) <= EXTRA_FRAME_PASS_REQUESTS
    finally:
        service.close()


@pytest.mark.parametrize("frames", list(FRAMES))
def test_worst_case_pass_fits_the_modelled_allowance_for_every_frame_count(tmp_path, frames):
    # Every frame's turn is the measured worst turn, each request a full transport deadline.
    service, clock, provider, reservation, _, _ = _stopping_turn(tmp_path)
    try:
        calls = _turn(service, clock, provider, reservation)
        measured = _requests(calls, price=True) * PROVIDER_READ_SECONDS
    finally:
        service.close()
    provider_time = frames * measured
    assert (
        provider_time <= (LOOP_PASS_ALLOWANCE_SECONDS - 1) + (frames - 1) * EXTRA_FRAME_PASS_SECONDS
    )
    assert (
        UNIX_ADMIN_FRAME_SECONDS
        + UNIX_ADMIN_BUDGET_SECONDS
        + CHUNK_REQUEST_SECONDS
        + LOOP_PASS_ALLOWANCE_SECONDS
        + (frames - 1) * EXTRA_FRAME_PASS_SECONDS
        <= unseen_run_gap_seconds(frames)
    )


def test_the_modelled_pass_plus_ipc_and_https_fits_the_admitted_gap():
    for frames in FRAMES:
        measured = LOOP_PASS_ALLOWANCE_SECONDS + (frames - 1) * (
            EXTRA_FRAME_PASS_REQUESTS * PROVIDER_READ_SECONDS
        )
        assert (
            UNIX_ADMIN_FRAME_SECONDS + UNIX_ADMIN_BUDGET_SECONDS + CHUNK_REQUEST_SECONDS + measured
            <= unseen_run_gap_seconds(frames)
        )


# -- concurrent frame reads (ADR 0349) ----------------------------------------------------------


class ManyGroups(TwoGroupProvider):
    """Every frame has its own group; records which thread made each provider call."""

    def __init__(self, frames):
        super().__init__()
        self.ids = {"attempt-" + _operation(i): format(0xC000 + i, "032x") for i in range(frames)}
        self.sent = []  # (action, group, thread name)
        self.barrier = None  # every early read waits until this many are in flight
        self.broken = None  # the group whose early read raises
        self.held = None  # (group, event): an early read that hangs

    def factory(self, selection):
        inner, owner = super().factory(selection), self

        class Transport:
            def gpu_class(self, *args):
                return inner.gpu_class(*args)

            def read_absence(self, *args):
                return inner.read_absence(*args)

            def send(self, action, chosen, provider_id, secret):
                group, name = chosen.salad.group, threading.current_thread().name
                owner.sent.append((action, group, name))
                if name == "frame-read":
                    if owner.barrier is not None:
                        owner.barrier.wait(5)
                    if owner.held is not None and owner.held[0] == group:
                        owner.held[1].wait(10)
                if owner.broken == group and action == "read_instance":
                    raise RuntimeError("isolated_read_failure")
                return inner.send(action, chosen, provider_id, secret)

        return Transport()


def _operation(index):
    return format(0xA000 + index, "032x")


def _wide(tmp_path, frames, reads):
    provider = ManyGroups(frames)
    service, clock, _ = _service(
        tmp_path, provider, max_open_billable_frames=frames, frame_read_concurrency=reads
    )
    # The request limit has its own tests; here every due poll is made.
    service.limiter.admit = lambda *args: True
    bodies = []
    for index in range(frames):
        body = _reserve(service, clock, _operation(index), seconds=300, workload_seconds=60)
        service.admin(
            dict(
                operation="bind",
                reservation=body["reservation"],
                provider_id=provider.ids["attempt-" + _operation(index)],
                allocation_id=None,
            )
        )
        bodies.append(body)
    _due(service, bodies)
    del provider.sent[:], provider.calls[:]
    return service, clock, provider, bodies


def _due(service, bodies):
    for body in bodies:
        service.next_poll[body["reservation"]] = 0


def _outcome(service, bodies):
    """What a pass decided for each frame, without identifiers or times."""
    found = []
    for body in bodies:
        row = service._row(body["reservation"])
        status = service.guardian.status(row["operation"])
        found.append((row["recovery"], row["seen_running"], status["status"], status["reason"]))
    return found


def test_the_gap_of_sixteen_frames_falls_below_the_serial_five_minutes():
    assert unseen_run_gap_seconds(16) == concurrent_run_gap_seconds(16) == 300
    assert {k: concurrent_run_gap_seconds(16, k) for k in (2, 4, 8)} == {2: 236, 4: 204, 8: 188}
    for frames in FRAMES:
        for reads in range(1, FRAME_READ_CONCURRENCY_LIMIT + 1):
            gap = concurrent_run_gap_seconds(frames, reads)
            assert gap <= unseen_run_gap_seconds(frames)
            if frames <= 4 or reads == 1:
                assert gap == unseen_run_gap_seconds(frames)


@pytest.mark.parametrize("value", [0, FRAME_READ_CONCURRENCY_LIMIT + 1, True, "2", 2.0, None])
def test_the_read_concurrency_is_closed(tmp_path, value):
    with pytest.raises(ValueError, match="invalid_frame_read_concurrency"):
        _service(tmp_path, max_open_billable_frames=8, frame_read_concurrency=value)


@pytest.mark.parametrize("reads", [2, 4, 8])
def test_a_sixteen_frame_worst_pass_fits_the_concurrent_gap(tmp_path, reads):
    service, clock, provider, bodies = _wide(tmp_path, 16, reads)
    try:
        by_operation = {_operation(i): body["reservation"] for i, body in enumerate(bodies)}
        # The guardian's own frame order, taken from a serial pass over the same frames. Each
        # pass starts one frame later, so the pass count is put back for the concurrent one.
        serial_order, pass_count = [], service._pass_count
        service.guardian.tick = serial_order.append
        service.frame_read_concurrency = 1
        clock[0] += 5
        _due(service, bodies)
        service.loop()
        assert sorted(serial_order) == [_operation(i) for i in range(16)]
        assert all(call[2] != "frame-read" for call in provider.sent)
        service.frame_read_concurrency, service._pass_count = reads, pass_count
        del provider.sent[:]
        ticks = []

        def tick(operation):
            # The guardian's worst tick for every frame at once: an exact observe, then a stop.
            row = service._row(by_operation[operation])
            ticks.append((operation, threading.current_thread() is threading.main_thread()))
            service._send(row, "read_instance", row["provider_id"])
            service._send(row, "stop", row["provider_id"])

        service.guardian.tick = tick
        # Every batch's reads must really overlap: a serial pass would break the barrier.
        provider.barrier = threading.Barrier(reads)
        clock[0] += 5
        _due(service, bodies)
        service.loop()
        early = [call for call in provider.sent if call[2] == "frame-read"]
        turn = [call for call in provider.sent if call[2] != "frame-read"]
        assert [call[0] for call in early] == ["read_instance"] * 16
        assert len({call[1] for call in early}) == 16
        # State and stops stay on the pass thread, in the serial pass's frame order.
        assert ticks == [(operation, True) for operation in serial_order]
        assert [call[:2] for call in turn] == [
            ("stop", "attempt-" + operation) for operation in serial_order
        ]
        # Charge every request its full deadline, and every frame its own price read.
        serial = (1 + WIRE_REQUESTS["stop"]) * PROVIDER_READ_SECONDS
        batch = WIRE_REQUESTS["read_instance"] * PROVIDER_READ_SECONDS
        assert 1 + WIRE_REQUESTS["stop"] <= EXTRA_FRAME_SERIAL_REQUESTS
        assert WIRE_REQUESTS["read_instance"] <= EXTRA_FRAME_BATCH_REQUESTS
        further = 15 * serial + (16 // reads - 1) * batch
        assert UNSEEN_RUN_GAP_SECONDS + further <= service.unseen_run_gap_seconds < 300
    finally:
        service.close()


def test_a_failed_read_ends_like_the_serial_pass_and_stays_with_its_frame(tmp_path):
    outcomes = {}
    for reads in (1, 4):
        root = tmp_path / str(reads)
        root.mkdir(mode=0o700)
        service, clock, provider, bodies = _wide(root, 8, reads)
        try:
            provider.state = "running"
            provider.broken = "attempt-" + _operation(2)
            seen = []
            for _ in range(4):
                clock[0] += 5
                _due(service, bodies)
                service.loop()
                seen.append(_outcome(service, bodies))
            stops = [call[1] for call in provider.sent if call[0] == "stop"]
            outcomes[reads] = (seen, stops)
        finally:
            service.close()
    assert outcomes[1] == outcomes[4]
    last = outcomes[4][0][-1]
    assert all(frame[1] for index, frame in enumerate(last) if index != 2)
    assert not last[2][1]  # never seen running


def test_a_read_that_hangs_is_a_timeout_and_its_late_answer_is_never_used(tmp_path, monkeypatch):
    monkeypatch.setattr(service_module, "FRAME_READ_WAIT_SECONDS", 0.2)
    service, clock, provider, bodies = _wide(tmp_path, 8, 4)
    release = threading.Event()
    try:
        provider.state = "running"
        provider.held = ("attempt-" + _operation(1), release)
        for _ in range(3):
            clock[0] += 5
            _due(service, bodies)
            service.loop()
            alive = [t for t in threading.enumerate() if t.name == "frame-read"]
            assert len(alive) <= 4
        seen = [bool(service._row(body["reservation"])["seen_running"]) for body in bodies]
        assert seen[0] and all(seen[4:])
        assert service._frame_reads == {}
    finally:
        release.set()
        for thread in threading.enumerate():
            if thread.name == "frame-read":
                thread.join(5)
        service.close()


def test_ipc_is_answered_between_batches_only(tmp_path):
    service, clock, _, bodies = _wide(tmp_path, 8, 4)
    try:
        order = []
        poll = service._frame_poll

        def frame_poll(reservation, *args):
            order.append("frame")
            return poll(reservation, *args)

        service._frame_poll = frame_poll
        service._drain_ipc_mid_pass = lambda: order.append("ipc")
        clock[0] += 5
        _due(service, bodies)
        service.loop()
        assert order == ["frame"] * 4 + ["ipc"] + ["frame"] * 4
    finally:
        service.close()


@pytest.mark.parametrize("frames,reads", [(4, 8), (8, 1)])
def test_four_frames_or_the_default_never_read_ahead(tmp_path, frames, reads):
    service, clock, provider, bodies = _wide(tmp_path, frames, reads)
    try:
        assert service.frame_read_concurrency == 1
        clock[0] += 5
        _due(service, bodies)
        service.loop()
        reads_made = [call for call in provider.sent if call[0] == "read_instance"]
        assert reads_made and all(call[2] != "frame-read" for call in reads_made)
    finally:
        service.close()


def test_an_old_read_is_recorded_as_old(tmp_path):
    service, clock, _, _ = _wide(tmp_path, 8, 4)
    try:
        assert service._read_time() == clock[0]
        service._read_began = clock[0] - 7
        assert service._read_time() == clock[0] - 7
    finally:
        service._read_began = None
        service.close()
