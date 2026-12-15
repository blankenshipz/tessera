"""ADR 0328: the guardian records late and cut-off answers to a frame's output calls on its own
clock; control accepts that record as evidence for a reported ``workload_failed:custody`` only;
and a later unrelated refusal no longer erases read-failure evidence."""

from __future__ import annotations

import json
import socket
import time

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_guardian_transient_read_tolerance import OUTAGE, long_case  # noqa: F401
from test_salad_reported_custody_failure import (
    PERMANENT,
    REPORTED,
    RETRYABLE,
    _status,
    outcome,
    status_line,
)

from tessera_control.campaign_salad_commands import _stored_final
from tessera_control.campaign_salad_executor import project_guardian_final
from tessera_control.campaign_store import _GuardianFinal
from tessera_control.salad_safety_service import (
    FAILED_PATH,
    OUTPUT_CHUNK_PATH,
    OUTPUT_PLAN_PATH,
    WORKLOAD_CLIENT_TIMEOUT_SECONDS,
    SafetyHandler,
    SafetyHTTPServer,
)

STALL = dict(late=1, cut_off=1, content_refused=0, lead_seconds=20)
CUSTODY = dict(REPORTED, stop_cause="workload_failed:custody", output_stall=STALL)


def custody_outcome(final):
    from test_salad_reported_custody_failure import RECEIPT as base

    return outcome(final, dict(base, guardian_stop_cause="workload_failed:custody"))[:2]


# -- control: the output_stall branch -----------------------------------------------------------


def test_a_late_cut_off_output_answer_explains_a_reported_custody_failure():
    result = outcome(CUSTODY)
    assert result[:2] == RETRYABLE
    assert "output_stall (1 output call(s) answered late, 1 of the replies cut off" in result[2]
    # A late answer whose reply was written (the client had gone without a reset) counts too.
    late_only = dict(CUSTODY, output_stall=dict(STALL, cut_off=0))
    assert custody_outcome(late_only) == RETRYABLE


@pytest.mark.parametrize(
    "stall",
    [
        dict(STALL, content_refused=1),  # a content refusal anywhere in the frame vetoes
        dict(STALL, lead_seconds=361),  # older than the window before the first stop
        {k: v for k, v in STALL.items() if k != "lead_seconds"},  # no stop followed the event
        dict(STALL, late=0, cut_off=0),
        dict(STALL, late=True),
        {k: v for k, v in STALL.items() if k != "content_refused"},
        None,  # an older guardian: no record, no evidence
        "late",
    ],
)
def test_an_unusable_output_record_keeps_it_permanent(stall):
    assert custody_outcome(dict(CUSTODY, output_stall=stall)) == PERMANENT


@pytest.mark.parametrize("reason", ["input", "input_fetch"])
def test_an_output_stall_never_explains_an_input_report(reason):
    final = dict(CUSTODY, stop_cause=f"workload_failed:{reason}")
    assert outcome(final)[:2] == PERMANENT


@pytest.mark.parametrize("reason", ["entry", "entry_timeout", "output", "manifest", "install"])
def test_an_output_stall_never_explains_a_stage_failure(reason):
    assert outcome(dict(CUSTODY, stop_cause=f"workload_failed:{reason}"))[:2] == PERMANENT


@pytest.mark.parametrize(
    "change",
    [
        dict(workload_exit_code=1),
        dict(output_retained=True),
        dict(retained_before_move=True),
        dict(container_log=status_line("entry")),
        dict(container_log=status_line("entry_timeout")),
    ],
)
def test_an_exit_code_an_output_or_an_entry_line_vetoes_the_output_stall(change):
    assert outcome(dict(CUSTODY, **change))[1] != RETRYABLE[1]


def test_a_kept_output_on_the_receipt_vetoes_the_output_stall():
    from test_salad_reported_custody_failure import RECEIPT as base

    assert outcome(CUSTODY, dict(base, output_sha256="e" * 64))[1] != RETRYABLE[1]


# -- control: read-failure evidence survives a later unrelated refusal --------------------------

READ = dict(REPORTED, stop_cause="workload_failed:custody", workload_read_failures=2)


