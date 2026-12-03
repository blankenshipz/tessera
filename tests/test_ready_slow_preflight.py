"""ADR 0235: a slow guardian ``ready`` re-reads the preflight; the preflight is one connection.

(a) ``ready`` may take longer than the preflight's 5 s use-time bound. The server re-reads the
preflight once after it: a fresh read lets the create proceed, a stale or failed one refuses the
create before any POST as ``preflight_stale_after_ready``, recorded refused and reported unsent
with that detail. (b) The preflight's four reads share one connection (one connect) and one
total deadline, so four 1 s reads' worth of setup is paid once and the result is admitted at
create; a preflight whose session deadline passes fails as a timeout instead of hanging."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_remote_execution_routing import dispatch
from test_salad_http import MARKER, Response, gpu_class, selection
from test_salad_server import fixture, preflight, wire

from tessera_control import remote_execution_salad, salad_http
from tessera_control.remote_execution_salad import (
    PREFLIGHT_INTENT_MAX_AGE_SECONDS,
    preflight_refusal,
)
from tessera_control.salad_http import PREFLIGHT_READ_TOTAL_SECONDS, SaladHTTPTransport
from tessera_control.salad_secrets import SecretBuffer

SLOW_READY_SECONDS = 6


def _events(h, event_type):
    with sqlite3.connect(h.store.database_path) as db:
        return [
            json.loads(row[0])
            for row in db.execute(
                "SELECT payload_json FROM events WHERE event_type=? ORDER BY cursor", (event_type,)
            )
        ]


def _slow_ready(h, monkeypatch):
    """``ready`` takes 6 s without sleeping: the freshness clock jumps forward by 6 s.

    The shift applies to the age check (``preflight_refusal``) and to the stamp a new
    preflight read gets, so a re-read made after ``ready`` is fresh against the shifted clock."""
    shift = dict(seconds=0)
    real = remote_execution_salad.datetime

    class Shifted(real):
        @classmethod
        def now(cls, tz=None):
            return real.now(tz) + timedelta(seconds=shift["seconds"])

    monkeypatch.setattr(remote_execution_salad, "datetime", Shifted)
    # Only a preflight's own stamp follows the shifted clock; a create's receipt keeps real time.
    inside = dict(on=False)
    monkeypatch.setattr(
        salad_http,
        "utc_now",
        lambda: (datetime.now(UTC) + timedelta(seconds=shift["seconds"] if inside["on"] else 0))
        .isoformat()
        .replace("+00:00", "Z"),
    )
    real_read = h.server.transport.preflight

    def read(*args, **kwargs):
        inside["on"] = True
        try:
            return real_read(*args, **kwargs)
        finally:
            inside["on"] = False

    monkeypatch.setattr(h.server.transport, "preflight", read)

    def ready(state):
        shift["seconds"] += SLOW_READY_SECONDS

    monkeypatch.setattr(h.server.safety, "ready", ready)
    reported = []

    def call(body, cap=16384):
        reported.append(body)
        return dict(status="reserved")

    monkeypatch.setattr(h.server.safety, "_call", call)
    return reported


def _count(h, monkeypatch):
    sent, reads = [], []
    send, read = h.server.transport.send, h.server.transport.preflight

    def counted_send(*args, **kwargs):
        sent.append(args[0])
        return send(*args, **kwargs)

    def counted_read(*args, **kwargs):
        result = read(*args, **kwargs)
        reads.append(result)
        return result

    monkeypatch.setattr(h.server.transport, "send", counted_send)
    monkeypatch.setattr(h.server.transport, "preflight", counted_read)
    return sent, reads


def test_a_slow_ready_re_reads_the_preflight_and_the_create_is_sent(tmp_path, monkeypatch):
    h = fixture(tmp_path, monkeypatch)
    reported = _slow_ready(h, monkeypatch)
    sent, reads = _count(h, monkeypatch)
    # The dispatcher's preflight, then the re-read after ``ready``, then the create's 201.
    wire(h, *preflight(h, absent=True), *preflight(h, absent=True), (201, h.provider_group))
    state = dispatch(h, "create")
    assert sent == ["create_stopped"]
    assert len(reads) == 2 and all(r.status == "observed" for r in reads)
    assert state["receipts"][-1]["provenance"] == "provider"
    assert state["receipts"][-1]["proxy_reason"] != "admission_denied"
    assert state["provider_id"] is not None
    assert _events(h, "salad_proxy.claim_refused") == []
    assert [b["operation"] for b in reported if b["operation"] == "create_rejected"] == []


@pytest.mark.parametrize(
    "reread", ["failed", "stale"], ids=["reread_fails", "reread_still_stale"]
)
def test_a_slow_ready_whose_re_read_is_stale_or_fails_refuses_before_any_post(
    tmp_path, monkeypatch, reread
):
    h = fixture(tmp_path, monkeypatch)
    reported = _slow_ready(h, monkeypatch)
    sent, reads = _count(h, monkeypatch)
    if reread == "failed":
        responses = [*preflight(h, absent=True), (500, {})]
    else:
        # The second read returns, but is stamped 30 s old: still stale after ``ready``.
        def old_stamp():
            return (datetime.now(UTC) - timedelta(seconds=30)).isoformat().replace("+00:00", "Z")

        monkeypatch.setattr(h.server.transport, "preflight", _aged(h, old_stamp, reads))
        responses = [*preflight(h, absent=True), *preflight(h, absent=True)]
    factory = wire(h, *responses)
    state = dispatch(h, "create")
    assert sent == []
    assert not any(m == "POST" and p.endswith("/containers") for m, p, _, _ in factory.calls)
    receipt = state["receipts"][-1]
    assert receipt["proxy_reason"] == "admission_denied"
    assert receipt["proxy_detail"] == "preflight_stale_after_ready"
    assert receipt["proxy_presend"] == "preflight_stale_after_ready"
    (refused,) = _events(h, "salad_proxy.claim_refused")
    assert refused["detail"] == "preflight_stale_after_ready" and refused["action"] == "create"
    rejections = [b for b in reported if b["operation"] == "create_rejected"]
    assert len(rejections) == 1
    summary = rejections[0]["rejection"]
    assert summary["status"] == 0
    assert summary["detail"] == "preflight_stale_after_ready"  # never the bare summary


def _aged(h, stamp, reads):
    """The transport's real preflight, with its observation stamped by ``stamp()``."""
    real = type(h.server.transport).preflight.__get__(h.server.transport)
    calls = []

    def read(selection_, secret):
        calls.append(1)
        result = real(selection_, secret)
        reads.append(result)
        if len(calls) >= 2 and result.observation is not None:
            result.observation["observed_at"] = stamp()
        return result

    return read


