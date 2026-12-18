"""The guardian serves pending HTTPS requests between frames of a pass and after it.

``serve()`` used to answer exactly one HTTPS request per loop pass. With several frames on a slow
provider a pass takes tens of seconds, so workload custody calls (input and output chunks,
begin-once, heartbeats) and the live check's HTTPS admin exchange queued behind passes and timed
out. HTTPS is now drained like unix IPC (ADR 0238), on the loop thread, under the pass's IPC budget:
the first request of a pass is the old uncharged slot, every further one is charged and starts only
while the pass's IPC time is under HTTPS_PASS_DRAIN_SECONDS. Fake provider, fake clock; the TLS
tests use a local listener on 127.0.0.1 only."""

from __future__ import annotations

import socket
import ssl
import threading
import time

import pytest

pytest.importorskip("cryptography")
from test_guardian_ipc_drain import (
    PROXY_UID,
    FakeListener,
    _heartbeat,
    _running_frames,
    _watch,
)
from test_salad_safety_service import provision_tls

import tessera_control.salad_safety_service as svc
from tessera_control.salad_safety_service import (
    ADMIN_ACCEPT_WINDOW_SECONDS,
    ADMIN_LOOP_FRESH_SECONDS,
    CHUNK_REQUEST_SECONDS,
    HTTPS_OWN_DRAIN_SECONDS,
    HTTPS_PASS_DRAIN_SECONDS,
    IPC_PASS_CALL_LIMIT,
    IPC_PASS_DRAIN_SECONDS,
    LOOP_PASS_ALLOWANCE_SECONDS,
    UNIX_PASS_DRAIN_SECONDS,
    UNSEEN_RUN_GAP_SECONDS,
    SafetyHTTPSClient,
    SafetyHTTPServer,
    drain_https,
    serve,
)


class FakeHTTPSRequest:
    """One pending HTTPS admin call: stamped at accept like ``SafetyHTTPServer.get_request``."""

    def __init__(self, body, cost=0.0):
        self.body, self.cost, self.reply, self.accepted_at = body, cost, None, None


class FakeHTTPSServer:
    """The HTTPS server stand-in: a queue of pending requests. It offers both the old
    ``handle_request`` (one request, or the idle wait) and the non-blocking drain interface."""

    timeout = 0.2

    def __init__(self, service, clock, log, between=1.0):
        self.service, self.clock, self.log, self.between = service, clock, log, between
        self.queue, self.served, self.waits = [], [], []

    def put(self, body, cost=0.0):
        request = FakeHTTPSRequest(body, cost)
        self.queue.append(request)
        return request

    def _serve(self, request):
        self.log.append("https")
        request.accepted_at = self.service.clock()
        self.clock[0] += request.cost
        try:
            request.reply = self.service.admin(request.body, accepted_at=request.accepted_at)
        except Exception as error:  # noqa: BLE001 - recorded like the handler's refusal
            request.reply = {"error": type(error).__name__, "detail": str(error)}
        self.served.append(request)

    def handle_request(self):
        if self.queue:
            self._serve(self.queue.pop(0))
        else:
            self.clock[0] += self.between

    def request_pending(self, wait=0.0):
        self.waits.append(wait)
        if not self.queue and wait:
            self.clock[0] += min(wait, self.between)
        return bool(self.queue)

    def serve_pending_request(self):
        self._serve(self.queue.pop(0))


def _one_iteration():
    ran = []

    def shutdown():
        ran.append(1)
        return len(ran) > 1

    return shutdown


def _https_between_frames(log):
    """HTTPS requests served after a pass's first frame and before its last."""
    mid, frames, pending = 0, 0, 0
    for event in log:
        if event == "frame":
            frames += 1
            if frames > 1:
                mid += pending
            pending = 0
        elif event == "https":
            pending += 1
        elif event == "pass_end":
            frames = pending = 0
    return mid


def test_the_timing_proof_still_holds():
    # Unix alone ends under HTTPS_PASS_DRAIN_SECONDS; a further HTTPS request starts under it and
    # ends within the chunk bound, so with one worst-case pass the admitted gap is unchanged.
    assert IPC_PASS_DRAIN_SECONDS + ADMIN_ACCEPT_WINDOW_SECONDS <= HTTPS_PASS_DRAIN_SECONDS
    assert (
        HTTPS_PASS_DRAIN_SECONDS + CHUNK_REQUEST_SECONDS + LOOP_PASS_ALLOWANCE_SECONDS
        <= UNSEEN_RUN_GAP_SECONDS
    )