def test_a_recent_read_failure_counts_whatever_refusal_came_later():
    result = outcome(dict(READ, read_failure_lead_seconds=40))
    assert result[:2] == RETRYABLE and "the last 40 s before its stop" in result[2]
    assert outcome(dict(READ, read_failure_lead_seconds=360))[:2] == RETRYABLE


@pytest.mark.parametrize("lead", [None, 361, -1, True, "40"])
def test_an_old_or_missing_read_failure_time_keeps_it_permanent(lead):
    assert outcome(dict(READ, read_failure_lead_seconds=lead))[:2] == PERMANENT


def test_a_read_failure_lead_without_a_counted_failure_is_no_evidence():
    final = dict(REPORTED, stop_cause="workload_failed:custody", read_failure_lead_seconds=5)
    assert outcome(final)[:2] == PERMANENT


# -- the projection and the stored final --------------------------------------------------------


def test_the_projection_keeps_the_output_record_and_the_read_lead():
    projected = project_guardian_final(
        _status(
            output_late=2,
            output_cut_off=1,
            output_content_refused=0,
            output_trouble_lead_seconds=12,
            workload_read_failures=1,
            read_failure_lead_seconds=30,
        )
    )
    assert projected["output_stall"] == dict(late=2, cut_off=1, content_refused=0, lead_seconds=12)
    assert projected["read_failure_lead_seconds"] == 30
    stored = _stored_final(_GuardianFinal.model_validate(projected))
    assert '"output_stall":{"content_refused":0,"cut_off":1,"late":2,"lead_seconds":12}' in stored


def test_a_content_refusal_alone_is_projected_and_explains_nothing():
    projected = project_guardian_final(
        _status(output_late=0, output_cut_off=0, output_content_refused=3)
    )
    assert projected["output_stall"] == dict(late=0, cut_off=0, content_refused=3)
    stored = _stored_final(_GuardianFinal.model_validate(projected))
    assert '"output_stall":{"content_refused":3,"cut_off":0,"late":0}' in stored
    assert custody_outcome(dict(CUSTODY, output_stall=projected["output_stall"])) == PERMANENT


@pytest.mark.parametrize(
    ("extra", "late", "cut_off"),
    [
        (dict(output_late="1", output_cut_off=1, output_content_refused=2), 0, 1),
        (dict(output_cut_off=-1, output_content_refused=2, output_trouble_lead_seconds=4), 0, 0),
        (dict(output_late=True, output_cut_off=None, output_content_refused=2), 0, 0),
    ],
)
def test_a_malformed_late_or_cut_off_count_keeps_the_content_veto(extra, late, cut_off):
    projected = project_guardian_final(_status(**extra))
    assert projected["output_stall"] == dict(late=late, cut_off=cut_off, content_refused=2)
    stored = _stored_final(_GuardianFinal.model_validate(projected))
    assert '"content_refused":2' in stored
    assert custody_outcome(dict(CUSTODY, output_stall=projected["output_stall"])) == PERMANENT


@pytest.mark.parametrize(
    "extra",
    [
        {},  # an older guardian
        dict(output_late=1, output_content_refused="2"),  # no well-formed content count
        dict(output_late=0, output_cut_off=0, output_content_refused=0),
        dict(output_late=1, output_cut_off=0),  # a count is missing: not the closed record
        dict(output_late="1", output_cut_off=0, output_content_refused=0),
        dict(read_failure_lead_seconds=30),  # no counted read failure
    ],
)
def test_the_projection_and_the_stored_final_omit_unclosed_or_empty_records(extra):
    projected = project_guardian_final(_status(**extra))
    assert "output_stall" not in projected and "read_failure_lead_seconds" not in projected
    stored = _stored_final(_GuardianFinal.model_validate(projected))
    assert "output_stall" not in stored and "read_failure_lead_seconds" not in stored


def test_a_stored_final_refuses_an_unclosed_output_record():
    base = project_guardian_final(_status())
    with pytest.raises(ValueError):
        _GuardianFinal.model_validate(dict(base, output_stall=dict(STALL, path="/x")))
    with pytest.raises(ValueError):
        _GuardianFinal.model_validate(dict(base, output_stall=dict(STALL, late=-1)))


