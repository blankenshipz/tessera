"""May this agent make this MCP call? Pure evaluation of recorded facts.

Implements §3.2 to §3.4 of the MCP connector hub specification. ``evaluate_call`` checks every row
of both §3.2 tables over records the control plane supplies, and answers allow, require approval
or refuse. Absence is never permission: a missing, unknown or malformed fact is refused.

The caller resolves the connection from the grant and the project, agent and on-behalf-of person
from server-verified run identity. ``CallFacts`` has no field for anything a model named, so a
connection or project in the tool's arguments cannot reach a decision.

An allowed or approved decision is not evidence that a call ran, and it holds only for the facts
it was given: the caller evaluates again immediately before sending.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from .mcp_effects import (
    ALWAYS_HUMAN_ADDITIONS,
    BELOW_CATALOG_FLOOR,
    CONNECTOR_DEGRADED,
    CONNECTOR_NOT_ACTIVE,
    CONNECTOR_QUARANTINED,
    HUMAN_REQUIRED,
    INVALID_RECORD,
    STRUCTURAL_LIMIT_REQUIRED,
    ApproverKind,
    ConnectionState,
    ConnectorKind,
    EffectClass,
    InvolvementLevel,
    Outcome,
    PrincipalKind,
    connector_state_refusal,
    effective_involvement,
    lowest_effect_class,
    parse_connection_state,
    parse_connector_kind,
    parse_connector_state,
    parse_effect_class,
    parse_principal_kind,
)
from .mcp_taint_rules import (
    DATA_CLASS_REFUSED,
    MEMORY_WRITE_TAINTED,
    TAINTED_RUN,
    approval_by,
    data_class_refusal,
    inherit_labels,
    involvement_ruling,
    result_data_class,
    strictest,
    taint_approval_rules,
    taint_sources,
    valid_identifier,
)

# Refusal codes decided here. The names the specification or the platform already uses are kept.
APPROVAL_REQUIRED = "approval_required"
NO_GRANT = "no_grant"
GRANT_INVALID = "grant_invalid"
GRANT_REVOKED = "grant_revoked"
GRANT_EXPIRED = "grant_expired"
GRANT_MISMATCH = "grant_mismatch"
GRANT_QUOTA_EXCEEDED = "grant_quota_exceeded"
TOOL_NOT_ALLOWED = "tool_not_allowed"
CONNECTION_NOT_ACTIVE = "connection_not_active"
CONNECTION_SECRET_UNHEALTHY = "connection_secret_unhealthy"
MCP_SCOPE_REQUIRED = "mcp_scope_required"
AGENT_DESTINATION_MISMATCH = "agent_destination_mismatch"
EFFECT_ABOVE_CEILING = "effect_above_ceiling"
DELEGATOR_MISMATCH = "delegator_mismatch"
DELEGATOR_ACCESS_LOST = "delegator_access_lost"
UNATTENDED_NOT_GRANTED = "unattended_not_granted"
SUBTASK_NOT_NARROWER = "subtask_not_narrower"
SUBTASK_USER_DELEGATED = "subtask_user_delegated"
USER_DELEGATED_UNAVAILABLE = "user_delegated_unavailable"
KILLED = "killed"
RUN_STOPPED = "run_stopped"
RUN_PAUSED = "run_paused"
BUDGET_EXCEEDED = "budget_exceeded"
APPROVER_NOT_DELEGATOR = "approver_not_delegator"
OWNER_ONLY = "owner_only"
SELF_APPROVAL = "self_approval"
SELF_APPROVAL_UNDETERMINABLE = "self_approval_undeterminable"

REFUSAL_CODES = frozenset(
    {
        INVALID_RECORD,
        CONNECTOR_NOT_ACTIVE,
        CONNECTOR_DEGRADED,
        CONNECTOR_QUARANTINED,
        HUMAN_REQUIRED,
        BELOW_CATALOG_FLOOR,
        STRUCTURAL_LIMIT_REQUIRED,
        TAINTED_RUN,
        MEMORY_WRITE_TAINTED,
        DATA_CLASS_REFUSED,
        APPROVAL_REQUIRED,
        NO_GRANT,
        GRANT_INVALID,
        GRANT_REVOKED,
        GRANT_EXPIRED,
        GRANT_MISMATCH,
        GRANT_QUOTA_EXCEEDED,
        TOOL_NOT_ALLOWED,
        CONNECTION_NOT_ACTIVE,
        CONNECTION_SECRET_UNHEALTHY,
        MCP_SCOPE_REQUIRED,
        AGENT_DESTINATION_MISMATCH,
        EFFECT_ABOVE_CEILING,
        DELEGATOR_MISMATCH,
        DELEGATOR_ACCESS_LOST,
        UNATTENDED_NOT_GRANTED,
        SUBTASK_NOT_NARROWER,
        SUBTASK_USER_DELEGATED,
        USER_DELEGATED_UNAVAILABLE,
        KILLED,
        RUN_STOPPED,
        RUN_PAUSED,
        BUDGET_EXCEEDED,
        APPROVER_NOT_DELEGATOR,
        OWNER_ONLY,
        SELF_APPROVAL,
        SELF_APPROVAL_UNDETERMINABLE,
    }
)

MCP_SCOPE = "mcp_tools"
# Equal to ``delegation_terms.MAX_DELEGATION_DAYS`` (§3.3); a test keeps them equal.
MAX_USER_GRANT_DAYS = 30
# ``credential_health`` states a secret may be used in. ``unknown`` is not healthy here.
HEALTHY_SECRET_STATES = frozenset({"ok", "warning"})
# Said explicitly by a run outside any campaign. ``None`` means the level was not read: refused.
NO_CAMPAIGN = "no_campaign"
EXPOSED_NAME = re.compile(r"mcp_[a-z0-9_]{1,60}")
TOOL_CLASS = re.compile(r"[a-z][a-z0-9_]{1,63}")


class WakeSource(StrEnum):
    """What woke the run, set by the server. Only ``human`` has a person on whose behalf."""

    HUMAN = "human"
    SCHEDULE = "schedule"
    CAMPAIGN = "campaign"


class ApprovalRule(StrEnum):
    DEFAULT = "default"
    OWNER_RELAXED = "owner_relaxed"


# -- supplied records ------------------------------------------------------------------------


@dataclass(frozen=True)
class Guards:
    """The run's stop conditions. Each must be exactly ``False`` to pass."""

    killed: bool
    stopped: bool
    paused: bool
    over_budget: bool


