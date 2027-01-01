"""Schema 106: the MCP connector hub's tables, their constraints and immutability triggers."""

from __future__ import annotations

import sqlite3

import pytest
from campaign_fixture import Env

from tessera_control import schema_106
from tessera_control.migrations import (
    LATEST_SCHEMA_VERSION,
    MCP_CONNECTOR_SCHEMA_VERSION,
    migrate_database,
    migrate_mcp_connector_schema,
)
from tessera_control.store import _connect, initialize_state, migrate_state

TABLES = (
    "mcp_connectors",
    "mcp_tool_snapshots",
    "mcp_tool_policies",
    "mcp_connections",
    "mcp_grants",
    "mcp_oauth_flows",
    "mcp_call_approvals",
    "mcp_call_ledger",
    "mcp_run_taint",
)
AT, LATER = "2026-12-01T00:00:00.000000Z", "2026-12-02T00:00:00.000000Z"
SHA, OTHER = "a" * 64, "b" * 64

ROWS = {
    "mcp_connectors": {
        "connector_id": "c1", "org_id": "org", "slug": "chat", "kind": "custom",
        "display_name": "Chat", "transport": "streamable_http",
        "endpoint_url": "https://mcp.chat.example/", "egress_policy_json": "[]",
        "egress_policy_sha256": SHA, "auth_mode": "none", "state": "active",
        "admission_digest": SHA, "admitted_by": "owner", "admitted_at": AT,
        "created_by": "owner", "created_at": AT, "updated_at": AT,
    },
    "mcp_tool_snapshots": {
        "snapshot_id": "s1", "org_id": "org", "connector_id": "c1", "seq": 1,
        "upstream_catalog_sha256": SHA, "server_info_json": "{}", "protocol_version": "1",
        "tools_json": "[]", "status": "pending_review", "captured_at": AT, "created_at": AT,
    },
    "mcp_tool_policies": {
        "policy_id": "p1", "org_id": "org", "connector_id": "c1", "snapshot_id": "s1",
        "upstream_name": "post", "exposed_name": "mcp_chat_post", "tool_sha256": SHA,
        "effect_class": "write_external", "idempotency_mode": "none",
        "approval_rule": "default", "data_class_out": "private", "cost_class": "free",
        "enabled": 1, "set_by": "owner", "set_at": AT, "created_at": AT,
    },
    "mcp_connections": {
        "connection_id": "l1", "org_id": "org", "connector_id": "c1",
        "principal_kind": "user_delegated", "owner_principal_id": "person", "state": "pending",
        "created_by": "person", "created_at": AT,
    },
    "mcp_grants": {
        "grant_id": "g1", "org_id": "org", "project_id": "project", "agent_principal_id": "agent",
        "connection_id": "l1", "connector_id": "c1", "tool_names_json": '["mcp_chat_post"]',
        "max_effect_class": "write_external", "allow_unattended": 0, "max_calls_per_day": 5,
        "delegating_user_id": "person", "granted_by": "person", "terms_sha256": SHA,
        "expires_at": LATER, "status": "active", "created_at": AT,
    },
    "mcp_oauth_flows": {
        "flow_id": "f1", "org_id": "org", "state_sha256": SHA, "connector_id": "c1",
        "connection_id": "l1", "initiating_principal_id": "person", "code_challenge": "x",
        "redirect_uri": "https://tessera.example/", "requested_scopes_json": "[]",
        "status": "pending", "expires_at": LATER, "created_at": AT,
    },
    "mcp_call_approvals": {
        "approval_id": "a1", "org_id": "org", "project_id": "project", "run_id": "r1",
        "call_id": "k1", "agent_principal_id": "agent", "connection_id": "l1",
        "connector_id": "c1", "exposed_name": "mcp_chat_post", "args_sha256": SHA,
        "args_preview_json": "{}", "snapshot_id": "s1", "tool_sha256": SHA,
        "effect_class": "write_external", "taint_labels_json": "[]",
        "required_approver_id": "person", "status": "pending", "expires_at": LATER,
        "created_at": AT,
    },
    "mcp_call_ledger": {
        "call_id": "k1", "org_id": "org", "project_id": "project", "run_id": "r1",
        "run_root_id": "r1", "acting_agent_id": "agent",
        "connection_principal_kind": "user_delegated", "connector_id": "c1",
        "connection_id": "l1", "grant_id": "g1", "tool_name": "mcp_chat_post",
        "upstream_tool_name": "post", "snapshot_id": "s1", "tool_sha256": SHA,
        "args_sha256": SHA, "idempotency_key": "key", "idempotency_mode": "none",
        "effect_class": "write_external", "taint_labels_json": "[]", "outcome": "intent",
        "started_at": AT, "created_at": AT,
    },
    "mcp_run_taint": {
        "org_id": "org", "project_id": "project", "run_root_id": "r1", "label": "ext_untrusted",
        "set_at": AT, "created_at": AT,
    },
}  # fmt: skip


