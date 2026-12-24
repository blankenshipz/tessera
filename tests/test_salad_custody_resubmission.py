"""ADR 0328: a reported ``workload_failed:custody`` with no exit code, nothing kept and no
guardian-side evidence is resubmitted as ``infra_salad_custody_unexplained`` at most twice per
stage, within ``retry.infra_retries``, the attempt numbers and the campaign budget. A stage's own
failure, a content refusal, a kept output or a spent bound keeps ``salad_not_passed``.

Fakes only: the Salad campaign world (no provider, no network, no credentials)."""

from __future__ import annotations

import json
import uuid

import pytest
from salad_campaign_fixture import HOLD, SaladWorld, salad_provider_reset, salad_stage  # noqa: F401
from test_salad_interruption_retry import CUSTODY_BEGAN
from test_salad_runtime_settle_classify import CLEAN_STOPPED

from tessera_control.campaign_infra_retry import (
    INFRA_SALAD_CUSTODY_UNEXPLAINED,
    MAX_CUSTODY_RESUBMITS,
    PLACEMENT_RETRY_CLASSES,
    infra_attempts,
    is_infra_class,
)
from tessera_control.campaign_models import FAILURE_CLASSES, SALAD_NOT_PASSED_CLASSES
from tessera_control.campaign_report import _FAILURES, _RETRY_ENDED
from tessera_control.campaign_runner import MAX_ATTEMPT_NUMBERS
from tessera_control.campaign_salad_stop_retry import (
    CUSTODY_RESUBMIT_RULE,
    NOT_CUSTODY_SHAPE,
    custody_resubmit_refusal,
)

REFUSED = "campaign.salad_stop_retry_refused"
FINAL = dict(CLEAN_STOPPED, reason="workload_failed", stop_cause="workload_failed:custody")
RECEIPT = dict(
    CUSTODY_BEGAN,
    status="failed",
    reason="workload_failed",
    guardian_stop_cause="workload_failed:custody",
    provider_stop_confirmed=False,
    outputs=[],
)
BOUNDS = dict(hold_cents=HOLD, infra_retries=3, attempt_numbers=MAX_ATTEMPT_NUMBERS)


def _world(tmp_path, *, infra=1):
    retry = {"max_attempts": 1, "infra_retries": infra}
    return SaladWorld(tmp_path, stages=lambda env: [salad_stage(env, retry=retry)])


def _cap(world, cents):
    """Set the campaign's budget cap directly (submit refuses a cap under the worst case)."""
    with world.env.store.runner_connection() as connection:
        connection.execute("UPDATE campaigns SET budget_cap_cents=?", (cents,))


def _attempts(world):
    return world.env.query("SELECT * FROM campaign_stage_attempts ORDER BY attempt")


def _run(world, *, final=FINAL, receipt=RECEIPT, outputs=False, cap=None):
    world.to_route_started()
    if cap is not None:
        _cap(world, cap)
    world.run_to_outcome(passed=False, outputs=outputs, guardian_final=final, receipt_extra=receipt)
    world.tick_until(lambda: _attempts(world)[0]["failure_class"] is not None)
    world.tick(2)
    return dict(_attempts(world)[0])


def _refusals(world):
    with world.env.store.runner_connection() as connection:
        rows = connection.execute(
            "SELECT payload_json FROM events WHERE event_type=?", (REFUSED,)
        ).fetchall()
    return [json.loads(r["payload_json"]) for r in rows]


def _permanent(first):
    return (
        first["status"] == "failed_permanent" and first["failure_class"] in SALAD_NOT_PASSED_CLASSES
    )


def _refusal(world, first, **bounds):
    with world.env.store.runner_connection() as connection:
        joined = dict(first, salad_verdict="failed")
        return custody_resubmit_refusal(connection, joined, **dict(BOUNDS, **bounds))


def _add_resubmitted(world, first, number):
    """One more earlier attempt of the stage that already ended in the resubmission class."""
    row = dict(first, id="campaign_attempt_" + uuid.uuid4().hex, attempt=number, grant_id=None)
    row.update(status="failed_transient", failure_class=INFRA_SALAD_CUSTODY_UNEXPLAINED)
    sql = f"INSERT INTO campaign_stage_attempts({','.join(row)}) VALUES({','.join('?' * len(row))})"
    with world.env.store.runner_connection() as connection:
        connection.execute(sql, tuple(row.values()))


