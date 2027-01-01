"""Control API for research-module install/enable state and governed changes (ADR 0192).

Every action has a typed request and response model (review 2, M-6). Conflicts (409) carry a
stable code as the prefix of ``detail`` (``<code>: <message>``); the codes are listed on each
route and in ``MODULE_CONFLICT_CODES``.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .execution_api import Key, result
from .external_agent_api import Actor
from .module_config_visibility import reader_is_owner, visible_module, visible_record
from .research_api_errors import CodedErrorRoute
from .research_module_commands import ModuleDelegationRefused, ResearchModuleStore
from .research_modules import DottedModuleId
from .route_access import declare_routes

router = APIRouter(route_class=CodedErrorRoute)
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
ProposalId = Annotated[str, StringConstraints(pattern=r"^modprop_[0-9a-f]{32}$")]
Rationale = Annotated[str, StringConstraints(min_length=1, max_length=500)]
ModuleConfig = Annotated[
    dict[str, Any],
    Field(
        description="The module's instance config. It must validate against the module's "
        "config_schema (GET /modules); secret-looking fields are secret refs only."
    ),
]

# Stable 409 codes (the prefix of ``detail``).
MODULE_CONFLICT_CODES: dict[str, str] = {
    "module_revision_stale": "the module state changed since the proposal pinned it",
    "module_already_enabled": "enable on an enabled module",
    "module_no_state": "configure before any enable",
    "module_not_enabled": "disable or configure on a disabled module",
    "module_reenable_keeps_config": "re-enable with a different config",
    "module_nothing_to_change": "configure to the same version and config",
    "module_config_refused": "the module's instance-config hook refused the config "
    "(for Trading: config_refused:experiment_missing|experiment_not_locked|"
    "experiment_superseded|experiment_kind_mismatch; a module may add its own "
    "config_refused:<code> followed by a one-line reason)",
    "module_not_installed": "the module is no longer installed at approve time",
    "module_digest_changed": "the installed module changed since the proposal",
    "module_config_invalid": "the proposed config no longer validates",
    "module_config_digest_changed": "the installed config schema changed since the proposal",
    "proposal_not_pending": "the proposal was already decided",
    "proposal_digest_stale": "expected_proposal_digest does not match",
    "module_stops_campaigns": "approving would stop pinned campaigns or standing approvals; "
    "read the impact and send accept_impact",
}


def _conflicts(*codes: str) -> dict[int | str, dict[str, Any]]:
    listed = "; ".join(f"`{code}`: {MODULE_CONFLICT_CODES[code]}" for code in codes)
    return {409: {"model": ErrorOut, "description": "Conflict. Codes: " + listed}}


class ErrorOut(BaseModel):
    """A refusal: prose ``detail`` and a stable machine ``code`` (``research_api_errors``)."""

    detail: str
    code: str


class _Out(BaseModel):
    # Responses keep fields added later; the declared fields are the contract.
    model_config = ConfigDict(extra="allow")


class ProposeEnable(BaseModel):
    model_config = ConfigDict(extra="forbid")

    config: ModuleConfig | None = None
    expected_revision: Annotated[int, Field(strict=True, ge=0)] | None = None


class ProposeConfigure(BaseModel):
    """Omit ``config`` to keep the stored config and re-pin the module to the installed
    version (the upgrade path, review 2 M-13)."""

    model_config = ConfigDict(extra="forbid")

    config: ModuleConfig | None = None
    expected_revision: Annotated[int, Field(strict=True, ge=1)] | None = None


class ProposeDisable(BaseModel):
    """Disable also works for a module that is no longer installed (an orphaned row)."""

    model_config = ConfigDict(extra="forbid")

    expected_revision: Annotated[int, Field(strict=True, ge=1)] | None = None


class DecideProposal(BaseModel):
    """``accept_impact`` confirms the owner read the proposal's ``impact``: approving a change
    that stops pinned campaigns or standing approvals is refused without it."""

    model_config = ConfigDict(extra="forbid")

    expected_proposal_digest: Digest
    rationale: Rationale | None = None
    accept_impact: bool = False


class WithdrawProposal(BaseModel):
    """The proposer (or the owner) closes a pending proposal unapproved (review 2, M-4)."""

    model_config = ConfigDict(extra="forbid")

    expected_proposal_digest: Digest
    reason: Rationale | None = None


class DelegatedModuleDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    delegation_id: Annotated[str, StringConstraints(min_length=1, max_length=200)]
    decision: Literal["approved", "rejected"]
    expected_proposal_digest: Digest
    rationale: Rationale | None = None


class ModuleStateOut(_Out):
    module_id: str
    enabled: bool
    module_version: str
    module_digest: str
    config: dict[str, Any]
    config_digest: str
    revision: int
    updated_at: str
    updated_by: str


class MetricCategoryOut(_Out):
    name: str
    display_name: str
    unit: str | None = None


class ModuleProposalOut(_Out):
    id: str
    module_id: str
    action: Literal["enable", "disable", "configure"]
    status: str
    config: dict[str, Any]
    config_digest: str
    module_version: str
    module_digest: str
    proposal_digest: str
    expected_revision: int
    created_at: str
    created_by: str
    created_credential_id: str | None = None
    created_org_id: str
    decided_at: str | None = None
    decided_by: str | None = None
    rationale: str | None = None
    approval_class: str | None = None
    delegation_id: str | None = None
    # Set on approve: whether the module is now active in this process, and why not.
    active: bool | None = None
    activation_problem: str | None = None
    # Pending proposals only.
    impact: ImpactOut | None = None


class ImpactOut(_Out):
    """What approving would stop. Agents see the counts only."""

    stops_campaigns: int
    stops_standing_approvals: int
    campaigns: list[dict[str, Any]] | None = None
    standing_approvals: list[dict[str, Any]] | None = None


class ModuleDecisionOut(_Out):
    id: str
    delegation_id: str
    outcome: Literal["approved", "rejected", "escalated"]
    reason: str | None = None
    evaluation: dict[str, Any]
    actor_principal_id: str
    created_at: str


class ModuleProposalDetailOut(ModuleProposalOut):
    delegated_decisions: list[ModuleDecisionOut] = []


class ModuleOut(_Out):
    module_id: str
    installed: bool
    broken: str | None = None
    enabled: bool
    active: bool
    state: ModuleStateOut | None = None
    activation_problem: str | None = None
    repin_available: bool = False
    module_version: str | None = None
    module_digest: str | None = None
    domain: str | None = None
    config_schema: dict[str, Any] | None = None
    required_checks: list[str] = []
    required_check_status: dict[str, Literal["verifiable", "unverifiable"]] = {}
    metric_categories: list[MetricCategoryOut] = []


class ModuleStatusOut(ModuleOut):
    pending_proposals: list[ModuleProposalOut] = []


class BrokenPackageOut(_Out):
    plugin_name: str | None = None
    broken: str


class ModuleListOut(_Out):
    modules: list[ModuleOut]
    broken_packages: list[BrokenPackageOut]
    pending_proposals: list[ModuleProposalOut]
    category_display_names: dict[str, str]


class ModuleProposalListOut(_Out):
    proposals: list[ModuleProposalOut]


class DelegationRefusedOut(BaseModel):
    detail: str
    code: Literal["outside_delegation"]
    outside_delegation: Literal[True]
    reasons: list[str]
    escalated_to: Literal["owner"]


def modules(request: Request) -> ResearchModuleStore:
    return request.app.state.research_modules


Modules = Annotated[ResearchModuleStore, Depends(modules)]


def owner_view(request: Request, actor: Actor) -> bool:
    """Whether this caller may see owner-only config (``reads_as_owner``). False whenever that
    cannot be established. A dependency, so a write is never committed before it is known; the
    module store still makes its own access checks."""
    return reader_is_owner(getattr(request.app.state, "research_data", None), actor)


OwnerView = Annotated[bool, Depends(owner_view)]


def _proposal_result(value: tuple[int, dict[str, Any]], owner: bool) -> JSONResponse:
    """A write's answer as this caller may see it. Filtered here, after the store, because an
    idempotent replay returns the full response that was recorded."""
    status, content = value
    return result((status, visible_record(content, owner=owner)))


def _refused(error: ModuleDelegationRefused) -> JSONResponse:
    """The escalation was written in its own transaction before this response."""
    return JSONResponse(
        status_code=409,
        content={
            "detail": str(error),
            "code": "outside_delegation",
            "outside_delegation": True,
            "reasons": error.reasons,
            "escalated_to": "owner",
        },
    )


@router.get("/modules", response_model=ModuleListOut)
def list_modules(actor: Actor, store: Modules, owner: OwnerView) -> dict[str, Any]:
    """Installed and enabled modules, their config schemas, and pending proposals."""
    listed = store.list_modules(actor)
    return {
        **listed,
        "modules": [visible_module(entry, owner=owner) for entry in listed["modules"]],
        "pending_proposals": [
            visible_record(row, owner=owner) for row in listed["pending_proposals"]
        ],
    }


@router.get("/modules/proposals", response_model=ModuleProposalListOut)
def list_proposals(
    actor: Actor,
    store: Modules,
    owner: OwnerView,
    status: Literal["proposed", "approved", "rejected"] | None = Query(default=None),
) -> dict[str, Any]:
    listed = store.list_proposals(actor, status=status)
    return {"proposals": [visible_record(row, owner=owner) for row in listed["proposals"]]}


@router.get("/modules/proposals/{proposal_id}", response_model=ModuleProposalDetailOut)
def get_proposal(
    proposal_id: ProposalId, actor: Actor, store: Modules, owner: OwnerView
) -> dict[str, Any]:
    return visible_record(store.get_proposal(actor, proposal_id), owner=owner)


@router.get("/modules/{module_id}", response_model=ModuleStatusOut)
def module_status(
    module_id: DottedModuleId, actor: Actor, store: Modules, owner: OwnerView
) -> dict[str, Any]:
    return visible_module(store.module_status(actor, module_id), owner=owner)


_PROPOSE_CONFLICTS = (
    "module_revision_stale",
    "module_already_enabled",
    "module_no_state",
    "module_not_enabled",
    "module_reenable_keeps_config",
    "module_nothing_to_change",
    "module_config_refused",
)


@router.post(
    "/modules/{module_id}/enable",
    status_code=201,
    response_model=ModuleProposalOut,
    responses=_conflicts(*_PROPOSE_CONFLICTS),
)
def propose_enable(
    module_id: DottedModuleId,
    body: ProposeEnable,
    actor: Actor,
    key: Key,
    store: Modules,
    owner: OwnerView,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return _proposal_result(store.propose(actor, key, "enable", module_id, payload), owner)


@router.post(
    "/modules/{module_id}/disable",
    status_code=201,
    response_model=ModuleProposalOut,
    responses=_conflicts("module_revision_stale", "module_not_enabled"),
)
def propose_disable(
    module_id: DottedModuleId,
    body: ProposeDisable,
    actor: Actor,
    key: Key,
    store: Modules,
    owner: OwnerView,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return _proposal_result(store.propose(actor, key, "disable", module_id, payload), owner)


@router.post(
    "/modules/{module_id}/configure",
    status_code=201,
    response_model=ModuleProposalOut,
    responses=_conflicts(*_PROPOSE_CONFLICTS),
)
def propose_configure(
    module_id: DottedModuleId,
    body: ProposeConfigure,
    actor: Actor,
    key: Key,
    store: Modules,
    owner: OwnerView,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return _proposal_result(store.propose(actor, key, "configure", module_id, payload), owner)


_DECIDE_CONFLICTS = (
    "proposal_not_pending",
    "proposal_digest_stale",
    "module_revision_stale",
    "module_already_enabled",
    "module_no_state",
    "module_not_enabled",
    "module_not_installed",
    "module_digest_changed",
    "module_config_invalid",
    "module_config_digest_changed",
    "module_config_refused",
    "module_stops_campaigns",
)


@router.post(
    "/modules/proposals/{proposal_id}/approve",
    response_model=ModuleProposalOut,
    responses=_conflicts(*_DECIDE_CONFLICTS),
)
def approve_proposal(
    proposal_id: ProposalId,
    body: DecideProposal,
    actor: Actor,
    key: Key,
    store: Modules,
    owner: OwnerView,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return _proposal_result(store.approve(actor, key, proposal_id, payload), owner)


@router.post(
    "/modules/proposals/{proposal_id}/reject",
    response_model=ModuleProposalOut,
    responses=_conflicts("proposal_not_pending", "proposal_digest_stale"),
)
def reject_proposal(
    proposal_id: ProposalId,
    body: DecideProposal,
    actor: Actor,
    key: Key,
    store: Modules,
    owner: OwnerView,
) -> JSONResponse:
    payload = body.model_dump(mode="json")
    return _proposal_result(store.reject(actor, key, proposal_id, payload), owner)


@router.post(
    "/modules/proposals/{proposal_id}/withdraw",
    response_model=ModuleProposalOut,
    responses=_conflicts("proposal_not_pending", "proposal_digest_stale"),
)
def withdraw_proposal(
    proposal_id: ProposalId,
    body: WithdrawProposal,
    actor: Actor,
    key: Key,
    store: Modules,
    owner: OwnerView,
) -> JSONResponse:
    """Closed as ``status=rejected``, ``approval_class=withdrawn``. Approving a proposal also
    closes the module's other pending proposals (``approval_class=superseded``)."""
    payload = body.model_dump(mode="json")
    return _proposal_result(store.withdraw(actor, key, proposal_id, payload), owner)


