"""How closely the owner is involved in a project, campaign or agent: set, resolve, enforce.

A level is ``hands_on`` (the owner decides everything), ``escalation`` (a signed delegation
decides what it covers and the rest is escalated) or ``autonomous``. The newest revision of each
scope in ``involvement_settings`` applies, and the lowest level of the scopes that are set wins:
a campaign or agent setting can lower the project's level, never raise it. With nothing set the
level is ``escalation`` while the project has a usable approval delegation, else ``hands_on``.

A level above ``hands_on`` needs a usable delegation. Without one, or when a setting or a
delegation cannot be read, the effective level is ``hands_on`` and ``downgrades`` says why.

``decision_reasons`` is the check every delegated decision makes inside its own transaction. It
only adds refusals: the delegation, its caps, the self-approval rule and every other check are
evaluated in full whatever the level, so no level grants anything. While no scope is set it adds
none, and the delegation's own terms decide alone.

``set_involvement`` appends a revision. Only the owner's own session sets a level, up or down; the
next delegated decision reads it, and work that is already approved keeps running.
"""

from __future__ import annotations

import logging
import sqlite3
import uuid
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from .agent_talk import HOST_EVENT, AgentName, reported_names
from .approval_trust import (
    DELEGATED_ACTOR_KEY,
    OWNER_DELEGATION_KEY,
    decision_provenance,
    require_decision_actor,
)
from .delegation_rules import (
    _creator_reasons,
    _delegation_reasons,
    _program_reasons,
    approval_count,
    committed_cents,
    digest_approval_count,
    parse_terms,
)
from .store import Conflict, Forbidden, NotFound, Store, StoreError, _connect, utc_now

_LOG = logging.getLogger(__name__)

HANDS_ON, ESCALATION, AUTONOMOUS = "hands_on", "escalation", "autonomous"
LEVELS = {HANDS_ON: 0, ESCALATION: 1, AUTONOMOUS: 2}

NO_VALID_DELEGATION = "no_valid_delegation"
CREATOR_CREDENTIAL_CHANGED = "creator_credential_changed"
DELEGATION_BUDGET_REACHED = "delegation_budget_reached"
INVOLVEMENT_UNKNOWN = "involvement_unknown"
# A set level that leaves this decision to the owner.
INVOLVEMENT_HANDS_ON = "involvement_hands_on"
INVOLVEMENT_AMENDMENT = "involvement_amendment_needs_owner"

SET_EVENT = "project.involvement_set"

BOUNDARY = "A read of recorded settings and delegations. It grants nothing and changes nothing."


