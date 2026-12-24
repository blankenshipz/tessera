"""ADR 0315: a REPORTED custody-channel failure (``workload_failed:input`` / ``:custody``, no
exit, no output) is retryable infrastructure only on the guardian's own record of trouble on its
side; output calls refused on a failed provider read are counted; and such a refusal is answered
503 over HTTPS, never 401."""

from __future__ import annotations

import json

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_guardian_transient_read_tolerance import OUTAGE, long_case  # noqa: F401
from test_salad_interruption_retry import CUSTODY_BEGAN, FINAL

from tessera_control.campaign_infra_retry import (
    INFRA_SALAD_CUSTODY_UNAVAILABLE,
    PLACEMENT_RETRY_CLASSES,
)
from tessera_control.campaign_models import FAILURE_CLASSES, SALAD_NOT_PASSED_CLASSES
from tessera_control.campaign_provider_salad import SaladRouteProvider
from tessera_control.campaign_report import _FAILURES, _RETRY_ENDED
from tessera_control.campaign_salad_commands import _stored_final
from tessera_control.campaign_salad_executor import project_guardian_final
from tessera_control.campaign_store import _GuardianFinal
from tessera_control.salad_container_log import RUNTIME_STATUS_SCHEMA, summarize_container_log
from tessera_control.salad_safety_service import (
    FAILED_PATH,
    INPUT_PATH,
    OUTPUT_CHUNK_PATH,
    OUTPUT_PLAN_PATH,
    custody_refusal_status,
)

DIGEST = "d" * 64
# The guardian stopped the frame on the runtime's own failure report: no exit was recorded.
REPORTED = dict(FINAL, reason="workload_failed", allocation_uncertain=False)
RECEIPT = dict(
    CUSTODY_BEGAN,
    status="failed",
    reason="workload_failed",
    guardian_stop_cause="workload_failed:input",
    provider_stop_confirmed=False,
)
# Event A: the pull died at range 2 of 30, nothing refused, a reply cut off mid-write.
INPUT_STALL = dict(
    REPORTED,
    stop_cause="workload_failed:input",
    input_pull=dict(served=2, planned=30),
    workload_connections=dict(bound=4, served=3, cut_off=1, input_cut_off=1),
)
# Event B: the upload was refused on the guardian's failed provider read.
CUSTODY_REFUSED = dict(
    REPORTED,
    stop_cause="workload_failed:custody",
    workload_read_failures=6,
    last_refusal_read_failure=True,
    input_pull=dict(served=30, planned=30),
)


class _Rt:
    def __init__(self, final, receipt):
        self.final, self.receipt = final, receipt

    def _one(self, sql, args):
        return {
            "guardian_final_json": json.dumps(self.final),
            "live_receipt_json": json.dumps(self.receipt),
        }


def outcome(final, receipt=RECEIPT):
    provider = SaladRouteProvider.__new__(SaladRouteProvider)
    attempt = {"id": "a1", "salad_verdict": "failed", "salad_evidence_digest": DIGEST}
    observation = provider.observe(_Rt(final, receipt), attempt)
    return observation.outcome, observation.failure_class, observation.detail


RETRYABLE = ("failed_transient", INFRA_SALAD_CUSTODY_UNAVAILABLE)


def permanent(found):
    return found[0] == "failed_permanent" and found[1] in SALAD_NOT_PASSED_CLASSES


def status_line(reason):
    body = {"schema": RUNTIME_STATUS_SCHEMA, "status": "failed", "reason": reason}
    line = json.dumps(body, sort_keys=True, separators=(",", ":"))
    return summarize_container_log([{"text_log": line}])


# -- classification -----------------------------------------------------------------------------


def test_an_input_stall_with_an_incomplete_pull_and_a_cut_off_reply_is_retryable():
    result = outcome(INPUT_STALL)
    assert result[:2] == RETRYABLE
    assert "input_cut_off (2 of 30 input ranges served, 1 input repl(ies) cut off" in result[2]


