"""One-time holdout claims for evaluation stages (ADR 0068).

A v2 stage may declare ``evaluation: {final: true, holdout: {input, partition_digest,
claim_scope}}``. The platform then records at most one claim per (project, partition digest,
claim scope): the runner opens it, in one transaction with its event, before the stage's input
is released to any worker, and only once every stage it depends on has succeeded. A second
campaign (or a resubmission of the same one) that names the same partition and scope is refused
at submit, at approval and, if two approved campaigns race, at the claim itself (a unique key).

A claim is never reopened or deleted (triggers refuse it). ``stamp_release`` records, once, that
the partition was released to a worker. The claim ends ``scored`` with the metric values of the
stage's one succeeded attempt, or ``spent`` when the campaign finished without them; either way
the partition stays claimed for that scope. It ends ``voided`` only when the campaign finished
and the records prove nothing was ever released; the partition may then be claimed again.
The claim and its scored values are on the campaign receipt and readable through ``tessera_mcp``.

Rows exist only for specs that declare a holdout, so every other campaign keeps its receipt
shape and digest.
"""

from __future__ import annotations

import json
import operator
import re
import sqlite3
import threading
import uuid
from collections.abc import Iterable, Mapping
from typing import Any

from .campaign_models import NormalSpec, normalize, required_metric_names
from .campaign_read_scope import own_clause
from .cut_manifest_reader import read_cut_manifest
from .dated_rows import cut_event_coverage, cut_event_floor
from .fold_input_tail import last_instant
from .plan_enforcement import (
    PLAN_TERMS_NOT_ENFORCED,
    SCORING_TERMS_NOT_ENFORCED,
    plan_enforcement_problem,
)
from .plan_seals import (
    PLAN_SEAL_UNREADABLE,
    PlanSealRefused,
    plan_sealed_digests,
    plan_seals,
)
from .store import canonical_digest

CLAIM_STATUSES = ("opened", "scored", "spent", "voided")
HOLDOUT_ALREADY_CLAIMED = "holdout_already_claimed"
SEALED_PARTITION = "sealed_partition"
PLAN_SEALED_INPUT_REFUSED = "plan_sealed_input_refused"
HOLDOUT_CLAIM_NOT_PLANNED = "holdout_claim_not_planned"
HOLDOUT_STAGE_IS_FOLD_STAGE = "holdout_stage_is_fold_stage"
# ADR 0343: a plan declaring ``sealed_holdout.statistic`` bounds what one opening reports.
HOLDOUT_STATISTIC_NOT_PLANNED = "holdout_statistic_not_planned"
HOLDOUT_INPUTS_NOT_PLANNED = "holdout_inputs_not_planned"
# The holdout admission rules (``holdout_admission``): one stage, a pre-registered gate card, a
# cut inside the sealed window, and models frozen before it.
HOLDOUT_GATE_CARD_MISSING = "holdout_gate_card_missing"
HOLDOUT_INPUT_WINDOW_MISMATCH = "holdout_input_window_mismatch"
HOLDOUT_MODEL_NOT_FROZEN = "holdout_model_not_frozen"
HOLDOUT_CAMPAIGN_NOT_SINGLE_STAGE = "holdout_campaign_not_single_stage"
# ADR 0343: no score, of any role, of the returns a plan-sealed holdout stage wrote.
SCORE_SOURCE_IS_HOLDOUT = "score_source_is_holdout"
_REASON_CODES = (
    PLAN_SEALED_INPUT_REFUSED,
    HOLDOUT_CLAIM_NOT_PLANNED,
    HOLDOUT_STAGE_IS_FOLD_STAGE,
    HOLDOUT_STATISTIC_NOT_PLANNED,
    HOLDOUT_INPUTS_NOT_PLANNED,
    HOLDOUT_ALREADY_CLAIMED,
    HOLDOUT_GATE_CARD_MISSING,
    HOLDOUT_INPUT_WINDOW_MISMATCH,
    HOLDOUT_MODEL_NOT_FROZEN,
    HOLDOUT_CAMPAIGN_NOT_SINGLE_STAGE,
    SCORING_TERMS_NOT_ENFORCED,
    PLAN_TERMS_NOT_ENFORCED,
)
# The refusal codes docs/trading-module-v1.md documents on a plain-HTTP admission 409.
# ``sealed_partition`` (ADR 0068's ordinary refusal) is not one: that 409 stays {detail}.
HTTP_REFUSAL_CODES = frozenset((*_REASON_CODES, PLAN_SEAL_UNREADABLE))
# The comparisons a gate card may name: the statistic against the card's threshold.
_COMPARISONS = {"gt": operator.gt}


class SealedInputRefused(ValueError):
    """A submit or approval refusal of this module, with a machine-readable ``code``."""

    def __init__(self, message: str, code: str = SEALED_PARTITION) -> None:
        super().__init__(message)
        self.code = code


def create_holdout_schema(connection: sqlite3.Connection) -> None:
    """Shared by the migration and fresh databases so both converge. Additive, idempotent."""
    for statement in (
        """CREATE TABLE IF NOT EXISTS campaign_holdout_claims (
        id TEXT PRIMARY KEY,
        org_id TEXT NOT NULL REFERENCES organizations(id),
        project_id TEXT NOT NULL REFERENCES projects(id),
        partition_digest TEXT NOT NULL CHECK(length(partition_digest) = 64),
        claim_scope TEXT NOT NULL CHECK(length(claim_scope) BETWEEN 1 AND 128),
        campaign_id TEXT NOT NULL REFERENCES campaigns(id),
        stage_key TEXT NOT NULL,
        input_name TEXT NOT NULL,
        approval_id TEXT NOT NULL REFERENCES campaign_approvals(id),
        spec_digest TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('opened','scored','spent','voided')),
        opened_at TEXT NOT NULL,
        closed_at TEXT,
        close_reason TEXT,
        scored_attempt INTEGER,
        metrics_json TEXT,
        statistic_json TEXT,
        released_at TEXT,
        released_attempt INTEGER,
        CHECK ((released_at IS NULL) = (released_attempt IS NULL)),
        CHECK (status <> 'voided' OR (released_at IS NULL AND closed_at IS NOT NULL)),
        UNIQUE(campaign_id, stage_key))""",
        # Schema 103: one live claim per partition and scope; a voided claim consumed nothing.
        """CREATE UNIQUE INDEX IF NOT EXISTS campaign_holdout_claims_live
        ON campaign_holdout_claims(project_id, partition_digest, claim_scope)
        WHERE status <> 'voided'""",
        # Durable: a claim is never deleted, and a closed claim never changes again.
        """CREATE TRIGGER IF NOT EXISTS campaign_holdout_claims_no_delete
        BEFORE DELETE ON campaign_holdout_claims
        BEGIN SELECT RAISE(ABORT, 'holdout claims are permanent'); END""",
        """CREATE TRIGGER IF NOT EXISTS campaign_holdout_claims_closed
        BEFORE UPDATE ON campaign_holdout_claims WHEN OLD.status <> 'opened'
        BEGIN SELECT RAISE(ABORT, 'a closed holdout claim cannot change'); END""",
        """CREATE TRIGGER IF NOT EXISTS campaign_holdout_claims_identity
        BEFORE UPDATE ON campaign_holdout_claims WHEN
            NEW.id IS NOT OLD.id OR NEW.project_id IS NOT OLD.project_id
            OR NEW.partition_digest IS NOT OLD.partition_digest
            OR NEW.claim_scope IS NOT OLD.claim_scope OR NEW.campaign_id IS NOT OLD.campaign_id
            OR NEW.stage_key IS NOT OLD.stage_key OR NEW.opened_at IS NOT OLD.opened_at
        BEGIN SELECT RAISE(ABORT, 'a holdout claim keeps its identity'); END""",
        """CREATE TRIGGER IF NOT EXISTS campaign_holdout_claims_released_once
        BEFORE UPDATE ON campaign_holdout_claims WHEN OLD.released_at IS NOT NULL AND
            (NEW.released_at IS NOT OLD.released_at
             OR NEW.released_attempt IS NOT OLD.released_attempt)
        BEGIN SELECT RAISE(ABORT, 'a holdout release is recorded once'); END""",
    ):
        connection.execute(statement)


def add_statistic_column(connection: sqlite3.Connection) -> None:
    """Schema 101 (ADR 0343): the typed holdout statistic of a claim. Idempotent, so a
    database whose claim table was created with the column (fresh, or by the schema 72
    migration after this change) converges with one upgraded from 100. No backfill: a closed
    claim cannot change, and a claim under a plan without ``statistic`` has none."""
    columns = {row[1] for row in connection.execute("PRAGMA table_info(campaign_holdout_claims)")}
    if "statistic_json" not in columns:
        connection.execute("ALTER TABLE campaign_holdout_claims ADD COLUMN statistic_json TEXT")


def _claim(row: Mapping[str, Any]) -> dict[str, Any]:
    claim = _claim_fields(row)
    statistic = row["statistic_json"]
    if statistic is not None:
        # Only under a plan declaring ``sealed_holdout.statistic``: other claims (and the
        # receipts that carry them) keep their exact bytes.
        claim["statistic"] = json.loads(statistic)
        if claim["statistic"].get("verdict") is not None:
            claim["verdict"] = claim["statistic"]["verdict"]
    if row["released_at"] is not None:
        claim["released_at"] = row["released_at"]
    return claim