class SetInvolvement(BaseModel):
    """One scope's new level. ``scope_id`` is the campaign id or the agent name; a project
    setting needs none. ``expected_revision``, when sent, is the scope's revision the owner read
    (0 while the scope is unset)."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    level: Literal["hands_on", "escalation", "autonomous"]
    scope_kind: Literal["project", "campaign", "agent"] = "project"
    scope_id: Annotated[str, StringConstraints(min_length=1, max_length=200)] | None = None
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    expected_revision: Annotated[int, Field(ge=0)] | None = None


class _AgentScope(BaseModel):
    name: AgentName


def _blocked(connection: sqlite3.Connection, row: sqlite3.Row, now: datetime) -> str | None:
    """Why this delegation can approve nothing more, or None while it is usable. A used-up
    approval count or launch plan is a reached limit, like a spent budget ceiling."""
    terms = parse_terms(row)
    if _delegation_reasons(row, now):
        return NO_VALID_DELEGATION
    if terms is None:
        return INVOLVEMENT_UNKNOWN
    creator = _creator_reasons(connection, row, None)
    if creator:
        changed = creator == [CREATOR_CREDENTIAL_CHANGED]
        return CREATOR_CREDENTIAL_CHANGED if changed else NO_VALID_DELEGATION
    if _program_reasons(terms, row["project_id"], connection):
        return NO_VALID_DELEGATION
    if committed_cents(connection, row["id"]) >= terms.budget_ceiling_cents:
        return DELEGATION_BUDGET_REACHED
    if terms.max_approvals is not None and (
        approval_count(connection, row["id"]) >= terms.max_approvals
    ):
        return DELEGATION_BUDGET_REACHED
    if terms.launch_plan is not None and all(
        digest_approval_count(connection, row["id"], item.spec_digest) >= item.max_launches
        for item in terms.launch_plan.items
    ):
        return DELEGATION_BUDGET_REACHED
    return None


def _delegation_state(
    connection: sqlite3.Connection, org_id: str, project_id: str, now: datetime
) -> tuple[bool, list[str]]:
    """Whether any delegation of the project is usable, and otherwise why none is."""
    reasons: list[str] = []
    for row in connection.execute(
        "SELECT * FROM approval_delegations WHERE org_id=? AND project_id=? AND status='active' "
        "ORDER BY created_at DESC, id",
        (org_id, project_id),
    ).fetchall():
        try:
            reason = _blocked(connection, row, now)
        except Exception:  # noqa: BLE001 - an unreadable policy never keeps a level up
            _LOG.warning("Delegation %s could not be evaluated.", row["id"], exc_info=True)
            reason = INVOLVEMENT_UNKNOWN
        if reason is None:
            return True, []
        reasons.append(reason)
    # The generic code only when no delegation gives a more specific one.
    specific = [reason for reason in dict.fromkeys(reasons) if reason != NO_VALID_DELEGATION]
    return False, specific or [NO_VALID_DELEGATION]


def _settings(
    connection: sqlite3.Connection, org_id: str, project_id: str, scopes: list[tuple[str, str]]
) -> list[dict[str, Any]]:
    """The newest revision of each scope that is set, in the order of ``scopes``."""
    found = []
    for kind, ident in scopes:
        row = connection.execute(
            "SELECT * FROM involvement_settings WHERE org_id=? AND project_id=? "
            "AND scope_kind=? AND scope_id=? ORDER BY revision DESC LIMIT 1",
            (org_id, project_id, kind, ident),
        ).fetchone()
        if row is not None:
            found.append(
                {
                    "scope_kind": kind,
                    "scope_id": ident,
                    "level": row["level"] if row["level"] in LEVELS else None,
                    "revision": row["revision"],
                    "set_by": row["set_by"],
                    "set_by_kind": row["set_by_kind"],
                    "reason": row["reason"],
                    "created_at": row["created_at"],
                }
            )
    return found


def resolve_involvement(
    connection: sqlite3.Connection,
    org_id: str,
    project_id: str,
    *,
    campaign_id: str | None = None,
    agent: str | None = None,
    more_scopes: Iterable[tuple[str, str]] = (),
    now: datetime | None = None,
) -> dict[str, Any]:
    """The configured and the effective level. The caller has checked access to the project.
    ``more_scopes``: further ``(scope_kind, scope_id)`` settings that apply."""
    now = now or datetime.now(UTC)
    scopes = [("project", project_id)]
    scopes += [("campaign", campaign_id)] if campaign_id is not None else []
    scopes += [("agent", agent)] if agent is not None else []
    scopes += [scope for scope in dict.fromkeys(more_scopes) if scope not in scopes]
    unknown = False
    try:
        settings = _settings(connection, org_id, project_id, scopes)
    except sqlite3.Error:
        _LOG.warning("Involvement settings could not be read.", exc_info=True)
        settings, unknown = [], True
    try:
        usable, blocked = _delegation_state(connection, org_id, project_id, now)
    except sqlite3.Error:
        _LOG.warning("Approval delegations could not be read.", exc_info=True)
        usable, blocked = False, [INVOLVEMENT_UNKNOWN]
    unknown = unknown or any(setting["level"] is None for setting in settings)

    configured, set_by_scope = None, None
    if settings and not unknown:
        lowest = min(settings, key=lambda setting: LEVELS[setting["level"]])
        configured = lowest["level"]
        set_by_scope = {name: lowest[name] for name in ("scope_kind", "scope_id", "revision")}

    downgrades: list[str] = []
    if unknown:
        effective, downgrades = HANDS_ON, [INVOLVEMENT_UNKNOWN]
    elif configured is None:
        effective = ESCALATION if usable else HANDS_ON
        if INVOLVEMENT_UNKNOWN in blocked:
            downgrades = [INVOLVEMENT_UNKNOWN]
    elif configured == HANDS_ON or usable:
        effective = configured
    else:
        effective, downgrades = HANDS_ON, blocked
    return {
        "project_id": project_id,
        "campaign_id": campaign_id,
        "agent": agent,
        "configured_level": configured,
        "effective_level": effective,
        "set_by_scope": set_by_scope,
        "downgrades": downgrades,
        "scopes": settings,
        "delegation": {"usable": usable, "reasons": blocked},
        "boundary": BOUNDARY,
    }


def set_project_involvement(
    connection: sqlite3.Connection,
    actor: dict[str, Any],
    project_id: str,
    level: str,
    reason: str,
) -> None:
    """Append the project's level in the caller's transaction. The caller has checked access to
    the project. A level above ``hands_on`` still takes effect only with a usable delegation."""
    if actor["role"] != "human":
        raise Forbidden("Only the owner may set involvement levels.")
    require_decision_actor(actor, forbidden=Forbidden)
    if level not in LEVELS:
        raise StoreError("The involvement level must be one of: " + ", ".join(LEVELS) + ".")
    revision = connection.execute(
        "SELECT COALESCE(MAX(revision), 0) + 1 FROM involvement_settings WHERE org_id=? "
        "AND project_id=? AND scope_kind='project' AND scope_id=?",
        (actor["org_id"], project_id, project_id),
    ).fetchone()[0]
    connection.execute(
        """INSERT INTO involvement_settings (setting_id, org_id, project_id, scope_kind, scope_id,
        level, revision, set_by, set_by_kind, reason, created_at)
        VALUES (?, ?, ?, 'project', ?, ?, ?, ?, 'human', ?, ?)""",
        (
            "involvement_" + uuid.uuid4().hex,
            actor["org_id"],
            project_id,
            project_id,
            level,
            revision,
            actor["id"],
            reason,
            utc_now(),
        ),
    )
    Store._audit(
        connection,
        actor,
        "involvement.set",
        "allowed",
        {"scope_kind": "project", "level": level, "revision": revision},
        project_id=project_id,
    )


def read_involvement(
    store: Any,
    principal: dict[str, Any],
    project_id: str,
    *,
    campaign_id: str | None = None,
    agent: str | None = None,
) -> dict[str, Any]:
    """The owner's read, in one snapshot."""
    connection = _connect(store.database_path)
    try:
        connection.execute("BEGIN")
        actor = store._live_principal(connection, principal)
        if actor["role"] != "human":
            raise Forbidden("Only the owner may read involvement levels.")
        require_decision_actor(actor, forbidden=Forbidden)
        store._project(connection, actor, project_id)
        if campaign_id is not None and (
            connection.execute(
                "SELECT 1 FROM campaigns WHERE id=? AND org_id=? AND project_id=?",
                (campaign_id, actor["org_id"], project_id),
            ).fetchone()
            is None
        ):
            raise NotFound("Campaign was not found.")
        return resolve_involvement(
            connection, actor["org_id"], project_id, campaign_id=campaign_id, agent=agent
        )
    finally:
        connection.close()


