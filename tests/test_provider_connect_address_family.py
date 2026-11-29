"""Bounded provider connect: RFC 8305 address-family race (deterministic, no real network)."""

import errno
import os
import socket
import threading

import pytest
from test_salad_http import Factory, run

from tessera_control import address_family as af
from tessera_control import salad_http
from tessera_control.address_family import AddressFamilyConfigError

V6 = (socket.AF_INET6, ("2001:db8::1", 443, 0, 0))
V6B = (socket.AF_INET6, ("2001:db8::2", 443, 0, 0))
V4 = (socket.AF_INET, ("192.0.2.1", 443))
V4B = (socket.AF_INET, ("192.0.2.2", 443))


class VClock:
    """Virtual clock; the fake wait advances it by the time it was asked to wait."""

    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class World:
    """Fake sockets whose connect outcome is keyed by sockaddr host."""

    def __init__(self, behaviour):
        self.clock = VClock()
        self.behaviour = behaviour  # host -> ("hang",) | ("ok", latency) | ("sync", errno)
        self.sockets = []

    def factory(self, family, kind):
        world = self

        class Sock:
            def __init__(self):
                self.closed = 0
                self.blocking = None
                self.host = None
                self.ready_at = None
                self.error = 0

            def setblocking(self, flag):
                self.blocking = flag

            def connect_ex(self, sockaddr):
                self.host = sockaddr[0]
                action = world.behaviour[self.host]
                if action[0] == "sync":
                    return action[1]
                self.ready_at = None if action[0] == "hang" else world.clock.now + action[1]
                return errno.EINPROGRESS

            def getsockopt(self, level, name):
                return self.error

            def close(self):
                self.closed += 1

        sock = Sock()
        sock.family = family
        world.sockets.append(sock)
        return sock

    def wait(self, socks, timeout):
        ready_times = [s.ready_at for s in socks if s.ready_at is not None]
        target = self.clock.now + timeout
        if ready_times and min(ready_times) <= target:
            self.clock.now = max(self.clock.now, min(ready_times))
            return [s for s in socks if s.ready_at is not None and s.ready_at <= self.clock.now]
        self.clock.now = target
        return []

    def race(self, addresses, deadline_after=10.0, **options):
        deadline = self.clock.now + deadline_after
        return af.race(
            addresses,
            deadline,
            clock=self.clock,
            socket_factory=self.factory,
            wait=self.wait,
            **options,
        )


def test_v6_hangs_v4_wins_within_budget_and_v6_closed():
    world = World({"2001:db8::1": ("hang",), "192.0.2.1": ("ok", 0.05)})
    start = world.clock.now
    sock, family = world.race([V6, V4])
    assert family == socket.AF_INET and sock.host == "192.0.2.1"
    elapsed = world.clock.now - start
    assert elapsed == pytest.approx(af.ATTEMPT_DELAY_SECONDS + 0.05)
    assert elapsed < 1.0
    v6 = world.sockets[0]
    assert v6.closed == 1 and sock.closed == 0


def test_both_families_hang_times_out_at_deadline_and_closes_all():
    world = World({"2001:db8::1": ("hang",), "192.0.2.1": ("hang",)})
    start = world.clock.now
    with pytest.raises(TimeoutError):
        world.race([V6, V4], deadline_after=2.0)
    assert world.clock.now - start <= 2.0 + 1e-6
    assert len(world.sockets) == 2 and all(s.closed == 1 for s in world.sockets)


def test_ipv4_only_never_attempts_v6_and_ipv6_only_never_attempts_v4():
    addresses = [V6, V4]
    assert af.order(addresses, "ipv4_only") == [V4]
    assert af.order(addresses, "ipv6_only") == [V6]
    world = World({"192.0.2.1": ("ok", 0.01), "2001:db8::1": ("ok", 0.01)})
    sock, family = world.race(af.order(addresses, "ipv4_only"))
    assert family == socket.AF_INET and [s.host for s in world.sockets] == ["192.0.2.1"]
    world = World({"192.0.2.1": ("ok", 0.01), "2001:db8::1": ("ok", 0.01)})
    sock, family = world.race(af.order(addresses, "ipv6_only"))
    assert family == socket.AF_INET6 and [s.host for s in world.sockets] == ["2001:db8::1"]