def _claim_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "claim_id": row["id"],
        "partition_digest": row["partition_digest"],
        "claim_scope": row["claim_scope"],
        "campaign_id": row["campaign_id"],
        "stage_key": row["stage_key"],
        "input_name": row["input_name"],
        "approval_id": row["approval_id"],
        "spec_digest": row["spec_digest"],
        "status": row["status"],
        "opened_at": row["opened_at"],
        "closed_at": row["closed_at"],
        "close_reason": row["close_reason"],
        "scored_attempt": row["scored_attempt"],
        "metrics": None if row["metrics_json"] is None else json.loads(row["metrics_json"]),
    }


def existing_claim(
    connection: sqlite3.Connection, project_id: str, partition_digest: str, claim_scope: str
) -> dict[str, Any] | None:
    """The live claim on this partition and scope; a voided one consumed nothing."""
    row = connection.execute(
        """SELECT * FROM campaign_holdout_claims WHERE project_id=? AND partition_digest=?
        AND claim_scope=? AND status<>'voided'""",
        (project_id, partition_digest, claim_scope),
    ).fetchone()
    return None if row is None else _claim(row)


def existing_claim_any_scope(
    connection: sqlite3.Connection, partition_digest: str, exclude_campaign_id: str | None
) -> dict[str, Any] | None:
    """Any claim not voided on ``partition_digest``, in any scope and any project, by a campaign
    other than ``exclude_campaign_id`` (a plan-sealed snapshot opens once, ever). The result also
    carries the claim's ``project_id``, for the reason builders only (``_undescribed_holder``)."""
    row = connection.execute(
        """SELECT * FROM campaign_holdout_claims WHERE partition_digest=? AND campaign_id IS NOT ?
        AND status<>'voided'
        ORDER BY opened_at, id LIMIT 1""",
        (partition_digest, exclude_campaign_id),
    ).fetchone()
    return None if row is None else {**_claim(row), "project_id": row["project_id"]}


def _undescribed_holder(found: Mapping[str, Any], project_id: str | None) -> str | None:
    """``None`` when the claim ``found`` may be described to a caller in ``project_id``: it is
    known to be in that project. Otherwise the phrase a reason uses instead of the claim's
    campaign, scope, status and partition: "in another project" when the caller's project is
    known and differs, and "by another campaign (not described)" when no project was given
    (the claim may be anywhere; fail closed), or when the claim does not carry its project."""
    if project_id is None or "project_id" not in found:
        return "by another campaign (not described)"
    if found["project_id"] != project_id:
        return "in another project"
    return None


def claim_holder_reason(claim: Mapping[str, Any], project_id: str | None) -> str:
    """The runner's ``holdout_already_claimed`` detail for ``claim`` (from ``open_claim``),
    told to a caller in ``project_id``. It names the claim's campaign, stage and status only
    when the claim carries a ``project_id`` equal to ``project_id``: ``open_claim`` tags its
    same-project lookups with the campaign's project and the any-scope lookup with the
    claim's own, so a claim of unknown project is never described (fail closed)."""
    holder = _undescribed_holder(claim, project_id)
    if holder is not None:
        return f"claimed {holder}"
    return (
        f"claimed by campaign {claim['campaign_id']} stage {claim['stage_key']} ({claim['status']})"
    )


def _in_project(claim: dict[str, Any] | None, project_id: str) -> dict[str, Any] | None:
    """``claim`` (from a lookup scoped to ``project_id``) tagged with that project, for
    ``claim_holder_reason`` only."""
    return None if claim is None else {**claim, "project_id": project_id}


def _holdout_item(stage: Any) -> Any:
    holdout = stage.holdout
    return next((item for item in stage.inputs if item.name == holdout.input), None)


def _plan_sealed_holdout(seals: list[Any], stage: Any) -> bool:
    """Whether the stage's holdout reads a plan-sealed snapshot: its partition digest is
    plan-sealed, or its holdout input is a snapshot at a plan-sealed id."""
    if stage.holdout is None:
        return False
    if any(seal.digest == stage.holdout.partition_digest for seal in seals):
        return True
    item = _holdout_item(stage)
    return (
        item is not None
        and item.kind == "snapshot"
        and any(seal.snapshot_id == item.snapshot_id for seal in seals)
    )


def reads_plan_sealed_holdout(connection: sqlite3.Connection, stage: Any) -> bool:
    """Whether a spec stage (as submitted or normalized) is the holdout stage of a plan-sealed
    snapshot. Unreadable plan seals answer True for a holdout stage (fail closed)."""
    holdout = getattr(getattr(stage, "evaluation", None), "holdout", None)
    if holdout is None:
        return False
    seals = _seals_or_none(connection)
    if seals is None or any(seal.digest == holdout.partition_digest for seal in seals):
        return True
    item = next((i for i in stage.inputs if i.name == holdout.input), None)
    snapshot_id = getattr(item, "snapshot_id", None)
    return snapshot_id is not None and any(seal.snapshot_id == snapshot_id for seal in seals)


def plan_claim_problem(
    connection: sqlite3.Connection, spec: Any, stage: Any
) -> tuple[str, str] | None:
    """Why ``stage`` is not the holdout stage its module's current locked plan authorises to
    open the plan-sealed snapshot it names, or ``None``.

    The stage must not be a walk-forward (gate evidence) stage; the campaign must be pinned to
    the module whose current plan pins exactly this ``(snapshot_id, digest)``; and that plan
    must declare ``sealed_holdout.claim_scope`` equal to the stage's. A plan marking
    ``scoring.unscored`` authorises no claim, whatever its module's model lets stand beside the
    marker and whether or not admission checks ran. A plan that also declares
    ``sealed_holdout.statistic`` (ADR 0343) bounds the opening: the stage's metrics are exactly
    the statistic and its report (``holdout_statistic_not_planned``), and its inputs exactly the
    holdout input, the plan's model inputs and inputs the plan pins
    (``holdout_inputs_not_planned``). A plan that also declares a gate card fixes where each
    model comes from (``holdout_model_not_frozen``). A plan setting a term core does not enforce
    yet opens nothing (``plan_enforcement``). Anything unreadable refuses (fail closed). Only called
    for a stage whose holdout is plan-sealed."""
    from . import research_split_checks
    from .score_terms import plan_unscored

    holdout = stage.holdout
    if getattr(stage, "gate_evidence", None) is not None:
        return (
            HOLDOUT_STAGE_IS_FOLD_STAGE,
            f"Stage {stage.key}: a holdout stage for a plan-sealed snapshot must not carry "
            "gate_evidence; a walk-forward stage never reads the sealed holdout",
        )

    def not_planned(why: str) -> tuple[str, str]:
        return (
            HOLDOUT_CLAIM_NOT_PLANNED,
            f"Stage {stage.key}: holdout input {holdout.input!r} is a plan-sealed snapshot and "
            f"{why}; only the claim the pinned module's current locked plan declares may open it",
        )

    module_id = getattr(spec, "module_id", None)
    if not module_id:
        return not_planned("the campaign is pinned to no module")
    if plan_unscored(connection, module_id):
        return not_planned(f"module {module_id}'s current plan is unscored")
    try:
        declared = research_split_checks.declared_split_policy(connection, module_id)
    except Exception:  # noqa: BLE001 - a plan that cannot be read authorises nobody
        return not_planned(f"module {module_id}'s plan cannot be read")
    unenforced = plan_enforcement_problem(connection, module_id, declared=declared)
    if unenforced is not None:
        return unenforced[0], f"Stage {stage.key}: {unenforced[1]}; its holdout stays sealed"
    item = _holdout_item(stage)
    if item is None or item.kind != "snapshot":
        return not_planned("the holdout input is not a snapshot")
    if declared.get("holdout_snapshot") != (item.snapshot_id, item.digest):
        return not_planned(f"module {module_id}'s current plan does not pin it")
    scope = declared.get("holdout_claim_scope")
    if scope is None:
        return not_planned(f"module {module_id}'s current plan declares no claim scope")
    if scope != holdout.claim_scope:
        return not_planned(f"the plan's claim scope is not {holdout.claim_scope!r}")
    statistic = declared.get("holdout_statistic")
    if statistic is None:
        return None
    problem = _statistic_problem(connection, module_id, stage, statistic, not_planned)
    if problem is not None or declared.get("holdout_gate_card") is None:
        return problem
    from .holdout_admission import frozen_model_problem

    return frozen_model_problem(connection, stage, declared, _plan_ref(connection, module_id))


