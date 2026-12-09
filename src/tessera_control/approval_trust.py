"""Approval-trust policy: who may make a human decision, and how it is labelled.

Access is decided from the authenticated credential, never from a request header (ADR 0202).
Owner routes admit only an owner principal: the root ``local_owner`` credential or an enrolled
person's ``human_session``. Agent, worker, external-scope and smoke-approver credentials are
refused before the handler runs (``route_access``, ``Store.owner_access``).

``X-Tessera-Automation`` is a label an owner principal puts on its own requests. It grants
nothing: it is recorded on the decision (``decision_class``, ``automation_label``) so a script's
approval is never mistaken for a person's. A root owner decision without a label is admitted
and recorded as ``owner_unlabelled``. A non-owner credential that sends the label is refused.
The root owner token is written to disk by ``tessera init``, so anything that can read that file
is the owner; agent and loop processes are given their own non-owner credentials instead.
"""

from __future__ import annotations

from typing import Any

# Campaign delegation (ADR 0038). The marker exists only on an in-process principal dict
# and is stripped by Store.authenticate; DELEGATED_ACTOR_KEY is set only by the
# campaign_delegation hook on the live actor rebuilt inside the transaction.
CAMPAIGN_DELEGATION_KEY = "campaign_delegation"
DELEGATED_ACTOR_KEY = "campaign_delegated"
CLASS_CAMPAIGN_DELEGATED = "campaign_delegated"
# A campaign started under a human-created standing approval (ADR 0042).
CLASS_STANDING_APPROVAL = "standing_approval"
# A decision made under an owner-signed delegation whose written rule was met (ADR 0122). The
# marker exists only on an in-process actor dict, set by the delegated-decision commands after
# they verified the delegation inside the transaction; Store.authenticate never produces it.
CLASS_OWNER_DELEGATED = "owner_delegated"
OWNER_DELEGATION_KEY = "owner_delegation"

AUTOMATION_HEADER = "X-Tessera-Automation"
AUTOMATION_KEY = "automation_label"
# The reference to the owner delegation an owner-run helper acts under (a label like the automation
# one: it names the delegation, grants nothing, and is only accepted next to an automation label).
DELEGATION_HEADER = "X-Tessera-Delegation"
DELEGATION_KEY = "delegation_ref"
MAX_LABEL_LENGTH = 128

# Label the desktop app sends when it is connected with the root owner credential.
# Any holder of the owner token can send it, so it is recorded as unverified.
DESKTOP_OWNER_LABEL = "desktop-owner"

# Provenance classes stamped on every decision (``decision_class``).
CLASS_HUMAN_SESSION = "human_session"
CLASS_OWNER_AUTOMATION_UNVERIFIED = "owner_automation_unverified"
CLASS_OWNER_AUTOMATION_LABELLED = "owner_automation_labelled"
CLASS_OWNER_UNLABELLED = "owner_unlabelled"
CLASS_OTHER_CREDENTIAL = "other_credential"

# Event types whose payload carries decision provenance (stamped in Store._event).
DECISION_EVENT_TYPES = frozenset(
    {
        "task.approved",
        "execution.grant_issued",
        "experiment.attempt_admitted",
        "experiment.budget_authorization",
        "experiment.budget_charges",
        "experiment.budget_bounds",
        "experiment.conclusion_reviewed",
        "capability.approved",
        "decision_resolved",
        "research.dataset_ingestion_reviewed",
        "agent_authority.issued",
        "agent_authority.revoked",
        "credential_access.lease_created",
        "credential_access.lease_renewed",
        "credential_access.lease_revoked",
        "workspace.snapshot_released",
        "workspace.snapshot_release_revoked",
        "execution.grant_cancel_requested",
        "campaign.approved",
        "campaign.cancel_requested",
        "campaign.standing_approval_created",
        "campaign.standing_approval_revoked",
        "campaign.delegated_approval",
        "campaign.delegated_gate_decision",
    }
)


def valid_automation_label(value: str) -> bool:
    return (
        bool(value.strip())
        and value.strip() == value
        and len(value) <= MAX_LABEL_LENGTH
        and value.isprintable()
    )


def decision_class(actor: dict[str, Any]) -> str:
    """Classify who stands behind a decision, without overstating it.

    ``human_session``: a separately issued interactive human credential.
    ``owner_automation_unverified``: root owner credential labelled ``desktop-owner``.
    The label is self-asserted by anything holding the owner token, so it is not
    evidence that a person clicked.
    ``owner_automation_labelled``: root owner credential with any other label.
    ``owner_unlabelled``: root owner credential without a label (admitted by principal;
    ADR 0202).
    ``other_credential``: any other credential kind (agent, worker, ...); the
    label does not affect the class.
    """
    if actor.get(DELEGATED_ACTOR_KEY):
        return CLASS_CAMPAIGN_DELEGATED
    if actor.get(OWNER_DELEGATION_KEY):
        return CLASS_OWNER_DELEGATED
    kind = actor.get("kind")
    if kind == "human_session":
        return CLASS_HUMAN_SESSION
    if kind == "local_owner":
        label = actor.get(AUTOMATION_KEY)
        if not label:
            return CLASS_OWNER_UNLABELLED
        if label == DESKTOP_OWNER_LABEL:
            return CLASS_OWNER_AUTOMATION_UNVERIFIED
        return CLASS_OWNER_AUTOMATION_LABELLED
    return CLASS_OTHER_CREDENTIAL


def decision_provenance(actor: dict[str, Any]) -> dict[str, Any]:
    """Credential kind, class and automation flag for a decision event payload."""
    label = actor.get(AUTOMATION_KEY)
    result: dict[str, Any] = {
        "credential_kind": actor.get("kind"),
        "decision_class": decision_class(actor),
        "automation": bool(label),
    }
    if label:
        result["automation_label"] = label
    # Two separate fields that never feed each other. ``delegation_ref`` is the caller-supplied
    # X-Tessera-Delegation label (recorded only next to an automation label; it grants nothing).
    # ``delegation_id`` comes only from the OWNER_DELEGATION_KEY marker the delegated-decision
    # commands attach in-process after verifying the delegation inside the transaction (ADR 0122);
    # no request header can set that marker.
    reference = actor.get(DELEGATION_KEY)
    if reference and label:
        result["delegation_ref"] = reference
    owner_delegation = actor.get(OWNER_DELEGATION_KEY)
    if owner_delegation:
        result["delegation_id"] = owner_delegation["delegation_id"]
    delegated = actor.get(DELEGATED_ACTOR_KEY)
    if delegated:
        result["campaign_id"] = delegated["campaign_id"]
        result["approval_id"] = delegated["approval_id"]
        result["intent_id"] = delegated["intent_id"]
        result["approval_decision_class"] = delegated["approval_decision_class"]
    return result


def require_decision_actor(actor: dict[str, Any], *, forbidden: type[Exception]) -> None:
    """Admit a decision by principal: an owner principal, or a verified delegated actor.

    Callers reach this after their own human-role check. The automation label is not consulted:
    it only labels the decision (``decision_class``), and a root owner decision without one is
    recorded as ``owner_unlabelled`` (ADR 0202). Any other credential kind is refused here as
    defence in depth behind the route access table.
    """
    if actor.get(DELEGATED_ACTOR_KEY) or actor.get(OWNER_DELEGATION_KEY):
        return
    if actor.get("kind") in {"local_owner", "human_session"} and actor.get("role") == "human":
        return
    raise forbidden("This decision requires the owner or an enrolled person's session.")