@pytest.mark.parametrize(
    "connections",
    [
        None,
        dict(bound=4, served=4, cut_off=0),
        dict(bound=4, served=4, cut_off="1"),
        dict(bound=4, served=4, cut_off=0, input_cut_off="1"),
    ],
    ids=["none_recorded", "all_served", "unclosed", "unclosed_input"],
)
def test_a_corrupt_middle_chunk_stays_permanent(connections):
    # The runtime checks each chunk while pulling and reports a bad one as ``input`` too: the
    # pull ends part way (here at range 3 of 10) with every reply fully served, nothing refused
    # and nothing late. That fails the same way on every retry, so it is never retryable.
    final = dict(
        REPORTED, stop_cause="workload_failed:input", input_pull=dict(served=3, planned=10)
    )
    if connections is not None:
        final["workload_connections"] = connections
    assert permanent(outcome(final))


@pytest.mark.parametrize(
    "connections",
    [
        # An output (or other non-input) reply cut off early in the run, then retried fine.
        dict(bound=9, served=8, cut_off=1, input_cut_off=0),
        # An older guardian that does not count input cut-offs apart: no evidence.
        dict(bound=9, served=8, cut_off=1),
    ],
    ids=["other_path_cut_off", "older_guardian"],
)
def test_a_cut_off_on_another_path_then_a_partial_pull_stays_permanent(connections):
    # Only a cut-off reply to an input call is stall evidence for the pull; an earlier
    # unrelated cut-off does not make a later corrupt chunk retryable.
    final = dict(
        REPORTED,
        stop_cause="workload_failed:input",
        input_pull=dict(served=3, planned=10),
        workload_connections=connections,
    )
    assert permanent(outcome(final))


def test_an_input_range_cut_off_then_a_partial_pull_is_retryable():
    final = dict(
        REPORTED,
        stop_cause="workload_failed:input",
        input_pull=dict(served=3, planned=10),
        workload_connections=dict(bound=9, served=7, cut_off=2, input_cut_off=1),
    )
    result = outcome(final)
    assert result[:2] == RETRYABLE
    assert "1 input repl(ies) cut off mid-write" in result[2]


@pytest.mark.parametrize(
    "evidence",
    [
        dict(workload_read_failures=1, last_refusal_read_failure=True),
        dict(workload_late=1, workload_late_lead_seconds=40),
    ],
)
def test_a_corrupt_looking_pull_with_read_or_late_evidence_is_retryable(evidence):
    final = dict(
        REPORTED,
        stop_cause="workload_failed:input",
        input_pull=dict(served=3, planned=10),
        **evidence,
    )
    assert outcome(final)[:2] == RETRYABLE


def test_a_custody_refusal_on_a_failed_provider_read_is_retryable():
    result = outcome(CUSTODY_REFUSED, dict(RECEIPT, guardian_stop_cause="workload_failed:custody"))
    assert result[:2] == RETRYABLE and "read (6 call(s)" in result[2]


@pytest.mark.parametrize(
    "evidence",
    [
        dict(last_refusal_provider_unknown=True),
        dict(workload_late=1, workload_late_lead_seconds=40),
        dict(workload_read_failures=1, last_refusal_read_failure=True),
    ],
)
def test_each_guardian_side_record_explains_a_reported_custody_failure(evidence):
    final = dict(REPORTED, stop_cause="workload_failed:custody", **evidence)
    assert outcome(final)[:2] == RETRYABLE


@pytest.mark.parametrize(
    "cause",
    [
        "workload_failed:entry",
        "workload_failed:entry_timeout",
        "workload_failed:output",
        "workload_failed:manifest",
        "workload_failed:install",
    ],
)
def test_a_reported_stage_failure_stays_permanent_whatever_the_guardian_saw(cause):
    final = dict(CUSTODY_REFUSED, stop_cause=cause, input_pull=dict(served=2, planned=30))
    assert permanent(outcome(final))


@pytest.mark.parametrize(
    "final",
    [
        dict(REPORTED, stop_cause="workload_failed:input"),
        dict(REPORTED, stop_cause="workload_failed:custody"),
        # A complete pull, or one that never served a range (a manifest spec error), is no
        # evidence of a stalled channel.
        dict(REPORTED, stop_cause="workload_failed:input", input_pull=dict(served=30, planned=30)),
        dict(REPORTED, stop_cause="workload_failed:input", input_pull=dict(served=0, planned=30)),
        # An incomplete pull says nothing about an upload, even with a reply cut off.
        dict(
            REPORTED,
            stop_cause="workload_failed:custody",
            input_pull=dict(served=2, planned=30),
            workload_connections=dict(bound=4, served=3, cut_off=1, input_cut_off=1),
        ),
        # A cut-off reply on a complete pull, or with none served, is no stall of the pull.
        dict(INPUT_STALL, input_pull=dict(served=30, planned=30)),
        dict(INPUT_STALL, input_pull=dict(served=0, planned=30)),
        # A refusal for another reason since the failed read, or a late answer too long ago.
        dict(
            REPORTED,
            stop_cause="workload_failed:custody",
            workload_read_failures=2,
        ),
        dict(
            REPORTED,
            stop_cause="workload_failed:custody",
            workload_late=1,
            workload_late_lead_seconds=4000,
        ),
    ],
)
def test_without_guardian_side_evidence_it_stays_permanent(final):
    assert permanent(outcome(final))


