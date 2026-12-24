"""Two event-log lookups that scanned now seek (schema 98 nonce index, ``+project_id``).

- The Salad proxy claim lookup by nonce uses a partial expression index (schema 98).
- The runner's per-tick silent-clock read, its hung-end check and the lease-lapse requeue
  reason read ``+project_id`` so SQLite uses ``events_by_type_cursor`` instead of reading every
  event of the project through ``events_by_project_cursor``; they return the same rows.

Synthetic databases only.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from tessera_control.campaign_salad import (
    HUNG_END_REQUESTED_SQL,
    RESUME_EVENTS,
    SILENT_CLOCK_RESUMES_SQL,
)
from tessera_control.campaign_salad_lease_lapse import RECORDED_REASON_SQL
from tessera_control.migrations import (
    LATEST_SCHEMA_VERSION,
    SALAD_CLAIM_NONCE_INDEX_SCHEMA_VERSION,
    migrate_database,
)
from tessera_control.salad_claim_lookup import (
    SALAD_CLAIM_NONCE_INDEX_NAME,
    SALAD_CLAIM_NONCE_INDEXES,
    SALAD_CLAIM_NONCE_SQL,
    create_salad_claim_nonce_indexes,
)
from tessera_control.store import _connect, _create_schema, initialize_state

PROJECTS = ("project_a", "project_b")
CAMPAIGNS = ("campaign_1", "campaign_2", "campaign_3")
ATTEMPTS = ("attempt_1", "attempt_2")
HUNG = "campaign.hung_live_check_end_requested"
REQUEUE = "campaign.salad_requeued"
ORG_A = "org_a"

# The statements as they were before the rewrite (``project_id`` usable by the planner).
OLD_SILENT = (
    "SELECT created_at, json_extract(payload_json,'$.at') AS at FROM events "
    f"WHERE project_id=? AND event_type IN ({','.join('?' for _ in RESUME_EVENTS)}) "
    "AND json_extract(payload_json,'$.campaign_id')=?"
)
OLD_HUNG = (
    "SELECT 1 AS one FROM events WHERE project_id=? AND event_type=? "
    "AND json_extract(payload_json,'$.campaign_id')=? "
    "AND json_extract(payload_json,'$.attempt_id')=? LIMIT 1"
)
OLD_REASON = (
    "SELECT json_extract(payload_json,'$.reason') AS reason FROM events "
    "WHERE project_id=? AND event_type=? "
    "AND json_extract(payload_json,'$.campaign_id')=? "
    "AND json_extract(payload_json,'$.attempt_id')=? LIMIT 1"
)
# The trusted server's two lookups (salad_server.py), which the nonce index also serves.
SERVER_CLAIM_SQL = (
    "SELECT payload_json FROM events WHERE org_id=? AND event_type='salad_proxy.claim' "
    "AND json_extract(payload_json,'$.nonce')=? "
    "AND json_extract(payload_json,'$.route_id')=?"
)


def _insert(db: sqlite3.Connection, n: int, org: str, project: str, kind: str, payload) -> None:
    db.execute(
        "INSERT INTO events (org_id, project_id, event_type, resource_revision, "
        "actor_principal_id, created_at, payload_json) VALUES (?,?,?,?,?,?,?)",
        (
            org,
            project,
            kind,
            1,
            "principal_x",
            f"2026-12-16T00:{n // 60 % 60:02d}:{n % 60:02d}Z",
            json.dumps(payload),
        ),
    )


def _seeded(filler: int = 2000) -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    _create_schema(db)
    n = 0
    for i in range(filler):  # the bulk of a project's log: unrelated event types
        project = PROJECTS[i % 2]
        _insert(db, n, ORG_A, project, "worker.heartbeat", {"campaign_id": CAMPAIGNS[i % 3]})
        n += 1
    for project in PROJECTS:
        for campaign in CAMPAIGNS:
            for kind in (*RESUME_EVENTS, "campaign.blocked"):
                payload = {"campaign_id": campaign}
                if n % 2:
                    payload["at"] = f"2026-12-16T01:00:{n % 60:02d}Z"
                _insert(db, n, ORG_A, project, kind, payload)
                n += 1
            for attempt in ATTEMPTS:
                for kind in (HUNG, REQUEUE):
                    payload = {"campaign_id": campaign, "attempt_id": attempt, "reason": f"r{n}"}
                    _insert(db, n, ORG_A, project, kind, payload)
                    n += 1
    for i in range(500):
        payload = {"nonce": f"nonce_{i}", "route_id": f"route_{i % 7}"}
        _insert(db, n, ORG_A if i % 3 else "org_b", PROJECTS[i % 2], "salad_proxy.claim", payload)
        n += 1
        # Another event type with the same nonce key: never matches the claim lookup.
        _insert(db, n, ORG_A, PROJECTS[i % 2], "salad_proxy.claim_refused", payload)
        n += 1
    db.commit()
    return db


def _plan(db: sqlite3.Connection, sql: str, params) -> str:
    rows = db.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    return " ".join(" ".join(str(part) for part in row) for row in rows).upper()


def _rows(db: sqlite3.Connection, sql: str, params) -> list[tuple]:
    return sorted(tuple(row) for row in db.execute(sql, params).fetchall())


@pytest.fixture(scope="module")
def db():
    connection = _seeded()
    yield connection
    connection.close()


# -- claim nonce (schema 98) -------------------------------------------------------------


def test_the_claim_lookup_in_claim_proxy_is_the_indexed_statement():
    import inspect

    from tessera_control import remote_execution_salad

    assert "SALAD_CLAIM_NONCE_SQL" in inspect.getsource(remote_execution_salad)
    assert SALAD_CLAIM_NONCE_SQL == (
        "SELECT 1 FROM events WHERE event_type='salad_proxy.claim' "
        "AND json_extract(payload_json,'$.nonce')=?"
    )


@pytest.mark.parametrize("nonce", ["nonce_499", "nonce_absent"])
def test_the_nonce_lookup_uses_the_partial_index(db, nonce):
    plan = _plan(db, SALAD_CLAIM_NONCE_SQL, (nonce,))
    assert SALAD_CLAIM_NONCE_INDEX_NAME.upper() in plan
    assert "SCAN EVENTS" not in plan
    assert "EVENTS_BY_TYPE_CURSOR" not in plan


def test_the_trusted_server_claim_lookup_uses_the_partial_index(db):
    plan = _plan(db, SERVER_CLAIM_SQL, (ORG_A, "nonce_4", "route_4"))
    assert SALAD_CLAIM_NONCE_INDEX_NAME.upper() in plan
    assert "SCAN EVENTS" not in plan


def test_the_nonce_lookup_returns_what_the_unindexed_lookup_returns():
    connection = _seeded(filler=50)
    probes = [f"nonce_{i}" for i in (0, 1, 2, 250, 499)] + ["nonce_absent"]
    server = [(org, f"nonce_{i}", f"route_{i % 7}") for i in (1, 2, 3) for org in (ORG_A, "org_b")]
    try:
        indexed = [_rows(connection, SALAD_CLAIM_NONCE_SQL, (p,)) for p in probes]
        indexed_server = [_rows(connection, SERVER_CLAIM_SQL, p) for p in server]
        connection.execute(f"DROP INDEX {SALAD_CLAIM_NONCE_INDEX_NAME}")
        plan = _plan(connection, SALAD_CLAIM_NONCE_SQL, ("nonce_1",))
        assert SALAD_CLAIM_NONCE_INDEX_NAME.upper() not in plan
        assert [_rows(connection, SALAD_CLAIM_NONCE_SQL, (p,)) for p in probes] == indexed
        assert [_rows(connection, SERVER_CLAIM_SQL, p) for p in server] == indexed_server
    finally:
        connection.close()
    assert indexed[:5] == [[(1,)]] * 5 and indexed[5] == []


def test_schema_98_migration_adds_the_index_idempotently(tmp_path):
    assert SALAD_CLAIM_NONCE_INDEX_SCHEMA_VERSION == 98 <= LATEST_SCHEMA_VERSION
    state = tmp_path / "state"
    initialize_state(state)
    path = state / "tessera.sqlite3"

    def index_sql(connection: sqlite3.Connection) -> str | None:
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
            (SALAD_CLAIM_NONCE_INDEX_NAME,),
        ).fetchone()
        return None if row is None else row[0]

    connection = _connect(path)
    try:
        fresh = index_sql(connection)
        assert fresh is not None and "json_extract(payload_json,'$.nonce')" in fresh
        assert "WHERE event_type='salad_proxy.claim'" in fresh
        events_before = connection.execute("SELECT count(*) FROM events").fetchone()[0]
        # Back to schema 97: the index did not exist there.
        connection.execute(f"DROP INDEX {SALAD_CLAIM_NONCE_INDEX_NAME}")
        connection.execute("UPDATE schema_meta SET schema_version=97 WHERE singleton=1")
        connection.commit()
    finally:
        connection.close()

    assert migrate_database(path, _connect) == LATEST_SCHEMA_VERSION
    assert migrate_database(path, _connect) == LATEST_SCHEMA_VERSION  # a second run is a no-op
    connection = _connect(path)
    try:
        version = connection.execute("SELECT schema_version FROM schema_meta").fetchone()[0]
        assert version == LATEST_SCHEMA_VERSION
        assert index_sql(connection) == fresh
        assert connection.execute("SELECT count(*) FROM events").fetchone()[0] == events_before
        create_salad_claim_nonce_indexes(connection)
        assert index_sql(connection) == fresh
        assert all(s.split()[5] == SALAD_CLAIM_NONCE_INDEX_NAME for s in SALAD_CLAIM_NONCE_INDEXES)
        plan = _plan(connection, SALAD_CLAIM_NONCE_SQL, ("n3",))
        assert SALAD_CLAIM_NONCE_INDEX_NAME.upper() in plan
    finally:
        connection.close()


# -- runner reads: +project_id -----------------------------------------------------------


def _cases():
    for project in (*PROJECTS, "project_none"):
        for campaign in (*CAMPAIGNS, "campaign_none"):
            yield (
                "silent_clock",
                SILENT_CLOCK_RESUMES_SQL,
                OLD_SILENT,
                (project, *RESUME_EVENTS, campaign),
            )
            for attempt in (*ATTEMPTS, "attempt_none"):
                yield (
                    "hung_end",
                    HUNG_END_REQUESTED_SQL,
                    OLD_HUNG,
                    (project, HUNG, campaign, attempt),
                )
                yield (
                    "recorded_reason",
                    RECORDED_REASON_SQL,
                    OLD_REASON,
                    (project, REQUEUE, campaign, attempt),
                )


def test_the_rewritten_runner_reads_return_the_same_rows(db):
    seen = 0
    for _name, new, old, params in _cases():
        before = _rows(db, old, params)
        assert _rows(db, new, params) == before
        seen += bool(before)
    assert seen > 0  # the seeded log matches many of the probes


@pytest.mark.parametrize(
    ("sql", "old", "params"),
    [
        (SILENT_CLOCK_RESUMES_SQL, OLD_SILENT, ("project_a", *RESUME_EVENTS, "campaign_1")),
        (HUNG_END_REQUESTED_SQL, OLD_HUNG, ("project_a", HUNG, "campaign_1", "attempt_1")),
        (RECORDED_REASON_SQL, OLD_REASON, ("project_a", REQUEUE, "campaign_1", "attempt_1")),
    ],
    ids=["silent_clock", "hung_end", "recorded_reason"],
)
def test_the_rewritten_runner_reads_use_the_event_type_index(db, sql, old, params):
    assert "+project_id=?" in sql
    plan = _plan(db, sql, params)
    assert "EVENTS_BY_TYPE_CURSOR" in plan
    assert "EVENTS_BY_PROJECT_CURSOR" not in plan
    assert "SCAN EVENTS" not in plan
    # The silent-clock statement it replaced read the project's whole log (the regression this
    # guards; confirmed on this synthetic log). The single-type siblings may or may not pick
    # the project index without statistics; with +project_id they cannot.
    if "IN (" in old:
        assert "EVENTS_BY_PROJECT_CURSOR" in _plan(db, old, params)


def test_the_runner_issues_the_rewritten_statements():
    import inspect

    from tessera_control import campaign_salad, campaign_salad_lease_lapse

    driver = inspect.getsource(campaign_salad.SaladStageDriver)
    assert "SILENT_CLOCK_RESUMES_SQL" in inspect.getsource(
        campaign_salad.SaladStageDriver._silent_clock_start
    )
    assert "HUNG_END_REQUESTED_SQL" in inspect.getsource(
        campaign_salad.SaladStageDriver._hung_end_requested
    )
    assert "WHERE project_id=? AND event_type IN" not in driver
    assert "RECORDED_REASON_SQL" in inspect.getsource(campaign_salad_lease_lapse.recorded_reason)