# -- the guardian's own record ------------------------------------------------------------------


def _guardian(s, b):
    return s.admin(dict(operation="status", reservation=b["reservation"]))


def _begun(case):
    s, b, request, token, clock, provider = case
    assert s.workload("/v1/workload/begin-once", dict(binding=request), token)["granted"]
    # The fixture's proposal declares no chunked outputs; the plan itself is not under test, so
    # every authenticated, bound output call is answered.
    s._chunked_output = lambda *args, **kwargs: {"schema": "tessera.output-plan.v1"}
    return s, b, request, token, clock, provider


def _slow_reads(s, clock, seconds):
    """Every fresh provider read of the service takes ``seconds`` on its own clock."""
    read = s._provider

    def slow(row):
        clock[0] += seconds
        return read(row)

    s._provider = slow
    return lambda: setattr(s, "_provider", read)


def _output_call(s, request, token):
    """One output-plan call as the HTTPS handler makes it; True when it was answered."""
    try:
        s.workload(OUTPUT_PLAN_PATH, dict(binding=request), token)
    except ValueError:
        return False
    return True


def _report(s, request, token):
    s.loop()  # a call is refused unless the loop passed within 2 s of its acceptance
    s.workload(FAILED_PATH, dict(binding=request, reason="custody", exit_code=None), token)


def test_a_slow_answer_whose_reply_is_cut_off_is_recorded_and_retryable(long_case):  # noqa: F811
    s, b, request, token, clock, provider = _begun(long_case)
    restore = _slow_reads(s, clock, WORKLOAD_CLIENT_TIMEOUT_SECONDS + 2)
    answered = _output_call(s, request, token)
    restore()
    assert answered
    s.workload_reply_done(False, path=OUTPUT_PLAN_PATH)
    status = _guardian(s, b)
    assert status["output_late"] == 1 and status["output_cut_off"] == 1
    assert status["workload_late"] == 0  # ADR 0293's record is not widened
    assert status["output_trouble_lead_seconds"] is None  # no stop yet
    clock[0] += 3
    _report(s, request, token)
    status = _guardian(s, b)
    assert status["output_trouble_lead_seconds"] == 3
    projected = project_guardian_final(status)
    assert projected["output_stall"]["late"] == 1
    assert projected["output_stall"]["lead_seconds"] == 3
    assert projected["stop_cause"] == "workload_failed:custody"
    _GuardianFinal.model_validate(projected)
    final = dict(
        REPORTED, stop_cause=projected["stop_cause"], output_stall=projected["output_stall"]
    )
    assert custody_outcome(final) == RETRYABLE


def test_a_fast_answer_the_client_hung_up_on_is_not_recorded(long_case):  # noqa: F811
    s, b, request, token, clock, provider = _begun(long_case)
    assert _output_call(s, request, token)
    s.workload_reply_done(False, path=OUTPUT_PLAN_PATH)
    status = _guardian(s, b)
    assert status["output_late"] == 0 and status["output_cut_off"] == 0
    assert status["workload_connections"]["cut_off"] == 1  # the general count still sees it
    assert "output_stall" not in project_guardian_final(status)


def test_a_flood_of_output_calls_creates_no_late_record(long_case):  # noqa: F811
    s, b, request, token, clock, provider = _begun(long_case)
    for _ in range(12):
        # Each call is fast on the guardian's clock, however long the flood lasts in total.
        assert _output_call(s, request, token)
        s.workload_reply_done(False, path=OUTPUT_PLAN_PATH)
        clock[0] += 0.5
        s.loop()
        s.note_https_request_served()
    # An unauthenticated slow call (the token is refused by the charge) counts nowhere either.
    restore = _slow_reads(s, clock, WORKLOAD_CLIENT_TIMEOUT_SECONDS + 2)
    with pytest.raises(ValueError):
        s.workload(OUTPUT_CHUNK_PATH, dict(binding=request), "not-a-token")
    restore()
    status = _guardian(s, b)
    assert status["output_late"] == 0 and status["output_cut_off"] == 0
    assert status["workload_late"] == 0


