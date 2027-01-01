"""Decisions made under an owner-signed delegation (ADR 0122): approve a campaign, record a gate
go or no-go, only when the delegation's written rule is met.

Who may ask: a human, or a non-human credential enrolled with the separate scope
``campaign:decide_delegated`` (it is not part of ``--allow-campaigns``). The caller never supplies a
fact the platform decides: the rules (``delegation_rules``) are evaluated from recorded data inside
the transaction, under the write lock, so a ceiling or a cap cannot be raced. A decision that meets
the rule is recorded on a receipt that cites the delegation; anything else fails closed (a 409
naming stable reason codes), is recorded as an ``escalated`` decision for the owner to see, and
changes nothing. The caller is told the owner was asked only when that record was written. A
project-scoped caller finds only its own project's delegations (any other id is a 404), and an
escalation is never written across projects. A delegated approval is only ever a campaign's first
approval and carries no unlock requirement and no review pre-approval of its own, so it cannot
supply what a person must; a delegation's optional review rule lets the runner record one at the
review stop (ADR 0150).
"""

from __future__ import annotations

import logging
import sqlite3
import time
import uuid
from datetime import timedelta
from typing import Annotated, Any

from pydantic import Field, StringConstraints, ValidationError

from . import program_budget, provider_trust
from .approval_delegations import (
    ApprovalDelegationCommands,
    record_decision,
)
from .approval_trust import (
    CLASS_OWNER_DELEGATED,
    OWNER_DELEGATION_KEY,
    require_decision_actor,
)
from .availability import AvailabilityRefused
from .campaign_models import parse_spec_json, spec_digest
from .campaign_read_scope import own_decision_clause, reads_every_campaign
from .delegation_receipts import delegation_receipt_section  # noqa: F401 - re-exported
from .delegation_rules import evaluate_approval, evaluate_gate, parse_terms
from .delegation_terms import Identifier, Slug, _Strict
from .project_modules import ProjectModuleRefused
from .research_checks import RequiredCheckRefused
from .research_experiments import (
    SUPERSEDED_ALLOW_NEEDS_OWNER,
    ExperimentBindingRefused,
    experiment_decision_rows,
    superseded_allowed_bindings,
)
from .research_module_state import module_decision_rows
from .research_modules import ModulePinRefused, refuse_disabled_stored_pin
from .self_approval import detail as self_approval_detail
from .self_approval import self_approval_code
from .store import (
    CONTROL_BUSY_TIMEOUT_SECONDS,
    Conflict,
    Forbidden,
    Store,
    StoreError,
    _connect,
    _parse_utc,
    _utc_string,
    bounded_lock_wait,
    utc_now,
)
from .tool_registry import ToolRefused

_LOG = logging.getLogger(__name__)

DECIDE_SCOPE = "campaign:decide_delegated"
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Revision = Annotated[int, Field(strict=True, ge=1)]
MAX_LISTED = 200
# An escalation write that fails is tried again, a fixed number of times. The attempts share one
# default lock wait, so a refusal never waits longer for the write lock than a single write would.
ESCALATION_ATTEMPTS = 3
ESCALATION_RETRY_SECONDS = 0.05


# An escalated campaign decision (row ``d``) whose question is still the owner's to settle.
# An approval stays open while the campaign waits for one: it is submitted, or its approval
# lapsed, and nobody has approved it since the escalation. A gate stays open until a gate decision
# on the campaign is recorded after the escalation: a campaign can have several, and one made
# earlier did not answer it. A cancelled campaign has no gate left to decide.
_UNSETTLED_CAMPAIGN_DECISION = """ AND EXISTS (SELECT 1 FROM campaigns c WHERE c.id=d.campaign_id
    AND CASE d.kind
        WHEN 'approval' THEN c.status IN ('submitted','paused_delegation_lapsed')
            AND NOT EXISTS (SELECT 1 FROM campaign_approvals a WHERE a.campaign_id=c.id
                AND a.approved_at >= d.created_at)
        ELSE c.status NOT IN ('cancel_requested','cancelled')
            AND NOT EXISTS (SELECT 1 FROM campaign_gate_decisions g WHERE g.campaign_id=c.id
                AND g.created_at >= d.created_at)
        END)"""


