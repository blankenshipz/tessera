"""Compact results of one campaign, or of every campaign sharing a wave label (read-only).

One call answers what a planner needs after a run: each stage's final metrics, where a failure
came from, and what it cost. A finished campaign is read from its verified receipt through
``campaign_receipt_reader``; one without a receipt is read from the recorded stage and attempt
rows. Costs always come from the live ledger rows, because a charge can settle after the receipt
was written. Specs, logs, evidence and failure text are left to the campaign, receipt and log
reads.

Every read needs ``campaign:read`` and applies the reader's own scope (``campaign_read_scope``),
so an agent's wave holds, counts and totals only the campaigns it may read.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Mapping
from typing import Any

from .campaign_infra_retry import is_infra_class
from .campaign_models import TERMINAL_CAMPAIGN
from .campaign_read_scope import own_clause
from .campaign_receipt_read import ReceiptDigestMismatch, load_verified_receipt
from .campaign_receipt_reader import (
    FAILED_STAGE_STATUSES,
    ReceiptContractError,
    StageView,
    load_receipt,
)
from .store import NotFound, StoreError, _connect

FAILURE_ORIGINS = ("infrastructure", "workload", "spec", "platform_bookkeeping", "unknown")
RECEIPT_UNREADABLE = "receipt_unreadable"
MAX_WAVE_PAGE = 64
MAX_STAGE_METRICS = 32
MAX_OUTPUT_NAMES = 16
# Campaign statuses that can carry a failure. ``stopped`` counts only with a failed stage: a
# stop rule that fired is a result, not a failure.
_FAILED_CAMPAIGN = frozenset({"failed", "stopped", "blocked"})

# Best effort until attempts record their own ``failure_origin``. The catch-all classes
# (``salad_not_passed``, ``step_refused``) and the unresolved ones do not say where the fault
# was, so they are ``unknown`` here, never a guess.
_ORIGIN_BY_CLASS = {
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
}


def failure_origin(failure_class: str | None, *recorded: Mapping[str, Any] | None) -> str:
    """Where a failure came from: a recorded ``failure_origin`` first, else from the class.

    ``recorded`` are the attempt, stage or campaign objects to look in, most specific first."""
    for source in recorded:
        found = None if source is None else source.get("failure_origin")
        if found in FAILURE_ORIGINS:
            return found
    if failure_class is None:
        return "unknown"
    if is_infra_class(failure_class):
        return "infrastructure"
    return _ORIGIN_BY_CLASS.get(failure_class, "unknown")


def _stage(
    *,
    key: str,
    status: str,
    metrics: Mapping[str, Any],
    outputs: list[str] | None,
    attempts: int,
    final: Mapping[str, Any] | None,
    raw: Mapping[str, Any],
) -> dict[str, Any]:
    failed = status in FAILED_STAGE_STATUSES
    failure_class = None if final is None or not failed else final.get("failure_class")
    origin = None
    if failed:
        origin = failure_origin(failure_class, final, raw)
        if origin == "unknown" and status == "refused_budget":
            origin = "spec"
    return {
        "stage_key": key,
        "status": status,
        "final_metrics": dict(sorted(metrics.items())[:MAX_STAGE_METRICS]),
        **({"metrics_truncated": True} if len(metrics) > MAX_STAGE_METRICS else {}),
        "failure_class": failure_class,
        "failure_origin": origin,
        "attempt_count": attempts,
        "output_count": None if outputs is None else len(outputs),
        "output_names": None if outputs is None else outputs[:MAX_OUTPUT_NAMES],
    }


def _receipt_stage(stage: StageView) -> dict[str, Any]:
    final = stage.final_attempt
    # A version 1 receipt records no outputs per attempt: null, not an empty list.
    if final is not None and final.succeeded and final.io is None:
        outputs = None
    else:
        outputs = sorted(stage.outputs)
    return _stage(
        key=stage.stage_key,
        status=stage.status,
        metrics=stage.metrics,
        outputs=outputs,
        attempts=len(stage.attempts),
        final=None if final is None else final.raw,
        raw=stage.raw,
    )


def _measured(text: str | None) -> dict[str, int | float]:
    """Metric name to value for every finite number, as ``AttemptView.metrics`` reads them."""
    return {
        item["name"]: item["value"]
        for item in json.loads(text or "[]")
        if isinstance(item.get("value"), int | float)
        and not isinstance(item["value"], bool)
        and math.isfinite(item["value"])
    }


def _recorded_stages(
    connection: sqlite3.Connection, campaign_id: str, attempts: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The stages of a campaign without a receipt, by the receipt reader's own rules."""
    found = []
    for row in connection.execute(
        "SELECT * FROM campaign_stages WHERE campaign_id=? ORDER BY topo_index", (campaign_id,)
    ).fetchall():
        stage = dict(row)
        mine = [a for a in attempts if a["stage_key"] == stage["stage_key"]]
        good = next((a for a in reversed(mine) if a["status"] == "succeeded"), None)
        outputs: list[str] = []
        if good is not None:
            outputs = [
                item["name"]
                for item in connection.execute(
                    "SELECT name FROM campaign_stage_io WHERE campaign_id=? AND attempt_id=? "
                    "AND direction='output' ORDER BY name",
                    (campaign_id, good["id"]),
                )
            ]
        found.append(
            _stage(
                key=stage["stage_key"],
                status=stage["status"],
                metrics={} if good is None else _measured(good["measurements_json"]),
                outputs=outputs,
                attempts=len(mine),
                final=good or (mine[-1] if mine else None),
                raw=stage,
            )
        )
    return found


