"""v0.150.0 lane 3: the guardian loop thread's kept-open Salad connection.

Isolated: fake connections, plus one real TLS server on 127.0.0.1 with a throwaway
self-signed certificate written to the test's temporary directory. No network.
"""

import datetime
import errno
import http.client
import http.server
import json
import ssl
import threading
import time

import pytest
from test_salad_http import MARKER, selection

from tessera_control import salad_http
from tessera_control.salad_http import SaladHTTPTransport, _Failure
from tessera_control.salad_keepalive import KeptHTTPSConnection, ProviderSession
from tessera_control.salad_secrets import SecretBuffer

BODY = json.dumps({"ok": True}).encode()


class Sock:
    def settimeout(self, value):
        pass


class Response:
    def __init__(self, status=200, raw=BODY, headers=None, will_close=False, fail_read=None):
        self.status, self.raw, self.headers = status, raw, headers or {}
        self.will_close, self.fail_read, self.offset = will_close, fail_read, 0

    def getheader(self, name, default=None):
        return self.headers.get(name, default)

    def read1(self, size):
        if self.fail_read is not None:
            raise self.fail_read
        chunk = self.raw[self.offset : self.offset + size]
        self.offset += len(chunk)
        return chunk


class World:
    """Fake connections for the session (``kept``) and the transport (``fresh``)."""

    def __init__(self, *responses, connect_error=None):
        self.responses = list(responses)
        self.connect_error = connect_error
        self.kept, self.fresh, self.calls, self.connects, self.armed = [], [], [], 0, []

    def _connection(self, made):
        world = self

        class Connection:
            sock = None

            def __init__(self):
                self.closed = False
                made.append(self)

            def connect(self):
                world.connects += 1
                if world.connect_error is not None:
                    raise world.connect_error
                self.sock = Sock()

            def arm(self, deadline):
                world.armed.append(deadline)

            def disarm(self):
                pass

            def request(self, method, path, *, body, headers):
                world.calls.append((self, method, path, dict(headers)))

            def getresponse(self):
                response = world.responses.pop(0)
                if isinstance(response, BaseException):
                    raise response
                return response

            def close(self):
                self.closed, self.sock = True, None

        return Connection()

    def kept_factory(self, host, *, port, timeout):
        assert (host, port) == ("api.salad.com", 443) and 0 < timeout <= 2
        return self._connection(self.kept)

    def fresh_factory(self, host, *, port, timeout):
        assert (host, port) == ("api.salad.com", 443) and timeout in (2, 12)
        return self._connection(self.fresh)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def setup(world, **session_options):
    clock = Clock()
    session = ProviderSession(
        connection_factory=world.kept_factory,
        clock=clock,
        replaces=world.fresh_factory,
        **session_options,
    )
    transport = SaladHTTPTransport(selection(), connection_factory=world.fresh_factory)
    seen = []
    transport.attach(observer=lambda *a: seen.append(a), session=session)
    return transport, session, clock, seen


def get(transport, path=None):
    secret = SecretBuffer(bytearray(MARKER))
    with secret:
        return transport._request("GET", path or transport._group, secret)


def test_two_gets_reuse_one_connection_and_one_handshake():
    world = World(Response(), Response())
    transport, _, _, seen = setup(world)
    assert get(transport) == (200, {"ok": True})
    assert get(transport) == (200, {"ok": True})
    assert len(world.kept) == 1 and world.connects == 1 and not world.fresh
    assert [flags["reused"] for *_, flags in seen] == [False, True]


def test_a_post_never_uses_the_kept_connection():
    world = World(Response(), Response(202, b""), Response())
    transport, _, _, _ = setup(world)
    get(transport)
    secret = SecretBuffer(bytearray(MARKER))
    with secret:
        assert transport._request("POST", f"{transport._group}/stop", secret, body={}) == (
            202,
            None,
        )
    get(transport)
    assert len(world.kept) == 1 and len(world.fresh) == 1 and world.fresh[0].closed
    assert [c[1] for c in world.calls if c[0] is world.fresh[0]] == ["POST"]


