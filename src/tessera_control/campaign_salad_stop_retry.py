"""Retry a not-passed Salad run that the provider confirmed stopped and that kept nothing.

Today a Salad attempt whose live receipt did not pass, and that no narrower rule explains, fails
permanently as ``salad_not_passed`` and with it the stage. Many of those runs ended on Salad's side
or ours (a node lost and the stop or the reconnect could not be confirmed by the child, our own
control stalling) after the provider's own read confirmed the exact group stopped. A stage may opt
in (``retry.retry_salad_stopped_no_output``) to have such an attempt end as
``infra_salad_stopped_no_output`` instead: a fresh attempt (new operation, own claim and hold)
retries it within ``retry.infra_retries``, which the approved worst case already counts.

Every condition below must hold, else the attempt keeps ``salad_not_passed`` (fail closed). Only
control's own records are read; a field on the live receipt can refuse, never admit by itself:

* the verdict is ``failed`` with control's verify detail ``live receipt not passed: <reason>``,
  which control writes only after the route confirmed termination, the provider's read said
  ``stopped`` and a confirmed exited worker observation exists;
* the receipt's reason is in the closed table ``RETRYABLE_REASONS`` (an unconfirmed stop or
  reconnect, an unresolved run, a provider stop custody could not seal): never a workload's own
  failure, a non-zero exit, a start failure, a cancel, a create refusal or a platform fault;
* the executor's recorded guardian final is ``stopped``, or ``reconciled`` by the provider's own
  confirmed stop (never an operator attestation), and clean (no orphan, escalation, budget fence
  or unknown rate) with none of the records that select another class (a route deadline, an
  allocation timeout, a start failure, a container log, an output retained before a move, a
  safety-plane cause, a never-allocated frame);
* nothing was kept: no manifest on the attempt or its Salad row, no manifest or artifact under its
  grant, no passed receipt, no output named or hashed on it, no cancel that retained an output;
* the guardian's first stop cause is recorded: control's recorded final keeps it
  (``stop_cause``) and is read first; only a final without one falls back to the cause the
  receipt carries as the run read it (none recorded refuses: it may be a read from before the
  stop). That cause is a provider move or a safety-plane
  cause (never the stage's own deadline, a budget or cost cap, a control cancel, a retained output
  or the workload's failure) and the driver's cancel cause, if any, is one of our own liveness
  bounds or a platform refusal of a run the safety plane had already stopped for its own health
  or the provider had moved (``control_refused``, ``guardian_refusal``: the stop cause gate
  still applies, so neither admits by itself; never completion, the deadline, a budget or
  control's own stop);
* one narrower shape admits the stop cause ``control_cancel`` (the driver's own cancel): a route
  that never started. The driver's cancel class must be a liveness bound of ours
  (``PRESTART_LIVENESS_CANCEL_CAUSES``: the guardian not answering, silence, a control stall, an
  observe timeout), this driver must have recorded that cancel itself, the receipt must name a
  pre-start failure of the settle wait or the input ticket (never the create or the start
  dispatch), and control's own latest route record (read within
  the campaign's organization and project) must carry no ``start`` effect and no reallocation,
  and control must hold no ``start`` proxy claim for the route (committed before any provider
  start call).
  Anything unknown or unreadable refuses (``route_start_unproven``). The class
  ``rate_unreadable`` (the guardian could not read the published price for a transient cause,
  ADR 0298) is admitted under the same proof, and there the failed step may also be the start:
  the guardian refuses ``ready`` before the start is recorded, claimed or sent;
* the run never exited non-zero: a receipt naming a non-zero container exit refuses (that is the
  workload's failure and keeps its own class).

Outputs of the attempt are never accepted and its settlement is unchanged: it settles exactly as
the ``salad_not_passed`` attempt it was (the whole bounded hold on a clean final, or a recorded
charge). Nothing here writes.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import Any

from .campaign_infra_retry import INFRA_SALAD_STOPPED_NO_OUTPUT, SAFETY_STOP_CAUSES

# The detail control's verify step writes for a not-passed receipt with a confirmed stop
# (``SaladCampaignDriver.verify_outcome``); the runner stores it with a ``salad:`` prefix.
NOT_PASSED_DETAIL = "live receipt not passed: "
# Receipt reasons of a run that ended on an unresolved stop, reconnect or run, not on anything the
# stage decided (salad_live_check): the catch-all of the verify tail, the stop poll's own failure,
# the poll loop's failure and a provider-confirmed stop whose custody could not be sealed.
RETRYABLE_REASONS = frozenset(
    {
        "custody_stop_or_reconnect_unresolved",
        "stop_unresolved",
        "execution_or_output_unresolved",
        "provider_stopped_custody_unsealed",
    }
)
# The guardian's first stop causes that are not the stage's: a provider move, or the safety plane
# stopping for its own health (only a recorded cause admits; see ``_receipt_refusal``).
RETRYABLE_STOP_CAUSES = frozenset({"allocation_changed"}) | SAFETY_STOP_CAUSES
# The driver's own cancel causes that are liveness bounds of our infrastructure
# (salad_live_check.CANCEL_CAUSE_CLASSES), never completion, deadline, budget or control's stop.
RETRYABLE_CANCEL_CAUSES = frozenset(
    {
        "guardian_stop_cause",
        "silence_bound",
        "guardian_unavailable",
        "control_stall",
        "observe_timeout",
        # A platform refusal of a run already stopped for the safety plane's own health or moved
        # by the provider: admitted only together with such a recorded first stop cause.
        "control_refused",
        "guardian_refusal",
        # ADR 0298: the guardian could not read the published price for a transient cause, so it
        # refused the step and fenced nothing. A fresh attempt reads the price again and is
        # admitted only on a read one, so retrying never spends on an unread rate. ``budget``
        # stays out: a budget refusal, or a rate the guardian fenced on (``rate_unknown``), is a
        # decision about money that another attempt would only repeat.
        "rate_unreadable",
    }
)
# The driver's cancel classes that admit the guardian stop cause ``control_cancel`` (the driver's
# own cancel) for a route control's records prove never started: liveness bounds of our own
# infrastructure only, never a refusal, completion, deadline, budget or control's stop.
PRESTART_LIVENESS_CANCEL_CAUSES = frozenset(
    {"guardian_unavailable", "silence_bound", "control_stall", "observe_timeout"}
)
# The receipt's pre-start failure classes of a step strictly before the start dispatch, once the
# group exists stopped (salad_live_check.PRESTART_FAILURE_CLASSES): the settle wait and the input
# ticket. Never the create, the start dispatch or an unattributed wall-bound expiry.
PRESTART_NO_START_CLASSES = frozenset(
    {"group_unsettled", "ticket_mint_failed", "input_delivery_unconfirmed"}
)
# The driver's cancel class of a price the guardian could not read (ADR 0298). It admits a
# never-started route like a liveness bound does, also when the refused step was the start
# itself: the refusal comes at ``ready``, before any start effect, claim or send, and control's
# own records must prove that (``_never_started_refusal``).
RATE_UNREADABLE = "rate_unreadable"
RATE_UNREADABLE_NO_START_CLASSES = PRESTART_NO_START_CLASSES | {"start_failed"}
# The receipt's ``route_ended`` / reason of a container that exited non-zero (salad_live_check).
_EXITED_NONZERO = "container_exited_nonzero"
# Guardian final records that select a narrower class (or the stage's own failure).
_OTHER_CLASS_RECORDS = (
    "route_deadline",
    "allocation_timeout",
    "start_silent",
    "start_failure",
    "container_log",
    "retained_before_move",
    "safety_stop_cause",
    "never_allocated",
)


# The class of a not-passed run by the guardian's first stop cause (``workload_failed:<reason>``
# included), once no narrower rule and no retry rule took it.
_CLASS_BY_CAUSE = {
    "container_exited_nonzero": "salad_workload_exit_nonzero",
    **{
        f"workload_failed:{reason}": "salad_workload_failed"
        for reason in ("entry", "output", "output_plan", "manifest", "install")
    },
    **{
        f"workload_failed:{reason}": "salad_runtime_failed"
        for reason in ("custody", "input", "input_fetch", "fetch", "internal")
    },
    "workload_failed:entry_timeout": "salad_run_timeout",
    "workload_failed:deadline": "salad_run_timeout",
    "deadline": "salad_run_timeout",
    "cost_cap": "salad_cost_cap_reached",
    "total_cap": "salad_total_cap_reached",
    "allocation_changed": "salad_allocation_changed",
    "allocation_timeout": "salad_start_failed",
    "start_silent": "salad_start_failed",
    "start_failure_suspected": "salad_start_failed",
    **{cause: "salad_safety_stopped" for cause in SAFETY_STOP_CAUSES},
    "stop_only_recovery": "salad_safety_stopped",
}
_KILLED_EXIT_CODE = 137


def not_passed_class(final: object, receipt: object) -> str:
    """Why a not-passed run did not pass, from the guardian's recorded final; a name only, never a
    reason to retry. The live receipt's own stop cause is not evidence: the receipt only names a
    create or start that failed when the guardian recorded no cause but control's cancel."""
    final = final if type(final) is dict else {}
    receipt = receipt if type(receipt) is dict else {}
    cause = final.get("stop_cause") or final.get("reason")
    cause = cause if isinstance(cause, str) else None
    exit_code = final.get("workload_exit_code")
    named = _CLASS_BY_CAUSE.get(cause or "")
    # The exit code explains only a run nothing else stopped first: a stop kills the child too.
    own_exit = cause in ("workload_failed:entry", "container_exited_nonzero") or (
        named is None and cause != "control_cancel"
    )
    if own_exit and type(exit_code) is int and exit_code != 0:
        killed = exit_code == _KILLED_EXIT_CODE
        return "salad_workload_killed" if killed else "salad_workload_exit_nonzero"
    if named is not None:
        return named
    if receipt.get("create_rejection") is not None:
        return "salad_create_rejected"
    if receipt.get("prestart_failure") is not None:
        return "salad_launch_failed"
    return "salad_control_cancelled" if cause == "control_cancel" else "salad_stop_cause_unrecorded"


