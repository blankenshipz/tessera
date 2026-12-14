"""ADR 0315 (B4): the guardian's per-frame workload connection counters on the recorded final."""

from __future__ import annotations

import email.message
import io
import socket
import time

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_guardian_transient_read_tolerance import long_case  # noqa: F401

from tessera_control import salad_safety_service
from tessera_control.campaign_salad_commands import _stored_final
from tessera_control.campaign_salad_executor import project_guardian_final
from tessera_control.campaign_store import _GuardianFinal
from tessera_control.salad_safety_service import (
    INPUT_PATH,
    OUTPUT_PLAN_PATH,
    SafetyHandler,
    SafetyHTTPServer,
)


def _guardian_status(s, b):
    return s.admin(dict(operation="status", reservation=b["reservation"]))


def test_bound_served_and_cut_off_calls_are_counted_per_frame(long_case):  # noqa: F811
    s, b, request, token, clock, provider = long_case
    assert _guardian_status(s, b)["workload_connections"] == dict(
        bound=0, served=0, cut_off=0, input_cut_off=0
    )
    s.db.execute(
        "UPDATE reservations SET seen_running_at=? WHERE reservation=?",
        (clock[0] - 42, b["reservation"]),
    )
    assert s.workload("/v1/workload/begin-once", dict(binding=request), token)["granted"]
    s.workload_reply_done(True)
    # A second begin is refused after it was bound: bound, then its reply cut off.
    with pytest.raises(ValueError):
        s.workload("/v1/workload/begin-once", dict(binding=request), token)
    s.note_connection("header_alarm_drops")
    s.workload_reply_done(False)
    # A reply after no bound call (a refusal before binding) counts nowhere.
    with pytest.raises(ValueError):
        s.workload("/v1/workload/begin-once", dict(binding=request), "not-a-token")
    s.workload_reply_done(True)
    # An input call bound and cut off counts as a cut-off and as an input cut-off.
    row = s.db.execute("SELECT * FROM reservations WHERE reservation=?", (b["reservation"],))
    s._note_workload_bound(dict(row.fetchone()))
    s.workload_reply_done(False, path=INPUT_PATH)
    expected = dict(
        bound=3,
        served=1,
        cut_off=2,
        input_cut_off=1,
        header_drops_since_bind=1,
        first_bound_after_running_seconds=42,
    )
    columns = (
        "SELECT workload_conn_bound,workload_conn_served,workload_conn_cut_off,"
        "workload_conn_input_cut_off,first_bound_at IS NOT NULL "
        "FROM reservations WHERE reservation=?"
    )
    # Held in memory, not one commit per call; status already counts them.
    assert tuple(s.db.execute(columns, (b["reservation"],)).fetchone()) == (0, 0, 0, 0, 0)
    assert _guardian_status(s, b)["workload_connections"] == expected
    # The pass's flush writes them once; status reads the same counts afterwards.
    s.flush_workload_connections()
    assert s._conn_pending == {}
    assert tuple(s.db.execute(columns, (b["reservation"],)).fetchone()) == (3, 1, 2, 1, 1)
    assert _guardian_status(s, b)["workload_connections"] == expected
    s.note_connection("unknown_kind")
    assert s.https_connections == dict(
        accepted=0, handshake_failed=0, header_alarm_drops=1, identity_precheck_refused=0
    )


def _handler(service, fail_reply=False, path=OUTPUT_PLAN_PATH):
    body = b'{"binding":{}}'
    handler = SafetyHandler.__new__(SafetyHandler)
    headers = email.message.Message()
    headers["Content-Type"] = "application/json"
    headers["Content-Length"] = str(len(body))
    headers["Authorization"] = "Bearer t"
    handler.headers, handler.path, handler.rfile = headers, path, io.BytesIO(body)

    class Conn:
        def settimeout(self, value):
            pass

    handler.connection = Conn()
    handler.server = type("Server", (), {"service": service, "accepted_at": 0.0})()
    replies = []

    def reply(status, value):
        if fail_reply and status == 200:
            raise BrokenPipeError
        replies.append(status)

    handler._reply = reply
    return handler, replies


@pytest.mark.parametrize("path", [OUTPUT_PLAN_PATH, INPUT_PATH])
@pytest.mark.parametrize("fail_reply", [False, True])
def test_the_handler_reports_a_written_or_cut_off_reply(fail_reply, path):
    done = []

    class Service:
        jwt = None

        def workload(self, *args, **kwargs):
            return {"ok": True}

        def input_reply_failed(self, body, result):
            pass

        def workload_reply_done(self, sent, path=None):
            done.append((sent, path))

    handler, replies = _handler(Service(), fail_reply, path)
    handler.do_POST()
    # Only a cut-off reply to an input call is reported as one on the input path.
    assert done == [(not fail_reply, INPUT_PATH if fail_reply and path == INPUT_PATH else None)]
    assert handler.server.dispatched is True
    assert replies == ([] if fail_reply else [200])


