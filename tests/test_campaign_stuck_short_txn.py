"""The stuck scan holds no read transaction across detection (rollback-journal control DB).

In rollback-journal mode a connection holding a read transaction keeps every writer from
committing, so the scan analyses in autocommit (each statement a short read), brackets the
analysis with the state fingerprint instead of a snapshot, and pages its event-log scans.
Synthetic databases only.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time

import pytest
from test_campaign_stuck import NOW, World, ts

from tessera_control import campaign_stuck as stuck
from tessera_control import store
from tessera_control.campaign_reconciled_unknown import NEEDS_OPERATOR_EVENT
from tessera_control.campaign_salad_fallback import HOLDING, STOP_EVENT
from tessera_control.store import _connect, bounded_lock_wait

BIG_EVENTS = 200_000
ATTEMPTS = 2_000
LIMIT_SECONDS = 0.25


# ---------------------------------------------------------------- instrumentation


def _report(capsys, line):
    """Print a measurement (and append it to $STUCK_MEASURE_FILE when set; xdist hides stdout)."""
    import os

    with capsys.disabled():
        print("\n" + line)
    target = os.environ.get("STUCK_MEASURE_FILE")
    if target:
        with open(target, "a") as handle:
            handle.write(line + "\n")


class Timeline:
    """Longest single statement (execute to last fetch) and longest open transaction."""

    def __init__(self):
        self.longest_statement = 0.0
        self.longest_statement_sql = ""
        self.longest_txn = 0.0
        self.detect_in_txn = False
        self.lock = threading.Lock()

    def statement(self, sql, seconds):
        with self.lock:
            if seconds > self.longest_statement:
                self.longest_statement, self.longest_statement_sql = seconds, " ".join(sql.split())


def _tracked_factory(timeline):
    class Cursor(sqlite3.Cursor):
        sql = ""
        started = None

        def _finish(self):
            if self.started is not None:
                timeline.statement(self.sql, time.perf_counter() - self.started)
                self.started = None

        def execute(self, sql, params=()):
            self._finish()
            self.sql, self.started = sql, time.perf_counter()
            super().execute(sql, params)
            return self

        def fetchone(self):
            row = super().fetchone()
            if row is None:
                self._finish()
            return row

        def fetchall(self):
            rows = super().fetchall()
            self._finish()
            return rows

        def __next__(self):
            try:
                return super().__next__()
            except StopIteration:
                self._finish()
                raise

    class Connection(sqlite3.Connection):
        opened = None

        def execute(self, sql, params=()):
            was = self.in_transaction
            cursor = self.cursor(Cursor)
            cursor.execute(sql, params)
            now = time.perf_counter()
            if self.in_transaction and not was:
                self.opened = now
            if not self.in_transaction and was and self.opened is not None:
                with timeline.lock:
                    timeline.longest_txn = max(timeline.longest_txn, now - self.opened)
                self.opened = None
            return cursor

    return Connection


def _instrument(monkeypatch, timeline):
    factory = _tracked_factory(timeline)
    real = store._connect

    def connect(database_path):
        plain = real(database_path)
        plain.close()
        wait = store._LOCK_WAIT_SECONDS.get()
        seconds = store.CONTROL_BUSY_TIMEOUT_SECONDS if wait is None else wait
        connection = sqlite3.connect(
            database_path, timeout=seconds, isolation_level=None, factory=factory
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    monkeypatch.setattr(store, "_connect", connect)
    real_detect = stuck.detect

    def watching(connection, *args, **kwargs):
        if connection.in_transaction:
            timeline.detect_in_txn = True
        return real_detect(connection, *args, **kwargs)

    monkeypatch.setattr(stuck, "detect", watching)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def _old_sql(monkeypatch):
    """The detection as it was before paging: the oracle (and the 'before' measurement)."""

    def past_bound(connection, project_id, campaign_id, now, latest=None):
        row = connection.execute(
            """SELECT payload_json, created_at FROM events WHERE project_id=?
            AND event_type='campaign.blocked' AND json_extract(payload_json,'$.campaign_id')=?
            ORDER BY cursor DESC LIMIT 1""",
            (project_id, campaign_id),
        ).fetchone()
        return _past_bound_from_row(row, now)

    def decision(connection, org_id, project_id, campaign_id, key, latest=None):
        row = connection.execute(
            """SELECT payload_json FROM events WHERE event_type=? AND org_id=? AND project_id=?
            AND json_extract(payload_json,'$.campaign_id')=?
            AND json_extract(payload_json,'$.stage_key')=? ORDER BY cursor DESC LIMIT 1""",
            (STOP_EVENT, org_id, project_id, campaign_id, key),
        ).fetchone()
        if row is None:
            return None
        body = json.loads(row["payload_json"])
        if body.get("outcome") not in HOLDING:
            return None
        attempt = body.get("attempt")
        return {
            "outcome": body["outcome"],
            "attempt": attempt if isinstance(attempt, int) else None,
            "started": body.get("started") if isinstance(body.get("started"), bool) else None,
        }

    def unknown(connection, org_id, project_id, event_type):
        return [
            {**dict(r)}
            for r in connection.execute(
                """SELECT DISTINCT a.id, a.campaign_id, a.stage_key, a.attempt, a.updated_at,
                a.status, json_extract(e.payload_json,'$.code') AS code
                FROM events e JOIN campaign_stage_attempts a
                ON a.id=json_extract(e.payload_json,'$.attempt_id')
                JOIN campaigns c ON c.id=a.campaign_id AND c.org_id=? AND c.project_id=?
                WHERE e.project_id=? AND e.event_type=? AND a.settled_cents IS NULL
                AND (a.status='unknown' OR EXISTS (SELECT 1 FROM campaign_salad_attempts sa
                    WHERE sa.attempt_id=a.id AND sa.phase='unknown')) ORDER BY a.id""",
                (org_id, project_id, project_id, event_type),
            )
        ]

    monkeypatch.setattr(stuck, "_needs_operator_past_bound", past_bound)
    monkeypatch.setattr(stuck, "_profile_decision", decision)
    monkeypatch.setattr(stuck, "_unknown_needs_operator", unknown)
    monkeypatch.setattr(stuck, "_latest_blocked", lambda *a: {})
    monkeypatch.setattr(stuck, "_latest_profile_stops", lambda *a: {})


def _past_bound_from_row(row, now):
    if row is None:
        return None
    payload = json.loads(row["payload_json"])
    reason, bound = payload.get("needs_operator"), payload.get("bound_seconds")
    if not isinstance(reason, str) or not isinstance(bound, int):
        return None
    age = stuck._age(now, row["created_at"])
    if age < bound:
        return None
    return {
        "needs_operator": reason[:120],
        "stage_key": str(payload.get("stage_key") or "")[:80] or None,
        "bound_seconds": bound,
        "blocked_seconds": age,
    }


# ---------------------------------------------------------------- fixtures


def _actor(world):
    return world.sql("SELECT id FROM principals LIMIT 1")[0]["id"]


def _populate(world, events=0, attempts=0, past_bound=True):
    """Stuck conditions of every events-reading kind, then ``events`` of log bulk."""
    world.set_status("blocked", stop_reason="x", age=100)
    unknown_id = world.attempt("unknown", age=5000)
    # a different stage than the blocked_unknown one, so that stage reaches the profile lookup
    world.raw("UPDATE campaign_stage_attempts SET stage_key='other_stage' WHERE id=?", unknown_id)
    stage = world.stage
    world.sql("UPDATE campaign_stages SET status='blocked_unknown'")
    actor = _actor(world)

    def event(kind, payload, age=0):
        return (world.org, world.project, kind, 1, actor, ts(age), json.dumps(payload))

    rows = [
        event(
            "campaign.blocked",
            {
                "campaign_id": world.campaign,
                "stage_key": stage,
                "needs_operator": "waiting_for_human",
                "bound_seconds": 10 if past_bound else 10**9,
            },
            age=500,
        ),
        event(NEEDS_OPERATOR_EVENT, {"attempt_id": unknown_id, "code": "operator_needed"}, 50),
        event(
            STOP_EVENT,
            {
                "campaign_id": world.campaign,
                "stage_key": stage,
                "outcome": sorted(HOLDING)[0],
                "attempt": 1,
                "started": True,
            },
            60,
        ),
    ]
    heartbeat = {"note": "x" * 200, "salad_route_capacity": None}
    for i in range(events):
        kind = i % 20
        if kind == 0:
            rows.append(event("campaign.blocked", {"campaign_id": f"other_{i % 7}"}, 10_000))
        elif kind == 1:
            rows.append(event(NEEDS_OPERATOR_EVENT, {"attempt_id": f"old_{i % 2000}"}, 9_000))
        elif kind < 5:
            rows.append(event("execution.observation_reported", {"n": i, "pad": "y" * 150}))
        else:
            rows.append(event("worker.heartbeat", {**heartbeat, "n": i}))
    others = [
        (
            f"bulk_attempt_{i}",
            world.campaign,
            f"bulk_stage_{i}",
            1,
            "succeeded",
            0,
            None,
            1,
            ts(9000),
            ts(9000),
            0,
        )  # fmt: skip
        for i in range(attempts)
    ]
    with sqlite3.connect(world.db_path) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.executemany(
            "INSERT INTO events (org_id, project_id, event_type, resource_revision, "
            "actor_principal_id, created_at, payload_json) VALUES (?,?,?,?,?,?,?)",
            rows,
        )
        if others:
            db.executemany(
                """INSERT INTO campaign_stage_attempts (id, campaign_id, stage_key, attempt,
                status, hold_cents, grant_id, revision, created_at, updated_at, settled_cents)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                others,
            )
    return unknown_id