# -- the class ----------------------------------------------------------------------------------


def test_the_class_is_a_known_retryable_infrastructure_class():
    assert INFRA_SALAD_CUSTODY_UNEXPLAINED in FAILURE_CLASSES
    assert INFRA_SALAD_CUSTODY_UNEXPLAINED in PLACEMENT_RETRY_CLASSES
    assert INFRA_SALAD_CUSTODY_UNEXPLAINED in _FAILURES
    assert INFRA_SALAD_CUSTODY_UNEXPLAINED in _RETRY_ENDED
    assert is_infra_class(INFRA_SALAD_CUSTODY_UNEXPLAINED)
    assert MAX_CUSTODY_RESUBMITS == 2


# -- end to end: the first occurrence ------------------------------------------------------------


def test_the_first_occurrence_is_resubmitted_and_counted_as_an_infra_retry(tmp_path):
    world = _world(tmp_path)
    first = _run(world)
    assert (first["status"], first["failure_class"]) == (
        "failed_transient",
        INFRA_SALAD_CUSTODY_UNEXPLAINED,
    )
    assert first["failure_detail"].startswith(INFRA_SALAD_CUSTODY_UNEXPLAINED)
    assert first["manifest_id"] is None and first["exit_code"] is None
    world.tick_until(lambda: len(_attempts(world)) >= 2)
    attempts = _attempts(world)
    assert len(attempts) == 2 and attempts[1]["attempt"] == 2
    # It spends an infrastructure retry and its own whole hold is reserved under the cap.
    assert infra_attempts(attempts) == 1
    campaign = world.row("SELECT * FROM campaigns")
    assert campaign["held_cents"] + campaign["settled_cents"] <= campaign["budget_cap_cents"]
    assert campaign["held_cents"] + campaign["settled_cents"] >= HOLD
    assert _refusals(world) == []


# -- the per-stage count -------------------------------------------------------------------------


def test_the_second_occurrence_is_resubmitted_and_the_third_is_permanent(tmp_path):
    world = _world(tmp_path)
    first = _run(world)
    _cap(world, 200)
    assert _refusal(world, first) is None  # no earlier resubmission of the stage
    _add_resubmitted(world, first, 3)
    assert _refusal(world, first) is None  # the second occurrence
    _add_resubmitted(world, first, 4)
    assert _refusal(world, first) == "resubmits_spent"  # the third stays permanent


def test_the_count_is_read_from_the_stored_attempts_after_a_restart(tmp_path):
    from tessera_control.campaign_store import CampaignStore

    world = _world(tmp_path)
    first = _run(world)
    _cap(world, 200)
    _add_resubmitted(world, first, 3)
    _add_resubmitted(world, first, 4)
    # A fresh store on the same state (a restarted control) reads the same count.
    with CampaignStore(world.env.state).runner_connection() as connection:
        joined = dict(first, salad_verdict="failed")
        assert custody_resubmit_refusal(connection, joined, **BOUNDS) == "resubmits_spent"


# -- the other bounds ----------------------------------------------------------------------------


def test_a_spent_infra_bound_or_attempt_number_keeps_it_permanent(tmp_path):
    world = _world(tmp_path)
    first = _run(world)
    _cap(world, 200)
    assert _refusal(world, first, infra_retries=1) is None
    assert _refusal(world, first, infra_retries=0) == "infra_retries_spent"
    _add_resubmitted(world, first, 3)
    assert _refusal(world, first, infra_retries=1) == "infra_retries_spent"
    used = world.row("SELECT attempts_used FROM campaign_stages")["attempts_used"]
    assert _refusal(world, first, attempt_numbers=used) == "attempt_numbers_spent"


def test_a_budget_that_would_not_cover_one_more_hold_keeps_it_permanent(tmp_path):
    world = _world(tmp_path)
    first = _run(world)
    _cap(world, 200)
    campaign = world.row("SELECT * FROM campaigns")
    spent = campaign["held_cents"] + campaign["settled_cents"]
    room = campaign["budget_cap_cents"] - spent
    assert _refusal(world, first, hold_cents=room) is None
    assert _refusal(world, first, hold_cents=room + 1) == "budget_would_not_cover"


