"""Governed lifecycle of experiments (ADR 0194).

Anyone who may propose (a human of the instance, or an agent with ``experiments:propose``) can
create an experiment or propose a new version. Nothing is locked until it is decided:

* a direct lock or reject is the instance owner's, under exactly the checks of a direct
  research-module decision (ADR 0192): the owner's ``human_session``, or the root owner
  credential labelled ``desktop-owner``;
* a delegated lock or reject needs the ``experiments:decide_delegated`` scope and an active,
  owner-signed delegation whose ``experiment_rule`` covers the experiment kind
  (and amendments, for a
  change to a locked experiment), with ``max_approvals`` left (shared with campaign and module
  approvals) and never for a version the caller proposed. Every delegated outcome is a row
  in the append-only ``experiment_definition_delegated_decisions`` ledger; a refusal rolls back and
  its escalation is written afterwards in its own transaction.

A two-step lock is for agents: ``lock_preview`` (read-only) lists what a lock
would write to the attempt ledger and which running campaigns and standing approvals it
would stop, under a ``preview_digest``; ``lock_commit`` (``experiments:propose``) locks only
when that digest still matches (else ``preview_stale``). A lock that stops campaigns needs
``experiments:decide_delegated`` and a delegation (D-3 rules, which escalate it to the
owner); one that amends a plan admitted campaigns rely on, or locks the caller's own
version, or that the involvement level set for the caller's project leaves to the owner,
escalates (``lock_escalated``). The owner may commit with impact (the preview is the
acknowledgement).

Versions are append-only: after a lock, a change is a new version with a mandatory reason,
an actor and an audit event, and each locked version counts as an attempt.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from typing import Any

from .approval_delegations import load_callers_delegation
from .approval_trust import (
    AUTOMATION_KEY,
    decision_class,
    require_decision_actor,
)
from .delegated_decisions import DelegationRefused, _acting
from .delegation_rules import (
    _creator_reasons,
    _delegation_reasons,
    approval_count,
    evaluate_experiment_rule,
    involvement_reasons,
    parse_terms,
)
from .external_agents import ExternalAgentStore
from .objective_scores import ObjectiveScoreRefused
from .research_experiments import (
    EXPERIMENT_KINDS,
    EXPERIMENT_MISSING,
    ExperimentBindingRefused,
    check_experiment_binding,
    current_locked,
    experiment_state,
    experiment_versions,
    judge_experiment,
    validate_experiment_content,
)
from .research_module_commands import (
    _audit,
    _owner_rooted,
    owner_decision_label,
    owner_reader,
)
from .research_module_state import enabled_rows, impact_counts, module_campaign_impact
from .research_modules import reconcile_enabled_modules
from .store import (
    LOCAL_ORG_ID,
    Conflict,
    Forbidden,
    NotFound,
    StoreError,
    _connect,
    _parse_utc,
    canonical_digest,
    utc_now,
)

READ_SCOPE = "experiments:read"
PROPOSE_SCOPE = "experiments:propose"
DECIDE_SCOPE = "experiments:decide_delegated"
STATUSES = frozenset({"proposed", "locked", "rejected"})
PREVIEW_STALE = "preview_stale"
LOCK_ESCALATED = "lock_escalated"


class ExperimentDelegationRefused(DelegationRefused):
    """The delegation does not cover this experiment decision; nothing was decided, the owner is
    asked (an ``escalated`` ledger row is written after the rollback)."""

    def __init__(self, reasons, delegation, version, live, *, evaluation=None) -> None:
        super().__init__("experiment", reasons, delegation["id"], "", live)
        self.delegation = dict(delegation)
        self.version = dict(version)
        self.evaluation = evaluation or {}


class LockEscalated(Conflict):
    """A propose-level lock commit the owner has to take: nothing was locked; an audit event
    asks the owner (written after the rollback)."""

    code = LOCK_ESCALATED

    def __init__(self, reasons: list[str], version, live) -> None:
        self.reasons = sorted(set(reasons))
        self.version, self.live = dict(version), live
        super().__init__(
            f"{LOCK_ESCALATED}: "
            + ", ".join(self.reasons)
            + "; the owner has been asked (nothing was locked)"
        )


def _planned_ledger_writes(connection, version) -> list[dict[str, Any]]:
    """The attempt-ledger entries a lock of ``version`` would append (none without a ledger)."""
    try:
        from .attempt_ledger import planned_lock_entries  # type: ignore[attr-defined]
    except ImportError:
        return []
    return planned_lock_entries(connection, version)


def _unreadable_windows(connection, version, content: dict[str, Any]) -> str | None:
    """Why the sealed windows of ``content`` could not be read once locked, or cover days
    already released after scoring; None when neither (ADR 0345 section 1). A locked version is
    permanent and an unreadable window refuses every cut and export on the instance, so the
    lock refuses such a version instead. ``connection`` is the lock's own transaction."""
    from .plan_seals import PlanSealRefused, candidate_sealed_windows

    try:
        candidate_sealed_windows(version["experiment_id"], content, connection)
    except PlanSealRefused as refusal:
        return str(refusal)  # the lock's refusal text names the code
    return None


def _version(row: Any) -> dict[str, Any]:
    value = dict(row)
    value["content"] = json.loads(value.pop("content_json"))
    return value


_REF = re.compile(r"^(rexp_[0-9a-f]{32})@([0-9a-f]{64})$")