@pytest.mark.parametrize(
    "error",
    [
        ConnectionResetError(errno.ECONNRESET, "reset"),
        BrokenPipeError(errno.EPIPE, "pipe"),
        http.client.RemoteDisconnected("closed"),
        http.client.BadStatusLine("x"),
        # Review S6: a TLS peer that closed the kept socket.
        ssl.SSLEOFError(ssl.SSL_ERROR_EOF, "EOF occurred in violation of protocol"),
        ssl.SSLZeroReturnError(ssl.SSL_ERROR_ZERO_RETURN, "TLS/SSL connection has been closed"),
    ],
)
def test_a_stale_connection_is_reopened_and_the_get_resent_once(error):
    world = World(Response(), error, Response())
    transport, _, _, seen = setup(world)
    get(transport)
    assert get(transport) == (200, {"ok": True})
    assert len(world.kept) == 2 and world.kept[0].closed and not world.kept[1].closed
    assert [c[1] for c in world.calls] == ["GET", "GET", "GET"]
    assert seen[-1][1] == "2xx" and seen[-1][3]["stale_retry"] is True


def test_a_second_failure_after_the_resend_is_an_ordinary_failed_read():
    world = World(Response(), ConnectionResetError(), ConnectionResetError(), Response())
    transport, _, _, seen = setup(world)
    get(transport)
    with pytest.raises(_Failure) as caught:
        get(transport)
    assert (caught.value.reason, caught.value.detail) == ("provider_unavailable", "reset")
    assert len(world.calls) == 3  # one resend only
    assert world.kept[1].closed  # the resend's connection is not kept either
    get(transport)
    assert len(world.kept) == 3 and seen[-1][3]["stale_retry"] is False


@pytest.mark.parametrize(
    "error",
    [
        ConnectionResetError(),
        ssl.SSLEOFError(ssl.SSL_ERROR_EOF, "eof"),
        ssl.SSLZeroReturnError(ssl.SSL_ERROR_ZERO_RETURN, "closed"),
    ],
)
def test_a_fresh_connection_failure_is_never_resent(error):
    world = World(error)
    transport, _, _, _ = setup(world)
    with pytest.raises(_Failure):
        get(transport)
    assert len(world.calls) == 1 and world.kept[0].closed


def test_an_ssl_eof_after_the_resend_is_an_ordinary_failed_read():
    eof = ssl.SSLEOFError(ssl.SSL_ERROR_EOF, "eof")
    world = World(Response(), eof, eof, Response())
    transport, _, _, _ = setup(world)
    get(transport)
    with pytest.raises(_Failure):
        get(transport)
    assert len(world.calls) == 3  # one resend only


def test_a_timeout_discards_the_connection():
    world = World(Response(), TimeoutError(), Response())
    transport, _, _, _ = setup(world)
    get(transport)
    with pytest.raises(_Failure) as caught:
        get(transport)
    assert caught.value.detail == "timeout"
    assert world.kept[0].closed and len(world.calls) == 2  # a timeout is not resent
    get(transport)
    assert len(world.kept) == 2


def test_an_alarm_raised_mid_response_discards_the_connection():
    # alarm_budget raises TimeoutError asynchronously inside the request.
    world = World(Response(), Response(fail_read=TimeoutError("alarm")), Response())
    transport, _, _, _ = setup(world)
    get(transport)
    with pytest.raises(_Failure):
        get(transport)
    assert world.kept[0].closed
    get(transport)
    assert len(world.kept) == 2


def test_a_release_that_never_ran_is_never_trusted():
    world = World(Response(), Response())
    transport, session, _, _ = setup(world)
    session.acquire(time.monotonic() + 2)  # in flight, release skipped (an alarm in finally)
    get(transport)
    assert world.kept[0].closed and len(world.kept) == 2


@pytest.mark.parametrize(
    "response",
    [
        Response(429, BODY),
        Response(500, BODY),
        Response(503, BODY),
        Response(200, BODY, will_close=True),
    ],
)
def test_a_429_or_5xx_or_connection_close_discards_after_the_reply(response):
    world = World(response, Response())
    transport, _, _, _ = setup(world)
    try:
        get(transport)
    except _Failure:
        pass
    assert world.kept[0].closed
    get(transport)
    assert len(world.kept) == 2