def _ipc_time(service):
    """The pass's whole IPC time: charged calls plus the uncharged HTTPS slot."""
    return service._pass_ipc_seconds + (service._pass_https_slot_seconds or 0.0)


def test_several_pending_https_requests_are_all_served_in_one_pass(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path)
    try:
        log = []
        server = FakeHTTPSServer(service, clock, log)
        pending = [server.put(_heartbeat(body)) for body in bodies]
        pending.append(server.put(dict(operation="ready", reservation=bodies[0]["reservation"])))
        pending.append(server.put(dict(operation="status", reservation=bodies[1]["reservation"])))
        serve(service, server, shutdown=_one_iteration())
        # Every request was answered in the one loop iteration, none refused, each judged
        # against a live loop tick (not the old one request per pass).
        assert server.queue == []
        assert [r.body for r in server.served] == [r.body for r in pending]
        for request in pending:
            assert "error" not in request.reply, request.reply
            if "observed_at" in request.reply:
                assert 0 <= request.accepted_at - request.reply["observed_at"]
                assert request.accepted_at - request.reply["observed_at"] <= (
                    ADMIN_LOOP_FRESH_SECONDS
                )
    finally:
        service.close()


def test_https_requests_are_served_between_frames_not_only_after_the_pass(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path)
    try:
        log = []
        _watch(service, None, log)
        server = FakeHTTPSServer(service, clock, log)
        real_frame = service._loop_frame
        arrived = []

        def frame(reservation, now):
            # A workload request arrives while each frame is being polled.
            arrived.append(server.put(_heartbeat(bodies[len(arrived) % len(bodies)])))
            return real_frame(reservation, now)

        service._loop_frame = frame
        serve(service, server, shutdown=_one_iteration())
        # The requests that arrived during frames 1..3 were served before the pass ended.
        assert _https_between_frames(log) >= 3
        assert log.index("https") < log.index("pass_end")
        assert all("error" not in r.reply for r in server.served)
        # Mid-pass readiness checks never wait; only the first one after the pass may (the old
        # idle pacing of ``handle_request``).
        assert [wait for wait in server.waits if wait] == [server.timeout]
    finally:
        service.close()


def test_the_pass_budget_stops_a_flood_of_slow_https_requests(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path, latency=0.0)
    try:
        log = []
        _watch(service, None, log)
        server = FakeHTTPSServer(service, clock, log)
        flood, cost = 200, 2.5
        for index in range(flood):
            server.put(_heartbeat(bodies[index % 4]), cost=cost)
        serve(service, server, shutdown=_one_iteration())
        served = len(server.served)
        # The slot plus the charged requests that started under HTTPS's own share (the unix
        # guarantee and one unix call stay reserved); the rest wait for the next pass, and every
        # frame was still polled.
        assert 2 < served < flood
        assert service._pass_https_slot_seconds == cost
        assert service._pass_ipc_seconds == (served - 1) * cost
        last_start = _ipc_time(service) - cost
        assert last_start < HTTPS_OWN_DRAIN_SECONDS
        assert _ipc_time(service) >= HTTPS_OWN_DRAIN_SECONDS
        assert (
            HTTPS_OWN_DRAIN_SECONDS + UNIX_PASS_DRAIN_SECONDS + ADMIN_ACCEPT_WINDOW_SECONDS
            == HTTPS_PASS_DRAIN_SECONDS
        )
        assert len(server.queue) == flood - served
        assert log.count("frame") == 4
        assert service.pass_metrics()["last_pass_ipc_calls"] == served - 1
    finally:
        service.close()