# -- the check of a delegated decision ----------------------------------------------------------


def _holds_name(connection, org_id: str, project_id: str, name: str) -> str | None:
    """The principal the owner bound the agent name to, if any."""
    row = connection.execute(
        "SELECT json_extract(payload_json,'$.host_principal_id') FROM events WHERE org_id=? "
        "AND project_id=? AND event_type=? AND json_extract(payload_json,'$.agent')=? "
        "ORDER BY cursor DESC LIMIT 1",
        (org_id, project_id, HOST_EVENT, name),
    ).fetchone()
    return None if row is None else row[0]


def _is_bound(connection, org_id: str, project_id: str, principal: str) -> bool:
    """Whether the owner ever bound any agent name to this principal."""
    row = connection.execute(
        "SELECT 1 FROM events WHERE org_id=? AND project_id=? AND event_type=? "
        "AND json_extract(payload_json,'$.host_principal_id')=? LIMIT 1",
        (org_id, project_id, HOST_EVENT, principal),
    ).fetchone()
    return row is not None


def _agent_scopes(
    connection: sqlite3.Connection, org_id: str, project_id: str, principals: Iterable[str]
) -> list[tuple[str, str]]:
    """The agent settings that apply to these principals: those of every name the owner bound
    to one of them or one of them reported under. The setting of a name nobody holds yet applies
    to an agent that has no known name, since it may be that agent."""
    names = set_agents(connection, org_id, project_id)
    if not names:
        return []
    bound = {name: _holds_name(connection, org_id, project_id, name) for name in names}
    reported = set(reported_names(connection, org_id, project_id))
    unclaimed = {name for name in names if bound[name] is None and name not in reported}
    applies: set[str] = set()
    for principal in dict.fromkeys(principals):
        own = set(reported_names(connection, org_id, project_id, host=principal))
        applies |= {name for name in names if name in own or bound[name] == principal}
        row = connection.execute("SELECT role FROM principals WHERE id=?", (principal,)).fetchone()
        person = row is not None and row["role"] == "human"
        if unclaimed and not (
            person or own or _is_bound(connection, org_id, project_id, principal)
        ):
            applies |= unclaimed
    return [("agent", name) for name in sorted(applies)]