def not_passed_reason(detail: object) -> str | None:
    """The receipt reason inside control's ``live receipt not passed`` detail, else None."""
    text = str(detail or "").removeprefix("salad:")
    if not text.startswith(NOT_PASSED_DETAIL):
        return None
    return text[len(NOT_PASSED_DETAIL) :].split(";", 1)[0].strip() or None


def stopped_no_output_refusal(
    connection: sqlite3.Connection,
    attempt: Mapping[str, Any],
    detail: object,
) -> str | None:
    """``None`` when the not-passed attempt may end as ``infra_salad_stopped_no_output``; else the
    closed code of the first condition that keeps it ``salad_not_passed``. Pure read."""
    if attempt.get("salad_verdict") != "failed":
        return "verdict_not_failed"
    reason = not_passed_reason(detail)
    if reason is None:
        return "not_a_confirmed_stop_detail"
    if reason not in RETRYABLE_REASONS:
        return "reason_not_retryable"
    row = connection.execute(
        """SELECT guardian_final_json, live_receipt_json, manifest_id
        FROM campaign_salad_attempts WHERE attempt_id=?""",
        (attempt.get("id"),),
    ).fetchone()
    if row is None:
        return "no_salad_record"
    refusal = _final_refusal(row["guardian_final_json"])
    if refusal is not None:
        return refusal
    if row["manifest_id"] is not None or attempt.get("manifest_id") is not None:
        return "output_collected"
    grant_id = attempt.get("grant_id")
    if grant_id is None:
        return "no_grant"
    for table in ("artifact_manifests", "artifacts"):
        if (
            connection.execute(
                f"SELECT 1 FROM {table} WHERE grant_id=? LIMIT 1", (grant_id,)
            ).fetchone()
            is not None
        ):
            return "output_collected"
    refusal = _receipt_refusal(
        row["live_receipt_json"], recorded_stop_cause(row["guardian_final_json"])
    )
    if refusal == _PRESTART_CANDIDATE:
        refusal = _never_started_refusal(connection, attempt)
    return refusal