@dataclass(frozen=True)
class ParentAuthority:
    """What the parent of a subtask may do; the subtask never exceeds it."""

    pinned_tools: frozenset[str]
    max_effect_class: str
    involvement: str
    taint_labels: frozenset[str]


@dataclass(frozen=True)
class RunFacts:
    org_id: str
    project_id: str
    agent_principal_id: str
    agent_scopes: frozenset[str]
    presented_destination: str
    enrolled_destination: str
    destination_data_classes: frozenset[str]
    pinned_tools: frozenset[str]
    wake_source: str
    on_behalf_of_principal_id: str | None
    project_involvement: str
    campaign_involvement: str  # a level, or ``NO_CAMPAIGN``
    agent_involvement: str
    taint_labels: frozenset[str]
    guards: Guards
    subtask_depth: int = 0
    parent: ParentAuthority | None = None


@dataclass(frozen=True)
class Grant:
    """The immutable terms of ``mcp_grants`` plus its status (§3.3). Exactly one of
    ``tool_names`` and ``tool_class`` selects the tools."""

    grant_id: str
    org_id: str
    project_id: str
    agent_principal_id: str
    connection_id: str
    connector_id: str
    tool_names: frozenset[str] | None
    tool_class: str | None
    max_effect_class: str
    allow_unattended: bool
    max_calls_per_day: int
    delegating_user_id: str | None
    granted_by: str
    granted_at: datetime
    expires_at: datetime
    status: str


@dataclass(frozen=True)
class Connection:
    """``structural_effect_limit`` is the strongest effect class this connection's own credential
    is verified to allow: ``read_only`` for a role that can only read. ``None`` records that the
    credential was checked and has no such limit. The field has no default, so a limit that was
    not read must never be passed as ``None``. It says nothing about another connection (§4.1)."""

    connection_id: str
    connector_id: str
    org_id: str
    principal_kind: str
    owner_principal_id: str | None
    state: str
    secret_health: str
    structural_effect_limit: str | None


@dataclass(frozen=True)
class Connector:
    connector_id: str
    org_id: str
    kind: str
    state: str
    max_effect_class: str