@pytest.fixture
def big_template(tmp_path):
    (tmp_path / "template").mkdir()
    world = World(tmp_path / "template")
    _populate(world, events=BIG_EVENTS, attempts=ATTEMPTS, past_bound=False)
    return world


def _copy_world(big_template, tmp_path):
    """A private copy of the big database (the template is never mutated)."""
    world = World.__new__(World)
    world.__dict__.update(big_template.__dict__)
    target = tmp_path / "copy.sqlite3"
    with sqlite3.connect(big_template.db_path) as source, sqlite3.connect(target) as dest:
        source.backup(dest)
    world.db_path = target
    return world


def _seed_unresolved(world, count=8):
    """Open findings of an earlier pass that no longer hold: the scan must resolve them."""
    for i in range(count):
        world.raw(
            """INSERT INTO campaign_stuck_findings (id, org_id, project_id, campaign_id,
            stage_key, code, subject, suggested_action, status, occurrences, first_seen_at,
            last_seen_at, evidence_json, receipt_sha256)
            VALUES (?,?,?,?,NULL,'no_progress',?,'x','open',1,?,?,'{}',?)""",
            f"seed_{i}", world.org, world.project, world.campaign, f"s{i}", ts(900), ts(900),
            "0" * 64,
        )  # fmt: skip


