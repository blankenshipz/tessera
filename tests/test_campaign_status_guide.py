"""The plain-English status guide: pure functions over hand-built payloads (no app, no DB)."""

from __future__ import annotations

import io
import json
from argparse import Namespace

import pytest

from tessera_control import campaign_status_guide as guide
from tessera_control.agent_research_review import ReviewError
from tessera_control.campaign_held_reason import CODES
from tessera_control.campaign_models import (
    ATTEMPT_STATUSES,
    CAMPAIGN_STATUSES,
    FAILURE_CLASSES,
    STAGE_STATUSES,
)
from tessera_control.campaign_results_digest import failure_origin

CID = "campaign_" + "a" * 32
DIGEST = "d" * 64
APPROVE = f"tessera campaign approve --campaign-id {CID} --expected-spec-digest {DIGEST}"
CANCEL = (
    f"tessera campaign cancel --campaign-id {CID} --expected-revision 14 "
    '--reason "..." --idempotency-key <new-key>'
)
RECONCILE = f"tessera campaign reconcile-unclaimed-attempts --campaign-id {CID} --dry-run"
GRANT_CHECK = "tessera campaign reconcile-retryable --grant-id <grant-id>"
RERUN = f"tessera campaign rerun --campaign-id {CID}"
RESUME = f'tessera campaign resume --campaign-id {CID} --reason "..."'
WAITS = (
    "paused",
    "concurrency",
    "parallel",
    "limits",
    "slot",
    "placement",
    "exposure",
    "release",
    "operator_config_stale",
    "credential_version_mismatch",
)
STOP_REASONS = (
    "stage_failed:train:undeclared_exit_code",
    "stop_rule:train.loss",
    "budget_refused:train",
    "budget_overrun",
    "estimated_overrun",
    "settlement_mismatch",
    "runner_error:ValueError",
    "stored_spec_unreadable",
    "spec_digest_mismatch",
    "stage_cancelled",
    "cancel: not needed",
)


def campaign(status="running", **extra):
    return {
        "id": CID,
        "project_id": "project_1",
        "status": status,
        "stop_reason": None,
        "spec_digest": DIGEST,
        "revision": 14,
        "budget_cap_cents": 500,
        "held_cents": 100,
        "settled_cents": 25,
        "spec": {
            "name": "private name",
            "stages": [
                {"key": "train", "inputs": [{"kind": "snapshot"}]},
                {"key": "eval", "inputs": [{"kind": "stage", "stage": "train"}]},
            ],
        },
        "pending_human_approval": [],
        **extra,
    }


def stage(key, status, attempt=None, **extra):
    return {
        "stage_key": key,
        "status": status,
        "attempts_used": 0 if attempt is None else attempt["attempt"],
        "waiting": [],
        "operator_holds": [],
        "latest_attempt": attempt,
        **extra,
    }


def attempt(status, failure_class=None, number=2, **extra):
    return {
        "attempt": number,
        "status": status,
        "failure_class": failure_class,
        "waiting_reason": None,
        "bookkeeping_held": [],
        **extra,
    }


def view(*stages, paused=False):
    return {
        "campaign_id": CID,
        "paused": paused,
        "as_of": "2026-12-23T10:02:11Z",
        "stages": list(stages),
    }


def steps_of(summary):
    return "\n".join(summary["next_steps"])


def check_text(summary):
    text = guide.render_text(summary)
    assert text.isascii()
    assert max(map(len, text.splitlines())) <= guide.WIDTH
    return text


# --- every code is explained ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("table", "codes"),
    [
        (guide.CAMPAIGN_STATUS, CAMPAIGN_STATUSES),
        (guide.STAGE_STATUS, STAGE_STATUSES),
        (guide.ATTEMPT_STATUS, ATTEMPT_STATUSES),
        (guide.HELD_CODE, CODES),
        (guide.STAGE_WAIT, WAITS),
        (
            guide.PENDING_KIND,
            ("campaign_approval", "campaign_reapproval", "salad_review", "source_assessment"),
        ),
    ],
)
def test_each_table_covers_exactly_its_codes(table, codes):
    assert set(table) == set(codes)
    for found in table.values():
        assert found.state in guide.STATES and found.state != "unknown"
        assert found.summary and found.next_step


@pytest.mark.parametrize("failure_class", FAILURE_CLASSES)
def test_every_failure_class_is_explained(failure_class):
    found = guide.explain_failure(failure_class)
    assert found.state in guide.STATES and found.state != "unknown"
    assert found.summary and found.next_step


# Where each family's words put the fault, as ``campaign_results_digest`` names it. ``unknown``
# means that the words must not put it anywhere.
FAMILY_ORIGIN = {
    guide._OWN_PROGRAM: "workload",
    guide._METRICS: "workload",
    guide._SAFETY: "workload",
    guide._BUDGET: "spec",
    guide._DATA_RULE: "spec",
    guide._DEADLINE: "spec",
    guide._NEVER_STARTED: "infrastructure",
    guide._PROVIDER: "infrastructure",
    guide._RESOURCES: "infrastructure",
    guide._NO_RESULT: "platform_bookkeeping",
    guide._NO_RECORD: "platform_bookkeeping",
    guide._NOT_COLLECTED: "platform_bookkeeping",
    guide._EXPOSURE: "unknown",
    guide._OUTCOME_UNKNOWN: "unknown",
    guide._NOT_PASSED: "unknown",
    guide.explain_failure("cancelled"): "unknown",
    # The parts of ``salad_not_passed`` and ``step_refused``, each with words of its own.
    guide.explain_failure("salad_workload_failed"): "workload",
    guide.explain_failure("step_refused_output_missing"): "workload",
    guide.explain_failure("salad_run_timeout"): "spec",
    guide.explain_failure("salad_cost_cap_reached"): "spec",
    guide.explain_failure("step_refused_forbidden"): "spec",
    guide.explain_failure("step_refused_data_policy"): "spec",
    guide.explain_failure("step_refused_holdout"): "spec",
    guide.explain_failure("step_refused_concurrency"): "spec",
    guide.explain_failure("step_refused_spec_invalid"): "spec",
    guide.explain_failure("step_refused_image_policy"): "spec",
    guide.explain_failure("step_refused_input_unavailable"): "spec",
    guide.explain_failure("step_refused_input_unsupported"): "spec",
    guide.explain_failure("step_refused_capability"): "spec",
    guide.explain_failure("salad_total_cap_reached"): "infrastructure",
    guide.explain_failure("salad_allocation_changed"): "infrastructure",
    guide.explain_failure("salad_safety_stopped"): "infrastructure",
    guide.explain_failure("salad_start_failed"): "infrastructure",
    guide.explain_failure("salad_launch_failed"): "infrastructure",
    guide.explain_failure("step_refused_operator_config"): "infrastructure",
    guide.explain_failure("step_refused_lease_fenced"): "infrastructure",
    guide.explain_failure("step_refused_service_unavailable"): "infrastructure",
    guide.explain_failure("step_refused_input_changed"): "platform_bookkeeping",
    guide.explain_failure("step_refused_record_missing"): "platform_bookkeeping",
    guide.explain_failure("step_refused_release_unavailable"): "platform_bookkeeping",
    guide.explain_failure("step_refused_request_invalid"): "platform_bookkeeping",
    guide.explain_failure("step_refused_intent_mismatch"): "platform_bookkeeping",
    guide.explain_failure("step_refused_settlement"): "platform_bookkeeping",
    guide.explain_failure("observed_class_unrecognized"): "platform_bookkeeping",
    guide.explain_failure("salad_workload_killed"): "unknown",
    guide.explain_failure("salad_runtime_failed"): "unknown",
    guide.explain_failure("salad_create_rejected"): "unknown",
    guide.explain_failure("salad_control_cancelled"): "unknown",
    guide.explain_failure("salad_stop_cause_unrecorded"): "unknown",
    guide.explain_failure("step_refused_conflict"): "unknown",
    guide.explain_failure("step_refused_unclassified"): "unknown",
}


