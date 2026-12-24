"""Where a campaign failure came from, recorded when it happens.

Each attempt that ends without succeeding gets one ``campaign.attempt_failure_origin`` event and
each stop reason that is a failure one ``campaign.stop_failure_origin`` event, in the transaction
that writes the transition. A success, a cancel and a stop rule that fired are not failures and
record nothing. Readers use the recorded value and infer one only when there is none (an attempt
that ended before the events existed).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import Any

from .campaign_infra_retry import is_infra_class
from .campaign_models import FAILURE_ORIGINS, FailureOrigin

ATTEMPT_ORIGIN_EVENT = "campaign.attempt_failure_origin"
STOP_ORIGIN_EVENT = "campaign.stop_failure_origin"
FAILED_ATTEMPT = frozenset({"failed_transient", "failed_permanent", "unknown", "refused_budget"})

# A class that does not say where the fault was is left out and so ``unknown``, never a guess: the
# unresolved ones, the former catch-alls ``salad_not_passed`` and ``step_refused`` (only in records
# older than their split), and the parts of the split whose evidence is still ambiguous
# (``salad_workload_killed``: the kernel's memory killer or the host; ``step_refused_conflict``:
# control refused with its general error).
_ORIGIN_BY_CLASS: dict[str, FailureOrigin] = {
    "t1_grant_expired_unleased": "infrastructure",
    "t1_salad_unclaimed": "infrastructure",
    "provider_reallocated_before_custody": "infrastructure",
    "start_failure_suspected": "infrastructure",
    "not_started": "infrastructure",
    "prestart_no_spend": "infrastructure",
    "t2_declared_exit_code": "workload",
    "undeclared_exit_code": "workload",
    "salad_container_exited_nonzero": "workload",
    "metrics_incomplete": "workload",
    "egress_violation": "workload",
    # The run outlived the window its spec declared.
    "route_deadline_reached": "spec",
    "budget_refused": "spec",
    "holdout_already_claimed": "spec",
    "sealed_partition": "spec",
    "quarantine_failed": "platform_bookkeeping",
    "missing_receipt": "platform_bookkeeping",
    "missing_manifest": "platform_bookkeeping",
    "exit_confirmed_unresolved": "platform_bookkeeping",
    "exited_without_report": "platform_bookkeeping",
    "public_fetch_unreported": "platform_bookkeeping",
    "salad_workload_exit_nonzero": "workload",
    "salad_workload_failed": "workload",
    "salad_run_timeout": "spec",
    "salad_cost_cap_reached": "spec",
    "salad_total_cap_reached": "infrastructure",
    "salad_allocation_changed": "infrastructure",
    "salad_safety_stopped": "infrastructure",
    "salad_start_failed": "infrastructure",
    "salad_launch_failed": "infrastructure",
    "step_refused_forbidden": "spec",
    "step_refused_data_policy": "spec",
    "step_refused_holdout": "spec",
    "step_refused_concurrency": "spec",
    "step_refused_spec_invalid": "spec",
    "step_refused_image_policy": "spec",
    "step_refused_input_unavailable": "spec",
    "step_refused_input_unsupported": "spec",
    "step_refused_output_missing": "workload",
    "step_refused_input_changed": "platform_bookkeeping",
    "step_refused_record_missing": "platform_bookkeeping",
    "step_refused_capability": "spec",
    "step_refused_release_unavailable": "platform_bookkeeping",
    "step_refused_operator_config": "infrastructure",
    "step_refused_lease_fenced": "infrastructure",
    "step_refused_service_unavailable": "infrastructure",
    "step_refused_request_invalid": "platform_bookkeeping",
    "step_refused_intent_mismatch": "platform_bookkeeping",
    "step_refused_settlement": "platform_bookkeeping",
    "observed_class_unrecognized": "platform_bookkeeping",
}
# The class of a step refused by control itself, by the exception type its step raised.
_REFUSAL_BY_ERROR = {
    "Conflict": "step_refused_conflict",
    "RouteRevisionChanged": "step_refused_conflict",
    "Forbidden": "step_refused_forbidden",
    "LicensedAdmissionRefused": "step_refused_data_policy",
    "LicenseRefused": "step_refused_data_policy",
    "DataClassConflict": "step_refused_data_policy",
    "WindowReleaseRefused": "step_refused_holdout",
    "ConcurrencyAboveCeiling": "step_refused_concurrency",
    "LeaseFenced": "step_refused_lease_fenced",
    "NotFound": "step_refused_record_missing",
    "StorageUnavailable": "step_refused_service_unavailable",
    "VendorUnavailable": "step_refused_service_unavailable",
    "ProviderReadUnavailable": "step_refused_service_unavailable",
    "settlement_unavailable": "step_refused_settlement",
    # The provider was removed from the registry after approval.
    "provider_unavailable": "step_refused_operator_config",
}

# Stop reasons that are results or decisions, not failures.
_NOT_A_FAILURE = ("cancel:", "stop_rule:", "stage_cancelled")
# Stop reasons by the part before the first colon; one not listed is ``unknown``.
_ORIGIN_BY_STOP: dict[str, FailureOrigin] = {
    "budget_refused": "spec",
    "runner_error": "platform_bookkeeping",
    "settlement_mismatch": "platform_bookkeeping",
    "stored_spec_unreadable": "platform_bookkeeping",
    "spec_digest_mismatch": "platform_bookkeeping",
}


def failure_origin(failure_class: str | None, *recorded: Mapping[str, Any] | None) -> FailureOrigin:
    """Where a failure came from: a recorded ``failure_origin`` first, else from the class.

    ``recorded`` are the event, attempt, stage or campaign objects to look in, first wins."""
    for source in recorded:
        found = None if source is None else source.get("failure_origin")
        if found in FAILURE_ORIGINS:
            return found
    if failure_class is None:
        return "unknown"
    if is_infra_class(failure_class):
        return "infrastructure"
    return _ORIGIN_BY_CLASS.get(failure_class, "unknown")


def refusal_class(error_class: str) -> str:
    """The failure class of an attempt ended by a refused step, from the exception type control
    raised. A bare ``step_refused`` (an intent recorded before the split) and any type not listed
    say no more than that a step was refused."""
    return _REFUSAL_BY_ERROR.get(error_class, "step_refused_unclassified")


def _latest(
    connection: sqlite3.Connection, event_type: str, field: str, value: str
) -> dict[str, Any] | None:
    row = connection.execute(
        f"""SELECT payload_json FROM events WHERE event_type=?
        AND json_extract(payload_json, '$.{field}')=? ORDER BY cursor DESC LIMIT 1""",
        (event_type, value),
    ).fetchone()
    return None if row is None else json.loads(row["payload_json"])


def recorded_attempt_origin(
    connection: sqlite3.Connection, attempt: Mapping[str, Any] | sqlite3.Row
) -> dict[str, Any] | None:
    """The attempt's origin event while it still describes the row, else ``None``: an attempt
    since corrected to a success, or to another class, is not described by the older event."""
    if attempt["status"] not in FAILED_ATTEMPT:
        return None
    found = _latest(connection, ATTEMPT_ORIGIN_EVENT, "attempt_id", attempt["id"])
    if found is None or found.get("failure_class") != attempt["failure_class"]:
        return None
    return found if found.get("failure_origin") in FAILURE_ORIGINS else None


def recorded_stop_origin(
    connection: sqlite3.Connection, campaign: Mapping[str, Any] | sqlite3.Row
) -> dict[str, Any] | None:
    """The origin event of the campaign's current stop reason, else ``None``."""
    if campaign["stop_reason"] is None:
        return None
    found = _latest(connection, STOP_ORIGIN_EVENT, "campaign_id", campaign["id"])
    if found is None or found.get("stop_reason") != campaign["stop_reason"]:
        return None
    return found if found.get("failure_origin") in FAILURE_ORIGINS else None