def _campaign_origin(
    status: str, stages: list[dict[str, Any]], *recorded: Mapping[str, Any] | None
) -> str | None:
    """The campaign's failure origin: recorded, else its first failed stage's (stage order)."""
    if status not in _FAILED_CAMPAIGN:
        return None
    for source in recorded:
        found = None if source is None else source.get("failure_origin")
        if found in FAILURE_ORIGINS:
            return found
    first = next((s["failure_origin"] for s in stages if s["failure_origin"] is not None), None)
    return first or ("unknown" if status == "failed" else None)


def campaign_digest(connection: sqlite3.Connection, campaign: Mapping[str, Any]) -> dict[str, Any]:
    """The digest of one campaign row the caller was already allowed to read.

    Raises ``ReceiptDigestMismatch`` when the stored receipt fails verification. A verified
    receipt the reader cannot describe is reported in ``receipt_error`` (present only then); the
    stages are then the recorded ones and ``source`` is ``recorded_state``."""
    row = dict(campaign)
    campaign_id, status = row["id"], row["status"]
    spec = json.loads(row["spec_json"])
    labels = spec.get("metadata") or {}
    attempts = [
        dict(item)
        for item in connection.execute(
            "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? ORDER BY stage_key, attempt",
            (campaign_id,),
        )
    ]
    stages, receipt_raw, receipt_digest, receipt_error = None, None, None, None
    verified = (
        load_verified_receipt(connection, campaign_id) if status in TERMINAL_CAMPAIGN else None
    )
    if verified is not None:
        try:
            receipt = load_receipt(verified.receipt)
            stages = [_receipt_stage(stage) for stage in receipt.stages()]
            receipt_raw, receipt_digest = receipt.raw, verified.digest
        except ReceiptContractError:
            # A shape the reader does not describe: read the recorded rows, and say so. Without
            # this the answer would look like that of a campaign that has no receipt yet.
            stages = None
            receipt_error = {
                "code": RECEIPT_UNREADABLE,
                "message": "The campaign has a verified receipt that this release cannot read; "
                "the stages come from the recorded rows.",
                "receipt_digest": verified.digest,
            }
    source = "receipt" if stages is not None else "recorded_state"
    if stages is None:
        stages = _recorded_stages(connection, campaign_id, attempts)
    for stage in stages:
        # Settled cents of every attempt, failed ones included; an unsettled one is in held.
        stage["cost_cents"] = sum(
            a["settled_cents"] or 0 for a in attempts if a["stage_key"] == stage["stage_key"]
        )
    return {
        "campaign_id": campaign_id,
        "project_id": row["project_id"],
        "name": spec.get("name"),
        "status": status,
        "wave_label": labels.get("wave_label"),
        **{key: labels[key] for key in ("arm", "seed") if key in labels},
        "stop_reason": row["stop_reason"],
        "failure_origin": _campaign_origin(status, stages, receipt_raw, row),
        "total_cost_cents": row["settled_cents"],
        "held_cents": row["held_cents"],
        "budget_cap_cents": row["budget_cap_cents"],
        "source": source,
        "receipt_digest": receipt_digest,
        **({} if receipt_error is None else {"receipt_error": receipt_error}),
        "stages": stages,
    }