@pytest.mark.parametrize("failure_class", FAILURE_CLASSES)
def test_a_failure_family_agrees_with_the_results_digest(failure_class):
    # The digest gives the catch-all ``step_refused`` no origin; its family names a platform step.
    expected = FAMILY_ORIGIN[guide.explain_failure(failure_class)]
    origin = failure_origin(failure_class)
    assert origin == ("unknown" if failure_class == "step_refused" else expected)


@pytest.mark.parametrize("reason", STOP_REASONS)
def test_every_stop_reason_is_explained(reason):
    found = guide.explain_stop_reason(reason)
    assert found.state in guide.STATES and found.state != "unknown"
    assert found.summary and "{" not in found.summary and found.next_step


def test_the_stop_reasons_tested_are_the_ones_in_the_table():
    for prefix, _ in guide.STOP_REASON_PREFIX:
        assert any(reason.startswith(prefix) for reason in STOP_REASONS), prefix


@pytest.mark.parametrize(
    ("reason", "fragment"),
    [
        ("stage_failed:train:undeclared_exit_code_exhausted", "own program exited"),
        ("stage_failed:train:metrics_incomplete:loss", "required metric"),
        ("stage_failed:train:holdout_spent:infra_container_killed", "held-out data"),
        ("stage_failed:train:prepare_refused:upload:Conflict", "(prepare_refused)"),
    ],
)
def test_a_stage_failure_reason_names_its_cause(reason, fragment):
    found = guide.explain_stop_reason(reason)
    assert found.summary.startswith("Stage train failed: ") and fragment in found.summary


def test_no_stop_reason_has_no_guide():
    assert guide.explain_stop_reason(None) is None
    assert guide.explain_stop_reason("") is None


# --- one scenario per state ----------------------------------------------------------------------

UNKNOWN_STAGES = view(
    stage("train", "blocked_unknown", attempt("unknown", "observed_unknown")),
    stage("eval", "pending"),
)
FAILED_STAGES = view(
    stage("train", "failed", attempt("failed_permanent", "undeclared_exit_code")),
    stage("eval", "skipped"),
)


@pytest.mark.parametrize(
    ("payload", "stages", "state", "headline", "step"),
    [
        (campaign("submitted"), None, "needs_you", "waiting for a person to approve", APPROVE),
        (
            campaign(
                waiting={
                    "state": "waiting",
                    "reason": "not_before",
                    "not_before": "2026-12-24T10:00:00Z",
                    "seconds_remaining": 93_900,
                }
            ),
            view(stage("train", "pending")),
            "waiting",
            "starts at 2026-12-24T10:00:00Z (in 1 d 2 h 5 min)",
            CANCEL,
        ),
        (campaign(), view(stage("train", "pending"), paused=True), "paused", "Paused:", RESUME),
        (
            campaign(pending_human_approval=[{"kind": "source_assessment", "stage_key": "train"}]),
            view(stage("train", "pending")),
            "needs_you",
            "1 stage(s) wait for a person",
            "Assess the source",
        ),
        (
            campaign(),
            view(stage("train", "succeeded"), stage("eval", "running", attempt("running"))),
            "running",
            "Running: 1/2 stages finished, 1 in flight.",
            f"tessera campaign logs --campaign-id {CID}",
        ),
        (campaign("paused_delegation_lapsed"), None, "needs_you", "lapsed", APPROVE),
        (campaign("blocked"), UNKNOWN_STAGES, "blocked", "Cannot continue", RECONCILE),
        (campaign("stopping"), None, "stopping", "Stopping", "Nothing to do"),
        (campaign("cancel_requested"), None, "stopping", "Cancel requested", "Nothing to do"),
        (
            campaign("succeeded"),
            None,
            "succeeded",
            "every stage succeeded",
            f"tessera campaign results --campaign-id {CID}",
        ),
        (campaign("failed"), FAILED_STAGES, "failed", "Finished with failures.", RERUN),
        (campaign("stopped"), None, "stopped", "Stopped before", RERUN),
        (
            campaign("cancelled"),
            None,
            "cancelled",
            "Cancelled.",
            f"tessera campaign get --campaign-id {CID}",
        ),
    ],
)
def test_each_state_has_its_headline_and_next_step(payload, stages, state, headline, step):
    summary = guide.summarize_campaign(payload, stages)
    assert summary["state"] == state
    assert headline in summary["headline"]
    assert step in steps_of(summary)
    text = check_text(summary)
    assert text.splitlines()[-1] == f"Full record: tessera campaign get --campaign-id {CID}"


@pytest.mark.parametrize(
    ("reason", "present", "absent"),
    [
        ("budget_overrun", CANCEL, "reconcile"),
        ("runner_error:ValueError", APPROVE, "resume"),
        ("stored_spec_unreadable", CANCEL, "approve"),
        ("estimated_overrun", RECONCILE, "approve"),
    ],
)
def test_a_block_names_only_what_can_clear_it(reason, present, absent):
    steps = steps_of(guide.summarize_campaign(campaign("blocked", stop_reason=reason), view()))
    assert present in steps and absent not in steps


def test_a_budget_overrun_never_offers_a_reconcile_even_with_an_unknown_attempt():
    payload = campaign("blocked", stop_reason="budget_overrun")
    assert "reconcile" not in steps_of(guide.summarize_campaign(payload, UNKNOWN_STAGES))


def test_an_unknown_attempt_is_said_to_be_unknown_and_its_reader_waits():
    summary = guide.summarize_campaign(campaign("blocked"), UNKNOWN_STAGES)
    assert summary["needs_you"] == [
        {
            "kind": "unknown_outcome",
            "stage_key": "train",
            "text": "Attempt 2 has an unknown outcome.",
        }
    ]
    train, evaluate = summary["stages"]
    assert "outcome is unknown" in train["text"] and "(observed_unknown)" in train["text"]
    assert "failed" not in train["text"] and "succeeded" not in train["text"]
    assert evaluate["text"] == "Waits for train."


