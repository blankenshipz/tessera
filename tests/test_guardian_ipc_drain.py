"""ADR 0238: unix admin IPC is drained between frames of a pass, within a bounded budget.

Four bound, running frames on a slow provider (every request advances the fake clock): a pass
takes tens of seconds, so one IPC call per pass would starve the controller's heartbeats and read
as a silent controller. Fake provider, fake unix listener and fake clock only; no network."""

from __future__ import annotations

import itertools
import json
import socket
import struct

import pytest

pytest.importorskip("cryptography")
from test_salad_safety_concurrent_frames import (
    OTHER_GROUP,
    TwoGroupProvider,
    _body,
    _service,
)
from test_salad_safety_service import GROUP

from tessera_control.salad_safety_service import (
    ADMIN_LOOP_FRESH_SECONDS,
    IPC_PASS_CALL_LIMIT,
    IPC_PASS_DRAIN_SECONDS,
    GuardianHealth,
    drain_unix_ipc,
    serve,
    unseen_run_gap_seconds,
)

PROXY_UID = 4242
OPERATIONS = ["a" * 32, "b" * 32, "c" * 32, "d" * 32]
GROUPS = [GROUP, OTHER_GROUP, "e" * 32, "f" * 32]
LIVENESS_CAUSES = {"heartbeat_silence", "control_disconnect", "missed_poll"}
SLOW_PASS_LATENCY = 7.0  # seconds a provider request; five requests a pass: over 30 s


class SlowProvider(TwoGroupProvider):
    """Four reserved groups, each reading back as its own provider group id, and every provider
    request takes ``latency`` seconds of the fake clock."""

    ids = {"attempt-" + op: group for op, group in zip(OPERATIONS, GROUPS, strict=True)}

    def __init__(self, ticks):
        super().__init__()
        self.ticks = ticks
        self.latency = 0.0
        self.requests = 0

    def factory(self, selection):
        inner = super().factory(selection)
        owner = self

        class Transport:
            def _slow(self):
                owner.requests += 1
                owner.ticks[0] += owner.latency

            def gpu_class(self, *args):
                self._slow()
                return inner.gpu_class(*args)

            def read_absence(self, *args):
                self._slow()
                return inner.read_absence(*args)

            def send(self, *args):
                self._slow()
                return inner.send(*args)

        return Transport()


class FakeConnection:
    """One accepted unix connection: peer credentials, one request frame, the reply."""

    def __init__(self, body, uid=PROXY_UID):
        self.frame, self.uid, self.sent, self.timeout = (
            json.dumps(body).encode() + b"\n",
            uid,
            [],
            1,
        )

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def getsockopt(self, level, option, size):
        assert (level, option) == (socket.SOL_SOCKET, socket.SO_PEERCRED)
        return struct.pack("3i", 1, self.uid, 1)

    def settimeout(self, value):
        self.timeout = value

    def recv(self, size):
        frame, self.frame = self.frame, b""
        return frame

    def sendall(self, data):
        self.sent.append(data)

    def reply(self):
        return json.loads(b"".join(self.sent))


class FakeListener:
    """``accept`` returns the queued connections, then raises TimeoutError like an idle socket."""

    def __init__(self, log):
        self.queue, self.log, self.accepted = [], log, []

    def put(self, body, uid=PROXY_UID):
        connection = FakeConnection(body, uid)
        self.queue.append(connection)
        return connection

    def accept(self):
        if not self.queue:
            raise TimeoutError("idle")
        connection = self.queue.pop(0)
        self.accepted.append(connection)
        self.log.append("ipc")
        return connection, None


class Quiet:
    """The HTTPS server stand-in: nothing arrives, and a little fake time passes between passes."""

    def __init__(self, ticks, between=1.0, each=None):
        self.ticks, self.between, self.each = ticks, between, each

    def handle_request(self):
        self.ticks[0] += self.between
        if self.each is not None:
            self.each()