def read_campaign_digest(store: Any, principal: Any, campaign_id: str) -> dict[str, Any]:
    connection = _connect(store.database_path)
    try:
        actor = store._read_actor(connection, principal)
        return campaign_digest(connection, store._readable_campaign(connection, actor, campaign_id))
    finally:
        connection.close()


# One predicate for every wave query. The label is spec metadata, so no column or index is added.
_WAVE = "c.project_id=? AND c.org_id=? AND json_extract(c.spec_json, '$.metadata.wave_label')=?"


def wave_size(
    connection: sqlite3.Connection, actor: Mapping[str, Any], project_id: str, wave_label: str
) -> int:
    """How many campaigns with this label the actor may read."""
    clause, args = own_clause(actor, "c.id")
    return connection.execute(
        f"SELECT count(*) FROM campaigns c WHERE {_WAVE}{clause}",
        (project_id, actor["org_id"], wave_label, *args),
    ).fetchone()[0]


def read_wave_digest(
    store: Any,
    principal: Any,
    project_id: str,
    wave_label: str,
    offset: int = 0,
    limit: int = MAX_WAVE_PAGE,
) -> dict[str, Any]:
    """Every readable campaign of the wave in submission order; counts and totals cover the
    whole wave even when ``campaigns`` is one page of it."""
    if not 0 <= offset <= 2**63 - 1 or not 1 <= limit <= MAX_WAVE_PAGE:
        raise StoreError("Invalid page bounds.")
    connection = _connect(store.database_path)
    try:
        actor = store._read_actor(connection, principal)
        store._project(connection, actor, project_id)
        clause, args = own_clause(actor, "c.id")
        where = (project_id, actor["org_id"], wave_label, *args)
        totals = connection.execute(
            f"""SELECT c.status, count(*) AS n, sum(c.settled_cents) AS settled,
            sum(c.held_cents) AS held, sum(c.budget_cap_cents) AS cap
            FROM campaigns c WHERE {_WAVE}{clause} GROUP BY c.status ORDER BY c.status""",
            where,
        ).fetchall()
        if not totals:
            raise NotFound("Campaign wave was not found.")
        rows = connection.execute(
            f"SELECT c.* FROM campaigns c WHERE {_WAVE}{clause} "
            "ORDER BY c.created_at, c.id LIMIT ? OFFSET ?",
            (*where, limit, offset),
        ).fetchall()
        campaigns = []
        for row in rows:
            try:
                item = campaign_digest(connection, row)
            except ReceiptDigestMismatch as error:
                # One unverifiable receipt does not hide the rest, and yields no numbers.
                item = {"campaign_id": row["id"], "status": row["status"], "error": error.code}
            else:
                # Said once for the wave.
                item.pop("project_id")
                item.pop("wave_label")
            campaigns.append(item)
        count = sum(row["n"] for row in totals)
        return {
            "wave_label": wave_label,
            "project_id": project_id,
            "campaign_count": count,
            "status_counts": {row["status"]: row["n"] for row in totals},
            "finished": all(row["status"] in TERMINAL_CAMPAIGN for row in totals),
            "total_cost_cents": sum(row["settled"] for row in totals),
            "held_cents": sum(row["held"] for row in totals),
            "budget_cap_cents": sum(row["cap"] for row in totals),
            "campaigns": campaigns,
            "truncated": offset + len(campaigns) < count,
        }
    finally:
        connection.close()