@pytest.mark.parametrize("stop_reason", ["stage_failed:train:observed_unknown", None])
def test_a_settled_unknown_is_a_failure_that_can_be_run_again(stop_reason):
    settled = view(
        stage("train", "failed", attempt("failed_permanent", "observed_unknown")),
        stage("eval", "skipped"),
    )
    summary = guide.summarize_campaign(campaign("failed", stop_reason=stop_reason), settled)
    assert summary["state"] == "failed" and summary["needs_you"] == []
    assert RERUN in steps_of(summary)
    assert "has since been settled" in summary["reasons"][0]
    assert "has since been settled" in summary["stages"][0]["text"]
    said = json.dumps(summary)
    for wrong in ("reconcile", "Do not re-run", "outcome is unknown", "not known"):
        assert wrong not in said


# What an attempt's class is after its unknown outcome is settled: the class that the sweep writes
# for a retryable reconcile, or the one it had while it was unknown.
SETTLED_CLASSES = (
    "infra_reconciled_retryable",
    "missing_receipt",
    "missing_manifest",
    "observed_unknown",
)


@pytest.mark.parametrize("settled_cents", [0, 37])
@pytest.mark.parametrize("failure_class", SETTLED_CLASSES)
@pytest.mark.parametrize("status", ["cancelled", "failed", "stopped"])
def test_a_settled_attempt_is_not_open_whatever_its_class(status, failure_class, settled_cents):
    # A stage of a finished campaign keeps ``blocked_unknown`` when its attempt is settled later.
    latest = attempt("failed_permanent", failure_class, settled_cents=settled_cents)
    late = guide.summarize_campaign(
        campaign(status), view(stage("train", "blocked_unknown", latest))
    )
    assert late["needs_you"] == []
    said = json.dumps(late)
    for wrong in ("still held", "reconcile-", "Do not re-run", "outcome is unknown"):
        assert wrong not in said
    assert f"({failure_class})" in late["stages"][0]["text"]
    assert RERUN in late["stages"][0]["next_step"]
    assert "Needs you:" not in check_text(late)


@pytest.mark.parametrize("failure_class", SETTLED_CLASSES)
def test_an_ended_attempt_without_a_settlement_is_still_open(failure_class):
    latest = attempt("failed_permanent", failure_class, settled_cents=None)
    stages = view(stage("train", "blocked_unknown", latest))
    summary = guide.summarize_campaign(campaign("cancelled"), stages)
    assert [entry["kind"] for entry in summary["needs_you"]] == ["unknown_outcome"]
    assert "still held" in summary["needs_you"][0]["text"]
    # Both reconcile commands act on an attempt with status ``unknown`` only.
    said = json.dumps(summary)
    assert (
        guide._OWNER_SETTLES in summary["next_steps"] and "tessera campaign reconcile" not in said
    )


def test_the_campaign_rows_also_say_whether_an_attempt_is_settled():
    latest = attempt("failed_permanent", "infra_reconciled_retryable")
    for settled_cents, count in ((0, 0), (None, 1)):
        payload = campaign(
            "cancelled",
            stages=[{"stage_key": "train", "status": "blocked_unknown", "attempts_used": 2}],
            attempts=[{"stage_key": "train", **latest, "settled_cents": settled_cents}],
        )
        assert len(guide.summarize_campaign(payload)["needs_you"]) == count


def test_without_the_settlement_the_class_says_whether_an_unknown_is_still_open():
    late = view(stage("train", "blocked_unknown", attempt("failed_permanent", "observed_unknown")))
    settled = guide.summarize_campaign(campaign("cancelled"), late)["stages"][0]
    assert "has since been settled" in settled["text"] and "reconcile" not in settled["next_step"]
    still = guide.summarize_campaign(campaign("cancelled"), UNKNOWN_STAGES)["stages"][0]
    assert "outcome is unknown" in still["text"]
    assert GRANT_CHECK in still["next_step"]
    assert "reconcile-unclaimed-attempts" not in still["next_step"]


@pytest.mark.parametrize("status", ["blocked", "cancelled"])
@pytest.mark.parametrize("failure_class", ["missing_receipt", "missing_manifest"])
def test_an_open_unknown_is_said_to_be_unknown_whatever_its_class(status, failure_class):
    latest = attempt("unknown", failure_class, settled_cents=None)
    stages = view(stage("train", "blocked_unknown", latest))
    row = guide.summarize_campaign(campaign(status), stages)["stages"][0]
    assert "the outcome is unknown" in row["text"] and f"({failure_class})" in row["text"]
    assert "Do not re-run it until it is settled." in row["next_step"]
    assert "tessera campaign rerun" not in row["next_step"]


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("cancelled", "cancel: not needed"),
        ("cancelled", "budget_overrun"),
        ("cancelled", None),
        ("failed", "stage_failed:train:observed_unknown"),
        ("stopped", "stop_rule:train.loss"),
    ],
)
def test_a_finished_campaign_still_lists_an_open_unknown(status, reason):
    summary = guide.summarize_campaign(campaign(status, stop_reason=reason), UNKNOWN_STAGES)
    assert summary["state"] == status
    assert summary["needs_you"] == [
        {
            "kind": "unknown_outcome",
            "stage_key": "train",
            "text": "Attempt 2 still has an unknown outcome, and its budget is still held.",
        }
    ]
    assert summary["next_steps"][0] == "Do not re-run it until it is settled."
    assert GRANT_CHECK in summary["next_steps"][1]
    said = json.dumps(summary)
    # The server refuses the first for a finished campaign, and the record is not settled yet.
    assert "reconcile-unclaimed-attempts" not in said and "settled record" not in said
    assert "Needs you:" in check_text(summary)


def holdout_claim(key="train", status="spent"):
    return {"stage_key": key, "status": status, "close_reason": "stage_failed"}


@pytest.mark.parametrize(
    ("status", "reason", "failure_class", "claims"),
    [
        ("failed", "stage_failed:train:holdout_spent:infra_container_killed", None, []),
        ("failed", "stage_failed:train:holdout_spent:infra_container_killed", None, None),
        ("failed", "stage_failed:train:undeclared_exit_code", "undeclared_exit_code", None),
        ("failed", None, "infra_container_killed", None),
        ("failed", "stage_failed:other:step_failed", "exposure_unknown", None),
        ("stopped", "budget_refused:eval", "undeclared_exit_code", None),
        ("stopped", "stage_cancelled", "cancelled", None),
        ("stopped", None, "undeclared_exit_code", None),
    ],
)
def test_used_held_out_data_is_never_answered_with_a_rerun(status, reason, failure_class, claims):
    latest = attempt("failed_transient", failure_class or "infra_container_killed")
    stages = view(stage("train", "failed", latest), stage("eval", "skipped"))
    claims = [holdout_claim()] if claims is None else claims
    payload = campaign(status, stop_reason=reason, holdout_claims=claims)
    summary = guide.summarize_campaign(payload, stages)
    steps = steps_of(summary)
    assert "tessera campaign submit --project-id project_1" in steps
    assert "The same spec will be refused again." in steps
    assert "tessera campaign rerun" not in json.dumps(summary)
    assert "held-out data" in " ".join(summary["reasons"])
    check_text(summary)


