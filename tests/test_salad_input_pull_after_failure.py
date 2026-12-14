"""ADR 0317 (review B1, S1): the guardian's record of an input pull survives the ticket drop its
own stop makes, so control still reads it after a workload failure report; and a verification
failure the guardian detected itself is never retryable.

Every case goes through the real guardian service: ranges served over the workload input path,
``POST /v1/workload/failed``, the admin status the executor reads after the stop, the executor's
projection, the stored final, then control's classification."""

from __future__ import annotations

import json

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_salad_input_delivery import (  # noqa: F401 - fixtures
    ORIGIN,
    TOKEN_A,
    TOKEN_B,
    FakeControl,
    ask,
    build_snapshot,
    case,
    give,
    ticket_for,
    tiny_chunks,
)
from test_salad_reported_custody_failure import PERMANENT, RECEIPT, REPORTED, RETRYABLE, outcome

from tessera_control import salad_input_delivery
from tessera_control.campaign_salad_commands import _stored_final
from tessera_control.campaign_salad_executor import project_guardian_final
from tessera_control.campaign_store import _GuardianFinal
from tessera_control.salad_input_delivery import BUDGET_RECORD_SCHEMA, GuardianInputs
from tessera_control.salad_safety_service import FAILED_PATH, INPUT_PATH, custody_refusal_status

RANGES = 4  # the fixture snapshot: a.bin in three 8-byte chunks, z.txt in one


def pull(case, ranges):  # noqa: F811
    """The workload reads the manifest and the first ``ranges`` ranges."""
    give(case)
    assert len(ask(case)["chunks"]) == RANGES
    for seq in range(ranges):
        ask(case, "chunk", seq=seq)


def fail(case, reason, exit_code=None):  # noqa: F811
    body = dict(binding=case.request, reason=reason, exit_code=exit_code)
    assert case.service.workload(FAILED_PATH, body, case.token)["recorded"] is True


def delivery(case):  # noqa: F811
    status = case.service.admin(dict(operation="status", reservation=case.body["reservation"]))
    return status["input_delivery"]


def stopped_final(case):  # noqa: F811
    """The guardian's status once the group is stopped, as the executor stores it."""
    case.clock[0] += 5
    case.service.loop()
    case.provider.state = "stopped"
    case.clock[0] += 5
    case.service.loop()
    status = case.service.admin(dict(operation="status", reservation=case.body["reservation"]))
    assert status["status"] == "stopped"
    projected = project_guardian_final(status)
    return json.loads(_stored_final(_GuardianFinal.model_validate(projected)))


def classify(stored, **extra):
    receipt = dict(RECEIPT, guardian_stop_cause=stored["stop_cause"])
    return outcome({**REPORTED, **stored, **extra}, receipt)


def without_flag(stored):
    return {key: value for key, value in stored.items() if key != "input_verification_failed"}


# -- B1: the pull's record survives the failure report ------------------------------------------


@pytest.mark.parametrize("served", [0, 1, 3])
def test_an_input_fetch_report_on_a_partly_served_pull_is_retryable(case, served):  # noqa: F811
    pull(case, served)
    assert delivery(case)["chunks_served"] == served
    fail(case, "input_fetch")
    assert delivery(case) == dict(
        ticket_held=False, chunks_served=served, planned_ranges=RANGES, verification_failed=False
    )
    stored = stopped_final(case)
    assert stored["stop_cause"] == "workload_failed:input_fetch"
    assert stored["input_pull"] == {"served": served, "planned": RANGES}
    assert "input_verification_failed" not in stored
    result = classify(stored)
    assert result[:2] == RETRYABLE
    assert f"incomplete_pull ({served} of {RANGES} input ranges served)" in result[2]


def test_the_dropped_ticket_serves_nothing_and_reports_no_secret(case):  # noqa: F811
    pull(case, 1)
    fail(case, "input_fetch")
    with pytest.raises(ValueError, match="workload_rejected"):
        ask(case, "chunk", seq=1)
    assert set(delivery(case)) == {
        "ticket_held",
        "chunks_served",
        "planned_ranges",
        "verification_failed",
    }
    assert delivery(case)["chunks_served"] == 1  # the refused read changed nothing


def test_an_input_fetch_report_after_a_complete_pull_stays_permanent(case):  # noqa: F811
    # The entry may have run: a stage's own code could have posted the report.
    pull(case, RANGES)
    fail(case, "input_fetch")
    stored = stopped_final(case)
    assert stored["input_pull"] == {"served": RANGES, "planned": RANGES}
    assert classify(stored)[:2] == PERMANENT


def test_an_input_fetch_report_before_the_manifest_was_verified_stays_permanent(case):  # noqa: F811
    give(case)
    fail(case, "input_fetch")
    assert delivery(case) == dict(
        ticket_held=False, chunks_served=0, planned_ranges=None, verification_failed=False
    )
    stored = stopped_final(case)
    assert "input_pull" not in stored
    assert classify(stored)[:2] == PERMANENT