@pytest.mark.parametrize(("preference", "found"), [("ipv4_only", [V6]), ("ipv6_only", [V4])])
def test_only_preference_without_matching_address_is_oserror_not_timeout(
    monkeypatch, preference, found
):
    created = []
    monkeypatch.setattr(af, "resolve", lambda host, port, timeout: found)
    monkeypatch.setattr(socket, "socket", lambda *a, **k: created.append(a))
    with pytest.raises(OSError) as raised:
        af.connect_within("localhost", 443, af.time.monotonic() + 5, preference=preference)
    assert not isinstance(raised.value, TimeoutError)
    assert created == []


def test_order_auto_interleaves_starting_with_resolver_first_family():
    assert af.order([V6, V6B, V4, V4B], "auto") == [V6, V4, V6B, V4B]
    assert af.order([V4, V6, V4B, V6B], "auto") == [V4, V6, V4B, V6B]
    assert af.order([V6, V6B, V4], "auto") == [V6, V4, V6B]
    assert af.order([], "auto") == []


def test_order_prefer_ipv4_starts_with_v4_interleaved():
    assert af.order([V6, V6B, V4, V4B], "prefer_ipv4") == [V4, V6, V4B, V6B]
    with pytest.raises(AddressFamilyConfigError):
        af.order([V4], "bogus")


def test_resolve_dedups_and_infers_missing_family(monkeypatch):
    entries = [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", 443, 0, 0)),
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", 443, 0, 0)),
        (None, socket.SOCK_STREAM, 6, "", ("2001:db8::2", 443, 0, 0)),
        (None, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443)),
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 443)),
    ]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: entries)
    assert af.resolve("localhost", 443, 5.0) == [V6, V6B, V4]


def test_losers_closed_winner_open_and_blocking():
    world = World({"2001:db8::1": ("hang",), "2001:db8::2": ("hang",), "192.0.2.1": ("ok", 0.01)})
    sock, family = world.race([V6, V6B, V4], attempt_delay=0.1)
    assert family == socket.AF_INET and sock.host == "192.0.2.1"
    assert len(world.sockets) == 3
    for other in world.sockets:
        if other is sock:
            assert other.closed == 0 and other.blocking is True
        else:
            assert other.closed == 1


def test_synchronous_connect_failure_starts_next_attempt_without_delay():
    world = World({"2001:db8::1": ("sync", errno.ENETUNREACH), "192.0.2.1": ("ok", 0.02)})
    start = world.clock.now
    sock, family = world.race([V6, V4], attempt_delay=5.0)
    assert family == socket.AF_INET
    assert world.clock.now - start == pytest.approx(0.02)  # never waited attempt_delay
    assert world.sockets[0].closed == 1


def test_all_synchronous_failures_raise_last_oserror():
    world = World(
        {"2001:db8::1": ("sync", errno.ENETUNREACH), "192.0.2.1": ("sync", errno.ECONNREFUSED)}
    )
    with pytest.raises(OSError) as raised:
        world.race([V6, V4])
    assert not isinstance(raised.value, TimeoutError)
    assert raised.value.errno == errno.ECONNREFUSED
    assert all(s.closed == 1 for s in world.sockets)


def test_preference_configuration():
    var = af.ENVIRONMENT_VARIABLE
    with pytest.raises(AddressFamilyConfigError) as raised:
        af.configured_preference({var: "bogus"})
    assert isinstance(raised.value, OSError)
    assert af.configured_preference({}) == "auto"
    assert af.configured_preference({var: ""}) == "auto"
    assert af.configured_preference({var: "  "}) == "auto"
    assert af.configured_preference({var: "IPv4_Only"}) == "ipv4_only"
    assert af.configured_preference({var: "PREFER_IPV4"}) == "prefer_ipv4"
    assert af.configured_preference({var: "Ipv6_ONLY"}) == "ipv6_only"
    assert af.configured_preference({var: "AUTO"}) == "auto"