@pytest.mark.parametrize(
    "failure_class", ["undeclared_exit_code", "route_deadline_reached", "metrics_incomplete"]
)
def test_with_used_held_out_data_only_a_spec_with_other_data_is_suggested(failure_class):
    stages = view(stage("train", "failed", attempt("failed_permanent", failure_class)))
    payload = campaign("failed", holdout_claims=[holdout_claim()])
    summary = guide.summarize_campaign(payload, stages)
    said = json.dumps(summary)
    assert "Use other held-out data in the spec, then submit it as a new campaign" in said
    assert "if the spec changes" not in said and "Change the spec" not in said
    assert "The held-out data of stage train was already used" in " ".join(summary["reasons"])
    unclaimed = json.dumps(guide.summarize_campaign(campaign("failed"), stages))
    assert "held-out" not in unclaimed


def test_a_stage_refused_claimed_data_stops_a_rerun_for_another_stage():
    stages = view(
        stage("train", "failed", attempt("failed_permanent", "undeclared_exit_code")),
        stage("eval", "failed", attempt("failed_permanent", "holdout_already_claimed")),
    )
    payload = campaign("failed", stop_reason="stage_failed:train:undeclared_exit_code")
    summary = guide.summarize_campaign(payload, stages)
    assert "tessera campaign rerun" not in json.dumps(summary)
    assert "Use other held-out data in the spec" in steps_of(summary)
    # The claim is not this campaign's, so it is not said that the stage used the data.
    assert summary["reasons"][-1] == (
        "Stage eval was refused held-out data that was already claimed, so a re-run that "
        "includes it is refused."
    )
    check_text(summary)


def test_held_out_data_of_a_stage_that_succeeded_does_not_stop_a_rerun():
    stages = view(
        stage("train", "succeeded", attempt("succeeded")),
        stage("eval", "failed", attempt("failed_permanent", "undeclared_exit_code")),
    )
    payload = campaign("failed", holdout_claims=[holdout_claim(status="scored")])
    summary = guide.summarize_campaign(payload, stages)
    assert RERUN in steps_of(summary) and "held-out" not in json.dumps(summary)


@pytest.mark.parametrize(
    "reason",
    [
        "estimated_overrun",
        "settlement_mismatch",
        "stage_failed:train:not_started",
        "stop_rule:a",
        None,
    ],
)
def test_a_block_that_its_reason_does_not_explain_says_so(reason):
    settled = view(stage("train", "failed", attempt("failed_permanent", "observed_unknown")))
    summary = guide.summarize_campaign(campaign("blocked", stop_reason=reason), settled)
    steps = steps_of(summary)
    assert summary["state"] == "blocked"
    assert guide._UNEXPLAINED_BLOCK.summary in summary["reasons"]
    assert "its outcome is unknown" not in " ".join(summary["reasons"])
    assert f"tessera campaign logs --campaign-id {CID}" in steps
    assert "needs a new approval" in steps and APPROVE in steps and CANCEL in steps
    assert "reconcile" not in steps


@pytest.mark.parametrize("reason", ["runner_error:ValueError", "budget_overrun", "cancel: no"])
def test_a_block_that_its_reason_explains_is_not_called_unexplained(reason):
    settled = view(stage("train", "failed", attempt("failed_permanent", "observed_unknown")))
    summary = guide.summarize_campaign(campaign("blocked", stop_reason=reason), settled)
    assert guide._UNEXPLAINED_BLOCK.summary not in summary["reasons"]


@pytest.mark.parametrize("reason", ["estimated_overrun", "settlement_mismatch"])
def test_a_cost_block_that_lifted_is_not_said_to_be_unknown(reason):
    stages = view(stage("train", "failed", attempt("failed_permanent", "observed_unknown")))
    summary = guide.summarize_campaign(campaign("failed", stop_reason=reason), stages)
    assert summary["reasons"] == [guide._COST_BLOCK_LIFTED]
    assert RERUN in steps_of(summary) and "reconcile" not in steps_of(summary)
    blocked = guide.summarize_campaign(campaign("blocked", stop_reason=reason), UNKNOWN_STAGES)
    assert "its outcome is unknown" in blocked["reasons"][0]


@pytest.mark.parametrize("failure_class", FAILURE_CLASSES)
@pytest.mark.parametrize("named", [True, False])
def test_a_finished_campaign_gets_no_in_flight_wording(failure_class, named):
    reason = f"stage_failed:train:{failure_class}" if named else None
    stages = view(stage("train", "failed", attempt("failed_permanent", failure_class)))
    summary = guide.summarize_campaign(campaign("failed", stop_reason=reason), stages)
    said = json.dumps(summary)
    for wrong in ("tried again", "retry policy", "Once the campaign has finished"):
        assert wrong not in said
    if failure_class in ("infra_container_killed", "not_started"):
        step = f"Re-run the stages that did not succeed (a person approves it): {RERUN}"
        assert step in summary["next_steps"]


@pytest.mark.parametrize("failure_class", ["quarantine_failed", "public_fetch_unreported"])
def test_a_record_that_failed_is_not_blamed_on_the_stage(failure_class):
    stages = view(stage("train", "failed", attempt("failed_permanent", failure_class)))
    summary = guide.summarize_campaign(campaign("failed"), stages)
    assert RERUN in steps_of(summary)
    assert "spec" not in steps_of(summary) and "safety check" not in json.dumps(summary)
    unsafe = view(stage("train", "failed", attempt("failed_permanent", "egress_violation")))
    steps = steps_of(guide.summarize_campaign(campaign("failed"), unsafe))
    assert "Do not re-run it unchanged." in steps


def test_only_stages_are_counted_as_stages():
    waits = [{"kind": "source_assessment", "stage_key": "train"}, {"kind": "campaign_reapproval"}]
    for pending, headline in (
        (waits, "Running, but 1 stage(s) wait for a person."),
        (waits[1:], "Running, but it waits for a person."),
    ):
        summary = guide.summarize_campaign(campaign(pending_human_approval=pending), view())
        assert summary["headline"] == headline