# Internal marker: the receipt's only obstacle is a ``control_cancel`` stop cause of a pre-start
# liveness cancel; admitted only when control's own route record proves no start.
_PRESTART_CANDIDATE = "stop_cause_not_retryable:prestart"


def _never_started_refusal(
    connection: sqlite3.Connection, attempt: Mapping[str, Any]
) -> str | None:
    """``None`` when control's latest route record for the attempt (read within the campaign's
    organization and project) carries no ``start`` effect and no reallocation, and control holds
    no ``start`` proxy claim for the route; else the closed refusal. Unknown or unreadable
    refuses."""
    refused = "route_start_unproven"
    campaign_id = attempt.get("campaign_id")
    if campaign_id is None or attempt.get("id") is None:
        return refused
    try:
        row = connection.execute(
            "SELECT route_id FROM campaign_salad_attempts WHERE attempt_id=?",
            (attempt["id"],),
        ).fetchone()
        if row is None or row["route_id"] is None:
            return refused
        found = connection.execute(
            """SELECT e.payload_json FROM events e JOIN campaigns c ON c.id=?
            WHERE e.event_type='remote_execution.state' AND e.org_id=c.org_id
            AND +e.project_id=c.project_id AND json_extract(e.payload_json,'$.id')=?
            ORDER BY e.cursor DESC LIMIT 1""",
            (campaign_id, row["route_id"]),
        ).fetchone()
        state = None if found is None else json.loads(found["payload_json"])
        # A start claim is committed before any provider start call: one (even one refused
        # later) means the start may have reached the provider.
        claimed = connection.execute(
            """SELECT 1 FROM events e JOIN campaigns c ON c.id=?
            WHERE e.event_type='salad_proxy.claim' AND e.org_id=c.org_id
            AND +e.project_id=c.project_id AND json_extract(e.payload_json,'$.route_id')=?
            AND json_extract(e.payload_json,'$.action')='start' LIMIT 1""",
            (campaign_id, row["route_id"]),
        ).fetchone()
        if claimed is not None:
            return refused
    except (sqlite3.Error, TypeError, ValueError):
        return refused
    effects = state.get("effects") if type(state) is dict else None
    if (
        type(effects) is not list
        or state.get("reallocated")
        or any(type(e) is not dict or e.get("action") == "start" for e in effects)
    ):
        return refused
    return None


