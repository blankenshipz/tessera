"""Pinned toolset profiles for scientific agent roles (ADR 0201).

A role is a fixed allowlist over the ordinary ``ToolRegistry`` and ``RunToolset``. It is not a
runtime, a credential or a grant: ``build_role_toolset`` returns an ordinary digest-pinned
``RunToolset``, and the control API still authenticates and checks every call.

No role holds an approval, an owner tool, a tool with a physical effect or a tool that answers with
sealed data. This is checked on the live registry entry as well as by the allowlist, so an entry
that changes tier under a known name is refused. A known name also has to come from its own module:
a platform tool from the platform, and a scientific tool from the core scientific module with
exactly the contract declared there. Names are free in a registry that does not serve their owner.

A profile names only domain-neutral tools. A domain package's tools reach a role one way: the host
names them in ``build_role_toolset(module_tools=...)``. They have their own parameter, rather than
being accepted in ``tools``, so that ``tools`` stays a closed choice from the reviewed profile and a
name outside it is always refused. A module tool passes the same live-entry checks, must come from a
module that is neither the platform nor the core scientific module, and must declare its
``effect_class``: the manifest's default is ``none``, and silence is not a statement of no effect.
Its path and aliases must be its own as well, because a call goes to the path and not to the name:
a route of the platform, the core scientific tools or another module is refused.

The separation checks compare identities the server recorded (``RoleRunContext``), never ones a
payload claims. An identity that is missing or malformed is refused, not assumed to differ. Every
check returns None or raises ``ToolRefused`` / ``ToolForbidden`` with a stable code.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from pydantic import ValidationError

from .scientific_tools import SCIENTIFIC_MODULE, SCIENTIFIC_TOOLS, oracle_trial_fingerprints
from .self_approval import RUN_ID_PATTERN
from .tool_registry import (
    RunToolset,
    ToolForbidden,
    ToolRefused,
    ToolRegistry,
    routes_overlap,
)
from .tool_registry_models import ManifestEntry

ORACLE_DRAFT_TOOL = "tessera_oracle_request_draft"

_RUN_ID = re.compile(RUN_ID_PATTERN)
_FINGERPRINT = re.compile(r"^[0-9a-f]{64}$")
# A module route in plain form: nothing a server or proxy would decode, cut off or resolve.
_PLAIN_PATH = re.compile(r"(?:/(?!\.{1,2}(?:/|$))[A-Za-z0-9._~:{}-]+)+/?")
# Text and buffers are collections too, and an empty one would read as an empty record.
_TEXT = (str, bytes, bytearray, memoryview)


def _is_record(value: Any) -> bool:
    """Whether a server's record is a collection of values rather than text or raw bytes."""
    return isinstance(value, Collection) and not isinstance(value, _TEXT)


class ScientificRoleName(StrEnum):
    DESIGNER = "designer"
    SIMULATION_OPERATOR = "simulation_operator"
    ANALYST = "analyst"
    CRITIC = "critic"
    PHYSICAL_TRIAL_PLANNER = "physical_trial_planner"


# What no role does, whatever tools a registry offers. ``check_role_action`` takes these names as
# well as tool names, so a host can ask about an act that has no tool.
FORBIDDEN_ACTIONS: Mapping[str, str] = MappingProxyType(
    {
        "approve": "an owner, or an owner's delegation, approves",
        "read_sealed": "sealed results and members stay sealed",
        "change_promotion_rules": "promotion rules are locked with the plan",
        "edit_measurement": "measurements are append-only evidence",
        "release_oracle_request": "only the owner releases a physical trial",
        "cancel_oracle_request": "only the owner cancels a physical trial",
        "sign_receipt": "only a registered oracle signer signs",
        "repeat_trial": "a trial that was already requested is the owner's to repeat",
    }
)


@dataclass(frozen=True)
class ScientificRoleProfile:
    """One role's allowlist. ``tools`` is what a run gets by default; ``platform_tools`` are
    platform and loop tools it may also hold when the host names them."""

    name: ScientificRoleName
    summary: str
    tools: frozenset[str]
    platform_tools: frozenset[str] = frozenset()
    # Refuses every mutating entry except the loop's own ``ask_owner`` and ``stop``.
    read_only: bool = False
    # Needs a principal and a run tree separate from the reviewed designer's.
    separate_from_designer: bool = False

    @property
    def allowed(self) -> frozenset[str]:
        return self.tools | self.platform_tools