def test_a_blocked_campaign_says_that_it_is_also_paused():
    stages = {**UNKNOWN_STAGES, "paused": True}
    summary = guide.summarize_campaign(campaign("blocked"), stages)
    assert summary["state"] == "blocked" and "It is also paused." in summary["reasons"]
    plain = guide.summarize_campaign(campaign("blocked"), UNKNOWN_STAGES)
    assert "It is also paused." not in plain["reasons"]


def test_a_held_record_names_the_exact_replay():
    held = {"step": "resolve_attempt", "held_class": "storeerror", "needs_operator": True}
    stages = view(stage("train", "running", attempt("exited", bookkeeping_held=[held])))
    summary = guide.summarize_campaign(campaign(), stages)
    assert summary["state"] == "needs_you"
    assert summary["needs_you"][0]["text"].endswith(guide.HELD_CODE["store_error"].summary)
    assert (
        f"tessera campaign replay-bookkeeping --campaign-id {CID} --stage-key train --attempt 2"
    ) in steps_of(summary)
    held["needs_operator"] = False  # the runner still replays it by itself
    assert guide.summarize_campaign(campaign(), stages)["state"] == "running"


def test_a_past_wait_is_not_reported_as_a_current_one():
    waits = [
        {"reason": "slot", "count": 1, "last_at": "2026-12-23T09:00:00Z"},
        {"reason": "paused", "count": 1, "last_at": "2026-12-23T10:00:00Z"},
        {"reason": "operator_config_stale", "count": 1, "last_at": "2026-12-23T10:01:00Z"},
    ]

    def text(status, latest, **extra):
        stages = view(stage("train", status, latest, waiting=waits, **extra))
        return guide.summarize_campaign(campaign(), stages)["stages"][0]["text"]

    assert "Last recorded wait: no provider slot is free" in text("pending", None)
    assert "wait" not in text("running", attempt("running"))
    held = text("pending", None, operator_holds=[{"kind": "operator_config_stale"}])
    assert held == "Held: an operator config file changed or cannot be read."


def test_without_the_stage_status_read_the_campaign_rows_are_used():
    payload = campaign(
        "failed",
        stop_reason=METRICS_MISSED,
        spec=metrics_spec(),
        stages=[{"stage_key": "train", "status": "failed", "attempts_used": 2}],
        attempts=[
            {"stage_key": "train", **attempt("failed_permanent", "metrics_incomplete", 2)},
            {"stage_key": "train", **attempt("failed_transient", "not_started", 1)},
        ],
    )
    summary = guide.summarize_campaign(payload)
    assert summary["as_of"] is None
    assert summary["stages"][0]["text"].startswith("Attempt 2: it ran cleanly")
    assert "re-measure --campaign-id " + CID + " --stage-key train --attempt 2" in steps_of(summary)


def test_a_long_command_is_wrapped_so_that_it_can_be_copied():
    text = check_text(guide.summarize_campaign(campaign("submitted")))
    assert APPROVE in " ".join(text.replace("\\\n", " ").split())


# --- no step that the server would refuse --------------------------------------------------------

METRICS_MISSED = "stage_failed:train:metrics_incomplete"
REMEASURE = "tessera campaign re-measure"
SUBMIT = "tessera campaign submit --project-id project_1"
NAMES = {"evaluation": {"holdout": {"input": "private_input"}}, "roles": ["private_role"]}


def metrics_spec(paths=("private.json",), train=None, evaluate=None, last=None):
    """train -> eval -> last, with extra fields of each stage."""
    metrics = [{"name": f"m{n}", "path": path} for n, path in enumerate(paths)]
    return {
        "version": 2,
        "stages": [
            {"key": "train", "inputs": [], "metrics": metrics, **(train or {})},
            {"key": "eval", "inputs": [{"kind": "stage", "stage": "train"}], **(evaluate or {})},
            {"key": "last", "inputs": [{"kind": "stage", "stage": "eval"}], **(last or {})},
        ],
    }


def missed_metrics(*others, status="failed", reason=METRICS_MISSED, spec=None, **extra):
    train = stage("train", "failed", attempt("failed_permanent", "metrics_incomplete"))
    others = others or (stage("eval", "skipped"), stage("last", "skipped"))
    payload = campaign(status, stop_reason=reason, spec=spec or metrics_spec(), **extra)
    return guide.summarize_campaign(payload, view(train, *others))


@pytest.mark.parametrize("reason", [METRICS_MISSED, METRICS_MISSED + ":loss"])
def test_re_measure_is_offered_for_an_ordinary_stage(reason):
    summary = missed_metrics(reason=reason, spec=metrics_spec(("a.json", "a.json")))
    for steps in (steps_of(summary), summary["stages"][0]["next_step"]):
        assert f"{REMEASURE} --campaign-id {CID} --stage-key train --attempt 2" in steps
        assert "Otherwise fix the metrics output." in steps


REFUSED_REMEASURE = {
    **{f"own {k}": {"spec": metrics_spec(train={k: v})} for k, v in NAMES.items()},
    **{f"reader {k}": {"spec": metrics_spec(evaluate={k: v})} for k, v in NAMES.items()},
    **{f"far reader {k}": {"spec": metrics_spec(last={k: v})} for k, v in NAMES.items()},
    "own claim": {"holdout_claims": [holdout_claim()]},
    "reader claim": {"holdout_claims": [holdout_claim("last")]},
    "two metrics files": {"spec": metrics_spec(("a.json", "b.json"))},
    "no metrics": {"spec": metrics_spec(())},
    "campaign goes on": {"status": "running", "reason": None},
    "campaign was cancelled": {"status": "cancelled", "reason": "cancel: no"},
    "another stage's reason": {"reason": "stage_failed:other:step_failed"},
    "no reason": {"reason": None},
}


@pytest.mark.parametrize("case", REFUSED_REMEASURE)
def test_re_measure_is_not_offered_where_the_server_refuses_it(case):
    summary = missed_metrics(**REFUSED_REMEASURE[case])
    said = json.dumps(summary)
    assert REMEASURE not in said and "Otherwise" not in said
    assert "ix the metrics output." in summary["stages"][0]["next_step"]
    assert "private" not in said and "private" not in check_text(summary)


@pytest.mark.parametrize(
    "other",
    [
        stage("eval", "failed", attempt("failed_permanent", "step_refused")),
        stage("eval", "cancelled"),
        stage("eval", "skipped", attempt("cancelled")),
        stage("unrelated", "skipped"),
    ],
)
def test_re_measure_is_not_offered_when_another_stage_also_fell_out(other):
    assert REMEASURE not in json.dumps(missed_metrics(other))


def test_a_project_page_never_names_re_measure():
    page = {"campaigns": [{**campaign("failed", stop_reason=METRICS_MISSED), "spec": None}]}
    assert REMEASURE not in json.dumps(guide.summarize_listing(page))


def exposure_spec(cap=100, version=2, **extra):
    spec = metrics_spec(train={"max_exposure_cents": 60}, evaluate={"max_exposure_cents": 20})
    return {**spec, "version": version, "budget_cap_cents": cap, **extra}


