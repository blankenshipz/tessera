"""A create that failed before any byte was sent names a closed pre-send token (ADR 0235).

One case per token, driven through ``SaladHTTPTransport.send("create_stopped", ...)``. The
exception's text is a canary: it must never reach the result or the log, only its type name.
"""

import errno
import json
import logging
import socket
import ssl
import threading
import types

import pytest
from pydantic import ValidationError
from test_provider_connect_address_family import V4, V6, World
from test_salad_http import MARKER, Factory, selection

from tessera_control import address_family as af
from tessera_control import salad_http as wire
from tessera_control import salad_presend as presend
from tessera_control.remote_execution_models import ProviderReadback
from tessera_control.salad_http import SaladHTTPTransport
from tessera_control.salad_secrets import SecretBuffer

CANARY = "SECRET-TEXT-xyz"
LOGGER = "tessera_control.salad_http"


def drive(factory, operation="create_stopped", provider_id=None, *, before=None):
    s = selection()
    secret = SecretBuffer(bytearray(MARKER))
    with secret:
        transport = SaladHTTPTransport(s, connection_factory=factory)
        if before is not None:
            before(transport)
        result = transport.send(operation, s, provider_id, secret)
    assert not any(secret._buffer)
    dumped = result.model_dump_json()
    assert MARKER.decode() not in dumped and CANARY not in dumped
    return result


def real_connection(deadline=12):
    def factory(host, *, port, timeout):
        return wire.BoundedHTTPSConnection(host, port=port, timeout=deadline)

    return factory


def assert_not_sent(result, caplog, token, error_type):
    assert result.status == "unknown" and result.reason == "request_not_sent"
    rejection = result.observation["provider_rejection"]
    assert rejection["status"] == 0 and rejection["detail"] == token
    assert result.detail == token and result.presend == token
    assert result.error_type == error_type
    lines = [r for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]
    assert len(lines) == 1
    text = lines[0].getMessage()
    assert f"detail={token} " in text and f"error_type={error_type}" in text
    assert "not sent" in text
    assert CANARY not in caplog.text


@pytest.fixture(autouse=True)
def _capture(caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)


def test_dns_failure(monkeypatch, caplog):
    def refuse(*args, **kwargs):
        raise socket.gaierror(socket.EAI_NONAME, CANARY)

    monkeypatch.setattr(af.socket, "getaddrinfo", refuse)
    result = drive(real_connection())
    assert_not_sent(result, caplog, "dns_failure", "gaierror")


def test_dns_timeout(monkeypatch, caplog):
    release = threading.Event()
    monkeypatch.setattr(af.socket, "getaddrinfo", lambda *a, **k: release.wait(5))
    try:
        result = drive(real_connection(0.2))
    finally:
        release.set()
    assert_not_sent(result, caplog, "dns_timeout", "TimeoutError")


def _hanging(monkeypatch, found):
    world = World({"2001:db8::1": ("hang",), "192.0.2.1": ("hang",)})
    monkeypatch.setattr(af, "resolve", lambda host, port, timeout: found)

    def connect(host, port, deadline):
        return af.connect_within(
            host,
            port,
            world.clock.now + 2,
            clock=world.clock,
            socket_factory=world.factory,
            wait=world.wait,
        )

    monkeypatch.setattr(wire, "connect_within", connect)


@pytest.mark.parametrize(
    ("found", "token"),
    [
        ([V6, V4], "connect_timeout"),
        ([V4], "connect_timeout_ipv4"),
        ([V6], "connect_timeout_ipv6"),
    ],
)
def test_connect_timeout_names_the_only_family_tried(monkeypatch, caplog, found, token):
    _hanging(monkeypatch, found)
    result = drive(real_connection())
    assert_not_sent(result, caplog, token, "TimeoutError")