def test_a_slow_begin_once_is_not_an_output_record(long_case):  # noqa: F811
    s, b, request, token, clock, provider = long_case
    restore = _slow_reads(s, clock, WORKLOAD_CLIENT_TIMEOUT_SECONDS + 2)
    s.workload("/v1/workload/begin-once", dict(binding=request), token)
    restore()
    assert _guardian(s, b)["output_late"] == 0


def test_an_output_event_after_the_stop_does_not_move_the_time(long_case):  # noqa: F811
    s, b, request, token, clock, provider = _begun(long_case)
    restore = _slow_reads(s, clock, WORKLOAD_CLIENT_TIMEOUT_SECONDS + 2)
    _output_call(s, request, token)
    restore()
    clock[0] += 3
    _report(s, request, token)
    assert _guardian(s, b)["output_trouble_lead_seconds"] == 3
    s._note_output_trouble(b["reservation"], "output_late")
    status = _guardian(s, b)
    assert status["output_late"] == 2 and status["output_trouble_lead_seconds"] == 3


def test_a_content_refusal_of_an_output_call_is_counted(long_case, monkeypatch):  # noqa: F811
    s, b, request, token, clock, provider = _begun(long_case)

    def refuse(*args, **kwargs):
        raise ValueError("chunk_integrity_mismatch")

    monkeypatch.setattr(s, "_chunked_output", refuse)
    with pytest.raises(ValueError):
        s.workload(OUTPUT_CHUNK_PATH, dict(binding=request), token)
    status = _guardian(s, b)
    assert status["output_content_refused"] == 1
    # With a late answer too, the projected record carries the veto.
    s._note_output_trouble(b["reservation"], "output_late")
    clock[0] += 1
    monkeypatch.undo()
    _report(s, request, token)
    stall = project_guardian_final(_guardian(s, b))["output_stall"]
    assert stall["content_refused"] == 1 and stall["late"] == 1
    assert custody_outcome(dict(CUSTODY, output_stall=stall)) == PERMANENT


def test_only_a_content_refusal_reaches_the_final(long_case, monkeypatch):  # noqa: F811
    # Three refusals in under a second, no late or cut-off answer: the veto must still be seen.
    s, b, request, token, clock, provider = _begun(long_case)

    def refuse(*args, **kwargs):
        raise ValueError("chunk_integrity_mismatch")

    monkeypatch.setattr(s, "_chunked_output", refuse)
    for _ in range(3):
        with pytest.raises(ValueError):
            s.workload(OUTPUT_CHUNK_PATH, dict(binding=request), token)
    monkeypatch.undo()
    clock[0] += 1
    _report(s, request, token)
    status = _guardian(s, b)
    assert status["output_late"] == 0 and status["output_cut_off"] == 0
    assert status["output_content_refused"] == 3
    projected = project_guardian_final(status)
    assert projected["stop_cause"] == "workload_failed:custody"
    assert projected["output_stall"] == dict(late=0, cut_off=0, content_refused=3)
    _GuardianFinal.model_validate(projected)
    final = dict(
        REPORTED, stop_cause=projected["stop_cause"], output_stall=projected["output_stall"]
    )
    assert custody_outcome(final) == PERMANENT


def test_a_read_failure_after_the_stop_does_not_move_its_time(long_case):  # noqa: F811
    s, b, request, token, clock, provider = _begun(long_case)
    provider.read_failures = OUTAGE
    with pytest.raises((ValueError, TimeoutError)):
        s.workload(OUTPUT_PLAN_PATH, dict(binding=request), token)
    provider.read_failures = 0
    clock[0] += 4
    _report(s, request, token)
    assert _guardian(s, b)["read_failure_lead_seconds"] == 4
    # A chunk call still served after the report meets another failed read: counted, not timed.
    clock[0] += 5
    s._note_workload_read_failure(dict(reservation=b["reservation"]))
    status = _guardian(s, b)
    assert status["workload_read_failures"] == 2
    assert status["read_failure_lead_seconds"] == 4
    projected = project_guardian_final(status)
    assert projected["read_failure_lead_seconds"] == 4
    final = dict(REPORTED, **{k: projected[k] for k in projected if k not in REPORTED})
    final["stop_cause"] = "workload_failed:custody"
    assert custody_outcome(final) == RETRYABLE


