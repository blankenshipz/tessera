"""The idempotency bridge of MCP calls, and the frozen route and refusal-code contract.

Implements §4.2, §4.3 (codes) and §5.3 of the MCP connector hub specification as pure values and
functions: no I/O, no database, no network.

Part A is the lifecycle of one external call. ``transition`` answers one recorded event with the
next state and the single action the caller may take. Only an action in ``SENDING_ACTIONS`` lets
the broker send, and an unknown mode, state or event never yields one. A returned action is not
evidence that anything ran, and before each send the caller still evaluates the grant, taint and
approval again (§4.2 point 2).

Part B is what the gated streams build against. Changing a route, an access rule or a code is a
contract change: raise ``CONTRACT_VERSION`` with it.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any, TypeVar

from . import mcp_effects as fx
from . import mcp_grant_rules as grants
from . import mcp_taint_rules as taint
from .mcp_effects import ConnectorKind, parse_connector_kind

ALREADY_COMMITTED = "already_committed"
APPROVAL_DENIED = "approval_denied"
APPROVAL_EXPIRED = "approval_expired"
CUSTODY_UNAVAILABLE = "custody_unavailable"
IDEMPOTENCY_KEY_REUSED = "idempotency_key_reused"
INVALID_TRANSITION = "invalid_transition"
NAME_CONFLICTS_SEALED_POLICY = "name_conflicts_sealed_policy"
OUTCOME_UNKNOWN_NEEDS_OWNER = "outcome_unknown_needs_owner"
TOOL_CALL_UNCERTAIN = "tool_call_uncertain"

# The entry of ``ALWAYS_HUMAN_ADDITIONS`` that covers an owner's answer to a parked call.
OWNER_RESOLUTION_CHANGE = "outcome_unknown_resolution"


# == Part A: the call lifecycle (§4.2) =======================================================


class IdempotencyMode(StrEnum):
    """What the upstream tool offers against a repeated call."""

    NATIVE = "native"  # it accepts an idempotency key
    MARKER_RECONCILE = "marker_reconcile"  # a read-only probe can find the call's marker
    NONE = "none"


class CallState(StrEnum):
    NEW = "new"
    PREVIEWED = "previewed"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    INTENT_RECORDED = "intent_recorded"
    SENT = "sent"
    OUTCOME_UNKNOWN = "outcome_unknown"
    RESEND_ALLOWED = "resend_allowed"
    RESENT = "resent"  # sent again after an uncertain send
    PARKED = "parked"  # the outcome is unknown and only the owner can settle it
    SUCCEEDED = "succeeded"
    FAILED_DEFINITE = "failed_definite"
    REFUSED = "refused"


class CallEvent(StrEnum):
    PREVIEW_PASSED = "preview_passed"
    PREVIEW_NEEDS_APPROVAL = "preview_needs_approval"
    PREVIEW_REFUSED = "preview_refused"
    APPROVAL_GRANTED = "approval_granted"
    APPROVAL_DENIED = "approval_denied"
    APPROVAL_EXPIRED = "approval_expired"
    INTENT_INSERTED = "intent_inserted"  # the unique (project_id, idempotency_key) row
    RECHECK_REFUSED = "recheck_refused"  # the check immediately before a send
    SEND_STARTED = "send_started"  # recorded before the first byte leaves
    RESULT_SUCCEEDED = "result_succeeded"
    RESULT_FAILED = "result_failed"  # the upstream definitely refused this send
    SEND_UNCERTAIN = "send_uncertain"  # timeout, dropped connection, or a lost process
    PROBE_FOUND = "probe_found"
    PROBE_ABSENT = "probe_absent"  # provably absent, not merely unseen
    PROBE_INCONCLUSIVE = "probe_inconclusive"  # including a probe that failed
    RECOVERY_ABANDONED = "recovery_abandoned"
    OWNER_MARKED_DONE = "owner_marked_done"
    OWNER_MARKED_FAILED = "owner_marked_failed"
    OWNER_RETRY = "owner_retry"
    REPLAY = "replay"  # the same key and the same arguments again
    REPLAY_MISMATCH = "replay_mismatch"  # the same key with other arguments


class CallAction(StrEnum):
    """The one thing the caller does next."""

    RECORD_INTENT = "record_intent"
    REQUEST_APPROVAL = "request_approval"
    SEND = "send"
    RESEND_SAME_KEY = "resend_same_key"
    AWAIT_OUTCOME = "await_outcome"
    RUN_PROBE = "run_probe"
    PARK_FOR_OWNER = "park_for_owner"
    RECORD_OUTCOME = "record_outcome"
    RETURN_RECORDED = "return_recorded"
    REPORT_UNCERTAIN = "report_uncertain"
    HOLD = "hold"  # nothing: the input was refused and the state is unchanged


SENDING_ACTIONS = frozenset({CallAction.SEND, CallAction.RESEND_SAME_KEY})
TERMINAL_STATES = frozenset({CallState.SUCCEEDED, CallState.FAILED_DEFINITE, CallState.REFUSED})
# An intent exists and no outcome is known, so the call may have reached the upstream.
UNCERTAIN_STATES = frozenset(
    {
        CallState.INTENT_RECORDED,
        CallState.SENT,
        CallState.OUTCOME_UNKNOWN,
        CallState.RESEND_ALLOWED,
        CallState.RESENT,
        CallState.PARKED,
    }
)
OWNER_EVENTS = frozenset(
    {CallEvent.OWNER_MARKED_DONE, CallEvent.OWNER_MARKED_FAILED, CallEvent.OWNER_RETRY}
)


@dataclass(frozen=True)
class Transition:
    """``state`` is ``None`` only when the supplied state was unreadable. ``code`` is for the run
    and the ledger; the model is given ``model_code`` instead."""

    state: CallState | None
    action: CallAction
    code: str | None = None

    @property
    def may_send(self) -> bool:
        return self.action in SENDING_ACTIONS

    @property
    def model_code(self) -> str | None:
        """While the outcome is unknown the model hears exactly that, never success or failure."""
        if self.state is None or self.state in UNCERTAIN_STATES:
            return TOOL_CALL_UNCERTAIN
        return self.code


_S, _E, _A, _M = CallState, CallEvent, CallAction, IdempotencyMode
_PARK = Transition(_S.PARKED, _A.PARK_FOR_OWNER, OUTCOME_UNKNOWN_NEEDS_OWNER)
_SUCCEEDED = Transition(_S.SUCCEEDED, _A.RECORD_OUTCOME)
_FAILED = Transition(_S.FAILED_DEFINITE, _A.RECORD_OUTCOME)
# The code is the one the grant, taint or policy decision gave.
_REFUSED = Transition(_S.REFUSED, _A.RECORD_OUTCOME)
_RESEND = Transition(_S.RESEND_ALLOWED, _A.RESEND_SAME_KEY)

_AFTER_UNCERTAIN_SEND = {
    _M.NATIVE: Transition(_S.OUTCOME_UNKNOWN, _A.RESEND_SAME_KEY, TOOL_CALL_UNCERTAIN),
    _M.MARKER_RECONCILE: Transition(_S.OUTCOME_UNKNOWN, _A.RUN_PROBE, TOOL_CALL_UNCERTAIN),
    _M.NONE: _PARK,
}


def _steps(mode: IdempotencyMode) -> dict[tuple[CallState, CallEvent], Transition]:
    uncertain = _AFTER_UNCERTAIN_SEND[mode]
    steps = {
        (_S.NEW, _E.PREVIEW_PASSED): Transition(_S.PREVIEWED, _A.RECORD_INTENT),
        (_S.NEW, _E.PREVIEW_NEEDS_APPROVAL): Transition(
            _S.AWAITING_APPROVAL, _A.REQUEST_APPROVAL, grants.APPROVAL_REQUIRED
        ),
        (_S.NEW, _E.PREVIEW_REFUSED): _REFUSED,
        (_S.AWAITING_APPROVAL, _E.APPROVAL_GRANTED): Transition(_S.APPROVED, _A.RECORD_INTENT),
        (_S.AWAITING_APPROVAL, _E.APPROVAL_DENIED): Transition(
            _S.REFUSED, _A.RECORD_OUTCOME, APPROVAL_DENIED
        ),
        (_S.AWAITING_APPROVAL, _E.APPROVAL_EXPIRED): Transition(
            _S.REFUSED, _A.RECORD_OUTCOME, APPROVAL_EXPIRED
        ),
        (_S.APPROVED, _E.APPROVAL_EXPIRED): Transition(
            _S.REFUSED, _A.RECORD_OUTCOME, APPROVAL_EXPIRED
        ),
        (_S.PREVIEWED, _E.INTENT_INSERTED): Transition(_S.INTENT_RECORDED, _A.SEND),
        (_S.APPROVED, _E.INTENT_INSERTED): Transition(_S.INTENT_RECORDED, _A.SEND),
        (_S.PREVIEWED, _E.RECHECK_REFUSED): _REFUSED,
        (_S.APPROVED, _E.RECHECK_REFUSED): _REFUSED,
        (_S.INTENT_RECORDED, _E.RECHECK_REFUSED): _REFUSED,
        (_S.INTENT_RECORDED, _E.SEND_STARTED): Transition(_S.SENT, _A.AWAIT_OUTCOME),
        # A process lost here may have sent without recording it.
        (_S.INTENT_RECORDED, _E.SEND_UNCERTAIN): uncertain,
        (_S.SENT, _E.RESULT_SUCCEEDED): _SUCCEEDED,
        (_S.SENT, _E.RESULT_FAILED): _FAILED,
        (_S.SENT, _E.SEND_UNCERTAIN): uncertain,
        (_S.OUTCOME_UNKNOWN, _E.RECOVERY_ABANDONED): _PARK,
        (_S.RESEND_ALLOWED, _E.SEND_STARTED): Transition(_S.RESENT, _A.AWAIT_OUTCOME),
        (_S.RESEND_ALLOWED, _E.SEND_UNCERTAIN): uncertain,
        (_S.RESEND_ALLOWED, _E.RECOVERY_ABANDONED): _PARK,
        # Refusing to send again says nothing about the send before.
        (_S.RESEND_ALLOWED, _E.RECHECK_REFUSED): _PARK,
        (_S.RESENT, _E.RESULT_SUCCEEDED): _SUCCEEDED,
        # Nor does an upstream refusal of the second send: the first may have taken effect.
        (_S.RESENT, _E.RESULT_FAILED): uncertain,
        (_S.RESENT, _E.SEND_UNCERTAIN): uncertain,
        (_S.PARKED, _E.OWNER_MARKED_DONE): _SUCCEEDED,
        (_S.PARKED, _E.OWNER_MARKED_FAILED): _FAILED,
        (_S.PARKED, _E.OWNER_RETRY): _RESEND,
        (_S.SUCCEEDED, _E.REPLAY): Transition(_S.SUCCEEDED, _A.RETURN_RECORDED, ALREADY_COMMITTED),
        (_S.FAILED_DEFINITE, _E.REPLAY): Transition(
            _S.FAILED_DEFINITE, _A.RETURN_RECORDED, ALREADY_COMMITTED
        ),
        (_S.REFUSED, _E.REPLAY): Transition(_S.REFUSED, _A.RETURN_RECORDED),
    }
    for state in UNCERTAIN_STATES:
        code = OUTCOME_UNKNOWN_NEEDS_OWNER if state is _S.PARKED else TOOL_CALL_UNCERTAIN
        steps[state, _E.REPLAY] = Transition(state, _A.REPORT_UNCERTAIN, code)
    for state in UNCERTAIN_STATES | TERMINAL_STATES:
        steps[state, _E.REPLAY_MISMATCH] = Transition(state, _A.HOLD, IDEMPOTENCY_KEY_REUSED)
    if mode is _M.NATIVE:
        steps[_S.OUTCOME_UNKNOWN, _E.SEND_STARTED] = Transition(_S.RESENT, _A.AWAIT_OUTCOME)
        steps[_S.OUTCOME_UNKNOWN, _E.RECHECK_REFUSED] = _PARK
    elif mode is _M.MARKER_RECONCILE:
        steps[_S.OUTCOME_UNKNOWN, _E.PROBE_FOUND] = _SUCCEEDED
        steps[_S.OUTCOME_UNKNOWN, _E.PROBE_ABSENT] = _RESEND
        steps[_S.OUTCOME_UNKNOWN, _E.PROBE_INCONCLUSIVE] = _PARK
    return steps


# Every legal transition. Anything not listed is refused.
LEGAL_TRANSITIONS: Mapping[tuple[IdempotencyMode, CallState, CallEvent], Transition] = (
    MappingProxyType(
        {
            (mode, state, event): step
            for mode in IdempotencyMode
            for (state, event), step in _steps(mode).items()
        }
    )
)

_T = TypeVar("_T", bound=StrEnum)


def _parse(kind: type[_T], value: Any) -> _T | None:
    if not isinstance(value, str):
        return None
    try:
        return kind(value)
    except ValueError:
        return None


def parse_idempotency_mode(value: Any) -> IdempotencyMode | None:
    return _parse(IdempotencyMode, value)


def recorded_mode(connector_kind: Any, recorded: Any) -> IdempotencyMode | None:
    """The mode of a tool; ``None`` (refuse) if it cannot be read.

    A custom connector is ``none`` unless the owner recorded otherwise. A catalog tool always has
    a recorded mode, so a missing one is a damaged record.
    """
    kind = parse_connector_kind(connector_kind)
    if kind is ConnectorKind.CUSTOM and recorded is None:
        return IdempotencyMode.NONE
    return None if kind is None else parse_idempotency_mode(recorded)


def transition(
    mode: Any, state: Any, event: Any, *, actor_kind: Any = None, actor_is_owner: Any = None
) -> Transition:
    """The next state and action for one event of a call.

    ``REPLAY`` is applied to the state of the call already recorded under the key, which is also
    what a violated unique ``(project_id, idempotency_key)`` constraint leads to. ``actor_kind``
    and ``actor_is_owner`` describe the authenticated principal of an owner event and are ignored
    for any other: no level, grant or delegation resolves an unknown outcome (§4.3).
    """
    found_mode = parse_idempotency_mode(mode)
    found_state, found_event = _parse(CallState, state), _parse(CallEvent, event)
    if found_state is None or found_event is None:
        return Transition(found_state, CallAction.HOLD, fx.INVALID_RECORD)
    # With an unreadable mode a call that may have been sent still has to be settled, so it gets
    # the strictest mode; nothing may be sent under it.
    step = LEGAL_TRANSITIONS.get((found_mode or IdempotencyMode.NONE, found_state, found_event))
    if found_mode is None and (
        found_state not in UNCERTAIN_STATES
        or step is None
        or step.may_send
        or found_event is CallEvent.SEND_STARTED
    ):
        return Transition(found_state, CallAction.HOLD, fx.INVALID_RECORD)
    if step is None:
        return Transition(found_state, CallAction.HOLD, INVALID_TRANSITION)
    if found_event in OWNER_EVENTS:
        refusal = grants.authority_change_refusal(OWNER_RESOLUTION_CHANGE, actor_kind)
        if refusal is None and actor_is_owner is not True:
            refusal = grants.OWNER_ONLY
        if refusal is not None:
            return Transition(found_state, CallAction.HOLD, refusal)
    return step


def reconcile_marker(project_id: str, idempotency_key: str) -> str:
    """The marker a ``marker_reconcile`` call carries and its probe looks for.

    A digest, because the marker is visible upstream and the key and project need not be. Keys are
    unique per project, so the project is part of it.
    """
    if not taint.valid_identifier(project_id):
        raise ValueError("invalid project_id")
    if not isinstance(idempotency_key, str) or not idempotency_key:
        raise ValueError("invalid idempotency_key")
    digest = hashlib.sha256(f"{project_id}\0{idempotency_key}".encode()).hexdigest()
    return f"tessera-{digest[:32]}"


# == Part B: the frozen contract =============================================================

CONTRACT_VERSION = "mcp-hub-contract/1"


class RouteAccess(StrEnum):
    """The access column of §5.3."""

    OWNER = "owner"
    OWNER_HUMAN = "owner_human"
    OWNER_OR_CONNECTION_PERSON = "owner_or_connection_person"
    HUMAN_FLOW_OWNER = "human_flow_owner"
    UNAUTHENTICATED_STATE_BOUND = "unauthenticated_state_bound"
    # Owner; the delegator for a personal connection. Creating or revoking a grant is also
    # human-only (§3.3), as is deciding an approval (§3.4).
    OWNER_OR_PERSONAL_DELEGATOR = "owner_or_personal_delegator"
    OWNER_OR_REQUIRED_DELEGATOR = "owner_or_required_delegator"


@dataclass(frozen=True)
class Route:
    method: str
    path: str
    access: RouteAccess


_R = RouteAccess
ROUTES: tuple[Route, ...] = (
    Route("GET", "/mcp-connectors", _R.OWNER),
    Route("GET", "/mcp-connectors/{connector}", _R.OWNER),
    Route("POST", "/mcp-connectors", _R.OWNER_HUMAN),
    Route("POST", "/mcp-connectors/{connector}/admit", _R.OWNER_HUMAN),
    Route("POST", "/mcp-connectors/{connector}/revoke", _R.OWNER_HUMAN),
    Route("POST", "/mcp-connectors/{connector}/test", _R.OWNER_HUMAN),
    Route("GET", "/mcp-connectors/{connector}/snapshots", _R.OWNER_HUMAN),
    Route("POST", "/mcp-connectors/{connector}/snapshots/{snapshot}/review", _R.OWNER_HUMAN),
    Route("PUT", "/mcp-connectors/{connector}/tool-policy", _R.OWNER_HUMAN),
    Route("GET", "/mcp-connections", _R.OWNER_OR_CONNECTION_PERSON),
    Route("POST", "/mcp-connections", _R.OWNER_HUMAN),
    Route("POST", "/mcp-connections/{connection}/confirm", _R.OWNER_HUMAN),
    Route("POST", "/mcp-connections/{connection}/revoke", _R.OWNER_OR_CONNECTION_PERSON),
    Route("POST", "/mcp-connectors/{connector}/oauth/start", _R.HUMAN_FLOW_OWNER),
    Route("POST", "/mcp-oauth-flows/{flow}/confirm", _R.HUMAN_FLOW_OWNER),
    Route("GET", "/mcp-oauth/callback", _R.UNAUTHENTICATED_STATE_BOUND),
    Route("GET", "/projects/{id}/mcp-grants", _R.OWNER_OR_PERSONAL_DELEGATOR),
    Route("POST", "/projects/{id}/mcp-grants", _R.OWNER_OR_PERSONAL_DELEGATOR),
    Route("POST", "/projects/{id}/mcp-grants/{grant}/revoke", _R.OWNER_OR_PERSONAL_DELEGATOR),
    Route("GET", "/projects/{id}/agent-tool-approvals", _R.OWNER_OR_REQUIRED_DELEGATOR),
    Route(
        "POST",
        "/projects/{id}/agent-tool-approvals/{approval}/decide",
        _R.OWNER_OR_REQUIRED_DELEGATOR,
    ),
    Route("GET", "/projects/{id}/mcp-calls", _R.OWNER),
)

_LITERAL_SEGMENT = re.compile(r"[a-z][a-z-]*")
_PARAMETER_SEGMENT = re.compile(r"\{[a-z][a-z_]*\}")
_FORBIDDEN_IN_SEGMENT = ("credential", "enrollment")
_METHODS = ("GET", "POST", "PUT")
# Path segments Mobile may not reach, from ``mobile/test/api/contract.test.ts`` ("reaches no
# credential, enrollment, administration-decision or Trading write route"). A test compares them.
MOBILE_FORBIDDEN_READ_SEGMENTS = ("credentials", "enrollment")
MOBILE_FORBIDDEN_COMMAND_SEGMENTS = (
    "credentials",
    "enrollment",
    "admin",
    "modules",
    "experiment-definitions",
    "trading",
)
# The only Mobile commands exempt from the segments above: an owner choosing a project's modules.
# They are whole routes, not a prefix. No MCP route is exempt, so ``route_problems`` ignores them.
MOBILE_PROJECT_MODULE_COMMANDS = (
    "POST /projects/{project_id}/modules/{module_id}/activate",
    "DELETE /projects/{project_id}/modules/{module_id}",
)


def route_problems(method: Any, path: Any) -> tuple[str, ...]:
    """Why a route breaks the segment rules of §5.3; empty when it does not."""
    if method not in _METHODS:
        return ("the method is not GET, POST or PUT",)
    if not isinstance(path, str) or not path.startswith("/"):
        return ("the path does not start with a slash",)
    mobile = (
        MOBILE_FORBIDDEN_READ_SEGMENTS if method == "GET" else MOBILE_FORBIDDEN_COMMAND_SEGMENTS
    )
    problems = []
    for segment in path[1:].split("/"):
        if any(word in segment for word in _FORBIDDEN_IN_SEGMENT):
            problems.append(f"segment {segment!r} contains a forbidden word")
        if _PARAMETER_SEGMENT.fullmatch(segment):
            continue
        if not _LITERAL_SEGMENT.fullmatch(segment):
            problems.append(f"segment {segment!r} is not lower-case letters and hyphens")
        if segment in mobile:
            problems.append(f"segment {segment!r} is forbidden to Mobile")
    return tuple(problems)


@dataclass(frozen=True)
class RefusalCode:
    """``escalates``: the refusal is handed to a person instead of ending as an error."""

    code: str
    meaning: str
    escalates: bool = False


REFUSAL_REGISTRY: tuple[RefusalCode, ...] = (
    # Records, connectors and tool policy
    RefusalCode(fx.INVALID_RECORD, "A recorded fact is missing, unknown or malformed."),
    RefusalCode(fx.CONNECTOR_NOT_ACTIVE, "The connector is a draft, only admitted, or revoked."),
    RefusalCode(fx.CONNECTOR_DEGRADED, "The connector is degraded, so only reads are allowed."),
    RefusalCode(
        fx.CONNECTOR_QUARANTINED, "The connector or tool changed and awaits human review.", True
    ),
    RefusalCode(fx.HUMAN_REQUIRED, "Only a person may do this; an agent never can."),
    RefusalCode(fx.BELOW_CATALOG_FLOOR, "The effect class is lower than the catalog allows."),
    RefusalCode(
        fx.STRUCTURAL_LIMIT_REQUIRED,
        "A generic tool is lowered only as far as its credential itself is limited.",
    ),
    RefusalCode(
        NAME_CONFLICTS_SEALED_POLICY,
        "The tool's name matches the sealed policy; it is held until the owner sets an alias.",
    ),
    RefusalCode(CUSTODY_UNAVAILABLE, "This host has no secret custody, so nothing can connect."),
    # Taint
    RefusalCode(taint.TAINTED_RUN, "The run read untrusted or private external content.", True),
    RefusalCode(taint.MEMORY_WRITE_TAINTED, "A tainted run may not write memory."),
    RefusalCode(
        taint.DATA_CLASS_REFUSED, "The destination does not admit this result's data class."
    ),
    # Grants and approvals
    RefusalCode(grants.APPROVAL_REQUIRED, "A person must approve this exact call first.", True),
    RefusalCode(APPROVAL_DENIED, "The approver denied this call."),
    RefusalCode(APPROVAL_EXPIRED, "The approval was not given or not used in time."),
    RefusalCode(grants.NO_GRANT, "No grant covers this call."),
    RefusalCode(grants.GRANT_INVALID, "The grant's recorded terms are not valid."),
    RefusalCode(grants.GRANT_REVOKED, "The grant was revoked."),
    RefusalCode(grants.GRANT_EXPIRED, "The grant has expired."),
    RefusalCode(grants.GRANT_MISMATCH, "The grant is for another agent, project or connection."),
    RefusalCode(grants.GRANT_QUOTA_EXCEEDED, "The grant's daily call quota is used up."),
    RefusalCode(grants.TOOL_NOT_ALLOWED, "The tool is disabled, not pinned or not granted."),
    RefusalCode(grants.CONNECTION_NOT_ACTIVE, "The connection is not active."),
    RefusalCode(grants.CONNECTION_SECRET_UNHEALTHY, "The connection's secret is not healthy."),
    RefusalCode(grants.MCP_SCOPE_REQUIRED, "The agent does not hold the mcp_tools scope."),
    RefusalCode(
        grants.AGENT_DESTINATION_MISMATCH, "The agent called from another model destination."
    ),
    RefusalCode(grants.EFFECT_ABOVE_CEILING, "The tool's effect is above a recorded ceiling."),
    RefusalCode(
        grants.DELEGATOR_MISMATCH,
        "The run is not on behalf of the person whose connection it would use.",
        True,
    ),
    RefusalCode(
        grants.DELEGATOR_ACCESS_LOST, "The connection's person no longer has project access."
    ),
    RefusalCode(
        grants.UNATTENDED_NOT_GRANTED, "The grant does not allow this without a person present."
    ),
    RefusalCode(grants.SUBTASK_NOT_NARROWER, "A subtask may not exceed its parent."),
    RefusalCode(grants.SUBTASK_USER_DELEGATED, "A subtask never uses a personal connection."),
    RefusalCode(
        grants.USER_DELEGATED_UNAVAILABLE, "Personal connections are not available for this call."
    ),
    RefusalCode(grants.APPROVER_NOT_DELEGATOR, "Only the connection's person may approve this."),
    RefusalCode(grants.OWNER_ONLY, "Only an owner may do this."),
    # Escalations already in ``tool_registry.ESCALATION_CODES``
    RefusalCode(grants.SELF_APPROVAL, "An agent may not approve its own call.", True),
    RefusalCode(
        grants.SELF_APPROVAL_UNDETERMINABLE, "Whether this is self-approval is unknown.", True
    ),
    # Run guards
    RefusalCode(grants.KILLED, "The kill switch is on."),
    RefusalCode(grants.RUN_STOPPED, "The run was stopped."),
    RefusalCode(grants.RUN_PAUSED, "The run is paused."),
    RefusalCode(grants.BUDGET_EXCEEDED, "The run's budget is used up."),
    # Call lifecycle
    RefusalCode(ALREADY_COMMITTED, "This key already ran; the first recorded result is returned."),
    RefusalCode(IDEMPOTENCY_KEY_REUSED, "This key was already used with other arguments."),
    RefusalCode(INVALID_TRANSITION, "The event is not possible in the call's recorded state."),
    RefusalCode(TOOL_CALL_UNCERTAIN, "The call may or may not have taken effect."),
    RefusalCode(
        OUTCOME_UNKNOWN_NEEDS_OWNER, "The owner must mark this call done, failed or retry.", True
    ),
)

REFUSAL_CODES: Mapping[str, RefusalCode] = MappingProxyType(
    {entry.code: entry for entry in REFUSAL_REGISTRY}
)
MCP_ESCALATION_CODES = frozenset(entry.code for entry in REFUSAL_REGISTRY if entry.escalates)
