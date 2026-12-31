"""Schema 104: the owner inbox, decision request, involvement and delegated data tables."""

from __future__ import annotations

import sqlite3

import pytest
from campaign_fixture import Env

from tessera_control.migrations import (
    LATEST_SCHEMA_VERSION,
    OWNER_INBOX_SCHEMA_VERSION,
    migrate_database,
    migrate_owner_inbox_schema,
)
from tessera_control.recovery import _table_shapes
from tessera_control.store import _connect, initialize_state, migrate_state

NEW_TABLES = (
    "owner_inbox_state",
    "owner_decision_requests",
    "involvement_settings",
    "delegated_data_decisions",
)
REPORT_INDEXES = (
    "events_agent_reports_by_agent",
    "events_agent_reports_by_host",
    "events_agent_reports_by_ended_run",
)
AT = "2026-12-01T00:00:00Z"
SETTING = (
    "INSERT INTO involvement_settings (setting_id, org_id, project_id, scope_kind, scope_id, "
    "level, revision, set_by, reason, created_at) "
    "VALUES (?,'org','project','agent','chem',?,?,'owner','why',?)"
)


def _to_103(path) -> None:
    """The schema 103 shape: a fresh database without this version's tables and indexes."""
    with sqlite3.connect(path) as db:
        for table in NEW_TABLES:
            db.execute(f"DROP TABLE {table}")
        for index in REPORT_INDEXES:
            db.execute(f"DROP INDEX {index}")
        db.execute("UPDATE schema_meta SET schema_version=103")


def _shapes(path):
    with sqlite3.connect(path) as db:
        return _table_shapes(db)


def _objects(path):
    """Every table, index and trigger with its exact SQL (the shapes leave out CHECK text)."""
    with sqlite3.connect(path) as db:
        return db.execute(
            "SELECT type, name, sql FROM sqlite_schema ORDER BY type, name"
        ).fetchall()