def _insert(db, table, **changes):
    row = {**ROWS[table], **changes}
    marks = ", ".join(f":{name}" for name in row)
    db.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES ({marks})", row)


@pytest.fixture
def db():
    connection = sqlite3.connect(":memory:", isolation_level=None)
    schema_106.create_schema_106_tables(connection)
    for table in TABLES:
        _insert(connection, table)
    yield connection
    connection.close()


def _refused(db, statement, match="CHECK"):
    with pytest.raises(sqlite3.IntegrityError, match=match):
        db.execute(statement)


def _objects(path):
    with sqlite3.connect(path) as connection:
        return connection.execute(
            "SELECT type, name, sql FROM sqlite_schema ORDER BY type, name"
        ).fetchall()


def _to_105(path):
    with sqlite3.connect(path) as connection:
        for table in TABLES:
            connection.execute(f"DROP TABLE {table}")
        connection.execute("UPDATE schema_meta SET schema_version=105")


# -- the migration ----------------------------------------------------------------------------


def test_upgrade_from_105_equals_a_fresh_database(tmp_path):
    assert MCP_CONNECTOR_SCHEMA_VERSION == 106 and LATEST_SCHEMA_VERSION == 107
    for name in ("fresh", "old"):
        initialize_state(tmp_path / name)
    fresh, old = (tmp_path / name / "tessera.sqlite3" for name in ("fresh", "old"))
    _to_105(old)
    assert _objects(old) != _objects(fresh)
    assert migrate_state(tmp_path / "old") == LATEST_SCHEMA_VERSION
    assert _objects(old) == _objects(fresh)
    assert {name for kind, name, _ in _objects(fresh) if kind == "table"} >= set(TABLES)