def _running_frames(tmp_path, count=4, latency=2.0, **kwargs):
    provider = SlowProvider([0.0])
    service, clock, _ = _service(tmp_path, provider, max_open_billable_frames=count, **kwargs)
    provider.ticks = clock
    bodies = []
    for operation in OPERATIONS[:count]:
        body = _body(operation, clock[0], seconds=900, workload_seconds=300)
        service.loop()
        service.admin(body)
        bodies.append(body)
    for body, group in zip(bodies, GROUPS, strict=False):
        service.admin(
            dict(
                operation="bind",
                reservation=body["reservation"],
                provider_id=group,
                allocation_id=None,
            )
        )
    provider.state = "running"
    # A first pass (the loop is live from then on), then the slow provider.
    clock[0] += 1
    service.loop()
    for body in bodies:
        service.admin(dict(operation="heartbeat", reservation=body["reservation"]))
    provider.latency = latency
    return service, clock, provider, bodies


def _heartbeat(body):
    return dict(operation="heartbeat", reservation=body["reservation"])


def _causes(service, bodies):
    return {
        body["reservation"]: service.db.execute(
            "SELECT stop_cause, recovery FROM reservations WHERE reservation=?",
            (body["reservation"],),
        ).fetchone()
        for body in bodies
    }


def _guardian_reasons(service, bodies):
    return {service.guardian.status(op)["stop_cause"] for op in OPERATIONS[: len(bodies)]}


def _watch(service, listener, log):
    """Log every frame and the end of every pass, so mid-pass calls can be told from the rest."""
    real_frame, real_pass = service._loop_frame, service._loop_pass

    def frame(reservation, now):
        log.append("frame")
        return real_frame(reservation, now)

    def loop_pass():
        real_pass()
        log.append("pass_end")

    service._loop_frame, service._loop_pass = frame, loop_pass


def _mid_pass_calls(log):
    """Calls accepted after a pass's first frame and before its last (between frames)."""
    mid, frames, pending = 0, 0, 0
    for event in log:
        if event == "frame":
            frames += 1
        elif event == "ipc":
            pending += 1
        elif event == "pass_end":
            frames = pending = 0
            continue
        if event == "frame" and frames > 1:
            mid += pending
            pending = 0
    return mid


def test_heartbeats_are_answered_between_frames_of_a_slow_pass(tmp_path):
    # ADR 0321: the four frames share one published-price read a pass, so a pass is five provider
    # requests (one price read, four observes), not eight. The latency is set so a single pass
    # still outlasts the old 30 s heartbeat bound.
    service, clock, provider, bodies = _running_frames(tmp_path, latency=SLOW_PASS_LATENCY)
    try:
        log, replies, stamps = [], [], []
        listener = FakeListener(log)
        _watch(service, listener, log)
        real_admin = service.admin

        def admin(body, accepted_at=None):
            reply = real_admin(body, accepted_at=accepted_at)
            if "observed_at" in reply:
                stamps.append((accepted_at, reply["observed_at"]))
            return reply

        service.admin = admin

        def controller():
            """Each control cycle: a heartbeat per frame, a ready and a status."""
            for body in bodies:
                replies.append((body, listener.put(_heartbeat(body))))
            replies.append((bodies[0], listener.put(dict(operation="ready", **_ref(bodies[0])))))
            replies.append((bodies[0], listener.put(dict(operation="status", **_ref(bodies[0])))))

        passes = []
        controller()
        started = clock[0]
        health = GuardianHealth(tmp_path / "health.json", interval=0)

        def shutdown():
            passes.append(clock[0])
            return len(passes) > 6

        serve(
            service,
            Quiet(clock, each=controller),
            shutdown=shutdown,
            unix_listener=listener,
            proxy_uid=PROXY_UID,
            health=health,
        )
        # A pass took far more than the old 30 s heartbeat bound, and no liveness stop fired.
        assert clock[0] - started > 2 * 30
        assert max(b - a for a, b in itertools.pairwise(passes)) > 30
        for body, (cause, recovery) in _causes(service, bodies).items():
            assert (cause, recovery) == (None, 0), (body, cause)
        assert not LIVENESS_CAUSES & _guardian_reasons(service, bodies)
        # The calls were answered, none as an error, with a fresh loop tick.
        answered = [(body, c) for body, c in replies if c.sent]
        assert len(answered) >= 4 * 6
        for _, connection in answered:
            reply = connection.reply()
            assert "error" not in reply, reply
        # Each reply's tick is the live loop's own: no older than the freshness window at accept.
        assert stamps and all(0 <= a - o <= ADMIN_LOOP_FRESH_SECONDS for a, o in stamps)
        # More than one call a pass was served, and some of them between frames.
        assert len(listener.accepted) > 6 + 1
        assert _mid_pass_calls(log) >= 4
    finally:
        service.close()