def recorded_stop_cause(text: object) -> str | None:
    """The guardian's first stop cause as control's recorded final keeps it (``stop_cause``),
    else None (no cause recorded, a final recorded before the field existed, or unreadable)."""
    from .campaign_store import _GuardianFinal

    try:
        return _GuardianFinal.model_validate_json(text).stop_cause if text is not None else None
    except ValueError:
        return None


def _final_refusal(text: object) -> str | None:
    from .campaign_store import _GuardianFinal
    from .salad_guardian import RECONCILE_PROVIDER

    if text is None:
        return "no_guardian_final"
    try:
        final = _GuardianFinal.model_validate_json(text)
    except ValueError:
        return "guardian_final_unreadable"
    if final.status != "stopped" and not (
        final.status == "reconciled" and final.reason == RECONCILE_PROVIDER
    ):
        return "guardian_stop_not_confirmed"
    if final.orphan or final.escalation_pending or final.budget_fenced or final.rate_unknown:
        return "guardian_final_not_clean"
    if any(getattr(final, name) is not None for name in _OTHER_CLASS_RECORDS):
        return "guardian_final_names_other_class"
    return None


def _receipt_refusal(text: object, first_cause: str | None = None) -> str | None:
    try:
        receipt = json.loads(text or "null")
    except (TypeError, ValueError):
        return "live_receipt_unreadable"
    if type(receipt) is not dict:
        return "live_receipt_unreadable"
    cancel = receipt.get("control_cancel")
    if (
        receipt.get("status") == "passed"
        or receipt.get("outputs")
        or receipt.get("output_sha256") is not None
        or (type(cancel) is dict and cancel.get("output_retained") is True)
    ):
        return "output_retained"
    if _EXITED_NONZERO in (receipt.get("route_ended"), receipt.get("reason")):
        # The workload's own non-zero exit: never retried here, whatever else the receipt says.
        return "container_exited_nonzero"
    # The guardian's first cause on control's recorded final wins; only a final without one
    # (recorded before the field existed, or no cause at all) falls back to the receipt's.
    cause = first_cause if first_cause is not None else receipt.get("guardian_stop_cause")
    if cause is None:
        # The receipt starts with no cause and keeps the last one the run read, so a missing
        # cause may be a read made before the stop: it never says whose stop it was. The
        # guardian keeps its first cause, so a recorded one is that first cause.
        return "stop_cause_unrecorded"
    cancel_cause = receipt.get("cancel_cause")
    if cause == "control_cancel" and _prestart_liveness_cancel(receipt):
        # The driver's own cancel of a route that failed before start on our liveness: the
        # caller admits it only once control's own route record proves no start.
        return _PRESTART_CANDIDATE
    if cause not in RETRYABLE_STOP_CAUSES:
        return "stop_cause_not_retryable"
    if cancel_cause is not None and (
        type(cancel_cause) is not dict or cancel_cause.get("class") not in RETRYABLE_CANCEL_CAUSES
    ):
        return "cancel_cause_not_retryable"
    return None