@pytest.mark.parametrize(
    "response",
    [
        Response(200, b"{" + b" " * salad_http.LIMIT + b"}"),
        Response(200, b"<html>gateway</html>", {"Content-Type": "text/html"}),
        Response(404, b"<html>not found</html>"),
    ],
)
def test_an_over_limit_or_html_body_discards(response):
    world = World(response, Response())
    transport, _, _, _ = setup(world)
    with pytest.raises(_Failure):
        get(transport)
    assert world.kept[0].closed
    get(transport)
    assert len(world.kept) == 2


def test_a_clean_404_absence_answer_keeps_the_connection():
    world = World(Response(404, json.dumps({"title": "Not Found"}).encode()), Response())
    transport, _, _, _ = setup(world)
    secret = SecretBuffer(bytearray(MARKER))
    with secret:
        assert transport._request("GET", transport._group, secret, absent_ok=True)[0] == 404
    get(transport)
    assert len(world.kept) == 1


def test_idle_age_and_request_count_force_a_reconnect():
    world = World(*[Response() for _ in range(9)])
    transport, _, clock, _ = setup(world, max_age_seconds=50.0, max_requests=3)
    get(transport)
    clock.now += 31  # idle past 30 s
    get(transport)
    assert len(world.kept) == 2
    clock.now += 20
    get(transport)
    clock.now += 20
    get(transport)  # third on this connection: still within the count
    assert len(world.kept) == 2
    get(transport)  # fourth: past max_requests
    assert len(world.kept) == 3
    for _ in range(2):
        clock.now += 29
        get(transport)
    assert len(world.kept) == 4  # 58 s old: past max_age_seconds
    assert ProviderSession().__dict__["_idle"] == 30.0
    assert ProviderSession().__dict__["_max_age"] == 600.0
    assert ProviderSession().__dict__["_max_requests"] == 1000


def test_a_bound_session_belongs_to_the_binding_thread_before_any_request():
    """Review N4: ``serve`` binds the session to the loop thread before its first pass, so a
    daemon thread that happens to send first never becomes the owner."""
    world = World(Response(), Response())
    transport, session, _, _ = setup(world)
    assert session.bind() is True and session.bind() is True
    results = []
    thread = threading.Thread(
        target=lambda: results.append((session.bind(), session.usable(), get(transport)))
    )
    thread.start()
    thread.join(5)
    assert results == [(False, False, (200, {"ok": True}))]
    assert len(world.fresh) == 1 and len(world.kept) == 0
    get(transport)
    assert len(world.kept) == 1 and session.usable()


def test_another_thread_gets_a_fresh_connection():
    world = World(Response(), Response(), Response())
    transport, session, _, _ = setup(world)
    get(transport)
    results = []
    thread = threading.Thread(target=lambda: results.append((session.usable(), get(transport))))
    thread.start()
    thread.join(5)
    assert results == [(False, (200, {"ok": True}))]
    assert len(world.fresh) == 1 and world.fresh[0].closed
    assert len(world.kept) == 1 and not world.kept[0].closed
    get(transport)
    assert len(world.kept) == 1


def test_a_preflight_session_ignores_the_kept_connection():
    world = World(Response(), Response())
    transport, _, _, _ = setup(world)
    salad_http._SESSIONS.current = dict(
        owner=transport, connection=None, connected=None, deadline=time.monotonic() + 2
    )
    try:
        get(transport)
        get(transport)
    finally:
        salad_http._SESSIONS.current = None
    assert not world.kept and len(world.fresh) == 1


def test_the_two_second_total_still_covers_a_reconnect():
    world = World(Response(), ConnectionResetError(), Response())
    transport, _, _, _ = setup(world)
    get(transport)
    before = time.monotonic()
    get(transport)
    after = time.monotonic()
    first, resend = world.armed[1], world.armed[2]
    assert first == resend  # the reconnect runs under the same request deadline
    assert before + 2 - 0.5 <= resend <= after + 2


def test_presend_diagnostics_are_unchanged_on_a_failed_reconnect():
    error = OSError(errno.ECONNREFUSED, "refused")
    plain = SaladHTTPTransport(
        selection(), connection_factory=World(connect_error=error).fresh_factory
    )
    with pytest.raises(_Failure) as without:
        get(plain)
    world = World(connect_error=error)
    transport, _, _, seen = setup(world)
    with pytest.raises(_Failure) as kept:
        get(transport)
    assert (kept.value.presend, kept.value.error_type) == (
        without.value.presend,
        without.value.error_type,
    )
    assert transport._presend == plain._presend and seen[-1][1] == "connect"
    # A stale resend whose reconnect fails is also reported at the connect phase.
    world = World(Response(), ConnectionResetError())
    transport, _, _, seen = setup(world)
    get(transport)
    world.connect_error = error
    with pytest.raises(_Failure) as stale:
        get(transport)
    assert stale.value.presend == without.value.presend and seen[-1][1] == "connect"


