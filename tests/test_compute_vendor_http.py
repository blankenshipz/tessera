"""The pinned HTTPS transport and response helpers, over an in-memory httpx transport."""

from __future__ import annotations

import logging
import socket
import ssl

import httpx
import pytest
from compute_vendor_payloads import CREDENTIAL, credential

from tessera_control import compute_vendor_http as http
from tessera_control.compute_vendor_errors import VendorTransportError

ORIGIN = "https://api.vendor.test"


def transport(handler, **options):
    return http.HttpxVendorTransport(ORIGIN, transport=httpx.MockTransport(handler), **options)


def get(path="/v2/pods", **options):
    return http.VendorHttpRequest("GET", path, operation="read", **options)


@pytest.mark.parametrize(
    "origin",
    [
        "http://api.vendor.test",
        "https://api.vendor.test/",
        "https://api.vendor.test/v2",
        "https://user@api.vendor.test",
        "https://api.vendor.test:8443",
        "",
    ],
)
def test_the_origin_is_a_bare_https_host(origin):
    with pytest.raises(ValueError):
        http.HttpxVendorTransport(origin)


@pytest.mark.parametrize(
    "path",
    ["", "v2", "//evil.test/x", "https://evil.test", "/a/../b", "/a?b=c", "/a#b", "/a b", "/a%2f"],
)
def test_the_path_is_plain(path):
    with pytest.raises(ValueError):
        get(path)


@pytest.mark.parametrize("name", ["Authorization", "authorization", "Host", "Cookie", "Bad Name"])
def test_a_caller_may_not_set_transport_headers(name):
    with pytest.raises(ValueError):
        get(headers=(("Accept", "x"), (name, "x")))


def test_a_header_value_cannot_smuggle_a_line():
    with pytest.raises(ValueError):
        get(headers=(("Idempotency-Key", "a\r\nAuthorization: b"),))


def test_a_request_as_sent():
    seen = []

    def handler(request):
        seen.append(request)
        headers = {"Content-Type": "application/json", "Set-Cookie": "a=b", "Retry-After": "3"}
        return httpx.Response(200, json={"ok": True}, headers=headers)

    request = http.VendorHttpRequest(
        "POST",
        "/v2/pods",
        query=(("b", "2 &"), ("a", "1")),
        headers=(("Idempotency-Key", "k1"),),
        json_body={"b": 1, "a": "x"},
        operation="create",
        mutating=True,
    )
    response = transport(handler).send(request, credential())
    sent = seen[0]
    assert str(sent.url) == f"{ORIGIN}/v2/pods?b=2+%26&a=1"
    assert sent.headers["authorization"] == f"Bearer {CREDENTIAL}"
    assert sent.headers["idempotency-key"] == "k1"
    assert sent.content == b'{"a":"x","b":1}' == request.body_bytes()
    assert response.status == 200
    assert dict(response.headers) == {"content-type": "application/json", "retry-after": "3"}


def test_no_redirect_is_followed():
    calls = []

    def handler(request):
        calls.append(request.url)
        return httpx.Response(302, headers={"Location": "https://evil.test/"})

    response = transport(handler).send(get(), credential())
    assert response.status == 302 and len(calls) == 1


