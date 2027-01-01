"""Scoped, read-only campaign evidence for enrolled external agents.

Lets an agent that submits campaigns discover the snapshots it may cite, then read stage
outputs (metadata only), attempt diagnostics and campaign budget without a human relaying
them.  Every read needs its own enrolled action, stays inside the credential's project and
organization, selects explicit column allowlists, and grants no approval, spend, release or
staging authority.  Staging stays a human step; artifact bytes stay behind the release path.

Actions: ``snapshot:read`` (project snapshot catalog), ``artifact:read`` (stage output
metadata), ``campaign:logs`` (attempt diagnostics; Tessera keeps no raw stdout/stderr, so
this is recorded status, exit code, failure class and bounded detail), ``budget:read``
(campaign cap, holds and settlements).  Humans (unscoped, tenant-checked) read the same.
"""

import json
from typing import Any

from . import license_labels, salad_settlement_policy
from .agent_stage_status import salad_profile_views
from .campaign_holdout import campaign_claims, project_claims
from .campaign_infra_retry import STARTUP_POOL_CLASSES, infra_attempts, is_infra_class
from .campaign_models import TERMINAL_CAMPAIGN, normalize, parse_spec_json
from .campaign_read_scope import own_clause, reads_every_campaign
from .campaign_report import estimated_spend_cents
from .campaign_rerun import custody_released
from .campaign_store import CampaignStore
from .data_class import snapshot_data_class
from .plan_ref_visibility import visible_claims
from .store import NotFound, StoreError, _connect

SNAPSHOT_SCOPE = "snapshot:read"
ARTIFACT_SCOPE = "artifact:read"
LOGS_SCOPE = "campaign:logs"
BUDGET_SCOPE = "budget:read"

BOUNDARY = (
    "Recorded Tessera records only. Absent records are not evidence of absence and nothing "
    "here is approval, release or evidence of scientific validity."
)
_ROW_CAP = 1000