def _statistic_problem(
    connection: sqlite3.Connection,
    module_id: str,
    stage: Any,
    statistic: Mapping[str, Any],
    not_planned: Any,
) -> tuple[str, str] | None:
    """ADR 0343: why ``stage`` reports or reads more (or less) than the plan's
    ``sealed_holdout.statistic`` allows one opening, or ``None``. The plan's reference and
    pinned inputs must be readable (fail closed: ``holdout_claim_not_planned``)."""
    from .score_terms import ScoreTermsRefused, plan_pinned_inputs

    if _plan_ref(connection, module_id) is None:
        return not_planned(f"module {module_id}'s locked plan reference cannot be read")
    try:
        pinned = frozenset(plan_pinned_inputs(connection, module_id).values())
    except ScoreTermsRefused:
        return not_planned(f"module {module_id}'s pinned inputs cannot be read")
    metric, report = statistic["metric"], sorted(statistic["report"])
    metrics = sorted({item.name for item in stage.metrics})
    if metrics != sorted({metric, *report}):
        return (
            HOLDOUT_STATISTIC_NOT_PLANNED,
            f"Stage {stage.key}: its metrics {metrics} are not exactly the plan's holdout "
            f"statistic {metric!r} and report {report}; one opening of the sealed holdout "
            "reports only what the plan declares",
        )
    optional = sorted({metric, *report} - required_metric_names(stage))
    if optional:
        return (
            HOLDOUT_STATISTIC_NOT_PLANNED,
            f"Stage {stage.key}: the plan's holdout metrics {optional} are not required "
            "(required: false); every number the plan types for the one opening must be "
            "recorded and finite for the stage to succeed",
        )
    holdout_input = stage.holdout.input
    models = set(statistic["model_inputs"])
    if holdout_input in models:
        return (
            HOLDOUT_INPUTS_NOT_PLANNED,
            f"Stage {stage.key}: the holdout input {holdout_input!r} is named as one of the "
            f"plan's model inputs {sorted(models)}; one opening scores a model on the holdout, "
            "not the holdout itself",
        )
    names = {item.name for item in stage.inputs}
    pinned_names = {item.name for item in stage.inputs if _pinned_by_plan(item, pinned)}
    allowed = {holdout_input} | models | pinned_names
    if names != allowed:
        return (
            HOLDOUT_INPUTS_NOT_PLANNED,
            f"Stage {stage.key}: its inputs are not exactly the holdout input "
            f"{holdout_input!r}, the plan's model inputs {sorted(models)} and inputs whose "
            f"digest the plan pins (unplanned: {sorted(names - allowed)}; missing: "
            f"{sorted(allowed - names)}); one opening reads only what the plan declares",
        )
    several = sorted(
        item.name for item in stage.inputs if item.name in models and not _one_model_file(item)
    )
    if several:
        return (
            HOLDOUT_INPUTS_NOT_PLANNED,
            f"Stage {stage.key}: the plan's model inputs {several} do not each resolve to "
            "exactly one file (a stage input reading one output path, or a one-file "
            "snapshot or artifact); the typed opening records one content digest per model",
        )
    return None


def _one_model_file(item: Any) -> bool:
    """ADR 0343: a model input names exactly one content digest at the opening."""
    if item.kind == "stage":
        return len(item.paths) == 1
    return len(_content_digests(item)) == 1


def _content_digests(item: Any) -> tuple[str, ...]:
    """Every content digest the spec pins for an input (none for a stage input)."""
    from .campaign_models import input_digests

    if item.kind == "public_artifact":
        return tuple(sha for _name, _url, sha, _size in item.public_files)
    return input_digests(item)


def _pinned_by_plan(item: Any, pinned: frozenset[str]) -> bool:
    digests = _content_digests(item)
    return bool(digests) and all(digest in pinned for digest in digests)


def _plan_ref(connection: sqlite3.Connection, module_id: str) -> tuple[str, str] | None:
    """``(experiment_id, plan_digest)`` of the locked plan the enabled module's config names
    (``experiment_ref``, ADR 0194), read from the same row as its split policy."""
    from .research_module_state import enabled_rows

    config = next(
        (
            row["config"]
            for row in enabled_rows(connection)
            if row["module_id"] == module_id and row["enabled"]
        ),
        None,
    )
    ref = config.get("experiment_ref") if isinstance(config, Mapping) else None
    if not isinstance(ref, str) or ref.count("@") != 1:
        return None
    experiment_id, digest = ref.split("@")
    return (experiment_id, digest) if experiment_id and digest else None


def _statistic_record(
    connection: sqlite3.Connection, spec: Any, stage: Any, campaign: Mapping[str, Any]
) -> str | None:
    """ADR 0343: the ``statistic_json`` a claim opens with when the plan that authorised it
    declares ``sealed_holdout.statistic``, else ``None``. Read in the claim transaction right
    after ``plan_claim_problem`` passed on the same plan, so a later re-lock cannot retype the
    opening. ``value`` stays ``null`` until ``score_claim`` closes the claim. A plan that
    cannot be read here authorises nothing (``holdout_claim_not_planned``).

    A plan with a gate card also records the card's digest and pass rule, which stage output
    each model came from, and ``frozen_candidates``: every model the card would have accepted
    for each name, so a choice among several is on the record. ``score_claim`` reads the rule
    from here, never from a plan."""
    from . import research_split_checks
    from .holdout_admission import frozen_candidates

    module_id = getattr(spec, "module_id", None)
    if not module_id:
        return None
    unreadable = PlanSealRefused(
        HOLDOUT_CLAIM_NOT_PLANNED,
        f"Stage {stage.key}: module {module_id}'s plan cannot be read to type the opening",
    )
    try:
        declared = research_split_checks.declared_split_policy(connection, module_id)
    except Exception:  # noqa: BLE001 - a plan that cannot be read authorises nobody
        raise unreadable from None
    statistic = declared.get("holdout_statistic")
    if statistic is None:
        return None
    ref = _plan_ref(connection, module_id)
    if ref is None:
        raise unreadable
    by_name = {item.name: item for item in stage.inputs}
    record: dict[str, Any] = {
        "metric": statistic["metric"],
        "value": None,
        "experiment_id": ref[0],
        "plan_digest": ref[1],
        "model_inputs": [
            {"name": name, "digest": _model_input_digest(connection, campaign["id"], by_name[name])}
            for name in statistic["model_inputs"]
        ],
    }
    card = declared.get("holdout_gate_card")
    if card is not None:
        for entry in record["model_inputs"]:
            item = by_name[entry["name"]]
            entry |= {
                "campaign_id": item.campaign_id,
                "stage": item.stage,
                "output": card["frozen_from"][entry["name"]]["output"],
            }
        record |= {
            "gate_card_digest": canonical_digest(card),
            "comparison": card["statistic"]["comparison"],
            "threshold": card["statistic"]["threshold"],
            "periods_metric": card["periods_metric"],
            "min_periods": card["min_periods"],
            "frozen_candidates": frozen_candidates(
                connection, campaign["org_id"], campaign["project_id"], declared, ref
            ),
        }
    return json.dumps(record, sort_keys=True)


def _model_input_digest(connection: sqlite3.Connection, campaign_id: str, item: Any) -> str | None:
    """The one content digest a model input carries at the opening: the pinned digest of a
    snapshot, artifact or one-file input, or for a stage input reading one output path, the
    sha256 the upstream stage's succeeded attempt recorded for it. ``plan_claim_problem``
    refuses a model input holding several files (``_one_model_file``), so ``None`` means only
    that the upstream record names no sha256 for the path."""
    if item.kind != "stage":
        digests = _content_digests(item)
        return digests[0] if len(digests) == 1 else None
    if len(item.paths) != 1:
        return None
    row = connection.execute(
        """SELECT m.artifacts_json FROM campaign_stage_attempts a
        JOIN artifact_manifests m ON m.id=a.manifest_id
        WHERE a.campaign_id=? AND a.stage_key=? AND a.status='succeeded'
        ORDER BY a.attempt DESC LIMIT 1""",
        (campaign_id, item.stage),
    ).fetchone()
    try:
        listed = json.loads(row[0]) if row is not None else []
        found = next((e["sha256"] for e in listed if e["relative_path"] == item.paths[0]), None)
    except (TypeError, ValueError, KeyError):
        return None
    return found if isinstance(found, str) else None


def plan_holdout_refusal(
    connection: sqlite3.Connection,
    spec: Any,
    stage: Any,
    campaign_id: str | None,
    *,
    project_id: str | None = None,
) -> tuple[str, str] | None:
    """For a holdout stage reading a plan-sealed snapshot: ``plan_claim_problem``, then any
    claim on it by another campaign in any scope (``holdout_already_claimed``), and any such
    claim on another partition sharing one of its non-empty files (``_claimed_copy``: a
    relock pinning a byte copy of a claimed snapshot opens nothing). ``None`` for every other
    stage. Raises ``PlanSealRefused`` when the plan seals cannot be read.

    ``project_id`` is the caller's project: a claim (on the digest or a copy) in another
    project, or any claim when ``None``, is reported without its campaign, scope, status or
    partition (``_undescribed_holder``)."""
    if stage.holdout is None:
        return None
    seals = plan_seals(connection)
    if not _plan_sealed_holdout(seals, stage):
        item = _holdout_item(stage)
        if item is not None and _plan_sealed_copy(connection, seals, item):
            # A copy of a plan-sealed snapshot (its files under a new id and digest) is
            # plan-sealed too, and never the plan's claim.
            return (PLAN_SEALED_INPUT_REFUSED, _copy_reason(stage, item))
        return None
    problem = plan_claim_problem(connection, spec, stage)
    if problem is not None:
        return problem
    found = existing_claim_any_scope(connection, stage.holdout.partition_digest, campaign_id)
    if found is not None:
        holder = _undescribed_holder(found, project_id)
        if holder is not None:
            return (
                HOLDOUT_ALREADY_CLAIMED,
                f"Stage {stage.key}: its plan-sealed partition was already claimed {holder}; "
                "a plan-sealed holdout opens once in any scope",
            )
        return (
            HOLDOUT_ALREADY_CLAIMED,
            f"Stage {stage.key}: plan-sealed partition {stage.holdout.partition_digest[:12]} "
            f"was already claimed (scope {found['claim_scope']!r}) by campaign "
            f"{found['campaign_id']} ({found['status']}); a plan-sealed holdout opens once in "
            "any scope",
        )
    return _claimed_copy_refusal(connection, stage, campaign_id, project_id)


