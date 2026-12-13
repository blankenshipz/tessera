"""ADR 0306: the GPU runtime retries its identity-token fetch and says why it finally failed.

The fetch from the instance metadata service has no side effect, so any failure (refused,
timeout, non-200, bad shape, expired token) is tried again: 10 s per try, pauses 1, 2, 4, 8 s
(then 8 s), at most IDENTITY_BUDGET_SECONDS in all and never past the custody deadline. The
final failure stays reason ``custody`` and carries one closed ``detail`` token on the status
line. Fakes only: a fake clock and fake connections, no network."""

from __future__ import annotations

import base64
import json
import time

import pytest
from test_gpu_runtime_v1 import OP, rt

from tessera_control.salad_container_log import (
    RUNTIME_STATUS_SCHEMA,
    runtime_status_lines,
    summarize_container_log,
)


def _token(exp_offset=600, payload=None):
    claims = {"exp": int(time.time()) + exp_offset} if payload is None else payload
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"aaa.{encoded}.ccc"


class Reply:
    def __init__(self, status, body):
        self.status = status
        self.body = body

    def read(self, n=-1):
        return self.body if isinstance(self.body, bytes) else json.dumps(self.body).encode()


GOOD = Reply(200, {"jwt": _token()})


class Clock:
    def __init__(self):
        self.now = time.monotonic()
        self.sleeps = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def _identity(monkeypatch, script, *, until=1000.0):
    """An HTTPSCustody whose IMDS connections play ``script``; a timeout costs its try's limit."""
    clock = Clock()
    tries = []
    queue = list(script)

    class Conn:
        def __init__(self, host, port, timeout=None):
            assert (host, port) == ("169.254.169.254", 80)
            self.timeout = timeout

        def request(self, method, path, body=None, headers=None):
            assert (method, path, headers) == ("GET", "/v1/token", {"Metadata": "true"})
            tries.append(self.timeout)
            self.step = queue.pop(0) if queue else TimeoutError()
            if isinstance(self.step, ConnectionRefusedError):
                raise self.step

        def getresponse(self):
            if isinstance(self.step, TimeoutError):
                clock.now += self.timeout
            if isinstance(self.step, BaseException):
                raise self.step
            return self.step

        def close(self):
            pass

    monkeypatch.setattr(rt.http.client, "HTTPConnection", Conn)
    monkeypatch.setattr(rt, "IDENTITY_CLOCK", clock)
    monkeypatch.setattr(rt, "IDENTITY_SLEEP", clock.sleep)
    custody = rt.HTTPSCustody.__new__(rt.HTTPSCustody)
    custody.binding = {"operation": OP, "epoch": "7", "destination": "custody.example.com"}
    custody.deadline = clock.now + until
    return custody, clock, tries


def test_a_first_good_token_needs_no_retry(monkeypatch):
    custody, clock, tries = _identity(monkeypatch, [GOOD])
    token, expiry = custody.identity()
    assert token.startswith("aaa.") and expiry > time.time()
    assert tries == [rt.IDENTITY_TRY_SECONDS] == [10] and clock.sleeps == []


@pytest.mark.parametrize(
    "failure",
    [
        ConnectionRefusedError(),
        TimeoutError(),
        ConnectionResetError(),
        Reply(404, b"not yet"),
        Reply(403, b""),
        Reply(200, b"not json"),
        Reply(200, {"jwt": "no-dots"}),
        Reply(200, {"jwt": _token(exp_offset=-5)}),
    ],
    ids=["refused", "timeout", "reset", "404", "403", "json", "shape", "expired"],
)
def test_any_failure_is_tried_again_after_the_first_pause(monkeypatch, failure):
    custody, clock, tries = _identity(monkeypatch, [failure, GOOD])
    assert custody.identity()[0].startswith("aaa.")
    assert len(tries) == 2 and clock.sleeps == [1.0]