def set_agents(connection: sqlite3.Connection, org_id: str, project_id: str) -> tuple[str, ...]:
    """The agent names a level is or was set for."""
    rows = connection.execute(
        "SELECT DISTINCT scope_id FROM involvement_settings WHERE org_id=? AND project_id=? "
        "AND scope_kind='agent' ORDER BY scope_id",
        (org_id, project_id),
    )
    return tuple(row[0] for row in rows)


def run_level(
    connection: sqlite3.Connection,
    org_id: str,
    project_id: str,
    *,
    agents: Iterable[str],
    principals: Iterable[str],
) -> str:
    """The effective level of a hosted run: the lowest of the project's, of its ``agents`` and,
    as for a delegated decision, of every agent its ``principals`` host. A campaign's setting is
    not in it: it applies to that campaign's decisions, not to the whole run."""
    scopes = [("agent", name) for name in agents]
    scopes += _agent_scopes(connection, org_id, project_id, principals)
    found = resolve_involvement(connection, org_id, project_id, more_scopes=scopes)
    return found["effective_level"]


def _blocking(connection, delegation, org_id, project_id, now, spends) -> list[str]:
    """Why no delegation stands behind a level above ``hands_on``: the named one, or any of the
    project's when the decision names none."""
    if delegation is not None:
        blocked = _blocked(connection, delegation, now)
        reasons = [] if blocked is None else [blocked]
    else:
        reasons = _delegation_state(connection, org_id, project_id, now)[1]
    # A used-up delegation is still in force: free work goes on under it.
    return [] if DELEGATION_BUDGET_REACHED in reasons and not spends else reasons


def decision_reasons(
    connection: sqlite3.Connection,
    delegation: Mapping[str, Any] | None,
    *,
    now: datetime,
    project: tuple[str, str] | None = None,
    campaign_id: str | None = None,
    principals: Iterable[str | None] = (),
    amendment: bool = False,
    spends: bool = False,
) -> list[str]:
    """Why the involvement level leaves this delegated decision to the owner; empty when it does
    not. Called under the caller's write lock, so a level set before the decision always counts.

    ``principals`` are who asked for the work and who is deciding it: the agent settings of both
    apply. A used-up delegation refuses only a decision that ``spends``. A decision an agent may
    make without naming a delegation passes None and its ``project`` (organization, project).
    Never raises."""
    try:
        org_id, project_id = project or (delegation["org_id"], delegation["project_id"])
        scopes = [("project", project_id)]
        scopes += [("campaign", campaign_id)] if campaign_id is not None else []
        scopes += _agent_scopes(connection, org_id, project_id, [p for p in principals if p])
        levels = [item["level"] for item in _settings(connection, org_id, project_id, scopes)]
        if not levels:
            return []
        if None in levels:
            return [INVOLVEMENT_UNKNOWN]
        level = min(levels, key=LEVELS.__getitem__)
        if level == HANDS_ON:
            return [INVOLVEMENT_HANDS_ON]
        blocked = _blocking(connection, delegation, org_id, project_id, now, spends)
    except Exception:  # noqa: BLE001 - an unreadable level or policy leaves it to the owner
        _LOG.warning("The involvement level could not be resolved.", exc_info=True)
        return [INVOLVEMENT_UNKNOWN]
    return ([INVOLVEMENT_AMENDMENT] if amendment and level != AUTONOMOUS else []) + blocked


def decision_level(
    connection: sqlite3.Connection,
    org_id: str,
    project_id: str,
    principals: Iterable[str | None],
) -> str:
    """The level to record with a decision ``decision_reasons`` left to a delegation: the lowest
    that is set, or ``escalation`` when none is."""
    scopes = [("project", project_id)]
    scopes += _agent_scopes(connection, org_id, project_id, [p for p in principals if p])
    levels = [item["level"] for item in _settings(connection, org_id, project_id, scopes)]
    if None in levels:
        return HANDS_ON
    return min(levels, key=LEVELS.__getitem__, default=ESCALATION)