@dataclass(frozen=True)
class ToolPolicy:
    """One policy serves every connection of its connector. For a ``generic`` tool, such as one
    that runs any SQL, a lowered ``effect_class`` therefore holds on a connection only down to
    its ``structural_effect_limit``."""

    connector_id: str
    exposed_name: str
    tool_class: str | None
    effect_class: str
    generic: bool
    catalog_floor: str | None  # required for a catalog connector, ``None`` for a custom one
    max_effect_class: str
    approval_rule: str
    data_class_out: str
    enabled: bool
    quarantined: bool


@dataclass(frozen=True)
class CallFacts:
    """Everything one decision reads. ``delegator_has_access`` is the live check that the person
    is still enrolled with access to the project (§3.4); it is ``None`` for a service account."""

    now: datetime
    tool_name: str
    run: RunFacts
    grant: Grant | None
    connection: Connection
    connector: Connector
    tool: ToolPolicy
    calls_today: int
    delegator_has_access: bool | None


@dataclass(frozen=True)
class EffectiveCeiling:
    """The lowest of every supplied ceiling (§3.3): how involved a person is, and the most
    consequential effect that is reachable at all."""

    involvement: InvolvementLevel
    effect_class: EffectClass


@dataclass(frozen=True)
class Decision:
    """``refusal_code`` is ``approval_required`` when a person must approve first and ``None``
    only when the call is allowed. ``required_approver_id`` names the delegator; an owner approval
    may come from any owner, so it stays ``None``."""

    outcome: Outcome
    refusal_code: str | None
    reasons: tuple[str, ...]
    effective_ceiling: EffectiveCeiling | None = None
    required_approver: ApproverKind | None = None
    required_approver_id: str | None = None
    taint_sources: tuple[str, ...] = ()


def _refused(refusals: list[tuple[str, str]], ceiling: EffectiveCeiling | None = None) -> Decision:
    reasons = tuple(f"{code}: {reason}" for code, reason in refusals)
    return Decision(Outcome.REFUSE, refusals[0][0], reasons, ceiling)


# -- record validation -----------------------------------------------------------------------


def _is_time(value: Any) -> bool:
    return isinstance(value, datetime) and value.utcoffset() is not None


def _is_count(value: Any) -> bool:
    return type(value) is int and value >= 0


def _is_names(value: Any) -> bool:
    return isinstance(value, set | frozenset | list | tuple) and all(
        isinstance(item, str) for item in value
    )


def _matches(pattern: re.Pattern[str], value: Any) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _run_problem(run: Any) -> str | None:
    if not isinstance(run, RunFacts):
        return "the run record is missing"
    if not all(map(valid_identifier, (run.org_id, run.project_id, run.agent_principal_id))):
        return "the run's identity is missing"
    if not _is_names(run.agent_scopes) or not _is_names(run.pinned_tools):
        return "the run's scopes or pinned toolset are unreadable"
    if not isinstance(run.guards, Guards):
        return "the run's guards were not read"
    if not isinstance(run.taint_labels, set | frozenset | list | tuple):
        return "the run's taint labels were not read"
    if run.wake_source not in tuple(WakeSource):
        return "the wake source is unknown"
    if run.wake_source == WakeSource.HUMAN:
        if not valid_identifier(run.on_behalf_of_principal_id):
            return "a run woken by a person does not name them"
    elif run.on_behalf_of_principal_id is not None:
        return "an unattended run names a person it runs on behalf of"
    if run.wake_source == WakeSource.CAMPAIGN and run.campaign_involvement == NO_CAMPAIGN:
        return "a campaign-woken run has no campaign involvement level"
    if type(run.subtask_depth) is not int or run.subtask_depth not in (0, 1):
        return "the subtask depth is not 0 or 1"
    if run.subtask_depth == 0:
        return None if run.parent is None else "a run that is no subtask names a parent"
    parent = run.parent
    if not isinstance(parent, ParentAuthority) or not _is_names(parent.pinned_tools):
        return "the subtask's parent authority is missing"
    if not isinstance(parent.taint_labels, set | frozenset | list | tuple):
        return "the parent's taint labels were not read"
    return None