@pytest.mark.parametrize(
    "change",
    [
        dict(workload_exit_code=1),
        dict(output_retained=True),
        dict(container_log=status_line("entry")),
    ],
)
def test_an_exit_code_an_output_or_an_entry_line_keeps_it_permanent(change):
    assert permanent(outcome(dict(CUSTODY_REFUSED, **change)))


def test_an_output_retained_before_a_move_keeps_its_own_class():
    assert outcome(dict(CUSTODY_REFUSED, retained_before_move=True))[1] != (
        INFRA_SALAD_CUSTODY_UNAVAILABLE
    )


def test_a_kept_output_on_the_receipt_keeps_it_permanent():
    assert permanent(outcome(CUSTODY_REFUSED, dict(RECEIPT, output_sha256="a" * 64)))


# -- ADR 0317: the runtime reports ``input_fetch`` apart from a bad input ---------------------

FETCH_RECEIPT = dict(RECEIPT, guardian_stop_cause="workload_failed:input_fetch")
# Event A again, from a rebuilt image: the pull died at range 2 of 30, no other guardian record.
FETCH_STALL = dict(
    REPORTED, stop_cause="workload_failed:input_fetch", input_pull=dict(served=2, planned=30)
)


def fetch_outcome(final):
    return outcome(final, FETCH_RECEIPT)


@pytest.mark.parametrize("served", [0, 2, 29])
def test_an_input_fetch_report_on_an_incomplete_pull_is_retryable(served):
    result = fetch_outcome(dict(FETCH_STALL, input_pull=dict(served=served, planned=30)))
    assert result[:2] == RETRYABLE
    assert "the runtime reported input_fetch and the guardian's own record shows" in result[2]
    assert f"incomplete_pull ({served} of 30 input ranges served)" in result[2]


@pytest.mark.parametrize(
    ("evidence", "kind"),
    [
        (dict(workload_read_failures=1, last_refusal_read_failure=True), "read ("),
        (dict(last_refusal_provider_unknown=True), "provider_unknown ("),
        (dict(workload_late=1, workload_late_lead_seconds=40), "late ("),
        (
            dict(
                input_pull=dict(served=3, planned=10),
                workload_connections=dict(bound=9, served=7, cut_off=1, input_cut_off=1),
            ),
            "input_cut_off (",
        ),
    ],
    ids=["read", "provider_unknown", "late", "input_cut_off"],
)
def test_an_input_fetch_report_accepts_every_existing_kind_of_evidence(evidence, kind):
    # Each on a complete pull (or with the cut-off's own partial pull), so only it can count.
    final = dict(
        REPORTED, stop_cause="workload_failed:input_fetch", input_pull=dict(served=30, planned=30)
    )
    result = fetch_outcome(dict(final, **evidence))
    assert result[:2] == RETRYABLE and kind in result[2]


@pytest.mark.parametrize(
    "pull",
    [
        dict(served=30, planned=30),  # a complete pull: something else failed, no evidence
        None,  # an older guardian or a failure before the manifest was verified
        dict(served=31, planned=30),
        dict(served=-1, planned=30),
        dict(served="2", planned=30),
        dict(served=2, planned=None),
        dict(served=True, planned=30),
        "2/30",
    ],
    ids=["complete", "absent", "over", "negative", "text", "no_plan", "bool", "unclosed"],
)
def test_an_input_fetch_report_without_an_incomplete_pull_or_evidence_stays_permanent(pull):
    final = dict(REPORTED, stop_cause="workload_failed:input_fetch")
    if pull is not None:
        final["input_pull"] = pull
    assert permanent(fetch_outcome(final))


