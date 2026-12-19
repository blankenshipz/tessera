"""A GPU runtime exit at its begin-once claim, before the stage could run, is retryable
custody-channel infrastructure (ADR 0335), not the stage's permanent failure.

Fakes only: the provider's ``observe`` over a stub row (as the ADR 0224/0300 tests do)."""

from __future__ import annotations

import json

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_salad_interruption_retry import CUSTODY_BEGAN, FINAL
from test_salad_moved_runtime_exit import EXIT_1, observe, status_line, tail

from tessera_control.campaign_infra_retry import (
    INFRA_SALAD_CUSTODY_UNAVAILABLE,
    INFRA_SALAD_EXIT_BEFORE_CUSTODY,
    INFRA_SALAD_GUARDIAN_LATE,
    INFRA_SALAD_PROVIDER_READ_FAILED,
    INFRA_SALAD_SAFETY_STOP,
)
from tessera_control.campaign_provider_salad import (
    CLAIM_STEP_EXIT_REFUSALS,
    CLAIM_STEP_EXIT_SIGNAL,
    _runtime_exit_at_claim,
)
from tessera_control.salad_container_log import RUNTIME_STATUS_SCHEMA, unavailable
from tessera_control.salad_exit_watch import FAILURE_CLASS

CLAIM_LINE = status_line("custody", step="claim")
# f-06's shape: one machine, the runtime's own exit 1, the guardian's first stop the exit, the
# claim already committed (``custody_work_begun`` true), the guardian's own refusal on record.
F06 = dict(
    FINAL,
    reason="container_exited_nonzero",
    stop_cause="container_exited_nonzero",
    allocation_uncertain=False,
    start_events=dict(EXIT_1, machines=1),
    container_log=tail(CLAIM_LINE),
)
F06_RECEIPT = dict(
    CUSTODY_BEGAN,
    guardian_stop_cause="container_exited_nonzero",
    custody_work_begun=True,
    guardian_last_workload_refusal="workload_rejected",
    guardian_provider_read_retries=2,
    guardian_rate_read_retries=1,
    guardian_last_provider_read_failure="timeout",
)
OUTPUT = [{"name": "x", "bytes": 1, "sha256": "0" * 64}]


def claim_retry(observation):
    return (observation.outcome, observation.failure_class) == (
        "failed_transient",
        INFRA_SALAD_CUSTODY_UNAVAILABLE,
    )


def permanent(observation):
    return (observation.outcome, observation.failure_class) == ("failed_permanent", FAILURE_CLASS)


@pytest.mark.parametrize(
    "final",
    [
        F06,
        dict(F06, status="reconciled"),
        dict(F06, start_events=dict(EXIT_1, machines=1, exit_codes=[1, 143])),
        dict(F06, stop_cause="control_cancel", reason="control_cancel"),
        dict(F06, input_pull={"served": 0, "planned": 3}),
        dict(F06, container_log=tail(CLAIM_LINE, CLAIM_LINE)),
    ],
)
def test_an_f06_shaped_claim_exit_is_retryable_custody_infrastructure(final):
    observation = observe(final, F06_RECEIPT)
    assert claim_retry(observation), observation
    assert observation.detail.startswith(
        f"{INFRA_SALAD_CUSTODY_UNAVAILABLE}: signal={CLAIM_STEP_EXIT_SIGNAL}; "
    )
    assert "workload_rejected" in observation.detail


def test_custody_never_begun_keeps_the_adr_0300_class():
    observation = observe(F06, dict(F06_RECEIPT, custody_work_begun=False))
    assert observation.failure_class == INFRA_SALAD_EXIT_BEFORE_CUSTODY


@pytest.mark.parametrize(
    "receipt",
    [
        dict(F06_RECEIPT, outputs=OUTPUT),  # output kept
        dict(F06_RECEIPT, output_bytes=12),
        dict(F06_RECEIPT, output_sha256="0" * 64),
        dict(F06_RECEIPT, status="passed"),
        dict(F06_RECEIPT, guardian_last_workload_refusal=None),  # no guardian refusal on record
        {k: v for k, v in F06_RECEIPT.items() if k != "guardian_last_workload_refusal"},
        dict(F06_RECEIPT, guardian_last_workload_refusal="invalid_code"),
        dict(F06_RECEIPT, guardian_last_workload_refusal="Not A Token"),
    ],
)
def test_output_kept_or_no_guardian_refusal_stays_permanent(receipt):
    assert permanent(observe(F06, receipt))


@pytest.mark.parametrize(
    "refusal",
    [
        "operation_consumed",  # a second begin: the first may have run the stage
        "internal",
        "exposure_fenced",
        "provider_identity_changed",
        "assignment_missing",
        "invalid_code",
        "guardian_unready",
        "rate_unknown",
    ],
)
def test_a_refusal_outside_the_allow_list_stays_permanent(refusal):
    """S2: only a guardian-side claim refusal is retryable; any other closed code is not."""
    assert permanent(observe(F06, dict(F06_RECEIPT, guardian_last_workload_refusal=refusal)))


