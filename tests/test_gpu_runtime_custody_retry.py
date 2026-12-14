"""The container runtime's custody client retries a transport failure, bounded, and only safely.

A busy guardian serves one HTTPS request per pass, so a custody call can time out or a gateway
can answer 502/503/504/429. An idempotent call (the output plan read, the replayable failure
report) is tried again, at most CUSTODY_POST_ATTEMPTS times in all, inside the custody deadline;
the once-only begin-once (and the legacy single output) carry ADR 0293's keyed retry: any
transport failure is tried again with exponential backoff and jitter inside a 90 s budget, 30 s
per attempt. A definite refusal (another status, an oversize or a malformed reply) is never
tried again. Chunk and input-range callers keep their own attempt
bounds and only pause briefly after a transport failure (their ADR 0317 backoff on a busy reply
is in test_gpu_runtime_transient_backoff). Fakes only: no network.
"""

from __future__ import annotations

import json
import time

import pytest
from test_gpu_runtime_v1 import OP, deadline, rt


class Reply:
    def __init__(self, status, body, headers=None):
        self.status = status
        self.body = body
        self.headers = dict(headers or {})

    def getheader(self, name, default=None):
        return self.headers.get(name, default)

    def read(self, n=-1):
        return self.body if isinstance(self.body, bytes) else json.dumps(self.body).encode()


def _custody(monkeypatch, script, *, until=None):
    """An HTTPSCustody whose connections play ``script`` (an exception or a Reply) in order."""
    sent, sleeps = [], []
    queue = list(script)

    class Conn:
        def __init__(self, host, port, timeout=None, context=None):
            self.timeout = timeout

        def request(self, method, path, body=None, headers=None):
            sent.append(path)
            self.step = queue.pop(0)
            if isinstance(self.step, BaseException) and type(self.step) is ConnectionRefusedError:
                raise self.step

        def getresponse(self):
            if isinstance(self.step, BaseException):
                raise self.step
            return self.step

        def close(self):
            pass

    monkeypatch.setattr(rt.http.client, "HTTPSConnection", Conn)
    monkeypatch.setattr(rt, "CUSTODY_SLEEP", sleeps.append)
    custody = rt.HTTPSCustody.__new__(rt.HTTPSCustody)
    custody.binding = {"operation": OP, "epoch": "7", "destination": "custody.example.com"}
    custody.deadline = deadline() if until is None else until
    custody.context = None
    custody.token, custody.token_expires = "aaa.bbb.ccc", time.time() + 600
    custody.begin_key = "0" * 32
    monkeypatch.setattr(rt, "CUSTODY_JITTER", lambda: 1.0)
    return custody, sent, sleeps


PLAN = {"schema": "tessera.output-plan.v1", "operation": OP, "epoch": "7", "chunk_bytes": 1 << 20,
        "outputs": []}  # fmt: skip
BEGUN = {"schema": "tessera.begin-once.v1", "granted": True, "operation": OP, "epoch": "7"}
FAILED = {"schema": "tessera.workload-failed.v1", "operation": OP, "epoch": "7", "recorded": True}


@pytest.mark.parametrize(
    "transient",
    [
        TimeoutError("timed out"),
        TimeoutError(),
        ConnectionResetError(),
        ConnectionRefusedError(),
        rt.http.client.RemoteDisconnected("x"),
        Reply(503, b"busy"),
        Reply(502, b""),
        Reply(504, b""),
        Reply(429, b""),
    ],
    ids=[
        "socket_timeout",
        "timeout",
        "reset",
        "refused",
        "disconnected",
        "503",
        "502",
        "504",
        "429",
    ],  # fmt: skip
)
def test_an_idempotent_read_is_retried_after_a_transport_failure(monkeypatch, transient):
    custody, sent, sleeps = _custody(monkeypatch, [transient, Reply(200, PLAN)])
    assert custody.output_plan() == PLAN
    assert sent == ["/v1/workload/outputs"] * 2
    assert sleeps == [rt.CUSTODY_RETRY_PAUSES[0]]