def _claimed_copy_refusal(
    connection: sqlite3.Connection,
    stage: Any,
    campaign_id: str | None,
    project_id: str | None,
) -> tuple[str, str] | None:
    """``holdout_already_claimed`` when another campaign claimed a partition sharing a
    non-empty file with the stage's holdout input under another digest (``_claimed_copy``).
    The reason names the claim only when it is in ``project_id``; a claim in another project
    (or any claim when ``project_id`` is ``None``) is not described (``_undescribed_holder``)."""
    item = _holdout_item(stage)
    found = _claimed_copy(connection, item, campaign_id) if item is not None else None
    if found is None:
        return None
    holder = _undescribed_holder(found, project_id)
    if holder is not None:
        return (
            HOLDOUT_ALREADY_CLAIMED,
            f"Stage {stage.key}: holdout input {item.name!r} shares non-empty files with a "
            f"partition already claimed {holder} under another digest; the bytes of a "
            "plan-sealed holdout open once, whichever snapshot pins them",
        )
    return (
        HOLDOUT_ALREADY_CLAIMED,
        f"Stage {stage.key}: holdout input {item.name!r} shares non-empty files with "
        f"partition {found['partition_digest'][:12]}, already claimed (scope "
        f"{found['claim_scope']!r}) by campaign {found['campaign_id']} ({found['status']}) "
        "under another digest; the bytes of a plan-sealed holdout open once, whichever "
        "snapshot pins them",
    )


def _claimed_copy(
    connection: sqlite3.Connection, item: Any, campaign_id: str | None
) -> dict[str, Any] | None:
    """A claim, not voided, by another campaign (any scope, any project) on a partition other
    than the snapshot ``item`` itself that shares one of its non-empty files: a claimed artifact
    with one of its file sha256s, or a stored snapshot (a copy, or an earlier pin) whose inventory
    lists one. ``None`` when there is none. Read from stored inventory rows; an unreadable
    inventory raises ``PlanSealRefused(plan_seal_unreadable)`` (fail closed). The result also
    carries the claim's ``project_id``, for the reason builder only."""
    if item.kind != "snapshot":
        return None
    unreadable = PlanSealRefused(PLAN_SEAL_UNREADABLE, "a snapshot inventory is unreadable")
    try:
        row = connection.execute(
            "SELECT manifest_json FROM source_snapshots WHERE id=?", (item.snapshot_id,)
        ).fetchone()
        if row is None:
            return None  # not stored: admission refuses an unknown snapshot elsewhere
        entries = _inventory_entries(row[0])
        if entries is None:
            raise unreadable
        files = {sha for sha, size, _path in entries if size > 0}
        if not files:
            return None
        claims = connection.execute(
            """SELECT * FROM campaign_holdout_claims WHERE partition_digest<>?
            AND campaign_id IS NOT ? AND status<>'voided' ORDER BY opened_at, id""",
            (item.digest, campaign_id),
        ).fetchall()
        for claim in claims:
            if claim["partition_digest"] in files:
                return {**_claim(claim), "project_id": claim["project_id"]}
            for other in connection.execute(
                "SELECT manifest_json FROM source_snapshots WHERE digest=?",
                (claim["partition_digest"],),
            ):
                other_entries = _inventory_entries(other[0])
                if other_entries is None:
                    raise unreadable
                if any(size > 0 and sha in files for sha, size, _path in other_entries):
                    return {**_claim(claim), "project_id": claim["project_id"]}
    except sqlite3.Error as error:
        raise unreadable from error
    return None


def sealed_input_refusal(connection: sqlite3.Connection, project_id: str, stage: Any) -> str | None:
    """Why this stage may not receive one of its inputs, or ``None`` (ADR 0068).

    * A sealed partition (``sealed_digests``: claimed, or declared by an approved campaign) is
      read only by a holdout stage that names it as its holdout input.
    * An ``artifact`` input may not come from another campaign's holdout stage: a scorer's
      outputs (per-example predictions, for example) must not feed back into selection.

    * A plan-sealed input (a snapshot any locked plan version pins as a sealed
      input, in any project) is refused, by content digest or by snapshot id, to every stage but
      a holdout stage naming it; the reason starts with ``plan_sealed_input_refused:``. So is
      any input holding one of its non-empty files (``_sealed_file_shas``): a snapshot whose
      stored inventory lists that file sha256 (a composed or re-registered copy), or an
      artifact or artifact-folder file with it. A holdout stage may name such an input only
      when it is exactly a pinned ``(snapshot_id, digest)``; a copy named as the holdout
      input is refused the same way.

    Used at submit and approval, and again by the runner before each input release, so a
    campaign approved before the partition was sealed is still refused once it is. Raises
    ``PlanSealRefused`` when the plan seals cannot be read (fail closed)."""
    seals = plan_seals(connection)
    plan_digests = frozenset(seal.digest for seal in seals)
    plan_ids = frozenset(seal.snapshot_id for seal in seals)
    sealed_files = _sealed_file_shas(connection, seals)
    claimed = _project_sealed(connection, project_id) | plan_digests
    holdout = stage.holdout
    for item in stage.inputs:
        if item.kind == "public_artifact":
            continue  # public data fetched on the provider (ADR 0097) is never a sealed partition
        digests = _item_digests(item)
        named = holdout is not None and holdout.input == item.name
        by_id = item.kind == "snapshot" and item.snapshot_id in plan_ids
        by_file = bool(sealed_files) and _holds_sealed_file(connection, item, digests, sealed_files)
        if not named and (by_id or by_file or any(d in plan_digests for d in digests)):
            return (
                f"{PLAN_SEALED_INPUT_REFUSED}: Stage {stage.key}: input {item.name!r} is a "
                "snapshot a locked plan pins as a sealed input; only a holdout stage naming it "
                "may read it"
            )
        if named and (by_id or by_file or any(d in plan_digests for d in digests)):
            if not _is_pinned_pair(seals, item):
                return f"{PLAN_SEALED_INPUT_REFUSED}: {_copy_reason(stage, item)}"
        if any(d in claimed for d in digests) and (holdout is None or holdout.input != item.name):
            return (
                f"Stage {stage.key}: input {item.name!r} is a sealed partition (claimed, or "
                "declared by an approved holdout stage); "
                "only a final holdout evaluation stage may read it"
            )
        if item.kind in ("artifact", "artifact_folder") and _holdout_stage(
            connection, project_id, item.campaign_id, item.stage
        ):
            return (
                f"Stage {stage.key}: input {item.name!r} is an output of holdout stage "
                f"{item.stage} of campaign {item.campaign_id}; a held-out score never feeds "
                "another campaign"
            )
    return None


def _item_digests(item: Any) -> tuple[str | None, ...]:
    if item.kind == "artifact_folder":
        return tuple(sha for _out, _path, sha in item.files)
    return (item.digest if item.kind == "snapshot" else item.sha256,)


def _is_pinned_pair(seals: list[Any], item: Any) -> bool:
    """Whether ``item`` is a snapshot at exactly a plan-pinned ``(snapshot_id, digest)``."""
    return item.kind == "snapshot" and any(
        (seal.snapshot_id, seal.digest) == (item.snapshot_id, item.digest) for seal in seals
    )


def _plan_sealed_copy(connection: sqlite3.Connection, seals: list[Any], item: Any) -> bool:
    """Whether ``item`` holds a plan-sealed file without being the pinned snapshot itself."""
    if item.kind == "public_artifact" or _is_pinned_pair(seals, item):
        return False
    sealed_files = _sealed_file_shas(connection, seals)
    return bool(sealed_files) and _holds_sealed_file(
        connection, item, _item_digests(item), sealed_files
    )


def _copy_reason(stage: Any, item: Any) -> str:
    return (
        f"Stage {stage.key}: holdout input {item.name!r} holds files of a snapshot a locked "
        "plan pins as a sealed input but is not that pinned (snapshot_id, digest); a copy of "
        "a plan-sealed snapshot is never a holdout input"
    )


