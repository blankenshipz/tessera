"""Owner re-measure of a settled metrics-incomplete attempt from its retained file (ADR 0253).

The campaign already has the metrics artifact in custody. This command re-derives the
declared measurements, hash-checks the stored bytes, and if the stop and completion rules
then pass, moves the attempt, stage and campaign to the outcome they would have had
without another compute run. Spend, holds and grants are unchanged. The original terminal
receipt is never updated; a new append-only revision supersedes it.

Refused (409, nothing written except a true idempotency-key replay) when the artifact hash
does not match, a compute lease is still held, the stage (or a stage it would revive) opens a
sealed or held-out scope, the attempt is not the stage's latest settled ``metrics_incomplete``
failure, or the campaign is not ``failed`` by exactly that stage's miss: any other failed,
cancelled or blocked stage, a stage skipped for any reason but a dead input from this stage,
or a cancel or other stop reason refuses (an already-corrected attempt with the same hash at
the metric's path is a no-write 200).
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .campaign_infra_retry import resource_limit_stop
from .campaign_metric_verification import METRICS_INCOMPLETE, metric_problems
from .campaign_models import normalize, parse_spec_json
from .store import (
    Conflict,
    Forbidden,
    StoreError,
    canonical_digest,  # noqa: F401  (re-exported for tests)
    utc_now,
)

REMEASURE_EVENT = "campaign.remeasure_requested"
REMEASURED_EVENT = "campaign.remeasured"
COMPLETED_EVENT = "campaign.completed"
REMEASURE_PATH = "/campaigns/{campaign_id}/re-measure"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class RemeasureCampaign(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    stage_key: str = Field(min_length=1, max_length=64)
    attempt: int = Field(ge=1, le=5)
    reason: str = Field(min_length=1, max_length=300)
    artifact_sha256: str
    artifacts: dict[str, str] | None = None

    @field_validator("artifact_sha256")
    @classmethod
    def _sha256(cls, value: str) -> str:
        if not _SHA256.fullmatch(value):
            raise ValueError("artifact_sha256 must be a 64-character lowercase hex sha256")
        return value

    @field_validator("artifacts")
    @classmethod
    def _artifacts(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is None:
            return None
        if not value:
            raise ValueError("artifacts must name at least one path when supplied")
        for path, digest in value.items():
            if not path or not _SHA256.fullmatch(digest):
                raise ValueError("each artifacts entry must be a path to a lowercase sha256")
        return value


def _sealed_or_held_out(stage: Any) -> bool:
    """True when the stage opens a held-out evaluation scope or acts in any seal role.

    Under ADR 0164 a stage can mount sealed data (or anything derived from it) only through a
    role in ``stage.roles``, and parsing refuses every stage that would read it without one.
    So a stage with no roles never opens sealed data; any role at all is refused here (a
    stricter rule than "a role some seal names", which keeps a later seal on the same role
    from slipping past). ``evaluation``/``holdout`` is the ADR 0068 held-out claim."""
    if getattr(stage, "evaluation", None) is not None:
        return True
    if getattr(stage, "holdout", None) is not None:
        return True
    return bool(tuple(getattr(stage, "roles", ()) or ()))


def _dependents(spec: Any, key: str) -> set[str]:
    """Every stage that reads ``key``'s outputs, directly or transitively."""
    readers: dict[str, set[str]] = {}
    for stage in spec.stages:
        for item in stage.inputs:
            if getattr(item, "kind", None) == "stage" and getattr(item, "stage", None):
                readers.setdefault(item.stage, set()).add(stage.key)
    found: set[str] = set()
    todo = [key]
    while todo:
        for reader in readers.get(todo.pop(), ()):
            if reader not in found:
                found.add(reader)
                todo.append(reader)
    return found


_COMPARE = {
    "lt": lambda a, b: a < b,
    "le": lambda a, b: a <= b,
    "gt": lambda a, b: a > b,
    "ge": lambda a, b: a >= b,
    "eq": lambda a, b: a == b,
}