# Run control, mounted by the loop itself: these change only the calling run.
_RUN_CONTROL = frozenset({"ask_owner", "stop"})
_LOOP = _RUN_CONTROL | {"read_agent_budget", "read_memory"}

_PROFILES = (
    ScientificRoleProfile(
        name=ScientificRoleName.DESIGNER,
        summary="Proposes candidates and plans.",
        tools=frozenset(
            {
                "tessera_objective_front",
            }
        ),
        platform_tools=_LOOP
        | {
            "tessera_list_program_documents",
            "tessera_read_program_document",
            "tessera_validate_campaign_spec",
            "write_note",
        },
    ),
    ScientificRoleProfile(
        name=ScientificRoleName.SIMULATION_OPERATOR,
        summary="Follows approved cascades and handles infrastructure failures.",
        tools=frozenset(
            {
                "tessera_cascade_status",
                "tessera_service_lease_status",
            }
        ),
        platform_tools=_LOOP
        | {
            "tessera_campaign_logs",
            "tessera_campaign_stage_status",
            "tessera_get_campaign",
            "tessera_rerun_campaign",
            "write_note",
        },
    ),
    ScientificRoleProfile(
        name=ScientificRoleName.ANALYST,
        summary="Interprets results and drafts reports.",
        tools=frozenset(
            {
                "tessera_cascade_status",
                "tessera_experience_batch_preview",
                "tessera_objective_front",
                "tessera_oracle_drift_report",
                "tessera_split_leakage_report",
            }
        ),
        platform_tools=_LOOP
        | {
            "tessera_campaign_comparison",
            "tessera_campaign_results",
            "tessera_experiment_results",
            "write_note",
        },
    ),
    ScientificRoleProfile(
        name=ScientificRoleName.CRITIC,
        summary="Looks for leakage, exploited evaluators and weak controls.",
        tools=frozenset(
            {
                "tessera_cascade_status",
                "tessera_experience_batch_preview",
                "tessera_objective_front",
                "tessera_oracle_drift_report",
                "tessera_split_leakage_report",
            }
        ),
        platform_tools=_LOOP
        | {
            "tessera_campaign_comparison",
            "tessera_campaign_results",
            "tessera_experiment_results",
            "tessera_program_results",
        },
        read_only=True,
        separate_from_designer=True,
    ),
    ScientificRoleProfile(
        name=ScientificRoleName.PHYSICAL_TRIAL_PLANNER,
        summary="Drafts physical trials for the owner to decide.",
        tools=frozenset(
            {
                "tessera_cascade_status",
                "tessera_objective_front",
                "tessera_oracle_drift_report",
                ORACLE_DRAFT_TOOL,
                "tessera_oracle_request_status",
            }
        ),
        platform_tools=_LOOP | {"write_note"},
    ),
)

SCIENTIFIC_AGENT_ROLES: Mapping[ScientificRoleName, ScientificRoleProfile] = MappingProxyType(
    {profile.name: profile for profile in _PROFILES}
)


# Names a module tool never takes, whichever module serves them: each has a reviewed meaning here.
_CORE_NAMES = frozenset(SCIENTIFIC_TOOLS).union(
    FORBIDDEN_ACTIONS, *(profile.allowed for profile in _PROFILES)
)


def role_profile(role: ScientificRoleName | str) -> ScientificRoleProfile:
    try:
        return SCIENTIFIC_AGENT_ROLES[ScientificRoleName(role)]
    except ValueError:
        raise ToolRefused("role_unknown", "No scientific agent role has that name.") from None


# -- identities ------------------------------------------------------------------------------


@dataclass(frozen=True)
class RoleRunContext:
    """Who acted and in which run tree, as the server recorded it.

    An agent run needs its principal, its run and the root of its tree. ``run_tree_ids`` adds any
    other known run of that tree (ancestors and descendants). ``outside_agent_run`` is the server's
    statement that the credential acted with no agent run at all, such as a lab's signing system;
    missing run ids never imply it.
    """

    principal_id: str | None
    run_id: str | None = None
    root_run_id: str | None = None
    run_tree_ids: Collection[str] = frozenset()
    outside_agent_run: bool = False

    def run_tree(self) -> frozenset[str] | None:
        """Every known run of the tree, empty outside an agent run, or None when it cannot be
        determined (an id is missing or malformed, or the facts contradict each other)."""
        others = self.run_tree_ids
        if not _is_record(others):
            return None
        if self.outside_agent_run is True:
            declared = self.run_id is not None or self.root_run_id is not None or len(others) > 0
            return None if declared else frozenset()
        found = (self.run_id, self.root_run_id, *others)
        if not all(isinstance(run, str) and _RUN_ID.fullmatch(run) for run in found):
            return None
        return frozenset(found)