@pytest.mark.parametrize("served", [0, 2, 29])
def test_an_input_report_on_an_incomplete_pull_alone_stays_permanent(served):
    # ``input`` (an old image, or a bad input from a new one) is unchanged: it may be a corrupt
    # chunk, so the incomplete pull alone never makes it retryable.
    final = dict(
        REPORTED, stop_cause="workload_failed:input", input_pull=dict(served=served, planned=30)
    )
    assert permanent(outcome(final))


@pytest.mark.parametrize(
    "change",
    [
        dict(workload_exit_code=1),
        dict(workload_exit_code=0),
        dict(output_retained=True),
        dict(container_log=status_line("entry")),
        dict(container_log=status_line("entry_timeout")),
    ],
)
def test_an_input_fetch_with_an_exit_code_an_output_or_an_entry_line_stays_permanent(change):
    assert permanent(fetch_outcome(dict(FETCH_STALL, **change)))


@pytest.mark.parametrize("reason", ["input", "input_fetch"])
@pytest.mark.parametrize(
    "evidence",
    [
        dict(input_pull=dict(served=2, planned=30)),
        dict(workload_read_failures=1, last_refusal_read_failure=True),
        dict(last_refusal_provider_unknown=True),
        dict(workload_late=1, workload_late_lead_seconds=40),
        dict(
            input_pull=dict(served=3, planned=10),
            workload_connections=dict(bound=9, served=7, cut_off=1, input_cut_off=1),
        ),
    ],
    ids=["incomplete_pull", "read", "provider_unknown", "late", "input_cut_off"],
)
@pytest.mark.parametrize("flag", [True, False, 1, "yes"])
def test_a_guardian_verification_failure_is_never_retryable(reason, evidence, flag):
    # ADR 0317 (S1): the guardian refused bytes that failed its own verification. A bad input
    # fails the same way on every attempt, whatever else its record shows. Only True is ever
    # stored; any other present value is refused too (it can only remove a retry).
    final = dict(
        REPORTED, stop_cause=f"workload_failed:{reason}", input_verification_failed=flag, **evidence
    )
    assert permanent(fetch_outcome(final))


def test_a_custody_report_is_not_judged_by_the_input_verification_record():
    # An upload refused on the guardian's failed provider read keeps ADR 0315's rule.
    assert outcome(dict(CUSTODY_REFUSED, input_verification_failed=True))[:2] == RETRYABLE


def test_an_input_fetch_with_output_on_the_receipt_stays_permanent():
    assert permanent(outcome(FETCH_STALL, dict(FETCH_RECEIPT, output_sha256="a" * 64)))
    assert permanent(outcome(FETCH_STALL, dict(FETCH_RECEIPT, output_bytes=12)))


def test_an_input_fetch_stop_cause_survives_every_report_surface():
    from test_salad_live_check import LocalSession, drive

    from tessera_control.campaign_infra_retry import closed_stop_cause
    from tessera_control.campaign_provider_salad import REPORTED_CUSTODY_STOP_CAUSES
    from tessera_control.salad_live_check import _stop_cause

    cause = "workload_failed:input_fetch"
    assert cause in REPORTED_CUSTODY_STOP_CAUSES
    assert _stop_cause(cause) == cause and closed_stop_cause(cause) == cause
    projected = project_guardian_final(
        _status(
            stop_cause=cause,
            input_delivery=dict(
                ticket_held=False, chunks_served=2, planned_ranges=30, verification_failed=False
            ),
        )
    )
    assert projected["stop_cause"] == cause
    stored = json.loads(_stored_final(_GuardianFinal.model_validate(projected)))
    assert stored["stop_cause"] == cause and stored["input_pull"] == {"served": 2, "planned": 30}
    assert fetch_outcome(dict(REPORTED, **stored))[:2] == RETRYABLE
    session = LocalSession()
    session.proof.update(output_retained=False, stop_confirmed=True, stop_cause=cause)
    receipt = drive(session)
    assert receipt["status"] != "passed"
    assert receipt["reason"] == cause and receipt["guardian_stop_cause"] == cause


def test_the_class_is_a_known_retryable_infrastructure_class():
    assert INFRA_SALAD_CUSTODY_UNAVAILABLE in PLACEMENT_RETRY_CLASSES
    assert INFRA_SALAD_CUSTODY_UNAVAILABLE in FAILURE_CLASSES
    assert INFRA_SALAD_CUSTODY_UNAVAILABLE in _RETRY_ENDED
    assert INFRA_SALAD_CUSTODY_UNAVAILABLE in _FAILURES


