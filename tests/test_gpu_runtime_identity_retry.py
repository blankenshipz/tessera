"""ADR 0306: the GPU runtime retries its identity-token fetch and says why it finally failed.

The fetch from the instance metadata service has no side effect, so any failure (refused,
timeout, non-200, bad shape, expired token) is tried again: 10 s per try, pauses 1, 2, 4, 8 s
(then 8 s), at most IDENTITY_BUDGET_SECONDS in all and never past the custody deadline. The
final failure stays reason ``custody`` and carries one closed ``detail`` token on the status
line. Fakes only: a fake clock and fake connections, no network."""

from __future__ import annotations

import base64
import json
import math
import time

import pytest
from test_gpu_runtime_v1 import OP, rt

from tessera_control.salad_container_log import (
    MAX_LINE_CHARS,
    RUNTIME_IDENTITY_ERRORS,
    RUNTIME_IDENTITY_MAX,
    RUNTIME_IMDS_STATES,
    RUNTIME_STATUS_SCHEMA,
    runtime_status_lines,
    sanitize_line,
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


STATUS_OK = Reply(200, {"ready": True, "started": True})


def _identity(monkeypatch, script, *, until=1000.0, status=None, jitter=0.5):
    """An HTTPSCustody whose IMDS token connections play ``script`` and whose /v1/status checks
    play ``status`` (each a 200 by default); a timeout costs its try's limit. Jitter 0.5 makes
    each pause exactly its base."""
    clock = Clock()
    tries = []
    queue = list(script)
    checks = list(status or [])
    clock.checks = []

    class Conn:
        def __init__(self, host, port, timeout=None):
            assert (host, port) == ("169.254.169.254", 80)
            self.timeout = timeout

        def request(self, method, path, body=None, headers=None):
            # Exactly the documented header: no proxy, no X-Forwarded-* (IMDS answers 403).
            assert (method, headers) == ("GET", {"Metadata": "true"})
            if path == "/v1/status":
                clock.checks.append(self.timeout)
                self.step = checks.pop(0) if checks else STATUS_OK
                if isinstance(self.step, ConnectionRefusedError):
                    raise self.step
                return
            assert path == "/v1/token"
            tries.append(self.timeout)
            self.step = queue.pop(0) if queue else TimeoutError()
            if callable(self.step) and not isinstance(self.step, BaseException):
                self.step = self.step()  # a reply made at the try (see ``fresh``)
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
    rt.reset_identity_tally()
    monkeypatch.setattr(rt, "IDENTITY_CLOCK", clock)
    monkeypatch.setattr(rt, "IDENTITY_SLEEP", clock.sleep)
    monkeypatch.setattr(rt, "IDENTITY_JITTER", lambda: jitter)
    custody = rt.HTTPSCustody.__new__(rt.HTTPSCustody)
    custody.binding = {"operation": OP, "epoch": "7", "destination": "custody.example.com"}
    custody.deadline = clock.now + until
    clock.queue = queue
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


def test_pauses_double_to_twelve_seconds_then_stay_capped(monkeypatch):
    custody, clock, tries = _identity(monkeypatch, [ConnectionRefusedError()] * 7 + [GOOD])
    custody.identity()
    assert clock.sleeps == [1.0, 2.0, 4.0, 8.0, 12.0, 12.0, 12.0]
    assert rt.IDENTITY_PAUSES == (1.0, 2.0, 4.0, 8.0, 12.0)


@pytest.mark.parametrize(("jitter", "factor"), [(0.0, 0.75), (0.999999, 1.25)])
def test_pauses_are_jittered_and_never_above_fifteen_seconds(monkeypatch, jitter, factor):
    custody, clock, tries = _identity(
        monkeypatch, [ConnectionRefusedError()] * 6 + [GOOD], jitter=jitter
    )
    custody.identity()
    assert clock.sleeps == pytest.approx([p * factor for p in (1.0, 2.0, 4.0, 8.0, 12.0, 12.0)])
    assert max(clock.sleeps) <= 15.0


def test_the_whole_fetch_is_bounded_by_the_budget(monkeypatch):
    start = time.monotonic()
    custody, clock, tries = _identity(monkeypatch, [TimeoutError()] * 50)
    begun = clock.now
    with pytest.raises(rt.Failure) as caught:
        custody.identity()
    assert caught.value.code == "custody" and caught.value.detail == "identity_timeout"
    assert clock.now - begun <= rt.IDENTITY_BUDGET_SECONDS == 240
    assert all(t <= 10 for t in tries) and len(tries) >= 12
    assert time.monotonic() - start < 5  # no real waiting
    assert rt.identity_status_keys() == {
        "identity_tries": len(tries), "identity_seconds": math.ceil(clock.now - begun),
        "identity_last": "timeout", "imds": "ok",
    }  # fmt: skip


def test_refused_tries_are_many_but_still_inside_the_budget(monkeypatch):
    custody, clock, tries = _identity(monkeypatch, [ConnectionRefusedError()] * 50)
    begun = clock.now
    with pytest.raises(rt.Failure) as caught:
        custody.identity()
    assert caught.value.detail == "identity_refused"
    assert clock.now - begun <= 240 and len(tries) >= 20


def test_the_budget_stays_under_the_guardians_first_call_floor():
    """The guardian's first-call deadline (at least MIN_FIRST_CALL_SECONDS, counted from its
    first sight of the assigned machine) must not cut a fetch the runtime is still allowed:
    the budget leaves the margin for start-up and the first custody call."""
    from tessera_control.salad_guardian import MIN_FIRST_CALL_SECONDS

    margin = rt.IDENTITY_FIRST_CALL_MARGIN_SECONDS
    assert margin >= 60
    assert rt.IDENTITY_BUDGET_SECONDS <= MIN_FIRST_CALL_SECONDS - margin
    assert rt.IDENTITY_BUDGET_SECONDS >= 200  # the longer wait of the image follow-up


# -- the /v1/status check ------------------------------------------------------------------


def test_a_status_check_precedes_the_token_once_per_fetch(monkeypatch):
    custody, clock, tries = _identity(monkeypatch, [ConnectionRefusedError(), GOOD])
    custody.identity()
    assert clock.checks == [rt.IDENTITY_STATUS_SECONDS] == [2]  # one quick check, not per try
    assert len(tries) == 2 and rt.identity_status_keys()["imds"] == "ok"


@pytest.mark.parametrize(
    ("check", "state"),
    [
        (TimeoutError(), "down"),
        (ConnectionRefusedError(), "down"),
        (OSError("unreachable"), "down"),
        (Reply(404, b"container-not-found"), "bad"),
        (Reply(403, b""), "bad"),
    ],
)
def test_a_failed_status_check_still_tries_the_token(monkeypatch, check, state):
    custody, clock, tries = _identity(monkeypatch, [GOOD], status=[check])
    begun = clock.now
    assert custody.identity()[0].startswith("aaa.")
    assert len(tries) == 1 and clock.now - begun <= rt.IDENTITY_STATUS_SECONDS
    assert rt.identity_status_keys() == {
        "identity_tries": 1, "identity_seconds": math.ceil(clock.now - begun), "imds": state,
    }  # fmt: skip


def test_a_status_timeout_spends_only_its_short_limit_of_the_budget(monkeypatch):
    custody, clock, tries = _identity(monkeypatch, [TimeoutError()] * 50, status=[TimeoutError()])
    begun = clock.now
    with pytest.raises(rt.Failure) as caught:
        custody.identity()
    assert caught.value.detail == "identity_timeout"  # the token's failure, not the check's
    assert clock.checks == [2] and clock.now - begun <= rt.IDENTITY_BUDGET_SECONDS
    assert rt.identity_status_keys()["imds"] == "down"


def test_the_status_check_is_bounded_by_the_custody_deadline(monkeypatch):
    custody, clock, tries = _identity(monkeypatch, [GOOD], until=0.5)
    custody.identity()
    assert clock.checks == [0.5]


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


# -- identity-fetch timings on the status line ---------------------------------------------


def _tally():
    return rt.identity_status_keys()


def test_a_first_fetch_records_one_try_and_no_failure(monkeypatch):
    custody, clock, tries = _identity(monkeypatch, [GOOD])
    assert _tally() == {}  # nothing tried yet: no keys at all
    custody.identity()
    assert _tally() == {"identity_tries": 1, "identity_seconds": 0, "imds": "ok"}


def test_failed_tries_count_their_seconds_rounded_up_and_name_the_last_failure(monkeypatch):
    custody, clock, tries = _identity(monkeypatch, [ConnectionRefusedError(), TimeoutError(), GOOD])
    clock.now += 0.25  # a fraction before the fetch is not counted
    begun = clock.now

    real_once = custody._identity_once

    def slow_once(timeout, clk):
        clock.now += 0.1  # every try spends a little time
        return real_once(timeout, clk)

    custody._identity_once = slow_once
    custody.identity()
    spent = clock.now - begun  # 0.1 + 1 + (0.1 + 10) + 2 + 0.1
    assert spent == pytest.approx(13.3)
    assert _tally() == {
        "identity_tries": 3, "identity_seconds": 14, "identity_last": "timeout", "imds": "ok",
    }  # fmt: skip


def test_the_tally_spans_the_first_fetch_and_every_refresh(monkeypatch):
    custody, clock, tries = _identity(monkeypatch, [Reply(404, b""), GOOD, GOOD])
    custody.identity()
    custody.identity()
    assert _tally() == {
        "identity_tries": 3, "identity_seconds": 1, "identity_last": "status", "imds": "ok",
    }  # fmt: skip


def test_a_failed_fetch_keeps_its_timings(monkeypatch):
    custody, clock, tries = _identity(monkeypatch, [ConnectionResetError()] * 50, until=20.0)
    with pytest.raises(rt.Failure):
        custody.identity()
    keys = _tally()
    assert keys["identity_last"] == "conn_reset" and keys["identity_tries"] == len(tries)
    assert 0 < keys["identity_seconds"] <= 20


@pytest.mark.parametrize(
    ("failure", "token"),
    [
        (TimeoutError(), "timeout"),
        (ConnectionRefusedError(), "conn_refused"),
        (ConnectionResetError(), "conn_reset"),
        (rt.http.client.RemoteDisconnected("x"), "conn_reset"),
        (rt.http.client.BadStatusLine("x"), "http_exception"),
        (OSError("no route to 169.254.169.254"), "os_error"),
        (Reply(503, b""), "status"),
        (Reply(200, b"not json"), "value_error"),
        (Reply(200, b"x" * 4097), "value_error"),
        (Reply(200, {"jwt": _token(payload={"sub": "x"})}), "value_error"),
        (Reply(200, {"jwt": _token(exp_offset=-60)}), "clock"),
    ],
)
def test_the_last_failure_is_a_closed_token_never_its_text(monkeypatch, failure, token):
    custody, clock, tries = _identity(monkeypatch, [failure, GOOD])
    custody.identity()
    assert _tally()["identity_last"] == token
    assert token in rt.IDENTITY_ERRORS


def test_an_exception_outside_the_mapped_kinds_is_other():
    assert rt._identity_error(KeyError("secret")) == "other"
    assert rt._identity_error(UnicodeDecodeError("utf-8", b"x", 0, 1, "x")) == "value_error"


def test_a_reply_after_the_deadline_is_named_deadline(monkeypatch):
    clocks = []

    class LateReply(Reply):
        def read(self, n=-1):
            clocks[0].now = custody.deadline + 1.0  # the reply lands after the deadline
            return super().read(n)

    custody, clock, tries = _identity(monkeypatch, [LateReply(200, {"jwt": _token()})], until=5.0)
    clocks.append(clock)
    with pytest.raises(rt.Failure) as caught:
        custody.identity()
    assert caught.value.detail == "identity_timeout"
    assert _tally()["identity_last"] == "deadline"


def test_closed_tokens_match_controls_set():
    assert set(rt.IDENTITY_ERRORS) == RUNTIME_IDENTITY_ERRORS
    assert set(rt.IMDS_STATES) == RUNTIME_IMDS_STATES
    assert rt.IDENTITY_TALLY_MAX == RUNTIME_IDENTITY_MAX
    assert rt.STATUS_LINE_MAX_CHARS == MAX_LINE_CHARS
    # Each token survives control's sanitizer unchanged (no 20-character run to redact).
    assert all(sanitize_line(f'"{token}"') == f'"{token}"' for token in rt.IDENTITY_ERRORS)


def _timed_main_line(monkeypatch, capsys, script, error=None, **custody_kw):
    """The real ``main`` status line after an identity fetch on the fake clock."""

    def execute(request, deadline, work=None):
        custody, clock, tries = _identity(monkeypatch, script, **custody_kw)
        custody.identity()
        if error is not None:
            raise error
        return ["output.json"]

    monkeypatch.setattr(rt, "execute", execute)
    monkeypatch.setattr(rt, "parse_argv", lambda argv: {"max_seconds": 600})
    monkeypatch.setattr(rt, "LINGER_SECONDS", 0)
    code = rt.main(["x"])
    return code, capsys.readouterr().out.strip()


def test_the_retained_line_carries_the_timings(monkeypatch, capsys):
    code, raw = _timed_main_line(monkeypatch, capsys, [ConnectionRefusedError(), GOOD])
    assert code == 0
    assert json.loads(raw) == {
        "schema": rt.STATUS_SCHEMA, "status": "retained", "outputs": ["output.json"],
        "identity_tries": 2, "identity_seconds": 1, "identity_last": "conn_refused",
        "imds": "ok",
    }  # fmt: skip


def test_the_failed_line_carries_the_timings_and_stays_secret_free(monkeypatch, capsys):
    error = rt.Failure("custody")
    error.detail = "identity_timeout"
    code, raw = _timed_main_line(monkeypatch, capsys, [TimeoutError(), GOOD], error=error)
    line = json.loads(raw)
    assert code == 1 and line == {
        "schema": rt.STATUS_SCHEMA, "status": "failed", "reason": "custody",
        "detail": "identity_timeout", "identity_tries": 2, "identity_seconds": 11,
        "identity_last": "timeout", "imds": "ok",
    }  # fmt: skip
    for secret in ("aaa.", "169.254", "Metadata", "jwt", "Error"):
        assert secret not in raw


def test_main_starts_a_fresh_tally_and_prints_no_keys_without_a_fetch(monkeypatch, capsys):
    rt._IDENTITY_TALLY.update(calls=3, tries=9, seconds=40.0, last="timeout")
    line = _main_line(monkeypatch, capsys, rt.Failure("manifest"))
    assert line == {"schema": rt.STATUS_SCHEMA, "status": "failed", "reason": "manifest"}


def test_counts_are_capped_and_an_unknown_last_is_never_printed(monkeypatch):
    rt._IDENTITY_TALLY.update(calls=1, tries=123456, seconds=99999.2, last="Bad text")
    assert rt.identity_status_keys() == {"identity_tries": 9999, "identity_seconds": 9999}
    rt.reset_identity_tally()


def _closed(line):
    raw = rt.encode(line).decode()
    assert len(raw) <= rt.STATUS_LINE_MAX_CHARS and sanitize_line(raw) == raw
    return runtime_status_lines(summarize_container_log([{"text_log": raw}]))


def test_the_worst_identity_failure_line_fits_controls_line_and_parses_back():
    """The pre-claim identity failure (no step) keeps every key even at the caps; a refresh
    failure inside a step drops what does not fit rather than cut the line: here the long
    last-failure token, since dropping ``imds`` (the more expendable key) alone is not enough."""
    rt._IDENTITY_TALLY.update(
        calls=1, tries=9999, seconds=9999.0, last="http_exception", imds="down"
    )
    failed = {"schema": rt.STATUS_SCHEMA, "status": "failed", "reason": "custody",
              "detail": "identity_timeout"}  # fmt: skip
    try:
        start = rt._with_identity_keys(failed)
        in_step = rt._with_identity_keys(dict(failed, step="output_plan"))
    finally:
        rt.reset_identity_tally()
    timings = {"identity_tries": 9999, "identity_seconds": 9999}
    assert _closed(start) == [{
        "status": "failed", "reason": "custody", "detail": "identity_timeout", **timings,
        "identity_last": "http_exception", "imds": "down",
    }]  # fmt: skip
    assert _closed(in_step) == [{
        "status": "failed", "reason": "custody", "step": "output_plan",
        "detail": "identity_timeout", **timings, "imds": "down",
    }]  # fmt: skip
    rt._IDENTITY_TALLY.update(calls=1, tries=9999, seconds=9999.0, last="timeout", imds="down")
    try:
        short = rt._with_identity_keys(dict(failed, step="output_plan"))
    finally:
        rt.reset_identity_tally()
    assert _closed(short) == [{  # a shorter token fits once ``imds`` is dropped
        "status": "failed", "reason": "custody", "step": "output_plan",
        "detail": "identity_timeout", **timings, "identity_last": "timeout",
    }]  # fmt: skip


def test_imds_is_dropped_before_identity_last_at_the_line_limit():
    rt._IDENTITY_TALLY.update(calls=1, tries=12, seconds=30.0, last="conn_refused", imds="down")
    try:
        keys = rt.identity_status_keys()
        base = {"schema": rt.STATUS_SCHEMA, "status": "failed", "reason": "entry"}
        # The longest pad with every key still fitting, then one character more.
        room = rt.STATUS_LINE_MAX_CHARS - len(rt.encode({**base, "outputs": [""], **keys}))
        for extra, dropped in ((0, ()), (1, ("imds",))):
            line = dict(base, outputs=["o" * (room + extra)])
            cut = rt._with_identity_keys(line)
            assert len(rt.encode(cut)) <= rt.STATUS_LINE_MAX_CHARS
            assert cut == {**line, **{k: v for k, v in keys.items() if k not in dropped}}
    finally:
        rt.reset_identity_tally()


def test_keys_that_would_overlong_a_line_are_dropped_not_cut():
    rt._IDENTITY_TALLY.update(calls=1, tries=12, seconds=30.0, last="conn_refused")
    try:
        base = {"schema": rt.STATUS_SCHEMA, "status": "failed", "reason": "entry",
                "exit_code": 1, "partial": True, "outputs": ["o" * 36]}  # fmt: skip
        assert len(rt.encode(base)) < rt.STATUS_LINE_MAX_CHARS
        line = rt._with_identity_keys(base)
        assert len(rt.encode(line)) <= rt.STATUS_LINE_MAX_CHARS
        assert line == dict(base, identity_tries=12, identity_seconds=30)  # nothing else fits
        fuller = dict(base, outputs=["o" * 70])
        assert rt._with_identity_keys(fuller) == fuller  # no room at all: the line as before
        # A line control cuts anyway keeps every key for the full container log.
        long = dict(base, outputs=["o" * 200])
        assert rt._with_identity_keys(long) == dict(
            long, identity_tries=12, identity_seconds=30, identity_last="conn_refused"
        )
    finally:
        rt.reset_identity_tally()


# -- refresh before expiry (fake monotonic and wall clocks) ----------------------------------


def _holding(monkeypatch, *, life=300, until=100_000.0):
    """A custody holding a fresh ``life``-second token; the fake wall clock moves with the fake
    monotonic one, and ``clock.queue`` takes the IMDS token replies."""
    custody, clock, tries = _identity(monkeypatch, [], until=until)
    start, wall0 = clock.now, 1_800_000_000.0
    clock.wall = lambda: wall0 + (clock.now - start)
    monkeypatch.setattr(rt, "IDENTITY_WALL", clock.wall)
    custody.token = "first.token.x"
    custody.token_expires = int(clock.wall()) + life
    custody.token_fetched = clock.now
    return custody, clock, tries


def fresh(clock, life=300, name="aaa"):
    """A reply whose JWT expires ``life`` seconds after the fake wall clock at the try."""

    def make():
        claims = {"exp": int(clock.wall()) + life}
        encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        return Reply(200, {"jwt": f"{name}.{encoded}.ccc"})

    return make


def test_a_young_token_is_not_refreshed(monkeypatch):
    custody, clock, tries = _holding(monkeypatch)
    clock.now += rt.TOKEN_REFRESH_AGE_SECONDS - 1
    custody._refresh()
    assert tries == [] and custody.token == "first.token.x"


def test_a_token_150_seconds_old_is_refreshed_before_it_expires(monkeypatch):
    custody, clock, tries = _holding(monkeypatch)
    old_expiry = custody.token_expires
    clock.now += rt.TOKEN_REFRESH_AGE_SECONDS
    clock.queue.append(fresh(clock))
    custody._refresh()
    assert len(tries) == 1 and custody.token.startswith("aaa.")
    assert custody.token_expires > old_expiry and custody.token_fetched == clock.now
    assert rt.TOKEN_REFRESH_AGE_SECONDS == 150 and rt.TOKEN_REFRESH_BEFORE_EXPIRY_SECONDS == 90


def test_a_token_near_expiry_is_refreshed_even_when_young(monkeypatch):
    custody, clock, tries = _holding(monkeypatch, life=80)
    clock.queue.append(fresh(clock))
    custody._refresh()
    assert len(tries) == 1 and custody.token.startswith("aaa.")


def test_a_failed_refresh_keeps_the_valid_token_and_waits_before_asking_again(monkeypatch):
    custody, clock, tries = _holding(monkeypatch)
    clock.now += rt.TOKEN_REFRESH_AGE_SECONDS
    begun = clock.now
    custody._refresh()  # the one short try times out (an empty queue)
    assert custody.token == "first.token.x" and len(tries) == 1
    assert clock.now - begun <= rt.IDENTITY_SHORT_TRY_SECONDS == 3
    assert clock.wall() < custody.token_expires  # never held past the token it had
    spent = len(tries)
    clock.now += rt.IDENTITY_REFRESH_PAUSE_SECONDS - 1
    custody._refresh()
    assert len(tries) == spent  # no hot loop
    clock.now += 1
    clock.queue.append(fresh(clock))
    custody._refresh()
    assert len(tries) == spent + 1 and custody.token.startswith("aaa.")


def test_a_refresh_budget_ends_before_the_current_token_does(monkeypatch):
    custody, clock, tries = _holding(monkeypatch, life=20)
    expiry = custody.token_expires
    custody._refresh()
    assert custody.token == "first.token.x"
    assert clock.wall() <= expiry - rt.TOKEN_EXPIRY_MARGIN_SECONDS


def test_a_cached_jwt_with_the_same_expiry_is_kept_without_a_hot_loop(monkeypatch):
    custody, clock, tries = _holding(monkeypatch)
    clock.now += rt.TOKEN_REFRESH_AGE_SECONDS
    same = Reply(200, {"jwt": _token(payload={"exp": custody.token_expires})})
    clock.queue.extend([same, same, same])
    custody._refresh()
    custody._refresh()
    custody._refresh()
    assert len(tries) == 1 and custody.token == "first.token.x"


def test_a_proactive_refresh_is_one_short_try_without_a_status_check(monkeypatch):
    """IMDS down while the token is still valid: the call loses at most one short try, not a
    retry loop (and not the status check), and the next proactive try waits for the pause."""
    custody, clock, tries = _holding(monkeypatch)
    clock.now += rt.TOKEN_REFRESH_AGE_SECONDS
    clock.queue.extend([ConnectionRefusedError()] * 10)
    begun = clock.now
    custody._refresh()
    assert len(tries) == 1 and tries[0] <= rt.IDENTITY_SHORT_TRY_SECONDS
    assert clock.checks == [] and clock.sleeps == [] and clock.now - begun <= 3
    assert custody.token == "first.token.x" and custody.refresh_after is not None
    assert rt.identity_status_keys()["identity_last"] == "conn_refused"
    for _ in range(5):  # every call within the pause: nothing more
        custody._refresh()
    assert len(tries) == 1


def test_a_proactive_try_that_runs_the_token_into_its_margin_takes_the_full_fetch(monkeypatch):
    """N2: the expiry is checked again after a failed short try; a call never goes out with a
    token that may expire on the way."""
    custody, clock, tries = _holding(monkeypatch, life=rt.TOKEN_EXPIRY_MARGIN_SECONDS + 2)
    clock.queue.extend([TimeoutError(), fresh(clock)])
    custody._refresh()
    assert tries == [2, rt.IDENTITY_TRY_SECONDS]  # the short try (cut to the margin), then full
    assert clock.checks == [rt.IDENTITY_STATUS_SECONDS]  # only the full fetch checks status
    assert custody.token.startswith("aaa.") and custody.token_expires > clock.wall() + 200


def test_a_failed_full_fetch_after_the_short_try_raises_rather_than_send_an_expired_token(
    monkeypatch,
):
    custody, clock, tries = _holding(
        monkeypatch, life=rt.TOKEN_EXPIRY_MARGIN_SECONDS + 2, until=60.0
    )
    with pytest.raises(rt.Failure) as caught:
        custody._refresh()  # every try times out
    assert caught.value.code == "custody" and len(tries) > 1


def test_quick_identity_never_takes_the_full_fetch_for_an_expired_token(monkeypatch):
    """S3: the checkpoint path (inside the entry supervisor's wait loop) makes one short try
    with an expired token and otherwise fails the call at once."""
    custody, clock, tries = _holding(monkeypatch, life=3)
    begun = clock.now
    with custody.quick_identity(), pytest.raises(rt.Failure) as caught:
        custody._refresh()
    assert caught.value.code == "custody"
    assert len(tries) == 1 and clock.checks == [] and clock.now - begun <= 3
    assert custody._quick is False  # only inside the block
    clock.queue.append(fresh(clock))
    with custody.quick_identity():
        custody._refresh()  # a short try that works is used
    assert len(tries) == 2 and custody.token.startswith("aaa.")


def test_quick_identity_with_a_valid_token_keeps_it_after_a_failed_try(monkeypatch):
    custody, clock, tries = _holding(monkeypatch)
    clock.now += rt.TOKEN_REFRESH_AGE_SECONDS
    with custody.quick_identity():
        custody._refresh()  # the short try times out; the token is still valid
    assert custody.token == "first.token.x" and len(tries) == 1


def test_quick_identity_makes_one_short_try_even_into_the_margin(monkeypatch):
    custody, clock, tries = _holding(monkeypatch, life=rt.TOKEN_EXPIRY_MARGIN_SECONDS + 2)
    with custody.quick_identity(), pytest.raises(rt.Failure):
        custody._refresh()
    assert len(tries) == 1 and clock.checks == []  # never a second try, never the full fetch


def _slow_imds(monkeypatch, step):
    """IMDS connections where every socket step (request, response, read) takes ``step`` real
    seconds: each within a per-operation timeout, together longer."""
    import threading

    release = threading.Event()

    class Conn:
        def __init__(self, host, port, timeout=None):
            self.timeout = timeout

        def request(self, method, path, body=None, headers=None):
            release.wait(step)

        def getresponse(self):
            release.wait(step)
            return self

        status = 200

        def read(self, n=-1):
            release.wait(step)
            return json.dumps({"jwt": _token()}).encode()

        def close(self):
            pass

    monkeypatch.setattr(rt.http.client, "HTTPConnection", Conn)
    return release


def test_the_status_check_has_an_overall_limit(monkeypatch):
    """N3: three slow steps of 0.15 s each fit a 0.2 s per-operation timeout but not 0.2 s in
    all: the check answers ``down`` at the overall limit."""
    custody, clock, tries = _identity(monkeypatch, [])
    release = _slow_imds(monkeypatch, 0.15)
    started = time.monotonic()
    try:
        assert custody._imds_status(0.2) == "down"
        assert time.monotonic() - started < 0.4
    finally:
        release.set()


def test_the_short_try_has_an_overall_limit(monkeypatch):
    custody, clock, tries = _identity(monkeypatch, [])
    release = _slow_imds(monkeypatch, 0.15)
    started = time.monotonic()
    try:
        with pytest.raises(rt.Failure) as caught:
            custody._short_identity(0.2)
        assert time.monotonic() - started < 0.4
    finally:
        release.set()
    assert caught.value.detail == "identity_timeout"
    assert rt.identity_status_keys()["identity_last"] == "timeout"


def test_an_expired_token_takes_the_full_fetch_and_fails_like_the_first(monkeypatch):
    custody, clock, tries = _holding(monkeypatch, life=3)
    with pytest.raises(rt.Failure) as caught:
        custody._refresh()
    assert caught.value.code == "custody" and caught.value.detail == "identity_timeout"


def test_a_run_outlasting_several_token_lifetimes_always_holds_a_valid_token(monkeypatch):
    """Thirty minutes of custody calls every 10 s; IMDS sometimes fails a try. The token used
    is never expired, refreshes come about every 150 s, and no call waits on a refresh."""
    custody, clock, tries = _holding(monkeypatch)
    for n in range(200):
        clock.queue.append(TimeoutError() if n % 3 == 0 else fresh(clock))
    for _ in range(180):
        before = clock.now
        custody._refresh()
        assert clock.wall() < custody.token_expires - rt.TOKEN_EXPIRY_MARGIN_SECONDS
        assert clock.now - before <= rt.IDENTITY_SHORT_TRY_SECONDS
        clock.now += 10
    keys = rt.identity_status_keys()
    assert 10 <= keys["identity_tries"] <= 40
    assert keys["identity_last"] == "timeout"


def test_every_custody_call_refreshes_first(monkeypatch):
    custody = rt.HTTPSCustody.__new__(rt.HTTPSCustody)
    custody.binding = {"operation": OP, "epoch": "7"}
    seen = []
    custody._refresh = lambda: seen.append("refresh")
    custody.post = lambda path, body, **kw: seen.append(path) or {}
    for call in (
        lambda: custody.output_plan(),
        lambda: custody.retain('{"a":1}', "0" * 64),
        lambda: custody.input_request({"part": "manifest"}),
        lambda: custody.put_chunk("o", 1, "0" * 64, 0, b"x"),
        lambda: custody.report_failed("entry", 1),
    ):
        seen.clear()
        try:
            call()
        except rt.Failure:
            pass
        assert seen[0] == "refresh"