def _principal(context: RoleRunContext) -> str | None:
    value = context.principal_id
    # Surrounding space would make one principal look like two.
    return value if isinstance(value, str) and value and value == value.strip() else None


def _identity(context: Any) -> tuple[str, frozenset[str]] | None:
    if not isinstance(context, RoleRunContext):
        return None
    principal, tree = _principal(context), context.run_tree()
    return None if principal is None or tree is None else (principal, tree)


def check_critic_separation(critic: RoleRunContext | None, designer: RoleRunContext | None) -> None:
    """Refuse a critic that shares a principal or any run with the designer it reviews.

    Both must be agent runs with a determinable identity."""
    ours, theirs = _identity(critic), _identity(designer)
    if ours is None or theirs is None or not ours[1] or not theirs[1]:
        raise ToolRefused(
            "critic_separation_undeterminable",
            "The principal and run tree of both the critic and the designer must be known.",
        )
    if ours[0] == theirs[0]:
        raise ToolRefused(
            "critic_is_designer", "A critic needs a principal separate from the designer's."
        )
    if ours[1] & theirs[1]:
        raise ToolRefused(
            "critic_in_designer_run_tree", "A critic never shares a run tree with the designer."
        )


def check_receipt_signer_allowed(
    signer: RoleRunContext | None,
    proposer: RoleRunContext | None,
    *,
    registered_signers: Collection[str] | None,
) -> None:
    """Refuse a receipt signed by the trial's proposer or by any run in the proposer's tree.

    ``registered_signers`` are the principals registered for the oracle, from the server's record;
    an empty collection says there are none. A missing or malformed record is refused, so a failed
    lookup never passes. Verifying the signature remains the receipt route's job.
    """
    ours, theirs = _identity(signer), _identity(proposer)
    if ours is None or theirs is None:
        raise ToolForbidden(
            "signer_identity_undeterminable",
            "The principal and run tree of both the signer and the proposer must be known.",
        )
    if ours[0] == theirs[0]:
        raise ToolForbidden("signer_is_proposer", "The proposer of a trial never signs for it.")
    if ours[1] & theirs[1]:
        raise ToolForbidden(
            "signer_in_proposer_run_tree", "No run in the proposer's tree signs for the trial."
        )
    if not _is_record(registered_signers) or not all(
        isinstance(principal, str) for principal in registered_signers
    ):
        raise ToolForbidden(
            "signer_registry_undeterminable", "The record of registered signers is not available."
        )
    if ours[0] not in registered_signers:
        raise ToolForbidden("signer_not_registered", "That signer is not registered.")


def check_trial_not_repeated(
    payload: Mapping[str, Any] | None, prior_fingerprints: Collection[str] | None
) -> None:
    """Refuse a draft with any item whose protocol was already requested for it.

    ``prior_fingerprints`` is the server's record of ``oracle_trial_fingerprints`` over earlier
    requests; an empty collection says there were none. A missing or malformed record is refused.
    """
    if not _is_record(prior_fingerprints) or not all(
        isinstance(p, str) and _FINGERPRINT.fullmatch(p) for p in prior_fingerprints
    ):
        raise ToolRefused(
            "trial_history_undeterminable", "The record of earlier trials is not available."
        )
    if not isinstance(payload, Mapping):
        raise ToolRefused("invalid_request", "Tool arguments must be a JSON object.")
    try:
        fingerprints = oracle_trial_fingerprints(payload)
    except ValidationError:
        # The error would repeat submitted values.
        raise ToolRefused("invalid_request", "That is not a complete oracle draft.") from None
    repeated = len(set(fingerprints) & set(prior_fingerprints))
    if repeated:
        raise ToolRefused(
            "trial_repeated", f"{repeated} of {len(fingerprints)} items were already requested."
        )


# -- toolsets --------------------------------------------------------------------------------


