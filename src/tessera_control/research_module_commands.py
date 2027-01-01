"""Governed enable, disable, and configure of research modules (ADR 0192).

A change is a proposal; nothing changes until it is decided.

* A direct decision (approve or reject) is the instance root owner's: a ``human_session``
  issued under the instance's root ``local_owner`` credential, or that root credential
  itself labelled ``desktop-owner``. Other automation labels, enrolled people, and other
  organizations are refused.
* A delegated decision mirrors the campaign delegated-approval path (ADR 0122): an enrolled
  caller with the dedicated ``modules:decide_delegated`` scope, under an active delegation
  of the instance organization whose creator is still the live instance owner with an
  unchanged credential, whose ``module_rule`` covers the action and module, whose
  ``max_approvals`` (shared with campaign approvals) is not used up, and never for a proposal
  the caller made itself. Every delegated outcome is a row in the append-only
  ``research_module_delegated_decisions`` ledger. A refusal rolls the command back, so its
  escalation row and audit event are written in their own transaction afterwards.

The registry changes only after the state row commits (``reconcile_module``).
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any

from . import provider_trust
from .approval_delegations import load_callers_delegation
from .approval_trust import (
    AUTOMATION_KEY,
    DESKTOP_OWNER_LABEL,
    decision_class,
    require_decision_actor,
)
from .delegated_decisions import DelegationRefused, _acting
from .delegation_rules import (
    _creator_reasons,
    _delegation_reasons,
    approval_count,
    evaluate_module_rule,
    involvement_reasons,
    parse_terms,
)
from .evaluation_models import METRIC_CATEGORY_DISPLAY_NAMES, registered_metric_categories
from .external_agents import ExternalAgentStore
from .module_config_visibility import config_is_owner_only
from .research_checks import verifiable_checks
from .research_module_state import (
    enabled_rows,
    get_state,
    impact_counts,
    module_campaign_impact,
    validate_module_config,
)
from .research_modules import (
    activation_problem,
    discover_all,
    installed_module,
    instance_config_refusal,
    reconcile_module,
)
from .smoke_credentials import descends_from_approver
from .store import (
    LOCAL_ORG_ID,
    Conflict,
    Forbidden,
    NotFound,
    Store,
    StoreError,
    _connect,
    _parse_utc,
    canonical_digest,
    utc_now,
)

READ_SCOPE = "modules:read"
PROPOSE_SCOPE = "modules:propose"
DECIDE_SCOPE = "modules:decide_delegated"
ACTIONS = frozenset({"enable", "disable", "configure"})
# How a proposal closed without a decision (``approval_class`` of a ``rejected`` row).
WITHDRAWN = "withdrawn"
SUPERSEDED = "superseded"


class ModuleDelegationRefused(DelegationRefused):
    """The delegation does not cover this module decision; nothing was decided, the owner is
    asked (an ``escalated`` ledger row is written after the rollback)."""

    def __init__(
        self,
        reasons: list[str],
        delegation: Any,
        proposal: dict[str, Any],
        live: dict,
        *,
        evaluation: dict[str, Any] | None = None,
    ) -> None:
        super().__init__("module", reasons, delegation["id"], "", live)
        self.delegation = dict(delegation)
        self.proposal = dict(proposal)
        self.evaluation = evaluation or {}


def _config_refused_message(problem: str, detail: str | None) -> str:
    """``module_config_refused: <problem>``, plus the module's one-line reason if any."""
    message = f"module_config_refused: {problem}"
    return message if detail is None else f"{message}: {detail}"


def _row(row: Any) -> dict[str, Any]:
    value = dict(row)
    if "enabled" in value:
        value["enabled"] = bool(value["enabled"])
    if "config_json" in value:
        value["config"] = json.loads(value.pop("config_json"))
    return value


def _stored_config_error(connection, live, module_id: str, error: ValueError) -> str:
    """Why a config the caller did not send no longer validates. The validator quotes the values
    it refuses, so an owner-only config's message is for the owner."""
    if config_is_owner_only(module_id) and not owner_reader(connection, live):
        return "the stored config does not match the installed schema"
    return str(error)


OWNER_CLI_LABEL_PREFIX = "tessera-cli:"