def _sealed_file_shas(connection: sqlite3.Connection, seals: list[Any]) -> frozenset[str]:
    """The sha256 of every non-empty file in every stored snapshot a plan seals (by pinned id
    or pinned digest, in any project), read from the stored inventory rows, not file bytes.
    A pin naming no stored snapshot adds nothing; a stored inventory that cannot be read
    raises ``PlanSealRefused(plan_seal_unreadable)`` (fail closed).

    A segment file its own plan released after scoring is left out (``_released_prefixes``).
    The result is a union over seals, so another experiment's seal on the same bytes holds."""
    shas: set[str] = set()
    released = _releases_or_none(connection)
    for seal in seals:
        try:
            rows = connection.execute(
                "SELECT id, manifest_json FROM source_snapshots WHERE id=? OR digest=?",
                (seal.snapshot_id, seal.digest),
            ).fetchall()
        except sqlite3.Error as error:
            raise PlanSealRefused(
                PLAN_SEAL_UNREADABLE, "the sealed snapshot inventories are unreadable"
            ) from error
        for row in rows:
            entries = _inventory_entries(row[1])
            if entries is None:
                raise PlanSealRefused(
                    PLAN_SEAL_UNREADABLE, f"sealed snapshot {row[0]}'s inventory is unreadable"
                )
            open_paths = _released_prefixes(connection, released, seal, row[0])
            shas.update(
                sha
                for sha, size, path in entries
                if size > 0 and not (open_paths and path.startswith(open_paths))
            )
    return frozenset(shas)


def _releases_or_none(connection: sqlite3.Connection) -> list[Any]:
    """The recorded sealed-window releases; none when unreadable, so every file stays sealed."""
    from .sealed_window_releases import released_windows

    try:
        return released_windows(connection)
    except PlanSealRefused:
        return []


def _released_prefixes(
    connection: sqlite3.Connection, released: Iterable[Any], seal: Any, snapshot_id: str
) -> tuple[str, ...]:
    """The path prefixes of a sealed snapshot whose files its own experiment released: one
    ``segments/<connector>/`` per release of ``seal.experiment_id`` whose window holds the
    whole event range of the snapshot's segmented cut. Everything else in the snapshot, its
    manifest included, stays sealed; so does everything when the manifest cannot be read."""
    own = [item for item in released if item.experiment_id == seal.experiment_id]
    if not own:
        return ()
    try:
        manifest = read_cut_manifest(connection, snapshot_id)
        if manifest is None or json.loads(manifest).get("version") != SEGMENTED_CUT_VERSION:
            return ()
        return tuple(
            f"segments/{item.connector_id}/"
            for item in own
            if cut_inside_window(manifest, item.start, item.end)
        )
    except Exception:  # noqa: BLE001 - any failure to read the cut keeps its files sealed
        return ()


SEGMENTED_CUT_VERSION = "tessera-dated-rows-v2"


def cut_inside_window(manifest: bytes, start: str, end: str) -> bool:
    """Whether a cut manifest's event floor and bound both lie in the inclusive UTC days
    ``start``..``end``. An unbounded cut does not. Raises ``ValueError`` when malformed."""
    from .sealed_windows import _first_instant

    coverage, floor = cut_event_coverage(manifest), cut_event_floor(manifest)
    if coverage is None or floor is None:
        return False
    return _first_instant(floor) >= _first_instant(start) and last_instant(
        coverage[0]
    ) <= last_instant(end)


def _inventory_entries(manifest_json: Any) -> list[tuple[str, int, str]] | None:
    """``(sha256, size, path)`` of each inventory entry, or ``None`` when it cannot be read."""
    try:
        entries = json.loads(manifest_json)["entries"]
        out = [(entry["sha256"], entry["size"], entry["relative_path"]) for entry in entries]
    except (TypeError, ValueError, KeyError):
        return None
    if not all(
        isinstance(sha, str) and isinstance(size, int) and isinstance(path, str)
        for sha, size, path in out
    ):
        return None
    return out


def _holds_sealed_file(
    connection: sqlite3.Connection,
    item: Any,
    digests: tuple[str | None, ...],
    sealed_files: frozenset[str],
) -> bool:
    """Whether the input holds a plan-sealed file: an artifact (or folder file) whose sha256
    is one, or a snapshot whose stored inventory lists one. A snapshot input whose stored
    inventory cannot be read counts as holding one (fail closed)."""
    if item.kind in ("artifact", "artifact_folder"):
        return any(d in sealed_files for d in digests)
    if item.kind != "snapshot":
        return False
    row = connection.execute(
        "SELECT manifest_json FROM source_snapshots WHERE id=?", (item.snapshot_id,)
    ).fetchone()
    if row is None:
        return False  # not stored: admission refuses an unknown snapshot elsewhere
    entries = _inventory_entries(row[0])
    return entries is None or any(sha in sealed_files for sha, _size, _path in entries)


def sealed_digests(connection: sqlite3.Connection, project_id: str) -> set[str]:
    """Partitions sealed in the project: every claimed digest, and every holdout digest an
    approved campaign declares (ADR 0068). A partition is sealed from the first human approval
    of a spec that names it as a holdout, before any claim exists, so a selection stage in
    another campaign cannot read it in that window. Specs never approved seal nothing, so an
    unapproved submission cannot block anyone's data.

    Also every digest a locked plan seals (``plan_seals``, instance-wide). Raises
    ``PlanSealRefused`` when those cannot be read."""
    return _project_sealed(connection, project_id) | plan_sealed_digests(connection)


def _project_sealed(connection: sqlite3.Connection, project_id: str) -> set[str]:
    sealed = {
        row["partition_digest"]
        for row in connection.execute(
            "SELECT DISTINCT partition_digest FROM campaign_holdout_claims WHERE project_id=?",
            (project_id,),
        )
    }
    for row in connection.execute(
        """SELECT c.id, c.spec_json FROM campaigns c WHERE c.project_id=?
        AND c.spec_json LIKE '%"holdout"%'
        AND EXISTS (SELECT 1 FROM campaign_approvals a WHERE a.campaign_id=c.id)""",
        (project_id,),
    ):
        declared = _declared_holdouts(row["id"], row["spec_json"])
        if not declared and not _is_json(row["spec_json"]):
            raise _unreadable_spec(row["id"])
        sealed.update(declared)
    return sealed


def _is_json(text: str) -> bool:
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def _unreadable_spec(campaign_id: str) -> PlanSealRefused:
    return PlanSealRefused(
        PLAN_SEAL_UNREADABLE,
        f"approved campaign {campaign_id}'s stored spec cannot be read, so what it seals is "
        "unknown",
    )


def _raw_holdouts(campaign_id: str, spec_json: str) -> frozenset[str]:
    """The holdout digests of a stored spec the current models no longer parse, read from its
    JSON. A holdout without a readable digest raises (fail closed). Text that is not JSON
    names none here: ``_project_sealed`` refuses it."""
    try:
        spec = json.loads(spec_json)
    except ValueError:
        return frozenset()
    found = set()
    try:
        for stage in spec["stages"]:
            holdout = (stage.get("evaluation") or {}).get("holdout")
            if holdout is None:
                continue
            if _SHA256.fullmatch(holdout["partition_digest"]) is None:
                raise ValueError("partition_digest")
            found.add(holdout["partition_digest"])
    except (AttributeError, KeyError, TypeError, ValueError):
        raise _unreadable_spec(campaign_id) from None
    return frozenset(found)


_SHA256 = re.compile(r"[0-9a-f]{64}")


# Declared holdout digests per campaign, so a release does not parse every approved holdout
# spec in the project again. Keyed by campaign id and checked against the stored spec text, so
# a changed spec is parsed afresh. Guarded by a lock because the runner and API may share a
# process; bounded, evicting the oldest entry when full.
_DECLARED_LOCK = threading.Lock()
_DECLARED: dict[str, tuple[str, frozenset[str]]] = {}
_DECLARED_LIMIT = 4096


def _declared_holdouts(campaign_id: str, spec_json: str) -> frozenset[str]:
    with _DECLARED_LOCK:
        cached = _DECLARED.get(campaign_id)
    if cached is not None and cached[0] == spec_json:
        return cached[1]
    from .campaign_models import parse_spec_json

    try:
        stages = normalize(parse_spec_json(spec_json)).stages
    except ValueError:
        declared = _raw_holdouts(campaign_id, spec_json)
    else:
        declared = frozenset(s.holdout.partition_digest for s in stages if s.holdout is not None)
    with _DECLARED_LOCK:
        _DECLARED.pop(campaign_id, None)
        while len(_DECLARED) >= _DECLARED_LIMIT:
            del _DECLARED[next(iter(_DECLARED))]  # dicts keep insertion order: drop the oldest
        _DECLARED[campaign_id] = (spec_json, declared)
    return declared


def route_data_class_sealed(
    connection: sqlite3.Connection, project_id: str, route_id: str, data_digest: str | None
) -> bool:
    """True when a Salad route runs a holdout stage or reads a sealed partition (ADR 0068).

    The guardian is told so at reserve and then never reads or stores the run's container log
    (its tail is recorded as the closed ``data_class_sealed`` token instead). Fail closed: a
    campaign spec that no longer parses, or no longer names the stage, counts as sealed, and so
    does any route while the plan seals cannot be read."""
    try:
        return _route_sealed(connection, project_id, route_id, data_digest)
    except PlanSealRefused:
        return True