def test_an_https_flood_leaves_room_for_the_pass_unix_call(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path, latency=0.0)
    try:
        log = []
        server = FakeHTTPSServer(service, clock, log)
        listener = FakeListener(log)
        for index in range(200):
            server.put(_heartbeat(bodies[index % 4]), cost=5.0)
        real_frame = service._loop_frame
        seen, late = [], []

        def frame(reservation, now):
            seen.append(reservation)
            if len(seen) == 4:
                # A controller heartbeat arrives after HTTPS spent the pass's budget.
                late.append(listener.put(_heartbeat(bodies[0])))
            return real_frame(reservation, now)

        service._loop_frame = frame
        serve(
            service,
            server,
            shutdown=_one_iteration(),
            unix_listener=listener,
            proxy_uid=PROXY_UID,
        )
        # The HTTPS drain kept one unix call's room: the late heartbeat was still answered in
        # the pass, and the pass's IPC time stayed within its proven bound.
        assert late and late[0].sent and "error" not in late[0].reply()
        assert service._pass_https_slot_seconds is not None
        assert _ipc_time(service) <= HTTPS_PASS_DRAIN_SECONDS + CHUNK_REQUEST_SECONDS
    finally:
        service.close()


def test_the_call_limit_stops_a_flood_of_instant_https_requests(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path, latency=0.0)
    try:
        server = FakeHTTPSServer(service, clock, [])
        for index in range(3 * IPC_PASS_CALL_LIMIT):
            server.put(dict(operation="status", reservation=bodies[index % 4]["reservation"]))
        serve(service, server, shutdown=_one_iteration())
        # The uncharged slot plus IPC_PASS_CALL_LIMIT charged requests, never the whole flood.
        assert len(server.served) == IPC_PASS_CALL_LIMIT + 1
    finally:
        service.close()


def test_unix_ipc_is_still_served_first_and_the_budget_is_shared(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path)
    try:
        log = []
        _watch(service, None, log)
        listener = FakeListener(log)
        server = FakeHTTPSServer(service, clock, log)
        unix = [listener.put(_heartbeat(body)) for body in bodies]
        https = [server.put(_heartbeat(body)) for body in bodies]
        serve(
            service,
            server,
            shutdown=_one_iteration(),
            unix_listener=listener,
            proxy_uid=PROXY_UID,
        )
        assert all(c.sent and "error" not in c.reply() for c in unix)
        assert all(r.reply is not None and "error" not in r.reply for r in https)
        # At the first drain point the pending heartbeats on the unix socket come first.
        first = log.index("ipc")
        assert first < log.index("https")
        # Both channels charge one budget: unix calls plus HTTPS beyond the slot.
        assert service.pass_metrics()["last_pass_ipc_calls"] == len(unix) + len(https) - 1
    finally:
        service.close()


def test_the_aggregate_cap_check_runs_before_the_first_mid_pass_https_request(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path, latency=0.0)
    try:
        log = []
        server = FakeHTTPSServer(service, clock, log)
        server.put(_heartbeat(bodies[0]))
        server.put(_heartbeat(bodies[1]))
        service._loop_pass()  # a fresh pass: the slot and budget are reset
        assert drain_https(service, server, prepare=lambda: log.append("prepare")) == 2
        assert log == ["prepare", "https", "https"]
        # Nothing pending: no prepare, no wait, nothing served.
        assert drain_https(service, server, prepare=lambda: log.append("prepare")) == 0
        assert log.count("prepare") == 1
    finally:
        service.close()


def test_a_minimal_server_keeps_the_one_request_per_pass(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path, latency=0.0)
    try:
        log = []
        server = FakeHTTPSServer(service, clock, log)
        server.request_pending = None  # an old server without the drain interface
        for body in bodies:
            server.put(_heartbeat(body))
        serve(service, server, shutdown=_one_iteration())
        assert len(server.served) == 1
        assert service.ipc_drain is None
    finally:
        service.close()


@pytest.fixture
def tls(tmp_path):
    root = tmp_path / "tls"
    root.mkdir(mode=0o700)
    pin = provision_tls(root)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_cert_chain(root / "cert.pem", root / "key.pem")
    return root, pin, context


def _client(root, pin, port):
    return SafetyHTTPSClient(
        "localhost",
        port,
        token_file=root / "admin-token",
        ca_file=root / "cert.pem",
        certificate_sha256=pin,
    )