# -- the recorded final's projection ------------------------------------------------------------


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


def test_the_projection_keeps_the_pull_the_refusal_and_the_reported_exit_code():
    projected = project_guardian_final(
        _status(
            input_delivery=dict(
                ticket_held=False, chunks_served=2, planned_ranges=30, verification_failed=False
            ),
            last_workload_refusal="provider_unknown",
            last_provider_read_failure="provider_unavailable",
            last_provider_read_failure_at=1000.0,
            last_workload_refusal_at=1100.0,
            workload_exit_code=3,
        )
    )
    assert projected["input_pull"] == {"served": 2, "planned": 30}
    assert projected["last_refusal_provider_unknown"] is True
    assert projected["workload_exit_code"] == 3
    stored = _stored_final(_GuardianFinal.model_validate(projected))
    assert '"input_pull":{"planned":30,"served":2}' in stored


@pytest.mark.parametrize(
    "extra",
    [
        dict(input_delivery=dict(chunks_served=2, planned_ranges=None)),
        dict(input_delivery=dict(chunks_served="2", planned_ranges=30)),
        # The advisory refusal code alone, without the guardian's own read failure, is not kept.
        dict(last_workload_refusal="provider_unknown", last_provider_read_failure=None),
        dict(
            last_workload_refusal="workload_rejected",
            last_provider_read_failure="x",
            last_provider_read_failure_at=1000.0,
            last_workload_refusal_at=1100.0,
        ),
        dict(workload_exit_code=None),
        dict(workload_exit_code=True),
    ],
)
def test_the_projection_leaves_out_anything_unclosed(extra):
    projected = project_guardian_final(_status(**extra))
    for key in ("input_pull", "last_refusal_provider_unknown", "workload_exit_code"):
        assert key not in projected


@pytest.mark.parametrize("planned", [30, None])
@pytest.mark.parametrize("flag", [True, 1, "yes"])
def test_the_projection_keeps_a_guardian_verification_failure(planned, flag):
    # With or without a verified plan (a refused manifest records none), stored as True only.
    delivery = dict(
        ticket_held=False, chunks_served=0, planned_ranges=planned, verification_failed=flag
    )
    projected = project_guardian_final(_status(input_delivery=delivery))
    assert projected["input_verification_failed"] is True
    assert ("input_pull" in projected) is (planned is not None)
    stored = _stored_final(_GuardianFinal.model_validate(projected))
    assert '"input_verification_failed":true' in stored


@pytest.mark.parametrize(
    "delivery",
    [
        dict(ticket_held=False),  # an older guardian, or one restarted since
        dict(ticket_held=False, chunks_served=2, planned_ranges=30, verification_failed=False),
        dict(ticket_held=False, chunks_served=2, planned_ranges=30, verification_failed=None),
        None,
        "verification_failed",
    ],
)
def test_the_projection_and_the_stored_final_omit_the_record_without_a_failure(delivery):
    projected = project_guardian_final(_status(input_delivery=delivery))
    assert "input_verification_failed" not in projected
    assert "input_verification_failed" not in _stored_final(
        _GuardianFinal.model_validate(projected)
    )


def test_a_stored_final_refuses_any_other_value_for_the_verification_record():
    from pydantic import ValidationError

    projected = project_guardian_final(_status())
    for value in (False, "yes", 0):
        with pytest.raises(ValidationError):
            _GuardianFinal.model_validate(dict(projected, input_verification_failed=value))


@pytest.mark.parametrize(
    ("failure_at", "refusal_at", "kept"),
    [
        (1000.0, 1000.0, True),
        (1000.0, 1300.0, True),  # at the edge of the window
        (1050.0, 1000.0, True),  # within the records' 60 s dedup slack
        (1000.0, 1301.0, False),  # a read failure too long before the refusal
        (1000.0, 1000.0 + 6 * 3600, False),  # a failed heartbeat read hours earlier
        (1061.0, 1000.0, False),  # recorded after the refusal, past the slack
        (None, 1000.0, False),  # an older guardian: no time, no evidence
        (1000.0, None, False),
        (float("nan"), 1000.0, False),
        (True, 1000.0, False),
    ],
)
def test_a_provider_unknown_refusal_counts_only_shortly_after_a_read_failure(
    failure_at, refusal_at, kept
):
    projected = project_guardian_final(
        _status(
            last_workload_refusal="provider_unknown",
            last_provider_read_failure="timeout",
            last_provider_read_failure_at=failure_at,
            last_workload_refusal_at=refusal_at,
        )
    )
    assert ("last_refusal_provider_unknown" in projected) is kept