def _route_sealed(
    connection: sqlite3.Connection, project_id: str, route_id: str, data_digest: str | None
) -> bool:
    from .campaign_models import input_digests, parse_spec_json

    sealed = sealed_digests(connection, project_id)
    if data_digest is not None and data_digest in sealed:
        return True
    row = connection.execute(
        """SELECT a.stage_key, c.spec_json FROM campaign_salad_attempts s
        JOIN campaign_stage_attempts a ON a.id=s.attempt_id
        JOIN campaigns c ON c.id=a.campaign_id
        WHERE s.route_id=? AND c.project_id=?""",
        (route_id, project_id),
    ).fetchone()
    if row is None:
        return False
    try:
        stages = normalize(parse_spec_json(row["spec_json"])).stages
    except ValueError:
        return True
    stage = next((s for s in stages if s.key == row["stage_key"]), None)
    if stage is None or stage.holdout is not None:
        return True
    return any(d in sealed for item in stage.inputs for d in input_digests(item))


def plan_sealed_holdout_output(
    connection: sqlite3.Connection, org_id: str, digest: str, campaign_id: str | None = None
) -> str | None:
    """ADR 0343: why a score may not take returns whose sha256 is ``digest``, or ``None``.

    Refused when ``digest`` is recorded as an output (``campaign_stage_io``) of a stage, in any
    campaign of ``org_id``, that declares ``evaluation.holdout`` on a plan-sealed partition
    (``_plan_sealed_holdout``: sealed by any locked plan version), whether or not the plan
    declares ``sealed_holdout.statistic``. A holdout on a partition no plan seals is not
    refused here: such a stage may still be a gate stage. Fail closed: unreadable plan seals
    refuse when the digest is an output of any holdout stage, and a stored spec that no longer
    parses refuses (as ``_route_sealed``), since whether its stage is a holdout is unknown.
    Matches the digest only: re-encoded returns are not caught. A ledger-honesty rule, not
    secrecy: the output stays a readable artifact.

    The reason names the matching campaign and stage only when that campaign is the request's
    ``campaign_id``; any other is "another campaign (not described)", as
    ``_undescribed_holder`` redacts a claim the caller may not see (the lookup is
    organisation-wide)."""
    from .campaign_models import parse_spec_json

    rows = connection.execute(
        """SELECT DISTINCT io.campaign_id, io.stage_key, c.spec_json FROM campaign_stage_io io
        JOIN campaigns c ON c.id=io.campaign_id
        WHERE io.org_id=? AND io.project_id IN (SELECT id FROM projects WHERE org_id=?)
        AND io.sha256=? AND io.direction='output' AND c.org_id=?
        ORDER BY io.campaign_id, io.stage_key""",
        (org_id, org_id, digest, org_id),
    ).fetchall()

    def source(found: str, stage_key: str) -> str:
        if campaign_id is not None and found == campaign_id:
            return f"stage {stage_key} of campaign {found}"
        return "a stage of another campaign (not described)"

    holdouts: list[tuple[str, Any]] = []
    for row in rows:
        try:
            stages = normalize(parse_spec_json(row["spec_json"])).stages
        except ValueError:
            return (
                f"the returns are an output of {source(row['campaign_id'], row['stage_key'])} "
                "whose stored spec cannot be read, so it may be a plan-sealed holdout; such "
                "an output takes no gate or diagnostic score (fail closed)"
            )
        stage = next((item for item in stages if item.key == row["stage_key"]), None)
        if stage is not None and stage.holdout is not None:
            holdouts.append((row["campaign_id"], stage))
    if not holdouts:
        return None
    seals = _seals_or_none(connection)
    for found, stage in holdouts:
        if seals is None or _plan_sealed_holdout(seals, stage):
            sealed = "the plan seals cannot be read" if seals is None else "a locked plan seals"
            return (
                f"the returns are an output of holdout {source(found, stage.key)}, whose "
                f"partition {sealed}; a plan-sealed holdout's output takes no gate or "
                "diagnostic score (its statistic is the claim's)"
            )
    return None


def holdout_output_source(
    connection: sqlite3.Connection, project_id: str, manifest_id: str
) -> tuple[str, str] | None:
    """``(campaign_id, stage_key)`` when the manifest holds a holdout stage's outputs."""
    row = connection.execute(
        """SELECT campaign_id, stage_key FROM campaign_stage_attempts
        WHERE manifest_id=? LIMIT 1""",
        (manifest_id,),
    ).fetchone()
    if row is None or not _holdout_stage(
        connection, project_id, row["campaign_id"], row["stage_key"]
    ):
        return None
    return row["campaign_id"], row["stage_key"]


def _holdout_stage(
    connection: sqlite3.Connection, project_id: str, campaign_id: str | None, stage_key: str | None
) -> bool:
    row = connection.execute(
        "SELECT spec_json FROM campaigns WHERE id=? AND project_id=?", (campaign_id, project_id)
    ).fetchone()
    if row is None:
        return False  # resolve_artifact refuses an unknown or foreign source on its own
    from .campaign_models import parse_spec_json

    try:
        stages = normalize(parse_spec_json(row["spec_json"])).stages
    except ValueError:
        return True  # it may have been a holdout stage: its outputs feed nothing (fail closed)
    return any(item.key == stage_key and item.holdout is not None for item in stages)


def check_unclaimed(
    connection: sqlite3.Connection, project_id: str, spec: Any, campaign_id: str | None = None
) -> None:
    """Submit and approval: refuse a spec whose holdout is already claimed in the project,
    and any stage ``sealed_input_refusal`` refuses. ``campaign_id`` is the campaign being
    re-approved: its own claim never counts against it. Raises ``SealedInputRefused`` (a
    ValueError with a ``code``), or ``PlanSealRefused`` when the plan seals are unreadable.

    A holdout stage reading a plan-sealed snapshot must also be the plan's own claim
    (``plan_holdout_refusal``)."""
    normal: NormalSpec = normalize(spec)
    for stage in normal.stages:
        holdout = stage.holdout
        if holdout is not None:
            planned = plan_holdout_refusal(
                connection, normal, stage, campaign_id, project_id=project_id
            )
            if planned is not None:
                raise SealedInputRefused(f"{planned[0]}: {planned[1]}", planned[0])
            found = existing_claim(
                connection, project_id, holdout.partition_digest, holdout.claim_scope
            )
            if found is not None and found["campaign_id"] != campaign_id:
                raise SealedInputRefused(
                    f"Stage {stage.key}: sealed partition {holdout.partition_digest[:12]} was "
                    f"already claimed for scope {holdout.claim_scope!r} by campaign "
                    f"{found['campaign_id']} ({found['status']}); a holdout opens once",
                    HOLDOUT_ALREADY_CLAIMED,
                )
        reason = sealed_input_refusal(connection, project_id, stage)
        if reason is not None:
            code = next((c for c in _REASON_CODES if reason.startswith(c + ":")), None)
            raise SealedInputRefused(reason, code or SEALED_PARTITION)


