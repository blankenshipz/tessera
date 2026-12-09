"""A verified run's own outputs are not late because its own completion stop fenced its grant.

The Salad live check always stops its own route when it ends. After a clean, verified run it
records that stop through its reduce-only worker cancel (ADR 0075), which fences the grant
(``cancel_requested``, epoch moved) before the executor can import the sealed custody and upload
the outputs: custody seals only once the exact group is stopped. ``ArtifactStore._late`` judges
each file when its upload is registered and, seeing a grant that is not active, marks every
output of every normal completion late, and a late output is never evidence (DESIGN 6.1). So
a finished, paid, verified run could not be measured.

:func:`assess_operation` applies one explicit rule (``completion-output-on-time-v1``) to the
stored records of one operation, from control-plane records only. A late output (and its
manifest) is on time when every guard holds:

* :func:`completion_evidence` holds: the receipt is a verified pass whose cancel cause is the
  closed ``execution_complete`` token; the route's stop is its own dispatcher worker's, the
  provider confirmed the exact group stopped and the route was never moved; the grant's one
  cancel transition is that worker's (no user, operator, campaign, deadline or revoke cancel
  came first); the manifest is the operation's own, not partial, lists exactly the receipt's
  outputs and is custody-released ``retain_quarantined`` at its digest;
* the run positively ended clean (:func:`clean_exit_refusal`): the executor's recorded
  guardian final is present, ``stopped`` / ``exact_terminal_and_sealed`` with no orphan,
  allocation change, escalation or failure/cut/move record, and every exit code control holds
  for the operation (guardian start events, the worker's exit reports, a run receipt) is 0. A
  missing final or a platform kill first (``[137, ...]``) is refused. Salad records no literal
  code 0 for a normal completion (the guardian stops the group at output retention), and none
  is inferred;
* that one fence was recorded inside the grant and lease lifetime (at or before the grant's
  expiry and the lease's last renewed expiry), and it moved the grant to a later epoch than
  the lease's own;
* control holds the lease's confirmed exit, and the provider-observed exit time it names is at
  or before ``min(grant expiry, lease expiry)`` (and not after the report's own record time);
* in production order (fence -> confirmed stop -> upload -> exit report) each late file
  registered at or after the fence and within ``MAX_EXTENDED_HOLD_SECONDS`` of the exit (the
  ADR 0064 hold); if the exit was reported before the upload, within
  ``OUTPUT_REGISTRATION_GRACE_SECONDS`` of that report. The grace is an extra limit, never the
  reason a file is on time;
* each file is the lease's own (grant, lease, epoch, operation, worker), listed in the manifest
  at its sha256 and size, and the task is still the granted one (revision, plan, approved).

Anything else leaves the flag as it is, with a closed refusal code. A real cancel, a moved
route, a failed or killed run, a partial manifest or an expiry before the stop is never
re-judged. Stored data that does not parse is a refusal, never an exception.

:func:`rejudge_operation` writes the result: ``late`` 1 -> 0 on each qualifying file and on the
manifest, with one ``artifact.late_rejudged`` event naming the rule, the cause and the evidence.
It never grants, leases, starts or settles anything, and is idempotent (a second call finds
nothing late). Three callers apply it: control's acceptance of the run's success
(``record_admitted_resolution``), a derive of a still-late output, and the owner's audited
``rejudge-late-outputs`` command for rows stored before this rule.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from .artifact_limits import MAX_EXTENDED_HOLD_SECONDS, OUTPUT_REGISTRATION_GRACE_SECONDS

RULE = "completion-output-on-time-v1"
REJUDGED_EVENT = "artifact.late_rejudged"
# Who applied the rule (closed): the run's success acceptance, a derive, the owner's command.
CAUSES = frozenset({"resolve", "derive", "operator"})


def _utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp has no offset")
    return parsed.astimezone(UTC)


def _refused(code: str, operation_id: str | None = None) -> dict[str, Any]:
    return {"operation_id": operation_id, "verdict": "refused", "refusal": code, "artifacts": []}


def assess_operation(connection: sqlite3.Connection, operation_id: str) -> dict[str, Any]:
    """A pure read: the rule's verdict for one operation's outputs.

    ``verdict`` is ``rejudge`` (some late file qualifies), ``on_time`` (nothing is late) or
    ``refused`` (with a closed ``refusal``). ``artifacts`` lists each manifest file with its
    stored ``late`` flag and whether the rule makes it on time. Stored data that does not parse
    (or has the wrong shape) is a refusal, never an exception: the resolution transaction that
    applies the rule must never abort on it."""
    try:
        return _assess(connection, operation_id)
    except (KeyError, TypeError, ValueError, AttributeError):
        return _refused("stored_record_unreadable", operation_id)


def clean_exit_refusal(final_json: str | None) -> str | None:
    """None when the executor's recorded guardian final positively shows a clean end of the
    run, else the closed refusal code. A pure check of one stored record.

    Salad records no exit code for a normal completion: the guardian stops the exact group as
    soon as every approved output is retained (``SaladGuardian.complete``), so a literal code 0
    is never on record and is never inferred here. What is required instead is the guardian's
    own positive record that the run ended cleanly: a final that is present and readable,
    ``stopped`` with ``exact_terminal_and_sealed`` (the provider confirmed the exact group
    stopped and custody sealed), with no orphan, allocation change or escalation, and none of the
    records of a failed, cut, moved or never-started run. Any exit code the guardian did record
    must be 0: a platform kill or stop first (``[137, ...]``, ``[143, ...]``) is refused here,
    unlike ``nonzero_exit_codes`` (which keeps it out of the workload-failure class)."""
    from .salad_events import closed_record

    if not final_json:
        return "guardian_final_missing"
    final = json.loads(final_json)
    if not isinstance(final, dict):
        return "guardian_final_unreadable"
    if (
        final.get("status") != "stopped"
        or final.get("reason") != "exact_terminal_and_sealed"
        or final.get("orphan") is not False
        or final.get("allocation_uncertain") is not False
        or final.get("escalation_pending") is not False
        or any(final.get(key) is not None for key in _UNCLEAN_FINAL_RECORDS)
    ):
        return "guardian_final_not_clean"
    events = final.get("start_events")
    if events is not None:
        closed = closed_record(events)
        if closed is None:
            return "guardian_final_unreadable"
        if any(code != 0 for code in closed["exit_codes"]):
            return "exit_not_clean"
    return None


# Present in a guardian final only for a run that failed, was cut, moved, stopped for the safety
# plane's own health or never started (``campaign_salad_commands._GuardianFinal``).
_UNCLEAN_FINAL_RECORDS = (
    "allocation_timeout",
    "route_deadline",
    "start_failure",
    "safety_stop_cause",
    "retained_before_move",
    "never_allocated",
    "container_log",
)


def _recorded_exit_codes(connection: sqlite3.Connection, operation_id: str) -> list[int]:
    """Every exit code control holds for the operation: the worker's confirmed-exit reports and
    a run receipt. Salad records none for a normal completion; any that is recorded counts."""
    codes = [
        int(row["code"])
        for row in connection.execute(
            """SELECT json_extract(payload_json,'$.exit_code') AS code FROM events
            WHERE event_type='execution.observation_reported'
            AND json_extract(payload_json,'$.operation_id')=?
            AND json_extract(payload_json,'$.exit_code') IS NOT NULL""",
            (operation_id,),
        )
    ]
    codes += [
        int(row["exit_code"])
        for row in connection.execute(
            "SELECT exit_code FROM execution_run_receipts WHERE operation_id=?"
            " AND exit_code IS NOT NULL",
            (operation_id,),
        )
    ]
    return codes


def _assess(connection: sqlite3.Connection, operation_id: str) -> dict[str, Any]:
    from .campaign_completion_cancel import completion_evidence

    evidence, refusal = completion_evidence(connection, operation_id)
    if evidence is None:
        return _refused(refusal, operation_id)
    manifest = connection.execute(
        "SELECT * FROM artifact_manifests WHERE id=?", (evidence["manifest_id"],)
    ).fetchone()
    grant = connection.execute(
        "SELECT * FROM execution_grants WHERE id=?", (evidence["grant_id"],)
    ).fetchone()
    lease = (
        None
        if manifest is None
        else connection.execute(
            "SELECT * FROM execution_leases WHERE id=?", (manifest["lease_id"],)
        ).fetchone()
    )
    if (
        manifest is None
        or grant is None
        or lease is None
        or lease["grant_id"] != grant["id"]
        or manifest["epoch"] != lease["epoch"]
        or manifest["worker_principal_id"] != lease["worker_principal_id"]
    ):
        return _refused("lease_mismatch", operation_id)
    salad = connection.execute(
        "SELECT guardian_final_json FROM campaign_salad_attempts WHERE operation_id=?",
        (operation_id,),
    ).fetchone()
    try:
        unclean = clean_exit_refusal(None if salad is None else salad["guardian_final_json"])
    except ValueError:
        unclean = "guardian_final_unreadable"
    if unclean is not None:
        return _refused(unclean, operation_id)
    if any(code != 0 for code in _recorded_exit_codes(connection, operation_id)):
        return _refused("exit_not_clean", operation_id)
    window_end = min(_utc(grant["expires_at"]), _utc(lease["expires_at"]))
    fences = connection.execute(
        """SELECT created_at, payload_json FROM events
        WHERE event_type='execution.grant_cancel_requested' AND org_id=?
        AND json_extract(payload_json,'$.grant_id')=?""",
        (_org(connection, grant), grant["id"]),
    ).fetchall()
    # completion_evidence already proved there is exactly one, by the dispatcher worker.
    if len(fences) != 1:
        return _refused("cancel_not_driver_completion", operation_id)
    try:
        fenced_at = _utc(fences[0]["created_at"])
        fence_epoch = json.loads(fences[0]["payload_json"]).get("epoch")
    except (AttributeError, TypeError, ValueError):
        return _refused("fence_unreadable", operation_id)
    if type(fence_epoch) is not int or fence_epoch <= lease["epoch"]:
        return _refused("fence_epoch_mismatch", operation_id)
    if fenced_at > window_end:
        return _refused("fence_outside_grant_window", operation_id)
    task = connection.execute(
        "SELECT revision, status, current_plan_digest FROM tasks WHERE id=?", (grant["task_id"],)
    ).fetchone()
    if (
        task is None
        or task["revision"] != grant["task_revision"]
        or task["status"] != "approved"
        or task["current_plan_digest"] != grant["plan_digest"]
        or manifest["plan_digest"] != grant["plan_digest"]
    ):
        return _refused("task_changed", operation_id)
    try:
        exits = [
            (_utc(row["observed_at"]), _utc(row["recorded_at"]))
            for row in connection.execute(
                """SELECT observed_at, recorded_at FROM execution_observations
                WHERE lease_id=? AND epoch=? AND observed_state='exited'
                AND termination_confirmed=1""",
                (lease["id"], lease["epoch"]),
            )
        ]
    except (TypeError, ValueError):
        return _refused("exit_unreadable", operation_id)
    if not exits:
        return _refused("exit_not_confirmed", operation_id)
    # When the exit happened: the earliest provider-observed time a confirmed exit report names
    # (control already refuses an observation dated in its future). The report itself is
    # recorded after the uploads in production order, so its recorded time trails the lease's
    # soft expiry the fence froze; when the provider saw the group exit does not.
    exited = min(observed for observed, _recorded in exits)
    exit_reported = min(recorded for _observed, recorded in exits)
    if exited > exit_reported or exited > window_end:
        return _refused("exit_outside_grant_window", operation_id)
    # Production order is fence -> provider-confirmed stop -> upload -> exit report. A late file
    # must have registered at or after the fence (an earlier one was late for another reason),
    # within the ADR 0064 extended hold after the exit, and, when the exit was already reported
    # before it (a deferred import), within the registration grace of that report: an extra
    # limit, never the reason a file counts as on time.
    hold_end = exited + timedelta(seconds=MAX_EXTENDED_HOLD_SECONDS)
    grace_end = exit_reported + timedelta(seconds=OUTPUT_REGISTRATION_GRACE_SECONDS)
    listed = {item["id"]: item for item in json.loads(manifest["artifacts_json"])}
    files = []
    for output in evidence["outputs"]:
        row = connection.execute(
            "SELECT * FROM artifacts WHERE id=?", (output["artifact_id"],)
        ).fetchone()
        item = listed.get(output["artifact_id"])
        if (
            row is None
            or item is None
            or row["grant_id"] != grant["id"]
            or row["lease_id"] != lease["id"]
            or row["epoch"] != lease["epoch"]
            or row["operation_id"] != operation_id
            or row["worker_principal_id"] != lease["worker_principal_id"]
            or row["sha256"] != item["sha256"]
            or row["size"] != item["size"]
        ):
            return _refused("artifact_not_the_lease_output", operation_id)
        try:
            registered = _utc(row["created_at"])
        except (TypeError, ValueError):
            return _refused("registration_unreadable", operation_id)
        if row["late"]:
            if registered < fenced_at:
                return _refused("registered_before_fence", operation_id)
            if registered > hold_end or registered > grace_end:
                return _refused("registered_outside_grace", operation_id)
        files.append(
            {
                "artifact_id": row["id"],
                "relative_path": row["relative_path"],
                "sha256": row["sha256"],
                "size": row["size"],
                "late": bool(row["late"]),
            }
        )
    late = [item for item in files if item["late"]] or bool(manifest["late"])
    return {
        "operation_id": operation_id,
        "verdict": "rejudge" if late else "on_time",
        "refusal": None,
        "grant_id": grant["id"],
        "lease_id": lease["id"],
        "manifest_id": manifest["id"],
        "manifest_digest": manifest["manifest_digest"],
        "manifest_late": bool(manifest["late"]),
        "fenced_at": fences[0]["created_at"],
        "exit_recorded_at": exit_reported.isoformat(),
        "exit_observed_at": exited.isoformat(),
        "live_receipt_digest": evidence["live_receipt_digest"],
        "artifacts": files,
    }


def _org(connection: sqlite3.Connection, grant: sqlite3.Row) -> str:
    row = connection.execute(
        "SELECT org_id FROM projects WHERE id=?", (grant["project_id"],)
    ).fetchone()
    return "" if row is None else row["org_id"]


def rejudge_operation(
    connection: sqlite3.Connection,
    actor: dict[str, Any],
    operation_id: str,
    *,
    cause: str,
    reason: str | None = None,
) -> dict[str, Any]:
    """Apply the rule inside the caller's write transaction; returns the assessment, with
    ``rejudged`` naming the files (and manifest) whose flag it cleared. Writes nothing unless
    the verdict is ``rejudge``."""
    from .store import Store

    if cause not in CAUSES:
        raise ValueError("unknown re-judge cause")
    result = assess_operation(connection, operation_id)
    result["rejudged"] = []
    if result["verdict"] != "rejudge":
        return result
    cleared = []
    for item in result["artifacts"]:
        if item["late"]:
            changed = connection.execute(
                "UPDATE artifacts SET late=0 WHERE id=? AND late=1", (item["artifact_id"],)
            ).rowcount
            if changed == 1:
                cleared.append(item["artifact_id"])
    manifest_cleared = (
        connection.execute(
            "UPDATE artifact_manifests SET late=0 WHERE id=? AND late=1", (result["manifest_id"],)
        ).rowcount
        == 1
    )
    grant = connection.execute(
        "SELECT project_id, task_id, revision FROM execution_grants WHERE id=?",
        (result["grant_id"],),
    ).fetchone()
    Store._event(
        connection,
        actor,
        grant["project_id"],
        grant["task_id"],
        REJUDGED_EVENT,
        grant["revision"],
        {
            "rule": RULE,
            "cause": cause,
            "reason": reason,
            "operation_id": operation_id,
            "grant_id": result["grant_id"],
            "lease_id": result["lease_id"],
            "manifest_id": result["manifest_id"],
            "manifest_digest": result["manifest_digest"],
            "manifest_late_cleared": manifest_cleared,
            "artifact_ids": cleared,
            "fenced_at": result["fenced_at"],
            "exit_recorded_at": result["exit_recorded_at"],
            "exit_observed_at": result["exit_observed_at"],
            "live_receipt_digest": result["live_receipt_digest"],
        },
    )
    result["rejudged"] = cleared
    result["manifest_late_cleared"] = manifest_cleared
    return result
