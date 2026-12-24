"""Plain-English reading of a campaign's recorded state, and the next step for an operator.

Pure functions over the payloads of ``GET /campaigns/{id}``, ``GET /campaigns/{id}/stage-status``
and ``GET /projects/{id}/campaigns``. Nothing here opens the store, writes, or decides anything:
the server's codes stay the record, and each sentence only says what its code is known to mean.

Payloads are read defensively. A missing key, a null or a wrong type is treated as absent, and a
code this version does not know gets the ``unknown`` guide. Only short codes and keys are echoed;
spec content, principals, paths, reasons people typed and failure details never are.

``Guide.next_step`` holds one step per line. A line that contains ``tessera ...`` ends with that
command; ``{campaign_id}`` and the like are filled from the payload, and ``<...>`` is for the
operator to fill.
"""

from __future__ import annotations

import contextlib
import json
import re
import textwrap
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote, urlencode

WIDTH = 100
MAX_STAGE_LINES = 40
MAX_LIST_LINES = 12
MAX_CAMPAIGN_LINES = 200
WITHHELD = "(detail withheld)"

STATES = (
    "needs_you",
    "waiting",
    "running",
    "paused",
    "blocked",
    "stopping",
    "succeeded",
    "failed",
    "stopped",
    "cancelled",
    "unknown",
)