def _detect_now(world):
    connection = _connect(world.db_path)
    try:
        return stuck.detect(
            connection,
            world.org,
            world.project,
            stuck.get_settings(connection, world.org, world.project),
            NOW,
        )
    finally:
        connection.close()


# ---------------------------------------------------------------- (1) bounded statements


def test_no_transaction_or_statement_outlives_the_limit_on_a_big_log(
    big_template, tmp_path, monkeypatch, capsys
):
    world = _copy_world(big_template, tmp_path)
    timeline = Timeline()
    _instrument(monkeypatch, timeline)
    started = time.perf_counter()
    failures, errors = {}, []
    monkeypatch.setattr(
        stuck,
        "_record_scan_failure",
        lambda connection, project, error, count: errors.append(error),
    )
    scanned = stuck.scan_all(world.db_path, clock=lambda: NOW, failures=failures)
    assert not errors, repr(errors)
    assert (scanned, failures) == (1, {})
    total = time.perf_counter() - started
    _report(
        capsys,
        f"[after] events={BIG_EVENTS} scan={total:.2f}s "
        f"longest_statement={timeline.longest_statement * 1000:.0f}ms "
        f"longest_txn={timeline.longest_txn * 1000:.0f}ms",
    )
    assert not timeline.detect_in_txn
    assert timeline.longest_txn < LIMIT_SECONDS
    assert timeline.longest_statement < LIMIT_SECONDS, timeline.longest_statement_sql
    assert {f["code"] for f in world.findings("open")} >= {
        "campaign_blocked",
        "attempt_outcome_unknown",
    }