def test_an_input_fetch_report_without_any_ticket_stays_permanent(case):  # noqa: F811
    fail(case, "input_fetch")
    assert delivery(case) == dict(ticket_held=False)
    assert classify(stopped_final(case))[:2] == PERMANENT


@pytest.mark.parametrize("reason", ["input", "entry", "entry_timeout", "deadline", "custody"])
def test_any_other_report_on_a_partly_served_pull_stays_permanent(case, reason):  # noqa: F811
    # ``input`` may be a corrupt chunk the runtime found; the rest are not input failures.
    pull(case, 1)
    fail(case, reason)
    stored = stopped_final(case)
    assert stored["input_pull"] == {"served": 1, "planned": RANGES}
    assert classify(stored)[:2] == PERMANENT


def test_an_input_fetch_report_with_an_exit_code_stays_permanent(case):  # noqa: F811
    pull(case, 1)
    fail(case, "input_fetch", exit_code=1)
    stored = stopped_final(case)
    assert stored["workload_exit_code"] == 1
    assert classify(stored)[:2] == PERMANENT


@pytest.mark.parametrize("reason", ["input", "input_fetch"])
def test_a_cut_off_input_reply_is_evidence_again_after_the_report(case, reason):  # noqa: F811
    # ADR 0315's ``input_cut_off`` needs the same record: it was unreachable for the same drop.
    pull(case, 1)
    body = dict(binding=case.request, request="chunk", seq=1, offset=0, length=8)
    reply = case.service.workload(INPUT_PATH, body, case.token)
    case.service.input_reply_failed(body, reply)  # the handler could not write it
    case.service.workload_reply_done(False, INPUT_PATH)
    fail(case, reason)
    stored = stopped_final(case)
    assert stored["input_pull"] == {"served": 1, "planned": RANGES}
    assert stored["workload_connections"]["input_cut_off"] == 1
    result = classify(stored)
    assert result[:2] == RETRYABLE and "input_cut_off (1 of 4 input ranges served" in result[2]


def test_a_control_fetch_failure_is_not_a_verification_failure(case):  # noqa: F811
    # Control refusing the guardian's fetch (a transport failure, answered 503) is not a bad input.
    pull(case, 1)
    case.control.valid = set()
    with pytest.raises(ValueError, match="workload_rejected") as raised:
        ask(case, "chunk", seq=1)
    assert custody_refusal_status(raised.value, 401) == 503
    assert delivery(case)["verification_failed"] is False
    fail(case, "input_fetch")
    stored = stopped_final(case)
    assert "input_verification_failed" not in stored
    assert classify(stored)[:2] == RETRYABLE


# -- S1: a verification failure the guardian detected is never retryable ------------------------

EVIDENCE = [
    dict(),
    dict(workload_read_failures=2, last_refusal_read_failure=True),
    dict(last_refusal_provider_unknown=True),
    dict(workload_late=1, workload_late_lead_seconds=40),
    dict(workload_connections=dict(bound=9, served=7, cut_off=1, input_cut_off=1)),
]


@pytest.mark.parametrize("how", ["tamper_chunk", "wrong_size"])
@pytest.mark.parametrize("reason", ["input_fetch", "input"])
def test_a_corrupt_chunk_the_guardian_refused_is_never_retryable(case, how, reason):  # noqa: F811
    pull(case, 1)
    if how == "tamper_chunk":
        case.control.tamper_chunk, bad = 1, 1
    else:
        case.control.wrong_size, bad = True, 0
        case.service.inputs._sessions[case.request["operation"]].cached = None
    with pytest.raises(ValueError, match="workload_rejected") as raised:
        ask(case, "chunk", seq=bad)
    assert custody_refusal_status(raised.value, 401) == 401  # definite: the runtime does not retry
    assert delivery(case)["verification_failed"] is True
    fail(case, reason)
    assert delivery(case) == dict(
        ticket_held=False, chunks_served=1, planned_ranges=RANGES, verification_failed=True
    )
    stored = stopped_final(case)
    assert stored["input_pull"] == {"served": 1, "planned": RANGES}
    assert stored["input_verification_failed"] is True
    for evidence in EVIDENCE:
        assert classify(stored, **evidence)[:2] == PERMANENT
    # The record is what refuses it: the same final without it would be retried.
    assert classify(without_flag(stored), **EVIDENCE[1])[:2] == RETRYABLE