def owner_decision_label(label: str | None) -> bool:
    """The root owner credential decides a module or experiment change only as the desktop
    (``desktop-owner``) or the owner CLI (``tessera-cli:*``, review 2 H-6 / D-7). Either label
    is self-asserted by the owner-token holder and recorded as owner automation."""
    return label == DESKTOP_OWNER_LABEL or (
        isinstance(label, str) and label.startswith(OWNER_CLI_LABEL_PREFIX)
    )


def owner_reader(connection: sqlite3.Connection, live: dict[str, Any]) -> bool:
    """The read-side owner predicate: the instance owner (the root owner credential, or an
    owner-rooted ``human_session``) for reads that show owner-only fields, such as experiment
    ids. A smoke approver, or a credential issued below one, is owner-rooted but is not an owner
    principal (ADR 0202), so it is never the owner here. Decisions use the per-store checks
    (automation label, delegation) instead. A failed lookup is raised."""
    return (
        live["role"] == "human"
        and live.get("kind") in {"local_owner", "human_session"}
        and live["org_id"] == LOCAL_ORG_ID
        and _owner_rooted(connection, live.get("credential_id"))
        and not descends_from_approver(connection, live.get("credential_id"))
    )


def _owner_rooted(connection: sqlite3.Connection, credential_id: str | None) -> bool:
    """Whether a credential is the instance root owner credential, or was issued (directly or
    through issued sessions) by it. The root is a live ``local_owner`` with no parent, of a
    live human principal in the instance organization."""
    seen: set[str] = set()
    while credential_id and credential_id not in seen:
        seen.add(credential_id)
        row = connection.execute(
            """SELECT c.kind, c.parent_id, c.revoked_at, p.role, p.org_id,
                      p.revoked_at AS principal_revoked
               FROM credentials c JOIN principals p ON p.id = c.principal_id
               WHERE c.id=?""",
            (credential_id,),
        ).fetchone()
        if row is None or row["revoked_at"] is not None:
            return False
        if row["parent_id"] is None:
            return (
                row["kind"] == "local_owner"
                and row["role"] == "human"
                and row["org_id"] == LOCAL_ORG_ID
                and row["principal_revoked"] is None
            )
        credential_id = row["parent_id"]
    return False