def test_the_retry_is_bounded(monkeypatch):
    script = [TimeoutError("timed out")] * (rt.CUSTODY_POST_ATTEMPTS + 3)
    custody, sent, sleeps = _custody(monkeypatch, script)
    with pytest.raises(rt.Failure) as caught:
        custody.output_plan()
    assert caught.value.code == "custody" and caught.value.transient is True
    assert len(sent) == rt.CUSTODY_POST_ATTEMPTS == 3
    assert sleeps == list(rt.CUSTODY_RETRY_PAUSES)


def test_no_retry_past_the_custody_deadline(monkeypatch):
    custody, sent, sleeps = _custody(
        monkeypatch, [TimeoutError("timed out"), Reply(200, PLAN)], until=time.monotonic() + 1.5
    )
    with pytest.raises(rt.Failure):
        custody.output_plan()
    assert len(sent) == 1 and sleeps == []


@pytest.mark.parametrize(
    "definite",
    [
        Reply(400, b'{"error":"request_rejected"}'),
        Reply(401, b'{"error":"request_rejected"}'),
        Reply(403, b""),
        Reply(404, b""),
        Reply(500, b""),
        Reply(200, b"x" * 5000),  # oversize
        Reply(200, b"not json"),
        Reply(200, b"[1]"),
        rt.ssl.SSLError("pin"),
    ],
    ids=["400", "401", "403", "404", "500", "oversize", "malformed", "not_dict", "tls"],
)
def test_a_definite_refusal_is_never_retried(monkeypatch, definite):
    custody, sent, sleeps = _custody(monkeypatch, [definite, Reply(200, PLAN)])
    with pytest.raises(rt.Failure) as caught:
        custody.output_plan()
    assert caught.value.transient is False
    assert len(sent) == 1 and sleeps == []


@pytest.mark.parametrize(
    "maybe_sent",
    [TimeoutError("timed out"), ConnectionResetError(), Reply(503, b""), Reply(502, b"")],
    ids=["timeout", "reset", "503", "502"],
)
def test_begin_once_is_retried_when_the_request_may_have_reached_the_guardian(
    monkeypatch, maybe_sent
):
    # ADR 0293: the begin is keyed, so a replay the guardian already applied is granted again.
    custody, sent, sleeps = _custody(monkeypatch, [maybe_sent, Reply(200, BEGUN)])
    assert custody.begin_once() is True
    assert sent == ["/v1/workload/begin-once"] * 2 and sleeps == [1.0]