class DelegatedApprove(_Strict):
    delegation_id: Identifier
    expected_revision: Revision
    expected_spec_digest: Digest


class DelegatedGateDecision(_Strict):
    delegation_id: Identifier
    rule: Slug
    expected_revision: Revision


class DelegationRefused(Conflict):
    """The delegation's rule is not met: nothing was decided, the owner is asked.

    ``rule`` is the gate rule the caller named (None for an approval). ``escalation_recorded``
    is False once the escalation is known not to have been written; the message then says so."""

    escalation_recorded = True

    def __init__(
        self,
        kind: str,
        reasons: list[str],
        delegation_id: str,
        campaign_id: str,
        live: dict,
        *,
        rule: str | None = None,
    ) -> None:
        self.rule = rule
        self.kind, self.reasons = kind, sorted(set(reasons))
        self.delegation_id, self.campaign_id, self.live = delegation_id, campaign_id, live
        super().__init__(
            "outside_delegation: " + ", ".join(self.reasons) + "; the owner has been asked "
            "(nothing was approved or recorded)"
        )

    def mark_not_recorded(self) -> None:
        self.escalation_recorded = False
        self.args = (
            "outside_delegation: " + ", ".join(self.reasons) + "; the owner was not asked: "
            "the escalation was not recorded (nothing was approved or recorded)",
        )


def _acting(live: dict[str, Any], delegation: sqlite3.Row) -> dict[str, Any]:
    """The caller, marked as acting under this delegation so every decision event it writes is
    stamped ``owner_delegated`` with the delegation id (the marker lives only in this process)."""
    return {**live, OWNER_DELEGATION_KEY: {"delegation_id": delegation["id"]}}


def _creator(connection: sqlite3.Connection, delegation: sqlite3.Row) -> dict[str, Any] | None:
    try:
        return Store._live_principal(
            connection,
            {"id": delegation["created_by_principal_id"], "org_id": delegation["org_id"]},
        )
    except Forbidden:
        return None