def _grant_problem(grant: Grant) -> str | None:
    """A grant whose recorded terms break the §3.3 and §6.3 invariants grants nothing."""
    identity = (
        grant.grant_id,
        grant.org_id,
        grant.project_id,
        grant.agent_principal_id,
        grant.connection_id,
        grant.connector_id,
        grant.granted_by,
    )
    if not all(map(valid_identifier, identity)):
        return "its identity is incomplete"
    if grant.delegating_user_id is not None and not valid_identifier(grant.delegating_user_id):
        return "its delegator is unreadable"
    if grant.granted_by == grant.agent_principal_id:
        return "an agent cannot grant itself a tool"
    if (grant.tool_names is None) == (grant.tool_class is None):
        return "it must select either named tools or one tool class"
    if grant.tool_names is not None and not _is_names(grant.tool_names):
        return "its tool names are unreadable"
    if grant.tool_class is not None and not _matches(TOOL_CLASS, grant.tool_class):
        return "its tool class is unreadable"
    ceiling = parse_effect_class(grant.max_effect_class)
    if ceiling is None or type(grant.allow_unattended) is not bool:
        return "its ceiling or unattended term is unreadable"
    if grant.allow_unattended and ceiling is not EffectClass.READ_ONLY:
        return "an unattended grant must be read_only"
    if not _is_count(grant.max_calls_per_day):
        return "its daily quota is unreadable"
    if not _is_time(grant.granted_at) or not _is_time(grant.expires_at):
        return "its dates are unreadable"
    if grant.expires_at <= grant.granted_at:
        return "it expires before it starts"
    if grant.delegating_user_id is not None:
        if grant.granted_by != grant.delegating_user_id:
            return "only the delegator may grant their own connection"
        if grant.expires_at - grant.granted_at > timedelta(days=MAX_USER_GRANT_DAYS):
            return f"a user-delegated grant lasts at most {MAX_USER_GRANT_DAYS} days"
    if grant.status not in ("active", "revoked"):
        return "its status is unknown"
    return None


def grant_terms_problem(grant: Any) -> str | None:
    """Why these terms may not be recorded as a grant, or ``None``. The same check runs again on
    the recorded grant at every call."""
    return _grant_problem(grant) if isinstance(grant, Grant) else "the grant is missing"


def _connection_problem(connection: Any) -> str | None:
    if not isinstance(connection, Connection):
        return "the connection record is missing"
    ids = (connection.connection_id, connection.connector_id, connection.org_id)
    kind = parse_principal_kind(connection.principal_kind)
    if not all(map(valid_identifier, ids)) or kind is None:
        return "the connection's identity is unreadable"
    if parse_connection_state(connection.state) is None:
        return "the connection's state is unknown"
    limit = connection.structural_effect_limit
    if limit is not None and parse_effect_class(limit) is None:
        return "the effect class the connection's credential is limited to is unreadable"
    if kind is PrincipalKind.USER_DELEGATED:
        if not valid_identifier(connection.owner_principal_id):
            return "a user-delegated connection does not name its person"
    elif connection.owner_principal_id is not None:
        return "a service connection names a person"
    return None


def _connector_problem(connector: Any) -> str | None:
    if not isinstance(connector, Connector):
        return "the connector record is missing"
    if not valid_identifier(connector.connector_id) or not valid_identifier(connector.org_id):
        return "the connector's identity is unreadable"
    if parse_connector_kind(connector.kind) is None:
        return "the connector's kind is unknown"
    if parse_connector_state(connector.state) is None:
        return "the connector's state is unknown"
    return None


def _tool_problem(tool: Any, connector: Any) -> str | None:
    if not isinstance(tool, ToolPolicy):
        return "the tool policy is missing"
    if not valid_identifier(tool.connector_id) or not _matches(EXPOSED_NAME, tool.exposed_name):
        return "the tool's identity is unreadable"
    if tool.tool_class is not None and not _matches(TOOL_CLASS, tool.tool_class):
        return "the tool's class is unreadable"
    if parse_effect_class(tool.effect_class) is None:
        return "the tool's effect class is unknown"
    if type(tool.generic) is not bool:
        return "whether the tool is generic was not read"
    if type(tool.enabled) is not bool or type(tool.quarantined) is not bool:
        return "whether the tool is enabled or quarantined was not read"
    if tool.approval_rule not in tuple(ApprovalRule):
        return "the tool's approval rule is unknown"
    if isinstance(connector, Connector) and connector.kind == ConnectorKind.CATALOG:
        if parse_effect_class(tool.catalog_floor) is None:
            return "the tool's catalog floor is unknown"
    elif tool.catalog_floor is not None:
        return "a custom connector's tool has no catalog floor"
    return None