def _check_kind(profile: ScientificRoleProfile, entry: ManifestEntry) -> None:
    """What the live entry itself rules out, whoever declared it."""
    if entry.effect_class == "physical":
        raise ToolForbidden(
            "physical_effect_refused", f"{entry.name} has a physical effect; no role holds it."
        )
    if entry.permission == "owner":
        raise ToolForbidden("owner_only", f"{entry.name} is an owner tool; no role holds it.")
    if entry.permission == "decide_delegated":
        raise ToolForbidden(
            "role_cannot_approve", f"{entry.name} decides; no scientific role approves."
        )
    if entry.data_class_out in ("sealed", "mixed"):
        raise ToolRefused(
            "data_class_refused", f"{entry.name} can answer with sealed data; no role reads it."
        )
    run_control = (
        entry.name in _RUN_CONTROL and entry.method == "LOCAL" and entry.effect_class == "none"
    )
    reads = entry.permission == "read" and not entry.mutates and entry.effect_class == "none"
    if profile.read_only and not reads and not run_control:
        raise ToolRefused("role_read_only", f"The {profile.name} role only reads.")


def _is_platform(module: str) -> bool:
    return module == "platform" or module.startswith("platform.")


def _check_entry(profile: ScientificRoleProfile, entry: ManifestEntry) -> None:
    """A tool of the profile: its kind, the role's allowlist, then whose tool it really is."""
    _check_kind(profile, entry)
    if entry.name not in profile.allowed:
        raise ToolRefused(
            "tool_not_allowed", f"{entry.name} is not in the {profile.name} role's profile."
        )
    adapter = SCIENTIFIC_TOOLS.get(entry.name)
    owned = _is_platform(entry.module) if adapter is None else entry.module == SCIENTIFIC_MODULE
    if not owned:
        raise ToolRefused(
            "tool_origin_refused", f"{entry.name} is served by a module that does not own the name."
        )
    if adapter is not None:
        # Availability is the registry's to say; everything else is the contract.
        live = entry.model_copy(update={"available": True})
        if live.spec_sha256() != adapter.entry().spec_sha256():
            raise ToolRefused(
                "tool_contract_mismatch", f"{entry.name} differs from its declared contract."
            )


def _check_module_entry(profile: ScientificRoleProfile, entry: ManifestEntry) -> None:
    """A tool the host adds from a domain module: its kind, where it comes from, and that the module
    said what it sets in motion."""
    _check_kind(profile, entry)
    # The manifest loader reserves the same prefix for the platform.
    core = entry.module == SCIENTIFIC_MODULE or entry.module.lower().startswith("platform")
    if core or entry.name in _CORE_NAMES:
        raise ToolRefused(
            "tool_not_allowed", f"{entry.name} is not a domain module's tool; no host adds it."
        )
    # ``effect_class`` defaults to "none", which the kind check above cannot tell from a statement.
    if "effect_class" not in entry.model_fields_set:
        raise ToolRefused(
            "effect_class_undeclared", f"The manifest of {entry.name} does not declare its effect."
        )
    _check_module_route(entry)


def _refuse_route(entry: ManifestEntry) -> ToolRefused:
    return ToolRefused(
        "module_route_refused",
        f"{entry.name} declares a route that is not its own module's; no role holds it.",
    )


def _check_module_route(entry: ManifestEntry) -> None:
    """The part that needs no registry: a plain path, and no core scientific tool's route."""
    for path in (entry.path, *entry.aliases):
        if entry.method != "LOCAL" and not _PLAIN_PATH.fullmatch(path):
            raise _refuse_route(entry)
        for adapter in SCIENTIFIC_TOOLS.values():
            if adapter.method == entry.method and routes_overlap(path, adapter.path):
                raise _refuse_route(entry)


def _is_walked(other: ManifestEntry, entry: ManifestEntry) -> bool:
    """Whether ``other`` is only the platform's automatic listing of a mounted route, with the
    permission that ``entry`` declares."""
    return (
        other.module == "platform"
        and other.name.startswith("api.")
        and other.mcp_tool is None
        and not other.loop_callable
        and other.permission == entry.permission
        and other.data_class_out not in ("sealed", "mixed")
        and other.effect_class == "none"
    )


def _check_route_owner(
    profile: ScientificRoleProfile, registry: ToolRegistry, entry: ManifestEntry
) -> None:
    """No path or alias may reach a route of the platform or of another module.

    A served route is the module's own only if the host said so (``ToolRegistry(module_routes=)``);
    the manifest's word is what is being checked."""
    for path in (entry.path, *entry.aliases):
        served = registry.served_overlapping(entry.method, path)
        mounted = {route for route, _ in served}
        if any(owner != entry.module for _, owner in served):
            raise _refuse_route(entry)
        for other in registry.entries_overlapping(entry.method, path):
            if other.module != entry.module and not (
                other.path in mounted and _is_walked(other, entry)
            ):
                raise _refuse_route(entry)
        # A second name for one route does not soften what the module said of it under the first.
        for other in registry.entries_at(entry.method, path):
            if other.module == entry.module:
                _check_kind(profile, other)