def _prestart_liveness_cancel(receipt: Mapping[str, Any]) -> bool:
    """The receipt says this driver itself cancelled a route that failed before its start
    dispatch, on one of our liveness bounds, or up to it on an unreadable price (never admits by
    itself: see the caller)."""
    cancel = receipt.get("cancel_cause")
    failure = receipt.get("prestart_failure")
    if type(cancel) is not dict or type(failure) is not dict:
        return False
    if cancel.get("class") == RATE_UNREADABLE:
        steps = RATE_UNREADABLE_NO_START_CLASSES
    elif cancel.get("class") in PRESTART_LIVENESS_CANCEL_CAUSES:
        steps = PRESTART_NO_START_CLASSES
    else:
        return False
    return (
        receipt.get("cancel_recorded_by_driver") is True
        and failure.get("class") in steps
        and receipt.get("create_rejection") is None
    )


def retry_detail(detail: object) -> str:
    """The attempt's detail under the retryable class (the original detail kept after it)."""
    text = str(detail or "").removeprefix("salad:")
    return (
        f"{INFRA_SALAD_STOPPED_NO_OUTPUT}: the provider confirmed the exact group stopped and no "
        f"output was kept; {text}"
    )[:500]


# v0.149.0: the driver's cancel classes of a stop control itself caused by fencing a lease during
# a control stall (salad_live_check.CANCEL_CAUSE_CLASSES): our liveness bounds and a platform
# refusal of a fenced lease. Never completion, the deadline, a budget, prestart or an error.
CONTROL_FENCE_CANCEL_CAUSES = frozenset(
    {
        "control_cancel_requested",
        "control_refused",
        "control_stall",
        "silence_bound",
        "guardian_unavailable",
        "observe_timeout",
    }
)
# Control's own records of a decision to stop the campaign or a stage (an owner, agent or
# operator cancel, a steering stop, a sibling-failure or budget stop): any one refuses.
_DECISION_EVENTS = (
    "campaign.cancel_requested",
    "campaign.stage_cancel_requested",
    "campaign.stopping",
)
# Control's record of a cancel command for one grant (``execution.grant_cancel_requested``).
_GRANT_CANCEL_EVENT = "execution.grant_cancel_requested"
CONTROL_FENCE_RULE = "control_fence_nothing_ran"
STOPPED_NO_OUTPUT_RULE = "stopped_no_output"


def control_fence_nothing_ran_refusal(
    connection: sqlite3.Connection,
    attempt: Mapping[str, Any],
    detail: object,
) -> str | None:
    """``None`` when a not-passed attempt control itself fenced (its lease lapsed during a
    control stall) and whose guardian records positively show nothing ran may end as
    ``infra_salad_stopped_no_output`` without the stage's opt-in; else the closed code of the
    first unmet condition (the attempt keeps ``salad_not_passed``). Pure read; unknown refuses."""
    from .campaign_infra_retry import _events_show_no_exit, receipt_nothing_ran
    from .salad_events import closed_record

    if attempt.get("salad_verdict") != "failed":
        return "verdict_not_failed"
    reason = not_passed_reason(detail)
    if reason is None:
        return "not_a_confirmed_stop_detail"
    if reason not in RETRYABLE_REASONS:
        return "reason_not_retryable"
    try:
        row = connection.execute(
            """SELECT guardian_final_json, live_receipt_json, manifest_id
            FROM campaign_salad_attempts WHERE attempt_id=?""",
            (attempt.get("id"),),
        ).fetchone()
    except sqlite3.Error:
        return "no_salad_record"
    if row is None:
        return "no_salad_record"
    refusal = _final_refusal(row["guardian_final_json"])
    if refusal is not None:
        return refusal
    if row["manifest_id"] is not None or attempt.get("manifest_id") is not None:
        return "output_collected"
    grant_id = attempt.get("grant_id")
    if grant_id is None:
        return "no_grant"
    for table in ("artifact_manifests", "artifacts"):
        if (
            connection.execute(
                f"SELECT 1 FROM {table} WHERE grant_id=? LIMIT 1", (grant_id,)
            ).fetchone()
            is not None
        ):
            return "output_collected"
    try:
        receipt = json.loads(row["live_receipt_json"] or "null")
        final = json.loads(row["guardian_final_json"])
    except (TypeError, ValueError):
        return "live_receipt_unreadable"
    if type(receipt) is not dict or type(final) is not dict:
        return "live_receipt_unreadable"
    cancel = receipt.get("control_cancel")
    if (
        receipt.get("status") == "passed"
        or receipt.get("outputs")
        or receipt.get("output_sha256") is not None
        or (type(cancel) is dict and cancel.get("output_retained") is True)
    ):
        return "output_retained"
    if receipt.get("custody_work_begun") is None:
        return "custody_word_missing"
    if not receipt_nothing_ran(receipt):
        return "custody_or_exit_recorded"
    if final.get("workload_exit_code") is not None:
        return "workload_exit_recorded"
    if final.get("start_events") is None:
        return "start_events_missing"
    events = closed_record(final.get("start_events"))
    if events is None:
        return "start_events_unreadable"
    # Fail closed (owner decision): an events read that was not answered (``unavailable``,
    # ``log_quota_exhausted`` or anything but ``read``/``empty``) is no evidence that nothing
    # exited, so it refuses.
    if events["outcome"] not in ("read", "empty"):
        return "start_events_unreadable"
    if not _events_show_no_exit(final.get("start_events")):
        return "start_events_show_exit"
    if _EXITED_NONZERO in (receipt.get("route_ended"), receipt.get("reason")):
        return "container_exited_nonzero"
    if receipt.get("create_rejection") is not None:
        return "create_rejection"
    recorded = recorded_stop_cause(row["guardian_final_json"])
    cause = recorded if recorded is not None else receipt.get("guardian_stop_cause")
    if cause is None:
        return "stop_cause_unrecorded"
    if cause != "control_cancel":
        return "stop_cause_not_control_cancel"
    cancel_cause = receipt.get("cancel_cause")
    if type(cancel_cause) is not dict or cancel_cause.get("class") not in (
        CONTROL_FENCE_CANCEL_CAUSES
    ):
        return "cancel_cause_not_liveness"
    return _fence_origin_refusal(connection, attempt, grant_id)