# -- the decision ----------------------------------------------------------------------------


def _effect_of(tool: ToolPolicy, connection: Connection) -> EffectClass:
    """The recorded class, never below the catalog floor whatever the record says (§4.1).

    A generic tool is also never below what this connection's own credential allows, which is
    everything when it has no structural limit. Any other tool ignores the credential's limit.
    """
    classes = [EffectClass(tool.effect_class)]
    if tool.catalog_floor is not None:
        classes.append(EffectClass(tool.catalog_floor))
    if tool.generic is not False:
        limit = connection.structural_effect_limit
        classes.append(
            EffectClass.DESTRUCTIVE_OR_FINANCIAL if limit is None else EffectClass(limit)
        )
    return max(classes)


def _ceiling(facts: CallFacts, grant: Grant) -> EffectiveCeiling | None:
    run, parent = facts.run, facts.run.parent
    levels = [run.project_involvement, run.agent_involvement]
    if run.campaign_involvement != NO_CAMPAIGN:
        levels.append(run.campaign_involvement)
    effects = [
        facts.connector.max_effect_class,
        facts.tool.max_effect_class,
        grant.max_effect_class,
    ]
    if parent is not None:
        levels.append(parent.involvement)
        effects.append(parent.max_effect_class)
    involvement, effect = effective_involvement(levels), lowest_effect_class(effects)
    if involvement is None or effect is None:
        return None
    return EffectiveCeiling(involvement, effect)


def _guard_refusals(facts: CallFacts, grant: Grant) -> list[tuple[str, str]]:
    guards = facts.run.guards
    found = [
        (code, reason)
        for tripped, code, reason in (
            (guards.killed, KILLED, "the run is killed, or its kill state was not read"),
            (guards.stopped, RUN_STOPPED, "the run is stopped, or its stop state was not read"),
            (guards.paused, RUN_PAUSED, "the run is paused, or its pause state was not read"),
            (
                guards.over_budget,
                BUDGET_EXCEEDED,
                "the run's budget is spent, or was not read",
            ),
        )
        if tripped is not False
    ]
    if facts.calls_today >= grant.max_calls_per_day:
        found.append((GRANT_QUOTA_EXCEEDED, "the grant's daily quota is used"))
    return found


def _connector_refusals(facts: CallFacts, effect: EffectClass) -> list[tuple[str, str]]:
    run, connector, connection, tool = facts.run, facts.connector, facts.connection, facts.tool
    found = []
    code = connector_state_refusal(connector.state, effect)
    if code is not None:
        found.append((code, f"the connector is {connector.state}"))
    if tool.quarantined:
        found.append((CONNECTOR_QUARANTINED, "the tool is quarantined until a person reviews it"))
    if not tool.enabled:
        found.append((TOOL_NOT_ALLOWED, "the tool is disabled"))
    if facts.tool_name != tool.exposed_name or facts.tool_name not in run.pinned_tools:
        found.append((TOOL_NOT_ALLOWED, "the tool is not in the run's pinned toolset"))
    if connection.state != ConnectionState.ACTIVE:
        found.append((CONNECTION_NOT_ACTIVE, f"the connection is {connection.state}"))
    if connection.secret_health not in tuple(HEALTHY_SECRET_STATES):
        found.append((CONNECTION_SECRET_UNHEALTHY, "the connection's secret is not healthy"))
    return found


def _grant_refusals(facts: CallFacts, grant: Grant) -> list[tuple[str, str]]:
    run, connection, connector, tool = facts.run, facts.connection, facts.connector, facts.tool
    found = []
    if grant.status != "active":
        found.append((GRANT_REVOKED, "the grant is revoked"))
    if facts.now >= grant.expires_at:
        found.append((GRANT_EXPIRED, "the grant has expired"))
    if facts.now < grant.granted_at:
        found.append((GRANT_INVALID, "the grant starts in the future"))
    selected = (
        facts.tool_name in grant.tool_names
        if grant.tool_names is not None
        else grant.tool_class == tool.tool_class
    )
    exact = (
        (run.org_id, grant.org_id, "organisation"),
        (connection.org_id, grant.org_id, "connection's organisation"),
        (connector.org_id, grant.org_id, "connector's organisation"),
        (run.project_id, grant.project_id, "project"),
        (run.agent_principal_id, grant.agent_principal_id, "agent"),
        (connection.connection_id, grant.connection_id, "connection"),
        (connection.connector_id, grant.connector_id, "connection's connector"),
        (connector.connector_id, grant.connector_id, "connector"),
        (tool.connector_id, grant.connector_id, "tool's connector"),
        (connection.owner_principal_id, grant.delegating_user_id, "delegator"),
        (selected, True, "tool"),
    )
    found.extend(
        (GRANT_MISMATCH, f"the grant does not cover this {name}")
        for actual, granted, name in exact
        if actual != granted
    )
    return found