@pytest.mark.parametrize(
    ("extra", "offered"),
    [
        ({"settled_cents": 20}, True),  # 80 are left and 80 are needed
        ({"settled_cents": 21}, False),
        ({"settled_cents": 0, "rerun_tree": {"remaining_cents": 79}}, False),
        ({"settled_cents": 90, "rerun_tree": {"remaining_cents": 80}}, True),
        ({"settled_cents": 0, "rerun_tree": {"remaining_cents": 90, "truncated": True}}, False),
        ({"settled_cents": 90, "rerun_tree": {"withheld": "not yours"}}, True),  # not known
    ],
)
@pytest.mark.parametrize("failure_class", ["undeclared_exit_code", "budget_refused"])
def test_a_rerun_is_offered_only_within_what_is_left_of_the_cap(extra, offered, failure_class):
    stages = view(
        stage("train", "failed", attempt("failed_permanent", failure_class)),
        stage("eval", "skipped"),
    )
    summary = guide.summarize_campaign(campaign("failed", spec=exposure_spec(), **extra), stages)
    for steps in (steps_of(summary), summary["stages"][0]["next_step"]):
        assert (RERUN in steps) is offered
        assert ("does not cover a re-run" in steps) is not offered and SUBMIT in steps


OLDER, NEWER = "campaign_" + "b" * 32, "campaign_" + "c" * 32
ALREADY = "It has already been re-run. Read the newest re-run: tessera campaign status "
HOLDS = "Another re-run holds the budget"


def lost_stages(failure_class="undeclared_exit_code"):
    failed = stage("train", "failed", attempt("failed_permanent", failure_class))
    return view(failed, stage("eval", "skipped"))


def member(campaign_id, status, committed):
    return {"campaign_id": campaign_id, "status": status, "committed_cents": committed}


def rerun_link(campaign_id, stages=("train", "eval")):
    return {"campaign_id": campaign_id, "mode": "failed_stages", "retried_stages": list(stages)}


def tree(remaining, *members):
    return {"remaining_cents": remaining, "members": list(members), "truncated": False}


def no_second_campaign(summary):
    said = json.dumps(summary)
    assert "tessera campaign rerun" not in said
    assert "submit the spec again" not in said and "does not cover a re-run" not in said


@pytest.mark.parametrize("status", ["failed", "stopped", "cancelled"])
@pytest.mark.parametrize(
    ("newest", "remaining"),
    [("submitted", 0), ("running", 0), ("succeeded", 85), ("failed", 85)],
)
def test_a_campaign_that_was_rerun_points_to_its_newest_rerun(status, newest, remaining):
    payload = campaign(
        status,
        spec=exposure_spec(),
        settled_cents=5,
        reruns=[rerun_link(OLDER), rerun_link(NEWER)],
        rerun_tree=tree(
            remaining,
            member(CID, status, 5),
            member(OLDER, "failed", 5),
            member(NEWER, newest, 95 - remaining),
        ),
    )
    summary = guide.summarize_campaign(payload, lost_stages())
    pointer = f"{ALREADY}--campaign-id {NEWER}"
    assert summary["next_steps"].count(pointer) == 1
    assert pointer in summary["stages"][0]["next_step"].split("\n")
    assert OLDER not in json.dumps(summary) and HOLDS not in json.dumps(summary)
    no_second_campaign(summary)
    check_text(summary)


@pytest.mark.parametrize(
    "extra",
    [
        {"rerun_tree": {"withheld": "not yours"}},
        {"spec": exposure_spec(version=1)},
        {"holdout_claims": [holdout_claim()]},
    ],
)
def test_an_earlier_rerun_comes_before_every_other_reason(extra):
    payload = {**campaign("failed", spec=exposure_spec(), reruns=[rerun_link(NEWER)]), **extra}
    summary = guide.summarize_campaign(payload, lost_stages())
    assert f"{ALREADY}--campaign-id {NEWER}" in summary["next_steps"]
    no_second_campaign(summary)


def test_an_earlier_rerun_is_named_where_the_steps_have_no_rerun():
    payload = campaign("failed", spec=exposure_spec(), reruns=[rerun_link(NEWER)])
    summary = guide.summarize_campaign(payload, lost_stages("route_deadline_reached"))
    assert summary["next_steps"][0] == f"{ALREADY}--campaign-id {NEWER}"


@pytest.mark.parametrize("bad", [None, 7, "", "x y", "{revision}", "a" * 81, "/home/example", []])
def test_a_malformed_rerun_id_is_not_echoed(bad):
    # The last entry is the newest; an older id is not given in its place.
    links = [rerun_link(OLDER), rerun_link(bad)]
    payload = campaign("failed", spec=exposure_spec(), reruns=links)
    summary = guide.summarize_campaign(payload, lost_stages())
    assert f"{ALREADY}--campaign-id <rerun-id>" in summary["next_steps"]
    assert OLDER not in json.dumps(summary)
    no_second_campaign(summary)
    held = tree(0, member(CID, "failed", 5), member(bad, "running", 95))
    payload = campaign("failed", spec=exposure_spec(), rerun_tree=held)
    summary = guide.summarize_campaign(payload, lost_stages())
    assert HOLDS in steps_of(summary)
    assert steps_of(summary).endswith("tessera campaign status --campaign-id <rerun-id>")
    check_text(summary)


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("sibling", ["submitted", "running", "blocked", "cancel_requested"])
def test_a_sibling_that_holds_the_budget_is_waited_for(sibling, version):
    held = tree(0, member(OLDER, "failed", 5), member(CID, "failed", 5), member(NEWER, sibling, 90))
    payload = campaign("failed", spec=exposure_spec(version=version), rerun_tree=held)
    summary = guide.summarize_campaign(payload, lost_stages())
    for steps in (steps_of(summary), summary["stages"][0]["next_step"]):
        assert HOLDS in steps and "Wait for it to finish, or cancel it" in steps
        assert f"tessera campaign status --campaign-id {NEWER}" in steps
    assert ALREADY not in json.dumps(summary)
    no_second_campaign(summary)
    check_text(summary)


def test_without_an_unfinished_sibling_the_budget_is_gone():
    spent = tree(
        0, member(OLDER, "failed", 5), member(CID, "failed", 5), member(NEWER, "failed", 90)
    )
    payload = campaign("failed", spec=exposure_spec(), rerun_tree=spent)
    steps = steps_of(guide.summarize_campaign(payload, lost_stages()))
    assert "does not cover a re-run; submit the spec again" in steps and HOLDS not in steps


def test_a_sibling_that_leaves_enough_budget_does_not_stop_a_rerun():
    held = tree(80, member(CID, "failed", 5), member(NEWER, "running", 15))
    payload = campaign("failed", spec=exposure_spec(), rerun_tree=held)
    steps = steps_of(guide.summarize_campaign(payload, lost_stages()))
    assert RERUN in steps and HOLDS not in steps


