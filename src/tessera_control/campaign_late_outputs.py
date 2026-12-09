"""The owner's audited re-judge of a campaign's late Salad outputs (``rejudge-late-outputs``).

Outputs stored ``late=1`` because the run's own completion stop fenced its grant before upload
are re-judged by the explicit rule in :mod:`completion_output_lateness`. Control now applies that
rule itself when it accepts a run's success; this command is for rows stored before that, on any
campaign status (a paused running campaign included). It grants nothing, leases nothing, starts
no stage and settles nothing: only ``artifacts.late`` and ``artifact_manifests.late`` change,
one ``artifact.late_rejudged`` event per operation it changes, plus one campaign-level
``campaign.late_outputs_rejudged`` audit event per real call. A second call finds nothing late.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .completion_output_lateness import RULE, assess_operation, rejudge_operation
from .store import Forbidden, StoreError, _connect

AUDIT_EVENT = "campaign.late_outputs_rejudged"
_VERDICTS = {"rejudge": "would_rejudge", "on_time": "on_time", "refused": "refused"}


class RejudgeLateOutputs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    reason: str = Field(min_length=1, max_length=300)
    dry_run: bool = False


def _attempts(connection: sqlite3.Connection, campaign_id: str) -> list[sqlite3.Row]:
    return connection.execute(
        """SELECT a.id AS campaign_attempt_id, a.stage_key, a.attempt,
        sa.operation_id AS operation_id
        FROM campaign_stage_attempts a JOIN campaign_salad_attempts sa ON sa.attempt_id=a.id
        WHERE a.campaign_id=? ORDER BY a.stage_key, a.attempt""",
        (campaign_id,),
    ).fetchall()


def _entry(row: sqlite3.Row, assessed: dict[str, Any] | None) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "campaign_attempt_id": row["campaign_attempt_id"],
        "stage_key": row["stage_key"],
        "attempt": row["attempt"],
        "operation_id": row["operation_id"],
    }
    if assessed is None:
        return {
            **entry,
            "verdict": "no_operation",
            "refusal": None,
            "artifacts": [],
            "manifest_id": None,
            "manifest_late": None,
        }
    late = assessed["verdict"] == "rejudge"
    return {
        **entry,
        "verdict": _VERDICTS[assessed["verdict"]],
        "refusal": assessed.get("refusal"),
        "artifacts": [
            {
                "artifact_id": item["artifact_id"],
                "relative_path": item["relative_path"],
                "late": item["late"],
                "would_be_late": item["late"] and not late,
            }
            for item in assessed["artifacts"]
        ],
        "manifest_id": assessed.get("manifest_id"),
        "manifest_late": assessed.get("manifest_late"),
    }


def _counts(entries: list[dict[str, Any]]) -> dict[str, int]:
    late_rows = sum(1 for entry in entries for item in entry["artifacts"] if item["late"]) + sum(
        1 for entry in entries if entry["manifest_late"]
    )
    would = sum(
        1
        for entry in entries
        if entry["verdict"] == "would_rejudge"
        for item in entry["artifacts"]
        if item["late"]
    ) + sum(1 for e in entries if e["verdict"] == "would_rejudge" and e["manifest_late"])
    return {"late_rows": late_rows, "would_rejudge_rows": would}


class LateOutputRejudge:
    """``CampaignStore`` mixin: list and re-judge a campaign's late Salad outputs."""

    def _late_outputs_actor(self, connection: sqlite3.Connection, live: dict[str, Any]) -> None:
        """The owner's own credential, like ``reconcile-completion-cancels``."""
        message = "The late-output re-judge needs the owner's control credential."
        if live.get("kind") == "worker" or self._external_scope(connection, live):
            raise Forbidden(message)
        if live["role"] != "human":
            raise Forbidden(message)

    def list_late_outputs(self, principal, campaign_id: str) -> dict[str, Any]:
        """Dry run: what the rule would clear for each Salad attempt; changes nothing."""
        connection = _connect(self.database_path)
        try:
            live = self._actor(connection, principal)
            self._late_outputs_actor(connection, live)
            campaign = self._readable_campaign(connection, live, campaign_id)
            entries = [
                _entry(
                    row,
                    None
                    if row["operation_id"] is None
                    else assess_operation(connection, row["operation_id"]),
                )
                for row in _attempts(connection, campaign["id"])
            ]
        finally:
            connection.close()
        return {
            "campaign_id": campaign_id,
            "campaign_status": campaign["status"],
            "rule": RULE,
            "dry_run": True,
            **_counts(entries),
            "attempts": entries,
        }

    def rejudge_late_outputs(
        self, principal, campaign_id: str, key: str, digest: str, payload
    ) -> tuple[int, dict[str, Any]]:
        try:
            body = RejudgeLateOutputs.model_validate(payload)
        except ValidationError as error:
            raise StoreError("Invalid late-output re-judge request.") from error
        if body.dry_run:
            return 200, self.list_late_outputs(principal, campaign_id)

        def command(connection: sqlite3.Connection, live: dict[str, Any]):
            self._late_outputs_actor(connection, live)
            campaign = dict(self._readable_campaign(connection, live, campaign_id))
            entries, audited = [], []
            for row in _attempts(connection, campaign["id"]):
                if row["operation_id"] is None:
                    entries.append(_entry(row, None))
                    continue
                result = rejudge_operation(
                    connection, live, row["operation_id"], cause="operator", reason=body.reason
                )
                rejudged = list(result["rejudged"])
                # The listing's verdict is the one before the call; report the outcome here.
                entry = _entry(row, result)
                if rejudged:
                    entry["verdict"] = "rejudged"
                    for item in entry["artifacts"]:
                        item["late"] = item["late"] and item["artifact_id"] not in rejudged
                    entry["manifest_late"] = (
                        not result.get("manifest_late_cleared", False) and (entry["manifest_late"])
                    )
                entry["rejudged"] = rejudged
                entry["manifest_late_cleared"] = bool(result.get("manifest_late_cleared", False))
                entries.append(entry)
                audited.append(
                    {
                        "operation_id": row["operation_id"],
                        "verdict": entry["verdict"],
                        "refusal": entry["refusal"],
                        "rejudged": rejudged,
                    }
                )
            self._event(
                connection,
                live,
                campaign["project_id"],
                None,
                AUDIT_EVENT,
                campaign["revision"],
                {
                    "campaign_id": campaign["id"],
                    "rule": RULE,
                    "cause": "operator",
                    "reason": body.reason,
                    "attempts": audited,
                },
            )
            return 200, {
                "campaign_id": campaign["id"],
                "campaign_status": campaign["status"],
                "rule": RULE,
                "dry_run": False,
                "rejudged": sum(len(item["rejudged"]) for item in entries),
                "attempts": entries,
            }

        return self._mutate(
            principal,
            key,
            "POST",
            f"/campaigns/{campaign_id}/rejudge-late-outputs",
            digest,
            command,
        )