_PARTIAL_HEADERS = b"POST " + OUTPUT_PLAN_PATH.encode() + b" HTTP/1.1\r\nContent-Type: appl"
_COMPLETE = (
    b"POST " + OUTPUT_PLAN_PATH.encode() + b" HTTP/1.1\r\nContent-Type: application/json\r\n"
    b"Content-Length: 2\r\nAuthorization: Bearer t\r\n\r\n{}"
)


@pytest.mark.parametrize(
    ("sent", "close", "drops", "reply"),
    [
        (_PARTIAL_HEADERS, False, ["header_alarm_drops"], b""),  # the alarm fires mid-headers
        (b"", True, [], b""),  # the client left without a request: no drop
        (_COMPLETE, False, [], b"HTTP/1.0 200"),  # dispatched and answered: no drop
    ],
)
def test_a_real_handler_counts_a_header_alarm_drop_before_dispatch(
    monkeypatch, sent, close, drops, reply
):
    # The stdlib handler catches the alarm's TimeoutError itself; the count must still happen.
    noted, done = [], []

    class Service:
        jwt = None

        def note_connection(self, kind):
            noted.append(kind)

        def workload(self, *args, **kwargs):
            return {"ok": True}

        def workload_reply_done(self, sent, path=None):
            done.append(sent)

    monkeypatch.setattr(salad_safety_service, "HEADER_READ_SECONDS", 0.3)
    server = SafetyHTTPServer.__new__(SafetyHTTPServer)
    server.service = Service()
    server.RequestHandlerClass = SafetyHandler
    server.dispatched = False
    server.accepted_at = 0.0
    server.accepted_monotonic = time.monotonic()
    ours, theirs = socket.socketpair()
    with ours, theirs:
        ours.settimeout(2)
        theirs.sendall(sent)
        if close:
            theirs.shutdown(socket.SHUT_WR)
        started = time.monotonic()
        server.finish_request(ours, ("peer", 0))  # returns normally, as the stdlib does
        assert time.monotonic() - started < 2
        ours.shutdown(socket.SHUT_WR)
        theirs.settimeout(2)
        answer = theirs.recv(65536)
    assert noted == drops
    assert answer.startswith(reply)
    assert done == ([True] if reply else [])


def _status(**extra):
    return dict(
        status="stopped",
        reason="workload_failed",
        orphan=False,
        allocation_uncertain=False,
        escalation_pending=False,
        budget_fenced=False,
        rate_unknown=False,
        published_hourly_rate_usd="0.5",
        estimated_exposure_cents="3.5",
        **extra,
    )


def test_the_projection_keeps_the_counters():
    counts = dict(
        bound=4,
        served=2,
        cut_off=1,
        input_cut_off=1,
        header_drops_since_bind=3,
        first_bound_after_running_seconds=7,
    )
    projected = project_guardian_final(_status(workload_connections=counts))
    assert projected["workload_connections"] == counts
    stored = _stored_final(_GuardianFinal.model_validate(projected))
    assert (
        '"workload_connections":{"bound":4,"cut_off":1,'
        '"first_bound_after_running_seconds":7,"header_drops_since_bind":3,'
        '"input_cut_off":1' in stored
    )
    without = dict(bound=1, served=1, cut_off=0)
    projected = project_guardian_final(_status(workload_connections=without))
    stored = _stored_final(_GuardianFinal.model_validate(projected))
    assert '"workload_connections":{"bound":1,"cut_off":0,"served":1}' in stored


@pytest.mark.parametrize(
    "value",
    [
        None,
        dict(bound=0, served=0, cut_off=0),
        dict(bound=1, served=1),
        dict(bound="1", served=0, cut_off=0),
        dict(bound=True, served=0, cut_off=0),
        dict(bound=1, served=0, cut_off=-1),
        dict(bound=1, served=0, cut_off=0, header_drops_since_bind="2"),
        dict(bound=2_000_000, served=0, cut_off=0),
        dict(bound=1, served=0, cut_off=0, first_bound_after_running_seconds=-1),
        dict(bound=1, served=0, cut_off=0, input_cut_off="1"),
        dict(bound=1, served=0, cut_off=0, input_cut_off=1),  # more than all the cut-offs
    ],
)
def test_the_projection_leaves_out_empty_or_unclosed_counters(value):
    projected = project_guardian_final(_status(workload_connections=value))
    assert "workload_connections" not in projected
    stored = _stored_final(_GuardianFinal.model_validate(projected))
    assert "workload_connections" not in stored


def test_header_drops_alone_are_kept():
    counts = dict(bound=0, served=0, cut_off=0, header_drops_since_bind=2)
    assert (
        project_guardian_final(_status(workload_connections=counts))["workload_connections"]
        == counts
    )


def test_a_workload_call_refused_at_the_identity_precheck_is_counted():
    noted = []

    class Jwt:
        def precheck(self, token):
            raise ValueError("workload_identity_rejected")

    class Service:
        jwt = Jwt()

        def note_connection(self, kind):
            noted.append(kind)

    handler, replies = _handler(Service())
    handler.do_POST()
    assert noted == ["identity_precheck_refused"] and replies == [401]