class AgentCampaignReads(CampaignStore):
    def _reader(self, connection, principal, action):
        actor = self._actor(connection, principal)
        self._require_action(connection, actor, action)
        return actor

    def list_snapshots(self, principal, project_id, offset=0, limit=50) -> dict[str, Any]:
        if not 0 <= offset <= 2**63 - 1 or not 1 <= limit <= 200:
            raise StoreError("Invalid page bounds.")
        connection = _connect(self.database_path)
        try:
            actor = self._reader(connection, principal, SNAPSHOT_SCOPE)
            self._project(connection, actor, project_id)
            rows = connection.execute(
                """SELECT s.id, s.digest, s.created_at,
                json_extract(s.manifest_json, '$.total_bytes') AS total_bytes,
                json_array_length(s.manifest_json, '$.entries') AS file_count
                FROM source_snapshots s JOIN projects p ON p.id = s.project_id
                WHERE s.project_id = ? AND p.org_id = ?
                ORDER BY s.created_at, s.id LIMIT ? OFFSET ?""",
                (project_id, actor["org_id"], limit, offset),
            ).fetchall()
            snapshots = []
            for row in rows:
                item = dict(row)
                item["data_class"] = snapshot_data_class(connection, item["id"])
                snapshots.append(item)
            return {"snapshots": snapshots, "boundary": BOUNDARY}
        finally:
            connection.close()

    def get_snapshot(self, principal, project_id, snapshot_id) -> dict[str, Any]:
        """One snapshot's file list (snapshot:read): what a spec can pin, never the bytes.

        Per file: relative path, size, sha256 and recorded classification. The manifest root
        (a host path), provenance and exclusions are left out. At most ``_ROW_CAP`` files are
        listed and ``truncated`` says when there were more.
        """
        connection = _connect(self.database_path)
        try:
            actor = self._reader(connection, principal, SNAPSHOT_SCOPE)
            self._project(connection, actor, project_id)
            row = connection.execute(
                """SELECT s.id, s.digest, s.created_at, s.manifest_json
                FROM source_snapshots s JOIN projects p ON p.id = s.project_id
                WHERE s.id = ? AND s.project_id = ? AND p.org_id = ?""",
                (snapshot_id, project_id, actor["org_id"]),
            ).fetchone()
            if row is None:
                raise NotFound("Snapshot was not found.")
            manifest = json.loads(row["manifest_json"])
            entries = manifest["entries"]
            return {
                "id": row["id"],
                "digest": row["digest"],
                "created_at": row["created_at"],
                "total_bytes": manifest["total_bytes"],
                "file_count": len(entries),
                "data_class": snapshot_data_class(connection, row["id"]),
                "license_labels": sorted(license_labels.snapshot_labels(connection, row["id"])),
                "files": [
                    {
                        "relative_path": e["relative_path"],
                        "size": e["size"],
                        "sha256": e["sha256"],
                        "classification": e["classification"],
                    }
                    for e in entries[:_ROW_CAP]
                ],
                "truncated": len(entries) > _ROW_CAP,
                "boundary": BOUNDARY + " Metadata only; bytes are never returned here.",
            }
        finally:
            connection.close()

    @staticmethod
    def _custody_released(connection, manifest_id) -> bool:
        """The condition a later campaign's artifact pin needs (campaign_io.resolve_artifact)."""
        return custody_released(connection, manifest_id)

    def campaign_outputs(self, principal, campaign_id) -> dict[str, Any]:
        connection = _connect(self.database_path)
        try:
            actor = self._reader(connection, principal, ARTIFACT_SCOPE)
            self._readable_campaign(connection, actor, campaign_id)
            rows = connection.execute(
                """SELECT stage_key, attempt_id, name, kind, media_type, sha256, size_bytes,
                snapshot_id, manifest_id, data_class, created_at FROM campaign_stage_io
                WHERE campaign_id = ? AND direction = 'output'
                ORDER BY created_at, stage_key, name LIMIT ?""",
                (campaign_id, _ROW_CAP),
            ).fetchall()
            outputs = []
            for row in rows:
                item = dict(row)
                item["custody_released"] = self._custody_released(connection, row["manifest_id"])
                outputs.append(item)
            return {
                "campaign_id": campaign_id,
                "outputs": outputs,
                "truncated": len(rows) == _ROW_CAP,
                "boundary": BOUNDARY + " Metadata only; bytes need a human-released snapshot.",
            }
        finally:
            connection.close()

    def campaign_logs(self, principal, campaign_id) -> dict[str, Any]:
        connection = _connect(self.database_path)
        try:
            actor = self._reader(connection, principal, LOGS_SCOPE)
            campaign = self._readable_campaign(connection, actor, campaign_id)
            stages = connection.execute(
                """SELECT stage_key, status, attempts_used, provider_id, updated_at
                FROM campaign_stages WHERE campaign_id = ? ORDER BY topo_index""",
                (campaign_id,),
            ).fetchall()
            attempts = connection.execute(
                """SELECT stage_key, attempt, status, exit_code, failure_class, failure_detail,
                provider_id, created_at, updated_at FROM campaign_stage_attempts
                WHERE campaign_id = ? ORDER BY stage_key, attempt LIMIT ?""",
                (campaign_id, _ROW_CAP),
            ).fetchall()
            salad = salad_profile_views(connection, campaign)
            shown = []
            for row in stages:
                item = dict(row)
                if row["stage_key"] in salad:
                    item["salad_profiles"] = salad[row["stage_key"]]
                shown.append(item)
            return {
                "campaign_id": campaign_id,
                "status": campaign["status"],
                "stages": shown,
                "attempts": [dict(row) for row in attempts],
                "truncated": len(attempts) == _ROW_CAP,
                "boundary": BOUNDARY + " Raw stdout/stderr is not retained by Tessera.",
            }
        finally:
            connection.close()

    def campaign_stage_status(self, principal, campaign_id) -> dict[str, Any]:
        """Where each stage landed and why it is not progressing (campaign:logs, read-only)."""
        from .agent_stage_status import stage_status

        connection = _connect(self.database_path)
        try:
            actor = self._reader(connection, principal, LOGS_SCOPE)
            campaign = self._readable_campaign(connection, actor, campaign_id)
            view = stage_status(connection, campaign)
            view["boundary"] = (
                BOUNDARY + " Codes, ages and counts only; no log text, host or credential."
            )
            return view
        finally:
            connection.close()

    def campaign_watch_facts(self, principal, campaign_id) -> dict[str, Any]:
        """Per-attempt watchdog facts (``agent_campaign_ops.attempt_facts``): ids, codes,
        timestamps, digests and booleans; unknown stays unknown. An agent principal reads only
        campaigns it submitted (``not_own_campaign``); a person may read any readable one."""
        from .agent_campaign_ops import _own, attempt_facts

        connection = _connect(self.database_path)
        try:
            actor = self._reader(connection, principal, LOGS_SCOPE)
            campaign = self._readable_campaign(connection, actor, campaign_id)
            if actor["role"] != "human":
                _own(campaign, actor)
            view = attempt_facts(connection, campaign, org_id=actor["org_id"])
            view["boundary"] = (
                BOUNDARY + " Ids, codes, times and digests only; no output text, host or "
                "credential. Unknown means no record was readable."
            )
            return view
        finally:
            connection.close()

    def campaign_grants(self, principal, campaign_id) -> dict[str, Any]:
        """Why a slot or release may still be held: each attempt's grant and data release.

        Recorded status only, from explicit column allowlists (campaign:logs). Reconciling a
        grant is human-only evidence work (ADR 0053 resolves a confirmed exit on its own);
        nothing here changes a grant.
        """
        connection = _connect(self.database_path)
        try:
            actor = self._reader(connection, principal, LOGS_SCOPE)
            self._readable_campaign(connection, actor, campaign_id)
            rows = connection.execute(
                """SELECT a.stage_key, a.attempt, a.status AS attempt_status, a.failure_class,
                a.hold_cents, a.settled_cents, a.settlement_basis,
                g.id AS grant_id, g.status AS grant_status, g.max_exposure_cents,
                g.expires_at AS grant_expires_at, g.settlement_cents AS grant_settlement_cents,
                g.revision AS grant_revision,
                r.id AS release_id, r.status AS release_status, r.revision AS release_revision,
                r.expires_at AS release_expires_at
                FROM campaign_stage_attempts a
                LEFT JOIN execution_grants g ON g.id = a.grant_id
                LEFT JOIN snapshot_releases r ON r.id = a.release_id
                WHERE a.campaign_id = ? ORDER BY a.stage_key, a.attempt LIMIT ?""",
                (campaign_id, _ROW_CAP),
            ).fetchall()
            return {
                "campaign_id": campaign_id,
                "grants": [dict(row) for row in rows],
                "truncated": len(rows) == _ROW_CAP,
                "boundary": BOUNDARY + " An unresolved grant keeps holding its worker slot.",
            }
        finally:
            connection.close()

    def standing_status(self, principal, project_id) -> dict[str, Any]:
        """Why a scheduled or follow-on start did or did not happen (campaign:read).

        Standing approvals are created, revoked and shown in full only to a human. An agent
        sees recorded schedule status and the starts and pending triggers, from explicit
        column allowlists, never the template spec or any principal or credential id.
        """
        connection = _connect(self.database_path)
        try:
            actor = self._reader(connection, principal, "campaign:read")
            self._project(connection, actor, project_id)
            approvals = connection.execute(
                """SELECT id, status, "trigger", not_before, not_after, min_interval_seconds,
                max_starts, max_concurrent, per_start_budget_cap_cents, max_total_budget_cents,
                retry_max, retry_on, follow_on_standing_approval_id, spec_digest, created_at
                FROM campaign_standing_approvals WHERE project_id=? AND org_id=?
                ORDER BY created_at, id LIMIT ?""",
                (project_id, actor["org_id"], _ROW_CAP),
            ).fetchall()
            items = []
            for row in approvals:
                item = dict(row)
                # Audit O-05: an agent sees the starts and triggers of campaigns it may read
                # (a standing start is submitted by the approving human, so none for an agent).
                started, start_args = own_clause(actor, "s.campaign_id")
                triggered, trigger_args = own_clause(actor, "t.trigger_campaign_id")
                item["starts"] = [
                    dict(r)
                    for r in connection.execute(
                        f"""SELECT s.start_index, s.campaign_id, s.kind, s.trigger_campaign_id,
                        s.retry_number, s.budget_cap_cents, s.created_at
                        FROM campaign_standing_starts s WHERE s.standing_approval_id=?{started}
                        ORDER BY s.start_index""",
                        (row["id"], *start_args),
                    )
                ]
                item["triggers"] = [
                    dict(r)
                    for r in connection.execute(
                        f"""SELECT t.trigger_campaign_id, t.kind, t.retry_number, t.status,
                        t.start_index, t.reason, t.created_at, t.resolved_at
                        FROM campaign_standing_triggers t
                        WHERE t.target_standing_approval_id=?{triggered} ORDER BY t.created_at""",
                        (row["id"], *trigger_args),
                    )
                ]
                items.append(item)
            return {
                "project_id": project_id,
                "standing_approvals": items,
                "truncated": len(approvals) == _ROW_CAP,
                "boundary": BOUNDARY + " Agents cannot create, edit or revoke standing approvals.",
            }
        finally:
            connection.close()

    def campaign_retries(self, principal, campaign_id) -> dict[str, Any]:
        """Infrastructure-retry state per stage (campaign:read, ADR 0058).

        The policy the approved spec set, the attempts that ended for an infrastructure
        reason, what remains, and where the next attempt would run. Stopping the retries is
        stopping the campaign (``tessera_cancel_campaign``, campaign:cancel): nothing here
        changes state."""
        connection = _connect(self.database_path)
        try:
            actor = self._reader(connection, principal, "campaign:read")
            campaign = self._readable_campaign(connection, actor, campaign_id)
            spec = parse_spec_json(campaign["spec_json"])
            normal = normalize(spec)
            stages = []
            for row in connection.execute(
                """SELECT stage_key, status, attempts_used FROM campaign_stages
                WHERE campaign_id = ? ORDER BY topo_index""",
                (campaign_id,),
            ):
                policy = normal.stage(row["stage_key"])
                attempts = [
                    dict(a)
                    for a in connection.execute(
                        """SELECT attempt, status, failure_class, failure_detail, provider_id,
                        exit_code, hold_cents, settled_cents FROM campaign_stage_attempts
                        WHERE campaign_id = ? AND stage_key = ? ORDER BY attempt""",
                        (campaign_id, row["stage_key"]),
                    )
                ]
                used = infra_attempts(attempts)
                limit = policy.retry.infra_retries
                stages.append(
                    {
                        "stage_key": row["stage_key"],
                        "stage_status": row["status"],
                        "infra_retries_max": limit,
                        "infra_retries_used": used,
                        "infra_retries_remaining": max(limit - used, 0),
                        "infra_exit_codes": list(policy.retry.infra_exit_codes),
                        "reroute_providers": list(policy.retry.reroute_providers),
                        "provider": policy.provider,
                        # Only failures that spent ``infra_retries``; the startup-pool classes
                        # (ADR 0179, ADR 0300) spend the startup pool and are listed apart.
                        "infra_failures": [
                            a
                            for a in attempts
                            if is_infra_class(a["failure_class"])
                            and (a["failure_class"] or "") not in STARTUP_POOL_CLASSES
                        ],
                        "startup_failures": [
                            a
                            for a in attempts
                            if (a["failure_class"] or "") in STARTUP_POOL_CLASSES
                        ],
                        "attempts": len(attempts),
                    }
                )
            return {
                "campaign_id": campaign_id,
                "status": campaign["status"],
                "stages": stages,
                "stop": "tessera_cancel_campaign stops the campaign and so every retry",
                "boundary": BOUNDARY,
            }
        finally:
            connection.close()

    def campaign_holdout(self, principal, campaign_id) -> dict[str, Any]:
        """One-time holdout claims of a campaign and their scored metrics (campaign:read,
        ADR 0068). Per final evaluation stage the approved declaration, and the claim the
        platform recorded (absent until the runner opened it)."""
        connection = _connect(self.database_path)
        try:
            actor = self._reader(connection, principal, "campaign:read")
            campaign = self._readable_campaign(connection, actor, campaign_id)
            listed = campaign_claims(connection, campaign_id, _ROW_CAP)
            claims = {c["stage_key"]: c for c in visible_claims(connection, actor, listed)}
            stages = []
            for stage in normalize(parse_spec_json(campaign["spec_json"])).stages:
                if stage.evaluation is None:
                    continue
                declared = stage.holdout
                stages.append(
                    {
                        "stage_key": stage.key,
                        "final": stage.evaluation.final,
                        "metrics": [metric.name for metric in stage.metrics],
                        "holdout": None if declared is None else declared.model_dump(mode="json"),
                        "claim": claims.get(stage.key),
                    }
                )
            return {
                "campaign_id": campaign_id,
                "status": campaign["status"],
                "evaluation_stages": stages[:_ROW_CAP],
                "truncated": len(listed) == _ROW_CAP or len(stages) > _ROW_CAP,
                "boundary": BOUNDARY
                + " A scored claim records measured numbers, not a scientific verdict.",
            }
        finally:
            connection.close()

    def holdout_claims(self, principal, project_id, partition_digest=None) -> dict[str, Any]:
        """Holdout claims in the project, optionally for one partition (campaign:read).

        A person sees every claim; an agent only those its own campaigns opened (audit O-05),
        so a partition missing here may still be sealed by another campaign, which submit
        refuses. A partition listed here is sealed for that scope: a new claim on it is
        refused."""
        if partition_digest is not None and (
            len(partition_digest) != 64
            or any(ch not in "0123456789abcdef" for ch in partition_digest)
        ):
            raise StoreError("partition_digest must be a lowercase sha256 hex digest.")
        connection = _connect(self.database_path)
        try:
            actor = self._reader(connection, principal, "campaign:read")
            self._project(connection, actor, project_id)
            # Audit O-05: an agent lists only the claims its own campaigns opened.
            claims = project_claims(
                connection,
                actor["org_id"],
                project_id,
                partition_digest,
                _ROW_CAP,
                reader=None if reads_every_campaign(actor) else actor,
            )
            return {
                "project_id": project_id,
                "claims": visible_claims(connection, actor, claims),
                "truncated": len(claims) == _ROW_CAP,
                "boundary": BOUNDARY,
            }
        finally:
            connection.close()

    def project_spend(self, principal, project_id) -> dict[str, Any]:
        """The operator's project limits and what campaigns hold and have settled (budget:read).

        Shows the ceiling a campaign budget or concurrency reduction works within; it changes
        nothing, and raising a limit stays with the operator. Aggregates only: no spec or
        provider detail.
        """
        connection = _connect(self.database_path)
        try:
            actor = self._reader(connection, principal, BUDGET_SCOPE)
            self._project(connection, actor, project_id)
            limits = connection.execute(
                """SELECT currency, monetary_limit_cents, max_concurrency, held_cents,
                settled_cents FROM execution_project_limits WHERE project_id=?""",
                (project_id,),
            ).fetchone()
            # Audit O-05: an agent's per-status totals cover its own campaigns only. The
            # operator's project limit row is one shared ledger; an agent never receives its
            # project-wide held/settled/remaining aggregates (they reveal other agents' spend).
            clause, args = own_clause(actor, "c.id")
            rows = connection.execute(
                f"""SELECT c.status, COUNT(*) AS campaigns, SUM(c.budget_cap_cents) AS cap_cents,
                SUM(c.held_cents) AS held_cents, SUM(c.settled_cents) AS settled_cents
                FROM campaigns c WHERE c.project_id=? AND c.org_id=?{clause}
                GROUP BY c.status ORDER BY c.status""",
                (project_id, actor["org_id"], *args),
            ).fetchall()
            by_status = [dict(row) for row in rows]
            unfinished = [row for row in by_status if row["status"] not in TERMINAL_CAMPAIGN]
            result: dict[str, Any] = {
                "project_id": project_id,
                "limits": None,
                "campaigns_by_status": by_status,
                "unfinished": {
                    key: sum(row[key] for row in unfinished)
                    for key in ("campaigns", "cap_cents", "held_cents", "settled_cents")
                },
                "boundary": BOUNDARY
                + " Limits are the operator's; no tool raises them. Ledger records are not "
                "provider billing.",
            }
            if limits is not None:
                limit = dict(limits)
                shared = limit["held_cents"] + limit["settled_cents"]
                if reads_every_campaign(actor):
                    limit["remaining_cents"] = limit["monetary_limit_cents"] - shared
                else:
                    # The project row aggregates every agent's spend, so an agent gets the
                    # operator's configuration, its own totals (all statuses) and a boolean
                    # for the shared ceiling; the aggregates themselves stay out.
                    own = connection.execute(
                        f"""SELECT COALESCE(SUM(c.held_cents), 0) AS own_held_cents,
                        COALESCE(SUM(c.settled_cents), 0) AS own_settled_cents
                        FROM campaigns c WHERE c.project_id=? AND c.org_id=?{clause}""",
                        (project_id, actor["org_id"], *args),
                    ).fetchone()
                    limit = {
                        "currency": limit["currency"],
                        "monetary_limit_cents": limit["monetary_limit_cents"],
                        "max_concurrency": limit["max_concurrency"],
                        "own_held_cents": own["own_held_cents"],
                        "own_settled_cents": own["own_settled_cents"],
                        "ceiling_has_headroom": shared < limit["monetary_limit_cents"],
                    }
                result["limits"] = limit
            return result
        finally:
            connection.close()

    def campaign_budget(self, principal, campaign_id) -> dict[str, Any]:
        connection = _connect(self.database_path)
        try:
            actor = self._reader(connection, principal, BUDGET_SCOPE)
            campaign = self._readable_campaign(connection, actor, campaign_id)
            spec = json.loads(campaign["spec_json"])
            cap, held, settled = (
                campaign["budget_cap_cents"],
                campaign["held_cents"],
                campaign["settled_cents"],
            )
            result = {
                "campaign_id": campaign_id,
                "budget_cap_cents": cap,
                "held_cents": held,
                "settled_cents": settled,
                "remaining_cents": cap - held - settled,
                "currency": spec.get("currency", "USD"),
                "boundary": BOUNDARY,
            }
            # Policy off (the default): the reply is exactly as before. Otherwise the evidence
            # estimate is shown beside the counted figure; remaining_cents stays counted.
            estimated = estimated_spend_cents(connection, campaign_id, settled)
            if estimated is not None:
                result["estimated_spent_cents"] = estimated
                result["settlement_mode"] = salad_settlement_policy.mode()
            return result
        finally:
            connection.close()