@router.post(
    "/modules/proposals/{proposal_id}/delegated-decision",
    response_model=ModuleProposalOut,
    responses={
        409: {
            "model": DelegationRefusedOut | ErrorOut,
            "description": "Outside the delegation (`outside_delegation`): nothing was "
            "decided and an escalated ledger row asks the owner. `reasons` holds codes such as "
            "no_module_rule, action_not_allowed, module_not_allowed, config_not_allowed, "
            "self_approval, stops_pinned_campaigns, max_approvals_reached, "
            "delegation_expired, creator_not_instance_owner. A plain conflict carries its own "
            "code (`proposal_not_pending`, `proposal_digest_stale`) and no `reasons`.",
        }
    },
)
def delegated_module_decision(
    proposal_id: ProposalId,
    body: DelegatedModuleDecision,
    actor: Actor,
    key: Key,
    store: Modules,
    owner: OwnerView,
) -> JSONResponse:
    """Decide a pending module proposal only if the named delegation's module_rule covers it."""
    payload = body.model_dump(mode="json")
    try:
        decided = store.delegated_decide(actor, key, proposal_id, payload)
    except ModuleDelegationRefused as error:
        return _refused(error)
    return _proposal_result(decided, owner)


# Route access (ADR 0202). Each class carries over the permission this router's handlers
# already enforce, as listed in the research tool manifest (``tessera_mcp.tool_manifest``):
# agent reads ``read``, agent proposals ``propose``, owner-signed delegated decisions
# ``decide_delegated``, and the instance owner's decisions ``owner``.
declare_routes(
    router,
    {
        "GET /modules": "read",
        "GET /modules/proposals": "read",
        "GET /modules/proposals/{proposal_id}": "read",
        "POST /modules/proposals/{proposal_id}/approve": "owner",
        "POST /modules/proposals/{proposal_id}/delegated-decision": "decide_delegated",
        "POST /modules/proposals/{proposal_id}/reject": "owner",
        "POST /modules/proposals/{proposal_id}/withdraw": "propose",
        "GET /modules/{module_id}": "read",
        "POST /modules/{module_id}/configure": "propose",
        "POST /modules/{module_id}/disable": "propose",
        "POST /modules/{module_id}/enable": "propose",
    },
)