def _fence_origin_refusal(
    connection: sqlite3.Connection, attempt: Mapping[str, Any], grant_id: object
) -> str | None:
    """``None`` when control's own records show a liveness fence, not a decision.

    Always: the campaign is still ``running`` with no stop reason and no cancel, stage-cancel or
    stopping event. Then one of two positive records:

    - before the route: the runner's own pre-route unwind requeued the attempt for a lease or
      worker lapse (``REQUEUE_EVENT``) and no cancel command exists for the grant; or
    - after the route started, an ordered chain, every link read from control's rows:
      the grant's latest lease lapsed unrenewed (``expires_at``) -> then exactly one cancel
      command for the grant, written by the route's own executor worker (the event's actor is the
      operation's worker principal and the route state's ``stop_provenance`` says
      ``cancel_authority == "executor_worker"`` for that principal) -> then the grant was
      reconciled; and this process's own stall record (``control_stall``) overlaps the lease's
      last renewal window, so a recorded control stall overlapped the lapse.

    A cancel by anyone else (a person, the campaign, an agent, an operator) refuses, as does a
    missing, unordered or unreadable link. A refused lease renewal leaves no durable row, and the
    stall record is in process only: after a control restart the lapse cannot be attributed and
    the rule refuses (``control_stall_unrecorded``)."""
    from . import control_stall
    from .campaign_salad_lease_lapse import LAPSE_REASONS, REQUEUE_EVENT
    from .store import _parse_utc

    campaign_id = attempt.get("campaign_id")
    if campaign_id is None or attempt.get("id") is None:
        return "fence_origin_unproven"
    try:
        campaign = connection.execute(
            "SELECT status, stop_reason, project_id FROM campaigns WHERE id=?", (campaign_id,)
        ).fetchone()
        if campaign is None:
            return "fence_origin_unproven"
        if campaign["status"] != "running" or campaign["stop_reason"] is not None:
            return "campaign_stopping"
        marks = ",".join("?" for _ in _DECISION_EVENTS)
        if connection.execute(
            f"""SELECT 1 FROM events WHERE +project_id=? AND event_type IN ({marks})
            AND json_extract(payload_json,'$.campaign_id')=? LIMIT 1""",
            (campaign["project_id"], *_DECISION_EVENTS, campaign_id),
        ).fetchone():
            return "campaign_stopping"
        cancels = connection.execute(
            """SELECT actor_principal_id, created_at FROM events WHERE +project_id=?
            AND event_type=? AND json_extract(payload_json,'$.grant_id')=? ORDER BY cursor""",
            (campaign["project_id"], _GRANT_CANCEL_EVENT, grant_id),
        ).fetchall()
        requeued = connection.execute(
            """SELECT json_extract(payload_json,'$.reason') AS reason FROM events
            WHERE +project_id=? AND event_type=? AND json_extract(payload_json,'$.campaign_id')=?
            AND json_extract(payload_json,'$.attempt_id')=? LIMIT 1""",
            (campaign["project_id"], REQUEUE_EVENT, campaign_id, attempt["id"]),
        ).fetchone()
        if requeued is not None and requeued["reason"] in LAPSE_REASONS:
            return "grant_cancel_requested" if cancels else None
        route = connection.execute(
            """SELECT sa.route_id, o.worker_principal_id, o.org_id, o.project_id, o.grant_id
            FROM campaign_salad_attempts sa
            JOIN external_operations o ON o.operation_id=sa.operation_id
            WHERE sa.attempt_id=?""",
            (attempt["id"],),
        ).fetchall()
        if len(route) != 1 or route[0]["grant_id"] != grant_id:
            return "grant_cancel_requested" if cancels else "fence_origin_unproven"
        worker = route[0]["worker_principal_id"]
        if not cancels:
            return "worker_cancel_unrecorded"
        if worker is None or [c["actor_principal_id"] for c in cancels] != [worker]:
            return "grant_cancel_requested"
        state = connection.execute(
            """SELECT payload_json FROM events WHERE event_type='remote_execution.state'
            AND org_id=? AND project_id=? AND json_extract(payload_json,'$.id')=?
            ORDER BY cursor DESC LIMIT 1""",
            (route[0]["org_id"], route[0]["project_id"], route[0]["route_id"]),
        ).fetchone()
        provenance = None if state is None else json.loads(state["payload_json"])
        provenance = provenance.get("stop_provenance") if type(provenance) is dict else None
        if (
            type(provenance) is not dict
            or provenance.get("cancel_authority") != "executor_worker"
            or provenance.get("worker_principal_id") != worker
        ):
            return "grant_cancel_requested"
        grant = connection.execute(
            "SELECT status, reconciled_at FROM execution_grants WHERE id=?", (grant_id,)
        ).fetchone()
        lease = connection.execute(
            """SELECT renewed_at, expires_at FROM execution_leases WHERE grant_id=?
            ORDER BY epoch DESC LIMIT 1""",
            (grant_id,),
        ).fetchone()
        if grant is None or lease is None or grant["reconciled_at"] is None:
            return "fence_origin_unproven"
        renewed = _parse_utc(str(lease["renewed_at"]))
        lapsed = _parse_utc(str(lease["expires_at"]))
        cancelled = _parse_utc(str(cancels[0]["created_at"]))
        stopped = _parse_utc(str(grant["reconciled_at"]))
    except (sqlite3.Error, AttributeError, KeyError, TypeError, ValueError):
        return "fence_origin_unproven"
    # Ordered: last renewal -> soft expiry passed unrenewed -> the worker's cancel -> the stop.
    if not (renewed < lapsed < cancelled <= stopped):
        return "fence_origin_unproven"
    # The lapse is control's: a stall this process recorded overlaps the renewal window.
    if not control_stall.stalled_seconds(renewed, lapsed) > 0:
        return "control_stall_unrecorded"
    return None


