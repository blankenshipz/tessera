"""Event lookups pin the event-type index (v0.149.0 query-plan check).

Control never runs ``ANALYZE``, so without planner statistics a lookup filtered on both
``project_id`` and ``event_type`` may take ``events_by_project_cursor`` and walk every event of
the project on a miss (the admit path), sometimes inside the runner's write transaction. The
stop-retry and pre-approval lookups write ``+project_id`` so only an event-type index is usable;
the results are unchanged.

The tests run the real functions on a never-ANALYZEd store built from the real schema, record
every statement they issue against ``events``, and check its ``EXPLAIN QUERY PLAN``.
Synthetic rows only.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest

from tessera_control import campaign_preapproval as pre
from tessera_control import campaign_salad_stop_retry as stop_retry
from tessera_control.store import _create_schema

PROJECT_INDEX = "events_by_project_cursor"
NOW = "2026-01-01T00:00:00Z"


class _Recording:
    """Delegates to a real connection and records each (sql, params) it executes."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection
        self.statements: list[tuple[str, tuple[Any, ...]]] = []

    def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
        self.statements.append((sql, tuple(params)))
        return self._connection.execute(sql, params)

    def event_statements(self) -> list[tuple[str, tuple[Any, ...]]]:
        return [(sql, p) for sql, p in self.statements if "FROM events" in sql]


def _plan(connection: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> str:
    rows = connection.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    return "\n".join(str(row[-1]) for row in rows)


def _assert_type_index(connection: sqlite3.Connection, sql: str, params: tuple) -> None:
    plan = _plan(connection, sql, params)
    assert PROJECT_INDEX not in plan, plan
    assert "SCAN events" not in plan and "SCAN e " not in plan and not plan.endswith("SCAN e"), plan
    assert "events_by_type_cursor" in plan or "by_route_cursor" in plan, plan


@pytest.fixture
def db() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    _create_schema(connection)
    # Minimal synthetic rows: only the columns these lookups read are meaningful.
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("PRAGMA ignore_check_constraints=ON")
    connection.execute(
        """INSERT INTO campaigns (id, org_id, project_id, spec_json, spec_digest, status,
        budget_cap_cents, revision, submitted_by_principal_id, created_at, updated_at)
        VALUES ('cmp_1', 'org_1', 'prj_1', '{}', 'd', 'running', 0, 1, 'p', ?, ?)""",
        (NOW, NOW),
    )
    connection.execute(
        """INSERT INTO campaign_salad_attempts (attempt_id, route_id, phase, revision, updated_at)
        VALUES ('att_1', 'route_1', 'route_proposed', 1, ?)""",
        (NOW,),
    )
    for n in range(50):  # unrelated events of the same project, none for this campaign
        connection.execute(
            """INSERT INTO events (org_id, project_id, event_type, resource_revision,
            actor_principal_id, created_at, payload_json)
            VALUES ('org_1', 'prj_1', ?, 1, 'p', ?, ?)""",
            (f"other.type_{n % 5}", NOW, json.dumps({"campaign_id": "cmp_other"})),
        )
    no_stats = "SELECT count(*) FROM sqlite_master WHERE name='sqlite_stat1'"
    assert connection.execute(no_stats).fetchone()[0] == 0  # never ANALYZEd, as on live
    return connection


def test_fence_origin_queries_pin_the_type_index(db: sqlite3.Connection) -> None:
    recording = _Recording(db)
    attempt = {"id": "att_1", "campaign_id": "cmp_1"}
    stop_retry._fence_origin_refusal(recording, attempt, "grant_1")  # type: ignore[arg-type]
    statements = recording.event_statements()
    assert len(statements) == 3, statements  # decision, grant cancel, pre-route requeue
    for sql, params in statements:
        assert "+project_id=?" in sql
        _assert_type_index(db, sql, params)
    # The pin is what changes the plan: the unpinned decision query takes the project index.
    decision_sql, decision_params = statements[0]
    assert PROJECT_INDEX in _plan(
        db, decision_sql.replace("+project_id", "project_id"), decision_params
    )


def test_never_started_queries_pin_the_type_index(db: sqlite3.Connection) -> None:
    recording = _Recording(db)
    attempt = {"id": "att_1", "campaign_id": "cmp_1"}
    stop_retry._never_started_refusal(recording, attempt)  # type: ignore[arg-type]
    statements = recording.event_statements()
    assert len(statements) == 2, statements  # latest route state, start claim
    for sql, params in statements:
        assert "+e.project_id=c.project_id" in sql
        _assert_type_index(db, sql, params)


def test_preapproval_reads_pin_the_type_index(db: sqlite3.Connection) -> None:
    recording = _Recording(db)
    record = {"campaign_id": "cmp_1", "id": "pre_1"}
    assert pre._covered_provider_read(recording, record) == (None, False)  # type: ignore[arg-type]
    assert pre._recorded_profiles_read(recording, record) == (None, False)  # type: ignore[arg-type]
    assert pre._bound_review_delegation_read(recording, "apr_1", "cmp_1") == (None, False)  # type: ignore[arg-type]
    statements = recording.event_statements()
    assert len(statements) == 5, statements
    for sql, params in statements:
        _assert_type_index(db, sql, params)


def test_pinned_queries_still_find_their_rows(db: sqlite3.Connection) -> None:
    """Only the plan changes: a matching decision event is still found."""
    db.execute(
        """INSERT INTO events (org_id, project_id, event_type, resource_revision,
        actor_principal_id, created_at, payload_json) VALUES ('org_1', 'prj_1', ?, 1, 'p', ?, ?)""",
        (stop_retry._DECISION_EVENTS[0], NOW, json.dumps({"campaign_id": "cmp_1"})),
    )
    attempt = {"id": "att_1", "campaign_id": "cmp_1"}
    assert stop_retry._fence_origin_refusal(db, attempt, "grant_1") == "campaign_stopping"