def test_upgrade_keeps_every_row_and_a_repeat_changes_nothing(tmp_path):
    env = Env(tmp_path)
    path = env.state / "tessera.sqlite3"
    _to_105(path)
    events = [tuple(row) for row in env.query("SELECT * FROM events")]
    assert events
    assert migrate_database(path, _connect) == LATEST_SCHEMA_VERSION
    assert [tuple(row) for row in env.query("SELECT * FROM events")] == events
    with _connect(path) as connection:
        _insert(connection, "mcp_run_taint")
    objects = _objects(path)
    connection = _connect(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        migrate_mcp_connector_schema(connection)
        connection.execute("COMMIT")
    finally:
        connection.close()
    assert _objects(path) == objects
    assert env.query("SELECT count(*) FROM mcp_run_taint")[0][0] == 1


def test_a_failed_upgrade_leaves_the_105_database(tmp_path, monkeypatch):
    initialize_state(tmp_path / "state")
    path = tmp_path / "state" / "tessera.sqlite3"
    _to_105(path)
    before = _objects(path)
    broken = (*schema_106._STATEMENTS[:5], "CREATE TABLE broken (")
    monkeypatch.setattr(schema_106, "_STATEMENTS", broken)
    with pytest.raises(sqlite3.OperationalError):
        migrate_database(path, _connect)
    assert _objects(path) == before
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT schema_version FROM schema_meta").fetchone() == (105,)


@pytest.mark.parametrize("table", TABLES)
def test_every_table_has_its_tenant_and_time_and_keeps_its_rows(db, table):
    columns = {row[1]: row[3] for row in db.execute(f"PRAGMA table_info({table})")}
    assert columns["org_id"] == columns["created_at"] == 1  # NOT NULL
    _refused(db, f"DELETE FROM {table}", "kept|append-only")


def test_no_column_could_hold_a_secret(db):
    names = {row[1] for table in TABLES for row in db.execute(f"PRAGMA table_info({table})")}
    assert {name for name in names if "secret" in name} == {
        "secret_version",
        "secret_blob_sha256",
        "secret_expires_at",
    }
    assert not {n for n in names if "token" in n or "verifier" in n or n in ("code", "state_value")}


# -- constraints ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("table", "changes"),
    [
        ("mcp_connectors", {"transport": "stdio"}),
        ("mcp_connectors", {"transport": "sse"}),
        ("mcp_connectors", {"kind": "other"}),
        ("mcp_connectors", {"kind": "catalog"}),  # without its catalog key
        ("mcp_connectors", {"auth_mode": "basic"}),
        ("mcp_connectors", {"state": "admitted"}),
        ("mcp_connectors", {"admission_digest": None, "admitted_by": None, "admitted_at": None}),
        ("mcp_connectors", {"egress_policy_sha256": "A" * 64}),
        ("mcp_tool_snapshots", {"seq": 0}),
        ("mcp_tool_snapshots", {"status": "approved"}),  # without its reviewer
        ("mcp_tool_policies", {"effect_class": "harmless"}),
        ("mcp_tool_policies", {"data_class_out": "sealed"}),
        ("mcp_connections", {"owner_principal_id": None}),
        ("mcp_connections", {"principal_kind": "service_account"}),
        ("mcp_connections", {"principal_kind": "robot"}),
        ("mcp_connections", {"state": "active"}),  # without a confirmation
        ("mcp_connections", {"secret_version": 1}),  # without its digest
        ("mcp_grants", {"allow_unattended": 1}),  # above read_only
        ("mcp_grants", {"tool_names_json": None}),
        ("mcp_grants", {"tool_class": "read_only"}),  # besides tool names
        ("mcp_grants", {"max_calls_per_day": -1}),
        ("mcp_grants", {"granted_by": "agent", "delegating_user_id": None}),
        ("mcp_grants", {"granted_by": "someone_else"}),
        ("mcp_oauth_flows", {"status": "consumed"}),
        ("mcp_oauth_flows", {"status": "confirmed"}),  # never used
        ("mcp_call_ledger", {"grant_id": None}),
        ("mcp_call_ledger", {"outcome": "refused"}),  # without a code
        ("mcp_call_ledger", {"finished_at": AT}),
    ],
)
def test_constraints(table, changes):
    connection = sqlite3.connect(":memory:")
    schema_106.create_schema_106_tables(connection)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        _insert(connection, table, **changes)
    _insert(connection, table)  # the row is good but for the change
    connection.close()


def test_a_grant_needs_an_expiry_and_may_be_unattended_for_reads(db):
    with pytest.raises(sqlite3.IntegrityError, match="NOT NULL"):
        _insert(db, "mcp_grants", grant_id="g2", expires_at=None)
    _insert(db, "mcp_grants", grant_id="g3", allow_unattended=1, max_effect_class="read_only")
    _insert(db, "mcp_grants", grant_id="g4", tool_names_json=None, tool_class="read_only")
    _insert(
        db, "mcp_connections", connection_id="l2", principal_kind="service_account",
        owner_principal_id=None,
    )  # fmt: skip


@pytest.mark.parametrize(
    ("table", "changes"),
    [
        ("mcp_connectors", {"connector_id": "c2"}),
        ("mcp_tool_snapshots", {"snapshot_id": "s2"}),
        ("mcp_tool_policies", {"policy_id": "p2", "connector_id": "c2", "upstream_name": "x"}),
        ("mcp_tool_policies", {"policy_id": "p2", "exposed_name": "mcp_chat_other"}),
        ("mcp_oauth_flows", {"flow_id": "f2"}),
        ("mcp_call_approvals", {"approval_id": "a2"}),
        ("mcp_call_ledger", {"call_id": "k2"}),
        ("mcp_run_taint", {"label": "ext_untrusted"}),
    ],
)
def test_unique_keys(db, table, changes):
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        _insert(db, table, **changes)