def _ref(body):
    return dict(reservation=body["reservation"])


def test_mid_pass_heartbeat_reply_is_stamped_within_the_freshness_window(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path)
    try:
        log, stamps = [], []
        listener = FakeListener(log)
        real = service.admin

        def admin(body, accepted_at=None):
            reply = real(body, accepted_at=accepted_at)
            if body["operation"] == "heartbeat":
                stamps.append((accepted_at, reply["observed_at"], len(log)))
            return reply

        service.admin = admin
        for body in bodies:
            listener.put(_heartbeat(body))
        service.ipc_drain = lambda prepare: drain_unix_ipc(service, listener, PROXY_UID, prepare)
        service.loop()
        # The first call of the pass is served after the first frame, the rest as time allows;
        # every one is judged against a tick no more than the freshness window older.
        assert len(stamps) >= 2
        for accepted, observed, _ in stamps:
            assert 0 <= accepted - observed <= ADMIN_LOOP_FRESH_SECONDS
        assert all(c.sent and "error" not in c.reply() for c in listener.accepted)
    finally:
        service.close()


def test_a_silent_controller_is_still_stopped_within_the_bound(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path)
    try:
        listener = FakeListener([])
        silent = bodies[0]
        last_heartbeat = service._row(silent["reservation"])["heartbeat"]

        def controller():
            for body in bodies[1:]:
                listener.put(_heartbeat(body))

        controller()
        bound = service.heartbeat_silence_seconds
        passes = []

        def shutdown():
            passes.append(clock[0])
            row = service._row(silent["reservation"])
            return bool(row["recovery"]) or len(passes) > 40

        serve(
            service,
            Quiet(clock, each=controller),
            shutdown=shutdown,
            unix_listener=listener,
            proxy_uid=PROXY_UID,
        )
        row = service._row(silent["reservation"])
        assert row["recovery"] == 1
        assert row["stop_cause"] in {"heartbeat_silence"}
        # Stopped no sooner than the bound after its last heartbeat, and within one pass of it.
        one_pass = service.pass_metrics()["max_pass_gap_seconds"]
        assert bound <= clock[0] - last_heartbeat <= bound + one_pass
        # The others kept running: their heartbeats were served.
        for body in bodies[1:]:
            assert service._row(body["reservation"])["recovery"] == 0
    finally:
        service.close()


def test_the_ipc_budget_bounds_a_flood_so_frames_still_progress(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path, latency=0.0)
    try:
        log = []
        listener = FakeListener(log)
        _watch(service, listener, log)
        flood = 200
        real = service.admin

        def costly(body, accepted_at=None):
            clock[0] += 5.0  # every call costs fake time
            return real(body, accepted_at=accepted_at)

        service.admin = costly
        for index in range(flood):
            listener.put(_heartbeat(bodies[index % 4]))
        service.ipc_drain = lambda prepare: drain_unix_ipc(service, listener, PROXY_UID, prepare)
        service.loop()
        served = len(listener.accepted)
        # Bounded by time and by count, never the whole flood; every frame was still polled.
        assert 1 < served < flood
        assert served <= IPC_PASS_CALL_LIMIT
        assert served * 5.0 <= IPC_PASS_DRAIN_SECONDS + 5.0 + 5.0
        assert log.count("frame") == 4 and log[-1] == "pass_end"
        assert log.index("ipc") < len(log) - 1
        assert service.pass_metrics()["last_pass_ipc_calls"] == served
        # Past the time budget the rest wait for the next pass.
        assert len(listener.queue) == flood - served
    finally:
        service.close()