def _refs_in(value: Any) -> list[tuple[str, str]]:
    if isinstance(value, str):
        match = _REF.match(value)
        return [(match.group(1), match.group(2))] if match else []
    if isinstance(value, dict):
        return [ref for item in value.values() for ref in _refs_in(item)]
    if isinstance(value, list):
        return [ref for item in value for ref in _refs_in(item)]
    return []


def module_refs(connection, experiment_id: str) -> list[dict[str, Any]]:
    """Modules whose instance config names this experiment, and what superseding the named
    version would stop (a module on a superseded plan deactivates; review 2, H-8)."""
    found = []
    for row in enabled_rows(connection):
        for ref_id, digest in _refs_in(row["config"]):
            if ref_id != experiment_id:
                continue
            found.append(
                {
                    "module_id": row["module_id"],
                    "enabled": row["enabled"],
                    "content_digest": digest,
                    "impact": impact_counts(
                        module_campaign_impact(connection, row["module_id"], "disable")
                    ),
                }
            )
    return found


def _bound_by_campaign(connection, experiment_id: str) -> bool:
    """Whether any campaign spec binds this experiment (admitted rows only exist once
    submitted; a refused submit leaves no row)."""
    if (
        connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='campaigns'"
        ).fetchone()
        is None
    ):
        return False
    return (
        connection.execute(
            """SELECT 1 FROM campaigns, json_each(campaigns.spec_json, '$.experiments') AS b
            WHERE json_extract(b.value, '$.experiment_id')=? LIMIT 1""",
            (experiment_id,),
        ).fetchone()
        is not None
    )


def campaign_runs(connection, experiment_id: str) -> int:
    """Campaigns whose spec binds this experiment: every run is an attempt (maintainer, D-4)."""
    if (
        connection.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='campaigns'"
        ).fetchone()
        is None
    ):
        return 0
    row = connection.execute(
        """SELECT COUNT(DISTINCT campaigns.id)
        FROM campaigns, json_each(campaigns.spec_json, '$.experiments') AS b
        WHERE json_extract(b.value, '$.experiment_id')=?""",
        (experiment_id,),
    ).fetchone()
    return int(row[0])


def _lock_impact(connection, version) -> tuple[list[dict[str, Any]], int]:
    """Enabled modules whose plan this lock supersedes, and the campaigns and standing approvals
    that would stop (review 2, H-8)."""
    stopping = [
        ref
        for ref in module_refs(connection, version["experiment_id"])
        if ref["enabled"] and ref["content_digest"] != version["content_digest"]
    ]
    stops = sum(ref["impact"]["stops_campaigns"] for ref in stopping)
    stops += sum(ref["impact"]["stops_standing_approvals"] for ref in stopping)
    return stopping, stops


def _has_extension(connection, experiment_id: str) -> bool:
    return any(
        json.loads(row["content_json"]).get("extensions")
        for row in experiment_versions(connection, experiment_id)
    )