def test_keyed_retry_backs_off_exponentially_with_jitter_inside_its_budget(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(rt.time, "monotonic", lambda: clock[0])
    timeouts = []
    custody, sent, sleeps = _custody(monkeypatch, [TimeoutError()] * 50, until=clock[0] + 10_000)
    real = rt.http.client.HTTPSConnection

    def conn(host, port, timeout=None, context=None):
        timeouts.append(timeout)
        clock[0] += timeout  # each attempt waits its whole timeout
        return real(host, port, timeout=timeout, context=context)

    monkeypatch.setattr(rt.http.client, "HTTPSConnection", conn)
    monkeypatch.setattr(
        rt, "CUSTODY_SLEEP", lambda s: (sleeps.append(s), clock.__setitem__(0, clock[0] + s))
    )
    monkeypatch.setattr(rt, "CUSTODY_JITTER", lambda: 0.5)
    with pytest.raises(rt.Failure):
        custody.begin_once()
    assert timeouts[0] == rt.CUSTODY_KEYED_TIMEOUT_SECONDS == 30
    assert sum(timeouts) + sum(sleeps) <= rt.CUSTODY_KEYED_BUDGET_SECONDS == 90
    assert sleeps == [0.75, 1.5]  # base 1, 2 (x0.75 jitter); the next no longer fits
    assert len(sent) == 3


def test_begin_once_sends_its_idempotency_key(monkeypatch):
    bodies = []
    custody, sent, _ = _custody(monkeypatch, [Reply(200, BEGUN)])
    monkeypatch.setattr(custody, "_post_once", lambda p, b, c, t: (bodies.append(b), BEGUN)[1])
    assert custody.begin_once() is True
    assert bodies == [{"binding": custody.binding, "key": "0" * 32}]


@pytest.mark.parametrize("definite", [Reply(400, b"{}"), Reply(401, b""), Reply(200, b"[]")])
def test_a_refused_begin_once_is_never_retried(monkeypatch, definite):
    custody, sent, sleeps = _custody(monkeypatch, [definite, Reply(200, BEGUN)])
    with pytest.raises(rt.Failure):
        custody.begin_once()
    assert len(sent) == 1 and sleeps == []


def test_begin_once_is_retried_when_the_connection_was_refused(monkeypatch):
    custody, sent, _ = _custody(monkeypatch, [ConnectionRefusedError(), Reply(200, BEGUN)])
    assert custody.begin_once() is True
    assert sent == ["/v1/workload/begin-once"] * 2


def test_the_failure_report_is_retried_as_a_replay(monkeypatch):
    custody, sent, _ = _custody(monkeypatch, [TimeoutError("timed out"), Reply(200, FAILED)])
    assert custody.report_failed("entry", 1) is True
    assert sent == [rt.FAILED_PATH] * 2


def test_chunk_and_input_calls_keep_their_callers_bounds(monkeypatch):
    # No transport retry inside the call itself: the callers bound chunks and ranges, which the
    # guardian also counts per item.
    custody, sent, sleeps = _custody(monkeypatch, [TimeoutError("timed out"), Reply(200, {})])
    with pytest.raises(rt.Failure) as caught:
        custody.put_chunk("log.txt", 3, "a" * 64, 0, b"abc")
    assert caught.value.transient is True and len(sent) == 1 and sleeps == []
    custody, sent, sleeps = _custody(monkeypatch, [TimeoutError("timed out"), Reply(200, {})])
    with pytest.raises(rt.Failure):
        custody.input_request({"request": "manifest"})
    assert len(sent) == 1 and sleeps == []


class ChunkCustody:
    def __init__(self, failures):
        self.failures = list(failures)
        self.calls = 0
        self.deadline = time.monotonic() + 600

    def put_chunk(self, name, size, digest, seq, data):
        self.calls += 1
        if self.failures:
            raise self.failures.pop(0)
        return True, True


def _transport():
    failure = rt.Failure("custody")
    failure.transient = True
    return failure


def test_a_chunk_pauses_only_after_a_transport_failure(monkeypatch, tmp_path):
    sleeps = []
    monkeypatch.setattr(rt, "CUSTODY_SLEEP", sleeps.append)
    path = tmp_path / "out.bin"
    path.write_bytes(b"abc")
    custody = ChunkCustody([_transport(), _transport()])
    assert rt._put_file(custody, "out.bin", str(path), 3, "a" * 64, 8) == (6, True)
    assert custody.calls == 3
    assert sleeps == [rt.CUSTODY_CHUNK_RETRY_PAUSE] * 2
    # ADR 0317: a definite refusal (401, a bad reply) is never retried.
    sleeps.clear()
    custody = ChunkCustody([rt.Failure("custody")])
    with pytest.raises(rt.Failure):
        rt._put_file(custody, "out.bin", str(path), 3, "a" * 64, 8)
    assert custody.calls == 1 and sleeps == []
    # The caller's bound is unchanged: CHUNK_ATTEMPTS per chunk.
    custody = ChunkCustody([_transport()] * (rt.CHUNK_ATTEMPTS + 2))
    with pytest.raises(rt.Failure):
        rt._put_file(custody, "out.bin", str(path), 3, "a" * 64, 8)
    assert custody.calls == rt.CHUNK_ATTEMPTS


def test_the_pause_never_passes_the_deadline(monkeypatch):
    sleeps = []
    monkeypatch.setattr(rt, "CUSTODY_SLEEP", sleeps.append)
    rt._transport_pause(_transport(), time.monotonic() + 1.5)
    rt._transport_pause(rt.Failure("custody"), time.monotonic() + 600)
    assert sleeps == []
    rt._transport_pause(_transport(), time.monotonic() + 600)
    assert sleeps == [rt.CUSTODY_CHUNK_RETRY_PAUSE]


# ------------------------------------------- ADR 0317: the reasons a guardian advertises


def _advertising(value):
    return {rt.REASONS_HEADER: value}


def test_the_reasons_header_is_the_one_the_guardian_sends():
    from tessera_control import salad_workload_contract as contract

    assert rt.REASONS_HEADER == contract.WORKLOAD_REASONS_HEADER
    assert contract.WORKLOAD_REASONS_HEADER_VALUE.split(" ") == list(rt.FAILURE_REASONS)


def test_no_reason_is_known_before_a_guardian_reply_advertises_it(monkeypatch):
    custody, _, _ = _custody(monkeypatch, [Reply(200, BEGUN)])
    assert custody.failure_reasons == frozenset()
    assert custody.begin_once() is True
    assert custody.failure_reasons == frozenset()  # a v0.148.0 guardian sends no header


def test_the_advertised_reasons_are_kept_from_any_guardian_reply(monkeypatch):
    every = " ".join(rt.FAILURE_REASONS)
    custody, _, _ = _custody(
        monkeypatch,
        [Reply(200, BEGUN, _advertising(every)), Reply(200, PLAN), Reply(502, b"")],
    )
    assert custody.begin_once() is True
    assert custody.failure_reasons == frozenset(rt.FAILURE_REASONS)
    assert custody.output_plan() == PLAN  # a later reply without the header forgets nothing
    assert "input_fetch" in custody.failure_reasons
    with pytest.raises(rt.Failure):
        custody.post("/v1/workload/input", {}, retry=None)  # nor does a gateway's answer
    assert "input_fetch" in custody.failure_reasons


def test_a_refusal_advertises_too(monkeypatch):
    refused = Reply(401, b'{"error":"request_rejected"}', _advertising("input input_fetch"))
    custody, _, _ = _custody(monkeypatch, [refused])
    with pytest.raises(rt.Failure):
        custody.post("/v1/workload/input", {}, retry=None)
    assert custody.failure_reasons == frozenset({"input", "input_fetch"})


@pytest.mark.parametrize(
    "value",
    ["", "INPUT_FETCH", "input_fetch,input", "x" * 2000, "input-fetch", 7, None],
)
def test_only_known_reason_tokens_are_kept_and_a_bad_header_never_fails_the_call(
    monkeypatch, value
):
    custody, _, _ = _custody(monkeypatch, [Reply(200, PLAN, _advertising(value))])
    assert custody.output_plan() == PLAN
    assert custody.failure_reasons == frozenset()


def test_a_reply_object_without_headers_never_fails_the_call(monkeypatch):
    class Bare:
        status = 200

        def read(self, n=-1):
            return json.dumps(PLAN).encode()

    custody, _, _ = _custody(monkeypatch, [Bare()])
    assert custody.output_plan() == PLAN and custody.failure_reasons == frozenset()


def test_a_reported_pull_failure_follows_what_the_guardian_advertised(monkeypatch):
    """New guardian: ``input_fetch`` is sent. Old guardian (no header): ``input`` is the first
    and only report, so no refused attempt resets its read-failure evidence."""
    bodies = []

    def run(headers):
        custody, sent, _ = _custody(
            monkeypatch, [Reply(200, BEGUN, headers), Reply(200, FAILED, headers)]
        )
        real = custody._post_once

        def post_once(path, body, cap, timeout):
            bodies.append((path, body.get("reason")))
            return real(path, body, cap, timeout)

        custody._post_once = post_once
        assert custody.begin_once() is True
        failure = rt.Failure("input_fetch")
        rt._report(custody, failure)
        assert failure.reported is True
        return [reason for path, reason in bodies if path == rt.FAILED_PATH]

    assert run(_advertising(" ".join(rt.FAILURE_REASONS))) == ["input_fetch"]
    bodies.clear()
    assert run(None) == ["input"]