def test_the_environment_is_not_trusted(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.test:1")
    live = http.HttpxVendorTransport(ORIGIN)
    assert live._client.trust_env is False and live._client.follow_redirects is False
    with pytest.raises(ValueError):
        http.HttpxVendorTransport(ORIGIN, client=httpx.Client())


def test_only_the_default_client_is_live_evidence():
    injected = httpx.Client(trust_env=False, transport=httpx.MockTransport(lambda r: None))

    class Boastful:
        evidence_class = "live"

    assert http.evidence_class_of(http.HttpxVendorTransport(ORIGIN)) == "live"
    for other in (
        transport(lambda request: None),
        http.HttpxVendorTransport(ORIGIN, client=injected),
        Boastful(),
    ):
        assert http.evidence_class_of(other) == "synthetic"


def test_the_body_is_bounded():
    small = transport(lambda request: httpx.Response(200, content=b"x" * 100), max_body_bytes=100)
    assert len(small.send(get(), credential()).body) == 100
    big = transport(lambda request: httpx.Response(200, content=b"x" * 101), max_body_bytes=100)
    with pytest.raises(VendorTransportError) as caught:
        big.send(get(), credential())
    assert (caught.value.phase, caught.value.cls) == ("sent", "body_too_large")


def test_a_trickled_body_is_bounded_in_time():
    ticks = iter([0.0, 5.0, 25.0, 45.0])

    def handler(request):
        return httpx.Response(200, content=iter([b"a", b"b", b"c"]))

    with pytest.raises(VendorTransportError) as caught:
        transport(handler, clock=lambda: next(ticks)).send(get(), credential())
    assert (caught.value.phase, caught.value.cls) == ("sent", "timeout")


def _caused(error, cause):
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    ("error", "phase", "cls"),
    [
        (httpx.ConnectError("x"), "not_sent", "connect"),
        (_caused(httpx.ConnectError("x"), ssl.SSLCertVerificationError("bad")), "not_sent", "tls"),
        (_caused(httpx.ConnectError("x"), socket.gaierror()), "not_sent", "dns"),
        (httpx.ConnectTimeout("x"), "not_sent", "timeout"),
        (httpx.PoolTimeout("x"), "not_sent", "timeout"),
        (httpx.UnsupportedProtocol("x"), "not_sent", "other"),
        (httpx.ReadTimeout("x"), "sent", "timeout"),
        (httpx.WriteTimeout("x"), "sent", "timeout"),
        (httpx.ReadError("x"), "sent", "reset"),
        (httpx.WriteError("x"), "sent", "reset"),
        (httpx.RemoteProtocolError("x"), "sent", "reset"),
        (RuntimeError("x"), "sent", "other"),
    ],
)
def test_every_failure_is_closed_and_carries_no_request(error, phase, cls):
    def handler(request):
        raise error

    with pytest.raises(VendorTransportError) as caught:
        transport(handler).send(get(), credential())
    assert (caught.value.phase, caught.value.cls) == (phase, cls)
    # httpx keeps the request, with its Authorization header, on the error.
    assert caught.value.__cause__ is None and caught.value.__context__ is None


def test_http_client_logs_are_redacted(caplog):
    def handler(request):
        logging.getLogger("httpx").debug("headers %s", request.headers["authorization"])
        return httpx.Response(200)

    with caplog.at_level(logging.DEBUG):
        transport(handler).send(get(), credential())
    assert "headers" in caplog.text and CREDENTIAL not in caplog.text


def test_the_request_digest_and_repr_hide_the_body():
    one = http.VendorHttpRequest("PUT", "/a", json_body={"env": "hidden-value"})
    other = http.VendorHttpRequest("PUT", "/a", json_body={"env": "hidden-other"})
    assert "hidden" not in repr(one)
    assert one.digest() != other.digest() and len(one.digest()) == 64
    assert "hidden" not in repr(http.VendorHttpResponse(200, {}, b"hidden"))
    keyed = [get(headers=(("Idempotency-Key", key),)).digest() for key in ("a", "b")]
    assert keyed[0] == keyed[1] != get().digest()  # header names count, values do not


@pytest.mark.parametrize("body", [b"", b"[]", b"1", b"{", b'{"a": NaN}', b"\xff", b"[" * 100000])
def test_parse_object_refuses(body):
    assert http.parse_object(body) is None


def test_allowlist():
    raw = {
        "id": "a",
        "env": {"X": "y"},
        "nested": {"count": 2, "deep": {"x": 1}},
        "note": "k" * 30,
        "long": "ab " * 100,
        "rate": 0.5,
        "infinite": float("inf"),
        "gone": None,
    }
    names = ("id", "nested.count", "nested.deep", "note", "long", "rate", "infinite", "gone", "no")
    kept = http.allowlist(raw, names)
    assert set(kept) == {"id", "nested.count", "note", "long", "rate", "gone"}
    assert kept["note"] == "[redacted]" and len(kept["long"]) == 200