def test_end_to_end_a_cap_that_does_not_cover_the_retry_stays_permanent(tmp_path):
    # One hold fits (20 of 30); a second whole hold would not.
    world = _world(tmp_path)
    first = _run(world, cap=HOLD + HOLD // 2)
    assert _permanent(first)
    assert len(_attempts(world)) == 1
    assert [(e["rule"], e["code"]) for e in _refusals(world)] == [
        (CUSTODY_RESUBMIT_RULE, "budget_would_not_cover")
    ]


def test_end_to_end_no_infra_retries_stays_permanent(tmp_path):
    world = _world(tmp_path, infra=0)
    assert _permanent(_run(world))
    assert len(_attempts(world)) == 1


# -- never for the stage's own failures ----------------------------------------------------------


@pytest.mark.parametrize(
    "reason", ["entry", "entry_timeout", "output", "manifest", "install", "input", "input_fetch"]
)
def test_any_other_reported_reason_is_never_resubmitted(tmp_path, reason):
    cause = f"workload_failed:{reason}"
    world = _world(tmp_path)
    first = _run(
        world,
        final=dict(FINAL, stop_cause=cause),
        receipt=dict(RECEIPT, guardian_stop_cause=cause),
    )
    assert first["failure_class"] != INFRA_SALAD_CUSTODY_UNEXPLAINED
    assert _permanent(first)
    assert len(_attempts(world)) == 1
    assert _refusal(world, first) == NOT_CUSTODY_SHAPE
    assert all(e["rule"] != CUSTODY_RESUBMIT_RULE for e in _refusals(world))


@pytest.mark.parametrize(
    ("final", "code"),
    [
        (dict(FINAL, workload_exit_code=1), NOT_CUSTODY_SHAPE),
        (dict(FINAL, output_stall=dict(late=1, cut_off=0, content_refused=1)), None),
        # A content refusal alone (no late or cut-off answer) is the veto too.
        (dict(FINAL, output_stall=dict(late=0, cut_off=0, content_refused=3)), None),
        (dict(FINAL, stop_cause="control_cancel"), NOT_CUSTODY_SHAPE),
    ],
)
def test_an_exit_code_a_content_refusal_or_another_cause_is_never_resubmitted(
    tmp_path, final, code
):
    world = _world(tmp_path)
    first = _run(world, final=final)
    assert first["failure_class"] != INFRA_SALAD_CUSTODY_UNEXPLAINED
    assert _refusal(world, first) == (code or "output_content_refused")


def test_a_kept_output_or_an_unreadable_record_is_never_resubmitted(tmp_path):
    world = _world(tmp_path)
    first = _run(world)
    _cap(world, 200)
    assert _refusal(world, dict(first, exit_code=1)) == NOT_CUSTODY_SHAPE
    assert _refusal(world, dict(first, manifest_id="m1")) == NOT_CUSTODY_SHAPE
    assert _refusal(world, dict(first, grant_id=None)) == NOT_CUSTODY_SHAPE
    with world.env.store.runner_connection() as connection:
        joined = dict(first, salad_verdict="passed")
        assert custody_resubmit_refusal(connection, joined, **BOUNDS) == NOT_CUSTODY_SHAPE
        connection.execute(
            "UPDATE campaign_salad_attempts SET live_receipt_json=? WHERE attempt_id=?",
            (json.dumps(dict(RECEIPT, output_sha256="e" * 64)), first["id"]),
        )
    assert _refusal(world, first) == NOT_CUSTODY_SHAPE


def test_guardian_evidence_keeps_its_own_class(tmp_path):
    # ADR 0315 decides first: an explained failure is ``infra_salad_custody_unavailable`` and
    # is not counted against the two resubmissions.
    world = _world(tmp_path)
    final = dict(FINAL, workload_read_failures=2, last_refusal_read_failure=True)
    first = _run(world, final=final)
    assert first["failure_class"] == "infra_salad_custody_unavailable"