# -- setting a level ------------------------------------------------------------------------------


def _require_owner_session(connection: sqlite3.Connection, actor: dict[str, Any]) -> None:
    refused = "Only the owner's own session may set an involvement level."
    if (
        actor["role"] != "human"
        or actor.get(DELEGATED_ACTOR_KEY)
        or actor.get(OWNER_DELEGATION_KEY)
    ):
        raise Forbidden(refused)
    scoped = connection.execute(
        "SELECT 1 FROM external_agent_scopes WHERE credential_id=?", (actor["credential_id"],)
    ).fetchone()
    if scoped is not None:
        raise Forbidden(refused)
    require_decision_actor(actor, forbidden=Forbidden)


def _scope_id(connection, org_id: str, project_id: str, body: SetInvolvement) -> str:
    if body.scope_kind == "project":
        if body.scope_id not in (None, project_id):
            raise StoreError("scope_id of a project setting is the project itself.")
        return project_id
    if body.scope_id is None:
        raise StoreError(f"scope_id is required for the {body.scope_kind} scope.")
    if body.scope_kind == "agent":
        try:
            return _AgentScope(name=body.scope_id).name
        except ValidationError:
            raise StoreError("Invalid agent name.") from None
    found = connection.execute(
        "SELECT 1 FROM campaigns WHERE id=? AND org_id=? AND project_id=?",
        (body.scope_id, org_id, project_id),
    ).fetchone()
    if found is None:
        raise NotFound("Campaign was not found.")
    return body.scope_id


def set_involvement(
    store: Any,
    principal: dict[str, Any],
    project_id: str,
    key: str,
    digest: str,
    payload: Mapping[str, Any],
) -> tuple[int, dict[str, Any]]:
    """Append the scope's next revision, as the owner. It decides nothing that is waiting."""
    try:
        body = SetInvolvement.model_validate(payload)
    except ValidationError as error:
        first = error.errors()[0]
        where = ".".join(str(part) for part in first.get("loc", ()))[:200]
        raise StoreError(f"Invalid involvement setting: {where}") from None

    def command(connection, live):
        store._project(connection, live, project_id)
        _require_owner_session(connection, live)
        org_id = live["org_id"]
        scope_id = _scope_id(connection, org_id, project_id, body)
        newest = _settings(connection, org_id, project_id, [(body.scope_kind, scope_id)])
        previous = newest[0] if newest else None
        current = previous["revision"] if previous else 0
        if body.expected_revision is not None and body.expected_revision != current:
            raise Conflict("Involvement setting revision is no longer current.")
        connection.execute(
            "INSERT INTO involvement_settings (setting_id, org_id, project_id, scope_kind, "
            "scope_id, level, revision, set_by, set_by_kind, reason, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "involvement_" + uuid.uuid4().hex,
                org_id,
                project_id,
                body.scope_kind,
                scope_id,
                body.level,
                current + 1,
                live["id"],
                "human",
                body.reason,
                utc_now(),
            ),
        )
        previous_level = previous["level"] if previous else None
        store._event(
            connection,
            live,
            project_id,
            None,
            SET_EVENT,
            current + 1,
            {
                "scope_kind": body.scope_kind,
                "scope_id": scope_id,
                "level": body.level,
                "previous_level": previous_level,
                **decision_provenance(live),
            },
        )
        scope = {} if body.scope_kind == "project" else {
            "campaign_id" if body.scope_kind == "campaign" else "agent": scope_id
        }  # fmt: skip
        return 201, {
            "setting": _settings(connection, org_id, project_id, [(body.scope_kind, scope_id)])[0],
            "previous_level": previous_level,
            "involvement": resolve_involvement(connection, org_id, project_id, **scope),
        }

    path = f"/projects/{project_id}/involvement"
    return store._mutate(principal, key, "POST", path, digest, command)


__all__ = [
    "LEVELS",
    "SetInvolvement",
    "decision_level",
    "decision_reasons",
    "read_involvement",
    "resolve_involvement",
    "run_level",
    "set_agents",
    "set_involvement",
    "set_project_involvement",
]