def _stop_results(stage: Any, measurements_json: str) -> tuple[list[dict[str, Any]], bool]:
    """``CampaignRunner._stage_succeeded``'s stop-rule results, and whether one fired."""
    measured = {
        item["name"]: item["value"]
        for item in json.loads(measurements_json or "[]")
        if item.get("value") is not None
    }
    results: list[dict[str, Any]] = []
    fired = False
    for rule in stage.stop_when:
        observed = measured.get(rule.metric)
        outcome: Any = (
            "not_recorded" if observed is None else bool(_COMPARE[rule.op](observed, rule.value))
        )
        fired = fired or outcome is True
        results.append(
            {
                "metric": rule.metric,
                "op": rule.op,
                "value": rule.value,
                "observed": observed,
                "result": outcome,
            }
        )
    return results, fired


def _final_status(stages: list[dict[str, Any]], has_cancels: bool) -> str:
    """``CampaignRunner._maybe_complete``'s rule with no stop reason (cleared by the fix)."""
    if any(stage["status"] == "failed" for stage in stages):
        return "failed"
    if all(stage["status"] == "succeeded" for stage in stages):
        return "succeeded"
    if has_cancels and all(
        stage["status"] in {"succeeded", "cancelled", "skipped"} for stage in stages
    ):
        return "stopped"
    return "failed"


def _lease_is_held(
    connection: sqlite3.Connection, campaign_id: str, attempt: dict[str, Any], now: str
) -> bool:
    """An unexpired compute lease on an unreconciled grant of this attempt or campaign."""
    row = connection.execute(
        """SELECT 1 FROM execution_leases l
        JOIN execution_grants g ON g.id = l.grant_id
        WHERE g.status <> 'reconciled'
          AND (l.expires_at > ? OR l.hard_expires_at > ?)
          AND (
            g.id = ?
            OR g.id IN (
                SELECT grant_id FROM campaign_stage_attempts
                WHERE campaign_id=? AND grant_id IS NOT NULL
            )
          )
        LIMIT 1""",
        (now, now, attempt.get("grant_id"), campaign_id),
    ).fetchone()
    return row is not None


def _expected_hashes(body: RemeasureCampaign, paths: list[str]) -> dict[str, str]:
    """Path -> sha256 the operator claims, for every metrics path on the stage."""
    unique = list(dict.fromkeys(paths))
    supplied = dict(body.artifacts or {})
    if len(unique) == 1:
        path = unique[0]
        if path in supplied and supplied[path] != body.artifact_sha256:
            raise Conflict("artifact_sha256 does not match the hash listed for that path.")
        return {path: body.artifact_sha256}
    if not supplied:
        raise Conflict(
            "A stage with more than one metrics file needs an artifacts map of path to sha256."
        )
    for path in unique:
        digest = supplied.get(path)
        if digest is None:
            raise Conflict(f"No sha256 was supplied for metrics path {path}.")
    return {path: supplied[path] for path in unique}


def _manifest_files(connection: sqlite3.Connection, manifest_id: str) -> dict[str, dict[str, Any]]:
    row = connection.execute(
        "SELECT artifacts_json FROM artifact_manifests WHERE id=?", (manifest_id,)
    ).fetchone()
    if row is None:
        raise Conflict("The attempt has no retained artifact manifest.")
    try:
        items = json.loads(row["artifacts_json"])
    except (ValueError, TypeError) as error:
        raise Conflict("The attempt manifest could not be read.") from error
    by_path: dict[str, dict[str, Any]] = {}
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            path = item.get("relative_path") or item.get("path")
            if path:
                by_path[str(path)] = item
    elif isinstance(items, dict):
        for path, item in items.items():
            if isinstance(item, dict):
                by_path[str(path)] = {**item, "relative_path": path}
    return by_path