@pytest.mark.parametrize("tamper", ["claimed_digest", "tamper_manifest"])
def test_a_manifest_the_guardian_refused_is_never_retryable(case, tamper):  # noqa: F811
    give(case)
    setattr(case.control, tamper, "0" * 64 if tamper == "claimed_digest" else True)
    with pytest.raises(ValueError, match="workload_rejected") as raised:
        ask(case)
    assert custody_refusal_status(raised.value, 401) == 401
    fail(case, "input_fetch")
    assert delivery(case) == dict(
        ticket_held=False, chunks_served=0, planned_ranges=None, verification_failed=True
    )
    stored = stopped_final(case)
    assert "input_pull" not in stored and stored["input_verification_failed"] is True
    for evidence in EVIDENCE:
        assert classify(stored, **evidence)[:2] == PERMANENT
    # The record is what refuses it: the same final without it would be retried.
    assert classify(without_flag(stored), **EVIDENCE[1])[:2] == RETRYABLE


def test_a_later_good_read_does_not_clear_the_verification_failure(case):  # noqa: F811
    pull(case, 1)
    case.control.tamper_chunk = 1
    with pytest.raises(ValueError):
        ask(case, "chunk", seq=1)
    case.control.tamper_chunk = None
    ask(case, "chunk", seq=1)
    assert delivery(case)["verification_failed"] is True
    fail(case, "input_fetch")
    stored = stopped_final(case)
    assert stored["input_pull"] == {"served": 2, "planned": RANGES}
    assert classify(stored)[:2] == PERMANENT


# -- the retained record itself -----------------------------------------------------------------


def _guard(snapshot, control):
    guard = GuardianInputs(ORIGIN, opener=control, clock=lambda: 100.0)
    _install(guard, snapshot)
    return guard


def _install(guard, snapshot, operation="op", **ticket):
    guard.install(
        operation, ticket_for(snapshot, **ticket), expected_digest=snapshot.digest,
        max_bytes=1 << 30, deadline=1e12,
    )  # fmt: skip


def _bad_read(tiny_chunks):  # noqa: F811
    snapshot = build_snapshot()
    control = FakeControl(snapshot, valid=(TOKEN_A, TOKEN_B))
    guard = _guard(snapshot, control)
    guard.manifest("op")
    guard.chunk("op", 0, 0, 8)
    control.tamper_chunk = 1
    with pytest.raises(ValueError):
        guard.chunk("op", 1, 0, 8)
    control.tamper_chunk = None
    return snapshot, guard


def test_the_record_survives_a_refresh_and_a_re_install_for_the_same_snapshot(tiny_chunks):  # noqa: F811
    snapshot, guard = _bad_read(tiny_chunks)
    _install(guard, snapshot, token=TOKEN_B)  # refresh: same snapshot, new bearer
    assert guard.status("op")["verification_failed"] is True
    guard.drop("op")
    kept = dict(ticket_held=False, chunks_served=1, planned_ranges=RANGES, verification_failed=True)
    assert guard.status("op") == kept
    guard.drop("op")  # a second drop (the stop's own) changes nothing
    assert guard.status("op") == kept
    _install(guard, snapshot)  # re-install after the drop: the manifest is not yet re-verified
    status = guard.status("op")
    assert (status["ticket_held"], status["chunks_served"]) == (True, 1)
    assert status["verification_failed"] is True
    guard.drop("op")
    assert guard.status("op") == kept  # the plan verified before the first drop is kept


def test_a_different_snapshot_starts_a_new_record(tiny_chunks):  # noqa: F811
    snapshot, guard = _bad_read(tiny_chunks)
    guard.drop("op")
    other = build_snapshot({"b.bin": b"12345678"}, snapshot_id="snapshot_other")
    _install(guard, other)
    assert guard.status("op")["verification_failed"] is False
    guard.drop("op")
    assert guard.status("op") == dict(
        ticket_held=False, chunks_served=0, planned_ranges=None, verification_failed=False
    )


def test_the_retained_records_are_bounded_and_stay_out_of_the_budget_record(tiny_chunks):  # noqa: F811
    snapshot, guard = _bad_read(tiny_chunks)
    record = guard.budget_record("op")
    assert record["schema"] == BUDGET_RECORD_SCHEMA
    assert set(record) == salad_input_delivery._BUDGET_RECORD_KEYS
    guard.drop("op")
    assert guard.budget_record("op") == record
    for number in range(salad_input_delivery.MAX_CARRIED_OPERATIONS + 5):
        _install(guard, snapshot, operation=f"op-{number}")
        guard.drop(f"op-{number}")
    assert len(guard._pulls) == salad_input_delivery.MAX_CARRIED_OPERATIONS
    assert guard.status("op") == dict(ticket_held=False)  # evicted: no evidence, never a guess


def test_a_restored_budget_alone_reports_no_pull(tiny_chunks):  # noqa: F811
    # A restarted guardian restores budgets only: no plan, so no ``incomplete_pull`` evidence.
    snapshot, guard = _bad_read(tiny_chunks)
    record = guard.budget_record("op")
    fresh = GuardianInputs(ORIGIN, opener=lambda *_: None, clock=lambda: 100.0)
    fresh.restore_budget("op", record)
    assert fresh.status("op") == dict(ticket_held=False)