_ECHO = re.compile(r"[A-Za-z0-9_.:-]{1,80}")
_IDENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}")
_STAGE_KEY = re.compile(r"[a-z][a-z0-9_-]{0,31}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Guide:
    state: str  # one of STATES
    summary: str  # one plain sentence
    next_step: str  # one step per line; a line may end with a command template


_NOTHING = "Nothing to do."
_GET = "tessera campaign get --campaign-id {campaign_id}"
_APPROVE = (
    "tessera campaign approve --campaign-id {campaign_id} --expected-spec-digest {spec_digest}"
)
_CANCEL = (
    "tessera campaign cancel --campaign-id {campaign_id} --expected-revision {revision} "
    '--reason "..." --idempotency-key <new-key>'
)
_LOGS = "tessera campaign logs --campaign-id {campaign_id}"
_LIMITS = "tessera campaign limits --campaign-id {campaign_id}"
_RESULTS = "tessera campaign results --campaign-id {campaign_id}"
_RERUN = "tessera campaign rerun --campaign-id {campaign_id}"
_RERUN_VERB = "tessera campaign rerun "
_REMEASURE_VERB = "tessera campaign re-measure "
_RESUME = 'tessera campaign resume --campaign-id {campaign_id} --reason "..."'
_REPLAY = (
    "tessera campaign replay-bookkeeping --campaign-id {campaign_id} --stage-key {stage_key} "
    '--attempt {attempt} --reason "..." --idempotency-key <new-key>'
)
_REMEASURE = (
    "tessera campaign re-measure --campaign-id {campaign_id} --stage-key {stage_key} "
    '--attempt {attempt} --artifact-sha256 <sha256> --reason "..." --idempotency-key <new-key>'
)
_SUBMIT = (
    "tessera campaign submit --project-id {project_id} --spec <spec.json> "
    "--idempotency-key <new-key>"
)

_READ_LOGS = f"Read what happened: {_LOGS}"
_OR_CANCEL = f"Or give up on the campaign: {_CANCEL}"
# While a campaign goes on, a re-run has to wait for its end; ``_after_the_end`` drops the wait.
_ONCE_FINISHED = "Once the campaign has finished, re-run it"
_RERUN_FINISHED = f"{_ONCE_FINISHED} (a person approves it): {_RERUN}"
_NEW_SPEC = f"Change the spec, then submit it as a new campaign: {_SUBMIT}"
_NEW_DATA = f"Use other held-out data in the spec, then submit it as a new campaign: {_SUBMIT}"
_IF_SPEC_CHANGES = f"; if the spec changes, submit it as a new campaign: {_SUBMIT}"
_GRANT_CHECK = (
    "tessera campaign reconcile-retryable --grant-id <grant-id> "
    "--expected-revision <grant-revision> --idempotency-key <new-key> --dry-run"
)
_RECONCILE = (
    "Check which unknown attempts can be released at no charge (changes nothing): "
    "tessera campaign reconcile-unclaimed-attempts --campaign-id {campaign_id} --dry-run\n"
    "If it lists one as reconcilable, run it again without --dry-run.\n"
    f"If it refuses, check the attempt's grant (settles nothing): {_GRANT_CHECK}"
)
# Both commands act only on an attempt that is still ``unknown``, ran on Salad and has an
# unresolved grant. For any other open outcome one of these two stands in their place.
_OWNER_SETTLES = (
    "The reconcile commands refuse this attempt; the owner settles its grant over the control "
    'API: see "Settle an unknown outcome" in docs/campaign-status.md.'
)
_SETTLING = (
    "Nothing to do; its grant is reconciled, and the control service records the settlement."
)
# ``reconcile-unclaimed-attempts`` is refused for a finished campaign; the grant stays open.
_RECONCILE_FINISHED = (
    f"If the attempt ran on Salad, check its grant (settles nothing): {_GRANT_CHECK}\n"
    "If the check accepts it, run it again without --dry-run and with another new key."
)


def _unknown(value: Any = None) -> Guide:
    return Guide(
        "unknown",
        f"State {_echo(value) or 'missing'} is not described by this version.",
        f"Read the full record: {_GET}",
    )


CAMPAIGN_STATUS: dict[str, Guide] = {
    "submitted": Guide(
        "needs_you",
        "Submitted and waiting for a person to approve its spec.",
        f"Read the spec, then approve it (its --help lists the review options): {_APPROVE}",
    ),
    "running": Guide("running", "Running.", f"Nothing to do. Details: {_LOGS}"),
    "paused_delegation_lapsed": Guide(
        "needs_you",
        "Paused because the approval or delegation behind it lapsed.",
        f"Approve it again: {_APPROVE}",
    ),
    "stopping": Guide(
        "stopping",
        "Stopping: attempts in flight are being ended and settled.",
        "Nothing to do; check again shortly.",
    ),
    "cancel_requested": Guide(
        "stopping",
        "Cancel requested: attempts in flight are being ended and settled.",
        "Nothing to do; check again shortly.",
    ),
    # ``resume`` does not lift a block (it is refused): the runner lifts it by itself once no
    # attempt is unknown, and after a runner-error block only when a person has re-approved.
    "blocked": Guide(
        "blocked",
        "Cannot continue without an operator.",
        f"{_READ_LOGS}\n{_RECONCILE}\n{_OR_CANCEL}",
    ),
    "succeeded": Guide(
        "succeeded",
        "Finished: every stage succeeded.",
        f"Read the results: {_RESULTS}\n"
        "Read the write-up: tessera campaign report --campaign-id {campaign_id}",
    ),
    "failed": Guide(
        "failed",
        "Finished with failures.",
        f"{_READ_LOGS}\nRe-run the stages that did not succeed (a person approves it): {_RERUN}",
    ),
    "stopped": Guide(
        "stopped",
        "Stopped before every stage ran.",
        f"Read what finished: {_RESULTS}\n"
        f"To continue, re-run the stages that did not succeed (a person approves it): {_RERUN}",
    ),
    "cancelled": Guide(
        "cancelled",
        "Cancelled.",
        # Not ``receipt``: a campaign cancelled before its approval has none.
        f"Read the full record: {_GET}",
    ),
}
# Tuples, not sets: a status of a wrong (unhashable) type is then simply not in them.
_FINISHED_CAMPAIGN = ("succeeded", "failed", "stopped", "cancelled")

STAGE_STATUS: dict[str, Guide] = {
    "pending": Guide("waiting", "Has not started.", _NOTHING),
    "preparing": Guide("running", "Is being prepared.", _NOTHING),
    "running": Guide("running", "Is running.", _NOTHING),
    "succeeded": Guide("succeeded", "Succeeded.", _NOTHING),
    "failed": Guide("failed", "Failed.", f"{_READ_LOGS}\n{_RERUN_FINISHED}"),
    "refused_budget": Guide(
        "failed",
        "Was refused before it started: the budget did not allow it.",
        f"{_ONCE_FINISHED} within what is left of the cap: {_RERUN}",
    ),
    "blocked_unknown": Guide(
        "blocked", "Is held: the outcome of its latest attempt is unknown.", _RECONCILE
    ),
    "cancelled": Guide("cancelled", "Was cancelled.", _NOTHING),
    "skipped": Guide(
        "stopped", "Was not run: something before it did not succeed, or the run ended.", _NOTHING
    ),
}
_FINISHED_STAGE = ("succeeded", "failed", "refused_budget", "cancelled", "skipped")

ATTEMPT_STATUS: dict[str, Guide] = {
    "reserved": Guide("waiting", "budget is held; it has not been given a place to run", _NOTHING),
    "granted": Guide("waiting", "allowed to run; not admitted yet", _NOTHING),
    "admitted": Guide("running", "admitted; not yet confirmed running", _NOTHING),
    "running": Guide("running", "running", _NOTHING),
    "exited": Guide("running", "the program ended; its outputs are being collected", _NOTHING),
    "collected": Guide("running", "outputs are collected; the result is being recorded", _NOTHING),
    "resolved": Guide("running", "the result is recorded; metrics are being read", _NOTHING),
    "measured": Guide("running", "metrics are recorded; the cost is being settled", _NOTHING),
    "reconciled": Guide("running", "the cost is settled; the record is being closed", _NOTHING),
    "succeeded": Guide("succeeded", "succeeded", _NOTHING),
    "failed_transient": Guide(
        "failed", "failed in a way the retry policy may retry", f"{_READ_LOGS}"
    ),
    "failed_permanent": Guide(
        "failed", "failed and will not be retried", f"{_READ_LOGS}\n{_RERUN_FINISHED}"
    ),
    "unknown": Guide("blocked", "outcome unknown", _RECONCILE),
    "refused_budget": Guide(
        "failed",
        "refused before it started: the budget did not allow it",
        f"{_ONCE_FINISHED} within what is left of the cap: {_RERUN}",
    ),
    "cancelled": Guide("cancelled", "cancelled", _NOTHING),
}

_ENDED_ATTEMPT = ("succeeded", "failed_transient", "failed_permanent", "cancelled")

# No CLI verb decides a review or assesses a source; the control API routes do.
_REVIEW_STEP = (
    "Decide it where you review Tessera decisions; see pending_human_approval in the full record."
)
PENDING_KIND: dict[str, Guide] = {
    "campaign_approval": Guide(
        "needs_you",
        "The campaign's spec waits for a person's approval.",
        CAMPAIGN_STATUS["submitted"].next_step,
    ),
    "campaign_reapproval": Guide(
        "needs_you",
        "The campaign's approval lapsed and waits for a person to approve again.",
        CAMPAIGN_STATUS["paused_delegation_lapsed"].next_step,
    ),
    "salad_review": Guide(
        "needs_you", "An attempt waits for a person's review before it may run.", _REVIEW_STEP
    ),
    "source_assessment": Guide(
        "needs_you",
        "The stage waits for a person to assess its study source.",
        "Assess the source where you review Tessera sources; see pending_human_approval in the "
        "full record.",
    ),
}

# The ``waiting[].reason`` codes of the stage-status read (``campaign.stage_waiting_<code>``).
STAGE_WAIT: dict[str, Guide] = {
    "paused": Guide("paused", "the campaign is paused", f"Lift the pause: {_RESUME}"),
    "concurrency": Guide(
        "waiting",
        "the campaign's limit on stages at once is reached",
        f"Nothing to do, or read the limits: {_LIMITS}",
    ),
    "parallel": Guide(
        "waiting",
        "the spec's limit on parallel stages is reached",
        f"Nothing to do, or read the limits: {_LIMITS}",
    ),
    "limits": Guide(
        "waiting",
        "the project's limits are reached and it is in line",
        f"Nothing to do, or read the limits: {_LIMITS}",
    ),
    "slot": Guide(
        "waiting",
        "no provider slot is free, or the provider's capacity report is old",
        "Wait for a slot; if this lasts, check that the provider's executor service is running.\n"
        f"Read the limits: {_LIMITS}",
    ),
    "placement": Guide(
        "waiting",
        "no approved provider can take it now",
        f"Check the provider configuration; see placement in the full record: {_GET}",
    ),
    "exposure": Guide(
        "waiting",
        "the cost of an earlier attempt is not settled, so no new budget can be held",
        "Wait for that attempt to settle; if its outcome is unknown, reconcile it.",
    ),
    "release": Guide(
        "waiting",
        "a data release it needs is still in use or was refused",
        "Nothing to do; it is tried again on each pass.",
    ),
    "operator_config_stale": Guide(
        "needs_you",
        "an operator config file changed or cannot be read",
        "Restore the file named in operator_holds, or restart the control service to apply it.",
    ),
    "credential_version_mismatch": Guide(
        "needs_you",
        "the profile names another credential version than the enrolled one",
        "Set the profile's credential_version to the enrolled version, then restart the control "
        "service.",
    ),
}
_OPERATOR_HOLDS = ("operator_config_stale", "credential_version_mismatch")

_REPLAY_STEP = f"Ask for one more try: {_REPLAY}"


def _held(summary: str) -> Guide:
    return Guide("needs_you", summary, _REPLAY_STEP)


# ``campaign_held_reason.CODES``: why a finished run's record-keeping step was refused.
HELD_CODE: dict[str, Guide] = {
    "stale_revision": _held("The record changed while the step was being written."),
    "no_eligible_retained_placement": _held("No stored copy of the output is eligible."),
    "custody_integrity_failed": _held("The stored output failed its integrity check."),
    "output_not_linked": _held("The output is not linked to this attempt."),
    "value_missing": _held("A metric's value could not be read from the output."),
    "store_busy": _held("The control database was busy."),
    "conflict": _held("The step conflicted with the recorded state."),
    "forbidden": _held("The step was not permitted."),
    "store_error": _held("The store refused the step."),
    "refused": _held("The step was refused."),
}
# Stage status names the refusal by its class in lower case, not by the closed code.
_HELD_CLASS = {"storeerror": "store_error"}

_OWN_PROGRAM = Guide(
    "failed",
    "The stage's own program exited with an error.",
    f"{_READ_LOGS}\nFix the cause{_IF_SPEC_CHANGES}\n{_RERUN_FINISHED}",
)
_REMEASURE_STEP = f"If the stored metrics file is right, read it again: {_REMEASURE}\nOtherwise fix"
_METRICS = Guide(
    "failed",
    "It ran cleanly, but a required metric is missing or out of range, or it did not complete.",
    f"{_READ_LOGS}\n{_REMEASURE_STEP} the metrics output. {_NEW_SPEC}",
)
_BUDGET = Guide(
    "failed",
    "Refused before it started: it would have gone over the budget cap.",
    f"{_ONCE_FINISHED} within what is left of the original cap (a person approves it): {_RERUN}\n"
    f"For a larger cap, submit a new campaign: {_SUBMIT}",
)
_EXPOSURE = Guide(
    "failed",
    "Refused before it started: an earlier cost on the same budget was not settled then.",
    f"Make sure that earlier attempt is settled.\n{_RERUN_FINISHED}",
)
_DATA_RULE = Guide(
    "failed",
    "Refused by a data-protection rule: the held-out data was already used or is sealed.",
    f"The same spec will be refused again. {_NEW_DATA}",
)
_HOLDOUT_SPENT = replace(
    _DATA_RULE, summary="Its held-out data was used by an attempt that failed."
)
_SAFETY = Guide(
    "failed",
    "Its reported network use went outside what the spec allows, so its result was refused.",
    f"{_READ_LOGS}\nDo not re-run it unchanged. {_NEW_SPEC}",
)
_NOT_COLLECTED = Guide(
    "failed",
    "The run ended, but its outputs or its report of fetched public files could not be recorded "
    "safely; the record does not blame the stage's program.",
    f"{_READ_LOGS}\n{_RERUN_FINISHED}",
)
_OUTCOME_UNKNOWN = Guide(
    "blocked",
    "The outcome is unknown: it is not known what happened to the run or what it cost.",
    f"Do not re-run it until it is settled.\n{_RECONCILE}",
)
# The class stays on the attempt after its grant is reconciled and its cost settled.
_OUTCOME_SETTLED = Guide(
    "failed",
    "Its outcome was unknown and has since been settled; the attempt is recorded as failed.",
    f"{_READ_LOGS}\n{_RERUN_FINISHED}",
)
_NO_RESULT = Guide(
    "failed",
    "The program ended, but its result was never reported or could not be resolved.",
    f"{_READ_LOGS}\n{_RERUN_FINISHED}",
)
_NO_RECORD = Guide(
    "failed",
    "The platform could not complete a required record or step for it.",
    f"{_READ_LOGS}\n{_RERUN_FINISHED}",
)
_NEVER_STARTED = Guide(
    "failed",
    "It never started, and nothing was charged.",
    _RERUN_FINISHED,
)
_DEADLINE = Guide(
    "failed",
    "It was stopped at the run deadline.",
    f"{_READ_LOGS}\nIf it needs longer, allow more time. {_NEW_SPEC}",
)
_NOT_PASSED = Guide(
    "failed",
    "The cloud run did not pass its checks; the record does not say where the fault was.",
    f"{_READ_LOGS}\n{_RERUN_FINISHED}",
)
_RESOURCES = Guide(
    "failed",
    "The container hit a resource limit.",
    f"{_READ_LOGS}\nIf it happens again, give the stage more resources. {_NEW_SPEC}",
)
_PROVIDER = Guide(
    "failed",
    "The provider or infrastructure failed, not the stage's own program.",
    _RERUN_FINISHED,
)


def _failed(summary: str, next_step: str = f"{_READ_LOGS}\n{_RERUN_FINISHED}") -> Guide:
    return Guide("failed", summary, next_step)


_LOGS_NEW_SPEC = f"{_READ_LOGS}\n{_NEW_SPEC}"
# The parts of the former ``salad_not_passed`` and ``step_refused``, and the class of a failure the
# provider named in a way this control does not know. Each is a whole class, never a prefix: they
# differ in where the fault was (``campaign_failure_origin``), and the words must agree with that.
_SPLIT_FAILURES: tuple[tuple[str, Guide], ...] = (
    ("salad_workload_exit_nonzero", _OWN_PROGRAM),
    (
        "salad_workload_killed",
        _failed(
            "The program was killed: it ran out of memory, or the cloud machine killed it.",
            f"{_READ_LOGS}\nIf it ran out of memory, give the stage more. {_NEW_SPEC}\n"
            f"{_RERUN_FINISHED}",
        ),
    ),
    (
        "salad_workload_failed",
        _failed(
            "The stage's program, its install or its outputs failed on the cloud machine.",
            _OWN_PROGRAM.next_step,
        ),
    ),
    (
        "salad_run_timeout",
        _failed("The cloud run reached its time limit.", _DEADLINE.next_step),
    ),
    (
        "salad_runtime_failed",
        _failed("The cloud run could not fetch its input or save its work."),
    ),
    (
        "salad_cost_cap_reached",
        _failed(
            "The cloud run reached its approved cost cap.",
            f"{_READ_LOGS}\nIf it needs more, allow a higher cost. {_NEW_SPEC}",
        ),
    ),
    (
        "salad_total_cap_reached",
        _failed(
            "The cloud spending cap shared by every run was reached.",
            f"Ask the operator whether the shared cap has room again.\n{_RERUN_FINISHED}",
        ),
    ),
    (
        "salad_allocation_changed",
        _failed("The cloud provider changed the run's machine.", _RERUN_FINISHED),
    ),
    (
        "salad_safety_stopped",
        _failed(
            "The cloud safety service stopped the run for its own health, not because of the "
            "stage.",
            _RERUN_FINISHED,
        ),
    ),
    ("salad_start_failed", _failed("The cloud machine did not start the run.")),
    ("salad_launch_failed", _failed("The cloud run failed before or while it was being started.")),
    (
        "salad_create_rejected",
        _failed("The cloud create request was rejected or could not be sent."),
    ),
    (
        "salad_control_cancelled",
        _failed("The platform cancelled the cloud run before it passed."),
    ),
    (
        "salad_stop_cause_unrecorded",
        _failed("The cloud run did not pass, and no cause was recorded."),
    ),
    ("step_refused_conflict", _failed("A platform step conflicted with the recorded state.")),
    ("step_refused_forbidden", _failed("A platform step was not permitted.", _LOGS_NEW_SPEC)),
    (
        "step_refused_data_policy",
        _failed(
            "The license or data class did not allow the step.",
            f"The same spec will be refused again. {_NEW_SPEC}",
        ),
    ),
    (
        "step_refused_holdout",
        _failed(
            "The held-out data window was not released for it.",
            f"{_READ_LOGS}\n{_NEW_DATA}",
        ),
    ),
    (
        "step_refused_concurrency",
        _failed(
            "It asked for more concurrency than is allowed.",
            f"Ask for less concurrency. {_NEW_SPEC}",
        ),
    ),
    (
        "step_refused_spec_invalid",
        _failed("Its cloud settings are missing or invalid.", _LOGS_NEW_SPEC),
    ),
    (
        "step_refused_image_policy",
        _failed(
            "Its image is not on the operator's allowlist.",
            f"Use an image that is on the allowlist. {_NEW_SPEC}",
        ),
    ),
    (
        "step_refused_input_unavailable",
        _failed("A declared input artifact could not be used.", _LOGS_NEW_SPEC),
    ),
    (
        "step_refused_input_unsupported",
        _failed("Its inputs cannot be run on the chosen provider.", _LOGS_NEW_SPEC),
    ),
    (
        "step_refused_output_missing",
        _failed(
            "An earlier stage did not produce an output that it declares.",
            f"{_READ_LOGS}\nFix the earlier stage{_IF_SPEC_CHANGES}\n{_RERUN_FINISHED}",
        ),
    ),
    ("step_refused_input_changed", _failed("An input changed after it was pinned.")),
    ("step_refused_record_missing", _failed("A record that the step needs is missing.")),
    (
        "step_refused_capability",
        _failed("Its approved capability expired or no longer matches."),
    ),
    (
        "step_refused_release_unavailable",
        _failed("The input release was held by another run or had ended."),
    ),
    (
        "step_refused_operator_config",
        _failed(
            "The operator's provider configuration did not allow it to run.",
            f"Ask the operator to correct the provider configuration.\n{_RERUN_FINISHED}",
        ),
    ),
    (
        "step_refused_lease_fenced",
        _failed("The worker's lease was no longer valid.", _RERUN_FINISHED),
    ),
    (
        "step_refused_service_unavailable",
        _failed("A service that the step needs was unavailable.", _RERUN_FINISHED),
    ),
    ("step_refused_request_invalid", _failed("The platform built an invalid step request.")),
    (
        "step_refused_intent_mismatch",
        _failed("The step no longer matched its recorded request."),
    ),
    ("step_refused_settlement", _failed("Its cost could not be settled.")),
    (
        "step_refused_unclassified",
        _failed("A platform step was refused for a reason that was not classified."),
    ),
    (
        "observed_class_unrecognized",
        _failed("The provider reported a failure of a kind that the platform does not recognize."),
    ),
)

# First match wins. A name ending in ``_`` is a prefix; any other name is a whole class.
FAILURE_FAMILY: tuple[tuple[str, Guide], ...] = (
    ("cancelled", Guide("cancelled", "Cancelled.", _NOTHING)),
    ("t2_declared_exit_code", _OWN_PROGRAM),
    ("undeclared_exit_code", _OWN_PROGRAM),
    ("salad_container_exited_nonzero", _OWN_PROGRAM),
    ("metrics_incomplete", _METRICS),
    ("budget_refused", _BUDGET),
    ("refused_budget", _BUDGET),
    ("exposure_unknown", _EXPOSURE),
    ("holdout_already_claimed", _DATA_RULE),
    ("sealed_partition", _DATA_RULE),
    ("egress_violation", _SAFETY),
    ("public_fetch_unreported", _NOT_COLLECTED),
    ("quarantine_failed", _NOT_COLLECTED),
    ("observed_unknown", _OUTCOME_UNKNOWN),
    ("exit_confirmed_unresolved", _NO_RESULT),
    ("exited_without_report", _NO_RESULT),
    ("missing_receipt", _NO_RECORD),
    ("missing_manifest", _NO_RECORD),
    ("step_refused", _NO_RECORD),
    ("prestart_no_spend", _NEVER_STARTED),
    ("not_started", _NEVER_STARTED),
    ("t1_grant_expired_unleased", _NEVER_STARTED),
    ("t1_salad_unclaimed", _NEVER_STARTED),
    ("route_deadline_reached", _DEADLINE),
    ("salad_not_passed", _NOT_PASSED),
    *_SPLIT_FAILURES,
    ("salad_interrupted", _PROVIDER),
    ("provider_reallocated_before_custody", _PROVIDER),
    ("start_failure_suspected", _PROVIDER),
    ("infra_resource_limit", _RESOURCES),
    ("infra_", _PROVIDER),
)
# Classes that mean something else once the attempt is no longer unknown.
FAILURE_SETTLED: dict[str, Guide] = {"observed_unknown": _OUTCOME_SETTLED}

_ONLY_CANCEL = f"Only a cancel moves it on: {_CANCEL}"
_CANCELLING = "Nothing to do; the cancel continues on the runner's next pass."
# What stands in place of a command that the server would refuse, for a reason in the record.
_SAME_SPEC = "submit the spec again as a new campaign"
_RERUN_OLD_SPEC = (
    f"A spec of this version cannot be re-run; {_SAME_SPEC} (a person approves it): {_SUBMIT}"
)
_RERUN_NO_BUDGET = (
    f"What is left of the original cap does not cover a re-run; {_SAME_SPEC} (a person approves "
    f"it): {_SUBMIT}"
)
# ``rerun_id`` is another campaign of the re-run tree, never the one that is explained.
_READ_RERUN = "tessera campaign status --campaign-id {rerun_id}"
_ALREADY_RERUN = f"It has already been re-run. Read the newest re-run: {_READ_RERUN}"
_RERUN_HOLDS_BUDGET = (
    "Another re-run holds the budget that a re-run of this campaign needs. Wait for it to finish, "
    f"or cancel it if it is not wanted. Read it: {_READ_RERUN}"
)
_APPROVAL_OVER = (
    "The campaign's deadline has passed, so it cannot be approved again. Give up on it: "
    f"{_CANCEL}\nThen {_SAME_SPEC}: {_SUBMIT}"
)
_APPROVE_LATER = (
    "The spec's start time is later than an approval given now would last, so the server refuses "
    f"one now. Approve it nearer to its start: {_APPROVE}"
)
_PREFLIGHT_FIRST = (
    "The spec asks for a preflight, and the server refuses an approval until one has passed. See "
    "whether one has: tessera campaign preflight-spec --campaign-id {campaign_id}"
)
# Next steps that no table holds.
OTHER_STEPS = (
    _RECONCILE_FINISHED,
    _OWNER_SETTLES,
    _SETTLING,
    _RERUN_OLD_SPEC,
    _RERUN_NO_BUDGET,
    _ALREADY_RERUN,
    _RERUN_HOLDS_BUDGET,
    _APPROVAL_OVER,
    _APPROVE_LATER,
    _PREFLIGHT_FIRST,
)
_SPEC_BLOCK = Guide(
    "blocked",
    "The stored spec cannot be verified by the running version of the control service.",
    "Fix or roll back the control service; the campaign continues once the spec verifies.\n"
    f"{_OR_CANCEL}",
)
_COST_BLOCK = Guide(
    "blocked",
    "A run's recorded cost does not match what was expected, so its outcome is unknown.",
    f"{_RECONCILE}\n{_OR_CANCEL}",
)
# The runner keeps these two reasons after the block has lifted, up to the end of the campaign.
_COST_BLOCK_LIFTED = (
    "A run's recorded cost did not match what was expected and blocked the campaign."
)
# The first stop reason is kept, so a later block (after repeated runner errors) can stand under
# an older reason, or under a cost reason whose attempt is settled.
_UNEXPLAINED_BLOCK = Guide(
    "blocked",
    "No recorded stop reason explains this block, and no stage shows an unknown outcome.",
    f"{_READ_LOGS}\n"
    "If the runner stopped after repeated errors, fix the cause (see the control service's log), "
    f"then approve it again; such a block needs a new approval: {_APPROVE}\n{_OR_CANCEL}",
)
# What the runner and the store write to ``campaigns.stop_reason``. First match wins.
STOP_REASON_PREFIX: tuple[tuple[str, Guide], ...] = (
    (
        "stage_failed:",
        Guide("failed", "Stage {stage_key} failed.", f"{_READ_LOGS}\n{_RERUN_FINISHED}"),
    ),
    (
        "stop_rule:",
        Guide(
            "stopped",
            "A stop rule in the spec was met after stage {stage_key}.",
            f"This is a planned stop. Read what finished: {_RESULTS}",
        ),
    ),
    (
        "budget_refused:",
        Guide(
            "stopped",
            "The budget did not allow stage {stage_key} to start.",
            _BUDGET.next_step,
        ),
    ),
    (
        "budget_overrun",
        Guide("blocked", "Settled spending went over the campaign's cap.", _ONLY_CANCEL),
    ),
    ("estimated_overrun", _COST_BLOCK),
    ("settlement_mismatch", _COST_BLOCK),
    (
        "runner_error:",
        Guide(
            "blocked",
            "The campaign runner kept hitting the same error and stopped trying.",
            f"Fix the cause (see the control service's log), then approve it again: {_APPROVE}\n"
            f"{_OR_CANCEL}",
        ),
    ),
    ("stored_spec_unreadable", _SPEC_BLOCK),
    ("spec_digest_mismatch", _SPEC_BLOCK),
    (
        "stage_cancelled",
        Guide(
            "stopped",
            "A stage was cancelled, so the campaign did not run in full.",
            CAMPAIGN_STATUS["stopped"].next_step,
        ),
    ),
    (
        "cancel:",
        Guide("cancelled", "A cancel was requested.", CAMPAIGN_STATUS["cancelled"].next_step),
    ),
)
# Codes the runner puts after ``stage_failed:<key>:`` when no attempt failure class applies.
_STAGE_REASONS = (
    "provider_unavailable",
    "input_not_admitted",
    "deadline_too_short",
    "image_pull_refused",
    "resource_limit_no_provider",
    "heavy_local_unexplained",
    "heavy_local_refused",
    "class_fallback_exhausted",
    "late_bind_refused",
    "prepare_refused",
    "step_failed",
    "os_error",
)


# --- defensive reading -------------------------------------------------------------------------


def _map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _maps(value: Any) -> list[Mapping[str, Any]]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def _int(value: Any) -> int | None:
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    return value if -(2**63) <= value < 2**63 else None


def _echo(value: Any) -> str | None:
    """A code as it may be printed: itself, withheld, or None when there is none."""
    if value is None or value == "":
        return None
    return value if isinstance(value, str) and _ECHO.fullmatch(value) else WITHHELD


def _match(shape: re.Pattern[str], value: Any) -> str | None:
    return value if isinstance(value, str) and shape.fullmatch(value) else None


def _lookup(table: Mapping[str, Guide], value: Any) -> Guide:
    found = table.get(value) if isinstance(value, str) else None
    return _unknown(value) if found is None else found


class _Values(dict):
    """Template values; one that is not known stays a placeholder for the operator."""

    def __missing__(self, key: str) -> str:
        return f"<{key.replace('_', '-')}>"

    def but(self, **values: Any) -> _Values:
        return _Values({**self, **{k: v for k, v in values.items() if v is not None}})


def _time(value: Any) -> datetime | None:
    try:
        found = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return found if found is not None and found.tzinfo is not None else None


def _steps(guide: Guide, values: _Values) -> list[str]:
    return guide.next_step.format_map(values).split("\n")


def _unique(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _duration(seconds: int) -> str:
    minutes = max(0, seconds) // 60
    if minutes < 1:
        return "under a minute"
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts = [(days, "d"), (hours, "h"), (minutes, "min")]
    return " ".join(f"{n} {unit}" for n, unit in parts if n)


# --- explaining codes --------------------------------------------------------------------------


def explain_failure(failure_class: str | None, *, settled: bool = False) -> Guide:
    """The guide of an attempt's ``failure_class``; ``settled`` when the attempt is no longer
    unknown."""
    if isinstance(failure_class, str):
        if settled and failure_class in FAILURE_SETTLED:
            return FAILURE_SETTLED[failure_class]
        for name, guide in FAILURE_FAMILY:
            if failure_class == name or (name.endswith("_") and failure_class.startswith(name)):
                return guide
    return _unknown(failure_class)


def _stage_reason(reason: str) -> Guide | None:
    """The guide of what follows ``stage_failed:<key>:``: a class, ``<class>_exhausted``,
    ``<class>:<detail>``, ``holdout_spent:<class>`` or a platform code. Else None."""
    head, _, rest = reason.partition(":")
    if head == "holdout_spent":
        return _HOLDOUT_SPENT
    if head in _STAGE_REASONS:
        return Guide(
            "failed",
            f"The platform could not run it ({head}).",
            f"{_READ_LOGS}\n{_RERUN_FINISHED}",
        )
    # A stage fails only after its attempt is settled; an open unknown blocks it instead.
    found = explain_failure(head.removesuffix("_exhausted"), settled=True)
    return None if found.state == "unknown" else found


def explain_stop_reason(stop_reason: str | None) -> Guide | None:
    """The guide of ``campaigns.stop_reason``; None when there is none.

    The field can hold text a person typed, so nothing of an unrecognised value is echoed."""
    if stop_reason is None or stop_reason == "":
        return None
    if isinstance(stop_reason, str):
        for prefix, guide in STOP_REASON_PREFIX:
            if not stop_reason.startswith(prefix):
                continue
            if "{stage_key}" not in guide.summary:
                return guide
            rest = stop_reason[len(prefix) :]
            key = _match(_STAGE_KEY, re.split(r"[:.]", rest, maxsplit=1)[0])
            guide = replace(guide, summary=guide.summary.format(stage_key=key or WITHHELD))
            cause = _stage_reason(rest.partition(":")[2]) if prefix == "stage_failed:" else None
            if cause is None:
                return guide
            return replace(
                cause, state="failed", summary=f"{guide.summary[:-1]}: {_lower(cause.summary)}"
            )
    return replace(_unknown(), summary=f"It recorded a stop reason {WITHHELD}.")


def _lower(sentence: str) -> str:
    return sentence[:1].lower() + sentence[1:]


def _explain_held(held_class: Any) -> Guide:
    code = _HELD_CLASS.get(held_class, held_class) if isinstance(held_class, str) else None
    return HELD_CODE.get(code or "refused", HELD_CODE["refused"])


def explain_refusal(status: int, body: Any, *, project: bool = False) -> str | None:
    """One hint for a refused read. The body is not echoed: it is on stdout already."""
    if status in (401, 403):
        return "The credential was refused: check the file given with --owner-header."
    if status == 404:
        if project:
            return "No readable project has that id: check --project-id and --owner-header."
        return (
            "No readable campaign has that id. Find it with: "
            "tessera campaign list --project-id <project-id>"
        )
    return None


# --- summaries ---------------------------------------------------------------------------------


def _spec_stages(campaign: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    """The spec's stages by key. Only which stage reads which, and yes or no to whether a command
    would be refused, is ever taken from them."""
    stages = _maps(_map(campaign.get("spec")).get("stages"))
    return {key: stage for stage in stages if (key := _match(_STAGE_KEY, stage.get("key")))}


def _dependencies(stages: Mapping[str, Mapping[str, Any]]) -> dict[str, list[str]]:
    """The stage keys each stage reads from."""
    found = {}
    for key, stage in stages.items():
        reads = (i.get("stage") for i in _maps(stage.get("inputs")) if i.get("kind") == "stage")
        found[key] = _unique(k for k in reads if _match(_STAGE_KEY, k))
    return found


def _with_readers(reads: Mapping[str, list[str]], keys: Iterable[str]) -> set[str]:
    """The stages and every stage that reads from one of them, directly or through others."""
    readers: dict[str, list[str]] = {}
    for key, sources in reads.items():
        for source in sources:
            readers.setdefault(source, []).append(key)
    found, todo = set(), list(keys)
    while todo:
        key = todo.pop()
        if key not in found:
            found.add(key)
            todo += readers.get(key, ())
    return found


# --- what the server would refuse --------------------------------------------------------------


def _held_out_or_sealed(stage: Mapping[str, Any]) -> bool:
    return stage.get("evaluation") is not None or stage.get("roles") not in (None, [])


def _remeasurable(campaign: Mapping[str, Any], rows: list[dict[str, Any]]) -> str | None:
    """The one stage that ``re-measure`` can be accepted for, else None (``campaign_remeasure``).

    The campaign failed by exactly this stage's ``metrics_incomplete``; each other stage
    succeeded, or reads from it and never started; neither the stage nor a reader is held-out or
    sealed; and one file holds its metrics, since the command takes one hash. Without the spec
    this cannot be told, so nothing is offered."""
    reason = campaign.get("stop_reason")
    parts = reason.split(":") if isinstance(reason, str) else []
    if campaign.get("status") != "failed" or parts[:1] != ["stage_failed"]:
        return None
    if parts[2:3] != ["metrics_incomplete"]:
        return None
    key, stages = parts[1], _spec_stages(campaign)
    if key not in stages:
        return None
    paths = [metric.get("path") for metric in _maps(stages[key].get("metrics"))]
    if not paths or any(path != paths[0] for path in paths):
        return None
    reached = tuple(_with_readers(_dependencies(stages), [key]))
    if any(_held_out_or_sealed(stages[k]) for k in reached if k in stages):
        return None
    if any(claim.get("stage_key") in reached for claim in _maps(campaign.get("holdout_claims"))):
        return None
    failed = False
    for row in rows:
        name, status, attempt = row.get("stage_key"), row.get("status"), row["latest_attempt"]
        if name == key:
            ended = (attempt.get("status"), attempt.get("failure_class"))
            if status != "failed" or ended != ("failed_permanent", "metrics_incomplete"):
                return None
            failed = True
        elif status != "succeeded" and (status != "skipped" or attempt or name not in reached):
            return None
    return key if failed else None


def _naming(text: str, rerun_id: Any) -> str:
    """The text with the re-run's id, which stays a placeholder when it is not shaped as one."""
    name = _match(_IDENT, rerun_id)
    return text if name is None else text.replace("{rerun_id}", name)


def _already_rerun(campaign: Mapping[str, Any]) -> str | None:
    """Where to read on when the campaign was re-run; ``reruns`` lists the oldest first."""
    reruns = _maps(campaign.get("reruns"))
    return _naming(_ALREADY_RERUN, reruns[-1].get("campaign_id")) if reruns else None


def _budget_holder(campaign: Mapping[str, Any]) -> str | None:
    """What to say when another campaign of the re-run tree is unfinished: until it ends, its
    whole cap counts as committed (``campaign_rerun.rerun_tree``)."""
    for member in _maps(_map(campaign.get("rerun_tree")).get("members")):
        name, status = member.get("campaign_id"), member.get("status")
        if name == campaign.get("id") or not isinstance(status, str):
            continue
        if status not in _FINISHED_CAMPAIGN and _int(member.get("committed_cents")) != 0:
            return _naming(_RERUN_HOLDS_BUDGET, name)
    return None


def _instead_of_rerun(campaign: Mapping[str, Any], rows: list[dict[str, Any]]) -> str | None:
    """What to say in place of a re-run that ``campaign_rerun`` would refuse for the spec's
    version, for want of a stage to run or for the budget; None when none of these is known."""
    spec, stages = _map(campaign.get("spec")), _spec_stages(campaign)
    if _int(spec.get("version")) not in (None, 2):
        return _budget_holder(campaign) or _RERUN_OLD_SPEC
    finished = campaign.get("status") in _FINISHED_CAMPAIGN
    if not finished or not rows:
        return None
    left = [row.get("stage_key") for row in rows if row.get("status") != "succeeded"]
    if not left:
        return ""
    # The new cap must cover the most that each stage of the re-run may cost.
    again = _with_readers(_dependencies(stages), (k for k in left if isinstance(k, str)))
    needed = sum(_int(stages[k].get("max_exposure_cents")) or 0 for k in again if k in stages)
    original, settled = _int(spec.get("budget_cap_cents")), _int(campaign.get("settled_cents"))
    if original is None or settled is None:
        return None
    remaining: int | None = original - settled
    tree = campaign.get("rerun_tree")
    if isinstance(tree, Mapping):
        remaining = 0 if tree.get("truncated") is True else _int(tree.get("remaining_cents"))
    if remaining is None:
        return None  # withheld from this reader
    if needed <= min(original, remaining):
        return None
    return _budget_holder(campaign) or _new_campaign(_RERUN_NO_BUDGET, campaign)


def _new_campaign(text: str, campaign: Mapping[str, Any]) -> str:
    """Steps that submit the spec again. Once the campaign has opened held-out data, scored or
    not, the server refuses the unchanged spec of another campaign."""
    if not _maps(campaign.get("holdout_claims")):
        return text
    changed = "use other held-out data in the spec, then submit it as a new campaign"
    return text.replace(_SAME_SPEC, changed)


def _deadline_passed(campaign: Mapping[str, Any], as_of: Any) -> bool:
    """Whether the deadline, counted from the first approval, is over: the server then refuses a
    new approval of a lapsed campaign. Both times read here are not later than now."""
    first = [t for a in _maps(campaign.get("approvals")) if (t := _time(a.get("approved_at")))]
    now = [t for t in (_time(as_of), _time(campaign.get("updated_at"))) if t]
    lasts = _duration_of(campaign)
    return bool(first and now and lasts) and max(now) - min(first) >= lasts


def _duration_of(campaign: Mapping[str, Any]) -> timedelta | None:
    seconds = _int(_map(campaign.get("spec")).get("deadline_seconds"))
    return timedelta(seconds=seconds) if seconds and 0 < seconds < 10**9 else None


def _approval_steps(campaign: Mapping[str, Any], as_of: Any, values: _Values) -> list[str]:
    """The steps of a campaign that waits for an approval, less an approval that is refused."""
    status, spec = campaign.get("status"), _map(campaign.get("spec"))
    text = CAMPAIGN_STATUS[status].next_step
    if status == "paused_delegation_lapsed" and _deadline_passed(campaign, as_of):
        return _new_campaign(_APPROVAL_OVER, campaign).format_map(values).split("\n")
    start, now, lasts = _time(spec.get("not_before")), _time(as_of), _duration_of(campaign)
    if status == "submitted" and start and now and lasts and start - now >= lasts:
        text = _APPROVE_LATER
    if spec.get("preflight") is not None:
        text = f"{_PREFLIGHT_FIRST}\n{text}"
    return text.format_map(values).split("\n")


def _stage_rows(campaign: Mapping[str, Any], view: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Each stage with its latest attempt: from the stage-status read, else the campaign's."""
    rows = _maps(view.get("stages"))
    if rows:
        return [{**row, "latest_attempt": _map(row.get("latest_attempt"))} for row in rows]
    latest: dict[Any, Mapping[str, Any]] = {}
    for attempt in _maps(campaign.get("attempts")):
        key = attempt.get("stage_key")
        if isinstance(key, str) and (_int(attempt.get("attempt")) or 0) >= (
            _int(_map(latest.get(key)).get("attempt")) or 0
        ):
            latest[key] = attempt
    return [
        {
            **row,
            "latest_attempt": latest.get(row["stage_key"], {})
            if isinstance(row.get("stage_key"), str)
            else {},
        }
        for row in _maps(campaign.get("stages"))
    ]


def _open_unknown(row: Mapping[str, Any]) -> bool:
    """Whether the outcome of the stage's latest attempt is still unknown.

    An attempt with status ``unknown`` is. In a finished campaign a stage keeps
    ``blocked_unknown`` after its attempt is settled, so there an ended attempt is open only
    until it has a settlement: ``settled_cents`` is null until then, and 0 is a settlement. The
    class decides only for a payload without that field: a settlement can keep it or change it."""
    attempt = _map(row.get("latest_attempt"))
    if attempt.get("status") == "unknown":
        return True
    if row.get("status") != "blocked_unknown":
        return False
    if attempt.get("status") not in _ENDED_ATTEMPT:
        return True
    if "settled_cents" in attempt:
        return _int(attempt["settled_cents"]) is None
    return attempt.get("failure_class") != "observed_unknown"


def _settle_text(row: Mapping[str, Any], text: str) -> str:
    """A guide's steps with the reconcile commands only where the server can accept them."""
    attempt = _map(row.get("latest_attempt"))
    if _map(attempt.get("grant")).get("status") == "reconciled":
        return text.replace(_RECONCILE, _SETTLING)
    # ``phase`` is null for an attempt without a Salad record.
    elsewhere = "phase" in attempt and attempt["phase"] is None
    if elsewhere or attempt.get("status") not in (None, "unknown"):
        return text.replace(_RECONCILE, _OWNER_SETTLES)
    return text


def _attempt_cause(row: Mapping[str, Any]) -> Guide:
    """Why the stage's latest attempt did not succeed. While its outcome is open, no class says
    more than that: ``missing_receipt`` can stand on an unknown attempt too."""
    if _open_unknown(row):
        return replace(_OUTCOME_UNKNOWN, next_step=_settle_text(row, _OUTCOME_UNKNOWN.next_step))
    return explain_failure(_map(row.get("latest_attempt")).get("failure_class"), settled=True)


def _open_wait(row: Mapping[str, Any], paused: bool) -> Guide | None:
    """The stage's newest recorded wait. The read counts every wait ever recorded and never
    clears one, so it is used only while the stage has nothing in flight, a pause only while the
    campaign is paused, and an operator hold only from ``operator_holds`` (the open ones)."""
    if row.get("status") not in ("pending", "preparing"):
        return None
    if _map(row.get("latest_attempt")).get("status") not in (None, "reserved", "failed_transient"):
        return None
    waits = [
        w
        for w in _maps(row.get("waiting"))
        if w.get("reason") not in _OPERATOR_HOLDS and (paused or w.get("reason") != "paused")
    ]
    if not waits:
        return None
    return _lookup(STAGE_WAIT, max(waits, key=lambda w: str(w.get("last_at") or "")).get("reason"))


def _stage_summary(
    row: Mapping[str, Any], unmet: list[str], paused: bool, values: _Values
) -> dict[str, Any]:
    status, attempt = row.get("status"), _map(row.get("latest_attempt"))
    guide = _lookup(STAGE_STATUS, status)
    number, failure = _int(attempt.get("attempt")), attempt.get("failure_class")
    text, step = guide.summary, _settle_text(row, guide.next_step)
    named = f"Attempt {number}" if number is not None else "Its latest attempt"
    if status in ("failed", "refused_budget", "blocked_unknown") and failure:
        cause = _attempt_cause(row)
        text, step = f"{named}: {_lower(cause.summary)[:-1]} ({_echo(failure)}).", cause.next_step
    elif guide.state in ("waiting", "running"):
        parts = []
        if attempt:
            ended = attempt.get("status") == "failed_transient" and failure
            cause = explain_failure(failure, settled=True)
            what = _lower(cause.summary)[:-1] if ended else None
            code = _echo(failure if ended else attempt.get("waiting_reason"))
            what = what or _lookup(ATTEMPT_STATUS, attempt.get("status")).summary.rstrip(".")
            parts.append(f"{named}: {what}" + (f" ({code})." if code else "."))
        held = [h for h in _maps(row.get("operator_holds")) if h.get("kind") in _OPERATOR_HOLDS]
        wait = STAGE_WAIT[held[0]["kind"]] if held else _open_wait(row, paused)
        if wait is not None:
            lead = "Held" if held else "Last recorded wait"
            parts.append(f"{lead}: {wait.summary.rstrip('.')}.")
            step = wait.next_step
        elif unmet and not attempt:
            more = f" and {len(unmet) - 4} more" if len(unmet) > 4 else ""
            parts.append(f"Waits for {', '.join(unmet[:4])}{more}.")
        text = " ".join(parts) or text
    key = _match(_IDENT, row.get("stage_key"))
    filled = Guide(guide.state, text, step)
    return {
        "stage_key": key or WITHHELD,
        "status": _echo(status),
        "state": guide.state,
        "attempts_used": _int(row.get("attempts_used")),
        "text": text,
        "next_step": "\n".join(_steps(filled, values.but(stage_key=key, attempt=number))),
    }


def _needs(
    campaign: Mapping[str, Any], rows: list[dict[str, Any]], values: _Values, as_of: Any
) -> list[tuple[dict[str, Any], list[str]]]:
    """What only a person can move, each with its steps."""
    found: list[tuple[dict[str, Any], list[str]]] = []
    status = campaign.get("status")

    def add(kind: str, key: Any, guide: Guide, text: str | None = None, attempt: Any = None):
        name = _match(_IDENT, key)
        entry = {"kind": kind, "stage_key": name, "text": text or guide.summary}
        filled = values.but(stage_key=name, attempt=_int(attempt))
        found.append((entry, _steps(guide, filled)))

    if status in _FINISHED_CAMPAIGN:
        # A cancel (or a failure) can finish past an unknown attempt: its budget stays held until
        # a person reconciles its grant.
        for row in filter(_open_unknown, rows):
            number = _int(row["latest_attempt"].get("attempt"))
            text = f"Attempt {number}" if number is not None else "Its latest attempt"
            text += " still has an unknown outcome, and its budget is still held."
            add("unknown_outcome", row.get("stage_key"), _attempt_cause(row), text, number)
        return found
    if status == "cancel_requested":
        return found
    for item in _maps(campaign.get("pending_human_approval")):
        kind, text = item.get("kind"), None
        if kind == "campaign_reapproval" and _deadline_passed(campaign, as_of):
            text = "The campaign's approval lapsed, and its deadline has passed."
        add(_echo(kind) or "unknown", item.get("stage_key"), _lookup(PENDING_KIND, kind), text)
    # Past these the runner acts on a cancel only, and a cancel does not wait for an unknown
    # attempt: it finishes past it. What is still unknown then is listed once it has finished.
    reason = campaign.get("stop_reason")
    only_cancel = isinstance(reason, str) and reason.startswith(("budget_overrun", "cancel:"))
    for row in rows:
        key, attempt = row.get("stage_key"), row["latest_attempt"]
        number = _int(attempt.get("attempt"))
        for hold in _maps(row.get("operator_holds")):
            if hold.get("kind") in _OPERATOR_HOLDS:
                guide = STAGE_WAIT[hold["kind"]]
                add(hold["kind"], key, guide, f"The stage is held: {guide.summary}.")
        for held in _maps(attempt.get("bookkeeping_held")):
            if held.get("needs_operator") is True:
                guide = _explain_held(held.get("held_class"))
                text = "The run finished, but recording it is held. " + guide.summary
                add("bookkeeping_held", key, guide, text, number)
        if not only_cancel and _open_unknown(row):
            text = f"Attempt {number}" if number is not None else "Its latest attempt"
            guide = ATTEMPT_STATUS["unknown"]
            guide = replace(guide, next_step=_settle_text(row, guide.next_step))
            add("unknown_outcome", key, guide, f"{text} has an unknown outcome.", number)
    return found


def summarize_campaign(
    campaign: Mapping[str, Any], stage_status: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """One campaign's state, why, and what to do, from its two reads (the second is optional)."""
    campaign, view = _map(campaign), _map(stage_status)
    status = campaign.get("status")
    guide = _lookup(CAMPAIGN_STATUS, status)
    revision = _int(campaign.get("revision"))
    cid = _match(_IDENT, campaign.get("id")) or _match(_IDENT, view.get("campaign_id"))
    values = _Values().but(
        campaign_id=cid,
        project_id=_match(_IDENT, campaign.get("project_id")),
        spec_digest=_match(_DIGEST, campaign.get("spec_digest")),
        revision=revision,
    )
    paused = view.get("paused") is True and status in ("running", "stopping")
    rows = _stage_rows(campaign, view)
    states = {r["stage_key"]: r.get("status") for r in rows if isinstance(r.get("stage_key"), str)}
    reads = _dependencies(_spec_stages(campaign))
    stages = []
    for row in rows:
        key = row.get("stage_key")
        inputs = reads.get(key, []) if isinstance(key, str) else []
        unmet = [k for k in inputs if states.get(k, "succeeded") != "succeeded"]
        stages.append(_stage_summary(row, unmet, paused, values))
    needs = _needs(campaign, rows, values, view.get("as_of"))
    needed = [step for _, steps in needs for step in steps]
    stop = explain_stop_reason(campaign.get("stop_reason"))
    unexplained = (
        status == "blocked"
        and bool(rows)
        and not any(map(_open_unknown, rows))
        and (stop is None or stop is _COST_BLOCK or stop.state not in ("blocked", "cancelled"))
    )
    if stop is _COST_BLOCK and (status != "blocked" or unexplained):
        stop = replace(stop, summary=_COST_BLOCK_LIFTED)

    state, headline, steps = guide.state, guide.summary, _steps(guide, values)
    reasons = [stop.summary] if stop is not None else []
    if status in ("submitted", "paused_delegation_lapsed"):
        steps = _approval_steps(campaign, view.get("as_of"), values)
    elif status == "running":
        done = sum(1 for r in rows if r.get("status") in _FINISHED_STAGE)
        flying = sum(1 for r in rows if r.get("status") in ("preparing", "running"))
        headline = f"Running: {done}/{len(rows)} stages finished, {flying} in flight."
        if stop is not None:
            reasons.append("No new work starts; what is in flight is being finished.")
        hold = _map(campaign.get("waiting"))
        start = None
        if hold.get("reason") == "not_before":
            left = _int(hold.get("seconds_remaining"))
            start = f"starts at {_echo(hold.get('not_before')) or 'its set time'}"
            start += f" (in {_duration(left)})." if left is not None else "."
        if paused:
            state = "paused"
            headline = "Paused: no new stage starts; running attempts continue."
            steps = [*_steps(STAGE_WAIT["paused"], values), *needed]
        elif needs:
            count = len({entry["stage_key"] for entry, _ in needs} - {None})
            state, steps = "needs_you", needed
            who = f"{count} stage(s) wait" if count else "it waits"
            headline = f"Running, but {who} for a person."
        elif start:
            state, headline = "waiting", f"Approved; {start}"
            steps = [f"Nothing to do. If it should not start: {_CANCEL.format_map(values)}"]
        if start and state != "waiting":
            reasons.append(f"It {start}")
    elif status == "blocked":
        if unexplained:
            reasons.append(_UNEXPLAINED_BLOCK.summary)
            steps = [*needed, *_steps(_UNEXPLAINED_BLOCK, values)]
        elif (
            stop is not None
            and stop.state == "blocked"
            and not (stop is _COST_BLOCK and any(map(_open_unknown, rows)))
        ):
            steps = [*_steps(stop, values), *needed]
        elif needed:
            steps = [*needed, *_steps(Guide("blocked", "", _OR_CANCEL), values)]
        elif stop is not None and stop.state == "cancelled":
            steps = [_CANCELLING]
        if view.get("paused") is True:
            reasons.append("It is also paused.")
    elif status == "stopping":
        steps = [*needed, *steps]
        if paused:
            reasons.append("It is also paused.")
    elif status == "failed":
        failed = _failure(rows, campaign.get("stop_reason"))
        if failed is not None:
            row, cause = failed
            attempt = row["latest_attempt"]
            key = _match(_IDENT, row.get("stage_key"))
            steps = _steps(cause, values.but(stage_key=key, attempt=_int(attempt.get("attempt"))))
            if stop is None:
                reasons.append(f"Stage {key or WITHHELD} failed: {_lower(cause.summary)}")
        elif stop is not None and stop.state == "failed":
            steps = _steps(stop, values)
    elif status == "stopped":
        if stop is not None and stop.state == "stopped":
            steps = _steps(stop, values)
        if rows and all(row.get("status") == "succeeded" for row in rows):
            headline = "Stopped after its last stage; every stage succeeded."
    finished = status in _FINISHED_CAMPAIGN
    # The stages a re-run would contain; before the end, only those that can no longer succeed.
    lost = [k for k, v in states.items() if v != "succeeded" and (finished or v in _FINISHED_STAGE)]
    spent = _spent_holdout(campaign, rows, lost)
    # A re-run that exists comes first: any other advice could pay for the same work twice.
    already = _already_rerun(campaign)
    if already is not None:
        instead = already
    elif spent is not None:
        instead = _DATA_RULE.next_step
    else:
        instead = _instead_of_rerun(campaign, rows)
    remeasurable = _remeasurable(campaign, rows)
    if finished:
        offered = [*needed, *steps]
        steps = _after_the_end(_accepted(offered, values, spent is not None, instead), values)
        if spent is not None and steps != _after_the_end(offered, values):
            reasons.append(f"{spent}, so a re-run that includes it is refused.")
        if already is not None:  # also where the steps named no re-run
            pointer = already.format_map(values)
            steps = steps if pointer in steps else [pointer, *steps]
    if remeasurable is None:
        steps = _without_remeasure(steps)
    for stage in stages:
        after = stage["next_step"].split("\n")
        after = _accepted(after, values, spent is not None, instead)
        if finished:
            after = _after_the_end(after, values)
        else:
            after = _until_the_cancel(after, campaign.get("stop_reason"), values)
        if stage["stage_key"] != remeasurable:
            after = _without_remeasure(after)
        stage["next_step"] = "\n".join(after)
    return {
        "campaign_id": cid,
        "status": _echo(status),
        "state": state,
        "revision": revision,
        "as_of": _echo(view.get("as_of")),
        "headline": headline,
        "reasons": _unique(reasons),
        "next_steps": _unique(steps),
        "needs_you": [entry for entry, _ in needs],
        "stages": stages,
        "budget": {
            "cap_cents": _int(campaign.get("budget_cap_cents")),
            "held_cents": _int(campaign.get("held_cents")),
            "settled_cents": _int(campaign.get("settled_cents")),
        },
    }


def _after_the_end(steps: list[str], values: _Values) -> list[str]:
    """Steps as they read in a finished campaign: there is no end left to wait for, and the
    runner reconciles nothing."""
    text = "\n".join(steps).replace(_ONCE_FINISHED, "Re-run the stages that did not succeed")
    text = text.replace(_RECONCILE.format_map(values), _RECONCILE_FINISHED)
    return _unique(text.split("\n"))


def _accepted(steps: list[str], values: _Values, spent: bool, instead: str | None) -> list[str]:
    """Steps with ``instead`` (when not None) in place of a re-run; an empty one drops it. With
    ``spent`` held-out data the server also refuses a changed spec that claims the same data."""
    if spent:
        text = "\n".join(steps).replace(_IF_SPEC_CHANGES.format_map(values), ".")
        steps = text.replace(_NEW_SPEC.format_map(values), _NEW_DATA.format_map(values)).split("\n")
    if instead is None:
        return steps
    stands = instead.format_map(values)
    return _unique(s for s in (stands if _RERUN_VERB in step else step for step in steps) if s)


def _without_remeasure(steps: list[str]) -> list[str]:
    """Steps without ``re-measure``; the step after it then has nothing to be "otherwise" to."""
    kept = [step for step in steps if _REMEASURE_VERB not in step]
    if len(kept) == len(steps):
        return steps
    return [step.replace("Otherwise fix the metrics", "Fix the metrics") for step in kept]


def _until_the_cancel(steps: list[str], stop_reason: Any, values: _Values) -> list[str]:
    """Once the budget is overrun, or a cancel is asked for, the runner acts on a cancel only."""
    for prefix, instead in (("budget_overrun", _ONLY_CANCEL), ("cancel:", _CANCELLING)):
        if isinstance(stop_reason, str) and stop_reason.startswith(prefix):
            text = "\n".join(steps)
            for settle in (_RECONCILE, _OWNER_SETTLES):
                text = text.replace(settle.format_map(values), instead.format_map(values))
            return text.split("\n")
    return steps


def _spent_holdout(
    campaign: Mapping[str, Any], rows: list[dict[str, Any]], lost: list[Any]
) -> str | None:
    """Why the server would refuse a re-run for its held-out data, else None. ``lost`` are the
    stages a re-run would contain, and a claim on held-out data is for good. Known from the
    campaign's ``holdout_claims``, its stop reason, or a stage that was itself refused; that
    last claim is another stage's or campaign's, so it is not said who used the data."""
    for claim in _maps(campaign.get("holdout_claims")):
        key = _match(_STAGE_KEY, claim.get("stage_key"))
        if key and key in lost:
            return f"The held-out data of stage {key} was already used"
    key = _holdout_spent_stage(campaign.get("stop_reason"))
    if key is not None:
        return f"The held-out data of stage {key} was already used"
    for row in rows:
        refused = row["latest_attempt"].get("failure_class") == "holdout_already_claimed"
        if refused and row.get("status") != "succeeded":
            key = _match(_STAGE_KEY, row.get("stage_key")) or WITHHELD
            return f"Stage {key} was refused held-out data that was already claimed"
    return None


def _holdout_spent_stage(stop_reason: Any) -> str | None:
    """The stage of ``stage_failed:<key>:holdout_spent:<class>``, else None."""
    parts = stop_reason.split(":") if isinstance(stop_reason, str) else []
    if parts[:1] != ["stage_failed"] or parts[2:3] != ["holdout_spent"]:
        return None
    return _match(_STAGE_KEY, parts[1])


def _failure(rows: list[dict[str, Any]], stop_reason: Any) -> tuple[dict[str, Any], Guide] | None:
    """The failed stage that explains the campaign: the one its stop reason names, else the
    first. None when no failed stage has a failure class to explain."""
    named = stop_reason.split(":")[1:2] if isinstance(stop_reason, str) else []
    failed = [r for r in rows if r.get("status") in ("failed", "refused_budget")]
    failed.sort(key=lambda r: [r.get("stage_key")] != named)
    for row in failed:
        if row.get("stage_key") == _holdout_spent_stage(stop_reason) is not None:
            return row, _HOLDOUT_SPENT  # whatever ended the attempt, its data is used
        guide = _attempt_cause(row)
        if guide.state != "unknown":
            return row, guide
        if [row.get("stage_key")] == named:
            return None  # its stop reason says more than another stage's class would
    return None


def summarize_listing(listing: Mapping[str, Any]) -> dict[str, Any]:
    """One entry per campaign of a project's page. The list does not carry pauses or waits of
    single stages, so a running campaign is only ``running`` here."""
    entries = []
    for campaign in _maps(_map(listing).get("campaigns")):
        found = summarize_campaign(campaign)
        headline = " ".join([found["headline"], *found["reasons"][:1]])
        if found["state"] == "running":
            headline = "Running. For pauses and waits, read it with --campaign-id."
        entries.append(
            {k: found[k] for k in ("campaign_id", "status", "state", "revision")}
            | {"headline": headline, "next_steps": found["next_steps"]}
        )
    return {"campaigns": entries}


# --- text --------------------------------------------------------------------------------------


def _wrap(text: str, first: str = "", rest: str | None = None) -> list[str]:
    rest = " " * len(first) if rest is None else rest
    return textwrap.wrap(
        text, WIDTH, initial_indent=first, subsequent_indent=rest, break_on_hyphens=False
    ) or [first.rstrip()]


def _step_lines(step: str) -> list[str]:
    """A step as a bullet; its command starts a line of its own and stays copyable: a long one
    is continued with a backslash."""
    prose, found, command = step.partition("tessera campaign ")
    if not found:
        return _wrap(step, "  - ")
    lines, line = _wrap(prose.rstrip(), "  - "), "   "
    for word in (found + command).split():
        if len(line) + len(word) + 3 > WIDTH:
            lines.append(line + " \\")
            line = "       "
        line += " " + word
    return [*lines, line]


def _bounded(items: list[Any], limit: int) -> tuple[list[Any], list[str]]:
    left = len(items) - limit
    return items[:limit], [f"  ... {left} more"] if left > 0 else []


def _dollars(cents: int) -> str:
    return f"${cents / 100:.2f}"


def render_text(summary: Mapping[str, Any]) -> str:
    """A summary as ASCII text at most ``WIDTH`` columns wide."""
    lines = _listing_lines(summary) if "campaigns" in summary else _campaign_lines(summary)
    return "\n".join(line.rstrip() for line in lines).encode("ascii", "replace").decode()


def _listing_lines(summary: Mapping[str, Any]) -> list[str]:
    shown, more = _bounded(summary["campaigns"], MAX_CAMPAIGN_LINES)
    lines = []
    for entry in shown:
        line = f"{entry['campaign_id'] or WITHHELD}  {entry['state'].upper()}  {entry['headline']}"
        lines.append(line if len(line) <= WIDTH else line[: WIDTH - 3].rstrip() + "...")
    return [*lines, *more] or ["No campaigns on this page."]


def _campaign_lines(summary: Mapping[str, Any]) -> list[str]:
    cid = summary["campaign_id"] or "<campaign-id>"
    revision, as_of = summary["revision"], summary["as_of"]
    facts = [f"revision {revision}"] if revision is not None else []
    facts += [f"as of {as_of}"] if as_of else []
    head = f"Campaign {cid}  {summary['state'].upper()}"
    lines = _wrap(head + (f"  ({', '.join(facts)})" if facts else ""), "", "  ")
    for text in (summary["headline"], *summary["reasons"]):
        lines += _wrap(text, "  ")
    budget = summary["budget"]
    if all(value is not None for value in budget.values()):
        lines.append(
            f"  Budget: {_dollars(budget['settled_cents'])} settled, "
            f"{_dollars(budget['held_cents'])} held, cap {_dollars(budget['cap_cents'])}."
        )
    if summary["needs_you"]:
        lines.append("Needs you:")
        shown, more = _bounded(summary["needs_you"], MAX_LIST_LINES)
        for item in shown:
            where = f"{item['stage_key']}: " if item["stage_key"] else ""
            lines += _wrap(where + item["text"], "  - ")
        lines += more
    lines.append("Next steps:")
    shown, more = _bounded(summary["next_steps"], MAX_LIST_LINES)
    for step in shown:
        lines += _step_lines(step)
    lines += more
    stages = summary["stages"]
    if stages:
        done = sum(1 for stage in stages if stage["status"] in _FINISHED_STAGE)
        lines.append(f"Stages ({done} of {len(stages)} finished):")
        shown, more = _bounded(stages, MAX_STAGE_LINES)
        keys = [_clip(stage["stage_key"], 32) for stage in shown]
        names = [_clip(stage["status"] or "unknown", 17) for stage in shown]
        wide, narrow = max(map(len, keys)), max(map(len, names))
        for key, name, stage in zip(keys, names, shown, strict=True):
            lines += _wrap(stage["text"], f"  {key:<{wide}}  {name:<{narrow}}  ")
        lines += more
    lines.append("Add --owner-header <file> to each command.")
    last = f"Full record: {_GET.format(campaign_id=cid)}"
    if len(last) > WIDTH:
        last = last.replace(" --campaign-id", " \\\n  --campaign-id")
    return [*lines, *last.split("\n")]


def _clip(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 3] + "..."


# --- the command -------------------------------------------------------------------------------


def emit(transport: Any, arguments: Any, stream: Any) -> None:
    """Read what the summary needs and write it to ``stream``.

    Any fault becomes one line, a transport's ``ReviewError`` by its ``kind``. So the read that
    the command prints afterwards alone decides stdout and the exit code."""
    try:
        text = _read_and_summarize(transport, arguments)
    except Exception as error:  # noqa: BLE001 - the summary is an aid, never a reason to fail
        kind = _echo(getattr(error, "kind", None)) or type(error).__name__
        text = f"status summary unavailable ({kind})"
    if text:
        with contextlib.suppress(Exception):
            print(text, file=stream)


def _read_and_summarize(transport: Any, arguments: Any) -> str | None:
    project = getattr(arguments, "project_id", None)
    if project is not None:
        path = listing_path(project, arguments.offset, arguments.limit)
    else:
        path = f"/campaigns/{quote(arguments.campaign_id, safe='')}"
    status, body = transport("GET", path, None, None)
    if not 200 <= status < 300:
        return explain_refusal(status, body, project=project is not None)
    if project is not None:
        summary = summarize_listing(body)
    else:
        status, view = transport("GET", path + "/stage-status", None, None)
        summary = summarize_campaign(body, view if 200 <= status < 300 else None)
    if arguments.summary == "json":
        return json.dumps(summary, sort_keys=True)
    return render_text(summary)


def listing_path(project_id: str, offset: int, limit: int) -> str:
    query = urlencode({"offset": offset, "limit": limit})
    return f"/projects/{quote(project_id, safe='')}/campaigns?{query}"