def _agent_refusals(run: RunFacts) -> list[tuple[str, str]]:
    found = []
    if MCP_SCOPE not in run.agent_scopes:
        found.append((MCP_SCOPE_REQUIRED, f"the agent credential does not hold {MCP_SCOPE}"))
    enrolled = run.enrolled_destination
    if not isinstance(enrolled, str) or not enrolled or run.presented_destination != enrolled:
        found.append(
            (AGENT_DESTINATION_MISMATCH, "X-Agent-Destination is not the enrolled destination")
        )
    return found


def _principal_refusals(
    facts: CallFacts, grant: Grant, kind: PrincipalKind, effect: EffectClass
) -> list[tuple[str, str]]:
    """The second §3.2 table: which situations the connection's principal kind rules out."""
    run, found = facts.run, []
    if run.parent is not None and facts.tool_name not in run.parent.pinned_tools:
        found.append((SUBTASK_NOT_NARROWER, "the subtask's parent does not have this tool"))
    if kind is PrincipalKind.SERVICE_ACCOUNT:
        return found
    if run.subtask_depth != 0:
        found.append((SUBTASK_USER_DELEGATED, "a subtask never uses a personal connection"))
    if effect is EffectClass.DESTRUCTIVE_OR_FINANCIAL:
        found.append(
            (USER_DELEGATED_UNAVAILABLE, f"{effect} is not available on a personal connection")
        )
    if facts.connector.kind == ConnectorKind.CUSTOM:
        found.append((USER_DELEGATED_UNAVAILABLE, "a custom connector has no personal connections"))
    if facts.delegator_has_access is not True:
        found.append((DELEGATOR_ACCESS_LOST, "the delegator does not hold access to the project"))
    if run.wake_source == WakeSource.HUMAN:
        if run.on_behalf_of_principal_id != facts.connection.owner_principal_id:
            found.append((DELEGATOR_MISMATCH, "the run is on behalf of someone else"))
    elif not grant.allow_unattended:
        found.append((UNATTENDED_NOT_GRANTED, "the grant does not allow unattended use"))
    elif effect is not EffectClass.READ_ONLY:
        found.append((UNATTENDED_NOT_GRANTED, "unattended use is read_only"))
    return found


