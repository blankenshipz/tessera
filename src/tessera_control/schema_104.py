"""Schema 104: the owner's inbox and involvement tables.

``create_schema_104_tables`` serves fresh databases and the migration alike, so both converge.
It is additive and idempotent:

* ``owner_inbox_state``: how the owner has marked an inbox item (acknowledged, snoozed, closed).
  View state only: no row here approves, decides or grants anything.
* ``owner_decision_requests``: a structured question put to the owner, with its resolution.
* ``involvement_settings``: the append-only history of how closely the owner is involved in a
  project, campaign or agent. The newest revision of a scope applies.
* ``delegated_data_decisions``: data decisions made under a delegation, and whether each one was
  applied. ``unknown`` marks an application whose result was never observed; ``not_applied`` and
  ``abandoned`` mark one that did not happen or was given up. There is one decision per proposal
  and proposal digest (UNIQUE), and only ``apply_state`` and ``applied_at`` may change later.

It also indexes the ``agent.reported`` events, which only grow. Reading the inbox and the owner
alerts looks these up by agent, by reporting principal and by the run a report says has ended,
in part while holding the write lock. The indexes change no result.
"""

from __future__ import annotations

import sqlite3

_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS owner_inbox_state (
    org_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    acknowledged_at TEXT,
    acknowledged_by TEXT,
    snoozed_until TEXT,
    snoozed_by TEXT,
    closed_at TEXT,
    closed_by TEXT,
    closed_reason TEXT,
    -- The item's subject_digest when it was closed: what exactly the owner closed.
    closed_digest TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (org_id, item_id))""",
    """CREATE INDEX IF NOT EXISTS owner_inbox_state_by_snooze
    ON owner_inbox_state(org_id, snoozed_until)""",
    """CREATE INDEX IF NOT EXISTS owner_inbox_state_by_closed
    ON owner_inbox_state(org_id, closed_at)""",
    """CREATE TABLE IF NOT EXISTS owner_decision_requests (
    request_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    agent TEXT,
    run_id TEXT,
    subject_kind TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    subject_digest TEXT NOT NULL,
    title TEXT NOT NULL,
    question TEXT NOT NULL,
    reasons_json TEXT NOT NULL,
    recommended_action TEXT,
    recommended_by TEXT,
    -- risk and cost_cents are what the requester declared: claims, never facts.
    risk TEXT NOT NULL CHECK (risk IN ('low', 'medium', 'high', 'critical')),
    cost_cents INTEGER CHECK (cost_cents IS NULL OR cost_cents >= 0),
    -- What the platform itself knows: the budget cap of the campaign the request names, if
    -- that campaign is in its project, and the risk that cap implies. Never the claim.
    server_cost_cents INTEGER CHECK (server_cost_cents IS NULL OR server_cost_cents >= 0),
    server_risk TEXT NOT NULL DEFAULT 'low'
        CHECK (server_risk IN ('low', 'medium', 'high', 'critical')),
    -- The principal that asked, so open requests can be counted per asker.
    requested_by TEXT,
    deadline TEXT,
    on_timeout TEXT CHECK (on_timeout IS NULL
        OR on_timeout IN ('wait', 'stop', 'continue_without')),
    context_digests_json TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('open', 'resolved', 'expired', 'withdrawn')),
    resolution_action TEXT,
    resolution_message TEXT,
    resolved_by TEXT,
    resolved_at TEXT,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL)""",
    """CREATE INDEX IF NOT EXISTS owner_decision_requests_by_project
    ON owner_decision_requests(org_id, project_id, state)""",
    """CREATE INDEX IF NOT EXISTS owner_decision_requests_by_deadline
    ON owner_decision_requests(org_id, state, deadline)""",
    """CREATE INDEX IF NOT EXISTS owner_decision_requests_by_asker
    ON owner_decision_requests(org_id, project_id, requested_by, state)""",
    """CREATE TABLE IF NOT EXISTS involvement_settings (
    setting_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    scope_kind TEXT NOT NULL CHECK (scope_kind IN ('project', 'campaign', 'agent')),
    scope_id TEXT NOT NULL,
    level TEXT NOT NULL CHECK (level IN ('hands_on', 'escalation', 'autonomous')),
    revision INTEGER NOT NULL,
    set_by TEXT NOT NULL,
    set_by_kind TEXT CHECK (set_by_kind IS NULL OR set_by_kind IN ('human', 'agent', 'service')),
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS involvement_settings_by_scope
    ON involvement_settings(org_id, project_id, scope_kind, scope_id, revision)""",
    """CREATE TRIGGER IF NOT EXISTS involvement_settings_no_update
    BEFORE UPDATE ON involvement_settings
    BEGIN SELECT RAISE(ABORT, 'involvement settings are append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS involvement_settings_no_delete
    BEFORE DELETE ON involvement_settings
    BEGIN SELECT RAISE(ABORT, 'involvement settings are append-only'); END""",
    """CREATE TABLE IF NOT EXISTS delegated_data_decisions (
    decision_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    delegation_id TEXT NOT NULL,
    proposal_id TEXT NOT NULL,
    proposal_digest TEXT NOT NULL,
    command TEXT NOT NULL,
    kind TEXT,
    request_digest TEXT NOT NULL,
    terms_digest TEXT NOT NULL,
    effective_level TEXT NOT NULL
        CHECK (effective_level IN ('hands_on', 'escalation', 'autonomous')),
    outcome TEXT NOT NULL CHECK (outcome IN ('approved', 'rejected', 'escalated')),
    reasons TEXT NOT NULL,
    apply_state TEXT NOT NULL CHECK (apply_state IN
        ('intended', 'applied', 'not_applied', 'abandoned', 'unknown')),
    principal_id TEXT NOT NULL,
    run_id TEXT,
    created_at TEXT NOT NULL,
    applied_at TEXT,
    UNIQUE (org_id, project_id, proposal_id, proposal_digest))""",
    """CREATE INDEX IF NOT EXISTS delegated_data_decisions_by_apply_state
    ON delegated_data_decisions(org_id, apply_state)""",
    """CREATE TRIGGER IF NOT EXISTS delegated_data_decisions_fixed_intent
    BEFORE UPDATE ON delegated_data_decisions
    WHEN NEW.decision_id IS NOT OLD.decision_id OR NEW.org_id IS NOT OLD.org_id
      OR NEW.project_id IS NOT OLD.project_id OR NEW.delegation_id IS NOT OLD.delegation_id
      OR NEW.proposal_id IS NOT OLD.proposal_id OR NEW.proposal_digest IS NOT OLD.proposal_digest
      OR NEW.command IS NOT OLD.command OR NEW.kind IS NOT OLD.kind
      OR NEW.request_digest IS NOT OLD.request_digest OR NEW.terms_digest IS NOT OLD.terms_digest
      OR NEW.effective_level IS NOT OLD.effective_level OR NEW.outcome IS NOT OLD.outcome
      OR NEW.reasons IS NOT OLD.reasons OR NEW.principal_id IS NOT OLD.principal_id
      OR NEW.run_id IS NOT OLD.run_id OR NEW.created_at IS NOT OLD.created_at
    BEGIN
      SELECT RAISE(ABORT, 'only apply_state and applied_at of a delegated data decision change');
    END""",
    """CREATE TRIGGER IF NOT EXISTS delegated_data_decisions_no_delete
    BEFORE DELETE ON delegated_data_decisions
    BEGIN SELECT RAISE(ABORT, 'delegated data decisions are kept'); END""",
    """CREATE INDEX IF NOT EXISTS events_agent_reports_by_agent
    ON events(org_id, project_id, json_extract(payload_json,'$.agent'), cursor)
    WHERE event_type='agent.reported'""",
    """CREATE INDEX IF NOT EXISTS events_agent_reports_by_host
    ON events(org_id, project_id, actor_principal_id, json_extract(payload_json,'$.agent'))
    WHERE event_type='agent.reported'""",
    """CREATE INDEX IF NOT EXISTS events_agent_reports_by_ended_run
    ON events(org_id, project_id, json_extract(payload_json,'$.agent'),
    json_extract(payload_json,'$.status.last_run_outcome.run_id'), cursor)
    WHERE event_type='agent.reported'""",
)


def create_schema_104_tables(connection: sqlite3.Connection) -> None:
    """The four tables with their indexes and triggers, and the report indexes. Additive and
    idempotent."""
    # One statement at a time: ``executescript`` would COMMIT the migration's transaction.
    for statement in _STATEMENTS:
        connection.execute(statement)


__all__ = ["create_schema_104_tables"]