def attempt_origin_payload(
    connection: sqlite3.Connection, attempt_id: str
) -> dict[str, Any] | None:
    """The event to append for the attempt as it stands; ``None`` when it did not fail or its
    current failure is already recorded."""
    attempt = connection.execute(
        "SELECT * FROM campaign_stage_attempts WHERE id=?", (attempt_id,)
    ).fetchone()
    if (
        attempt is None
        or attempt["status"] not in FAILED_ATTEMPT
        or recorded_attempt_origin(connection, attempt) is not None
    ):
        return None
    return {
        "stage_key": attempt["stage_key"],
        "attempt": attempt["attempt"],
        "attempt_id": attempt_id,
        "failure_class": attempt["failure_class"],
        "failure_origin": failure_origin(attempt["failure_class"]),
    }


def _stop_origin(
    connection: sqlite3.Connection, campaign_id: str, reason: str
) -> FailureOrigin | None:
    if reason.startswith(_NOT_A_FAILURE):
        return None
    code, _, rest = reason.partition(":")
    if code != "stage_failed":
        return _ORIGIN_BY_STOP.get(code, "unknown")
    # The failed stage's own origin: its last attempt's, else what the reason itself names.
    stage_key, _, why = rest.partition(":")
    attempt = connection.execute(
        """SELECT * FROM campaign_stage_attempts WHERE campaign_id=? AND stage_key=?
        ORDER BY attempt DESC LIMIT 1""",
        (campaign_id, stage_key),
    ).fetchone()
    if attempt is None or attempt["status"] not in FAILED_ATTEMPT:
        return failure_origin(why.removesuffix("_exhausted"))
    return failure_origin(attempt["failure_class"], recorded_attempt_origin(connection, attempt))


def stop_origin_payload(connection: sqlite3.Connection, campaign_id: str) -> dict[str, Any] | None:
    """The event to append for the campaign's stop reason as it stands; ``None`` when it has
    none, it is not a failure, or it is already recorded."""
    campaign = connection.execute(
        "SELECT id, stop_reason FROM campaigns WHERE id=?", (campaign_id,)
    ).fetchone()
    if campaign is None or campaign["stop_reason"] is None:
        return None
    origin = _stop_origin(connection, campaign_id, campaign["stop_reason"])
    if origin is None or recorded_stop_origin(connection, campaign) is not None:
        return None
    return {"stop_reason": campaign["stop_reason"], "failure_origin": origin}