def test_unique_keys_are_scoped(db):
    _insert(db, "mcp_connectors", connector_id="c2", org_id="org2")
    _insert(db, "mcp_tool_policies", policy_id="p2", org_id="org2", connector_id="c2")
    _insert(db, "mcp_call_ledger", call_id="k2", project_id="project2")
    for ident in ("k3", "k4"):  # calls without a key do not collide
        _insert(db, "mcp_call_ledger", call_id=ident, idempotency_key=None)


# -- triggers ---------------------------------------------------------------------------------


def _changes(table, columns):
    return [(table, column) for column in columns]


@pytest.mark.parametrize(
    ("table", "column"),
    [
        *_changes("mcp_connectors", schema_106._CONNECTOR_IDENTITY),
        *_changes("mcp_connectors", schema_106._CONNECTOR_ADMITTED),
        *_changes("mcp_tool_snapshots", schema_106._SNAPSHOT_CONTENT),
        *_changes("mcp_tool_policies", schema_106._POLICY_IDENTITY),
        *_changes("mcp_connections", schema_106._CONNECTION_IDENTITY),
        *_changes("mcp_grants", schema_106._GRANT_TERMS),
        *_changes("mcp_oauth_flows", schema_106._FLOW_START),
        *_changes("mcp_call_approvals", schema_106._APPROVAL_INTENT),
        *_changes("mcp_call_ledger", schema_106._CALL_INTENT),
    ],
)
def test_fixed_columns_stay_even_in_a_legal_step(db, table, column):
    step = {
        "mcp_connectors": "state='degraded'",
        "mcp_tool_snapshots": "status='superseded'",
        "mcp_tool_policies": "quarantined=1",
        "mcp_connections": "state='reauth_required'",
        "mcp_grants": f"status='revoked', revoked_at='{AT}'",
        "mcp_oauth_flows": "status='failed'",
        "mcp_call_approvals": "status='expired'",
        "mcp_call_ledger": f"outcome='succeeded', finished_at='{AT}'",
    }[table]
    _refused(
        db, f"UPDATE {table} SET {step}, {column}='changed'",
        "fixed|immutable|moves forward|one call, once",
    )  # fmt: skip
    db.execute(f"UPDATE {table} SET {step}")


def test_a_draft_connector_may_change_and_a_revoked_one_may_not_return(db):
    _insert(
        db, "mcp_connectors", connector_id="c2", slug="draft", state="draft",
        admission_digest=None, admitted_by=None, admitted_at=None,
    )  # fmt: skip
    db.execute("UPDATE mcp_connectors SET endpoint_url='https://x.example/' WHERE slug='draft'")
    db.execute("UPDATE mcp_connectors SET state='revoked'")
    _refused(db, "UPDATE mcp_connectors SET state='active' WHERE slug='chat'", "fixed")


def test_a_snapshot_is_reviewed_once_and_only_one_is_approved(db):
    approve = "UPDATE mcp_tool_snapshots SET status='approved', reviewed_by='o', reviewed_at='t'"
    db.execute(approve)
    _insert(db, "mcp_tool_snapshots", snapshot_id="s2", seq=2)
    _refused(db, approve + " WHERE snapshot_id='s2'", "UNIQUE")
    first = "UPDATE mcp_tool_snapshots SET {} WHERE snapshot_id='s1'"
    _refused(db, first.format("reviewed_by='other'"), "immutable")
    for status in ("pending_review", "rejected"):
        _refused(db, first.format(f"status='{status}'"), "immutable")
    db.execute(first.format("status='superseded'"))
    _refused(db, first.format("status='approved'"), "immutable")
    db.execute(approve + " WHERE snapshot_id='s2'")


def test_a_grant_is_only_ever_revoked(db):
    _refused(db, "UPDATE mcp_grants SET revoke_reason='x'", "immutable")
    db.execute(f"UPDATE mcp_grants SET status='revoked', revoked_at='{AT}', revoked_by='person'")
    _refused(db, "UPDATE mcp_grants SET status='active', revoked_at=NULL", "immutable")
    _refused(db, "UPDATE mcp_grants SET revoked_by='other'", "immutable")


def test_a_revoked_connection_never_changes_again(db):
    db.execute(f"UPDATE mcp_connections SET state='revoked', revoked_at='{AT}'")
    _refused(db, "UPDATE mcp_connections SET state='pending', revoked_at=NULL", "fixed")