def test_the_guardian_status_names_when_the_last_refusal_was_recorded(long_case):  # noqa: F811
    s, b, request, token, clock, provider = long_case
    assert _guardian_status(s, b)["last_workload_refusal_at"] is None
    with pytest.raises(ValueError):
        s.workload("/v1/workload/begin-once", dict(binding=request), "not-a-token")
    status = _guardian_status(s, b)
    assert status["last_workload_refusal"] is not None
    assert status["last_workload_refusal_at"] == clock[0]


def test_the_stored_final_keeps_its_shape_without_the_records():
    plain = _stored_final(_GuardianFinal.model_validate(project_guardian_final(_status())))
    for key in ("input_pull", "last_refusal_provider_unknown", "workload_exit_code"):
        assert key not in plain


# -- the guardian: output refusals counted, answered 503 ----------------------------------------


def _guardian_status(s, b):
    return s.admin(dict(operation="status", reservation=b["reservation"]))


@pytest.mark.parametrize("path", [OUTPUT_PLAN_PATH, INPUT_PATH])
def test_a_refusal_on_a_failed_provider_read_is_counted_and_answered_503(long_case, path):  # noqa: F811
    s, b, request, token, clock, provider = long_case
    assert s.workload("/v1/workload/begin-once", dict(binding=request), token)["granted"]
    body = (
        dict(binding=request, request="manifest") if path == INPUT_PATH else dict(binding=request)
    )
    provider.read_failures = OUTAGE
    with pytest.raises((ValueError, TimeoutError)) as raised:
        s.workload(path, body, token)
    provider.read_failures = 0
    assert custody_refusal_status(raised.value, 401) == 503
    status = _guardian_status(s, b)
    assert status["workload_read_failures"] == 1 and status["last_refusal_read_failure"] is True


def test_a_failure_report_refused_on_a_failed_read_is_not_counted_and_stays_401(long_case):  # noqa: F811
    # Its token is only checked after the provider read, so the refusal proves nothing.
    s, b, request, token, clock, provider = long_case
    assert s.workload("/v1/workload/begin-once", dict(binding=request), token)["granted"]
    provider.read_failures = OUTAGE
    with pytest.raises((ValueError, TimeoutError)) as raised:
        s.workload(FAILED_PATH, dict(binding=request, reason="custody", exit_code=None), token)
    provider.read_failures = 0
    assert custody_refusal_status(raised.value, 401) == 401
    assert _guardian_status(s, b)["workload_read_failures"] == 0


def test_an_identity_refusal_stays_401(long_case):  # noqa: F811
    s, b, request, token, clock, provider = long_case
    assert s.workload("/v1/workload/begin-once", dict(binding=request), token)["granted"]
    with pytest.raises(ValueError) as raised:
        s.workload(OUTPUT_CHUNK_PATH, dict(binding=request), "not-a-token")
    assert custody_refusal_status(raised.value, 401) == 401
    assert custody_refusal_status(ValueError("workload_rejected"), 400) == 400


@pytest.mark.parametrize(("transient", "expected"), [(True, 503), (False, 401)])
def test_the_https_handler_answers_a_provider_read_refusal_503(transient, expected):
    import email.message
    import io

    from tessera_control.salad_safety_service import SafetyHandler

    error = ValueError("provider_unknown")
    if transient:
        error.custody_transient = True

    class Service:
        jwt = None

        def workload(self, *args, **kwargs):
            raise error

    body = b'{"binding":{}}'
    handler = SafetyHandler.__new__(SafetyHandler)
    headers = email.message.Message()
    headers["Content-Type"] = "application/json"
    headers["Content-Length"] = str(len(body))
    headers["Authorization"] = "Bearer t"
    handler.headers, handler.path, handler.rfile = headers, OUTPUT_PLAN_PATH, io.BytesIO(body)

    class Conn:
        def settimeout(self, value):
            pass

    handler.connection = Conn()
    handler.server = type("Server", (), {"service": Service(), "accepted_at": 0.0})()
    replies = []
    handler._reply = lambda status, value: replies.append((status, value))
    handler.do_POST()
    assert replies == [(expected, {"error": "request_rejected"})]