def test_the_old_snapshot_path_for_comparison(big_template, tmp_path, monkeypatch, capsys):
    """The measurement 'before': detection inside one read snapshot with the unpaged SQL."""
    world = _copy_world(big_template, tmp_path)
    timeline = Timeline()
    _instrument(monkeypatch, timeline)
    _old_sql(monkeypatch)
    connection = store._connect(world.db_path)
    try:
        started = time.perf_counter()
        with store._read_snapshot(connection):
            opened = time.perf_counter()
            stuck.detect(
                connection,
                world.org,
                world.project,
                stuck.get_settings(connection, world.org, world.project),
                NOW,
            )
            held = time.perf_counter() - opened
        assert time.perf_counter() >= started
    finally:
        connection.close()
    _report(
        capsys,
        f"[before] events={BIG_EVENTS} snapshot_open={held:.2f}s "
        f"longest_statement={timeline.longest_statement * 1000:.0f}ms",
    )


def test_the_write_lock_section_is_short_and_never_runs_detect(big_template, tmp_path, monkeypatch):
    world = _copy_world(big_template, tmp_path)
    _seed_unresolved(world)
    timeline = Timeline()
    _instrument(monkeypatch, timeline)
    real, seen = stuck._state_fingerprint, []

    def fingerprint(*args, **kwargs):
        value = real(*args, **kwargs)
        seen.append(value)
        if len(seen) == 2:  # the bracket just closed; the lock check comes next
            world.sql("UPDATE campaigns SET updated_at=updated_at || ''")
            world.sql("UPDATE campaigns SET stop_reason='moved'")
        return value

    monkeypatch.setattr(stuck, "_state_fingerprint", fingerprint)
    detects = []
    spy = stuck.detect

    def counting(connection, *args, **kwargs):
        detects.append(connection.in_transaction)
        return spy(connection, *args, **kwargs)

    monkeypatch.setattr(stuck, "detect", counting)
    assert stuck.scan_all(world.db_path, clock=lambda: NOW) == 1
    assert detects == [False, False]  # rolled back and retried outside the lock
    assert not timeline.detect_in_txn
    assert timeline.longest_txn < LIMIT_SECONDS, timeline.longest_txn
    assert len(world.events(stuck.RESOLVED)) == 8
    assert all(f["status"] == "resolved" for f in world.findings() if f["id"].startswith("seed_"))


# ---------------------------------------------------------------- (2) writers are not blocked


def test_a_heartbeat_style_writer_is_never_blocked_during_a_scan(
    big_template, tmp_path, monkeypatch
):
    world = _copy_world(big_template, tmp_path)
    _seed_unresolved(world)
    in_txn = []
    real_detect = stuck.detect
    monkeypatch.setattr(
        stuck,
        "detect",
        lambda connection, *a, **k: (
            in_txn.append(connection.in_transaction),
            real_detect(connection, *a, **k),
        )[1],
    )
    actor = _actor(world)
    done = threading.Event()
    latencies, errors = [], []

    def writer():
        connection = None
        try:
            with bounded_lock_wait(2):
                connection = _connect(world.db_path)
            while not done.is_set():
                started = time.perf_counter()
                try:
                    connection.execute("BEGIN IMMEDIATE")
                    connection.execute(
                        "INSERT INTO events (org_id, project_id, event_type, resource_revision, "
                        "actor_principal_id, created_at, payload_json) VALUES (?,?,?,?,?,?,?)",
                        (world.org, world.project, "worker.heartbeat", 1, actor, ts(0), "{}"),
                    )
                    connection.execute("COMMIT")
                except sqlite3.OperationalError as error:
                    errors.append(error)
                    if connection.in_transaction:
                        connection.execute("ROLLBACK")
                latencies.append(time.perf_counter() - started)
                time.sleep(0.02)
        finally:
            if connection is not None:
                connection.close()

    thread = threading.Thread(target=writer)
    thread.start()
    try:
        for _ in range(2):  # the project may be skipped while the writer moves state: fine
            stuck.scan_all(world.db_path, clock=lambda: NOW)
    finally:
        done.set()
        thread.join()
    assert in_txn and not any(in_txn)
    assert len(latencies) > 5  # the writer committed repeatedly while the scan ran
    assert errors == []
    assert max(latencies) < 1.0, max(latencies)


# ---------------------------------------------------------------- (3) parity