def test_a_sign_in_is_used_once_and_only_moves_forward(db):
    _refused(
        db,
        f"UPDATE mcp_oauth_flows SET status='confirmed', consumed_at='{AT}', "
        "external_account_label='x'",
        "moves forward",
    )
    db.execute(f"UPDATE mcp_oauth_flows SET consumed_at='{AT}'")
    _refused(db, f"UPDATE mcp_oauth_flows SET consumed_at='{LATER}'", "used once")
    db.execute("UPDATE mcp_oauth_flows SET status='exchanged', external_account_label='x'")
    _refused(db, "UPDATE mcp_oauth_flows SET external_account_label='y'", "moves forward")
    _refused(db, "UPDATE mcp_oauth_flows SET status='pending'", "moves forward")
    db.execute("UPDATE mcp_oauth_flows SET status='confirmed'")
    _refused(db, "UPDATE mcp_oauth_flows SET status='exchanged'", "moves forward")


APPROVE = f"UPDATE mcp_call_approvals SET status='approved', decided_by='person', decided_at='{AT}'"
CONSUME = f"UPDATE mcp_call_approvals SET status='consumed', consumed_at='{AT}'"


def test_an_approval_is_decided_and_used_once(db):
    with pytest.raises(sqlite3.IntegrityError, match="starts pending"):
        _insert(db, "mcp_call_approvals", approval_id="a2", call_id="k2", status="approved",
                decided_by="person", decided_at=AT)  # fmt: skip
    _refused(db, CONSUME, "once")
    db.execute(APPROVE)
    _refused(db, APPROVE, "once")
    _refused(db, CONSUME + ", decided_by='other'", "once")
    db.execute(CONSUME)
    for again in (CONSUME, APPROVE, "UPDATE mcp_call_approvals SET status='pending'"):
        _refused(db, again, "once")


@pytest.mark.parametrize("status", ["denied", "expired"])
def test_a_finished_approval_never_returns(db, status):
    decided = f", decided_by='person', decided_at='{AT}'" if status == "denied" else ""
    db.execute(f"UPDATE mcp_call_approvals SET status='{status}'{decided}")
    for next_status in ("pending", "approved", "consumed"):
        _refused(db, f"UPDATE mcp_call_approvals SET status='{next_status}'", "once")


def test_only_the_required_approver_and_never_the_agent_decides(db):
    _refused(db, APPROVE.replace("'person'", "'owner'"))
    _insert(db, "mcp_call_approvals", approval_id="a2", call_id="k2", required_approver_id=None)
    _refused(db, APPROVE.replace("'person'", "'agent'") + " WHERE approval_id='a2'")


@pytest.mark.parametrize(
    "outcome", ["succeeded", "failed_definite", "outcome_unknown", "refused"]
)  # fmt: skip
def test_a_call_ends_once(db, outcome):
    code = ", refusal_code='killed'" if outcome == "refused" else ""
    _refused(db, "UPDATE mcp_call_ledger SET egress_host='x.example'", "completed once")
    db.execute(f"UPDATE mcp_call_ledger SET outcome='{outcome}', finished_at='{AT}'{code}")
    for change in (
        "outcome='intent', finished_at=NULL, refusal_code=NULL",
        "outcome='succeeded', refusal_code=NULL",
        "result_json='{}'",
    ):
        _refused(db, f"UPDATE mcp_call_ledger SET {change}", "completed once")


def test_a_call_is_never_first_recorded_as_done(db):
    with pytest.raises(sqlite3.IntegrityError, match="before it is sent"):
        _insert(
            db, "mcp_call_ledger", call_id="k2", idempotency_key=None, outcome="succeeded",
            finished_at=AT,
        )  # fmt: skip
    _insert(
        db, "mcp_call_ledger", call_id="k3", idempotency_key=None, outcome="refused",
        refusal_code="no_grant", finished_at=AT, grant_id=None, connection_id=None,
    )  # fmt: skip


def test_taint_is_append_only(db):
    _refused(db, "UPDATE mcp_run_taint SET label='ext_malformed'", "append-only")
    _insert(db, "mcp_run_taint", label="ext_private:l1")