def test_real_tls_clients_waiting_together_are_all_answered_in_one_pass(tmp_path, tls):
    root, pin, context = tls
    service, clock, provider, bodies = _running_frames(tmp_path, latency=0.0)
    server = SafetyHTTPServer(
        ("127.0.0.1", 0), service, (root / "admin-token").read_bytes(), context=context
    )
    port = server.server_port
    replies, errors = {}, {}

    def call(index, body):
        try:
            replies[index] = _client(root, pin, port).exchange(_heartbeat(body))
        except Exception as error:  # noqa: BLE001 - reported by the assertions below
            errors[index] = type(error).__name__

    threads = [threading.Thread(target=call, args=(i, body)) for i, body in enumerate(bodies)]
    try:
        for thread in threads:
            thread.start()
        # Every client has connected and is waiting in the listen backlog.
        time.sleep(0.5)
        serve(service, server, shutdown=_one_iteration())
    finally:
        server.server_close()
        for thread in threads:
            thread.join(15)
        service.close()
    assert errors == {}
    assert sorted(replies) == list(range(len(bodies)))
    assert all("error" not in reply for reply in replies.values())


def test_an_idle_tls_client_cannot_stall_the_loop_past_the_header_bound(tmp_path, tls, monkeypatch):
    root, pin, context = tls
    monkeypatch.setattr(svc, "HEADER_READ_SECONDS", 0.4)
    service, clock, provider, bodies = _running_frames(tmp_path, latency=0.0)
    server = SafetyHTTPServer(
        ("127.0.0.1", 0), service, (root / "admin-token").read_bytes(), context=context
    )
    port = server.server_port
    idle = [socket.create_connection(("127.0.0.1", port), timeout=5) for _ in range(3)]
    answered = {}

    def call():
        answered["reply"] = _client(root, pin, port).exchange(_heartbeat(bodies[0]))

    thread = threading.Thread(target=call)
    try:
        thread.start()
        time.sleep(0.3)
        started = time.monotonic()
        serve(service, server, shutdown=_one_iteration())
        elapsed = time.monotonic() - started
    finally:
        server.server_close()
        for connection in idle:
            connection.close()
        thread.join(15)
        service.close()
    # Three silent connections (no TLS hello) were each dropped at the header bound, not at
    # the 2 s per-recv timeout, and the real client behind them was still answered.
    assert elapsed < 3 * 0.4 + 1.5
    assert "error" not in answered["reply"]


def test_a_pending_connection_gone_by_accept_does_not_block_the_loop(tmp_path, tls):
    """select reported a connection that was gone by accept (reset or aborted in between):
    the non-blocking listener's accept fails at once and the drain treats it as no request,
    while a real client is still answered with its accepted socket's normal timeout."""
    root, pin, context = tls
    service, clock, provider, bodies = _running_frames(tmp_path, latency=0.0)
    server = SafetyHTTPServer(
        ("127.0.0.1", 0), service, (root / "admin-token").read_bytes(), context=context
    )
    port = server.server_port
    assert server.socket.gettimeout() == 0.0
    # The readiness check says "pending" but nothing is in the backlog: the vanished connection.
    server.request_pending = lambda wait=0.0: True
    outcome = {}

    def drain():
        try:
            outcome["answered"] = server.serve_pending_request()
            outcome["served"] = drain_https(service, server, wait=0.0)
        except Exception as error:  # noqa: BLE001 - reported by the assertions below
            outcome["error"] = type(error).__name__

    worker = threading.Thread(target=drain, daemon=True)
    try:
        started = time.monotonic()
        worker.start()
        worker.join(5)
        blocked = worker.is_alive()
        elapsed = time.monotonic() - started
    finally:
        if worker.is_alive():
            server.server_close()  # unblock a stuck accept before failing
            worker.join(5)
    assert not blocked and elapsed < 1.0
    assert outcome == {"answered": False, "served": 0}

    # A real connection is still accepted and answered; its socket keeps the request timeout.
    del server.request_pending
    timeouts = []
    get_request = server.get_request

    def recording_get_request():
        request, address = get_request()
        timeouts.append(request.gettimeout())
        return request, address

    server.get_request = recording_get_request
    answered = {}

    def call():
        answered["reply"] = _client(root, pin, port).exchange(_heartbeat(bodies[0]))

    thread = threading.Thread(target=call)
    try:
        thread.start()
        time.sleep(0.3)
        serve(service, server, shutdown=_one_iteration())
    finally:
        server.server_close()
        thread.join(15)
        service.close()
    assert timeouts == [2]
    assert "error" not in answered["reply"]
