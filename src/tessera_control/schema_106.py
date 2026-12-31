"""Schema 106: the records of the MCP connector hub.

``create_schema_106_tables`` serves fresh databases and the migration alike, so both converge.
It is additive and idempotent:

* ``mcp_connectors``: the third-party servers an organization registered. What was admitted is
  fixed, and a revoked connector stays revoked.
* ``mcp_tool_snapshots``: what a server declared, and its review. At most one is approved.
* ``mcp_tool_policies``: how each tool may be used, pinned to an approved snapshot.
* ``mcp_connections``: whose account is used. Metadata of the sealed secret only.
* ``mcp_grants``: which agent may use a connection in a project. Only revocation changes one.
* ``mcp_oauth_flows``: sign-ins in progress. Holds no verifier, code, token or raw state.
* ``mcp_call_approvals``: a person's decision on one exact call, usable once.
* ``mcp_call_ledger``: one row per call, written before it is sent and completed once. An
  approval is not evidence that a call ran; only a completed ledger row is.
* ``mcp_run_taint``: the append-only labels of a run. None is ever cleared.

No table holds secret material. Rows are never deleted.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable

_EFFECTS = "('read_only', 'write_idempotent', 'write_external', 'destructive_or_financial')"


def _sha(column: str) -> str:
    """A CHECK that a digest column is a lower-case SHA-256. It passes when the column is NULL."""
    return f"CHECK (length({column}) = 64 AND {column} NOT GLOB '*[^0-9a-f]*')"


def _changed(columns: Iterable[str]) -> str:
    return " OR ".join(f"NEW.{column} IS NOT OLD.{column}" for column in columns)


def _no_delete(table: str) -> str:
    return f"""CREATE TRIGGER IF NOT EXISTS {table}_no_delete
    BEFORE DELETE ON {table}
    BEGIN SELECT RAISE(ABORT, '{table} rows are kept'); END"""


_CONNECTOR_IDENTITY = (
    "connector_id",
    "org_id",
    "slug",
    "kind",
    "catalog_key",
    "transport",
    "created_by",
    "created_at",
)
# What the admission digest covers, and the admission itself.
_CONNECTOR_ADMITTED = (
    "endpoint_url",
    "egress_policy_json",
    "egress_policy_sha256",
    "auth_mode",
    "oauth_metadata_json",
    "oauth_metadata_sha256",
    "admission_digest",
    "admitted_by",
    "admitted_at",
)
_SNAPSHOT_CONTENT = (
    "snapshot_id",
    "org_id",
    "connector_id",
    "seq",
    "upstream_catalog_sha256",
    "server_info_json",
    "protocol_version",
    "tools_json",
    "captured_at",
    "created_at",
)
_POLICY_IDENTITY = (
    "policy_id",
    "org_id",
    "connector_id",
    "upstream_name",
    "exposed_name",
    "created_at",
)
_CONNECTION_IDENTITY = (
    "connection_id",
    "org_id",
    "connector_id",
    "principal_kind",
    "owner_principal_id",
    "created_by",
    "created_at",
)
_GRANT_TERMS = (
    "grant_id",
    "org_id",
    "project_id",
    "agent_principal_id",
    "connection_id",
    "connector_id",
    "tool_names_json",
    "tool_class",
    "max_effect_class",
    "allow_unattended",
    "max_calls_per_day",
    "delegating_user_id",
    "granted_by",
    "terms_sha256",
    "expires_at",
    "created_at",
)
_FLOW_START = (
    "flow_id",
    "org_id",
    "state_sha256",
    "connector_id",
    "connection_id",
    "initiating_principal_id",
    "code_challenge",
    "redirect_uri",
    "requested_scopes_json",
    "expires_at",
    "created_at",
)
_APPROVAL_INTENT = (
    "approval_id",
    "org_id",
    "project_id",
    "run_id",
    "call_id",
    "agent_principal_id",
    "connection_id",
    "connector_id",
    "exposed_name",
    "args_sha256",
    "args_preview_json",
    "snapshot_id",
    "tool_sha256",
    "effect_class",
    "taint_labels_json",
    "required_approver_id",
    "owner_decision_request_id",
    "expires_at",
    "created_at",
)
_APPROVAL_DECISION = ("decided_by", "decided_at", "decision_reason")
_CALL_INTENT = (
    "call_id",
    "org_id",
    "project_id",
    "run_id",
    "run_root_id",
    "acting_agent_id",
    "delegating_user_id",
    "on_behalf_of_principal_id",
    "connection_principal_kind",
    "connector_id",
    "connection_id",
    "grant_id",
    "tool_name",
    "upstream_tool_name",
    "snapshot_id",
    "tool_sha256",
    "args_sha256",
    "idempotency_key",
    "idempotency_mode",
    "effect_class",
    "taint_labels_json",
    "approval_id",
    "started_at",
    "created_at",
)
# A refusal may come before these are known. A call that was let through has all of them.
_CALL_REQUIRED = (
    "connection_principal_kind",
    "connector_id",
    "connection_id",
    "grant_id",
    "upstream_tool_name",
    "snapshot_id",
    "tool_sha256",
    "args_sha256",
    "idempotency_mode",
    "effect_class",
)

_STATEMENTS = (
    f"""CREATE TABLE IF NOT EXISTS mcp_connectors (
    connector_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    slug TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('catalog', 'custom')),
    catalog_key TEXT,
    display_name TEXT NOT NULL,
    transport TEXT NOT NULL CHECK (transport = 'streamable_http'),
    endpoint_url TEXT NOT NULL,
    egress_policy_json TEXT NOT NULL,
    egress_policy_sha256 TEXT NOT NULL {_sha("egress_policy_sha256")},
    auth_mode TEXT NOT NULL CHECK (auth_mode IN ('none', 'static_token', 'oauth_pkce')),
    oauth_metadata_json TEXT,
    oauth_metadata_sha256 TEXT {_sha("oauth_metadata_sha256")},
    state TEXT NOT NULL CHECK (state IN ('draft', 'pending_admission', 'active', 'degraded',
        'quarantined', 'revoked')),
    state_reason TEXT,
    admission_digest TEXT {_sha("admission_digest")},
    admitted_by TEXT,
    admitted_at TEXT,
    last_handshake_json TEXT,
    last_used_at TEXT,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    row_version INTEGER NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    UNIQUE (org_id, slug),
    CHECK ((kind = 'catalog') = (catalog_key IS NOT NULL)),
    CHECK ((oauth_metadata_json IS NULL) = (oauth_metadata_sha256 IS NULL)),
    CHECK ((admission_digest IS NULL) = (admitted_at IS NULL)
        AND (admitted_by IS NULL) = (admitted_at IS NULL)),
    CHECK (state NOT IN ('active', 'degraded', 'quarantined') OR admitted_at IS NOT NULL))""",
    """CREATE INDEX IF NOT EXISTS mcp_connectors_by_created
    ON mcp_connectors(org_id, created_at, connector_id)""",
    f"""CREATE TRIGGER IF NOT EXISTS mcp_connectors_fixed
    BEFORE UPDATE ON mcp_connectors
    WHEN {_changed(_CONNECTOR_IDENTITY)}
      OR (OLD.admitted_at IS NOT NULL AND ({_changed(_CONNECTOR_ADMITTED)}))
      OR (OLD.state = 'revoked' AND NEW.state IS NOT 'revoked')
      OR NEW.row_version < OLD.row_version
    BEGIN SELECT RAISE(ABORT, 'an admitted or revoked mcp connector is fixed'); END""",
    _no_delete("mcp_connectors"),
    f"""CREATE TABLE IF NOT EXISTS mcp_tool_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    connector_id TEXT NOT NULL,
    seq INTEGER NOT NULL CHECK (seq >= 1),
    upstream_catalog_sha256 TEXT NOT NULL {_sha("upstream_catalog_sha256")},
    -- What the server said about itself, with the OAuth metadata digest and TLS hosts observed.
    server_info_json TEXT NOT NULL,
    protocol_version TEXT NOT NULL,
    tools_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('pending_review', 'approved', 'rejected',
        'superseded')),
    captured_at TEXT NOT NULL,
    reviewed_by TEXT,
    reviewed_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (connector_id, seq),
    CHECK ((reviewed_by IS NULL) = (reviewed_at IS NULL)),
    CHECK (status NOT IN ('approved', 'rejected') OR reviewed_at IS NOT NULL))""",
    """CREATE INDEX IF NOT EXISTS mcp_tool_snapshots_by_status
    ON mcp_tool_snapshots(org_id, connector_id, status)""",
    """CREATE UNIQUE INDEX IF NOT EXISTS mcp_tool_snapshots_one_approved
    ON mcp_tool_snapshots(connector_id) WHERE status = 'approved'""",
    f"""CREATE TRIGGER IF NOT EXISTS mcp_tool_snapshots_fixed
    BEFORE UPDATE ON mcp_tool_snapshots
    WHEN {_changed(_SNAPSHOT_CONTENT)}
      OR (NEW.status IS NOT OLD.status AND NOT (
          (OLD.status = 'pending_review' AND NEW.status IN ('approved', 'rejected', 'superseded'))
          OR (OLD.status = 'approved' AND NEW.status = 'superseded')))
      OR (OLD.reviewed_at IS NOT NULL AND ({_changed(("reviewed_by", "reviewed_at"))}))
    BEGIN SELECT RAISE(ABORT, 'mcp tool snapshots are immutable once captured'); END""",
    _no_delete("mcp_tool_snapshots"),
    f"""CREATE TABLE IF NOT EXISTS mcp_tool_policies (
    policy_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    connector_id TEXT NOT NULL,
    snapshot_id TEXT NOT NULL,
    upstream_name TEXT NOT NULL,
    exposed_name TEXT NOT NULL,
    alias_set_by TEXT,
    tool_sha256 TEXT NOT NULL {_sha("tool_sha256")},
    effect_class TEXT NOT NULL CHECK (effect_class IN {_EFFECTS}),
    idempotency_mode TEXT NOT NULL
        CHECK (idempotency_mode IN ('native', 'marker_reconcile', 'none')),
    approval_rule TEXT NOT NULL CHECK (approval_rule IN ('default', 'owner_relaxed')),
    data_class_out TEXT NOT NULL
        CHECK (data_class_out IN ('public', 'private_derived', 'private')),
    cost_class TEXT NOT NULL CHECK (cost_class IN ('free', 'metered_provider')),
    enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
    quarantined INTEGER NOT NULL DEFAULT 0 CHECK (quarantined IN (0, 1)),
    set_by TEXT NOT NULL,
    set_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (org_id, exposed_name),
    UNIQUE (connector_id, upstream_name))""",
    f"""CREATE TRIGGER IF NOT EXISTS mcp_tool_policies_fixed
    BEFORE UPDATE ON mcp_tool_policies
    WHEN {_changed(_POLICY_IDENTITY)}
    BEGIN SELECT RAISE(ABORT, 'the tool an mcp policy names is fixed'); END""",
    _no_delete("mcp_tool_policies"),
    f"""CREATE TABLE IF NOT EXISTS mcp_connections (
    connection_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    connector_id TEXT NOT NULL,
    principal_kind TEXT NOT NULL
        CHECK (principal_kind IN ('service_account', 'user_delegated')),
    owner_principal_id TEXT,
    external_account_label TEXT,
    external_account_hash TEXT {_sha("external_account_hash")},
    granted_scopes_json TEXT NOT NULL DEFAULT '[]',
    -- Which sealed secret is in use. The secret itself is never here.
    secret_version INTEGER CHECK (secret_version >= 1),
    kek_id TEXT,
    secret_blob_sha256 TEXT {_sha("secret_blob_sha256")},
    secret_expires_at TEXT,
    state TEXT NOT NULL CHECK (state IN ('pending', 'active', 'reauth_required', 'revoked')),
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    confirmed_at TEXT,
    revoked_at TEXT,
    revoked_by TEXT,
    revoke_reason TEXT,
    CHECK ((principal_kind = 'user_delegated' AND owner_principal_id IS NOT NULL)
        OR (principal_kind = 'service_account' AND owner_principal_id IS NULL)),
    CHECK ((secret_version IS NULL) = (secret_blob_sha256 IS NULL)
        AND (secret_version IS NULL) = (kek_id IS NULL)),
    CHECK (state <> 'active' OR confirmed_at IS NOT NULL),
    CHECK ((state = 'revoked') = (revoked_at IS NOT NULL)))""",
    """CREATE INDEX IF NOT EXISTS mcp_connections_by_connector
    ON mcp_connections(org_id, connector_id, state)""",
    """CREATE INDEX IF NOT EXISTS mcp_connections_by_created
    ON mcp_connections(org_id, created_at, connection_id)""",
    f"""CREATE TRIGGER IF NOT EXISTS mcp_connections_fixed
    BEFORE UPDATE ON mcp_connections
    WHEN OLD.state = 'revoked' OR {_changed(_CONNECTION_IDENTITY)}
    BEGIN SELECT RAISE(ABORT, 'whose account an mcp connection uses is fixed'); END""",
    _no_delete("mcp_connections"),
    f"""CREATE TABLE IF NOT EXISTS mcp_grants (
    grant_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    agent_principal_id TEXT NOT NULL,
    connection_id TEXT NOT NULL,
    connector_id TEXT NOT NULL,
    tool_names_json TEXT,
    tool_class TEXT,
    max_effect_class TEXT NOT NULL CHECK (max_effect_class IN {_EFFECTS}),
    allow_unattended INTEGER NOT NULL CHECK (allow_unattended IN (0, 1)),
    max_calls_per_day INTEGER NOT NULL CHECK (max_calls_per_day >= 0),
    delegating_user_id TEXT,
    granted_by TEXT NOT NULL,
    terms_sha256 TEXT NOT NULL {_sha("terms_sha256")},
    expires_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('active', 'revoked')),
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    revoked_by TEXT,
    revoke_reason TEXT,
    CHECK (allow_unattended = 0 OR max_effect_class = 'read_only'),
    CHECK ((tool_names_json IS NOT NULL) != (tool_class IS NOT NULL)),
    CHECK (granted_by <> agent_principal_id),
    CHECK (delegating_user_id IS NULL OR delegating_user_id = granted_by),
    CHECK ((status = 'revoked') = (revoked_at IS NOT NULL)))""",
    """CREATE INDEX IF NOT EXISTS mcp_grants_by_agent
    ON mcp_grants(org_id, project_id, agent_principal_id, status)""",
    """CREATE INDEX IF NOT EXISTS mcp_grants_by_connection
    ON mcp_grants(org_id, connection_id, status)""",
    f"""CREATE TRIGGER IF NOT EXISTS mcp_grants_terms_fixed
    BEFORE UPDATE ON mcp_grants
    WHEN {_changed(_GRANT_TERMS)}
      OR NOT (OLD.status = 'active' AND NEW.status = 'revoked')
    BEGIN SELECT RAISE(ABORT, 'mcp grant terms are immutable; a grant can only be revoked'); END""",
    _no_delete("mcp_grants"),
    f"""CREATE TABLE IF NOT EXISTS mcp_oauth_flows (
    flow_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    state_sha256 TEXT NOT NULL UNIQUE {_sha("state_sha256")},
    connector_id TEXT NOT NULL,
    connection_id TEXT NOT NULL,
    initiating_principal_id TEXT NOT NULL,
    code_challenge TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    requested_scopes_json TEXT NOT NULL,
    external_account_label TEXT,
    status TEXT NOT NULL
        CHECK (status IN ('pending', 'exchanged', 'confirmed', 'expired', 'failed')),
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    consumed_at TEXT,
    CHECK (status NOT IN ('exchanged', 'confirmed')
        OR (consumed_at IS NOT NULL AND external_account_label IS NOT NULL)))""",
    """CREATE INDEX IF NOT EXISTS mcp_oauth_flows_by_connection
    ON mcp_oauth_flows(org_id, connection_id, status)""",
    f"""CREATE TRIGGER IF NOT EXISTS mcp_oauth_flows_fixed
    BEFORE UPDATE ON mcp_oauth_flows
    WHEN {_changed(_FLOW_START)}
      OR OLD.status IN ('confirmed', 'expired', 'failed')
      OR (OLD.status = 'exchanged' AND NEW.status NOT IN ('confirmed', 'failed'))
      OR (OLD.status = 'pending' AND NEW.status = 'confirmed')
      OR (OLD.consumed_at IS NOT NULL AND NEW.consumed_at IS NOT OLD.consumed_at)
      OR (OLD.external_account_label IS NOT NULL
          AND NEW.external_account_label IS NOT OLD.external_account_label)
    BEGIN SELECT RAISE(ABORT, 'an mcp sign-in is used once and only moves forward'); END""",
    _no_delete("mcp_oauth_flows"),
    f"""CREATE TABLE IF NOT EXISTS mcp_call_approvals (
    approval_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    call_id TEXT NOT NULL UNIQUE,
    agent_principal_id TEXT NOT NULL,
    connection_id TEXT NOT NULL,
    connector_id TEXT NOT NULL,
    exposed_name TEXT NOT NULL,
    args_sha256 TEXT NOT NULL {_sha("args_sha256")},
    args_preview_json TEXT NOT NULL,
    snapshot_id TEXT NOT NULL,
    tool_sha256 TEXT NOT NULL {_sha("tool_sha256")},
    effect_class TEXT NOT NULL CHECK (effect_class IN {_EFFECTS}),
    taint_labels_json TEXT NOT NULL,
    -- The person whose account it is; NULL when any owner may decide.
    required_approver_id TEXT,
    owner_decision_request_id TEXT,
    status TEXT NOT NULL
        CHECK (status IN ('pending', 'approved', 'denied', 'expired', 'consumed')),
    decided_by TEXT,
    decided_at TEXT,
    decision_reason TEXT,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    consumed_at TEXT,
    CHECK (decided_by IS NULL OR decided_by <> agent_principal_id),
    CHECK (decided_by IS NULL OR required_approver_id IS NULL
        OR decided_by = required_approver_id),
    CHECK ((decided_by IS NULL) = (decided_at IS NULL)),
    CHECK (status <> 'pending' OR decided_by IS NULL),
    CHECK (status NOT IN ('approved', 'denied', 'consumed') OR decided_by IS NOT NULL),
    CHECK ((status = 'consumed') = (consumed_at IS NOT NULL)))""",
    """CREATE INDEX IF NOT EXISTS mcp_call_approvals_by_project
    ON mcp_call_approvals(org_id, project_id, status, created_at)""",
    """CREATE TRIGGER IF NOT EXISTS mcp_call_approvals_start_pending
    BEFORE INSERT ON mcp_call_approvals
    WHEN NEW.status <> 'pending'
    BEGIN SELECT RAISE(ABORT, 'an mcp call approval starts pending'); END""",
    f"""CREATE TRIGGER IF NOT EXISTS mcp_call_approvals_single_use
    BEFORE UPDATE ON mcp_call_approvals
    WHEN {_changed(_APPROVAL_INTENT)}
      OR NOT ((OLD.status = 'pending' AND NEW.status IN ('approved', 'denied', 'expired'))
          OR (OLD.status = 'approved' AND NEW.status IN ('consumed', 'expired')))
      OR (OLD.status = 'approved' AND ({_changed(_APPROVAL_DECISION)}))
    BEGIN SELECT RAISE(ABORT, 'an mcp call approval covers one call, once'); END""",
    _no_delete("mcp_call_approvals"),
    f"""CREATE TABLE IF NOT EXISTS mcp_call_ledger (
    call_id TEXT PRIMARY KEY,
    org_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    run_id TEXT NOT NULL,
    run_root_id TEXT NOT NULL,
    acting_agent_id TEXT NOT NULL,
    delegating_user_id TEXT,
    on_behalf_of_principal_id TEXT,
    connection_principal_kind TEXT
        CHECK (connection_principal_kind IN ('service_account', 'user_delegated')),
    connector_id TEXT,
    connection_id TEXT,
    grant_id TEXT,
    tool_name TEXT NOT NULL,
    upstream_tool_name TEXT,
    snapshot_id TEXT,
    tool_sha256 TEXT {_sha("tool_sha256")},
    args_sha256 TEXT {_sha("args_sha256")},
    idempotency_key TEXT,
    idempotency_mode TEXT
        CHECK (idempotency_mode IN ('native', 'marker_reconcile', 'none')),
    effect_class TEXT CHECK (effect_class IN {_EFFECTS}),
    taint_labels_json TEXT NOT NULL,
    approval_id TEXT,
    egress_host TEXT,
    request_bytes INTEGER CHECK (request_bytes >= 0),
    response_bytes INTEGER CHECK (response_bytes >= 0),
    outcome TEXT NOT NULL CHECK (outcome IN ('intent', 'succeeded', 'failed_definite',
        'outcome_unknown', 'refused')),
    refusal_code TEXT,
    result_sha256 TEXT {_sha("result_sha256")},
    result_json TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    created_at TEXT NOT NULL,
    CHECK (outcome = 'refused'
        OR ({" AND ".join(f"{column} IS NOT NULL" for column in _CALL_REQUIRED)})),
    CHECK ((outcome = 'refused') = (refusal_code IS NOT NULL)),
    CHECK ((outcome = 'intent') = (finished_at IS NULL)))""",
    """CREATE UNIQUE INDEX IF NOT EXISTS mcp_call_ledger_by_key
    ON mcp_call_ledger(project_id, idempotency_key) WHERE idempotency_key IS NOT NULL""",
    """CREATE UNIQUE INDEX IF NOT EXISTS mcp_call_ledger_by_approval
    ON mcp_call_ledger(approval_id) WHERE approval_id IS NOT NULL""",
    """CREATE INDEX IF NOT EXISTS mcp_call_ledger_by_project
    ON mcp_call_ledger(org_id, project_id, created_at, call_id)""",
    """CREATE INDEX IF NOT EXISTS mcp_call_ledger_by_grant
    ON mcp_call_ledger(grant_id, created_at)""",
    """CREATE TRIGGER IF NOT EXISTS mcp_call_ledger_starts_as_intent
    BEFORE INSERT ON mcp_call_ledger
    WHEN NEW.outcome NOT IN ('intent', 'refused')
    BEGIN SELECT RAISE(ABORT, 'an mcp call is recorded before it is sent'); END""",
    f"""CREATE TRIGGER IF NOT EXISTS mcp_call_ledger_completed_once
    BEFORE UPDATE ON mcp_call_ledger
    WHEN OLD.outcome <> 'intent' OR NEW.outcome = 'intent' OR {_changed(_CALL_INTENT)}
    BEGIN SELECT RAISE(ABORT, 'an mcp call is completed once and its intent is fixed'); END""",
    _no_delete("mcp_call_ledger"),
    """CREATE TABLE IF NOT EXISTS mcp_run_taint (
    org_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    run_root_id TEXT NOT NULL,
    label TEXT NOT NULL,
    source_call_id TEXT,
    set_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_root_id, label))""",
    """CREATE TRIGGER IF NOT EXISTS mcp_run_taint_no_update
    BEFORE UPDATE ON mcp_run_taint
    BEGIN SELECT RAISE(ABORT, 'mcp run taint is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS mcp_run_taint_no_delete
    BEFORE DELETE ON mcp_run_taint
    BEGIN SELECT RAISE(ABORT, 'mcp run taint is append-only'); END""",
)


def create_schema_106_tables(connection: sqlite3.Connection) -> None:
    """The nine tables with their indexes and triggers. Additive and idempotent."""
    # One statement at a time: ``executescript`` would COMMIT the migration's transaction.
    for statement in _STATEMENTS:
        connection.execute(statement)


__all__ = ["create_schema_106_tables"]