def control_fence_retry_detail(detail: object) -> str:
    """The attempt's detail when control's own liveness fence stopped a run that never began."""
    text = str(detail or "").removeprefix("salad:")
    return (f"{INFRA_SALAD_STOPPED_NO_OUTPUT}: control fenced the lease; nothing ran; {text}")[:500]


# ADR 0328: the bounded resubmission of a reported custody failure nothing explains.
CUSTODY_RESUBMIT_RULE = "custody_unexplained"
# The closed code of an attempt that is not this shape at all (never recorded as a refusal).
NOT_CUSTODY_SHAPE = "not_a_reported_custody_failure"


def custody_resubmit_refusal(
    connection: sqlite3.Connection,
    attempt: Mapping[str, Any],
    *,
    hold_cents: int,
    infra_retries: int,
    attempt_numbers: int,
) -> str | None:
    """``None`` when a not-passed attempt may end as ``infra_salad_custody_unexplained`` (ADR
    0328); else the closed code of the first unmet condition (the attempt keeps
    ``salad_not_passed``). Pure read; unknown or unreadable refuses.

    The shape (else ``NOT_CUSTODY_SHAPE``): verdict ``failed``; the guardian's recorded first
    stop cause is exactly ``workload_failed:custody`` (never ``input``, ``input_fetch``,
    ``entry``, ``entry_timeout``, ``output``, ``manifest`` or ``install``); no exit code on the
    attempt or the final; no manifest on the attempt or its Salad row, no manifest or artifact
    under its grant, no output on the final or the receipt; no status line naming the entry.

    The bounds, each read here and again in the transaction that writes the attempt:

    * the guardian refused none of the frame's output calls for its content
      (``output_content_refused``);
    * fewer than MAX_CUSTODY_RESUBMITS of the stage's other attempts already ended in this class
      (``resubmits_spent``; the count is the stage's own attempt rows, so it survives restarts);
    * an infrastructure retry is left (``infra_retries_spent``) and an attempt number is left
      (``attempt_numbers_spent``);
    * the campaign's budget cap covers every hold and settlement so far plus one more whole hold
      of this stage (``budget_would_not_cover``): the worst case of the resubmission."""
    from .campaign_infra_retry import (
        INFRA_SALAD_CUSTODY_UNEXPLAINED,
        MAX_CUSTODY_RESUBMITS,
        infra_attempts,
    )
    from .campaign_provider_salad import reported_custody_reason

    if attempt.get("salad_verdict") != "failed":
        return NOT_CUSTODY_SHAPE
    if attempt.get("exit_code") is not None or attempt.get("manifest_id") is not None:
        return NOT_CUSTODY_SHAPE
    try:
        row = connection.execute(
            """SELECT guardian_final_json, live_receipt_json, manifest_id
            FROM campaign_salad_attempts WHERE attempt_id=?""",
            (attempt.get("id"),),
        ).fetchone()
        if row is None or row["manifest_id"] is not None:
            return NOT_CUSTODY_SHAPE
        final = json.loads(row["guardian_final_json"] or "null")
        receipt = json.loads(row["live_receipt_json"] or "null")
    except (sqlite3.Error, ValueError, TypeError):
        return NOT_CUSTODY_SHAPE
    if reported_custody_reason(final, receipt) != "custody":
        return NOT_CUSTODY_SHAPE
    grant_id = attempt.get("grant_id")
    if grant_id is None:
        return NOT_CUSTODY_SHAPE
    for table in ("artifact_manifests", "artifacts"):
        if (
            connection.execute(
                f"SELECT 1 FROM {table} WHERE grant_id=? LIMIT 1", (grant_id,)
            ).fetchone()
            is not None
        ):
            return NOT_CUSTODY_SHAPE
    stall = final.get("output_stall")
    if stall is not None and (type(stall) is not dict or stall.get("content_refused") != 0):
        return "output_content_refused"
    campaign_id, key = attempt.get("campaign_id"), attempt.get("stage_key")
    others = [
        other
        for other in connection.execute(
            "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? AND stage_key=?",
            (campaign_id, key),
        ).fetchall()
        if other["id"] != attempt.get("id")
    ]
    spent = sum(1 for other in others if other["failure_class"] == INFRA_SALAD_CUSTODY_UNEXPLAINED)
    if spent >= MAX_CUSTODY_RESUBMITS:
        return "resubmits_spent"
    if infra_attempts(others) >= infra_retries:
        return "infra_retries_spent"
    stage = connection.execute(
        "SELECT attempts_used FROM campaign_stages WHERE campaign_id=? AND stage_key=?",
        (campaign_id, key),
    ).fetchone()
    campaign = connection.execute(
        "SELECT held_cents, settled_cents, budget_cap_cents FROM campaigns WHERE id=?",
        (campaign_id,),
    ).fetchone()
    if stage is None or campaign is None:
        return "budget_would_not_cover"
    if stage["attempts_used"] >= attempt_numbers:
        return "attempt_numbers_spent"
    money = (campaign["held_cents"], campaign["settled_cents"], campaign["budget_cap_cents"])
    if any(type(value) is not int for value in (*money, hold_cents)) or hold_cents < 0:
        return "budget_would_not_cover"
    if money[0] + money[1] + hold_cents > money[2]:
        return "budget_would_not_cover"
    return None


def custody_resubmit_detail(detail: object) -> str:
    """The attempt's detail when a reported custody failure nothing explains is resubmitted."""
    from .campaign_infra_retry import INFRA_SALAD_CUSTODY_UNEXPLAINED, MAX_CUSTODY_RESUBMITS

    text = str(detail or "").removeprefix("salad:")
    return (
        f"{INFRA_SALAD_CUSTODY_UNEXPLAINED}: the runtime reported a custody failure with no "
        "exit code and nothing kept; the stage's own code never reports custody; resubmitted "
        f"(at most {MAX_CUSTODY_RESUBMITS} per stage); {text}"
    )[:500]