def test_the_secret_header_is_sent_per_request_and_never_stored_on_the_session():
    world = World(Response(), Response())
    transport, session, _, _ = setup(world)
    get(transport)
    get(transport)
    assert [c[3]["Salad-Api-Key"] for c in world.calls] == [MARKER.decode()] * 2
    held = repr(vars(session)) + repr(vars(world.kept[0]))
    assert MARKER.decode() not in held


def test_a_transport_with_another_connection_factory_never_uses_the_session():
    world = World(Response(), Response())
    session = ProviderSession(connection_factory=world.kept_factory)
    transport = SaladHTTPTransport(selection(), connection_factory=world.fresh_factory)
    transport.attach(session=session)
    get(transport)
    get(transport)
    assert not world.kept and len(world.fresh) == 2


def test_without_a_session_nothing_changes():
    world = World(Response(), Response())
    transport = SaladHTTPTransport(selection(), connection_factory=world.fresh_factory)
    get(transport)
    get(transport)
    assert len(world.fresh) == 2 and all(c.closed for c in world.fresh)


def test_discard_is_safe_in_any_state():
    session = ProviderSession()
    session.discard()
    session.discard()


# A real TLS server on 127.0.0.1 (no network): one handshake for two GETs, and a server-side
# close of the kept connection is survived by the one resend.


def _certificate(directory):
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "tessera-test")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = directory / "cert.pem", directory / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


@pytest.mark.parametrize("ragged_eof", [False, True], ids=["remote-disconnected", "ssl-eof"])
def test_a_real_local_tls_server_reuses_the_handshake_and_survives_a_server_close(
    tmp_path, ragged_eof
):
    """``ssl-eof`` (review S6): the client socket reports the server's close without a TLS
    close_notify as ``ssl.SSLEOFError`` instead of an empty read; the GET is resent all the same."""
    cert_path, key_path = _certificate(tmp_path)
    handshakes, requests, close_after = [], [], {"next": False}

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            handshakes.append(1)
            super().setup()

        def do_GET(self):
            requests.append((self.path, self.headers.get("Salad-Api-Key")))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(BODY)))
            self.end_headers()
            self.wfile.write(BODY)
            if close_after["next"]:
                close_after["next"] = False
                self.close_connection = True  # silently, no Connection: close header

        def log_message(self, *args):
            pass

    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert_path, key_path)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.socket = server_context.wrap_socket(server.socket, server_side=True)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client_context = ssl.create_default_context(cafile=str(cert_path))
    made = []

    def factory(host, *, port=443, timeout):
        assert host == "api.salad.com"
        connection = KeptHTTPSConnection(
            "127.0.0.1", port=server.server_address[1], timeout=timeout, context=client_context
        )
        made.append(connection)
        return connection

    session = ProviderSession(connection_factory=factory, replaces=None)
    transport = SaladHTTPTransport(selection(), connection_factory=None)
    seen = []
    transport.attach(observer=lambda *a: seen.append(a), session=session)
    try:
        assert get(transport) == (200, {"ok": True})
        close_after["next"] = True
        assert get(transport) == (200, {"ok": True})
        assert len(handshakes) == 1 and len(made) == 1
        time.sleep(0.2)  # the server has closed the kept connection
        if ragged_eof:
            made[0].sock.suppress_ragged_eofs = False
        assert get(transport) == (200, {"ok": True})
        assert len(handshakes) == 2 and len(made) == 2
        assert seen[-1][3]["stale_retry"] is True and seen[-1][1] == "2xx"
        assert [key for _, key in requests][-1] == MARKER.decode()
        assert get(transport) == (200, {"ok": True})
        assert len(handshakes) == 2 and [flags["reused"] for *_, flags in seen] == [
            False,
            True,
            True,
            True,
        ]
    finally:
        session.discard()
        server.shutdown()
        server.server_close()
    assert port