class DelegatedDecisionStore(ApprovalDelegationCommands):
    def _require_decider(self, connection, live) -> None:
        """A human acts directly; any other credential needs the explicit enrolled scope."""
        if live.get("kind") == "worker":
            raise Forbidden("Workers cannot make delegated decisions.")
        if live["role"] == "human" and not self._external_scope(connection, live):
            require_decision_actor(live, forbidden=Forbidden)
            return
        self._scope(connection, live, DECIDE_SCOPE)

    # -- approval --------------------------------------------------------------------------

    def delegated_approve(self, principal, campaign_id, key, digest, payload, *, agent_run=None):
        """``agent_run``: the caller's run identity from its headers (``self_approval``)."""
        try:
            body = DelegatedApprove.model_validate(payload)
        except ValidationError as error:
            raise _invalid(error) from None

        def command(connection, live):
            self._require_decider(connection, live)
            campaign = self._campaign(connection, live, campaign_id)
            person = live["role"] == "human" and not self._external_scope(connection, live)
            code = self_approval_code(connection, campaign, live, agent_run, person=person)
            if code is not None:  # before any write; an escalation, not a delegation decision
                raise ToolRefused(code, self_approval_detail(code))
            delegation = self._visible(connection, live, body.delegation_id)
            if (
                campaign["revision"] != body.expected_revision
                or campaign["spec_digest"] != body.expected_spec_digest
            ):
                raise Conflict("Campaign revision or spec digest is no longer current.")
            now_dt = _parse_utc(utc_now())
            now = _utc_string(now_dt)

            def refuse(reasons: list[str]):
                return DelegationRefused("approval", reasons, delegation["id"], campaign_id, live)

            try:
                refuse_disabled_stored_pin(connection, campaign["spec_json"])
                spec = parse_spec_json(campaign["spec_json"], providers=True)
                if spec_digest(spec) != campaign["spec_digest"]:
                    raise ValueError("digest")
            except ModulePinRefused as error:  # ADR 0192: keep the module reason
                raise refuse([error.code]) from None
            except Exception:  # noqa: BLE001 - an unparseable stored spec is a refusal
                raise refuse(["spec_invalid"]) from None
            creator = _creator(connection, delegation)
            evaluation = evaluate_approval(
                connection,
                delegation,
                campaign,
                spec,
                now=now_dt,
                creator=creator,
                decider=live["id"],
            )
            reasons = list(evaluation.reasons)
            if evaluation.ok and creator is not None:
                try:
                    self._check_references(
                        connection, creator, campaign["project_id"], spec, campaign_id=campaign_id
                    )
                except sqlite3.OperationalError:
                    raise  # transient storage trouble is not a refusal
                except (
                    ModulePinRefused,
                    ProjectModuleRefused,
                    AvailabilityRefused,
                    RequiredCheckRefused,
                    ExperimentBindingRefused,
                ) as error:
                    reasons.append(error.code)
                except Exception:  # noqa: BLE001 - trust, data-class and reference refusals
                    reasons.append("spec_references_invalid")
                # Review 2, M-1: binding a superseded plan or gate is the owner's call.
                if superseded_allowed_bindings(connection, spec):
                    reasons.append(SUPERSEDED_ALLOW_NEEDS_OWNER)
                admission = program_budget.check_admission(
                    connection, campaign["project_id"], campaign["budget_cap_cents"]
                )
                if admission is not None:
                    reasons.append(admission.split(":", 1)[0])
                # ADR 0276: the preflight rules hold for a delegated approval too.
                from .campaign_preflight import admission_refusal

                preflight = admission_refusal(connection, campaign, spec)
                if preflight is not None:
                    reasons.append(preflight.split(":", 1)[0])
            if reasons:
                raise refuse(reasons)
            acting = _acting(live, delegation)
            approval = {
                "id": "approval_" + uuid.uuid4().hex,
                "campaign_id": campaign_id,
                "spec_digest": campaign["spec_digest"],
                # The runner acts as the approving human and checks that human is still live:
                # the person who signed the delegation stands behind this approval.
                "approving_principal_id": delegation["created_by_principal_id"],
                "decision_class": CLASS_OWNER_DELEGATED,
                "automation_label": None,
                "approved_at": now,
                "expires_at": _utc_string(now_dt + timedelta(seconds=spec.deadline_seconds)),
                "status": "active",
                "ended_at": None,
                "trust_policy_digest": provider_trust.current_policy(connection).digest,
                "delegation_id": delegation["id"],
            }
            connection.execute(
                """INSERT INTO campaign_approvals (id, campaign_id, spec_digest,
                approving_principal_id, decision_class, automation_label, approved_at,
                expires_at, status, ended_at, trust_policy_digest, delegation_id) VALUES (:id,
                :campaign_id,:spec_digest,:approving_principal_id,:decision_class,
                :automation_label,:approved_at,:expires_at,:status,:ended_at,
                :trust_policy_digest,:delegation_id)""",
                approval,
            )
            revision = campaign["revision"] + 1
            connection.execute(
                "UPDATE campaigns SET status='running', revision=?, updated_at=? WHERE id=?",
                (revision, now, campaign_id),
            )
            # ADR 0272: a launch plan's starting limit lands in this same transaction, before
            # the runner can see the campaign running, so no stage is reserved without it.
            terms = parse_terms(delegation)
            starting_limit = None
            if terms is not None and terms.launch_plan is not None:
                wanted = terms.launch_plan.starting_limit(campaign["spec_digest"])
                if wanted is None:  # evaluate_approval refused an unlisted digest already
                    raise refuse(["launch_plan_digest_not_listed"])
                from .campaign_steering import apply_starting_limit

                starting_limit = apply_starting_limit(
                    connection,
                    acting,
                    campaign,
                    wanted,
                    revision=revision,
                    delegation_id=delegation["id"],
                )
            self._event(
                connection,
                acting,
                campaign["project_id"],
                None,
                "campaign.approved",
                revision,
                {
                    "campaign_id": campaign_id,
                    "approval_id": approval["id"],
                    "spec_digest": campaign["spec_digest"],
                    "expires_at": approval["expires_at"],
                    "superseded_approval_id": None,
                    "resulting_status": "running",
                    "preapprovals": [],
                },
            )
            decision_id = record_decision(
                connection,
                delegation=delegation,
                kind="approval",
                outcome="approved",
                reason=None,
                rule_name=None,
                evaluation=dict(evaluation.details),
                campaign=campaign,
                actor=live,
                approval_id=approval["id"],
                now=now,
            )
            self._event(
                connection,
                acting,
                campaign["project_id"],
                None,
                "campaign.delegated_approval",
                revision,
                {
                    "campaign_id": campaign_id,
                    "delegation_id": delegation["id"],
                    "delegated_decision_id": decision_id,
                    "approval_id": approval["id"],
                },
            )
            from .campaign_store import _summary

            return 200, {
                **_summary(campaign),
                "status": "running",
                "revision": revision,
                "updated_at": now,
                "approval": approval,
                "delegated_decision_id": decision_id,
                **({"starting_limit": starting_limit} if starting_limit is not None else {}),
            }

        return self._run(
            principal, key, f"/campaigns/{campaign_id}/delegated-approval", digest, command
        )

    # -- gate decision ---------------------------------------------------------------------

    def delegated_gate_decision(self, principal, campaign_id, key, digest, payload):
        try:
            body = DelegatedGateDecision.model_validate(payload)
        except ValidationError as error:
            raise _invalid(error) from None

        def command(connection, live):
            self._require_decider(connection, live)
            campaign = self._campaign(connection, live, campaign_id)
            delegation = self._visible(connection, live, body.delegation_id)
            if campaign["revision"] != body.expected_revision:
                raise Conflict("Campaign revision is no longer current.")
            now_dt = _parse_utc(utc_now())
            now = _utc_string(now_dt)
            evaluation = evaluate_gate(
                connection, delegation, campaign, body.rule, now=now_dt, decider=live["id"]
            )
            if not evaluation.ok or evaluation.decision is None:
                raise DelegationRefused(
                    "gate", list(evaluation.reasons) or ["no_decision"], delegation["id"],
                    campaign_id, live, rule=body.rule,
                )  # fmt: skip
            creator = _creator(connection, delegation)
            if creator is None:
                raise DelegationRefused(
                    "gate",
                    ["creator_not_live"],
                    delegation["id"],
                    campaign_id,
                    live,
                    rule=body.rule,
                )
            acting = _acting(live, delegation)
            decision_id = "gatedec_" + uuid.uuid4().hex
            outcome = (evaluation.basis or {}).get("outcome")
            note = f"delegated rule {body.rule}: pre-registered bound outcome {outcome}"
            connection.execute(
                """INSERT INTO campaign_gate_decisions (id, org_id, project_id, campaign_id,
                campaign_spec_digest, decision, note, decided_by_principal_id,
                decided_credential_id, decision_class, automation_label, created_at,
                delegation_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    decision_id,
                    campaign["org_id"],
                    campaign["project_id"],
                    campaign_id,
                    campaign["spec_digest"],
                    evaluation.decision,
                    note,
                    delegation["created_by_principal_id"],
                    delegation["created_credential_id"],
                    CLASS_OWNER_DELEGATED,
                    None,
                    now,
                    delegation["id"],
                ),
            )
            ddec = record_decision(
                connection,
                delegation=delegation,
                kind="gate",
                outcome=evaluation.decision,
                reason=None,
                rule_name=body.rule,
                evaluation={"reasons": list(evaluation.reasons), "basis": evaluation.basis},
                campaign=campaign,
                actor=live,
                gate_decision_id=decision_id,
                now=now,
            )
            self._event(
                connection,
                acting,
                campaign["project_id"],
                None,
                "campaign.delegated_gate_decision",
                campaign["revision"],
                {
                    "campaign_id": campaign_id,
                    "gate_decision_id": decision_id,
                    "delegation_id": delegation["id"],
                    "delegated_decision_id": ddec,
                    "decision": evaluation.decision,
                    "rule": body.rule,
                },
            )
            return 201, {
                "gate_decision_id": decision_id,
                "decision": evaluation.decision,
                "rule": body.rule,
                "delegation_id": delegation["id"],
                "delegated_decision_id": ddec,
                "decision_class": CLASS_OWNER_DELEGATED,
            }

        return self._run(
            principal, key, f"/campaigns/{campaign_id}/delegated-gate-decision", digest, command
        )

    # -- agent projection ------------------------------------------------------------------

    def agent_view(self, principal, content: dict[str, Any]) -> dict[str, Any]:
        """The response as the caller may read it: an enrolled external agent sees what was
        approved (digest, class, expiry, delegation) but not who approved it, as in the live
        campaign view and the gate decisions. A person gets the full row. Applied after the
        command, so the stored row and the idempotency record keep the approver (and a replay
        is projected the same way)."""
        approval = content.get("approval")
        if not isinstance(approval, dict) or "approving_principal_id" not in approval:
            return content
        connection = _connect(self.database_path)
        try:
            if not self._external_scope(connection, self._actor(connection, principal)):
                return content
        finally:
            connection.close()
        return {
            **content,
            "approval": {k: v for k, v in approval.items() if k != "approving_principal_id"},
        }

    # -- shared ----------------------------------------------------------------------------

    def _run(self, principal, key, path, digest, command):
        """Run a command; a refusal rolled the command back, so record it as an escalation in its
        own transaction before the error reaches the caller."""
        try:
            return self._mutate(principal, key, "POST", path, digest, command)
        except DelegationRefused as refusal:
            if not self._record_escalation(refusal):
                refusal.mark_not_recorded()
            raise

    def _record_escalation(self, refusal: DelegationRefused) -> bool:
        """Whether the owner's list holds this escalation (written now, or already there)."""
        for attempt in range(1, ESCALATION_ATTEMPTS + 1):
            try:
                with bounded_lock_wait(CONTROL_BUSY_TIMEOUT_SECONDS / ESCALATION_ATTEMPTS):
                    return self._write_escalation(refusal)
            except sqlite3.Error as error:
                _LOG.warning(
                    "Escalation write failed (attempt %d of %d, %s): delegation %s, campaign %s.",
                    attempt,
                    ESCALATION_ATTEMPTS,
                    type(error).__name__,
                    refusal.delegation_id,
                    refusal.campaign_id,
                    exc_info=attempt == ESCALATION_ATTEMPTS,
                )
            if attempt < ESCALATION_ATTEMPTS:
                time.sleep(ESCALATION_RETRY_SECONDS)
        return False

    def _write_escalation(self, refusal: DelegationRefused) -> bool:
        """One attempt in its own transaction; closing the connection rolls a failed one back.
        A retry after a commit whose answer was lost finds the row and adds no second one."""
        live = refusal.live
        connection = _connect(self.database_path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            delegation = connection.execute(
                "SELECT * FROM approval_delegations WHERE id=?", (refusal.delegation_id,)
            ).fetchone()
            campaign = connection.execute(
                "SELECT * FROM campaigns WHERE id=?", (refusal.campaign_id,)
            ).fetchone()
            if delegation is None or campaign is None or live is None:
                connection.execute("ROLLBACK")
                return False
            if delegation["project_id"] != campaign["project_id"]:
                # An org-wide caller may name both, but neither project's history takes a row
                # about the other's.
                connection.execute("ROLLBACK")
                return False
            reason = ",".join(refusal.reasons)[:300]
            last = connection.execute(
                """SELECT outcome, reason FROM delegated_decisions WHERE delegation_id=? AND
                campaign_id=? AND kind=? AND rule_name IS ? ORDER BY rowid DESC LIMIT 1""",
                (delegation["id"], campaign["id"], refusal.kind, refusal.rule),
            ).fetchone()
            if last is not None and last["outcome"] == "escalated" and last["reason"] == reason:
                connection.execute("ROLLBACK")  # the owner was already asked for exactly this
                return True
            now = _utc_string(_parse_utc(utc_now()))
            ddec = record_decision(
                connection,
                delegation=delegation,
                kind=refusal.kind,
                outcome="escalated",
                reason=reason,
                rule_name=refusal.rule,
                evaluation={"reasons": refusal.reasons},
                campaign=campaign,
                actor=live,
                now=now,
            )
            Store._event(
                connection,
                live,
                campaign["project_id"],
                None,
                "campaign.delegation_escalated",
                campaign["revision"],
                {
                    "campaign_id": campaign["id"],
                    "delegation_id": delegation["id"],
                    "delegated_decision_id": ddec,
                    "kind": refusal.kind,
                    "reasons": refusal.reasons,
                    **({"rule": refusal.rule} if refusal.rule is not None else {}),
                },
            )
            connection.execute("COMMIT")
            return True
        finally:
            connection.close()

    def list_delegation_escalations(self, principal, project_id, offset=0, limit=50):
        """What the owner has been asked to decide and nobody has settled yet. An escalation
        leaves this list once its campaign, gate, module proposal or experiment version is
        decided or ended by any route; its row stays in the delegation's decisions."""
        if not 0 <= offset <= 2**63 - 1 or not 1 <= limit <= MAX_LISTED:
            raise StoreError("Invalid page bounds.")
        connection = _connect(self.database_path)
        try:
            actor = self._reader(connection, principal)
            self._project(connection, actor, project_id)
            clause, args = own_decision_clause(
                actor, "d.campaign_id", "d.actor_principal_id"
            )  # audit O-05
            rows = connection.execute(
                f"""SELECT d.* FROM delegated_decisions d WHERE d.project_id=? AND d.org_id=?
                AND d.outcome='escalated'{_UNSETTLED_CAMPAIGN_DECISION}{clause}
                ORDER BY d.created_at DESC, d.id LIMIT ?""",
                (project_id, actor["org_id"], *args, offset + limit),
            ).fetchall()
            escalations = [
                {
                    "id": row["id"],
                    "delegation_id": row["delegation_id"],
                    "subject_kind": "campaign",
                    "subject_id": row["campaign_id"],
                    "campaign_id": row["campaign_id"],
                    "kind": row["kind"],
                    "reasons": (row["reason"] or "").split(","),
                    "created_at": row["created_at"],
                    **({"rule": row["rule_name"]} if row["rule_name"] is not None else {}),
                }
                for row in rows
            ]
            # Review 2, H-7: module escalations reach the same owner list. An agent sees only
            # the ones it triggered, like campaign decisions.
            modules = module_decision_rows(
                connection,
                project_id=project_id,
                org_id=actor["org_id"],
                escalated_only=True,
                undecided_only=True,
                actor_id=None if reads_every_campaign(actor) else actor["id"],
                limit=offset + limit,
            )
            escalations += [
                {
                    key: item[key]
                    for key in (
                        "id",
                        "delegation_id",
                        "subject_kind",
                        "subject_id",
                        "campaign_id",
                        "kind",
                        "module_id",
                        "action",
                        "reasons",
                        "created_at",
                    )
                }
                for item in modules
            ]
            experiments = experiment_decision_rows(
                connection,
                project_id=project_id,
                org_id=actor["org_id"],
                escalated_only=True,
                undecided_only=True,
                actor_id=None if reads_every_campaign(actor) else actor["id"],
                limit=offset + limit,
            )
            escalations += [
                {
                    key: item[key]
                    for key in (
                        "id",
                        "delegation_id",
                        "subject_kind",
                        "subject_id",
                        "campaign_id",
                        "kind",
                        "experiment_id",
                        "version_id",
                        "reasons",
                        "created_at",
                    )
                }
                for item in experiments
            ]
            escalations.sort(key=lambda item: (item["created_at"], item["id"]), reverse=True)
            return {"escalations": escalations[offset : offset + limit]}
        finally:
            connection.close()


def _invalid(error: ValidationError) -> StoreError:
    first = error.errors()[0] if error.errors() else {}
    location = ".".join(str(part) for part in first.get("loc", ()))[:200]
    return StoreError(f"Invalid delegated decision request: {location}")
