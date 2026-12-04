"""EmitIndex.refresh and stage_rejections.record never hold a read transaction.

In rollback-journal mode an open read transaction blocks every writer from committing, so the
scans are keyset-paged autocommit statements. The old single-statement implementations are the
oracle for exact parity.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import closing
from datetime import UTC, datetime

import pytest
from test_runner_short_lock_emit_waiters import (  # noqa: F401 - world is a fixture
    AWAITING,
    _count,
    _oracle_seen,
    world,
)
from test_stage_rejections import SECRET
from test_stage_rejections import world as rej_world  # noqa: F401 - fixture

from tessera_control import campaign_release_scope as crs
from tessera_control import stage_rejections
from tessera_control import store as store_module
from tessera_control.campaign_runner import CampaignRunner
from tessera_control.stage_rejections import EVENT, MAX_PER_STAGE, record
from tessera_control.store import Conflict, bounded_lock_wait

BIG = 100_000
STATEMENT_LIMIT = 0.1


def _bulk(
    path, project_id, org_id, principal, event_type, payload_for, n, stamp="2026-01-01T00:00:00Z"
):
    db = sqlite3.connect(path, isolation_level=None)
    db.execute("BEGIN")
    db.executemany(
        """INSERT INTO events (org_id, project_id, event_type, resource_revision,
        actor_principal_id, created_at, payload_json) VALUES (?,?,?,?,?,?,?)""",
        (
            (org_id, project_id, event_type, 1, principal, stamp, json.dumps(payload_for(i)))
            for i in range(n)
        ),
    )
    db.execute("COMMIT")
    db.close()


class Watch:
    """Patches store._connect so every connection traces statement time and transactions."""

    def __init__(self, monkeypatch):
        self.longest = 0.0
        self.open_between = 0
        self.statements = 0
        real = store_module._connect

        def connect(path):
            connection = real(path)
            state = {"t": None}

            def trace(sql):
                now = time.perf_counter()
                if state["t"] is not None:
                    self.longest = max(self.longest, now - state["t"])
                state["t"] = now
                self.statements += 1
                if connection.in_transaction:
                    self.open_between += 1

            connection.set_trace_callback(trace)
            return connection

        monkeypatch.setattr(store_module, "_connect", connect)


@pytest.fixture
def big(world):  # noqa: F811
    env, cid = world.env, world.campaign["id"]
    path = env.state / "tessera.sqlite3"
    _bulk(
        path,
        env.project["id"],
        env.project["org_id"],
        env.owner["id"],
        AWAITING,
        lambda i: {
            "campaign_id": cid if i % 3 else "other",
            "stage_key": f"s{i}",
            "attempt": i % 5,
        },
        BIG,
    )
    return world


def _old_refresh_rows(case, event_type):
    db = sqlite3.connect(case.env.state / "tessera.sqlite3")
    rows = db.execute(
        """SELECT cursor, payload_json FROM events WHERE event_type=? AND project_id=?
        AND json_extract(payload_json,'$.campaign_id')=? ORDER BY cursor""",
        (event_type, case.campaign["project_id"], case.campaign["id"]),
    ).fetchall()
    db.close()
    return [(c, json.loads(p)) for c, p in rows]


def test_warm_is_paged_autocommit_and_matches_the_old_read(big, monkeypatch):
    watch = Watch(monkeypatch)
    index = crs.EmitIndex(big.env.state / "tessera.sqlite3")
    project, cid = big.campaign["project_id"], big.campaign["id"]
    index.warm(project, AWAITING, cid)
    assert watch.open_between == 0
    assert watch.longest < STATEMENT_LIMIT
    watermark, rows = index._entries[(project, AWAITING, cid)]
    assert rows == _old_refresh_rows(big, AWAITING)
    top = sqlite3.connect(big.env.state / "tessera.sqlite3").execute(
        "SELECT MAX(cursor) FROM events"
    )
    assert watermark == top.fetchone()[0]
    # Parity of the answers with the oracle, hits and misses.
    db = sqlite3.connect(big.env.state / "tessera.sqlite3")
    db.row_factory = sqlite3.Row
    with big.runner.store.runner_connection() as connection:
        for match in (
            {"stage_key": "s1", "attempt": 1},
            {"stage_key": "s3", "attempt": 3},  # s3 belongs to cid (3 % 3 == 0 -> other)
            {"stage_key": "nope", "attempt": 1},
        ):
            assert index.seen(connection, project, AWAITING, cid, match) == _oracle_seen(
                db, project, AWAITING, cid, match
            )


def test_pages_cover_the_range_exactly():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE events (cursor INTEGER PRIMARY KEY, event_type TEXT)")
    db.executemany(
        "INSERT INTO events (cursor, event_type) VALUES (?,?)",
        [(i, "a" if i % 2 else "b") for i in range(1, 101)],
    )
    pages = list(crs.type_pages(db, "a", 10, 90, size=7))
    assert pages[0][0] == 10 and pages[-1][1] == 90
    assert all(pages[i][1] == pages[i + 1][0] for i in range(len(pages) - 1))
    assert all(
        db.execute(
            "SELECT count(*) FROM events WHERE event_type='a' AND cursor>? AND cursor<=?", p
        ).fetchone()[0]
        <= 7
        for p in pages
    )
    assert list(crs.type_pages(db, "a", 90, 90)) == []
    assert list(crs.type_pages(db, "zzz", 0, 50)) == [(0, 50)]


def test_heartbeat_writer_is_never_locked_out_during_a_cold_warm(big):
    path = big.env.state / "tessera.sqlite3"
    index = crs.EmitIndex(path)
    stop = threading.Event()
    errors: list[Exception] = []
    commits = [0]

    def beat():
        while not stop.is_set():
            try:
                with bounded_lock_wait(2):
                    db = store_module._connect(path)
                try:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute(
                        """INSERT INTO events (org_id, project_id, event_type, resource_revision,
                        actor_principal_id, created_at, payload_json) VALUES (?,?,?,?,?,?,?)""",
                        (
                            big.env.project["org_id"],
                            big.env.project["id"],
                            "beat",
                            1,
                            big.env.owner["id"],
                            "2026-01-01T00:00:00Z",
                            "{}",
                        ),
                    )
                    db.execute("COMMIT")
                    commits[0] += 1
                finally:
                    db.close()
            except sqlite3.OperationalError as error:  # pragma: no cover - the failure mode
                errors.append(error)
            time.sleep(0.002)

    thread = threading.Thread(target=beat)
    thread.start()
    try:
        index.warm(big.campaign["project_id"], AWAITING, big.campaign["id"])
    finally:
        stop.set()
        thread.join()
    assert errors == [] and commits[0] > 0


def test_event_committed_between_pages_is_honored_exactly_once(big, monkeypatch):
    """A write landing mid-warm is not skipped and not double emitted."""
    runner, ctx, env = big.runner, big.ctx, big.env
    late = {"stage_key": "late", "attempt": None}
    real_pages = crs.type_pages
    fired = []

    def pages(reader, *args, **kwargs):
        for page in real_pages(reader, *args, **kwargs):
            if not fired:
                fired.append(1)  # between the first page and the next: another process emits
                CampaignRunner(env.state).emit_once(ctx, AWAITING, late, {})
            yield page

    monkeypatch.setattr(crs, "type_pages", pages)
    before = _count(env, AWAITING)
    runner.emit_once(ctx, AWAITING, late, {})  # cold warm races the other emit
    assert _count(env, AWAITING) == before + 1  # exactly one late event
    runner.emit_once(ctx, AWAITING, late, {})
    assert _count(env, AWAITING) == before + 1
    fresh = {"stage_key": "fresh", "attempt": None}  # and a genuinely new one still emits
    runner.emit_once(ctx, AWAITING, fresh, {})
    assert _count(env, AWAITING) == before + 2


# -- stage_rejections.record -----------------------------------------------------------


def _old_scan(connection, project_id, campaign_id, stage_key, attempt, step, code, seen):
    base = (
        "SELECT {} FROM events WHERE project_id=? AND event_type=? "
        "AND json_extract(payload_json,'$.campaign_id')=? "
        "AND json_extract(payload_json,'$.stage_key')=? "
    )
    args = (project_id, EVENT, campaign_id, stage_key)
    total = connection.execute(
        base.format("count(*)") + "AND cursor <= ?", (*args, seen)
    ).fetchone()[0]
    last = connection.execute(
        base.format("created_at")
        + "AND json_extract(payload_json,'$.attempt')=? AND json_extract(payload_json,'$.step')=? "
        "AND json_extract(payload_json,'$.code')=? AND cursor <= ? ORDER BY cursor DESC LIMIT 1",
        (*args, attempt, step, code, seen),
    ).fetchone()
    return total, last


def _seed_rejections(env, n, stage_key="s1", attempt=2, other_stage_every=2):
    campaign = env.query("SELECT id, project_id, org_id FROM campaigns")[0]
    old = "2020-01-01T00:00:00Z"
    _bulk(
        env.state / "tessera.sqlite3",
        campaign["project_id"],
        campaign["org_id"],
        env.owner["id"],
        EVENT,
        lambda i: {
            "campaign_id": campaign["id"],
            "stage_key": stage_key if i % other_stage_every else "other_stage",
            "attempt": attempt,
            "step": "lease",
            "code": f"c{i % 7}",
        },
        n,
        stamp=old,
    )
    return campaign


def test_record_scan_is_paged_autocommit_and_matches_the_old_scan(rej_world, monkeypatch):  # noqa: F811
    env, _, _ = rej_world
    campaign = _seed_rejections(env, BIG)
    # Make the stage bound loose enough to leave a write path: only 'other_stage' is heavy.
    assert (
        sqlite3.connect(env.state / "tessera.sqlite3")
        .execute(
            "SELECT count(*) FROM events WHERE event_type=? "
            "AND json_extract(payload_json,'$.stage_key')='s1'",
            (EVENT,),
        )
        .fetchone()[0]
        > MAX_PER_STAGE
    )
    watch = Watch(monkeypatch)
    worker = env.worker
    row = env.query("SELECT stage_key, attempt FROM campaign_stage_attempts WHERE id='att_rej'")[0]
    # Bounded out by the scan (total >= MAX_PER_STAGE for stage s1): nothing is written.
    before = _count(env, EVENT)
    result = record(env.store, worker, "att_rej", "lease", Conflict(SECRET))
    assert watch.open_between == 0
    assert watch.longest < STATEMENT_LIMIT
    db = sqlite3.connect(env.state / "tessera.sqlite3")
    seen = db.execute("SELECT MAX(cursor) FROM events").fetchone()[0]
    total, _ = _old_scan(
        db,
        campaign["project_id"],
        campaign["id"],
        row["stage_key"],
        row["attempt"],
        "lease",
        "refused_conflict",
        seen,
    )
    assert result is (total < MAX_PER_STAGE)
    assert (_count(env, EVENT) == before) == (total >= MAX_PER_STAGE)


def test_scan_results_equal_the_old_queries_with_a_dedup_hit(rej_world):  # noqa: F811
    env, _, _ = rej_world
    campaign = env.query("SELECT id, project_id, org_id FROM campaigns")[0]
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    row = env.query("SELECT stage_key, attempt FROM campaign_stage_attempts WHERE id='att_rej'")[0]
    _bulk(
        env.state / "tessera.sqlite3",
        campaign["project_id"],
        campaign["org_id"],
        env.owner["id"],
        EVENT,
        lambda i: {
            "campaign_id": campaign["id"],
            "stage_key": row["stage_key"] if i == 4321 else "elsewhere",
            "attempt": row["attempt"],
            "step": "lease",
            "code": "refused_conflict",
        },
        6000,
        stamp=now,
    )
    with closing(store_module._connect(env.state / "tessera.sqlite3")) as reader:
        found = stage_rejections._scan(reader, env.worker, "att_rej", "lease", "refused_conflict")
        assert reader.in_transaction is False
    assert found is None  # a recent identical event 4321 exists: deduplicated
    assert record(env.store, env.worker, "att_rej", "lease", Conflict(SECRET)) is False
    # A different code is not a duplicate; its total equals the old count (1).
    with closing(store_module._connect(env.state / "tessera.sqlite3")) as reader:
        found = stage_rejections._scan(reader, env.worker, "att_rej", "lease", "other")
    seen = sqlite3.connect(env.state / "tessera.sqlite3").execute("SELECT MAX(cursor) FROM events")
    total, last = _old_scan(
        sqlite3.connect(env.state / "tessera.sqlite3"),
        campaign["project_id"],
        campaign["id"],
        row["stage_key"],
        row["attempt"],
        "lease",
        "other",
        seen.fetchone()[0],
    )
    assert last is None and found.total == total == 1