def evaluate_call(facts: CallFacts) -> Decision:
    """Decide one MCP call from recorded facts (§3.2). Every check must pass.

    ``reasons`` lists every failed check; ``refusal_code`` is the code of the first.
    """
    if not isinstance(facts, CallFacts):
        return _refused([(INVALID_RECORD, "no facts were supplied")])
    if facts.grant is None:
        return _refused([(NO_GRANT, "no grant covers this call")])
    problems = [
        _run_problem(facts.run),
        _connection_problem(facts.connection),
        _connector_problem(facts.connector),
        _tool_problem(facts.tool, facts.connector),
        None if _is_time(facts.now) else "the time of the call is unreadable",
        None if _is_count(facts.calls_today) else "the grant's use today was not read",
        None if isinstance(facts.tool_name, str) else "the call names no tool",
    ]
    invalid = [(INVALID_RECORD, problem) for problem in problems if problem is not None]
    if invalid:
        return _refused(invalid)
    if not isinstance(facts.grant, Grant):
        return _refused([(GRANT_INVALID, "the grant record is unreadable")])
    grant, run = facts.grant, facts.run
    problem = _grant_problem(grant)
    if problem is not None:
        return _refused([(GRANT_INVALID, problem)])
    ceiling = _ceiling(facts, grant)
    if ceiling is None:
        return _refused([(INVALID_RECORD, "an involvement level or effect ceiling is unknown")])
    kind = PrincipalKind(facts.connection.principal_kind)
    if kind is PrincipalKind.SERVICE_ACCOUNT and facts.delegator_has_access is not None:
        return _refused([(INVALID_RECORD, "a service connection has no delegator to check")])

    effect = _effect_of(facts.tool, facts.connection)
    refusals = [
        *_guard_refusals(facts, grant),
        *_connector_refusals(facts, effect),
        *_grant_refusals(facts, grant),
        *_agent_refusals(run),
        *_principal_refusals(facts, grant, kind, effect),
    ]
    if effect > ceiling.effect_class:
        refusals.append((EFFECT_ABOVE_CEILING, f"{effect} is above {ceiling.effect_class}"))
    # T5: the result goes to the agent's own model destination.
    data_class = result_data_class(kind, facts.tool.data_class_out)
    code = data_class_refusal(data_class, run.destination_data_classes)
    if code is not None:
        refusals.append((code, "the agent's destination does not admit this data class"))
    if refusals:
        return _refused(refusals, ceiling)

    inherited = () if run.parent is None else run.parent.taint_labels
    labels = inherit_labels(run.taint_labels, inherited)
    matrix = involvement_ruling(
        effect,
        kind,
        ceiling.involvement,
        connector_kind=facts.connector.kind,
        labels=labels,
        owner_relaxed=facts.tool.approval_rule == ApprovalRule.OWNER_RELAXED,
        on_behalf_of_delegator=(
            run.wake_source == WakeSource.HUMAN
            and run.on_behalf_of_principal_id == facts.connection.owner_principal_id
        ),
        unattended_granted=grant.allow_unattended,
    )
    taint_rules = taint_approval_rules(labels, effect, facts.connection.connection_id)
    ruling = strictest([matrix, *(approval_by(kind) for _ in taint_rules)])
    if ruling.outcome is Outcome.REFUSE:  # the checks above already refuse; kept as a backstop
        return _refused([(INVALID_RECORD, "the involvement matrix refuses this call")], ceiling)
    sources = taint_sources(labels)
    if ruling.outcome is Outcome.ALLOW:
        return Decision(Outcome.ALLOW, None, (), ceiling, taint_sources=sources)
    reasons = [f"{rule}: the run is tainted" for rule in taint_rules]
    if matrix.outcome is Outcome.REQUIRE_APPROVAL:
        reasons.insert(0, f"{effect} at {ceiling.involvement} needs approval")
    delegator = ruling.approver is ApproverKind.DELEGATOR
    return Decision(
        Outcome.REQUIRE_APPROVAL,
        APPROVAL_REQUIRED,
        tuple(reasons),
        ceiling,
        ruling.approver,
        facts.connection.owner_principal_id if delegator else None,
        sources,
    )


# -- people's decisions ----------------------------------------------------------------------


@dataclass(frozen=True)
class Decider:
    """The authenticated principal deciding an approval."""

    principal_id: str
    kind: str  # the recorded principal kind; only ``human`` decides
    is_owner: bool


def approval_refusal(decision: Decision, decider: Decider, agent_principal_id: str) -> str | None:
    """Why this principal may not approve this call, or ``None`` (§3.4).

    An approval for a personal connection comes only from its person: another owner is refused.
    Covers who decides, not the digest, expiry and single use of the approval record.
    """
    if not isinstance(decision, Decision) or decision.outcome is not Outcome.REQUIRE_APPROVAL:
        return INVALID_RECORD
    if (
        not isinstance(decider, Decider)
        or not valid_identifier(decider.principal_id)
        or not valid_identifier(agent_principal_id)
    ):
        return SELF_APPROVAL_UNDETERMINABLE
    if decider.principal_id == agent_principal_id:
        return SELF_APPROVAL
    if decider.kind != "human":
        return HUMAN_REQUIRED
    if decision.required_approver is ApproverKind.DELEGATOR:
        matches = decider.principal_id == decision.required_approver_id
        return None if matches else APPROVER_NOT_DELEGATOR
    if decision.required_approver is ApproverKind.OWNER:
        return None if decider.is_owner is True else OWNER_ONLY
    return INVALID_RECORD


def authority_change_refusal(change: Any, actor_kind: Any) -> str | None:
    """Tool-registration, grant and credential changes: never by an agent (§3.2, §4.3)."""
    if not isinstance(change, str) or change not in dict(ALWAYS_HUMAN_ADDITIONS):
        return INVALID_RECORD
    return None if actor_kind == "human" else HUMAN_REQUIRED
