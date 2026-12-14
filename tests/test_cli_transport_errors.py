"""CLI transports tell a slow control from a stopped or unreachable one (ADR 0316 item 4)."""

from __future__ import annotations

import io
import json
import socket
import urllib.error

import pytest

from tessera_control import store
from tessera_control.agent_research_review import (
    MUTATING_TIMEOUT_SECONDS,
    LocalTransport,
    ReviewError,
    error_payload,
    transport_error,
    transport_timeout,
)
from tessera_control.delegated_launch import AgentTransport

TOKEN = "Bearer tok-secret-value-123"
KEY = "launch-0123abcd"


class _Response:
    def __init__(self, raw, status=200):
        self.raw, self.status, self.headers = raw, status, {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, limit=-1):
        return self.raw


class _Opener:
    def __init__(self, outcome):
        self.outcome = outcome
        self.timeouts = []

    def open(self, request, timeout=None):
        self.timeouts.append(timeout)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def _agent(outcome):
    transport = AgentTransport("http://127.0.0.1:9", TOKEN)
    transport.opener = _Opener(outcome)
    return transport


def _fail(transport, method="POST", key=KEY):
    with pytest.raises(ReviewError) as caught:
        transport(method, "/projects/p/campaigns", {"a": 1} if method != "GET" else None, key)
    return caught.value


def test_timeout_says_slow_and_names_same_key_retry(monkeypatch):
    monkeypatch.delenv("TESSERA_CLI_TIMEOUT_SECONDS", raising=False)
    for cause in (TimeoutError(), urllib.error.URLError(TimeoutError("timed out"))):
        error = _fail(_agent(cause))
        assert str(error) == (
            "Control service slow (timed out after 60 s); the request may still complete; "
            f"retry with the same idempotency key {KEY}"
        )
        assert error_payload(error) == {"error": str(error), "kind": "timeout", "retryable": True}


def test_read_timeout_says_safe_to_retry(monkeypatch):
    monkeypatch.delenv("TESSERA_CLI_TIMEOUT_SECONDS", raising=False)
    error = _fail(_agent(urllib.error.URLError(TimeoutError())), method="GET", key=None)
    assert str(error) == "Control service slow (timed out after 30 s); safe to retry"
    assert error.kind == "timeout" and error.retryable


def test_connection_refused_is_told_apart():
    with socket.socket() as probe:  # a loopback port with nothing listening
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    transport = LocalTransport(f"http://127.0.0.1:{port}", TOKEN)
    error = _fail(transport, method="GET", key=None)
    assert str(error) == "Control service not running or refusing connections"
    assert error_payload(error) == {"error": str(error), "kind": "refused"}


def test_other_network_error_names_its_class():
    error = _fail(_agent(urllib.error.URLError(ConnectionResetError("reset"))))
    assert str(error) == "Control service unreachable (ConnectionResetError)"
    assert error.kind == "unreachable" and not error.retryable
    error = _fail(_agent(OSError("no route")))
    assert str(error) == "Control service unreachable (OSError)"


def test_bad_json_body_is_not_unreachable():
    error = _fail(_agent(_Response(b"<html>proxy</html>")))
    assert str(error) == "Control service answered with an unreadable body"
    assert error_payload(error)["kind"] == "bad_body"
    assert "unreachable" not in str(error)


def test_http_error_status_still_relayed():
    body = io.BytesIO(json.dumps({"detail": "control_busy"}).encode())
    error = urllib.error.HTTPError("http://127.0.0.1:9/x", 503, "busy", {}, body)
    assert _agent(error)("POST", "/x", {}, KEY) == (503, {"detail": "control_busy"})


def test_no_secret_in_any_message():
    url = "http://user:pw@127.0.0.1:9/projects/p"
    causes = [
        TimeoutError(url),
        urllib.error.URLError(TimeoutError(TOKEN)),
        ConnectionRefusedError(TOKEN),
        urllib.error.URLError(OSError(url)),
        ValueError(TOKEN),
        RuntimeError(TOKEN),
    ]
    for cause in causes:
        for mutating in (True, False):
            error = transport_error(cause, timeout=60, mutating=mutating, key="bad key\n" + TOKEN)
            text = json.dumps(error_payload(error))
            assert "tok-secret" not in text and "pw@" not in text and "Bearer" not in text
            assert "127.0.0.1" not in text and "Authorization" not in text


def test_mutating_timeout_exceeds_control_lock_wait(monkeypatch):
    monkeypatch.delenv("TESSERA_CLI_TIMEOUT_SECONDS", raising=False)
    assert MUTATING_TIMEOUT_SECONDS > store.CONTROL_BUSY_TIMEOUT_SECONDS
    assert transport_timeout("POST") == 60 and transport_timeout("GET") == 30
    transport = _agent(_Response(b"{}"))
    transport("POST", "/x", {}, KEY)
    transport("GET", "/x", None, None)
    assert transport.opener.timeouts == [60, 30]
    monkeypatch.setenv("TESSERA_CLI_TIMEOUT_SECONDS", "1")
    assert transport_timeout("POST") == 5
    monkeypatch.setenv("TESSERA_CLI_TIMEOUT_SECONDS", "9999")
    assert transport_timeout("GET") == 300
    monkeypatch.setenv("TESSERA_CLI_TIMEOUT_SECONDS", "nonsense")
    assert transport_timeout("POST") == 60