# ---- (b) one connection, one total deadline ---------------------------------------------------


class Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Connections:
    """A connection factory whose ``connect`` costs ``connect_seconds`` of fake time and whose
    every response costs ``read_seconds`` (advanced in ``getresponse``)."""

    def __init__(self, clock, *responses, connect_seconds=1.0, read_seconds=0.0):
        self.read_seconds = read_seconds
        self.clock = clock
        self.responses = list(responses)
        self.connect_seconds = connect_seconds
        self.made = 0
        self.connects = 0
        self.requests = []
        self.closed = 0

    def __call__(self, host, *, port, timeout):
        outer = self
        outer.made += 1

        class Connection:
            sock = None

            def connect(self):
                outer.connects += 1
                outer.clock.now += outer.connect_seconds

            def request(self, method, path, *, body, headers):
                outer.requests.append((method, path))

            def getresponse(self):
                outer.clock.now += outer.read_seconds
                return Response(*outer.responses.pop(0))

            def close(self):
                outer.closed += 1

        return Connection()


def _four_reads():
    return [
        (200, {"items": []}),
        (
            200,
            {
                "container_groups_quotas": {
                    "container_replicas_quota": 2,
                    "container_replicas_used": 0,
                }
            },
        ),
        (200, {"items": [gpu_class()]}),
        (200, {"available_gpu_high": 1}),
    ]


