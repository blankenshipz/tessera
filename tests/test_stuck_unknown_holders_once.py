"""The stuck scan reads the unknown-route slot holders once per detection, never per
(campaign x worker), keeps them out of the state fingerprint, and holds no read transaction.

``unknown_route_slot_holders`` looks up each unknown route's latest state once per pass.
Synthetic databases only.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import UTC, datetime

import pytest
from test_campaign_stuck import World, ts

from tessera_control import campaign_provider_salad as salad
from tessera_control import campaign_stuck as stuck
from tessera_control import store
from tessera_control.store import _connect, bounded_lock_wait

CAMPAIGNS, WORKERS, ROUTES = 4, 3, 5


def _state(route_id: str) -> str:
    # An unconfirmed route end: the attempt keeps holding its slot.
    return json.dumps({"id": route_id, "termination_confirmed": False})


def _build(tmp_path, filler_events: int = 200) -> World:
    world = World(tmp_path)
    campaigns = [world.campaign]
    while len(campaigns) < CAMPAIGNS:
        campaigns.append(world.env.submit()["id"])
    stages = {
        r["campaign_id"]: r["stage_key"]
        for r in world.sql("SELECT campaign_id, stage_key FROM campaign_stages")
    }
    now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    workers = [f"worker_{j}" for j in range(WORKERS)]
    for j, worker in enumerate(workers):
        for i, cid in enumerate(campaigns):
            _attempt(world, cid, stages[cid], f"live_{i}_{j}", f"grant_{i}_{j}", worker,
                     number=j + 1)  # fmt: skip
            world.raw(
                "INSERT INTO campaign_salad_attempts (attempt_id, phase, revision, updated_at) "
                "VALUES (?, ?, 1, ?)",
                f"live_{i}_{j}", "executing" if i == 0 else "awaiting_lease", ts(10),
            )  # fmt: skip
    # Route states first (lowest cursors): an old scan walks every filler event to reach them.
    rows = [
        (world.org, world.project, "remote_execution.state", 1, world.env.owner["id"], now, None,
         None, _state(f"route_{k}"))
        for k in range(ROUTES)
    ]  # fmt: skip
    rows += [
        (world.org, world.project, "remote_execution.state", 1, world.env.owner["id"], now, None,
         None, _state(f"other_{n}"))
        for n in range(filler_events)
    ]  # fmt: skip
    for worker in workers:
        capacity = {
            "max_concurrent_paid_routes": 4, "in_flight": 4, "leased_pending": 0,
            "guardian_open_frames": 9, "guardian_max_open_frames": 9,
            "lease_at_admission": True,
        }  # fmt: skip
        rows.append(
            (world.org, world.project, "worker.heartbeat", 1, worker, now, None, None,
             json.dumps({"worker_id": worker, "salad_route_capacity": capacity}))
        )  # fmt: skip
    connection = sqlite3.connect(world.db_path)
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.executemany(
        "INSERT INTO events (org_id, project_id, event_type, resource_revision, "
        "actor_principal_id, created_at, task_id, correlation_id, payload_json) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        rows,
    )
    connection.commit()
    connection.close()
    for k in range(ROUTES):
        cid = campaigns[k % CAMPAIGNS]
        _attempt(world, cid, stages[cid], f"unk_{k}", f"grant_u{k}", workers[k % WORKERS],
                 status="unknown", number=4 + k // CAMPAIGNS)  # fmt: skip
        world.raw(
            "INSERT INTO campaign_salad_attempts (attempt_id, phase, revision, updated_at, "
            "route_id) VALUES (?, 'unknown', 1, ?, ?)",
            f"unk_{k}", ts(10), f"route_{k}",
        )  # fmt: skip
    return world


def _attempt(world, cid, stage, ident, grant, worker, status="running", number=1):
    world.raw(
        """INSERT INTO execution_grants (id, project_id, task_id, task_revision, plan_digest,
        worker_principal_id, snapshot_id, snapshot_digest, snapshot_release_id,
        snapshot_release_expires_at, pinned_image, currency, max_exposure_cents,
        acknowledges_unmeasured_infrastructure, status, revision, epoch, expires_at,
        created_at, updated_at, created_by_principal_id)
        VALUES (?, ?, ?, 1, ?, ?, 's', ?, 'r', ?, 'img', 'USD', 0, 0, 'active', 1, 1,
        ?, ?, ?, 'c')""",
        grant, world.project, "task_" + grant, "a" * 64, worker, "b" * 64, ts(-9999),
        ts(-9999), ts(10), ts(10),
    )  # fmt: skip
    world.raw(
        """INSERT INTO campaign_stage_attempts (id, campaign_id, stage_key, attempt, status,
        hold_cents, grant_id, revision, created_at, updated_at, provider_id)
        VALUES (?,?,?,?,?,0,?,1,?,?,'salad')""",
        ident, cid, stage, number, status, grant, ts(10), ts(10),
    )  # fmt: skip


def _count_holders(monkeypatch) -> list[int]:
    calls = [0]
    real = salad.unknown_route_slot_holders

    def counting(rt):
        calls[0] += 1
        return real(rt)

    monkeypatch.setattr(salad, "unknown_route_slot_holders", counting)
    return calls


def _detect(world, connection):
    settings = stuck.get_settings(connection, world.org, world.project)
    return stuck.detect(connection, world.org, world.project, settings, datetime.now(UTC))


def _mismatch_old(monkeypatch):
    """The old per-call path: every (campaign, worker) slot_mismatch runs its own held scan."""
    from tessera_control import campaign_salad_slots as slots

    real = slots.slot_mismatch

    def per_call(*args, held=None, **kwargs):
        return real(*args, held=None, **kwargs)

    monkeypatch.setattr(slots, "slot_mismatch", per_call)


@pytest.fixture
def world(tmp_path):
    return _build(tmp_path)


def test_detect_scans_unknown_routes_once_not_per_campaign_and_worker(world, monkeypatch):
    connection = _connect(world.db_path)
    try:
        calls = _count_holders(monkeypatch)
        new = _detect(world, connection)
        assert calls[0] == 1
        assert [f for f in new if f["code"] == "salad_slot_mismatch"]
        with monkeypatch.context() as old:
            _mismatch_old(old)
            calls[0] = 0
            before = _detect(world, connection)
        assert calls[0] == CAMPAIGNS * WORKERS  # the old cost: one scan per (campaign, worker)
        assert calls[0] > 1
    finally:
        connection.close()
    # (2) identical findings, evidence counts included.
    assert json.dumps(new, sort_keys=True) == json.dumps(before, sort_keys=True)
    assert len([f for f in new if f["code"] == "salad_slot_mismatch"]) == CAMPAIGNS * WORKERS


def test_a_full_pass_scans_once_and_the_fingerprint_never_scans(world, monkeypatch):
    calls = _count_holders(monkeypatch)
    connection = _connect(world.db_path)
    try:
        stuck._state_fingerprint(connection, world.org, world.project, datetime.now(UTC))
        assert calls[0] == 0
    finally:
        connection.close()
    assert stuck.scan_all(world.db_path) == 1
    assert calls[0] == 1
    assert world.sql("SELECT count(*) AS n FROM campaign_stuck_findings")[0]["n"] > 0


def _tracked(monkeypatch, log):
    class Connection(sqlite3.Connection):
        def execute(self, sql, params=()):
            log["in_txn"].append((" ".join(sql.split())[:40], self.in_transaction))
            return super().execute(sql, params)

    real = store._connect

    def connect(database_path):
        real(database_path).close()
        wait = store._LOCK_WAIT_SECONDS.get()
        seconds = store.CONTROL_BUSY_TIMEOUT_SECONDS if wait is None else wait
        connection = sqlite3.connect(
            database_path, timeout=seconds, isolation_level=None, factory=Connection
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.set_trace_callback(
            lambda s: (
                log["trace"].append(" ".join(s.split()).upper()[:20])
                if s.strip().upper().startswith(("BEGIN", "COMMIT", "ROLLBACK", "END"))
                else None
            )
        )
        return connection

    monkeypatch.setattr(store, "_connect", connect)


def test_the_scan_holds_no_read_transaction_only_the_short_write(world, monkeypatch):
    log = {"in_txn": [], "trace": []}
    _tracked(monkeypatch, log)
    assert stuck.scan_all(world.db_path) == 1
    assert log["trace"] == ["BEGIN IMMEDIATE", "COMMIT"]  # no deferred BEGIN, one write span
    begin = next(i for i, (sql, _) in enumerate(log["in_txn"]) if sql.startswith("BEGIN"))
    commit = next(i for i, (sql, _) in enumerate(log["in_txn"]) if sql.startswith("COMMIT"))
    # Every statement before the write transaction (the whole detection) ran in autocommit.
    assert begin > 20
    assert not any(open_ for _, open_ in log["in_txn"][: begin + 1])
    assert all(open_ for _, open_ in log["in_txn"][begin + 1 : commit + 1])
    assert not any(open_ for _, open_ in log["in_txn"][commit + 1 :])


def test_a_concurrent_writer_is_never_blocked_by_the_scan(tmp_path):
    world = _build(tmp_path, filler_events=100_000)
    latencies: list[float] = []
    errors: list[BaseException] = []
    done = threading.Event()
    actor = world.env.owner["id"]

    def writer():
        while not done.is_set():
            started = time.perf_counter()
            try:
                with bounded_lock_wait(2):
                    connection = _connect(world.db_path)
                try:
                    connection.execute("BEGIN IMMEDIATE")
                    connection.execute(
                        "INSERT INTO events (org_id, project_id, event_type, resource_revision, "
                        "actor_principal_id, created_at, payload_json) VALUES (?,?,?,?,?,?,?)",
                        (world.org, world.project, "test.noise", 1, actor, ts(0), "{}"),
                    )
                    connection.execute("COMMIT")
                finally:
                    connection.close()
            except sqlite3.OperationalError as error:
                errors.append(error)
            latencies.append(time.perf_counter() - started)
            time.sleep(0.01)

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        assert stuck.scan_all(world.db_path) == 1
    finally:
        done.set()
        thread.join()
    assert not errors
    # The indexed latest-state lookup finishes too quickly to require several
    # writer iterations; one successful overlapping write is enough to show the
    # scan did not hold the writer out.
    assert latencies
    assert max(latencies) < 1.0, max(latencies)
