"""The stuck scan's fingerprint covers what detection uses, in derived form (ADR 0251).

The runner rewrites its lease every tick and every execution-lease renewal rewrites its lease row
and appends an event; none of that may move the fingerprint, or a slow detection would never
bracket cleanly and the scanner would silently write nothing."""

from __future__ import annotations

import json
import sqlite3
import threading
import time

import pytest
from test_campaign_stuck import NOW, World, ts

from tessera_control import campaign_stuck as stuck
from tessera_control.store import _connect


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def _actor(world):
    return world.sql("SELECT id FROM principals LIMIT 1")[0]["id"]


def _event(world, kind, payload=None, project=None, actor=None):
    world.raw(
        "INSERT INTO events (org_id, project_id, event_type, resource_revision, "
        "actor_principal_id, created_at, payload_json) VALUES (?,?,?,?,?,?,?)",
        world.org, project or world.project, kind, 1, actor or _actor(world), ts(0),
        json.dumps(payload or {}),
    )  # fmt: skip


def _fp(world, now=NOW):
    connection = _connect(world.db_path)
    try:
        return stuck._state_fingerprint(connection, world.org, world.project, now)
    finally:
        connection.close()


def _runner(world, expires_ago):
    world.sql("DELETE FROM campaign_runner_lease")
    world.sql("INSERT INTO campaign_runner_lease VALUES (1,'runner_a',?)", ts(expires_ago))


def _live_lease(world, expires_ago=-1000):
    world.grant_and_lease(expires_ago)
    world.attempt("running", grant_id="grant_1")


def test_event_types_constant_names_the_readers_event_types():
    from tessera_control import campaign_heavy_guard_readout as readout
    from tessera_control.campaign_reconciled_unknown import NEEDS_OPERATOR_EVENT
    from tessera_control.campaign_salad_fallback import STOP_EVENT

    assert set(stuck.DETECTION_EVENT_TYPES) == {
        "campaign.blocked",
        NEEDS_OPERATOR_EVENT,
        STOP_EVENT,
        readout.FALLBACK_EVENT,
        readout.WAITING_EVENT,
        readout.PLACED_EVENT,
        readout.UNEXPLAINED_EVENT,
        "campaign.stage_waiting_operator_config_stale",
        "campaign.stage_operator_config_hold_cleared",
        "campaign.stage_waiting_credential_version_mismatch",
        "campaign.stage_credential_hold_cleared",
    }
    assert "worker.heartbeat" not in stuck.DETECTION_EVENT_TYPES
    assert "execution.lease_renewed" not in stuck.DETECTION_EVENT_TYPES


def test_renewals_and_heartbeats_do_not_move_the_fingerprint(world):
    _runner(world, expires_ago=-1000)
    _live_lease(world)
    before = _fp(world)
    # the runner tick and a lease renewal (row rewrite plus its event), a heartbeat
    world.sql("UPDATE campaign_runner_lease SET expires_at=?", ts(-1500))
    world.sql("UPDATE execution_leases SET renewed_at=?, expires_at=?", ts(0), ts(-2000))
    _event(world, "execution.lease_renewed", {"lease_id": "lease_1"})
    _event(world, "worker.heartbeat", {})
    _event(world, "observation.recorded", {})
    assert _fp(world) == before


@pytest.mark.parametrize(
    "change",
    [
        "needs_operator",
        "blocked_event",
        "profile_stop",
        "heavy_fallback",
        "status",
        "salad_phase",
        "lease_stale",
        "lease_replaced",
        "runner_holder",
        "runner_stale",
    ],
)
def test_detection_relevant_changes_move_the_fingerprint(world, change):
    _runner(world, expires_ago=-1000)
    _live_lease(world)
    world.raw(
        "INSERT INTO campaign_salad_attempts (attempt_id, phase, revision, updated_at) "
        "VALUES ('attempt_1_running', 'leased', 1, ?)",
        ts(0),
    )
    before = _fp(world)
    if change == "needs_operator":
        _event(world, "campaign.unknown_needs_operator", {"attempt_id": "x", "code": "c"})
    elif change == "blocked_event":
        _event(world, "campaign.blocked", {"campaign_id": world.campaign})
    elif change == "profile_stop":
        _event(world, "campaign.salad_profile_fallback_stopped", {})
    elif change == "heavy_fallback":
        _event(world, "campaign.heavy_stage_local_fallback", {})
    elif change == "status":
        world.set_status("blocked", stop_reason="x", age=10)
    elif change == "salad_phase":
        world.sql("UPDATE campaign_salad_attempts SET phase='executing'")
    elif change == "lease_stale":  # crosses the grace boundary at the same ``now``
        world.sql(
            "UPDATE execution_leases SET expires_at=?", ts(stuck.DEFAULT_LEASE_GRACE_SECONDS + 5)
        )
    elif change == "lease_replaced":
        world.raw(
            """INSERT INTO execution_leases (id, grant_id, worker_principal_id, epoch, issued_at,
            expires_at, hard_expires_at, renewed_at)
            VALUES ('lease_2', 'grant_1', 'worker_1', 2, ?, ?, ?, ?)""",
            ts(-2000), ts(-3000), ts(-3100), ts(-2000),
        )  # fmt: skip
    elif change == "runner_holder":
        world.sql("UPDATE campaign_runner_lease SET holder_id='runner_b'")
    elif change == "runner_stale":
        _runner(world, expires_ago=stuck.DEFAULT_LEASE_GRACE_SECONDS + 5)
    assert _fp(world) != before