def _tool_names(value: Any) -> frozenset[str]:
    """The names a host chose. A bare string would read as its characters, and an empty one as no
    names at all."""
    if isinstance(value, Iterable) and not isinstance(value, _TEXT):
        names = list(value)
        if all(isinstance(name, str) for name in names):
            return frozenset(names)
    raise ToolRefused("tool_names_invalid", "Name tools as a collection of strings.")


def build_role_toolset(
    registry: ToolRegistry,
    role: ScientificRoleName | str,
    *,
    parent_toolset: RunToolset | None = None,
    tools: Iterable[str] | None = None,
    module_tools: Iterable[str] = (),
    pinned_digest: str | None = None,
    run: RoleRunContext | None = None,
    reviews: RoleRunContext | None = None,
) -> RunToolset:
    """The role's digest-pinned toolset, all of it or a refusal: nothing is dropped silently.

    ``tools`` chooses names from the profile, for a registry that serves only some families or to
    add platform tools; by default it is every scientific tool of the profile. ``module_tools`` adds
    tools that a domain module registered; none is ever added unless named here.
    ``parent_toolset`` makes this a subtask's toolset, which only narrows the parent's, module tools
    included. ``pinned_digest`` is the digest a resumed run recorded. The critic also needs
    ``run``, its own identity, and ``reviews``, the identity of the designer it reviews.
    """
    profile = role_profile(role)
    if profile.separate_from_designer:
        check_critic_separation(run, reviews)
    names = profile.tools if tools is None else _tool_names(tools)
    for name in sorted(names):
        _check_entry(profile, registry.spec(name).entry)
    added = _tool_names(module_tools)
    for name in sorted(added):
        entry = registry.spec(name).entry
        _check_module_entry(profile, entry)
        _check_route_owner(profile, registry, entry)
    names |= added
    if parent_toolset is None:
        return RunToolset.build(registry, names, pinned_digest=pinned_digest)
    # The child copies the parent's entries, so they must still be the live ones.
    parent_toolset.verify(registry)
    child = parent_toolset.narrow(names)
    if pinned_digest is not None and pinned_digest != child.catalog_digest:
        raise ToolRefused(
            "catalog_digest_mismatch", "The live tool catalog differs from the run's pinned digest."
        )
    return child


def check_role_action(
    role: ScientificRoleName | str,
    action: str,
    *,
    toolset: RunToolset | None = None,
    payload: Mapping[str, Any] | None = None,
    prior_fingerprints: Collection[str] | None = None,
    run: RoleRunContext | None = None,
    reviews: RoleRunContext | None = None,
) -> None:
    """Whether a role may take one action: a tool name, or a name in ``FORBIDDEN_ACTIONS``.

    ``toolset`` is what the run actually holds; given, the tool must be in it. A domain module's
    tool is allowed only with the ``toolset`` that holds it, and is checked again here, except for
    who owns its route: only ``build_role_toolset`` has the registry that knows. The routes of the
    core scientific tools are compared here too.
    Every action of a critic needs ``run`` and ``reviews``, and an oracle draft needs ``payload``
    and ``prior_fingerprints``. Passing permits the call to be made; the arguments, budget and
    approval are still checked by ``validate_scientific_tool_call`` and the route.
    """
    profile = role_profile(role)
    if action in FORBIDDEN_ACTIONS:
        raise ToolForbidden("role_action_refused", f"Refused: {FORBIDDEN_ACTIONS[action]}.")
    adapter = SCIENTIFIC_TOOLS.get(action)
    if adapter is not None:
        _check_entry(profile, adapter.entry())
    elif action not in profile.allowed and toolset is None:
        raise ToolRefused("tool_not_allowed", f"That is not in the {profile.name} role's profile.")
    if toolset is not None:
        known = adapter is not None or action in profile.allowed
        check = _check_entry if known else _check_module_entry
        check(profile, toolset.resolve(action).entry)
    if profile.separate_from_designer:
        check_critic_separation(run, reviews)
    if action == ORACLE_DRAFT_TOOL:
        check_trial_not_repeated(payload, prior_fingerprints)