def test_four_preflight_reads_share_one_connection_and_are_admitted(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(salad_http, "time", SimpleNamespace(monotonic=clock.monotonic,
                                                            sleep=clock.sleep))
    factory = Connections(clock, *_four_reads(), connect_seconds=1.0)
    s = selection()
    with SecretBuffer(bytearray(MARKER)) as secret:
        result = SaladHTTPTransport(s, connection_factory=factory).preflight(s, secret)
    assert result.status == "observed"
    assert len(factory.requests) == 4
    assert factory.made == 1 and factory.connects == 1 and factory.closed == 1
    assert clock.now - 1000.0 <= PREFLIGHT_READ_TOTAL_SECONDS  # the single 1 s connect
    observation = dict(
        result.observation,
        route_digest="a" * 64,
        provider_id=None,
        state=result.observation.get("state", "unknown"),
    )
    assert (
        preflight_refusal(
            observation, "create", None, max_age=PREFLIGHT_INTENT_MAX_AGE_SECONDS
        )
        is None
    )


def test_a_preflight_whose_session_deadline_passes_fails_as_a_timeout(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(salad_http, "time", SimpleNamespace(monotonic=clock.monotonic,
                                                            sleep=clock.sleep))
    # The one connect eats the whole session (PREFLIGHT_READ_TOTAL_SECONDS plus one).
    factory = Connections(
        clock, *_four_reads(), connect_seconds=PREFLIGHT_READ_TOTAL_SECONDS + 1
    )
    s = selection()
    with SecretBuffer(bytearray(MARKER)) as secret:
        result = SaladHTTPTransport(s, connection_factory=factory).preflight(s, secret)
    assert result.status == "unknown"
    assert result.reason == "provider_unavailable" and result.detail == "timeout"
    assert factory.made == 1 and factory.closed == 1
    assert len(factory.responses) >= 3  # it stopped at the first read instead of going on


def _preflight_with(monkeypatch, **costs):
    clock = Clock()
    monkeypatch.setattr(salad_http, "time", SimpleNamespace(monotonic=clock.monotonic,
                                                            sleep=clock.sleep))
    factory = Connections(clock, *_four_reads(), **costs)
    s = selection()
    with SecretBuffer(bytearray(MARKER)) as secret:
        result = SaladHTTPTransport(s, connection_factory=factory).preflight(s, secret)
    return result, factory


def _admitted(result):
    observation = dict(
        result.observation,
        route_digest="a" * 64,
        provider_id=None,
        state=result.observation.get("state", "unknown"),
    )
    return preflight_refusal(
        observation, "create", None, max_age=PREFLIGHT_INTENT_MAX_AGE_SECONDS
    )


def test_four_one_second_reads_exceed_the_shared_total_and_time_out(monkeypatch):
    # The reads share ONE total deadline (PREFLIGHT_READ_TOTAL_SECONDS, 2 s), they do not each
    # get their own: four 1 s reads cost 4 s > the total, so the preflight fails as a timeout.
    # The second read ends exactly at the deadline (remaining == 0) and is already refused.
    assert 4 * 1.0 > PREFLIGHT_READ_TOTAL_SECONDS
    result, factory = _preflight_with(monkeypatch, connect_seconds=0.0, read_seconds=1.0)
    assert result.status == "unknown"
    assert result.reason == "provider_unavailable" and result.detail == "timeout"
    assert factory.made == 1 and factory.closed == 1
    assert len(factory.requests) < 4  # it stopped instead of paying 4 x the per-read deadline


def test_four_reads_just_within_the_shared_total_are_admitted(monkeypatch):
    each = (PREFLIGHT_READ_TOTAL_SECONDS - 0.25) / 4  # 4 reads total 0.25 s under the limit
    result, factory = _preflight_with(monkeypatch, connect_seconds=0.0, read_seconds=each)
    assert result.status == "observed"
    assert len(factory.requests) == 4
    assert factory.made == 1 and factory.closed == 1
    assert _admitted(result) is None


def test_four_reads_just_past_the_shared_total_time_out(monkeypatch):
    each = (PREFLIGHT_READ_TOTAL_SECONDS + 0.25) / 4  # 4 reads total 0.25 s over the limit
    result, factory = _preflight_with(monkeypatch, connect_seconds=0.0, read_seconds=each)
    assert result.status == "unknown"
    assert result.reason == "provider_unavailable" and result.detail == "timeout"
    assert factory.made == 1 and factory.closed == 1
    assert len(factory.requests) == 4  # the last read is the one that crosses the limit