def test_paged_detection_equals_the_old_detection(world, monkeypatch):
    _populate(world, events=1200, attempts=30)
    monkeypatch.setattr(stuck, "EVENT_CHUNK_ROWS", 7)  # many windows on a small log
    new = _detect_now(world)
    _old_sql(monkeypatch)
    connection = _connect(world.db_path)
    try:
        with store._read_snapshot(connection):
            old = stuck.detect(
                connection,
                world.org,
                world.project,
                stuck.get_settings(connection, world.org, world.project),
                NOW,
            )
    finally:
        connection.close()
    codes = {f["code"] for f in new}
    assert {"blocked_past_bound", "attempt_outcome_unknown"} <= codes
    assert any(f["evidence"].get("needs_operator") == "operator_needed" for f in new)
    assert any("salad_profile_decision" in f["evidence"] for f in new)
    assert json.dumps(new, sort_keys=True) == json.dumps(old, sort_keys=True)


def test_scan_all_writes_what_the_old_scan_wrote(world, tmp_path, monkeypatch):
    _populate(world, events=300, past_bound=False)
    assert stuck.scan_all(world.db_path, clock=lambda: NOW) == 1
    (tmp_path / "old").mkdir()
    other = World(tmp_path / "old")
    _populate(other, events=300, past_bound=False)
    _old_sql(monkeypatch)
    other.scan()
    strip = lambda rows: sorted(  # noqa: E731
        (r["code"], r["status"], r["occurrences"], str(r["evidence"])) for r in rows
    )
    assert strip(world.findings()) == strip(other.findings()) and world.findings()
    assert len(world.events(stuck.DETECTED)) == len(other.events(stuck.DETECTED))


# ---------------------------------------------------------------- (4) the bracket


def _count_detects(monkeypatch, change_after_call=None, change=None):
    real, calls = stuck.detect, []

    def spying(*args, **kwargs):
        out = real(*args, **kwargs)
        calls.append(out)
        if change is not None and len(calls) == change_after_call:
            change()
        return out

    monkeypatch.setattr(stuck, "detect", spying)
    return calls


def test_state_moving_during_detection_discards_the_plan_and_retries(world, monkeypatch):
    world.set_status("blocked", stop_reason="x", age=100)
    calls = _count_detects(
        monkeypatch, 1, lambda: world.set_status("running")
    )  # the campaign recovers mid-detection
    assert stuck.scan_all(world.db_path, clock=lambda: NOW) == 1
    assert len(calls) == 2
    assert calls[0] and calls[1] == []  # the stale plan was discarded, never written
    assert world.findings() == [] and world.events(stuck.DETECTED) == []


def test_state_that_never_settles_skips_the_project_and_records_the_contention(world, monkeypatch):
    world.set_status("blocked", stop_reason="x", age=100)
    moves = iter(range(1000))
    calls = []
    real = stuck.detect

    def moving(*args, **kwargs):
        out = real(*args, **kwargs)
        calls.append(out)
        world.sql("UPDATE campaign_runner_lease SET holder_id=?", f"h{next(moves)}")
        return out

    monkeypatch.setattr(stuck, "detect", moving)
    world.sql("DELETE FROM campaign_runner_lease")
    world.sql("INSERT INTO campaign_runner_lease VALUES (1,'runner_a',?)", ts(-900))
    assert stuck.scan_all(world.db_path, clock=lambda: NOW) == 0  # skipped, and recorded
    assert len(calls) == 1 + stuck.MAX_DETECT_RETRIES
    assert world.findings() == [] and world.events(stuck.DETECTED) == []
    (failed,) = world.events(stuck.STUCK_SCAN_FAILED)  # never silent (ADR 0251)
    assert failed["error_class"] == "detect_contention"
    assert failed["attempts"] == 1 + stuck.MAX_DETECT_RETRIES


def test_a_change_after_the_bracket_is_still_redetected_under_the_lock(world, monkeypatch):
    world.set_status("blocked", stop_reason="x", age=100)
    calls = _count_detects(monkeypatch)
    real, seen = stuck._state_fingerprint, []

    def fingerprint(*args, **kwargs):
        value = real(*args, **kwargs)
        seen.append(value)
        if len(seen) == 2:  # the bracket is closed; the lock check comes next
            world.set_status("running")
        return value

    monkeypatch.setattr(stuck, "_state_fingerprint", fingerprint)
    assert stuck.scan_all(world.db_path, clock=lambda: NOW) == 1
    assert len(calls) == 2 and calls[0] and calls[1] == []
    assert world.findings() == []


def test_detection_refuses_to_run_inside_a_transaction(world):
    connection = _connect(world.db_path)
    try:
        connection.execute("BEGIN")
        with pytest.raises(RuntimeError):
            stuck._detect_bracketed(connection, world.org, world.project, NOW)
    finally:
        connection.close()