def test_pauses_double_to_eight_seconds_then_stay_capped(monkeypatch):
    custody, clock, tries = _identity(monkeypatch, [ConnectionRefusedError()] * 6 + [GOOD])
    custody.identity()
    assert clock.sleeps == [1.0, 2.0, 4.0, 8.0, 8.0, 8.0]
    assert rt.IDENTITY_PAUSES == (1.0, 2.0, 4.0, 8.0)


def test_the_whole_fetch_is_bounded_by_ninety_seconds(monkeypatch):
    start = time.monotonic()
    custody, clock, tries = _identity(monkeypatch, [TimeoutError()] * 50)
    begun = clock.now
    with pytest.raises(rt.Failure) as caught:
        custody.identity()
    assert caught.value.code == "custody" and caught.value.detail == "identity_timeout"
    assert clock.now - begun <= rt.IDENTITY_BUDGET_SECONDS == 90
    assert all(t <= 10 for t in tries) and len(tries) >= 5
    assert time.monotonic() - start < 5  # no real waiting


def test_refused_tries_are_many_but_still_inside_the_budget(monkeypatch):
    custody, clock, tries = _identity(monkeypatch, [ConnectionRefusedError()] * 50)
    begun = clock.now
    with pytest.raises(rt.Failure) as caught:
        custody.identity()
    assert caught.value.detail == "identity_refused"
    assert clock.now - begun <= 90 and len(tries) >= 10


def test_the_custody_deadline_bounds_the_retry(monkeypatch):
    custody, clock, tries = _identity(monkeypatch, [Reply(404, b"")] * 50, until=12.0)
    begun = clock.now
    with pytest.raises(rt.Failure) as caught:
        custody.identity()
    assert caught.value.detail == "identity_status"
    assert clock.now - begun <= 12.0


def test_a_passed_deadline_fails_without_a_try(monkeypatch):
    custody, clock, tries = _identity(monkeypatch, [GOOD], until=-1.0)
    with pytest.raises(rt.Failure) as caught:
        custody.identity()
    assert caught.value.code == "custody" and caught.value.detail == "identity_timeout"
    assert tries == []


@pytest.mark.parametrize(
    ("failure", "detail"),
    [
        (ConnectionRefusedError(), "identity_refused"),
        (ConnectionResetError(), "identity_refused"),
        (rt.http.client.RemoteDisconnected("x"), "identity_refused"),
        (TimeoutError(), "identity_timeout"),
        (Reply(404, b""), "identity_status"),
        (Reply(500, b""), "identity_status"),
        (Reply(200, b"x" * 4097), "identity_shape"),
        (Reply(200, b"[1]"), "identity_shape"),
        (Reply(200, {"jwt": "a.b"}), "identity_shape"),
        (Reply(200, {"jwt": "a" * 1001}), "identity_shape"),
        (Reply(200, {"jwt": _token(payload={"sub": "x"})}), "identity_shape"),
        (Reply(200, {"jwt": _token(payload={"exp": "soon"})}), "identity_shape"),
        (Reply(200, {"jwt": _token(exp_offset=-60)}), "identity_clock"),
    ],
)
def test_the_last_failure_names_a_closed_detail(monkeypatch, failure, detail):
    custody, clock, tries = _identity(monkeypatch, [failure] * 60)
    with pytest.raises(rt.Failure) as caught:
        custody.identity()
    assert caught.value.code == "custody" and caught.value.detail == detail
    assert detail in rt.IDENTITY_DETAILS


def test_detail_tokens_are_closed():
    assert rt.IDENTITY_DETAILS == {
        "identity_refused", "identity_timeout", "identity_status", "identity_shape",
        "identity_clock",
    }  # fmt: skip


# -- the status line -----------------------------------------------------------------------


def _main_line(monkeypatch, capsys, error):
    def boom(*a, **k):
        raise error

    monkeypatch.setattr(rt, "execute", boom)
    monkeypatch.setattr(rt, "parse_argv", lambda argv: {"max_seconds": 600})
    assert rt.main(["x"]) == 1
    return json.loads(capsys.readouterr().out)