@pytest.mark.parametrize("bad", [None, 7, "x", ["a"], [None], {"members": 3}, {"members": [{}]}])
def test_a_malformed_lineage_never_raises(bad):
    payload = campaign("failed", spec=exposure_spec(), reruns=bad, rerun_tree=bad)
    check_text(guide.summarize_campaign(payload, lost_stages()))


def test_a_spec_whose_held_out_data_was_opened_is_not_submitted_unchanged():
    stages = view(
        stage("train", "succeeded", attempt("succeeded")),
        stage("eval", "failed", attempt("failed_permanent", "step_refused")),
    )
    claims = [holdout_claim(status="scored")]
    payload = campaign("failed", spec=exposure_spec(cap=25), holdout_claims=claims)
    steps = steps_of(guide.summarize_campaign(payload, stages))
    assert "does not cover a re-run; use other held-out data in the spec, then submit it" in steps
    assert "submit the spec again" not in steps
    unclaimed = guide.summarize_campaign({**payload, "holdout_claims": []}, stages)
    assert "does not cover a re-run; submit the spec again" in steps_of(unclaimed)


@pytest.mark.parametrize("status", ["running", "failed", "stopped"])
def test_a_first_version_spec_is_submitted_again_not_rerun(status):
    stages = view(stage("train", "failed", attempt("failed_permanent", "step_refused")))
    summary = guide.summarize_campaign(campaign(status, spec=exposure_spec(version=1)), stages)
    assert "tessera campaign rerun" not in json.dumps(summary)
    assert SUBMIT in summary["stages"][0]["next_step"]


@pytest.mark.parametrize("reason", ["stop_rule:eval.loss", "estimated_overrun"])
def test_a_stopped_campaign_with_nothing_to_rerun_names_its_results(reason):
    stages = view(*(stage(key, "succeeded", attempt("succeeded")) for key in ("train", "eval")))
    summary = guide.summarize_campaign(campaign("stopped", stop_reason=reason), stages)
    assert summary["headline"] == "Stopped after its last stage; every stage succeeded."
    assert "tessera campaign rerun" not in json.dumps(summary)
    assert f"tessera campaign results --campaign-id {CID}" in steps_of(summary)


@pytest.mark.parametrize("failure_class", FAILURE_CLASSES)
def test_no_rerun_is_offered_without_its_wait_while_a_campaign_goes_on(failure_class):
    stages = view(stage("train", "failed", attempt("failed_permanent", failure_class)))
    step = guide.summarize_campaign(campaign(), stages)["stages"][0]["next_step"]
    for line in step.split("\n"):
        assert "tessera campaign rerun" not in line or "Once the campaign has finished" in line


def test_used_held_out_data_stops_a_later_rerun_too():
    stages = view(stage("train", "failed", attempt("failed_permanent", "step_refused")))
    summary = guide.summarize_campaign(campaign(holdout_claims=[holdout_claim()]), stages)
    assert "tessera campaign rerun" not in summary["stages"][0]["next_step"]
    # A claim of a stage that still runs may yet be scored.
    going = view(*stages["stages"], stage("eval", "running", attempt("running")))
    summary = guide.summarize_campaign(campaign(holdout_claims=[holdout_claim("eval")]), going)
    assert "tessera campaign rerun" in summary["stages"][0]["next_step"]


@pytest.mark.parametrize("status", ["blocked", "running", "cancelled"])
@pytest.mark.parametrize(
    ("latest", "step"),
    [
        (attempt("unknown", "observed_unknown", phase=None), "_OWNER_SETTLES"),
        (attempt("failed_permanent", "step_refused", settled_cents=None), "_OWNER_SETTLES"),
        (attempt("unknown", None, grant={"status": "reconciled"}, phase="unknown"), "_SETTLING"),
    ],
)
def test_a_reconcile_is_named_only_where_it_can_be_accepted(status, latest, step):
    stages = view(stage("train", "blocked_unknown", latest))
    for reason in (None, "estimated_overrun"):
        summary = guide.summarize_campaign(campaign(status, stop_reason=reason), stages)
        assert "tessera campaign reconcile" not in json.dumps(summary)
        assert getattr(guide, step) in summary["next_steps"]
        assert getattr(guide, step) in summary["stages"][0]["next_step"]


def test_an_open_unknown_on_salad_still_names_the_reconcile():
    latest = attempt("unknown", "observed_unknown", phase="unknown", grant={"status": "active"})
    summary = guide.summarize_campaign(
        campaign("blocked"), view(stage("train", "blocked_unknown", latest))
    )
    assert RECONCILE in steps_of(summary) and GRANT_CHECK in steps_of(summary)


@pytest.mark.parametrize("reason", ["budget_overrun", "cancel: no"])
def test_a_stage_names_no_reconcile_when_only_a_cancel_counts(reason):
    summary = guide.summarize_campaign(campaign("blocked", stop_reason=reason), UNKNOWN_STAGES)
    assert "tessera campaign reconcile" not in json.dumps(summary)
    assert "cancel" in summary["stages"][0]["next_step"]


def lapsed(as_of, updated_at="2026-12-20T00:00:00Z"):
    payload = campaign(
        "paused_delegation_lapsed",
        spec={**metrics_spec(), "deadline_seconds": 86_400},
        approvals=[
            {"approved_at": "2026-12-21T09:00:00Z"},
            {"approved_at": "2026-12-20T09:00:00.5Z"},
        ],
        pending_human_approval=[{"kind": "campaign_reapproval"}],
        updated_at=updated_at,
    )
    return guide.summarize_campaign(payload, {**view(), "as_of": as_of})


def test_a_lapsed_campaign_past_its_deadline_is_not_approved_again():
    for late in (lapsed("2026-12-21T09:00:01Z"), lapsed(None, "2026-12-21T09:00:01Z")):
        assert "tessera campaign approve" not in json.dumps(late)
        assert CANCEL in steps_of(late) and SUBMIT in steps_of(late)
        assert "deadline has passed" in late["needs_you"][0]["text"]
    assert APPROVE in steps_of(lapsed("2026-12-21T09:00:00Z"))


def test_an_approval_that_would_end_before_the_start_is_put_off():
    def steps(start):
        spec = {**metrics_spec(), "deadline_seconds": 86_400, "not_before": start}
        return steps_of(guide.summarize_campaign(campaign("submitted", spec=spec), view()))

    assert "Approve it nearer to its start: " + APPROVE in steps("2026-12-24T10:02:11Z")
    assert "nearer to its start" not in steps("2026-12-24T10:02:10Z")


def test_a_spec_that_asks_for_a_preflight_names_it_before_the_approval():
    spec = {**metrics_spec(), "preflight": {"budget_cap_cents": 5}}
    first, second = guide.summarize_campaign(campaign("submitted", spec=spec))["next_steps"]
    assert f"tessera campaign preflight-spec --campaign-id {CID}" in first and APPROVE in second