@pytest.mark.parametrize(
    ("error", "token"),
    [
        (ConnectionRefusedError(errno.ECONNREFUSED, CANARY), "connect_refused"),
        (OSError(errno.ENETUNREACH, CANARY), "net_unreachable"),
        (OSError(errno.EHOSTUNREACH, CANARY), "net_unreachable"),
        (OSError(errno.EPERM, CANARY), "connect_error"),
        (TimeoutError(CANARY), "connect_timeout"),
    ],
)
def test_untagged_connect_errors_are_classified_by_type(caplog, error, token):
    f = Factory(connect_error=error)
    result = drive(f)
    assert_not_sent(result, caplog, token, type(error).__name__)
    assert f.calls == []


class RawSock:
    def __init__(self):
        self.closed = False

    def settimeout(self, value):
        pass

    def shutdown(self, how):
        pass

    def close(self):
        self.closed = True


def _tls(monkeypatch, error):
    raw = RawSock()
    monkeypatch.setattr(wire, "connect_within", lambda host, port, deadline: (raw, "ipv4"))

    def factory(host, *, port, timeout):
        connection = wire.BoundedHTTPSConnection(host, port=port, timeout=12)

        def wrap_socket(sock, server_hostname):
            raise error

        monkeypatch.setattr(connection._context, "wrap_socket", wrap_socket, raising=False)
        return connection

    return raw, factory


def test_tls_timeout(monkeypatch, caplog):
    raw, factory = _tls(monkeypatch, TimeoutError(CANARY))
    result = drive(factory)
    assert_not_sent(result, caplog, "tls_timeout", "TimeoutError")
    assert raw.closed


def test_tls_verify_failed_is_a_platform_fault(monkeypatch, caplog):
    raw, factory = _tls(monkeypatch, ssl.SSLCertVerificationError(1, CANARY))
    result = drive(factory)
    assert_not_sent(result, caplog, "tls_verify_failed", "SSLCertVerificationError")
    assert presend.platform_fault(result.presend)


def test_other_tls_failure(monkeypatch, caplog):
    raw, factory = _tls(monkeypatch, ssl.SSLError(1, CANARY))
    result = drive(factory)
    assert_not_sent(result, caplog, "tls_error", "SSLError")