def _over_a_socket(s, path, request, token, hang_up):
    """One output call through the real handler on a local socket pair; the client has gone
    before the reply when ``hang_up``. Returns what the client read."""
    body = json.dumps(dict(binding=request)).encode()
    head = (
        f"POST {path} HTTP/1.1\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\nAuthorization: Bearer {token}\r\n\r\n"
    ).encode()
    server = SafetyHTTPServer.__new__(SafetyHTTPServer)
    server.service = s
    server.RequestHandlerClass = SafetyHandler
    server.dispatched = False
    server.accepted_at = s.clock()
    server.accepted_monotonic = time.monotonic()
    ours, theirs = socket.socketpair()
    with ours, theirs:
        ours.settimeout(2)
        theirs.sendall(head + body)
        if hang_up:
            theirs.close()  # the runtime's client timed out and closed before the answer
        server.finish_request(ours, ("peer", 0))
        if hang_up:
            return b""
        ours.shutdown(socket.SHUT_WR)
        theirs.settimeout(2)
        return theirs.recv(65536)


@pytest.mark.parametrize("path", [OUTPUT_PLAN_PATH, OUTPUT_CHUNK_PATH])
def test_the_real_handler_reports_a_cut_off_output_reply_with_its_path(long_case, path):  # noqa: F811
    s, b, request, token, clock, provider = _begun(long_case)
    # A fast answer the client hung up on: the general count only.
    s.loop()
    assert _over_a_socket(s, path, request, token, hang_up=True) == b""
    status = _guardian(s, b)
    assert status["workload_connections"]["cut_off"] == 1
    assert status["output_late"] == 0 and status["output_cut_off"] == 0
    # A late answer the client hung up on: the handler names the path, so it is a cut-off.
    s.loop()
    restore = _slow_reads(s, clock, WORKLOAD_CLIENT_TIMEOUT_SECONDS + 2)
    assert _over_a_socket(s, path, request, token, hang_up=True) == b""
    restore()
    status = _guardian(s, b)
    assert status["workload_connections"]["cut_off"] == 2
    assert status["output_late"] == 1 and status["output_cut_off"] == 1
    # A late answer that is written counts late, never cut off.
    s.loop()
    restore = _slow_reads(s, clock, WORKLOAD_CLIENT_TIMEOUT_SECONDS + 2)
    assert _over_a_socket(s, path, request, token, hang_up=False).startswith(b"HTTP/1.0 200")
    restore()
    status = _guardian(s, b)
    assert status["output_late"] == 2 and status["output_cut_off"] == 1


@pytest.mark.parametrize(
    ("later", "kept"),
    [("workload_rejected", True), ("chunk_integrity_mismatch", False), (None, True)],
)
def test_a_read_failure_survives_a_later_unrelated_refusal_only(  # noqa: PLR0913
    long_case,  # noqa: F811
    monkeypatch,
    later,
    kept,
):
    s, b, request, token, clock, provider = _begun(long_case)
    provider.read_failures = OUTAGE
    with pytest.raises((ValueError, TimeoutError)):
        s.workload(OUTPUT_PLAN_PATH, dict(binding=request), token)
    provider.read_failures = 0
    clock[0] += 2
    if later is not None:

        def refuse(*args, **kwargs):
            raise ValueError(later)

        monkeypatch.setattr(s, "_chunked_output", refuse)
        with pytest.raises(ValueError):
            s.workload(OUTPUT_CHUNK_PATH, dict(binding=request), token)
        monkeypatch.undo()
        assert _guardian(s, b)["last_refusal_read_failure"] is False
    clock[0] += 2
    _report(s, request, token)
    status = _guardian(s, b)
    assert status["workload_read_failures"] == 1
    assert status["read_failure_lead_seconds"] == (4 if kept else None)
    projected = project_guardian_final(status)
    assert ("read_failure_lead_seconds" in projected) is kept
    final = dict(REPORTED, **{k: projected[k] for k in projected if k not in REPORTED})
    final["stop_cause"] = "workload_failed:custody"
    assert custody_outcome(final) == (RETRYABLE if kept else PERMANENT)