def open_claim(
    connection: sqlite3.Connection,
    campaign: Mapping[str, Any],
    approval: Mapping[str, Any],
    stage: Any,
    now: str,
    *,
    spec: Any = None,
) -> tuple[bool, dict[str, Any]]:
    """Open (or find this stage's own) claim inside the caller's transaction.

    Returns ``(True, claim)`` when the stage holds the claim, ``(False, other)`` when another
    stage or campaign already holds it. ``other`` always carries a ``project_id`` key, used only
    by the reason builders (``claim_holder_reason``): a claim from the same-project lookup is
    tagged with the campaign's project, one from the any-scope lookup of a plan-sealed
    partition with the claim's own project. The runner fails the attempt on either occupied
    return with failure class ``holdout_already_claimed`` and an unprefixed "claimed ..."
    detail; for the shared-file copy refusal raised below it uses ``sealed_partition`` with a
    reason prefixed ``holdout_already_claimed:``, as for every ``PlanSealRefused``. Every
    stage the claiming stage depends on must have succeeded (the runner only gets here then;
    this re-checks it in the same transaction).
    Raises ``PlanSealRefused`` for a copy of a plan-sealed snapshot (``_plan_sealed_copy``)
    or when its inventories cannot be read; and, for a plan-sealed holdout, when the plan
    seals cannot be read, when the stage is not the claim the plan of ``spec``'s module
    authorises (``plan_claim_problem``; no ``spec`` authorises nothing), or when its bytes
    were already claimed under another digest (``_claimed_copy``). The stage's own claim is
    returned only after the same plan checks (not the claimed-copy one) pass again.

    After the own-claim and upstream steps the order is: read the plan seals
    (``plan_seal_unreadable``); then, for a plan-sealed stage, authority, then a claim on the
    digest in any scope; for any other stage, a copy of a plan-sealed snapshot
    (``plan_sealed_input_refused``); then, for every stage, a claim on the same partition and
    scope in its own project; and last, for a plan-sealed stage, a claim on a shared-file copy.
    This differs from ``plan_holdout_refusal``'s order by the same-project lookup before the
    claimed-copy check. When two refusals apply, the earlier one is reported."""
    holdout = stage.holdout
    assert holdout is not None
    own = connection.execute(
        "SELECT * FROM campaign_holdout_claims WHERE campaign_id=? AND stage_key=?",
        (campaign["id"], stage.key),
    ).fetchone()
    if own is not None and own["status"] == "voided":
        # A voided claim released nothing and is closed for good: its own campaign never reuses
        # it, and another campaign may hold the partition by now.
        return False, {**_claim(own), "project_id": campaign["project_id"]}
    if own is not None:
        # A later tick returns the stage its own claim only if it is still authorised: a plan
        # lock pinning the snapshot may have committed since the claim opened (fail closed).
        _refuse_unplanned_own_claim(connection, spec, stage)
        return True, _claim(own)
    upstream = sorted({item.stage for item in stage.inputs if item.kind == "stage"})
    for key in upstream:
        row = connection.execute(
            "SELECT status FROM campaign_stages WHERE campaign_id=? AND stage_key=?",
            (campaign["id"], key),
        ).fetchone()
        if row is None or row["status"] != "succeeded":
            raise RuntimeError(f"holdout stage {stage.key} opened before {key} succeeded")
    # Seal state, then authority, then occupancy (any scope, then same project, then a
    # claimed copy), as the docstring states. Same transaction as the insert below (the
    # runner holds BEGIN IMMEDIATE), so a plan locked after the runner's release re-check
    # still refuses here.
    seals = _seals_or_none(connection)
    if seals is None:
        # Unreadable seals refuse before anything is said about who holds a claim.
        raise PlanSealRefused(PLAN_SEAL_UNREADABLE, "the plan seals cannot be read")
    sealed = _plan_sealed_holdout(seals, stage)
    statistic_json: str | None = None
    if sealed:
        # Not the plan's claim: refused before any claim lookup (no hint that another scope
        # or project holds it).
        problem = plan_claim_problem(connection, spec, stage)
        if problem is not None:
            raise PlanSealRefused(*problem)
        # ADR 0343: typed at the opening, from the plan that just authorised it.
        statistic_json = _statistic_record(connection, spec, stage, campaign)
        # A plan-sealed partition opens once in any scope and any project.
        found = existing_claim_any_scope(connection, holdout.partition_digest, campaign["id"])
        if found is not None:
            return False, found
    else:
        # A copy of a plan-sealed snapshot is never a holdout input; an unreadable inventory
        # raises plan_seal_unreadable (fail closed).
        item = _holdout_item(stage)
        if item is not None and _plan_sealed_copy(connection, seals, item):
            raise PlanSealRefused(PLAN_SEALED_INPUT_REFUSED, _copy_reason(stage, item))
    # The ordinary same-project, same-scope claim (for a plan-sealed stage it also catches
    # another stage of this campaign, which the any-scope lookup excludes).
    found = _in_project(
        existing_claim(
            connection, campaign["project_id"], holdout.partition_digest, holdout.claim_scope
        ),
        campaign["project_id"],
    )
    if found is not None:
        return False, found
    if sealed:
        # Bytes already claimed under another digest.
        problem = _claimed_copy_refusal(connection, stage, campaign["id"], campaign["project_id"])
        if problem is not None:
            raise PlanSealRefused(*problem)
    claim_id = "holdout_claim_" + uuid.uuid4().hex
    try:
        _insert_claim(connection, claim_id, campaign, approval, stage, now, statistic_json)
    except sqlite3.IntegrityError:
        # The unique keys only cover (project_id, partition_digest, claim_scope) and the
        # (campaign_id, stage_key) pair; they do not enforce the any-scope rule for a
        # plan-sealed partition or the cross-digest copy rule, which rely on the caller's
        # BEGIN IMMEDIATE transaction serialising writers. If a same-key writer got there
        # between the lookup and the insert (only possible if that transaction were
        # weakened), the statement is rolled back and the caller gets the same clean
        # refusal as above.
        own = connection.execute(
            "SELECT * FROM campaign_holdout_claims WHERE campaign_id=? AND stage_key=?",
            (campaign["id"], stage.key),
        ).fetchone()
        if own is not None:
            return True, _claim(own)
        found = _in_project(
            existing_claim(
                connection, campaign["project_id"], holdout.partition_digest, holdout.claim_scope
            ),
            campaign["project_id"],
        )
        if found is None:
            raise
        return False, found
    row = connection.execute(
        "SELECT * FROM campaign_holdout_claims WHERE id=?", (claim_id,)
    ).fetchone()
    return True, _claim(row)


def _refuse_unplanned_own_claim(connection: sqlite3.Connection, spec: Any, stage: Any) -> None:
    """Raise ``PlanSealRefused`` when a stage holding its own claim is no longer authorised:
    its holdout is plan-sealed and not the plan's claim, the seals cannot be read, or its
    input is a copy of a plan-sealed snapshot."""
    seals = _seals_or_none(connection)
    if seals is None:
        raise PlanSealRefused(PLAN_SEAL_UNREADABLE, "the plan seals cannot be read")
    if _plan_sealed_holdout(seals, stage):
        problem = plan_claim_problem(connection, spec, stage)
        if problem is not None:
            raise PlanSealRefused(*problem)
        return
    item = _holdout_item(stage)
    if item is not None and _plan_sealed_copy(connection, seals, item):
        raise PlanSealRefused(PLAN_SEALED_INPUT_REFUSED, _copy_reason(stage, item))


def _seals_or_none(connection: sqlite3.Connection) -> list[Any] | None:
    try:
        return plan_seals(connection)
    except PlanSealRefused:
        return None


def _insert_claim(
    connection: sqlite3.Connection,
    claim_id: str,
    campaign: Mapping[str, Any],
    approval: Mapping[str, Any],
    stage: Any,
    now: str,
    statistic_json: str | None = None,
) -> None:
    holdout = stage.holdout
    connection.execute(
        """INSERT INTO campaign_holdout_claims (id, org_id, project_id, partition_digest,
        claim_scope, campaign_id, stage_key, input_name, approval_id, spec_digest, status,
        opened_at, statistic_json) VALUES (?,?,?,?,?,?,?,?,?,?,'opened',?,?)""",
        (
            claim_id,
            campaign["org_id"],
            campaign["project_id"],
            holdout.partition_digest,
            holdout.claim_scope,
            campaign["id"],
            stage.key,
            holdout.input,
            approval["id"],
            campaign["spec_digest"],
            now,
            statistic_json,
        ),
    )


def score_claim(
    connection: sqlite3.Connection,
    campaign_id: str,
    stage_key: str,
    attempt: Mapping[str, Any],
    now: str,
) -> dict[str, Any] | None:
    """Record the succeeded attempt's measured values on its open claim (same transaction).
    Returns the claim as it closed, for the caller's event, or ``None`` when none was open.

    A claim typed at its opening (``statistic_json``, ADR 0343) gets the statistic's measured
    ``value`` in the same ``UPDATE`` that closes it; no plan is read here. A typed claim never
    closes ``scored`` without a finite value: when the measured value is absent or not a
    finite number (the finite-number test of ``campaign_metric_verification``), the claim is
    closed ``spent`` with ``close_reason='statistic_not_finite'`` and no scored values, as
    ``spend_open_claims`` closes a claim whose stage did not succeed. The partition stays
    claimed and the stage outcome is not rewritten (raising here would roll back the stage's
    success and leave the runner retrying the same transaction). ``plan_claim_problem``
    already requires the statistic's metric, so this is a backstop.

    A claim opened under a gate card also gets its ``verdict`` (``pass`` or ``fail``) in that
    ``UPDATE``, by the comparison and threshold recorded at the opening. When ``periods_metric``
    is below ``min_periods``, or is not a finite number, the claim closes ``spent`` with
    ``close_reason='below_min_periods'`` and no verdict."""
    from .campaign_metric_verification import _number

    metrics = {
        item["name"]: item.get("value")
        for item in json.loads(attempt["measurements_json"] or "[]")
        if not str(item.get("name", "")).startswith("evidence_rows.")
    }
    row = connection.execute(
        """SELECT id, statistic_json FROM campaign_holdout_claims
        WHERE campaign_id=? AND stage_key=? AND status='opened'""",
        (campaign_id, stage_key),
    ).fetchone()
    if row is None:
        return None
    statistic_json = row["statistic_json"]
    if statistic_json is not None:
        statistic = json.loads(statistic_json)
        value = metrics.get(statistic["metric"])
        if _number(value) is None:
            return _close_claim(connection, row["id"], "spent", "statistic_not_finite", now)
        statistic["value"] = value
        if "gate_card_digest" in statistic:
            periods = metrics.get(statistic["periods_metric"])
            if _number(periods) is None or periods < statistic["min_periods"]:
                return _close_claim(connection, row["id"], "spent", "below_min_periods", now)
            passed = _COMPARISONS[statistic["comparison"]](value, statistic["threshold"])
            statistic["verdict"] = "pass" if passed else "fail"
        statistic_json = json.dumps(statistic, sort_keys=True)
    connection.execute(
        """UPDATE campaign_holdout_claims SET status='scored', closed_at=?,
        close_reason='stage_succeeded', scored_attempt=?, metrics_json=?, statistic_json=?
        WHERE id=? AND status='opened'""",
        (now, attempt["attempt"], json.dumps(metrics, sort_keys=True), statistic_json, row["id"]),
    )
    return _claim_by_id(connection, row["id"])