def test_connect_within_past_deadline_does_not_resolve(monkeypatch):
    def boom(*args, **kwargs):
        raise AssertionError("getaddrinfo must not be called")

    monkeypatch.setattr(socket, "getaddrinfo", boom)
    clock = VClock()
    with pytest.raises(TimeoutError):
        af.connect_within("localhost", 443, clock.now - 1, clock=clock, preference="auto")
    with pytest.raises(TimeoutError):
        af.connect_within("localhost", 443, clock.now, clock=clock, preference="auto")


# --- through the transport -------------------------------------------------------------


def test_create_when_every_family_fails_to_connect_is_not_sent():
    f = Factory(connect_error=TimeoutError("connection_deadline"))
    result = run(f, "create_stopped", None)
    assert result.status == "unknown" and result.reason == "request_not_sent"
    assert f.calls == []


def test_create_connection_family_is_reported_on_the_result():
    from test_salad_http import group

    inner = Factory((201, group()))

    def factory(host, *, port, timeout):
        connection = inner(host, port=port, timeout=timeout)
        connection.address_family = "ipv4"
        return connection

    factory.calls = inner.calls
    result = run(factory, "create_stopped", None)
    assert result.status == "observed"
    assert result.address_family == "ipv4"


# --- BoundedHTTPSConnection ------------------------------------------------------------


def test_bounded_https_connection_records_family(monkeypatch):
    class FakeSock:
        def __init__(self):
            self.closed = False
            self.timeout = None

        def settimeout(self, value):
            self.timeout = value

        def shutdown(self, how):
            pass

        def close(self):
            self.closed = True

    raw = FakeSock()
    wrapped = object()
    seen = {}
    monkeypatch.setattr(salad_http, "connect_within", lambda host, port, deadline: (raw, "ipv6"))
    connection = salad_http.BoundedHTTPSConnection("localhost", timeout=5)
    assert connection.address_family is None

    def wrap_socket(sock, server_hostname):
        seen["args"] = (sock, server_hostname)
        return wrapped

    monkeypatch.setattr(connection._context, "wrap_socket", wrap_socket, raising=False)
    try:
        connection.connect()
        assert connection.address_family == "ipv6"
        assert connection.sock is wrapped and seen["args"] == (raw, "localhost")
        assert raw.timeout is not None and 0 < raw.timeout <= 5
    finally:
        connection._watchdog.cancel()


def test_bounded_https_connection_closes_socket_when_tls_wrap_fails(monkeypatch):
    class FakeSock:
        closed = False

        def settimeout(self, value):
            pass

        def close(self):
            self.closed = True

    raw = FakeSock()
    monkeypatch.setattr(salad_http, "connect_within", lambda host, port, deadline: (raw, "ipv4"))
    connection = salad_http.BoundedHTTPSConnection("localhost", timeout=5)

    def fail(sock, server_hostname):
        raise OSError("tls")

    monkeypatch.setattr(connection._context, "wrap_socket", fail, raising=False)
    with pytest.raises(OSError):
        connection.connect()
    connection._watchdog.cancel()
    assert raw.closed


# --- real loopback, no leaks -----------------------------------------------------------


def _fd_count():
    return len(os.listdir("/proc/self/fd"))


def test_real_loopback_connect_leaks_no_threads_or_descriptors():
    try:
        infos = socket.getaddrinfo("localhost", 0, type=socket.SOCK_STREAM)
    except OSError:
        pytest.skip("localhost does not resolve")
    if not any(i[4][0] == "127.0.0.1" for i in infos):
        pytest.skip("localhost does not resolve to 127.0.0.1")
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        port = listener.getsockname()[1]
        threads_before = threading.active_count()
        fds_before = _fd_count() if os.path.isdir("/proc/self/fd") else None
        sock, family = af.connect_within("localhost", port, af.time.monotonic() + 5)
        assert family == "ipv4"
        sock.close()
        for _ in range(100):  # the resolver thread is short-lived: allow a brief join
            if threading.active_count() <= threads_before:
                break
            threading.Event().wait(0.01)
        assert threading.active_count() <= threads_before
        if fds_before is not None:
            assert _fd_count() == fds_before
    finally:
        listener.close()