class CampaignRemeasure:
    """``CampaignStore`` mixin: the owner's re-measure of a settled bookkeeping miss."""

    def _remeasure_actor(self, connection: sqlite3.Connection, live: dict[str, Any]) -> None:
        """The owner's own credential, like a campaign cancel; never an agent or worker."""
        if (
            live.get("kind") == "worker"
            or self._external_scope(connection, live)
            or live["role"] != "human"
        ):
            raise Forbidden("A re-measure needs the owner's control credential.")

    def remeasure_campaign(
        self, principal, campaign_id: str, key: str, digest: str, payload
    ) -> tuple[int, dict[str, Any]]:
        try:
            body = RemeasureCampaign.model_validate(payload)
        except ValidationError as error:
            raise StoreError("Invalid re-measure request.") from error

        def command(connection: sqlite3.Connection, live: dict[str, Any]):
            return self._remeasure(connection, live, campaign_id, body)

        return self._mutate(
            principal,
            key,
            "POST",
            f"/campaigns/{campaign_id}/re-measure",
            digest,
            command,
        )

    def _remeasure(
        self,
        connection: sqlite3.Connection,
        live: dict[str, Any],
        campaign_id: str,
        body: RemeasureCampaign,
    ) -> tuple[int, dict[str, Any]]:
        self._remeasure_actor(connection, live)
        campaign = dict(self._readable_campaign(connection, live, campaign_id))
        attempt_row = connection.execute(
            """SELECT * FROM campaign_stage_attempts
            WHERE campaign_id=? AND stage_key=? AND attempt=?""",
            (campaign["id"], body.stage_key, body.attempt),
        ).fetchone()
        if attempt_row is None:
            raise Conflict("No campaign attempt matches that stage and attempt number.")
        attempt = dict(attempt_row)
        spec = normalize(parse_spec_json(campaign["spec_json"]))
        stage = next((item for item in spec.stages if item.key == body.stage_key), None)
        if stage is None:
            raise Conflict("The campaign spec has no stage with that key.")
        metric_paths = [metric.path for metric in stage.metrics]
        if not metric_paths:
            raise Conflict("The stage declares no metrics to re-measure.")
        expected = _expected_hashes(body, metric_paths)
        spend = {
            "campaign_held_cents": campaign["held_cents"],
            "campaign_settled_cents": campaign["settled_cents"],
            "attempt_hold_cents": attempt["hold_cents"],
            "attempt_settled_cents": attempt["settled_cents"],
        }
        already = self._already_corrected(connection, campaign, attempt, body, expected, spend)
        if already is not None:
            return 200, already
        if (
            attempt["status"] != "failed_permanent"
            or attempt["failure_class"] != METRICS_INCOMPLETE
        ):
            raise Conflict("Re-measure applies only to a settled metrics_incomplete attempt.")
        if attempt["manifest_id"] is None:
            raise Conflict("The attempt has no retained artifact manifest.")
        revive = self._remeasure_scope(connection, campaign, spec, body.stage_key, body.attempt)
        if _sealed_or_held_out(stage):
            raise Conflict("Re-measure is refused for a sealed or held-out stage.")
        for key in revive:
            if _sealed_or_held_out(spec.stage(key)):
                raise Conflict(
                    "Re-measure is refused: a stage it would revive opens a sealed or "
                    "held-out scope."
                )
        now = utc_now()
        if _lease_is_held(connection, campaign["id"], attempt, now):
            raise Conflict("A compute lease on this campaign is still held.")
        files = _manifest_files(connection, attempt["manifest_id"])
        artifact_ids: dict[str, str] = {}
        for path, claimed in expected.items():
            entry = files.get(path)
            if entry is None:
                raise Conflict(f"The retained manifest has no artifact at path {path}.")
            stored = (entry.get("sha256") or entry.get("digest") or "").lower()
            if stored != claimed:
                raise Conflict("The supplied artifact hash does not match the retained manifest.")
            artifact_id = entry.get("artifact_id") or entry.get("id")
            if not artifact_id:
                raise Conflict("The retained manifest does not name the artifact id.")
            content_hex = self._hash_retained_bytes(
                connection, live, campaign, attempt, str(artifact_id)
            )
            if content_hex != claimed:
                raise Conflict("The supplied artifact hash does not match the stored bytes.")
            artifact_ids[path] = str(artifact_id)

        self._event(
            connection,
            live,
            campaign["project_id"],
            None,
            REMEASURE_EVENT,
            1,
            {
                "campaign_id": campaign["id"],
                "attempt_id": attempt["id"],
                "stage_key": body.stage_key,
                "attempt": body.attempt,
                "reason": body.reason,
                "artifact_sha256": body.artifact_sha256,
                "requested_by_principal_id": live["id"],
            },
        )

        measurements = self._derive_all(connection, live, campaign, attempt, stage, artifact_ids)
        measurements_json = json.dumps(measurements, separators=(",", ":"), sort_keys=True)
        problems = metric_problems(stage, measurements_json)
        stop_results, rule_fired = _stop_results(stage, measurements_json)
        stop = rule_fired or resource_limit_stop(
            stage.retry.resource_limit_metrics, measurements_json
        )
        if problems or stop:
            # Genuine miss, or a stop rule that fires on the corrected values: the outcome
            # would not be a plain success, so the settled failure stays as it is.
            self._remeasure_outcome(
                connection,
                live,
                campaign,
                attempt,
                body,
                corrected=False,
                problems=problems,
                campaign_status=campaign["status"],
                revived=[],
            )
            return 200, {
                "campaign_id": campaign["id"],
                "stage_key": body.stage_key,
                "attempt": body.attempt,
                "corrected": False,
                "still_incomplete": bool(problems),
                "stop_rule_fired": bool(stop) and not problems,
                "problems": problems,
                "spend": spend,
            }

        new_status, revision = self._apply_success(
            connection,
            live,
            campaign,
            attempt,
            stage,
            measurements_json,
            stop_results,
            body.reason,
            revive,
        )
        self._remeasure_outcome(
            connection,
            live,
            campaign,
            attempt,
            body,
            corrected=True,
            problems=[],
            campaign_status=new_status,
            revived=revive,
            receipt_revision=revision,
        )
        return 200, {
            "campaign_id": campaign["id"],
            "stage_key": body.stage_key,
            "attempt": body.attempt,
            "corrected": True,
            "campaign_status": new_status,
            "later_stages_pending": revive,
            "steering_paused": bool(revive),
            "receipt_revision": revision,
            "spend": spend,
        }

    def _remeasure_scope(
        self,
        connection: sqlite3.Connection,
        campaign: dict[str, Any],
        spec: Any,
        stage_key: str,
        attempt_number: int,
    ) -> list[str]:
        """Refuse unless the campaign failed only by this stage's metrics miss.

        Returns the dependent stages (topological order) that the miss skipped and a
        correction revives to ``pending``."""
        prefix = f"stage_failed:{stage_key}:{METRICS_INCOMPLETE}"
        reason = campaign["stop_reason"] or ""
        if campaign["status"] != "failed" or not (
            reason == prefix or reason.startswith(prefix + ":")
        ):
            raise Conflict(
                "Re-measure applies only to a campaign that failed by this stage's "
                "metrics_incomplete miss."
            )
        latest = connection.execute(
            "SELECT MAX(attempt) FROM campaign_stage_attempts WHERE campaign_id=? AND stage_key=?",
            (campaign["id"], stage_key),
        ).fetchone()[0]
        if latest != attempt_number:
            raise Conflict("Re-measure applies only to the stage's latest attempt.")
        dependents = _dependents(spec, stage_key)
        cancels = {
            row["stage_key"]
            for row in connection.execute(
                "SELECT stage_key FROM campaign_stage_cancels WHERE campaign_id=?",
                (campaign["id"],),
            )
        }
        revive: list[str] = []
        rows = connection.execute(
            """SELECT stage_key, status FROM campaign_stages WHERE campaign_id=?
            ORDER BY topo_index""",
            (campaign["id"],),
        ).fetchall()
        for row in rows:
            key, status = row["stage_key"], row["status"]
            if key == stage_key:
                if status != "failed" or key in cancels:
                    raise Conflict("Re-measure applies only to a failed, uncancelled stage.")
                continue
            if status == "succeeded":
                continue
            if status == "skipped" and key in dependents and key not in cancels:
                started = connection.execute(
                    """SELECT 1 FROM campaign_stage_attempts
                    WHERE campaign_id=? AND stage_key=? LIMIT 1""",
                    (campaign["id"], key),
                ).fetchone()
                if started is None:
                    revive.append(key)
                    continue
            raise Conflict(f"Re-measure is refused: stage {key} is {status} for another cause.")
        return revive

    def _already_corrected(
        self,
        connection: sqlite3.Connection,
        campaign: dict[str, Any],
        attempt: dict[str, Any],
        body: RemeasureCampaign,
        expected: dict[str, str],
        spend: dict[str, Any],
    ) -> dict[str, Any] | None:
        """A no-write 200 for an attempt this command already corrected with these hashes."""
        if attempt["status"] != "succeeded" or attempt["manifest_id"] is None:
            return None
        corrected = connection.execute(
            """SELECT 1 FROM events WHERE project_id=? AND event_type=?
            AND json_extract(payload_json,'$.attempt_id')=?
            AND json_extract(payload_json,'$.corrected')=1 LIMIT 1""",
            (campaign["project_id"], REMEASURED_EVENT, attempt["id"]),
        ).fetchone()
        if corrected is None:
            return None
        files = _manifest_files(connection, attempt["manifest_id"])
        # The hash the owner supplies must still be the retained file at the metric's path.
        for path, claimed in expected.items():
            entry = files.get(path)
            stored = "" if entry is None else (entry.get("sha256") or entry.get("digest") or "")
            if stored.lower() != claimed:
                return None
        return {
            "campaign_id": campaign["id"],
            "stage_key": body.stage_key,
            "attempt": body.attempt,
            "corrected": True,
            "already_corrected": True,
            "campaign_status": campaign["status"],
            "spend": spend,
        }

    def _remeasure_outcome(
        self,
        connection: sqlite3.Connection,
        live: dict[str, Any],
        campaign: dict[str, Any],
        attempt: dict[str, Any],
        body: RemeasureCampaign,
        *,
        corrected: bool,
        problems: list[str],
        campaign_status: str,
        revived: list[str],
        receipt_revision: int | None = None,
    ) -> None:
        """The audit record of what the re-measure changed (attempt, stage, campaign)."""
        self._event(
            connection,
            live,
            campaign["project_id"],
            None,
            REMEASURED_EVENT,
            1,
            {
                "campaign_id": campaign["id"],
                "attempt_id": attempt["id"],
                "stage_key": body.stage_key,
                "attempt": body.attempt,
                "corrected": corrected,
                "problems": problems[:20],
                "attempt_status": {
                    "from": attempt["status"],
                    "to": "succeeded" if corrected else attempt["status"],
                },
                "stage_status": {"from": "failed", "to": "succeeded" if corrected else "failed"},
                "campaign_status": {"from": campaign["status"], "to": campaign_status},
                "revived_stages": revived,
                "receipt_revision": receipt_revision,
                "requested_by_principal_id": live["id"],
            },
        )

    def _hash_retained_bytes(
        self,
        connection: sqlite3.Connection,
        actor: dict[str, Any],
        campaign: dict[str, Any],
        attempt: dict[str, Any],
        artifact_id: str,
    ) -> str:
        from hashlib import sha256

        from .experiments import ExperimentStore

        admitted_id = attempt.get("admitted_attempt_id")
        if not admitted_id:
            raise Conflict("The attempt has no admitted experiment attempt to re-measure.")
        admitted = connection.execute(
            "SELECT * FROM research_experiment_admitted_attempts WHERE id=?",
            (admitted_id,),
        ).fetchone()
        if admitted is None:
            raise Conflict("The attempt has no admitted experiment attempt to re-measure.")
        admitted_dict = dict(admitted)
        admitted_dict.setdefault("attempt_kind", "admitted")
        admitted_dict.setdefault("project_id", campaign["project_id"])
        # Campaign attempts may not carry project_id; inherit from the campaign via caller.
        experiments = ExperimentStore(self.database_path.parent)
        content, stored = experiments._read_retained_output(
            connection, actor, admitted_dict, admitted_id, artifact_id
        )
        digest = sha256(content).hexdigest()
        if digest != stored:
            raise Conflict("The supplied artifact hash does not match the stored bytes.")
        return digest

    def _derive_all(
        self,
        connection: sqlite3.Connection,
        live: dict[str, Any],
        campaign: dict[str, Any],
        attempt: dict[str, Any],
        stage: Any,
        artifact_ids: dict[str, str],
    ) -> list[dict[str, Any]]:
        from .campaign_bookkeeping_hold import DERIVE_VALUE_MISSING
        from .experiments import ExperimentStore

        experiments = ExperimentStore(self.database_path.parent)
        admitted_id = attempt["admitted_attempt_id"]
        measurements: list[dict[str, Any]] = []
        for metric in stage.metrics:
            artifact_id = artifact_ids[metric.path]
            existing = connection.execute(
                """SELECT id, value_json FROM research_admitted_attempt_measurements
                WHERE attempt_id=? AND name=? ORDER BY created_at DESC LIMIT 1""",
                (admitted_id, metric.name),
            ).fetchone()
            if existing is not None:
                value = None
                try:
                    parsed = json.loads(existing["value_json"])
                    if isinstance(parsed, dict):
                        value = parsed.get("number")
                except (ValueError, TypeError):
                    value = None
                measurements.append(
                    {
                        "name": metric.name,
                        "value": value,
                        "id": existing["id"],
                        "artifact_id": artifact_id,
                    }
                )
                continue
            try:
                body = self._derive_one(
                    experiments, connection, live, campaign, attempt, metric, artifact_id
                )
            except Conflict as error:
                if DERIVE_VALUE_MISSING in str(error):
                    measurements.append(
                        {"name": metric.name, "value": None, "artifact_id": artifact_id}
                    )
                    continue
                raise
            measurements.append(body)
        return measurements

    def _derive_one(
        self,
        experiments: Any,
        connection: sqlite3.Connection,
        live: dict[str, Any],
        campaign: dict[str, Any],
        attempt: dict[str, Any],
        metric: Any,
        artifact_id: str,
    ) -> dict[str, Any]:
        """Derive one measurement on the caller's transaction (never a nested mutate).

        The value comes from ``experiments.retained_json_number``, the same derivation
        ``derive_output_measurement`` uses, so "value missing" cannot drift between them."""
        import uuid

        from .experiments import _bump_admitted_attempt_revision, retained_json_number
        from .store import utc_now as store_now

        admitted_id = attempt["admitted_attempt_id"]
        admitted = experiments._evidence_attempt(connection, live, admitted_id)
        admitted.setdefault("project_id", campaign["project_id"])
        content, artifact_sha256 = experiments._read_retained_output(
            connection, live, admitted, admitted_id, artifact_id
        )

        document = retained_json_number(content, metric.json_pointer)
        value = {
            "number": document,
            "derivation": "retained-json-number-v1",
            "json_pointer": metric.json_pointer,
            "artifact_sha256": artifact_sha256,
        }
        now = store_now()
        ident = "measurement_" + uuid.uuid4().hex
        measurement = {
            "id": ident,
            "attempt_id": admitted_id,
            "name": metric.name,
            "value_json": json.dumps(value, sort_keys=True, separators=(",", ":")),
            "artifact_id": artifact_id,
            "created_at": now,
            "created_by_principal_id": live["id"],
            "source": "derived",
        }
        connection.execute(
            "INSERT INTO research_admitted_attempt_measurements "
            "(id,attempt_id,name,value_json,artifact_id,created_at,created_by_principal_id,source) "
            "VALUES (:id,:attempt_id,:name,:value_json,:artifact_id,:created_at,"
            ":created_by_principal_id,:source)",
            measurement,
        )
        experiments._admit_bound_artifact_reference(
            connection,
            admitted,
            artifact_id,
            f"admitted_experiment_evidence_measurement_{ident}",
            "measurement_artifact",
            now,
            ident,
        )
        revision = _bump_admitted_attempt_revision(connection, admitted)
        experiment = experiments._experiment(connection, live, admitted["experiment_id"])
        experiments._event(
            connection,
            live,
            experiment,
            "experiment.measurement_derived",
            revision,
            {
                "experiment_id": experiment["id"],
                "attempt_id": admitted_id,
                "measurement_id": ident,
                "source": "derived",
                "artifact_id": artifact_id,
                "scientific_validity": "not_assessed",
            },
        )
        return {
            "name": metric.name,
            "value": document,
            "id": ident,
            "artifact_id": artifact_id,
        }

    def _apply_success(
        self,
        connection: sqlite3.Connection,
        live: dict[str, Any],
        campaign: dict[str, Any],
        attempt: dict[str, Any],
        stage: Any,
        measurements_json: str,
        stop_results: list[dict[str, Any]],
        reason: str,
        revive: list[str],
    ) -> tuple[str, int | None]:
        """Attempt and stage to ``succeeded``, revive the dependants this miss skipped, and
        settle the campaign as ``_maybe_complete`` would have. Returns the new campaign
        status and the receipt revision written."""
        from .campaign_io import output_entries, write_io
        from .campaign_receipt_revisions import append_receipt_revision
        from .campaign_receipts import build_receipt

        now = utc_now()
        connection.execute(
            """UPDATE campaign_stage_attempts
            SET status='succeeded', failure_class=NULL, failure_detail=NULL,
                measurements_json=?, revision=revision+1, updated_at=?
            WHERE id=? AND status='failed_permanent'""",
            (measurements_json, now, attempt["id"]),
        )
        connection.execute(
            """UPDATE campaign_stages
            SET status='succeeded', stop_results_json=?, revision=revision+1, updated_at=?
            WHERE campaign_id=? AND stage_key=? AND status='failed'""",
            (json.dumps(stop_results, sort_keys=True), now, campaign["id"], attempt["stage_key"]),
        )
        # As a normal success does: the output index rows a later stage binds its inputs from.
        write_io(
            connection,
            campaign,
            attempt["stage_key"],
            attempt["id"],
            "output",
            output_entries(connection, campaign, stage, attempt["manifest_id"]),
            now,
        )
        for key in revive:
            connection.execute(
                """UPDATE campaign_stages
                SET status='pending', revision=revision+1, updated_at=?
                WHERE campaign_id=? AND stage_key=? AND status='skipped'""",
                (now, campaign["id"], key),
            )
        if revive:
            # More work would spend: the campaign runs again, paused until the owner resumes.
            # Every revived stage starts a fresh attempt, which takes its own snapshot release
            # (the releases freed when the campaign first ended are not reused).
            new_status = "running"
            self._pause_for_remeasure(connection, campaign, now)
        else:
            stages = [
                dict(row)
                for row in connection.execute(
                    "SELECT stage_key, status FROM campaign_stages WHERE campaign_id=?",
                    (campaign["id"],),
                )
            ]
            cancels = connection.execute(
                "SELECT 1 FROM campaign_stage_cancels WHERE campaign_id=? LIMIT 1",
                (campaign["id"],),
            ).fetchone()
            new_status = _final_status(stages, cancels is not None)
            if new_status != "succeeded":
                raise Conflict("Re-measure would not settle the campaign as succeeded.")
        # Spend, holds and grants are not touched: only status and stop reason move.
        connection.execute(
            """UPDATE campaigns
            SET status=?, stop_reason=NULL, revision=revision+1, updated_at=?
            WHERE id=? AND status='failed'""",
            (new_status, now, campaign["id"]),
        )
        current = connection.execute(
            "SELECT * FROM campaigns WHERE id=?", (campaign["id"],)
        ).fetchone()
        receipt, receipt_digest = build_receipt(connection, current, new_status)
        try:
            revision = append_receipt_revision(
                connection,
                campaign["id"],
                json.dumps(receipt, separators=(",", ":"), sort_keys=True),
                receipt_digest,
                reason=reason,
                created_at=now,
                created_by_principal_id=live["id"],
            )
        except LookupError as error:
            raise Conflict("The settled campaign has no receipt to revise.") from error
        if new_status == "succeeded":
            # As ``CampaignRunner._finish`` does for every terminal transition.
            self.record_runner_event(
                connection,
                dict(current),
                COMPLETED_EVENT,
                {
                    "status": new_status,
                    "receipt_digest": receipt_digest,
                    "receipt_revision": revision,
                    "corrected_by": "re-measure",
                },
            )
        return new_status, revision

    def _pause_for_remeasure(
        self, connection: sqlite3.Connection, campaign: dict[str, Any], now: str
    ) -> None:
        reason = "re-measure: later stages must not start until the owner resumes"
        existing = connection.execute(
            "SELECT paused FROM campaign_steering WHERE campaign_id=?", (campaign["id"],)
        ).fetchone()
        if existing is None:
            connection.execute(
                """INSERT INTO campaign_steering (
                    campaign_id, org_id, project_id, paused, paused_by_role,
                    paused_reason, paused_at, pause_count, updated_at
                ) VALUES (?, ?, ?, 1, 'human', ?, ?, 1, ?)""",
                (campaign["id"], campaign["org_id"], campaign["project_id"], reason, now, now),
            )
        elif not existing["paused"]:
            connection.execute(
                """UPDATE campaign_steering
                SET paused=1, paused_by_role='human', paused_reason=?,
                    paused_at=?, pause_count=pause_count+1, updated_at=?
                WHERE campaign_id=?""",
                (reason, now, now, campaign["id"]),
            )