@pytest.mark.parametrize("refusal", sorted(CLAIM_STEP_EXIT_REFUSALS))
def test_each_allow_listed_refusal_is_retryable(refusal):
    observation = observe(F06, dict(F06_RECEIPT, guardian_last_workload_refusal=refusal))
    assert claim_retry(observation), observation


def test_without_a_receipt_it_stays_permanent():
    assert permanent(observe(F06, None))


@pytest.mark.parametrize(
    "container_log",
    [
        # after the stage entry
        tail(CLAIM_LINE, status_line("entry", exit_code=1)),
        tail(status_line("entry", exit_code=1)),
        tail(status_line("entry_timeout")),
        # a different step or reason
        tail(status_line("custody", step="output_plan")),
        tail(status_line("custody", step="upload")),
        tail(status_line("input_fetch", step="manifest")),
        tail(status_line("input_fetch", step="chunk")),
        tail(status_line("custody")),  # no step
        tail(status_line("deadline", step="claim")),
        tail(status_line("install")),
        # a claim line carrying an entry exit code
        tail(status_line("custody", step="claim", exit_code=1)),
        # an earlier run of the container got further
        tail(status_line("custody", step="upload"), CLAIM_LINE),
        # output produced
        tail(json.dumps({"schema": RUNTIME_STATUS_SCHEMA, "status": "retained"}), CLAIM_LINE),
        # no evidence from the tail
        tail("plain text only"),
        unavailable("timeout"),
        None,
    ],
)
def test_after_entry_another_step_or_an_unread_tail_stays_permanent(container_log):
    final = dict(F06, container_log=container_log)
    if container_log is None:
        final.pop("container_log")
    assert permanent(observe(final, F06_RECEIPT))


def test_a_retained_status_line_vetoes_it():
    retained = status_line("custody", step="claim").replace('"failed"', '"retained"')
    assert _runtime_exit_at_claim(dict(F06, container_log=tail(retained)), F06_RECEIPT) is None


@pytest.mark.parametrize(
    "final",
    [
        dict(F06, start_events=dict(EXIT_1, machines=1, exit_codes=[2])),  # not the runtime's 1
        dict(F06, start_events=dict(EXIT_1, machines=1, exit_codes=[137])),
        dict(F06, start_events=dict(EXIT_1, machines=1, exit_codes=[1, 1])),  # a restart
        dict(F06, start_events=dict(EXIT_1, machines=1, exit_codes=[1, 137])),
        dict(F06, start_events=dict(EXIT_1, machines=1, outcome="unavailable")),
        dict(F06, status="stopping"),  # frame not closed
        dict(F06, stop_cause="deadline", reason="deadline"),
        dict(F06, stop_cause="workload_failed:custody", reason="workload_failed:custody"),
        dict(F06, workload_exit_code=1),  # a failure report: the stage ran
        dict(F06, output_retained=True),
        dict(F06, retained_before_move=True),
        dict(F06, start_failure={"machines": 1}),
        dict(F06, output_stall={"late": 1, "cut_off": 0, "content_refused": 0}),
        dict(F06, input_pull={"served": 1, "planned": 3}),  # past the claim
        dict(F06, input_verification_failed=True),
    ],
)
def test_guardian_records_past_the_claim_or_another_exit_stay_permanent(final):
    observation = observe(final, F06_RECEIPT)
    assert not claim_retry(observation), observation


def test_two_machines_is_not_this_rule():
    final = dict(F06, start_events=dict(EXIT_1, machines=2))
    assert _runtime_exit_at_claim(final, F06_RECEIPT) is None
    assert not claim_retry(observe(final, F06_RECEIPT))


@pytest.mark.parametrize(
    ("extra", "todays_class"),
    [
        ({"workload_late": 1, "workload_late_lead_seconds": 20}, INFRA_SALAD_GUARDIAN_LATE),
        ({"safety_stop_cause": "heartbeat_silence"}, INFRA_SALAD_SAFETY_STOP),
    ],
)
def test_more_specific_guardian_rules_decide_first(extra, todays_class):
    assert observe(dict(F06, **extra), F06_RECEIPT).failure_class == todays_class


def test_a_read_failure_exit_keeps_its_class():
    final = dict(
        F06,
        workload_read_failures=1,
        last_refusal_read_failure=True,
        container_log=tail(status_line("input_fetch", step="manifest")),
    )
    assert observe(final, F06_RECEIPT).failure_class == INFRA_SALAD_PROVIDER_READ_FAILED
