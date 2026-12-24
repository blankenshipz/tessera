"""How closely the owner is involved in a project, campaign or agent: a read-only resolution.

A level is ``hands_on`` (the owner decides everything), ``escalation`` (a signed delegation
decides what it covers and the rest is escalated) or ``autonomous``. The newest revision of each
scope in ``involvement_settings`` applies, and the lowest level of the scopes that are set wins:
a campaign or agent setting can lower the project's level, never raise it. With nothing set the
level is ``escalation`` while the project has a usable approval delegation, else ``hands_on``.

A level above ``hands_on`` needs a usable delegation. Without one, or when a setting or a
delegation cannot be read, the effective level is ``hands_on`` and ``downgrades`` says why.
Nothing here writes, decides or grants: every delegated decision still evaluates its own terms.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime
from typing import Any

from .approval_trust import require_decision_actor
from .delegation_rules import (
    _creator_reasons,
    _delegation_reasons,
    _program_reasons,
    approval_count,
    committed_cents,
    digest_approval_count,
    parse_terms,
)
from .store import Forbidden, NotFound, _connect

_LOG = logging.getLogger(__name__)

HANDS_ON, ESCALATION, AUTONOMOUS = "hands_on", "escalation", "autonomous"
LEVELS = {HANDS_ON: 0, ESCALATION: 1, AUTONOMOUS: 2}

NO_VALID_DELEGATION = "no_valid_delegation"
CREATOR_CREDENTIAL_CHANGED = "creator_credential_changed"
DELEGATION_BUDGET_REACHED = "delegation_budget_reached"
INVOLVEMENT_UNKNOWN = "involvement_unknown"

BOUNDARY = "A read of recorded settings and delegations. It grants nothing and changes nothing."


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
    now: datetime | None = None,
) -> dict[str, Any]:
    """The configured and the effective level. The caller has checked access to the project."""
    now = now or datetime.now(UTC)
    scopes = [("project", project_id)]
    scopes += [("campaign", campaign_id)] if campaign_id is not None else []
    scopes += [("agent", agent)] if agent is not None else []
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


__all__ = ["LEVELS", "read_involvement", "resolve_involvement"]