def test_the_call_limit_bounds_a_flood_of_instant_calls(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path, latency=0.0)
    try:
        listener = FakeListener([])
        for index in range(3 * IPC_PASS_CALL_LIMIT):
            listener.put(dict(operation="status", reservation=bodies[index % 4]["reservation"]))
        service.ipc_drain = lambda prepare: drain_unix_ipc(service, listener, PROXY_UID, prepare)
        service.loop()
        assert len(listener.accepted) == IPC_PASS_CALL_LIMIT
    finally:
        service.close()


def test_only_the_proxy_identity_is_served_and_a_wrong_uid_is_a_closed_refusal(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path, latency=0.0)
    try:
        listener = FakeListener([])
        bad = listener.put(_heartbeat(bodies[0]), uid=PROXY_UID + 1)
        good = listener.put(_heartbeat(bodies[0]))
        assert drain_unix_ipc(service, listener, PROXY_UID) == 2
        assert bad.reply() == {"error": "request_rejected", "code": "internal"} or (
            bad.reply()["error"] == "request_rejected"
        )
        assert "error" not in good.reply()
    finally:
        service.close()


def test_slow_pass_over_the_gap_is_a_counted_finding_and_health_reports_it(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path, count=1, latency=0.0)
    try:
        health = GuardianHealth(tmp_path / "health.json", interval=3600)
        assert service.pass_metrics()["passes_over_gap"] == 0
        gap = unseen_run_gap_seconds(1)
        clock[0] += 1
        service.loop()
        # Heartbeat so that only the gap, not a liveness stop, is in question.
        service.admin(_heartbeat(bodies[0]))
        clock[0] += gap + 1
        service.loop()
        metrics = service.pass_metrics()
        assert metrics["passes_over_gap"] == 1
        assert metrics["max_pass_gap_seconds"] > gap
        assert metrics["admitted_pass_gap_seconds"] == gap
        assert metrics["last_over_gap"]["admitted_gap_seconds"] == gap
        # A service finding, never a row in any frame's event log.
        assert not service.db.execute(
            "SELECT 1 FROM events WHERE kind LIKE '%over_gap%'"
        ).fetchone()
        health.tick(metrics)
        written = json.loads((tmp_path / "health.json").read_text())
        assert written["guardian_passes"]["passes_over_gap"] == 1
    finally:
        service.close()


def test_a_pass_within_the_gap_is_not_a_finding(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path, count=1, latency=0.0)
    try:
        for _ in range(3):
            clock[0] += 5
            service.loop()
            service.admin(_heartbeat(bodies[0]))
        assert service.pass_metrics()["passes_over_gap"] == 0
        assert service.pass_metrics()["last_over_gap"] is None
    finally:
        service.close()


def test_serve_installs_and_removes_the_drain(tmp_path):
    service, clock, provider, bodies = _running_frames(tmp_path, latency=0.0)
    try:
        listener = FakeListener([])
        seen = []
        run = [0]

        def shutdown():
            seen.append(service.ipc_drain is not None)
            run[0] += 1
            return run[0] > 2

        serve(service, Quiet(clock), shutdown=shutdown, unix_listener=listener, proxy_uid=PROXY_UID)
        assert all(seen) and service.ipc_drain is None
        serve(service, Quiet(clock), shutdown=lambda: True)
        assert service.ipc_drain is None
    finally:
        service.close()