def test_local_fault_in_spec_serialisation(monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise ValueError(CANARY)

    def before(transport):
        shim = types.SimpleNamespace(dumps=broken, loads=json.loads)
        monkeypatch.setattr(wire, "json", shim)

    f = Factory()
    result = drive(f, before=before)
    assert_not_sent(result, caplog, "local_fault", "ValueError")
    assert f.calls == [] and presend.platform_fault(result.presend)


def test_host_resource_when_the_resolver_thread_cannot_start(monkeypatch, caplog):
    class NoThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError(CANARY)

    monkeypatch.setattr(af, "threading", types.SimpleNamespace(Thread=NoThread))
    result = drive(real_connection())
    assert_not_sent(result, caplog, "host_resource", "RuntimeError")


def test_read_keeps_its_legacy_detail_and_carries_the_presend_token(caplog):
    result = drive(Factory(connect_error=TimeoutError(CANARY)), "read_group", "a" * 32)
    assert result.reason == "provider_unavailable" and result.detail == "timeout"
    assert result.presend == "connect_timeout" and result.error_type == "TimeoutError"
    result = drive(Factory(connect_error=OSError(errno.EPERM, CANARY)), "read_group", "a" * 32)
    assert result.detail == "reset" and result.presend == "connect_error"
    assert all(CANARY not in r.getMessage() for r in caplog.records)


def test_a_failure_after_the_send_has_no_presend_token(caplog):
    result = drive(Factory(ConnectionResetError(CANARY)))
    assert result.reason == "provider_unavailable"
    assert result.presend is None and result.error_type is None
    assert not [r for r in caplog.records if r.name == LOGGER]


# ---- the classification table ---------------------------------------------------------------


def _cert():
    return ssl.SSLCertVerificationError(1, CANARY)


def _tag(error, stage, families=None):
    return presend.mark(error, stage, families=families)


@pytest.mark.parametrize(
    ("make", "stage", "token"),
    [
        (lambda: socket.gaierror(-2, "x"), None, "dns_failure"),
        (lambda: presend.ResolveError(socket.gaierror(-2, "x")), "connect", "dns_failure"),
        (lambda: TimeoutError("resolve_deadline"), None, "dns_timeout"),
        (lambda: _tag(TimeoutError("x"), "resolve"), None, "dns_timeout"),
        (lambda: _tag(OSError("x"), "resolve"), None, "dns_failure"),
        (lambda: TimeoutError("x"), "connect", "connect_timeout"),
        (lambda: _tag(TimeoutError("x"), "connect", ["ipv4"]), None, "connect_timeout_ipv4"),
        (lambda: _tag(TimeoutError("x"), "connect", ["ipv6"]), None, "connect_timeout_ipv6"),
        (lambda: _tag(TimeoutError("x"), "connect", ["ipv4", "ipv6"]), None, "connect_timeout"),
        (lambda: ConnectionRefusedError(), "connect", "connect_refused"),
        (lambda: OSError(errno.ECONNREFUSED, "x"), "connect", "connect_refused"),
        (lambda: OSError(errno.ENETUNREACH, "x"), "connect", "net_unreachable"),
        (lambda: OSError(errno.EHOSTUNREACH, "x"), "connect", "net_unreachable"),
        (lambda: OSError(errno.EIO, "x"), "connect", "connect_error"),
        (lambda: _tag(TimeoutError("x"), "tls"), None, "tls_timeout"),
        (lambda: _tag(ssl.SSLError(1, "x"), "tls"), None, "tls_error"),
        (lambda: ssl.SSLError(1, "x"), None, "tls_error"),
        (_cert, "connect", "tls_verify_failed"),
        (lambda: _tag(_cert(), "tls"), None, "tls_verify_failed"),
        (lambda: ValueError("x"), "local", "local_fault"),
        (lambda: ValueError("x"), None, "local_fault"),
        (lambda: ValueError("x"), "connect", "connect_error"),
        (lambda: af.AddressFamilyConfigError("x"), "connect", "local_fault"),
        (lambda: presend.HostResourceError(RuntimeError("x")), "connect", "host_resource"),
        (lambda: MemoryError(), "local", "host_resource"),
    ],
)
def test_classify_table(make, stage, token):
    assert presend.classify(make(), stage=stage) == token
    assert token in presend.TRANSPORT_PRESEND


def test_error_type_is_a_reviewed_name_never_text():
    assert presend.error_type(None) is None
    assert presend.error_type(ValueError(CANARY)) == "ValueError"
    assert presend.error_type(presend.ResolveError(socket.gaierror(1, "x"))) == "gaierror"
    assert presend.error_type(presend.HostResourceError(RuntimeError("x"))) == "RuntimeError"
    odd = type("Bad-Name", (Exception,), {})
    assert presend.error_type(odd()) is None


def test_platform_faults_are_exactly_the_non_retryable_classes():
    assert presend.PLATFORM_FAULTS == {"tls_verify_failed", "local_fault"}
    assert presend.PLATFORM_FAULTS <= presend.TRANSPORT_PRESEND
    assert not presend.TRANSPORT_PRESEND & presend.SERVER_PRESEND


# ---- the readback model ---------------------------------------------------------------------


def test_readback_accepts_presend_only_on_an_unknown_state():
    base = dict(observed_at="2026-11-20T00:00:00Z")
    ProviderReadback(
        state="unknown", proxy_presend="dns_failure", proxy_error_type="gaierror", **base
    )
    for extra in (dict(proxy_presend="dns_failure"), dict(proxy_error_type="gaierror")):
        with pytest.raises(ValidationError):
            ProviderReadback(state="stopped", provider_id="a" * 32, **extra, **base)
    for bad in (dict(proxy_presend="Bad Token"), dict(proxy_error_type="bad name!")):
        with pytest.raises(ValidationError):
            ProviderReadback(state="unknown", **bad, **base)