def test_the_status_line_carries_the_detail_next_to_reason_custody(monkeypatch, capsys):
    error = rt.Failure("custody")
    error.detail = "identity_status"
    assert _main_line(monkeypatch, capsys, error) == {
        "schema": rt.STATUS_SCHEMA, "status": "failed", "reason": "custody",
        "detail": "identity_status",
    }  # fmt: skip


def test_an_unknown_detail_is_never_printed(monkeypatch, capsys):
    error = rt.Failure("custody")
    error.detail = "Connection refused by 10.0.0.1"
    line = _main_line(monkeypatch, capsys, error)
    assert "detail" not in line and line["reason"] == "custody"


def test_a_failure_without_detail_prints_todays_line(monkeypatch, capsys):
    line = _main_line(monkeypatch, capsys, rt.Failure("custody"))
    assert line == {"schema": rt.STATUS_SCHEMA, "status": "failed", "reason": "custody"}


def test_the_claim_keeps_its_minimum_after_a_slow_identity(monkeypatch, tmp_path):
    """A claim is never spent with less than MIN_CLAIM_SECONDS left, even after the retry."""
    from test_gpu_runtime_v1 import BLOBS, make_request, opener_for

    request, _ = make_request()
    log = []
    end = time.monotonic() + rt.MIN_CLAIM_SECONDS + 30

    def factory(binding, deadline):
        log.append("identity")
        monkeypatch.setattr(rt.time, "monotonic", lambda: end - rt.MIN_CLAIM_SECONDS + 1)
        return object()

    with pytest.raises(rt.Failure) as caught:
        rt.execute(
            request, end, str(tmp_path), custody_factory=factory, opener=opener_for(BLOBS),
            installer=lambda *a: "s", entry_runner=lambda *a: None,
        )  # fmt: skip
    assert caught.value.code == "deadline" and log == ["identity"]


# -- the control-side log parser reads old and new lines -----------------------------------


def test_the_parser_keeps_a_closed_detail_and_drops_any_other():
    lines = [
        json.dumps(
            {
                "schema": RUNTIME_STATUS_SCHEMA,
                "status": "failed",
                "reason": "custody",
                "detail": "identity_refused",
            },
            separators=(",", ":"),
        ),  # fmt: skip
        json.dumps(
            {
                "schema": RUNTIME_STATUS_SCHEMA,
                "status": "failed",
                "reason": "custody",
                "detail": "rm_rf",
            },
            separators=(",", ":"),
        ),  # fmt: skip
        json.dumps(
            {"schema": RUNTIME_STATUS_SCHEMA, "status": "failed", "reason": "custody"},
            separators=(",", ":"),
        ),  # fmt: skip
    ]
    # Salad hands the newest line first; the summary puts them in time order.
    log = summarize_container_log([{"text_log": line} for line in reversed(lines)])
    assert runtime_status_lines(log) == [
        {"status": "failed", "reason": "custody", "detail": "identity_refused"},
        {"status": "failed", "reason": "custody"},
        {"status": "failed", "reason": "custody"},
    ]


def test_a_parsed_json_log_line_keeps_its_detail_and_old_lines_are_unchanged():
    new = {"schema": RUNTIME_STATUS_SCHEMA, "status": "failed", "reason": "custody",
           "detail": "identity_clock"}  # fmt: skip
    old = {"schema": RUNTIME_STATUS_SCHEMA, "status": "failed", "reason": "custody"}
    log = summarize_container_log([{"json_log": old}, {"json_log": new}])
    assert log["lines"][1] == (
        '{"reason":"custody","schema":"tessera.gpu-runtime-status.v1","status":"failed"}'
    )
    assert runtime_status_lines(log) == [
        {"status": "failed", "reason": "custody", "detail": "identity_clock"},
        {"status": "failed", "reason": "custody"},
    ]


def test_a_non_string_detail_is_dropped_not_an_error():
    body = {"schema": RUNTIME_STATUS_SCHEMA, "status": "failed", "reason": "custody",
            "detail": ["identity_refused"]}  # fmt: skip
    log = summarize_container_log([{"json_log": body}])
    assert runtime_status_lines(log) == [{"status": "failed", "reason": "custody"}]
