"""ADR 0267: a reader lock-out on the control database no longer turns every request into 503.

The control database is in rollback-journal mode. While a writer holds PENDING or EXCLUSIVE
(a cache spill mid-transaction, or a COMMIT waiting for readers to leave) every new reader waits;
the API request gate's 2 s read-only probe used to fail and answer 503 "Control plane is not
ready." for ``GET /worker/execution-grants`` and every other route, and it ran on the event loop.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_execution import _owner, _worker

from tessera_control import sqlite_diagnostics
from tessera_control.api import create_app
from tessera_control.campaign_store import CampaignStore
from tessera_control.deployment import RequestGate, backend_status
from tessera_control.store import (
    CONTROL_CACHE_SPILL_PAGES,
    Store,
    _connect,
    canonical_digest,
    initialize_state,
)

GRANTS = "/worker/execution-grants"
WORKER = {"Authorization": "Bearer worker-token"}


def _state(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    initialize_state(state)
    owner = _owner(state)
    _, project = Store(state).create_project(
        owner, "project", canonical_digest({"name": "Pilot"}), {"name": "Pilot"}
    )
    _worker(state, owner, project["id"], "worker-token")
    return state


def _lock_out_readers(state: Path, seconds: float) -> threading.Thread:
    """Hold EXCLUSIVE (what a spilled or committing writer holds) for ``seconds``."""
    holder = sqlite3.connect(
        state / "tessera.sqlite3", isolation_level=None, check_same_thread=False
    )
    holder.execute("BEGIN EXCLUSIVE")

    def release() -> None:
        time.sleep(seconds)
        holder.execute("COMMIT")
        holder.close()

    thread = threading.Thread(target=release)
    thread.start()
    return thread


def test_locked_out_grants_poll_is_answered_not_503(tmp_path):
    state = _state(tmp_path)
    client = TestClient(create_app(state))
    assert client.get(GRANTS, headers=WORKER).status_code == 200  # a fresh "ready" verdict

    release = _lock_out_readers(state, 3.0)
    try:
        started = time.monotonic()
        response = client.get(GRANTS, headers=WORKER)
        elapsed = time.monotonic() - started
    finally:
        release.join()
    # Before ADR 0267 this was 503 "Control plane is not ready." after the probe's 2 s wait.
    assert response.status_code == 200, response.text
    assert response.json() == {"grants": []}
    # The listing itself was read after the lock cleared, not from any cached answer.
    assert elapsed >= 2.5


def test_lock_out_without_a_recent_fresh_ready_still_refuses(tmp_path):
    state = _state(tmp_path)
    client = TestClient(create_app(state))  # no request yet: nothing to reuse
    release = _lock_out_readers(state, 5.0)  # outlasts both 2 s probes below
    try:
        response = client.get(GRANTS, headers=WORKER)
        fresh = backend_status(state)
    finally:
        release.join()
    assert response.status_code == 503
    assert response.json() == {"detail": "Control plane is not ready."}
    # The unauthenticated probe (and /health/ready) stays a fresh read and reports the lock-out.
    assert fresh["reason"] == "state_unavailable"


def test_locked_probe_no_longer_blocks_the_event_loop(tmp_path):
    state = _state(tmp_path)
    # One shared event loop (the context manager), as under uvicorn.
    with TestClient(create_app(state)) as client:
        assert client.get(GRANTS, headers=WORKER).status_code == 200
        release = _lock_out_readers(state, 3.0)
        waiting = threading.Thread(target=lambda: client.get(GRANTS, headers=WORKER))
        try:
            waiting.start()
            time.sleep(0.3)  # the gated request is now inside its locked probe
            started = time.monotonic()
            assert client.get("/health/live").status_code == 200
            live = time.monotonic() - started
        finally:
            waiting.join()
            release.join()
    # The old gate ran its 2 s probe on the event loop, stalling this answer ~1.7 s.
    assert live < 1.0


# --- the gate's reuse rule, with a fake probe and clock ---------------------------------------

READY = {"status": "ready", "reason": None, "backend_identity": "b" * 24}
UNAVAILABLE = {"status": "unready", "reason": "state_unavailable", "backend_identity": None}


class _Probe:
    def __init__(self):
        self.results = []

    def __call__(self, _state_dir):
        return self.results.pop(0)


def _gate(**kwargs):
    probe, now = _Probe(), [100.0]
    gate = RequestGate(Path("unused"), clock=lambda: now[0], probe=probe, **kwargs)
    return gate, probe, now


def test_gate_reuses_only_a_recent_ready_on_the_same_file_for_a_lock_error():
    gate, probe, now = _gate(reuse_seconds=60)
    probe.results = [
        (READY, (1, 7), None),
        (UNAVAILABLE, (1, 7), 5),  # SQLITE_BUSY on the same file: reused
        (UNAVAILABLE, (1, 7), 261),  # SQLITE_BUSY_RECOVERY (extended): reused
        (UNAVAILABLE, (1, 8), 5),  # the file was replaced (restore): refused
        (UNAVAILABLE, (1, 7), None),  # I/O or other error: refused
        (UNAVAILABLE, (1, 7), 5),  # too old: refused
    ]
    assert gate.status() == READY
    now[0] = 130.0
    assert gate.status() == READY
    assert gate.status() == READY
    assert gate.status() == UNAVAILABLE
    assert gate.status() == UNAVAILABLE
    probe.results.insert(0, (READY, (1, 7), None))
    assert gate.status() == READY  # fresh again at t=130
    now[0] = 190.5
    assert gate.status() == UNAVAILABLE


@pytest.mark.parametrize("reason", ["schema_mismatch", "recovery_hold"])
def test_a_fresh_refusal_forgets_the_ready_verdict(reason):
    gate, probe, _ = _gate()
    refused = {"status": "unready", "reason": reason, "backend_identity": None}
    probe.results = [(READY, (1, 7), None), (refused, (1, 7), None), (UNAVAILABLE, (1, 7), 5)]
    assert gate.status() == READY
    assert gate.status() == refused
    assert gate.status() == UNAVAILABLE


def test_reused_verdict_age_counts_from_the_probe_start():
    gate, probe, now = _gate(reuse_seconds=60)

    def slow_ready(_state_dir):
        now[0] += 2.0  # the fresh probe itself waits 2 s (t=100 -> 102)
        return READY, (1, 7), None

    probe.results = [(UNAVAILABLE, (1, 7), 5)]
    gate._probe = slow_ready
    assert gate.status() == READY
    gate._probe = probe
    now[0] = 160.5  # 60.5 s after the probe started, 58.5 s after it ended
    assert gate.status() == UNAVAILABLE


def test_a_late_ready_overtaken_by_a_concurrent_refusal_is_not_remembered():
    gate, probe, _ = _gate()
    refused = {"status": "unready", "reason": "schema_mismatch", "backend_identity": None}
    inner = []

    def ready_after_a_concurrent_refusal(_state_dir):
        # Another request's probe starts later but records its refusal first.
        gate._probe = probe
        probe.results = [(refused, (1, 7), None)]
        inner.append(gate.status())
        return READY, (1, 7), None

    gate._probe = ready_after_a_concurrent_refusal
    assert gate.status() == READY  # that probe's own answer is still its fresh read
    assert inner == [refused]
    probe.results = [(UNAVAILABLE, (1, 7), 5)]
    assert gate.status() == UNAVAILABLE  # the stale "ready" was not stored for reuse


def test_gate_logs_a_lock_wait_without_data(caplog):
    gate, probe, now = _gate()
    probe.results = [(READY, (1, 7), None), (UNAVAILABLE, (1, 7), 5), (UNAVAILABLE, (1, 7), 5)]
    gate.status()
    with caplog.at_level(logging.WARNING, logger="tessera_control.deployment"):
        now[0] = 102.0
        gate.status()
        gate.status()  # rate-limited: one line per interval
    lines = [r.getMessage() for r in caplog.records if "request_gate_lock_wait" in r.message]
    assert lines == [
        "request_gate_lock_wait sqlite_errorcode=5 probe_ms=0 verdict=reused_ready age_ms=2000"
    ]


# --- holds that lock readers out are shorter ---------------------------------------------------


def _bulk_table(state: Path) -> None:
    with sqlite3.connect(state / "tessera.sqlite3", isolation_level=None) as connection:
        connection.execute("CREATE TABLE spill_probe (id INTEGER PRIMARY KEY, body BLOB)")
        connection.execute("BEGIN")
        connection.executemany(
            "INSERT INTO spill_probe (body) VALUES (randomblob(3000))", [()] * 2500
        )
        connection.execute("COMMIT")


def test_control_writer_no_longer_spills_and_locks_readers_out(tmp_path):
    state = tmp_path / "state"
    initialize_state(state)
    _bulk_table(state)
    database = state / "tessera.sqlite3"

    # Default SQLite: ~2000 dirty pages outgrow the 2 MiB cache, spill, and lock readers out.
    plain = sqlite3.connect(database, isolation_level=None)
    plain.execute("BEGIN IMMEDIATE")
    plain.execute("UPDATE spill_probe SET body=randomblob(3000) WHERE id <= 2000")
    assert backend_status(state)["reason"] == "state_unavailable"
    plain.execute("ROLLBACK")
    plain.close()

    control = _connect(database)
    assert control.execute("PRAGMA cache_spill").fetchone()[0] == CONTROL_CACHE_SPILL_PAGES
    control.execute("BEGIN IMMEDIATE")
    control.execute("UPDATE spill_probe SET body=randomblob(3000) WHERE id <= 2000")
    assert backend_status(state)["status"] == "ready"  # readers still read during the body
    control.execute("ROLLBACK")
    control.close()


def test_slow_runner_transaction_names_split_rows_and_site(tmp_path, caplog, monkeypatch):
    state = tmp_path / "state"
    initialize_state(state)
    monkeypatch.setattr(sqlite_diagnostics, "SLOW_WRITE_THRESHOLD_MS", -1.0)
    store = CampaignStore(state)
    with caplog.at_level(logging.WARNING, logger="tessera_control.sqlite_diagnostics"):
        with store.runner_connection() as connection:
            connection.execute("CREATE TABLE secret_probe (value TEXT)")
            connection.execute("INSERT INTO secret_probe VALUES ('do-not-log-me')")
    (line,) = [r.getMessage() for r in caplog.records if "op=runner_connection" in r.message]
    assert line.startswith("slow_write_transaction op=runner_connection held_ms=")
    for field in ("wait_ms=", "body_ms=", "commit_ms=", "changes=1 "):
        assert field in line
    assert "site=test_request_gate_lock_wait.py:" in line
    assert line.endswith(":test_slow_runner_transaction_names_split_rows_and_site")
    assert "do-not-log-me" not in line and "INSERT" not in line


def test_idle_sweep_spell_start_reads_by_event_type_not_the_whole_project(tmp_path):
    from tessera_control.campaign_slot_reclaim import _spell_start

    state = tmp_path / "state"
    initialize_state(state)
    connection = _connect(state / "tessera.sqlite3")
    statements: list[str] = []
    connection.set_trace_callback(statements.append)
    try:
        assert _spell_start(connection, "project", "campaign") == 0
        connection.set_trace_callback(None)
        (statement,) = [s for s in statements if "FROM events" in s]
        plan = [row[3] for row in connection.execute(f"EXPLAIN QUERY PLAN {statement}")]
    finally:
        connection.close()
    # Without index statistics the project index walked every project event per idle campaign
    # inside the runner's write transaction; the rare resume types are read by type instead.
    assert any("events_by_type_cursor" in step for step in plan), plan
    assert not any("events_by_project_cursor" in step for step in plan), plan