class ResearchModuleStore(ExternalAgentStore):
    # -- who may do what ---------------------------------------------------------------------

    @staticmethod
    def _instance_org(live) -> None:
        if live["org_id"] != LOCAL_ORG_ID:
            raise Forbidden("Research modules are settings of the instance organization.")

    def _require_reader(self, connection, live) -> None:
        if live.get("kind") == "worker":
            raise Forbidden("Workers cannot read research modules.")
        self._instance_org(live)
        if live["role"] == "agent":
            self._scope(connection, live, READ_SCOPE)
        elif live["role"] != "human":
            raise Forbidden("A human or a modules:read agent is required.")

    def _require_proposer(self, connection, live) -> None:
        if live.get("kind") == "worker":
            raise Forbidden("Workers cannot propose research-module changes.")
        self._instance_org(live)
        if live["role"] == "agent":
            self._scope(connection, live, PROPOSE_SCOPE)
        elif live["role"] != "human":
            raise Forbidden("A human or a modules:propose agent is required.")

    def _require_owner(self, connection, live) -> None:
        """A direct decision is the instance root owner's (see module docstring)."""
        if live.get("kind") == "worker" or live["role"] != "human":
            raise Forbidden(
                "Only the instance owner decides a module change directly; an enrolled agent "
                "uses a delegated decision covered by a module_rule."
            )
        self._instance_org(live)
        require_decision_actor(live, forbidden=Forbidden)
        if live.get("kind") == "local_owner":
            if live.get("parent_id") is not None or not owner_decision_label(
                live.get(AUTOMATION_KEY)
            ):
                raise Forbidden(
                    "A module decision by the root owner credential must come from the desktop "
                    "(desktop-owner), the owner CLI (tessera-cli:*) or a human_session."
                )
        elif live.get("kind") != "human_session":
            raise Forbidden("A human_session of the instance owner is required.")
        if not _owner_rooted(connection, live["credential_id"]):
            raise Forbidden("Only the instance owner decides a module change.")

    def _require_delegated_decider(self, connection, live) -> None:
        if live.get("kind") == "worker":
            raise Forbidden("Workers cannot make delegated decisions.")
        self._instance_org(live)
        if live["role"] == "human" and not self._has_external_scope(connection, live):
            raise Forbidden(
                "A person decides a module change directly (approve or reject); the delegated "
                "path is for an enrolled modules:decide_delegated caller."
            )
        self._scope(connection, live, DECIDE_SCOPE)

    # -- reads -------------------------------------------------------------------------------

    def authorize_read(self, principal) -> None:
        """Public gate for plugin routes that show module state or proposals: raises
        Forbidden/Unauthorized exactly as this store's own reads do."""
        connection = self._connect()
        try:
            self._require_reader(connection, self._actor(connection, principal))
        finally:
            connection.close()

    def list_modules(self, principal) -> dict[str, Any]:
        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            states = {row["module_id"]: row for row in enabled_rows(connection)}
            proposals = [
                {**_row(row), "impact": self._impact_for(connection, live, dict(row))}
                for row in connection.execute(
                    "SELECT * FROM research_module_proposals WHERE status='proposed' "
                    "ORDER BY created_at, id"
                )
            ]
            modules, broken = self._module_entries(connection, states)
        finally:
            connection.close()
        return {
            "modules": modules,
            "broken_packages": broken,
            "pending_proposals": proposals,
            "category_display_names": {
                **METRIC_CATEGORY_DISPLAY_NAMES,
                **registered_metric_categories(),
            },
        }

    @staticmethod
    def _module_entries(connection, states):
        modules: list[dict[str, Any]] = []
        listed: set[str] = set()
        broken: list[dict[str, Any]] = []
        for item in discover_all():
            manifest = item.get("manifest")
            if manifest is None:
                broken.append({"plugin_name": item["plugin_name"], "broken": item["broken"]})
                continue
            module_id = manifest.module_id
            if module_id in listed:
                continue
            listed.add(module_id)
            state = states.get(module_id)
            enabled = bool(state and state["enabled"])
            active = _is_active(module_id)
            entry: dict[str, Any] = {
                "module_id": module_id,
                "installed": item.get("broken") is None,
                "broken": item.get("broken"),
                "enabled": enabled,
                "active": active,
                "state": state,
                # M-13: why an enabled module is inactive, and whether a configure with no new
                # config would re-pin it to the installed version (the upgrade path).
                "activation_problem": (
                    activation_problem(item, state, connection) if enabled and not active else None
                ),
                "repin_available": bool(state and state["module_digest"] != item["digest"]),
            }
            entry.update(
                {
                    "module_version": manifest.module_version,
                    "module_digest": item["digest"],
                    "domain": manifest.domain,
                    "config_schema": manifest.config_schema,
                    "required_checks": list(manifest.required_checks or ()),
                    "required_check_status": {
                        check: ("verifiable" if check in verifiable_checks() else "unverifiable")
                        for check in manifest.required_checks or ()
                    },
                    "metric_categories": [
                        {"name": v.name, "display_name": v.display_name, "unit": v.unit}
                        for v in manifest.metric_vocabulary or ()
                    ],
                }
            )
            modules.append(entry)
        for module_id, state in states.items():
            if module_id not in listed:  # an orphan: state for a module no longer installed
                modules.append(
                    {
                        "module_id": module_id,
                        "installed": False,
                        "broken": "not_installed",
                        "enabled": bool(state["enabled"]),
                        "active": False,
                        "state": state,
                        "activation_problem": "not_installed" if state["enabled"] else None,
                        "repin_available": False,
                    }
                )
        return modules, broken

    def module_status(self, principal, module_id: str) -> dict[str, Any]:
        listed = self.list_modules(principal)
        for item in listed["modules"]:
            if item["module_id"] == module_id:
                item["pending_proposals"] = [
                    row for row in listed["pending_proposals"] if row["module_id"] == module_id
                ]
                return item
        raise NotFound("Research module is not installed.")

    def list_proposals(self, principal, *, status: str | None = None) -> dict[str, Any]:
        if status is not None and status not in {"proposed", "approved", "rejected"}:
            raise StoreError("status must be proposed, approved, or rejected")
        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            if status is None:
                rows = connection.execute(
                    "SELECT * FROM research_module_proposals ORDER BY created_at, id"
                )
            else:
                rows = connection.execute(
                    "SELECT * FROM research_module_proposals WHERE status=? "
                    "ORDER BY created_at, id",
                    (status,),
                )
            return {"proposals": [_row(row) for row in rows]}
        finally:
            connection.close()

    def get_proposal(self, principal, proposal_id: str) -> dict[str, Any]:
        connection = self._connect()
        try:
            live = self._actor(connection, principal)
            self._require_reader(connection, live)
            raw = self._proposal(connection, proposal_id)
            proposal = _row(raw)
            if raw["status"] == "proposed":
                proposal["impact"] = self._impact_for(connection, live, raw)
            proposal["delegated_decisions"] = [
                {**dict(row), "evaluation": json.loads(row["evaluation_json"])}
                for row in connection.execute(
                    """SELECT id, delegation_id, outcome, reason, evaluation_json,
                              actor_principal_id, created_at
                       FROM research_module_delegated_decisions WHERE proposal_id=?
                       ORDER BY rowid""",
                    (proposal_id,),
                )
            ]
            for row in proposal["delegated_decisions"]:
                row.pop("evaluation_json", None)
            return proposal
        finally:
            connection.close()

    # -- writes ------------------------------------------------------------------------------

    def propose(self, principal, key, action: str, module_id: str, payload: dict[str, Any]):
        if action not in ACTIONS:
            raise StoreError("action must be enable, disable, or configure")
        body = dict(payload)
        path = f"/modules/{module_id}/{action}"

        def command(connection, live):
            self._require_proposer(connection, live)
            return 201, self._insert_proposal(connection, live, action, module_id, body)

        return self._mutate(principal, key, "POST", path, canonical_digest(body), command)

    def approve(self, principal, key, proposal_id: str, payload: dict[str, Any]):
        return self._direct(principal, key, proposal_id, payload, "approved", "approve")

    def reject(self, principal, key, proposal_id: str, payload: dict[str, Any]):
        return self._direct(principal, key, proposal_id, payload, "rejected", "reject")

    def _direct(self, principal, key, proposal_id, payload, status, verb):
        body = dict(payload)
        if body.get("delegation_id"):
            raise StoreError("a delegated decision uses /delegated-decision")

        def command(connection, live):
            self._require_owner(connection, live)
            proposal = self._proposal(connection, proposal_id)
            return 200, self._decide(connection, live, proposal, status, body, delegation=None)

        result = self._mutate(
            principal,
            key,
            "POST",
            f"/modules/proposals/{proposal_id}/{verb}",
            canonical_digest(body),
            command,
        )
        return self._after_commit(result, status)

    def withdraw(self, principal, key, proposal_id: str, payload: dict[str, Any]):
        """Review 2, M-4: the proposer (or the owner) closes a pending proposal unapproved.

        Recorded as ``status=rejected`` with ``approval_class=withdrawn`` (no schema change).
        """
        body = dict(payload)

        def command(connection, live):
            proposal = self._proposal(connection, proposal_id)
            mine = proposal["created_by"] == live["id"]
            if not mine:
                self._require_owner(connection, live)
            else:
                self._require_proposer(connection, live)
            if proposal["status"] != "proposed":
                raise Conflict("proposal_not_pending: Module proposal is no longer pending.")
            if body.get("expected_proposal_digest") != proposal["proposal_digest"]:
                raise Conflict(
                    "proposal_digest_stale: Module proposal digest is no longer current."
                )
            now = utc_now()
            self._close(connection, proposal["id"], now, live["id"], WITHDRAWN, body.get("reason"))
            _audit(
                connection,
                "research_module.withdrawn",
                "denied",
                live["id"],
                {"proposal_id": proposal["id"], "module_id": proposal["module_id"]},
                now,
            )
            return 200, _row(self._proposal(connection, proposal["id"]))

        return self._mutate(
            principal,
            key,
            "POST",
            f"/modules/proposals/{proposal_id}/withdraw",
            canonical_digest(body),
            command,
        )

    @staticmethod
    def _close(connection, proposal_id, now, actor_id, closed_as, rationale) -> None:
        connection.execute(
            """UPDATE research_module_proposals SET status='rejected', decided_at=?,
            decided_by=?, rationale=?, approval_class=? WHERE id=? AND status='proposed'""",
            (now, actor_id, rationale, closed_as, proposal_id),
        )

    def delegated_decide(self, principal, key, proposal_id: str, payload: dict[str, Any]):
        """Approve or reject under an owner-signed delegation's module_rule."""
        body = dict(payload)
        decision = body.get("decision")
        if decision not in {"approved", "rejected"}:
            raise StoreError("decision must be approved or rejected")

        def command(connection, live):
            self._require_delegated_decider(connection, live)
            proposal = self._proposal(connection, proposal_id)
            delegation = load_callers_delegation(
                connection, live, body.get("delegation_id") or "", LOCAL_ORG_ID
            )
            evaluation = self._evaluate_delegation(connection, live, delegation, proposal, decision)
            if evaluation["reasons"]:
                raise ModuleDelegationRefused(
                    evaluation["reasons"], delegation, proposal, live, evaluation=evaluation
                )
            acting = _acting(live, delegation)
            return 200, self._decide(
                connection,
                acting,
                proposal,
                decision,
                body,
                delegation=delegation,
                evaluation=evaluation,
            )

        try:
            result = self._mutate(
                principal,
                key,
                "POST",
                f"/modules/proposals/{proposal_id}/delegated-decision",
                canonical_digest(body),
                command,
            )
        except ModuleDelegationRefused as refusal:
            self._record_escalation(refusal)
            raise
        return self._after_commit(result, decision)

    # -- helpers -----------------------------------------------------------------------------

    def _evaluate_delegation(self, connection, live, delegation, proposal, decision):
        now = _parse_utc(utc_now())
        reasons = list(_delegation_reasons(delegation, now))
        terms = parse_terms(delegation)
        if terms is None:
            reasons.append("delegation_terms_invalid")
        reasons += _creator_reasons(connection, delegation, None)
        if delegation["org_id"] != LOCAL_ORG_ID:
            reasons.append("wrong_org")
        if not _owner_rooted(connection, delegation["created_credential_id"]):
            reasons.append("creator_not_instance_owner")
        reasons += evaluate_module_rule(
            terms, proposal["action"], proposal["module_id"], proposal["config_digest"]
        )
        if proposal["created_by"] == live["id"] or (
            proposal["created_credential_id"] is not None
            and proposal["created_credential_id"] == live["credential_id"]
        ):
            reasons.append("self_approval")
        impact = self._impact(connection, proposal)
        if decision == "approved" and (
            impact["stops_campaigns"] or impact["stops_standing_approvals"]
        ):
            # D-3: a delegate never approves a change that stops pinned campaigns.
            reasons.append("stops_pinned_campaigns")
        used = approval_count(connection, delegation["id"])
        if (
            decision == "approved"
            and terms is not None
            and terms.max_approvals is not None
            and used >= terms.max_approvals
        ):
            reasons.append("max_approvals_reached")
        reasons += involvement_reasons(
            connection,
            delegation,
            now,
            principals=(proposal["created_by"], live["id"]),
        )
        return {
            "reasons": sorted(set(reasons)),
            "approvals_used": used,
            "max_approvals": None if terms is None else terms.max_approvals,
            "action": proposal["action"],
            "module_id": proposal["module_id"],
            "impact": impact_counts(impact),
        }

    @staticmethod
    def _impact(connection, proposal) -> dict[str, Any]:
        return module_campaign_impact(
            connection,
            proposal["module_id"],
            proposal["action"],
            module_digest=proposal["module_digest"],
            config_digest=proposal["config_digest"],
        )

    def _impact_for(self, connection, live, proposal) -> dict[str, Any]:
        """Full impact (campaign ids) for people; counts only for agents."""
        impact = self._impact(connection, proposal)
        return impact if live["role"] == "human" else impact_counts(impact)

    def _after_commit(self, result, status):
        """Apply the committed state to the process registry (never inside the transaction)."""
        code, content = result
        if status == "approved" and isinstance(content, dict) and content.get("module_id"):
            connection = self._connect()
            try:
                active, problem = reconcile_module(connection, content["module_id"])
            finally:
                connection.close()
            content = {**content, "active": active, "activation_problem": problem}
        return code, content

    def _record_escalation(self, refusal: ModuleDelegationRefused) -> None:
        """Write the escalation in its own transaction: the command rolled back."""
        connection = _connect(self.database_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            reason = ",".join(refusal.reasons)[:300]
            last = connection.execute(
                """SELECT outcome, reason FROM research_module_delegated_decisions
                   WHERE delegation_id=? AND proposal_id=? ORDER BY rowid DESC LIMIT 1""",
                (refusal.delegation["id"], refusal.proposal["id"]),
            ).fetchone()
            if last is not None and last["outcome"] == "escalated" and last["reason"] == reason:
                connection.execute("ROLLBACK")  # the owner was already asked for exactly this
                return
            now = utc_now()
            decision_id = self._ledger(
                connection,
                refusal.delegation,
                refusal.proposal,
                "escalated",
                reason,
                {"reasons": refusal.reasons, **refusal.evaluation},
                refusal.live,
                now,
            )
            _audit(
                connection,
                "research_module.delegation_escalated",
                "denied",
                refusal.live["id"],
                {
                    "proposal_id": refusal.proposal["id"],
                    "module_id": refusal.proposal["module_id"],
                    "action": refusal.proposal["action"],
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
    def _ledger(connection, delegation, proposal, outcome, reason, evaluation, live, now) -> str:
        decision_id = "mddec_" + uuid.uuid4().hex
        connection.execute(
            """INSERT INTO research_module_delegated_decisions
            (id, delegation_id, org_id, project_id, proposal_id, module_id, action, outcome,
             reason, evaluation_json, proposal_digest, actor_principal_id, actor_kind,
             created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                decision_id,
                delegation["id"],
                delegation["org_id"],
                delegation["project_id"],
                proposal["id"],
                proposal["module_id"],
                proposal["action"],
                outcome,
                reason,
                json.dumps(evaluation, sort_keys=True, separators=(",", ":")),
                proposal["proposal_digest"],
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

    def _proposal(self, connection, proposal_id: str) -> dict[str, Any]:
        row = connection.execute(
            "SELECT * FROM research_module_proposals WHERE id=?", (proposal_id,)
        ).fetchone()
        if row is None:
            raise NotFound("Module proposal was not found.")
        return dict(row)

    def _insert_proposal(self, connection, live, action, module_id, body) -> dict[str, Any]:
        current = get_state(connection, module_id)
        inst = installed_module(module_id)
        if inst is None and action != "disable":
            raise NotFound("Research module is not installed.")
        have = 0 if current is None else current["revision"]
        expected = body.get("expected_revision")
        if expected is None:
            expected = have  # always pinned: a later change makes this proposal stale
        elif have != expected:
            raise Conflict("module_revision_stale: Module state revision is no longer current.")
        if action == "enable" and current is not None and current["enabled"]:
            raise Conflict(
                "module_already_enabled: Module is already enabled; propose configure to change "
                "its config."
            )
        if action == "configure" and current is None:
            raise Conflict("module_no_state: Module has no state to configure; enable it first.")
        if action == "disable" and (current is None or not current["enabled"]):
            raise Conflict("module_not_enabled: Module is not enabled.")
        config = body.get("config")
        if action == "disable":
            filled, config_digest = current["config"], current["config_digest"]
            module_version, module_digest = current["module_version"], current["module_digest"]
        else:
            if config is None:
                config = {} if current is None else current["config"]
            try:
                filled, config_digest = validate_module_config(inst.get("config_model"), config)
            except ValueError as error:
                if body.get("config") is None:
                    message = _stored_config_error(connection, live, module_id, error)
                    raise StoreError(message) from None
                raise StoreError(str(error)) from None
            if (
                action == "enable"
                and current is not None
                and config_digest != current["config_digest"]
            ):
                raise Conflict(
                    "module_reenable_keeps_config: Re-enabling keeps the stored config; propose "
                    "configure to change it."
                )
            module_version = inst["manifest"].module_version
            module_digest = inst["digest"]
            refusal = instance_config_refusal(inst["target"], filled, connection)
            if refusal is not None:
                # H-4: e.g. Trading needs experiment_ref to name the current locked plan.
                raise Conflict(_config_refused_message(*refusal))
            if (
                action == "configure"
                and module_digest == current["module_digest"]
                and config_digest == current["config_digest"]
            ):
                raise Conflict(
                    "module_nothing_to_change: the module is already at this version and config."
                )
        now = utc_now()
        proposal = {
            "id": "modprop_" + uuid.uuid4().hex,
            "module_id": module_id,
            "action": action,
            "status": "proposed",
            "config_json": json.dumps(filled, sort_keys=True, separators=(",", ":")),
            "config_digest": config_digest,
            "module_version": module_version,
            "module_digest": module_digest,
            "proposal_digest": "",
            "expected_revision": expected,
            "created_at": now,
            "created_by": live["id"],
            "created_credential_id": live.get("credential_id"),
            "created_org_id": live["org_id"],
            "decided_at": None,
            "decided_by": None,
            "rationale": None,
            "approval_class": None,
            "delegation_id": None,
        }
        proposal["proposal_digest"] = canonical_digest(
            {
                "action": action,
                "module_id": module_id,
                "module_version": module_version,
                "module_digest": module_digest,
                "config": filled,
                "config_digest": config_digest,
                "expected_revision": expected,
            }
        )
        connection.execute(
            """INSERT INTO research_module_proposals
            (id, module_id, action, status, config_json, config_digest, module_version,
             module_digest, proposal_digest, expected_revision, created_at, created_by,
             created_credential_id, created_org_id, decided_at, decided_by, rationale,
             approval_class, delegation_id)
            VALUES (:id,:module_id,:action,:status,:config_json,:config_digest,
             :module_version,:module_digest,:proposal_digest,:expected_revision,
             :created_at,:created_by,:created_credential_id,:created_org_id,:decided_at,
             :decided_by,:rationale,:approval_class,:delegation_id)""",
            proposal,
        )
        _audit(
            connection,
            "research_module.proposed",
            "allowed",
            live["id"],
            {
                "proposal_id": proposal["id"],
                "module_id": module_id,
                "action": action,
                "module_digest": module_digest,
                "config_digest": config_digest,
                "proposal_digest": proposal["proposal_digest"],
                "expected_revision": expected,
            },
            now,
        )
        return _row(proposal)

    def _decide(self, connection, live, proposal, status, body, *, delegation, evaluation=None):
        if proposal["status"] != "proposed":
            raise Conflict("proposal_not_pending: Module proposal is no longer pending.")
        if body.get("expected_proposal_digest") != proposal["proposal_digest"]:
            raise Conflict("proposal_digest_stale: Module proposal digest is no longer current.")
        now = utc_now()
        impact = self._impact(connection, proposal)
        if status == "approved":
            stopped = impact["stops_campaigns"] + impact["stops_standing_approvals"]
            if stopped and delegation is None and not body.get("accept_impact"):
                # Review 2, H-8: the owner sees what stops before it stops.
                raise Conflict(
                    f"module_stops_campaigns: approving stops {impact['stops_campaigns']} "
                    f"running campaign(s) and {impact['stops_standing_approvals']} standing "
                    "approval(s) pinned to this module; read the proposal's impact and approve "
                    "again with accept_impact."
                )
            self._apply(connection, live, proposal, now)
            # Review 2, M-4: the other pending proposals for this module pinned the old
            # revision and can never apply; close them now instead of leaving them stale.
            for other in connection.execute(
                """SELECT id FROM research_module_proposals
                WHERE module_id=? AND status='proposed' AND id<>?""",
                (proposal["module_id"], proposal["id"]),
            ).fetchall():
                self._close(
                    connection,
                    other["id"],
                    now,
                    "system",
                    SUPERSEDED,
                    f"superseded by {proposal['id']}",
                )
        delegation_id = None if delegation is None else delegation["id"]
        approval_class = decision_class(live)
        connection.execute(
            """UPDATE research_module_proposals SET status=?, decided_at=?, decided_by=?,
            rationale=?, approval_class=?, delegation_id=? WHERE id=?""",
            (
                status,
                now,
                live["id"],
                body.get("rationale"),
                approval_class,
                delegation_id,
                proposal["id"],
            ),
        )
        decision_id = None
        if delegation is not None:
            decision_id = self._ledger(
                connection, delegation, proposal, status, None, evaluation or {}, live, now
            )
        _audit(
            connection,
            f"research_module.{status}",
            "allowed" if status == "approved" else "denied",
            live["id"],
            {
                "proposal_id": proposal["id"],
                "module_id": proposal["module_id"],
                "action": proposal["action"],
                "module_digest": proposal["module_digest"],
                "config_digest": proposal["config_digest"],
                "proposal_digest": proposal["proposal_digest"],
                "delegation_id": delegation_id,
                "delegated_decision_id": decision_id,
                "approval_class": approval_class,
                "impact": impact_counts(impact),
            },
            now,
        )
        return _row(self._proposal(connection, proposal["id"]))

    def _apply(self, connection, live, proposal, now: str) -> None:
        """Write the state row only; the registry follows after commit."""
        action = proposal["action"]
        current = get_state(connection, proposal["module_id"])
        have = 0 if current is None else current["revision"]
        if have != proposal["expected_revision"]:
            raise Conflict("module_revision_stale: Module state revision is no longer current.")
        if action == "enable" and current is not None and current["enabled"]:
            raise Conflict("module_already_enabled: Module is already enabled.")
        if action == "configure" and current is None:
            raise Conflict("module_no_state: Module has no state to configure; enable it first.")
        if action == "disable" and (current is None or not current["enabled"]):
            raise Conflict("module_not_enabled: Module is not enabled.")
        if action != "disable":
            inst = installed_module(proposal["module_id"])
            if inst is None:
                raise Conflict("module_not_installed: Research module is no longer installed.")
            if inst["digest"] != proposal["module_digest"]:
                raise Conflict(
                    "module_digest_changed: Installed module digest no longer matches the proposal."
                )
            try:
                _, digest = validate_module_config(
                    inst.get("config_model"), json.loads(proposal["config_json"])
                )
            except ValueError as error:
                message = _stored_config_error(connection, live, proposal["module_id"], error)
                raise Conflict(
                    f"module_config_invalid: Proposed config no longer validates: {message}"
                ) from None
            if digest != proposal["config_digest"]:
                raise Conflict(
                    "module_config_digest_changed: Proposed config no longer matches the "
                    "installed schema."
                )
            refusal = instance_config_refusal(
                inst["target"], json.loads(proposal["config_json"]), connection
            )
            if refusal is not None:
                raise Conflict(_config_refused_message(*refusal))
        enabled = (
            1 if action == "enable" else (0 if action == "disable" else int(current["enabled"]))
        )
        fields = {
            "module_id": proposal["module_id"],
            "enabled": enabled,
            "module_version": proposal["module_version"],
            "module_digest": proposal["module_digest"],
            "config_json": proposal["config_json"],
            "config_digest": proposal["config_digest"],
            "revision": have + 1,
            "updated_at": now,
            "updated_by": live["id"],
        }
        connection.execute(
            """INSERT INTO research_module_state
            (module_id, enabled, module_version, module_digest, config_json, config_digest,
             revision, updated_at, updated_by)
            VALUES (:module_id,:enabled,:module_version,:module_digest,:config_json,
             :config_digest,:revision,:updated_at,:updated_by)
            ON CONFLICT(module_id) DO UPDATE SET
             enabled=excluded.enabled, module_version=excluded.module_version,
             module_digest=excluded.module_digest, config_json=excluded.config_json,
             config_digest=excluded.config_digest, revision=excluded.revision,
             updated_at=excluded.updated_at, updated_by=excluded.updated_by""",
            fields,
        )


def _is_active(module_id: str) -> bool:
    from .research_modules import module_ids

    return module_id in module_ids()


def _audit(connection, event_type, decision, actor, payload, now) -> None:
    provider_trust.audit_operator_event(connection, event_type, decision, actor, payload, now)


__all__ = ["DECIDE_SCOPE", "ModuleDelegationRefused", "ResearchModuleStore", "Store"]