def test_another_projects_events_do_not_move_the_fingerprint(world):
    before = _fp(world)
    world.raw("PRAGMA foreign_keys=OFF")
    _event(world, "campaign.blocked", {"campaign_id": "other"}, project="project_other")
    assert _fp(world) == before


def test_slow_detection_with_renewing_writers_still_writes_its_findings(world, monkeypatch):
    world.set_status("blocked", stop_reason="x", age=100)
    _runner(world, expires_ago=-1000)
    _live_lease(world)
    actor = _actor(world)
    stop = threading.Event()
    renewals = {"runner": 0, "lease": 0}

    def runner_writer():
        db = sqlite3.connect(world.db_path, timeout=10)
        n = 0
        while not stop.is_set():
            n += 1
            try:
                with db:
                    db.execute("UPDATE campaign_runner_lease SET expires_at=?", (ts(-1000 - n),))
                renewals["runner"] += 1
            except sqlite3.OperationalError:
                pass
            stop.wait(0.3)
        db.close()

    def lease_writer():
        db = sqlite3.connect(world.db_path, timeout=10)
        n = 0
        while not stop.is_set():
            n += 1
            try:
                with db:
                    db.execute(
                        "UPDATE execution_leases SET renewed_at=?, expires_at=?",
                        (ts(0), ts(-1000 - n)),
                    )
                    db.execute(
                        "INSERT INTO events (org_id, project_id, event_type, resource_revision, "
                        "actor_principal_id, created_at, payload_json) VALUES (?,?,?,?,?,?,?)",
                        (
                            world.org,
                            world.project,
                            "execution.lease_renewed",
                            1,
                            actor,
                            ts(0),
                            "{}",
                        ),
                    )
                renewals["lease"] += 1
            except sqlite3.OperationalError:
                pass
            stop.wait(0.3)
        db.close()

    real, calls = stuck.detect, []

    def slow(*args, **kwargs):
        out = real(*args, **kwargs)
        calls.append(out)
        time.sleep(1.5)  # a bracket far longer than a runner tick
        return out

    monkeypatch.setattr(stuck, "detect", slow)
    threads = [threading.Thread(target=f, daemon=True) for f in (runner_writer, lease_writer)]
    for t in threads:
        t.start()
    try:
        scanned = stuck.scan_all(world.db_path, clock=lambda: NOW)
    finally:
        stop.set()
        for t in threads:
            t.join(5)
    assert scanned == 1
    assert len(calls) == 1  # the bracket held: no retry, no skip
    assert renewals["runner"] >= 3 and renewals["lease"] >= 3
    assert [f["code"] for f in world.findings("open")] == ["campaign_blocked"]
    assert world.events(stuck.STUCK_SCAN_FAILED) == []


def test_contention_is_recorded_at_the_first_and_every_tenth_failure_and_resets(world, monkeypatch):
    world.set_status("blocked", stop_reason="x", age=100)
    real = stuck.detect
    moving = {"on": True}
    planned = []

    def detect(*args, **kwargs):
        out = real(*args, **kwargs)
        planned.append(out)
        if moving["on"]:  # a detection-relevant change on every try
            _event(world, "campaign.blocked", {"campaign_id": world.campaign})
        return out

    monkeypatch.setattr(stuck, "detect", detect)
    failures: dict = {}
    for n in range(1, 11):
        assert stuck.scan_all(world.db_path, clock=lambda: NOW, failures=failures) == 0
        assert failures == {(world.org, world.project): n}
        expected = 1 if n < 10 else 2
        assert len(world.events(stuck.STUCK_SCAN_FAILED)) == expected, n
    first, tenth = world.events(stuck.STUCK_SCAN_FAILED)
    assert first["error_class"] == tenth["error_class"] == "detect_contention"
    assert first["consecutive_failures"] == 1 and tenth["consecutive_failures"] == 10
    assert first["attempts"] == 1 + stuck.MAX_DETECT_RETRIES
    assert world.findings() == [] and world.events(stuck.DETECTED) == []  # nothing from the plan
    moving["on"] = False
    assert stuck.scan_all(world.db_path, clock=lambda: NOW, failures=failures) == 1
    assert failures == {}  # cleared by the clean pass
    assert [f["code"] for f in world.findings("open")] == ["campaign_blocked"]
    moving["on"] = True
    stuck.scan_all(world.db_path, clock=lambda: NOW, failures=failures)
    assert len(world.events(stuck.STUCK_SCAN_FAILED)) == 3  # a new first failure
    assert world.events(stuck.STUCK_SCAN_FAILED)[-1]["consecutive_failures"] == 1


def test_the_first_skip_is_logged_at_warning(world, monkeypatch, caplog):
    world.set_status("blocked", stop_reason="x", age=100)
    real = stuck.detect

    def detect(*args, **kwargs):
        out = real(*args, **kwargs)
        _event(world, "campaign.blocked", {"campaign_id": world.campaign})
        return out

    monkeypatch.setattr(stuck, "detect", detect)
    with caplog.at_level("WARNING", logger=stuck.log.name):
        stuck.scan_all(world.db_path, clock=lambda: NOW, failures={})
    assert any(r.levelname == "WARNING" and "kept moving" in r.getMessage() for r in caplog.records)