def _rows(path):
    """Every row of every table except the two the migration itself writes."""
    with sqlite3.connect(path) as db:
        names = [r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")]
        return {
            name: db.execute(f'SELECT * FROM "{name}"').fetchall()
            for name in names
            if name not in (*NEW_TABLES, "schema_meta", "sqlite_sequence")
        }


@pytest.fixture
def env(tmp_path):
    env = Env(tmp_path)
    env.approved()
    env.path = env.state / "tessera.sqlite3"
    return env


def test_upgrade_adds_the_tables_and_preserves_every_row(env):
    assert OWNER_INBOX_SCHEMA_VERSION == 104 and LATEST_SCHEMA_VERSION == 105
    _to_103(env.path)
    before = _rows(env.path)
    assert before["campaigns"] and before["campaign_approvals"] and before["events"]
    assert migrate_database(env.path, _connect) == LATEST_SCHEMA_VERSION
    after = _rows(env.path)
    assert {name: after[name] for name in before if name != "system_state"} == {
        name: rows for name, rows in before.items() if name != "system_state"
    }
    with _connect(env.path) as db:
        stored = db.execute("SELECT schema_version FROM schema_meta").fetchone()[0]
        assert stored == LATEST_SCHEMA_VERSION
        for table in NEW_TABLES:
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_fresh_and_migrated_schemas_are_identical(tmp_path):
    fresh, migrated = tmp_path / "fresh", tmp_path / "migrated"
    initialize_state(fresh)
    initialize_state(migrated)
    _to_103(migrated / "tessera.sqlite3")
    assert _shapes(migrated / "tessera.sqlite3") != _shapes(fresh / "tessera.sqlite3")
    assert migrate_state(migrated) == LATEST_SCHEMA_VERSION
    assert _shapes(migrated / "tessera.sqlite3") == _shapes(fresh / "tessera.sqlite3")
    assert _objects(migrated / "tessera.sqlite3") == _objects(fresh / "tessera.sqlite3")


def test_a_second_run_changes_nothing(env):
    _to_103(env.path)
    migrate_database(env.path, _connect)
    with _connect(env.path) as db:
        db.execute(SETTING, ("set-1", "autonomous", 1, AT))
    objects = _objects(env.path)
    connection = _connect(env.path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        migrate_owner_inbox_schema(connection)
        connection.execute("COMMIT")
    finally:
        connection.close()
    assert _objects(env.path) == objects
    assert env.query("SELECT count(*) FROM involvement_settings")[0][0] == 1


def test_a_failed_upgrade_leaves_the_103_database(env, monkeypatch):
    from tessera_control import schema_104

    _to_103(env.path)
    before = _objects(env.path)
    monkeypatch.setattr(
        schema_104, "_STATEMENTS", (*schema_104._STATEMENTS[:3], "CREATE TABLE broken (")
    )
    with pytest.raises(sqlite3.OperationalError):
        migrate_database(env.path, _connect)
    assert _objects(env.path) == before
    assert env.query("SELECT schema_version FROM schema_meta")[0][0] == 103


def test_involvement_settings_are_an_append_only_history(env):
    with _connect(env.path) as db:
        db.execute(SETTING, ("set-1", "hands_on", 1, AT))
        db.execute(SETTING, ("set-2", "autonomous", 2, AT))
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute(SETTING, ("set-3", "escalation", 2, AT))
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            db.execute(SETTING, ("set-3", "sometimes", 3, AT))
        for statement in (
            "UPDATE involvement_settings SET level='escalation'",
            "DELETE FROM involvement_settings",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                db.execute(statement)


def test_request_and_apply_states_are_closed_sets(env):
    request = (
        "INSERT INTO owner_decision_requests (request_id, org_id, project_id, subject_kind, "
        "subject_id, subject_digest, title, question, reasons_json, risk, context_digests_json, "
        "state, created_at, updated_at) "
        "VALUES (?,'org','project','campaign','c1','d','t','q','[]','low','[]',?,?,?)"
    )
    decision = (
        "INSERT INTO delegated_data_decisions (decision_id, org_id, project_id, delegation_id, "
        "proposal_id, proposal_digest, command, request_digest, terms_digest, effective_level, "
        "outcome, reasons, apply_state, principal_id, created_at) VALUES "
        "(?,'org','project','deleg',?,'d','approve','r','t','escalation','approved','[]',?,"
        "'principal',?)"
    )
    with _connect(env.path) as db:
        db.execute(request, ("r1", "open", AT, AT))
        assert db.execute("SELECT revision FROM owner_decision_requests").fetchone()[0] == 1
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            db.execute(request, ("r2", "approved", AT, AT))
        db.execute(decision, ("d1", "prop-1", "intended", AT))
        db.execute("UPDATE delegated_data_decisions SET apply_state='applied', applied_at=?", (AT,))
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            db.execute(decision, ("d2", "prop-2", "done", AT))
        for state in ("not_applied", "abandoned", "unknown"):
            db.execute(decision, ("d-" + state, "prop-" + state, state, AT))


def test_a_request_keeps_claims_apart_and_its_timeout_fallback_closed(env):
    insert = (
        "INSERT INTO owner_decision_requests (request_id, org_id, project_id, subject_kind, "
        "subject_id, subject_digest, title, question, reasons_json, risk, cost_cents, "
        "server_cost_cents, server_risk, on_timeout, context_digests_json, state, created_at, "
        "updated_at) VALUES (?,'org','project','campaign','c1','d','t','q','[]',?,?,?,?,?,'[]',"
        "'open',?,?)"
    )
    with _connect(env.path) as db:
        db.execute(insert, ("ok", "high", 900, 10, "low", "wait", AT, AT))
        row = db.execute(
            "SELECT risk, cost_cents, server_cost_cents, server_risk, on_timeout, requested_by "
            "FROM owner_decision_requests WHERE request_id='ok'"
        ).fetchone()
        assert tuple(row) == ("high", 900, 10, "low", "wait", None)
        for index, bad in enumerate(
            [
                ("severe", 1, None, "low", None),  # a risk outside the four levels
                ("low", -1, None, "low", None),  # a negative claimed cost
                ("low", 1, -1, "low", None),  # a negative server cost
                ("low", 1, None, "severe", None),  # a server risk outside the four levels
                ("low", 1, None, "low", "approve"),  # a timeout fallback that approves
                ("low", 1, None, "low", "expire"),  # a value outside the fixed vocabulary
            ]
        ):
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                db.execute(insert, (f"bad-{index}", *bad, AT, AT))
        for fallback in ("stop", "continue_without", None):
            db.execute(insert, (f"ok-{fallback}", "low", None, None, "low", fallback, AT, AT))


def test_a_delegated_decision_is_one_per_proposal_and_its_intent_never_changes(env):
    insert = (
        "INSERT INTO delegated_data_decisions (decision_id, org_id, project_id, delegation_id, "
        "proposal_id, proposal_digest, command, request_digest, terms_digest, effective_level, "
        "outcome, reasons, apply_state, principal_id, created_at) VALUES "
        "(?,'org','project','deleg',?,?,'approve','r','t',?,?,?,'intended','principal',?)"
    )
    with _connect(env.path) as db:
        db.execute(insert, ("d1", "prop-1", "dig-1", "escalation", "approved", "[]", AT))
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            db.execute(insert, ("d2", "prop-1", "dig-1", "escalation", "rejected", "[]", AT))
        db.execute(insert, ("d3", "prop-1", "dig-2", "escalation", "rejected", "[]", AT))
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            db.execute(insert, ("d4", "prop-4", "dig-4", "sometimes", "approved", "[]", AT))
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            db.execute(insert, ("d5", "prop-5", "dig-5", "escalation", "maybe", "[]", AT))
        db.execute(
            "UPDATE delegated_data_decisions SET apply_state='unknown' WHERE decision_id='d1'"
        )
        for change in (
            "outcome='rejected'",
            "proposal_digest='other'",
            "request_digest='other'",
            "terms_digest='other'",
            "command='reject'",
            "effective_level='autonomous'",
            "principal_id='other'",
        ):
            with pytest.raises(sqlite3.IntegrityError, match="only apply_state and applied_at"):
                db.execute(f"UPDATE delegated_data_decisions SET {change} WHERE decision_id='d1'")
        with pytest.raises(sqlite3.IntegrityError, match="kept"):
            db.execute("DELETE FROM delegated_data_decisions WHERE decision_id='d1'")


def test_involvement_settings_record_who_set_them_by_kind(env):
    insert = (
        "INSERT INTO involvement_settings (setting_id, org_id, project_id, scope_kind, scope_id, "
        "level, revision, set_by, set_by_kind, reason, created_at) "
        "VALUES (?,'org','project','agent','chem','hands_on',?,'owner',?,'why',?)"
    )
    with _connect(env.path) as db:
        for revision, kind in enumerate(("human", "agent", "service", None), start=1):
            db.execute(insert, (f"set-{revision}", revision, kind, AT))
        with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
            db.execute(insert, ("set-9", 9, "robot", AT))


def test_the_inbox_state_keeps_who_closed_an_item_and_what_was_closed(env):
    _to_103(env.path)
    migrate_database(env.path, _connect)
    with _connect(env.path) as db:
        columns = {row["name"]: row["notnull"] for row in db.execute(
            "PRAGMA table_info(owner_inbox_state)"
        )}  # fmt: skip
        closure = ("closed_at", "closed_by", "closed_reason", "closed_digest")
        assert [columns[name] for name in closure] == [0, 0, 0, 0]


def test_reports_are_looked_up_by_index(env):
    """The inbox and the owner alerts must not read every report that was ever made."""
    from tessera_control.agent_talk import AgentTalkStore, reported_names

    talk = AgentTalkStore(env.state)
    seen: list[str] = []
    with _connect(env.path) as db:
        org, project, host = db.execute(
            "SELECT org_id, project_id, actor_principal_id FROM events LIMIT 1"
        ).fetchone()
        for agent in ("chem", "physics", "chem"):
            db.execute(
                "INSERT INTO events (org_id, project_id, event_type, resource_revision, "
                "actor_principal_id, created_at, payload_json) "
                "VALUES (?,?,'agent.reported',1,?,?,?)",
                (org, project, host, AT, f'{{"agent":"{agent}","status":{{"open_runs":[]}}}}'),
            )
        actor = {"org_id": org}
        asked = [{"cursor": 1, "actor_principal_id": host, "payload_json": '{"run_id": "r-1"}'}]
        db.set_trace_callback(seen.append)
        assert list(reported_names(db, org, project)) == ["chem", "physics"]
        assert list(reported_names(db, org, project, host=host)) == ["chem", "physics"]
        talk._latest_report(db, actor, project, "chem")
        assert talk._holder(db, actor, project, "chem") == host
        assert talk._ended_questions(db, actor, project, asked) == set()
        db.set_trace_callback(None)
        reads = [statement for statement in seen if "event_type='agent.reported'" in statement]
        assert any("last_run_outcome" in statement for statement in reads)
        assert any("json_each" in statement for statement in reads)
        for statement in reads:
            plan = " ".join(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + statement))
            assert "events_agent_reports_by_" in plan, (statement, plan)
            assert "TEMP B-TREE" not in plan, (statement, plan)