def _claim_by_id(connection: sqlite3.Connection, claim_id: str) -> dict[str, Any]:
    return _claim(
        connection.execute(
            "SELECT * FROM campaign_holdout_claims WHERE id=?", (claim_id,)
        ).fetchone()
    )


def _close_claim(
    connection: sqlite3.Connection, claim_id: str, status: str, reason: str, now: str
) -> dict[str, Any]:
    connection.execute(
        """UPDATE campaign_holdout_claims SET status=?, closed_at=?, close_reason=?
        WHERE id=? AND status='opened'""",
        (status, now, reason, claim_id),
    )
    return _claim_by_id(connection, claim_id)


def stamp_release(
    connection: sqlite3.Connection, campaign_id: str, stage_key: str, attempt: int, now: str
) -> dict[str, Any] | None:
    """Record that the stage's open claim released its partition, in the transaction that binds
    the release to ``attempt``. Written once: a renewed release keeps the first stamp. Returns
    the claim when this call stamped it."""
    row = connection.execute(
        """SELECT id FROM campaign_holdout_claims WHERE campaign_id=? AND stage_key=?
        AND status='opened' AND released_at IS NULL""",
        (campaign_id, stage_key),
    ).fetchone()
    if row is None:
        return None
    connection.execute(
        "UPDATE campaign_holdout_claims SET released_at=?, released_attempt=? WHERE id=?",
        (now, attempt, row["id"]),
    )
    return _claim_by_id(connection, row["id"])


def _never_released(connection: sqlite3.Connection, claim: Mapping[str, Any]) -> bool:
    """Proof that no input of the claim's stage was ever released: no stamp, no attempt with a
    release or a grant, and no ``release_snapshot`` step that committed or may have. A
    ``failed`` or ``abandoned`` step committed nothing; any other status is doubt."""
    if claim["released_at"] is not None:
        return False
    key = (claim["campaign_id"], claim["stage_key"])
    return (
        connection.execute(
            """SELECT 1 FROM campaign_stage_attempts WHERE campaign_id=? AND stage_key=?
            AND (release_id IS NOT NULL OR grant_id IS NOT NULL) LIMIT 1""",
            key,
        ).fetchone()
        is None
        and connection.execute(
            """SELECT 1 FROM campaign_step_intents WHERE campaign_id=? AND stage_key=?
            AND step='release_snapshot' AND status NOT IN ('failed','abandoned') LIMIT 1""",
            key,
        ).fetchone()
        is None
    )


def spend_open_claims(
    connection: sqlite3.Connection, campaign_id: str, now: str
) -> list[dict[str, Any]]:
    """Close the claims a finishing campaign still holds open, with the stage's final status as
    the reason and no scored values. A claim proven never released (``_never_released``) is
    ``voided`` and consumes nothing; any doubt ends it ``spent`` and the partition stays
    claimed. Returns the claims as they closed, for the caller's events."""
    return [
        _close_claim(
            connection,
            row["id"],
            "voided" if _never_released(connection, row) else "spent",
            f"stage_{row['stage_status'] or 'unknown'}",
            now,
        )
        for row in connection.execute(
            """SELECT c.*, s.status AS stage_status FROM campaign_holdout_claims c
            LEFT JOIN campaign_stages s
            ON s.campaign_id=c.campaign_id AND s.stage_key=c.stage_key
            WHERE c.campaign_id=? AND c.status='opened'""",
            (campaign_id,),
        ).fetchall()
    ]


# -- the seal check inside a release's own transaction --------------------------------------


def snapshot_release_refusal(
    connection: sqlite3.Connection,
    snapshot: Mapping[str, Any],
    intent_id: str | None,
) -> tuple[str, str] | None:
    """Why ``snapshot`` may not be released to a worker now, as ``(code, reason)``, or ``None``.
    Called in the transaction that writes the release, so a plan locked since the last check
    still refuses. Unreadable plan seals refuse.

    A release by hand (``intent_id`` ``None``) is bound by every seal: a partition claimed or
    declared in the project, a plan-sealed snapshot, and any snapshot holding a plan-sealed
    file. A campaign step (``intent_id``, set only by the delegation check) re-runs its
    stage's own input checks as well, and a holdout stage may release its holdout partition,
    and only that one, while it holds the open claim on it."""
    project_id = snapshot["project_id"]
    try:
        own: frozenset[str] = frozenset()
        if intent_id is not None:
            refused, own = _delegated_release(connection, project_id, intent_id)
            if refused is not None:
                return refused
        digest = snapshot["digest"]
        if digest in own:
            return None
        seals = plan_seals(connection)
        if any(digest == seal.digest or snapshot["id"] == seal.snapshot_id for seal in seals):
            return PLAN_SEALED_INPUT_REFUSED, "a locked plan pins the snapshot as a sealed input"
        if digest in _project_sealed(connection, project_id):
            return (
                SEALED_PARTITION,
                "the snapshot is claimed, or declared by an approved holdout stage",
            )
        entries = _inventory_entries(snapshot["manifest_json"])
        if entries is None:
            raise PlanSealRefused(PLAN_SEAL_UNREADABLE, "the snapshot inventory is unreadable")
        sealed = _sealed_file_shas(connection, seals) - own
        if any(sha in sealed for sha, _size, _path in entries):
            return PLAN_SEALED_INPUT_REFUSED, "the snapshot holds files a locked plan seals"
    except PlanSealRefused as error:
        return error.code, error.detail
    return None


def _delegated_release(
    connection: sqlite3.Connection, project_id: str, intent_id: str
) -> tuple[tuple[str, str] | None, frozenset[str]]:
    """``(refusal, own)`` for a campaign step's release: ``own`` is the digest and the file
    sha256s of the partition the stage holds the open claim on, else empty."""
    from .campaign_models import parse_spec_json

    row = connection.execute(
        """SELECT i.campaign_id, i.stage_key, c.spec_json FROM campaign_step_intents i
        JOIN campaigns c ON c.id=i.campaign_id WHERE i.id=? AND c.project_id=?""",
        (intent_id, project_id),
    ).fetchone()
    try:
        spec = normalize(parse_spec_json(row["spec_json"]))
        stage = spec.stage(row["stage_key"])
    except (TypeError, ValueError, StopIteration):
        raise PlanSealRefused(
            PLAN_SEAL_UNREADABLE, "the releasing stage's spec cannot be read"
        ) from None
    reason = sealed_input_refusal(connection, project_id, stage)
    if reason is not None:
        code = next((c for c in _REASON_CODES if reason.startswith(c + ":")), SEALED_PARTITION)
        return (code, reason.removeprefix(f"{code}: ")), frozenset()
    if stage.holdout is None:
        return None, frozenset()
    planned = plan_holdout_refusal(
        connection, spec, stage, row["campaign_id"], project_id=project_id
    )
    if planned is not None:
        return planned, frozenset()
    digest = stage.holdout.partition_digest
    held = connection.execute(
        """SELECT 1 FROM campaign_holdout_claims WHERE campaign_id=? AND stage_key=?
        AND partition_digest=? AND status='opened'""",
        (row["campaign_id"], stage.key, digest),
    ).fetchone()
    if held is None:
        return (
            HOLDOUT_CLAIM_NOT_PLANNED,
            f"Stage {stage.key} holds no open claim on its holdout partition",
        ), frozenset()
    own = {digest}
    item = _holdout_item(stage)
    if item is not None and item.kind == "snapshot":
        found = connection.execute(
            "SELECT manifest_json FROM source_snapshots WHERE id=?", (item.snapshot_id,)
        ).fetchone()
        own |= {sha for sha, _size, _path in _inventory_entries(found and found[0]) or ()}
    return None, frozenset(own)


def campaign_claims(
    connection: sqlite3.Connection, campaign_id: str, limit: int = -1
) -> list[dict[str, Any]]:
    """A campaign's claims, oldest first; ``limit`` caps the rows (-1: no cap)."""
    return [
        _claim(row)
        for row in connection.execute(
            """SELECT * FROM campaign_holdout_claims WHERE campaign_id=?
            ORDER BY opened_at, id LIMIT ?""",
            (campaign_id, limit),
        )
    ]


def receipt_section(connection: sqlite3.Connection, campaign_id: str) -> dict[str, Any]:
    """Absent for a campaign without a claim, so existing receipts keep their shape."""
    claims = campaign_claims(connection, campaign_id)
    return {"holdout_claims": claims} if claims else {}


def project_claims(
    connection: sqlite3.Connection,
    org_id: str,
    project_id: str,
    partition_digest: str | None = None,
    limit: int = 200,
    *,
    reader: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Tenant-scoped: the caller has already checked the project; the org is re-applied.

    ``reader`` (an agent, audit O-05) keeps only claims of campaigns that reader may read."""
    where = "h.org_id=? AND h.project_id=?"
    params: list[Any] = [org_id, project_id]
    if partition_digest is not None:
        where += " AND h.partition_digest=?"
        params.append(partition_digest)
    if reader is not None:
        clause, own_args = own_clause(reader, "h.campaign_id")
        where += clause
        params.extend(own_args)
    rows = connection.execute(
        f"SELECT h.* FROM campaign_holdout_claims h WHERE {where} "
        "ORDER BY h.opened_at, h.id LIMIT ?",
        (*params, limit),
    )
    return [_claim(row) for row in rows]