# --- hostile and malformed input -----------------------------------------------------------------

BAD = (None, 7, True, 1.5, "x y", "", [], ["a"], {}, {"a": 1}, 2**70)


@pytest.mark.parametrize("bad", BAD)
def test_malformed_payloads_never_raise(bad):
    for payload in (bad, {}, {"status": bad}, {**campaign(), "spec": bad, "stages": bad}):
        check_text(guide.summarize_campaign(payload, bad))
    broken = [dict.fromkeys(campaign(), bad), *({**campaign(), key: bad} for key in campaign())]
    latest = attempt("unknown", "observed_unknown")
    rows = [
        *({**stage("train", "pending", latest), key: bad} for key in stage("train", "pending")),
        *(stage("train", "blocked_unknown", {**latest, key: bad}) for key in latest),
        stage("train", "pending", waiting=[{"reason": bad, "last_at": bad}]),
        stage("train", "pending", operator_holds=[{"kind": bad}]),
        stage("train", "exited", attempt("exited", bookkeeping_held=[{"needs_operator": True}])),
        bad,
    ]
    for payload in broken:
        check_text(guide.summarize_campaign(payload, view(*rows)))
    check_text(guide.summarize_listing(bad))
    check_text(guide.summarize_listing({"campaigns": bad}))
    guide.explain_failure(bad)
    guide.explain_stop_reason(bad)
    guide.explain_refusal(500, bad)


def test_unknown_codes_fall_back_and_only_safe_ones_are_echoed():
    summary = guide.summarize_campaign(campaign("brand_new"))
    assert summary["state"] == "unknown"
    assert summary["headline"] == "State brand_new is not described by this version."
    assert f"tessera campaign get --campaign-id {CID}" in steps_of(summary)
    assert guide.WITHHELD in guide.explain_failure("see /home/example").summary


def test_a_huge_payload_gives_bounded_text():
    rows = [
        stage(f"s{n}", "blocked_unknown", attempt("unknown", "observed_unknown"))
        for n in range(10_000)
    ]
    text = check_text(guide.summarize_campaign(campaign("blocked"), view(*rows)))
    assert "... 9960 more" in text
    assert len(text.splitlines()) < 300


@pytest.mark.parametrize("prefix", ["cancel: ", "", "stage_failed:", "stage_failed:train:"])
def test_free_text_and_secrets_never_reach_the_summary(prefix):
    secret = "tok_" + "SECRET0123456789"
    payload = campaign(
        "failed",
        stop_reason=f"{prefix}{secret} in /home/example/key",
        submitted_by_principal_id="principal_secret",
        attempts=[{"stage_key": "train", "failure_detail": secret}],
        stages=[{"stage_key": "train", "status": "failed"}],
    )
    summary = guide.summarize_campaign(payload)
    for text in (json.dumps(summary), check_text(summary)):
        for private in (secret, "/home", "principal_secret", "private name"):
            assert private not in text


# --- the project listing -------------------------------------------------------------------------


def test_the_listing_is_one_line_per_campaign():
    page = {"campaigns": [campaign("submitted"), campaign(), campaign("blocked")]}
    summary = guide.summarize_listing(page)
    assert [entry["state"] for entry in summary["campaigns"]] == ["needs_you", "running", "blocked"]
    lines = check_text(summary).splitlines()
    assert len(lines) == 3 and all(line.startswith(CID) for line in lines)
    assert guide.render_text(guide.summarize_listing({})) == "No campaigns on this page."


# --- emit ----------------------------------------------------------------------------------------


class Transport:
    """Answers each path from a table and records what was asked."""

    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def __call__(self, method, path, body=None, key=None):
        self.calls.append((method, path))
        answer = self.answers[path]
        if isinstance(answer, Exception):
            raise answer
        return answer


READ, STAGES = f"/campaigns/{CID}", f"/campaigns/{CID}/stage-status"


def emitted(answers, **options):
    arguments = {"campaign_id": CID, "project_id": None, "offset": 0, "limit": 50}
    transport, stream = Transport(answers), io.StringIO()
    guide.emit(transport, Namespace(**{**arguments, "summary": "text", **options}), stream)
    return transport, stream.getvalue()


def test_emit_reads_twice_and_prints_the_text():
    transport, text = emitted({READ: (200, campaign("blocked")), STAGES: (200, UNKNOWN_STAGES)})
    assert transport.calls == [("GET", READ), ("GET", STAGES)]
    expected = guide.summarize_campaign(campaign("blocked"), UNKNOWN_STAGES)
    assert text == guide.render_text(expected) + "\n"


def test_emit_json_is_the_summary_on_one_line():
    answers = {READ: (200, campaign("blocked")), STAGES: (200, UNKNOWN_STAGES)}
    _, text = emitted(answers, summary="json")
    assert text.count("\n") == 1
    assert json.loads(text) == guide.summarize_campaign(campaign("blocked"), UNKNOWN_STAGES)


def test_emit_gives_one_hint_for_a_refused_campaign_read():
    transport, text = emitted({READ: (404, {"detail": "secret detail"})})
    assert transport.calls == [("GET", READ)]
    assert text.count("\n") == 1 and "tessera campaign list" in text
    assert "secret detail" not in text
    assert "--owner-header" in emitted({READ: (403, None)})[1]
    assert emitted({READ: (500, None)})[1] == ""


def test_emit_still_summarizes_when_only_the_stage_read_is_refused():
    _, text = emitted({READ: (200, campaign("submitted")), STAGES: (403, None)})
    assert text == guide.render_text(guide.summarize_campaign(campaign("submitted"))) + "\n"


def test_emit_lists_a_project():
    path = "/projects/project_1/campaigns?offset=5&limit=10"
    transport, text = emitted(
        {path: (200, {"campaigns": [campaign("submitted")]})},
        campaign_id=None,
        project_id="project_1",
        offset=5,
        limit=10,
    )
    assert transport.calls == [("GET", path)]
    assert text.startswith(f"{CID}  NEEDS_YOU  ") and text.count("\n") == 1


def test_every_summary_fault_is_one_line(monkeypatch):
    timeout = ReviewError("private detail", kind="timeout", retryable=True)
    line = "status summary unavailable (timeout)\n"
    assert emitted({READ: timeout})[1] == line
    assert emitted({READ: (200, campaign()), STAGES: timeout})[1] == line
    unnamed = emitted({READ: ReviewError("private detail")})[1]
    assert unnamed == "status summary unavailable (ReviewError)\n"

    def broken(*_):
        raise KeyError("private detail")

    monkeypatch.setattr(guide, "summarize_campaign", broken)
    _, text = emitted({READ: (200, campaign()), STAGES: (200, view())})
    assert text == "status summary unavailable (KeyError)\n"