class ResearchExperimentStore(ExternalAgentStore):
    # -- who may do what ---------------------------------------------------------------------

    @staticmethod
    def _instance_org(live) -> None:
        if live["org_id"] != LOCAL_ORG_ID:
            raise Forbidden("Experiments belong to the instance organization.")

    def _require_reader(self, connection, live) -> None:
        if live.get("kind") == "worker":
            raise Forbidden("Workers cannot read experiments.")
        self._instance_org(live)
        if live["role"] == "agent":
            self._scope(connection, live, READ_SCOPE)
        elif live["role"] != "human":
            raise Forbidden("A human or an experiments:read agent is required.")

    def _require_proposer(self, connection, live) -> None:
        if live.get("kind") == "worker":
            raise Forbidden("Workers cannot propose experiments.")
        self._instance_org(live)
        if live["role"] == "agent":
            self._scope(connection, live, PROPOSE_SCOPE)
        elif live["role"] != "human":
            raise Forbidden("A human or an experiments:propose agent is required.")

    def _require_owner(self, connection, live) -> None:
        if live.get("kind") == "worker" or live["role"] != "human":
            raise Forbidden(
                "Only the instance owner locks or rejects an experiment directly; "
                "an enrolled agent "
                "uses a delegated decision covered by an experiment_rule."
            )
        self._instance_org(live)
        require_decision_actor(live, forbidden=Forbidden)
        if live.get("kind") == "local_owner":
            if live.get("parent_id") is not None or not owner_decision_label(
                live.get(AUTOMATION_KEY)
            ):
                raise Forbidden(
                    "An experiment decision by the root owner credential must come "
                    "from the desktop "
                    "(desktop-owner), the owner CLI (tessera-cli:*) or a human_session."
                )
        elif live.get("kind") != "human_session":
            raise Forbidden("A human_session of the instance owner is required.")
        if not _owner_rooted(connection, live["credential_id"]):
            raise Forbidden("Only the instance owner locks or rejects an experiment.")

    def _is_owner(self, connection, live) -> bool:
        """The instance owner (root owner credential or an owner-rooted human_session), for
        reads; never a smoke approver (``owner_reader``)."""
        return owner_reader(connection, live)

    def _may_read(self, connection, live, experiment, *, owner: bool | None = None) -> bool:
        """D-6 (review 2, M-14): an experiment carrying a module extension (for Trading, the
        private plan) is readable by the instance owner and the principal that created it."""
        if not _has_extension(connection, experiment["id"]):
            return True
        if owner is None:
            owner = self._is_owner(connection, live)
        return owner or experiment["created_by"] == live["id"]

    def _require_delegated_decider(self, connection, live) -> None:
        if live.get("kind") == "worker":
            raise Forbidden("Workers cannot make delegated decisions.")
        self._instance_org(live)
        if live["role"] == "human" and not self._has_external_scope(connection, live):
            raise Forbidden(
                "A person locks or rejects an experiment directly; the delegated path is for an "
                "enrolled experiments:decide_delegated caller."
            )
        self._scope(connection, live, DECIDE_SCOPE)

    # -- reads -------------------------------------------------------------------------------

    def list_experiments(self, principal, *, kind: str | None = None) -> dict[str, Any]:
        if kind is not None and kind not in EXPERIMENT_KINDS:
            raise StoreError("kind must be plan or gate")
        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            rows = connection.execute(
                "SELECT * FROM experiment_definitions WHERE org_id=? ORDER BY created_at, id",
                (LOCAL_ORG_ID,),
            ).fetchall()
            owner = self._is_owner(connection, live)
            experiments = [
                self._summary(connection, dict(row))
                for row in rows
                if (kind is None or row["kind"] == kind)
                and self._may_read(connection, live, dict(row), owner=owner)
            ]
        finally:
            connection.close()
        return {"experiments": experiments}

    def get_experiment(self, principal, experiment_id: str) -> dict[str, Any]:
        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            experiment = self._experiment(connection, experiment_id)
            if not self._may_read(connection, live, experiment):
                raise NotFound("Experiment was not found.")  # no existence oracle
            summary = self._summary(connection, experiment)
            summary["module_refs"] = module_refs(connection, experiment_id)
            summary["versions"] = [
                _version(row) for row in experiment_versions(connection, experiment_id)
            ]
            decisions = []
            for row in connection.execute(
                """SELECT id, delegation_id, version_id, outcome, reason, evaluation_json,
                          actor_principal_id, created_at
                   FROM experiment_definition_delegated_decisions
                   WHERE experiment_id=? ORDER BY rowid""",
                (experiment_id,),
            ):
                item = dict(row)
                item["evaluation"] = json.loads(item.pop("evaluation_json"))
                decisions.append(item)
            summary["delegated_decisions"] = decisions
            return summary
        finally:
            connection.close()

    @staticmethod
    def _summary(connection, experiment: dict[str, Any]) -> dict[str, Any]:
        versions = experiment_versions(connection, experiment["id"])
        current = current_locked(versions)
        pending = [row for row in versions if row["status"] == "proposed"]
        latest = versions[-1] if versions else None
        return {
            **experiment,
            "type": experiment["kind"],
            "state": experiment_state(versions),
            "current_version": None if current is None else current["version"],
            "current_content_digest": None if current is None else current["content_digest"],
            "pending_version": None if not pending else _version(pending[-1]),
            "latest_title": None if latest is None else json.loads(latest["content_json"])["title"],
            # Each lock is an attempt, and so is every campaign bound to the experiment (maintainer,
            # D-4); the attempt ledger counts across experiments (ADR 0194).
            "locks": (locks := sum(1 for row in versions if row["status"] == "locked")),
            "campaign_runs": (runs := campaign_runs(connection, experiment["id"])),
            "attempts": locks + runs,
        }

    # -- writes ------------------------------------------------------------------------------

    def create(self, principal, key, payload: dict[str, Any]):
        """A new experiment with a first proposed version (a draft until locked)."""
        body = dict(payload)

        def command(connection, live):
            self._require_proposer(connection, live)
            content, digest = self._content(body)
            now = utc_now()
            experiment = {
                "id": "rexp_" + uuid.uuid4().hex,
                "kind": content["kind"],
                "title": content["title"],
                "org_id": LOCAL_ORG_ID,
                "created_at": now,
                "created_by": live["id"],
            }
            connection.execute(
                """INSERT INTO experiment_definitions (
                    id, kind, title, org_id, created_at, created_by
                )
                VALUES (:id,:kind,:title,:org_id,:created_at,:created_by)""",
                experiment,
            )
            version = self._insert_version(
                connection, live, experiment, 1, content, digest, None, None, now
            )
            return 201, {**experiment, "version": version}

        return self._mutate(principal, key, "POST", "/experiments", canonical_digest(body), command)

    def propose_version(self, principal, key, experiment_id: str, payload: dict[str, Any]):
        """A new version. After a lock this is an amendment and needs a reason."""
        body = dict(payload)

        def command(connection, live):
            self._require_proposer(connection, live)
            experiment = self._experiment(connection, experiment_id)
            versions = experiment_versions(connection, experiment_id)
            if any(row["status"] == "proposed" for row in versions):
                raise Conflict(
                    "experiment_version_pending: The experiment already has a pending version; "
                    "decide it first."
                )
            content, digest = self._content(body)
            if content["kind"] != experiment["kind"]:
                raise StoreError("An experiment's kind cannot change; create a new experiment.")
            current = current_locked(versions)
            reason = body.get("reason")
            if reason is not None and (not isinstance(reason, str) or not reason.strip()):
                raise StoreError("reason must be non-empty text")
            if current is not None:
                if reason is None or len(reason.strip()) < 10:
                    raise StoreError(
                        "Changing a locked experiment needs a reason (at least 10 characters)."
                    )
                if digest == current["content_digest"]:
                    raise Conflict(
                        "experiment_content_unchanged: The proposed content equals the current "
                        "locked version."
                    )
            expected = body.get("expected_current_version")
            have = None if current is None else current["version"]
            if expected is not None and expected != have:
                raise Conflict(
                    "experiment_current_changed: The experiment's current locked version "
                    "has changed."
                )
            version = self._insert_version(
                connection,
                live,
                experiment,
                versions[-1]["version"] + 1,
                content,
                digest,
                have,
                None if reason is None else reason.strip(),
                utc_now(),
            )
            return 201, version

        return self._mutate(
            principal,
            key,
            "POST",
            f"/experiments/{experiment_id}/versions",
            canonical_digest(body),
            command,
        )

    def lock(self, principal, key, version_id: str, payload: dict[str, Any]):
        return self._direct(principal, key, version_id, payload, "locked", "lock")

    def reject(self, principal, key, version_id: str, payload: dict[str, Any]):
        return self._direct(principal, key, version_id, payload, "rejected", "reject")

    def _direct(self, principal, key, version_id, payload, status, verb):
        body = dict(payload)
        if body.get("delegation_id"):
            raise StoreError("a delegated decision uses /delegated-decision")

        def command(connection, live):
            self._require_owner(connection, live)
            version = self._version_row(connection, version_id)
            return 200, self._decide(connection, live, version, status, body, delegation=None)

        code, content = self._mutate(
            principal,
            key,
            "POST",
            f"/experiments/versions/{version_id}/{verb}",
            canonical_digest(body),
            command,
        )
        if status == "locked" and isinstance(content, dict):
            # H-4: a lock can supersede the plan a module's config names; re-check every
            # enabled module after commit so a superseded plan deactivates it (fail closed).
            connection = self._connect()
            try:
                content = {**content, "modules": reconcile_enabled_modules(connection)}
            finally:
                connection.close()
        return code, content

    def withdraw(self, principal, key, version_id: str, payload: dict[str, Any]):
        """Review 2, M-4: the proposer (or the owner) closes a pending version unlocked.

        Recorded as ``status=rejected`` with ``approval_class=withdrawn`` (no schema change).
        """
        body = dict(payload)

        def command(connection, live):
            version = self._version_row(connection, version_id)
            if version["created_by"] != live["id"]:
                self._require_owner(connection, live)
            else:
                self._require_proposer(connection, live)
            if version["status"] != "proposed":
                raise Conflict(
                    "experiment_version_not_pending: Experiment version is no longer pending."
                )
            if body.get("expected_content_digest") != version["content_digest"]:
                raise Conflict(
                    "experiment_digest_stale: Experiment version digest is no longer current."
                )
            now = utc_now()
            connection.execute(
                """UPDATE experiment_definition_versions SET status='rejected', decided_at=?,
                decided_by=?, rationale=?, approval_class='withdrawn' WHERE id=?""",
                (now, live["id"], body.get("reason"), version["id"]),
            )
            _audit(
                connection,
                "research_experiment.withdrawn",
                "denied",
                live["id"],
                {
                    "experiment_id": version["experiment_id"],
                    "version_id": version["id"],
                    "version": version["version"],
                },
                now,
            )
            return 200, _version(self._version_row(connection, version["id"]))

        return self._mutate(
            principal,
            key,
            "POST",
            f"/experiments/versions/{version_id}/withdraw",
            canonical_digest(body),
            command,
        )

    def get_version(self, principal, version_id: str) -> dict[str, Any]:
        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            version = self._version_row(connection, version_id)
            experiment = self._experiment(connection, version["experiment_id"])
            if not self._may_read(connection, live, experiment):
                raise NotFound("Experiment version was not found.")
            return _version(version)
        finally:
            connection.close()

    def judge(self, principal, experiment_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Evaluate a locked version's machine-readable bars against observed metrics (H-5).

        Read-only: nothing is stored. The answer names the experiment version and content digest
        it was judged against, so a caller can record that next to its result. Only a locked
        version can be judged (a draft is not a bar); the default is the current one.
        """
        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            experiment = self._experiment(connection, experiment_id)
            if not self._may_read(connection, live, experiment):
                raise NotFound("Experiment was not found.")
            versions = experiment_versions(connection, experiment_id)
            current = current_locked(versions)
            wanted = payload.get("version")
            row = (
                current
                if wanted is None
                else next((item for item in versions if item["version"] == wanted), None)
            )
            if row is None and wanted is not None:
                raise NotFound("Experiment version was not found.")
            if row is None or row["status"] != "locked":
                raise Conflict(
                    "experiment_not_locked: Only a locked experiment version can be judged."
                )
            content = json.loads(row["content_json"])
            verdict = judge_experiment(content, dict(payload.get("metrics") or {}))
            return {
                "experiment_id": experiment_id,
                "type": experiment["kind"],
                "version": row["version"],
                "version_id": row["id"],
                "content_digest": row["content_digest"],
                "current": current is not None and row["id"] == current["id"],
                **verdict,
            }
        finally:
            connection.close()

    def check_bindings(self, principal, payload: dict[str, Any]) -> dict[str, Any]:
        """Dry-run of campaign-spec ``experiments`` bindings (read-only; review 2, M-5).

        Each binding gets what admission would say (``ok`` or the refusal ``code``) and whether a
        delegated approval would escalate because it binds a superseded version with ``allow``
        (M-1). An experiment the caller may not read reports ``experiment_missing``.
        """
        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            owner = self._is_owner(connection, live)
            results = []
            for binding in payload.get("experiments") or ():
                experiment_id = binding["experiment_id"]
                row = connection.execute(
                    "SELECT * FROM experiment_definitions WHERE id=?", (experiment_id,)
                ).fetchone()
                item: dict[str, Any] = {"experiment_id": experiment_id, "role": binding["role"]}
                if row is None or not self._may_read(connection, live, dict(row), owner=owner):
                    results.append({**item, "ok": False, "code": EXPERIMENT_MISSING})
                    continue
                allow = binding.get("on_superseded") == "allow"
                try:
                    version = check_experiment_binding(
                        connection,
                        experiment_id,
                        binding["content_digest"],
                        kind=binding["role"],
                        allow_superseded=allow,
                    )
                except ExperimentBindingRefused as error:
                    results.append({**item, "ok": False, "code": error.code, "detail": str(error)})
                    continue
                current = current_locked(experiment_versions(connection, experiment_id))
                superseded = current is not None and current["id"] != version["id"]
                results.append(
                    {
                        **item,
                        "ok": True,
                        "version": version["version"],
                        "current_version": None if current is None else current["version"],
                        "superseded": superseded,
                        "delegated_approval_escalates": superseded and allow,
                    }
                )
            return {"results": results, "ok": all(item["ok"] for item in results)}
        finally:
            connection.close()

    def delegated_decide(self, principal, key, version_id: str, payload: dict[str, Any]):
        """Lock or reject under an owner-signed delegation's experiment_rule."""
        body = dict(payload)
        decision = body.get("decision")
        if decision not in {"locked", "rejected"}:
            raise StoreError("decision must be locked or rejected")

        def command(connection, live):
            self._require_delegated_decider(connection, live)
            version = self._version_row(connection, version_id)
            delegation = load_callers_delegation(
                connection, live, body.get("delegation_id") or "", LOCAL_ORG_ID
            )
            evaluation = self._evaluate_delegation(connection, live, delegation, version, decision)
            if evaluation["reasons"]:
                raise ExperimentDelegationRefused(
                    evaluation["reasons"], delegation, version, live, evaluation=evaluation
                )
            return 200, self._decide(
                connection,
                _acting(live, delegation),
                version,
                decision,
                body,
                delegation=delegation,
                evaluation=evaluation,
            )

        try:
            return self._mutate(
                principal,
                key,
                "POST",
                f"/experiments/versions/{version_id}/delegated-decision",
                canonical_digest(body),
                command,
            )
        except ExperimentDelegationRefused as refusal:
            self._record_escalation(refusal)
            raise

    # -- two-step lock --------------------------------------------------------------

    def lock_preview(self, principal, version_id: str) -> dict[str, Any]:
        """Read-only: what locking this version would do, under a ``preview_digest``."""
        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            version = self._readable_version(connection, live, version_id)
            preview = self._lock_preview(connection, version)
            owner = self._is_owner(connection, live)
            return {
                **self._visible(preview, live, owner),
                "self_approval": not owner and self._self_proposed(version, live),
            }
        finally:
            connection.close()

    def lock_commit(self, principal, key, version_id: str, payload: dict[str, Any]):
        """Lock under the preview the caller read (``preview_digest``); see the module doc."""
        body = dict(payload)

        def command(connection, live):
            self._require_proposer(connection, live)
            version = self._readable_version(connection, live, version_id)
            preview = self._lock_preview(connection, version)
            if body.get("preview_digest") != preview["preview_digest"]:
                raise Conflict(
                    f"{PREVIEW_STALE}: the version, its impact or the ledger changed since that "
                    f"preview; preview again (now {preview['preview_digest']})"
                )
            decided = {**body, "accept_impact": True}
            if self._owner_decides(connection, live):
                return 200, self._decide(
                    connection, live, version, "locked", decided, delegation=None
                )
            if preview["requires"] == "decide_delegated":
                self._require_delegated_decider(connection, live)
                if not body.get("delegation_id"):
                    raise StoreError(
                        "delegation_id is required: this lock stops campaigns or standing "
                        "approvals (requires experiments:decide_delegated)"
                    )
                delegation = load_callers_delegation(
                    connection, live, body["delegation_id"], LOCAL_ORG_ID
                )
                evaluation = self._evaluate_delegation(
                    connection, live, delegation, version, "locked"
                )
                if evaluation["reasons"]:
                    raise ExperimentDelegationRefused(
                        evaluation["reasons"], delegation, version, live, evaluation=evaluation
                    )
                return 200, self._decide(
                    connection,
                    _acting(live, delegation),
                    version,
                    "locked",
                    decided,
                    delegation=delegation,
                    evaluation=evaluation,
                )
            reasons = list(preview["escalations"])
            if self._self_proposed(version, live):
                reasons.append("self_approval")
            if live.get("project_id") is not None:
                # No delegation is named here, but an agent still decides without the owner.
                reasons += involvement_reasons(
                    connection,
                    None,
                    _parse_utc(utc_now()),
                    project=(live["org_id"], live["project_id"]),
                    principals=(version["created_by"], live["id"]),
                    amendment=version["amends_version"] is not None,
                )
            if reasons:
                raise LockEscalated(reasons, version, live)
            return 200, self._decide(connection, live, version, "locked", body, delegation=None)

        try:
            code, content = self._mutate(
                principal,
                key,
                "POST",
                f"/experiments/versions/{version_id}/lock-commit",
                canonical_digest(body),
                command,
            )
        except ExperimentDelegationRefused as refusal:
            self._record_escalation(refusal)
            raise
        except LockEscalated as refusal:
            self._record_lock_escalation(refusal)
            raise
        if isinstance(content, dict):
            connection = self._connect()
            try:
                content = {**content, "modules": reconcile_enabled_modules(connection)}
            finally:
                connection.close()
        return code, content

    def _readable_version(self, connection, live, version_id: str) -> dict[str, Any]:
        version = self._version_row(connection, version_id)
        experiment = self._experiment(connection, version["experiment_id"])
        if not self._may_read(connection, live, experiment):
            raise NotFound("Experiment version was not found.")  # no existence oracle
        return version

    def _owner_decides(self, connection, live) -> bool:
        try:
            self._require_owner(connection, live)
        except Forbidden:
            return False
        return True

    @staticmethod
    def _self_proposed(version, live) -> bool:
        return version["created_by"] == live["id"] or (
            version["created_credential_id"] is not None
            and version["created_credential_id"] == live.get("credential_id")
        )

    @staticmethod
    def _lock_preview(connection, version) -> dict[str, Any]:
        """Everything a lock decision depends on; ``preview_digest`` is its canonical digest."""
        versions = experiment_versions(connection, version["experiment_id"])
        current = current_locked(versions)
        current_version = None if current is None else current["version"]
        blockers: list[str] = []
        if version["status"] != "proposed":
            blockers.append("experiment_version_not_pending")
        elif current_version != version["amends_version"]:
            blockers.append("experiment_current_changed")
        else:
            try:
                content, digest = validate_experiment_content(json.loads(version["content_json"]))
            except ObjectiveScoreRefused as error:
                blockers.append(error.code)
            except ValueError:
                blockers.append("experiment_content_invalid")
            else:
                if digest != version["content_digest"]:
                    blockers.append("experiment_content_digest_changed")
                elif _unreadable_windows(connection, version, content) is not None:
                    blockers.append("experiment_content_invalid")
        stopping, stops = _lock_impact(connection, version)
        modules, campaigns, standing = [], [], []
        for ref in stopping:
            impact = module_campaign_impact(connection, ref["module_id"], "disable")
            modules.append(
                {
                    "module_id": ref["module_id"],
                    "content_digest": ref["content_digest"],
                    **impact_counts(impact),
                }
            )
            campaigns += [
                {"module_id": ref["module_id"], **item}
                for item in impact["campaigns"]
                if item["stops"]
            ]
            standing += [
                {"module_id": ref["module_id"], **item}
                for item in impact["standing_approvals"]
                if item["stops"]
            ]
        escalations = []
        if version["amends_version"] is not None and _bound_by_campaign(
            connection, version["experiment_id"]
        ):
            # Review 2, M-10: admitted campaigns rely on the plan this lock would supersede.
            escalations.append("experiment_in_use")
        basis = {
            "version_id": version["id"],
            "experiment_id": version["experiment_id"],
            "version": version["version"],
            "status": version["status"],
            "content_digest": version["content_digest"],
            "proposal_digest": version["proposal_digest"],
            "amends_version": version["amends_version"],
            "current_version": current_version,
            "blockers": blockers,
            "stops": {
                "modules": modules,
                "campaigns": campaigns,
                "standing_approvals": standing,
                "stops_campaigns": len(campaigns),
                "stops_standing_approvals": len(standing),
            },
            "ledger_writes": _planned_ledger_writes(connection, version),
            "escalations": escalations,
            "requires": "decide_delegated" if stops else "propose",
        }
        return {**basis, "preview_digest": canonical_digest(basis)}

    @staticmethod
    def _visible(preview: dict[str, Any], live, owner: bool) -> dict[str, Any]:
        """Agents see stopped campaigns and standing approvals of their own project only (the
        counts stay whole); the digest is over everything."""
        if owner or live["role"] == "human":
            return preview
        project = live.get("project_id")
        stops = dict(preview["stops"])
        stops["campaigns"] = [c for c in stops["campaigns"] if c["project_id"] == project]
        stops["standing_approvals"] = [
            a for a in stops["standing_approvals"] if a["project_id"] == project
        ]
        return {**preview, "stops": stops}

    def _record_lock_escalation(self, refusal: LockEscalated) -> None:
        connection = _connect(self.database_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            _audit(
                connection,
                "research_experiment.lock_escalated",
                "denied",
                refusal.live["id"],
                {
                    "experiment_id": refusal.version["experiment_id"],
                    "version_id": refusal.version["id"],
                    "reasons": refusal.reasons,
                },
                utc_now(),
            )
            connection.execute("COMMIT")
        except sqlite3.Error:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
        finally:
            connection.close()

    # -- helpers -----------------------------------------------------------------------------

    @staticmethod
    def _content(body) -> tuple[dict[str, Any], str]:
        content = body.get("content")
        if not isinstance(content, dict):
            raise StoreError("content must be an object")
        try:
            return validate_experiment_content(content)
        except ObjectiveScoreRefused as error:
            raise StoreError(str(error)) from None  # its own code leads the message
        except ValueError as error:
            raise StoreError(f"Experiment content is invalid: {error}") from None

    def _insert_version(
        self, connection, live, experiment, number, content, digest, amends, reason, now
    ) -> dict[str, Any]:
        version = {
            "id": "rexver_" + uuid.uuid4().hex,
            "experiment_id": experiment["id"],
            "version": number,
            "status": "proposed",
            "content_json": json.dumps(content, sort_keys=True, separators=(",", ":")),
            "content_digest": digest,
            "proposal_digest": canonical_digest(
                {
                    "experiment_id": experiment["id"],
                    "version": number,
                    "content_digest": digest,
                    "amends_version": amends,
                    "reason": reason,
                }
            ),
            "amends_version": amends,
            "reason": reason,
            "created_at": now,
            "created_by": live["id"],
            "created_credential_id": live.get("credential_id"),
            "created_org_id": live["org_id"],
        }
        connection.execute(
            """INSERT INTO experiment_definition_versions
            (id, experiment_id, version, status, content_json, content_digest, proposal_digest,
             amends_version, reason, created_at, created_by, created_credential_id,
             created_org_id)
            VALUES (:id,:experiment_id,:version,:status,:content_json,:content_digest,
             :proposal_digest,:amends_version,:reason,:created_at,:created_by,
             :created_credential_id,:created_org_id)""",
            version,
        )
        _audit(
            connection,
            "research_experiment.proposed",
            "allowed",
            live["id"],
            {
                "experiment_id": experiment["id"],
                "version_id": version["id"],
                "version": number,
                "kind": experiment["kind"],
                "content_digest": digest,
                "amends_version": amends,
                "reason": reason,
            },
            now,
        )
        return _version(
            {
                **version,
                "decided_at": None,
                "decided_by": None,
                "rationale": None,
                "approval_class": None,
                "delegation_id": None,
            }
        )

    def _decide(self, connection, live, version, status, body, *, delegation, evaluation=None):
        if version["status"] != "proposed":
            raise Conflict(
                "experiment_version_not_pending: Experiment version is no longer pending."
            )
        if body.get("expected_content_digest") != version["content_digest"]:
            raise Conflict(
                "experiment_digest_stale: Experiment version digest is no longer current."
            )
        versions = experiment_versions(connection, version["experiment_id"])
        current = current_locked(versions)
        if (None if current is None else current["version"]) != version["amends_version"]:
            raise Conflict(
                "experiment_current_changed: The experiment's locked version changed after this "
                "version was proposed."
            )
        if status == "locked":
            try:
                content, digest = validate_experiment_content(json.loads(version["content_json"]))
            except ObjectiveScoreRefused as error:
                raise Conflict(str(error)) from None
            except ValueError as error:
                raise Conflict(
                    f"experiment_content_invalid: Experiment content no longer validates: {error}"
                ) from None
            if digest != version["content_digest"]:
                raise Conflict(
                    "experiment_content_digest_changed: Experiment content no longer matches its "
                    "digest."
                )
            unreadable = _unreadable_windows(connection, version, content)
            if unreadable is not None:
                raise Conflict(
                    "experiment_content_invalid: Experiment content declares sealed windows "
                    f"that could not be read once locked (ADR 0345): {unreadable}"
                )
            stopping, stops = _lock_impact(connection, version)
            if stops and not body.get("accept_impact"):
                # Review 2, H-8: locking supersedes the plan an enabled module runs on, which
                # deactivates it and fails its pinned campaigns. The owner sees that first.
                raise Conflict(
                    "experiment_lock_stops_campaigns: locking supersedes the plan "
                    + ", ".join(sorted({ref["module_id"] for ref in stopping}))
                    + f" runs on and stops {stops} pinned campaign(s) or standing "
                    "approval(s); read module_refs and lock again with accept_impact."
                )
        now = utc_now()
        delegation_id = None if delegation is None else delegation["id"]
        approval_class = decision_class(live)
        connection.execute(
            """UPDATE experiment_definition_versions SET status=?, decided_at=?, decided_by=?,
            rationale=?, approval_class=?, delegation_id=? WHERE id=?""",
            (
                status,
                now,
                live["id"],
                body.get("rationale"),
                approval_class,
                delegation_id,
                version["id"],
            ),
        )
        decision_id = None
        if delegation is not None:
            decision_id = self._ledger(
                connection,
                delegation,
                version,
                "approved" if status == "locked" else "rejected",
                None,
                evaluation or {},
                live,
                now,
            )
        _audit(
            connection,
            f"research_experiment.{status}",
            "allowed" if status == "locked" else "denied",
            live["id"],
            {
                "experiment_id": version["experiment_id"],
                "version_id": version["id"],
                "version": version["version"],
                "content_digest": version["content_digest"],
                "amends_version": version["amends_version"],
                "delegation_id": delegation_id,
                "delegated_decision_id": decision_id,
                "approval_class": approval_class,
            },
            now,
        )
        if status == "locked":
            # ADR 0341: no-op unless this experiment is enrolled in an attempt program. The
            # lock is already authorized here (owner, delegation or a two-step lock commit), so
            # an agent's lock is recorded too; the entry never counts toward N.
            from .attempt_ledger import record_enrolled_experiment_lock

            record_enrolled_experiment_lock(
                connection, version, actor=live, now=now, authorized_lock=True
            )
        return _version(self._version_row(connection, version["id"]))

    def _evaluate_delegation(self, connection, live, delegation, version, decision):
        now = _parse_utc(utc_now())
        experiment = self._experiment(connection, version["experiment_id"])
        reasons = list(_delegation_reasons(delegation, now))
        terms = parse_terms(delegation)
        if terms is None:
            reasons.append("delegation_terms_invalid")
        reasons += _creator_reasons(connection, delegation, None)
        if delegation["org_id"] != LOCAL_ORG_ID:
            reasons.append("wrong_org")
        if not _owner_rooted(connection, delegation["created_credential_id"]):
            reasons.append("creator_not_instance_owner")
        amendment = version["amends_version"] is not None
        content = json.loads(version["content_json"])
        reasons += evaluate_experiment_rule(
            terms,
            experiment["kind"],
            amendment,
            experiment_id=experiment["id"],
            namespaces=tuple(sorted(content.get("extensions") or {})),
        )
        if amendment and _bound_by_campaign(connection, experiment["id"]):
            # Review 2, M-10: amending a plan an admitted campaign is bound to is the owner's.
            reasons.append("experiment_in_use")
        if version["created_by"] == live["id"] or (
            version["created_credential_id"] is not None
            and version["created_credential_id"] == live["credential_id"]
        ):
            reasons.append("self_approval")
        if decision == "locked" and _lock_impact(connection, version)[1]:
            # D-3: a delegate may not stop running campaigns; the owner decides with the impact.
            reasons.append("stops_pinned_campaigns")
        used = approval_count(connection, delegation["id"])
        if (
            decision == "locked"
            and terms is not None
            and terms.max_approvals is not None
            and used >= terms.max_approvals
        ):
            reasons.append("max_approvals_reached")
        reasons += involvement_reasons(
            connection,
            delegation,
            now,
            principals=(version["created_by"], live["id"]),
            amendment=amendment,
        )
        return {
            "reasons": sorted(set(reasons)),
            "approvals_used": used,
            "max_approvals": None if terms is None else terms.max_approvals,
            "kind": experiment["kind"],
            "amendment": amendment,
        }

    def _record_escalation(self, refusal: ExperimentDelegationRefused) -> None:
        connection = _connect(self.database_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            reason = ",".join(refusal.reasons)[:300]
            last = connection.execute(
                """SELECT outcome, reason FROM experiment_definition_delegated_decisions
                   WHERE delegation_id=? AND version_id=? ORDER BY rowid DESC LIMIT 1""",
                (refusal.delegation["id"], refusal.version["id"]),
            ).fetchone()
            if last is not None and last["outcome"] == "escalated" and last["reason"] == reason:
                connection.execute("ROLLBACK")
                return
            now = utc_now()
            decision_id = self._ledger(
                connection,
                refusal.delegation,
                refusal.version,
                "escalated",
                reason,
                {"reasons": refusal.reasons, **refusal.evaluation},
                refusal.live,
                now,
            )
            _audit(
                connection,
                "research_experiment.delegation_escalated",
                "denied",
                refusal.live["id"],
                {
                    "experiment_id": refusal.version["experiment_id"],
                    "version_id": refusal.version["id"],
                    "delegation_id": refusal.delegation["id"],
                    "delegated_decision_id": decision_id,
                    "reasons": refusal.reasons,
                },
                now,
            )
            connection.execute("COMMIT")
        except sqlite3.Error:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
        finally:
            connection.close()

    @staticmethod
    def _ledger(connection, delegation, version, outcome, reason, evaluation, live, now) -> str:
        decision_id = "rexdec_" + uuid.uuid4().hex
        connection.execute(
            """INSERT INTO experiment_definition_delegated_decisions
            (id, delegation_id, org_id, project_id, experiment_id, version_id, outcome, reason,
             evaluation_json, proposal_digest, actor_principal_id, actor_kind, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                decision_id,
                delegation["id"],
                delegation["org_id"],
                delegation["project_id"],
                version["experiment_id"],
                version["id"],
                outcome,
                reason,
                json.dumps(evaluation, sort_keys=True, separators=(",", ":")),
                version["proposal_digest"],
                live["id"],
                live.get("kind") or live["role"],
                now,
            ),
        )
        return decision_id

    @staticmethod
    def _has_external_scope(connection, actor) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM external_agent_scopes WHERE credential_id=?",
                (actor["credential_id"],),
            ).fetchone()
            is not None
        )

    def _connect(self):
        return _connect(self.database_path)

    @staticmethod
    def _experiment(connection, experiment_id: str) -> dict[str, Any]:
        row = connection.execute(
            "SELECT * FROM experiment_definitions WHERE id=? AND org_id=?",
            (experiment_id, LOCAL_ORG_ID),
        ).fetchone()
        if row is None:
            raise NotFound("Experiment was not found.")
        return dict(row)

    @staticmethod
    def _version_row(connection, version_id: str) -> dict[str, Any]:
        row = connection.execute(
            "SELECT * FROM experiment_definition_versions WHERE id=?", (version_id,)
        ).fetchone()
        if row is None:
            raise NotFound("Experiment version was not found.")
        return dict(row)


__all__ = ["DECIDE_SCOPE", "ExperimentDelegationRefused", "ResearchExperimentStore"]
