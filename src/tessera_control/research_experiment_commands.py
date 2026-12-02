"""Governed lifecycle of plan and gate experiments (ADR 0194).

Anyone who may propose (a human of the instance, or an agent with ``experiments:propose``) can
create an experiment or propose a new version. Nothing is locked until the instance owner
locks or rejects it, under exactly the checks of a direct research-module decision
(ADR 0192): the owner's ``human_session``, or the root owner credential labelled
``desktop-owner``. Agents can propose and read; no agent path locks or approves.

Versions are append-only: after a lock, a change is a new version with a mandatory reason,
an actor and an audit event, and each locked version counts as an attempt.

Delegated locking (an owner-signed ``experiment_rule``) is not part of this slice.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

from .approval_trust import (
    AUTOMATION_KEY,
    decision_class,
    require_decision_actor,
)
from .external_agents import ExternalAgentStore
from .research_experiments import (
    EXPERIMENT_KINDS,
    current_locked,
    experiment_state,
    experiment_versions,
    judge_experiment,
    validate_experiment_content,
)
from .research_module_commands import _audit, _owner_rooted, owner_decision_label
from .research_module_state import enabled_rows, impact_counts, module_campaign_impact
from .research_modules import reconcile_enabled_modules
from .store import (
    LOCAL_ORG_ID,
    Conflict,
    Forbidden,
    NotFound,
    StoreError,
    _connect,
    canonical_digest,
    utc_now,
)

READ_SCOPE = "experiments:read"
PROPOSE_SCOPE = "experiments:propose"
STATUSES = frozenset({"proposed", "locked", "rejected"})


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
            raise Forbidden("Only the instance owner locks or rejects an experiment.")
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
        """The instance owner (root owner credential or an owner-rooted human_session)."""
        return (
            live["role"] == "human"
            and live.get("kind") in {"local_owner", "human_session"}
            and live["org_id"] == LOCAL_ORG_ID
            and _owner_rooted(connection, live.get("credential_id"))
        )

    def _may_read(self, connection, live, experiment, *, owner: bool | None = None) -> bool:
        """D-6 (review 2, M-14): an experiment carrying a module extension (for Trading, the
        private plan) is readable by the instance owner and the principal that created it."""
        if not _has_extension(connection, experiment["id"]):
            return True
        if owner is None:
            owner = self._is_owner(connection, live)
        return owner or experiment["created_by"] == live["id"]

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
            # Each lock is an attempt (P2 counts attempts across experiments; see ADR 0194).
            "attempts": sum(1 for row in versions if row["status"] == "locked"),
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

        def command(connection, live):
            self._require_owner(connection, live)
            version = self._version_row(connection, version_id)
            return 200, self._decide(connection, live, version, status, body)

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

    # -- helpers -----------------------------------------------------------------------------

    @staticmethod
    def _content(body) -> tuple[dict[str, Any], str]:
        content = body.get("content")
        if not isinstance(content, dict):
            raise StoreError("content must be an object")
        try:
            return validate_experiment_content(content)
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

    def _decide(self, connection, live, version, status, body):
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
                _, digest = validate_experiment_content(json.loads(version["content_json"]))
            except ValueError as error:
                raise Conflict(
                    f"experiment_content_invalid: Experiment content no longer validates: {error}"
                ) from None
            if digest != version["content_digest"]:
                raise Conflict(
                    "experiment_content_digest_changed: Experiment content no longer matches its "
                    "digest."
                )
            stopping = [
                ref
                for ref in module_refs(connection, version["experiment_id"])
                if ref["enabled"] and ref["content_digest"] != version["content_digest"]
            ]
            stops = sum(ref["impact"]["stops_campaigns"] for ref in stopping)
            stops += sum(ref["impact"]["stops_standing_approvals"] for ref in stopping)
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
        approval_class = decision_class(live)
        connection.execute(
            """UPDATE experiment_definition_versions SET status=?, decided_at=?, decided_by=?,
            rationale=?, approval_class=?, delegation_id=? WHERE id=?""",
            (status, now, live["id"], body.get("rationale"), approval_class, None, version["id"]),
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
                "approval_class": approval_class,
            },
            now,
        )
        return _version(self._version_row(connection, version["id"]))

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


__all__ = ["ResearchExperimentStore"]
