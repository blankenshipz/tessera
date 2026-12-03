"""The stuck scan analyses on a read snapshot and takes the write lock only to write."""

from __future__ import annotations

import pytest
from test_campaign_stuck import NOW, World

from tessera_control import campaign_stuck as stuck
from tessera_control.store import _connect, bounded_lock_wait


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def _hold_writer(db_path):
    holder = _connect(db_path)
    holder.execute("BEGIN IMMEDIATE")
    return holder


def test_a_scan_with_nothing_to_write_takes_no_write_lock(world):
    holder = _hold_writer(world.db_path)
    try:
        with bounded_lock_wait(0.05):
            assert stuck.scan_all(world.db_path, clock=lambda: NOW) == 1
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert world.findings() == []


def test_a_scan_with_something_to_write_waits_for_the_lock(world):
    world.set_status("blocked", stop_reason="x", age=100)
    holder = _hold_writer(world.db_path)
    try:
        with bounded_lock_wait(0.05):
            # the per-project failure is swallowed: nothing scanned, nothing written
            assert stuck.scan_all(world.db_path, clock=lambda: NOW) == 0
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert world.findings() == []


def test_scan_all_matches_scan_project_on_a_stuck_campaign(world, tmp_path):
    world.set_status("blocked", stop_reason="budget_refused:s1", age=100)
    assert stuck.scan_all(world.db_path, clock=lambda: NOW) == 1
    via_all = [
        {k: v for k, v in f.items() if k != "id"} | {"id": f["id"]} for f in world.findings()
    ]
    (tmp_path / "other").mkdir()
    other = World(tmp_path / "other")
    other.set_status("blocked", stop_reason="budget_refused:s1", age=100)
    other.scan()
    via_project = other.findings()
    strip = lambda rows: sorted(  # noqa: E731
        (r["code"], r["status"], r["occurrences"], str(r["evidence"])) for r in rows
    )
    assert strip(via_all) == strip(via_project) and via_all
    assert len(world.events(stuck.DETECTED)) == len(other.events(stuck.DETECTED)) == len(via_all)


def test_a_repeat_scan_is_idempotent_and_resolves_when_cleared(world):
    world.set_status("blocked", stop_reason="x", age=100)
    for _ in range(2):
        assert stuck.scan_all(world.db_path, clock=lambda: NOW) == 1
    assert len(world.events(stuck.DETECTED)) == 1
    world.set_status("running")
    assert stuck.scan_all(world.db_path, clock=lambda: NOW) == 1
    assert len(world.events(stuck.RESOLVED)) == 1
    assert stuck.scan_all(world.db_path, clock=lambda: NOW) == 1
    assert len(world.events(stuck.RESOLVED)) == 1


def test_state_changed_after_the_snapshot_is_redetected_not_applied_stale(world, monkeypatch):
    world.set_status("blocked", stop_reason="x", age=100)
    import contextlib

    from tessera_control import store

    real_snapshot, real_detect = store._read_snapshot, stuck.detect
    calls = []

    @contextlib.contextmanager
    def snapshot_then_recover(connection):
        with real_snapshot(connection):
            yield
        if "snapshot" not in calls:  # the snapshot is over: the campaign recovers before the write
            calls.append("snapshot")
            world.set_status("running")

    def counting_detect(*args, **kwargs):
        out = real_detect(*args, **kwargs)
        calls.append(len(out))
        return out

    monkeypatch.setattr(store, "_read_snapshot", snapshot_then_recover)
    monkeypatch.setattr(stuck, "detect", counting_detect)
    assert stuck.scan_all(world.db_path, clock=lambda: NOW) == 1
    assert calls[0] >= 1 and calls[-1] == 0 and len(calls) == 3  # re-detected under the lock
    assert world.findings() == []  # the stale plan was never written
    assert world.events(stuck.DETECTED) == []


def test_a_finding_resolved_between_snapshot_and_write_is_not_resolved_twice(world, monkeypatch):
    world.set_status("blocked", stop_reason="x", age=100)
    assert stuck.scan_all(world.db_path, clock=lambda: NOW) == 1
    world.set_status("running")
    import contextlib

    from tessera_control import store

    real = store._read_snapshot
    state = {"n": 0}

    @contextlib.contextmanager
    def snapshot_then_resolve_elsewhere(connection):
        with real(connection):
            yield
        state["n"] += 1  # the snapshot is over: another writer resolves the finding
        world.sql("UPDATE campaign_stuck_findings SET status='resolved', resolved_at='x'")

    monkeypatch.setattr(store, "_read_snapshot", snapshot_then_resolve_elsewhere)
    assert stuck.scan_all(world.db_path, clock=lambda: NOW) == 1
    assert state["n"] == 1
    assert world.events(stuck.RESOLVED) == []  # already resolved by the other writer


def _after_snapshot(monkeypatch, change):
    """Run ``change`` once, right after the read snapshot ends and before the write lock."""
    import contextlib

    from tessera_control import store

    real = store._read_snapshot
    state = {"done": False}

    @contextlib.contextmanager
    def snapshot_then_change(connection):
        with real(connection):
            yield
        if not state["done"]:
            state["done"] = True
            change()

    monkeypatch.setattr(store, "_read_snapshot", snapshot_then_change)


def _spy_detect(monkeypatch):
    real, calls = stuck.detect, []

    def spying(*args, **kwargs):
        out = real(*args, **kwargs)
        calls.append(out)
        return out

    monkeypatch.setattr(stuck, "detect", spying)
    return calls


def test_a_runner_lease_renewed_in_the_window_writes_no_stale_finding(world, monkeypatch):
    from test_campaign_stuck import ts

    world.set_status("running", age=30)
    world.sql("DELETE FROM campaign_runner_lease")
    world.sql("INSERT INTO campaign_runner_lease VALUES (1,'runner_a',?)", ts(900))
    calls = _spy_detect(monkeypatch)
    _after_snapshot(
        monkeypatch,
        lambda: world.sql("UPDATE campaign_runner_lease SET expires_at=?", ts(-30)),
    )
    assert stuck.scan_all(world.db_path, clock=lambda: NOW) == 1
    assert [c["code"] for c in calls[0]] == ["runner_lease_stale"]  # the snapshot did plan it
    assert len(calls) == 2  # re-detected under the lock
    assert all(f["code"] != "runner_lease_stale" for f in world.findings())
    assert world.events(stuck.DETECTED) == []


def test_a_needs_operator_event_in_the_window_is_redetected(world, monkeypatch):
    import json

    from test_campaign_stuck import ts

    from tessera_control.campaign_reconciled_unknown import NEEDS_OPERATOR_EVENT

    world.set_status("blocked", stop_reason="x", age=100)
    attempt_id = world.attempt("unknown", age=5000)
    calls = _spy_detect(monkeypatch)

    def add_event():
        actor = world.sql("SELECT id FROM principals LIMIT 1")[0]["id"]
        world.sql(
            "INSERT INTO events (org_id, project_id, event_type, resource_revision, "
            "actor_principal_id, created_at, payload_json) VALUES (?,?,?,1,?,?,?)",
            world.org, world.project, NEEDS_OPERATOR_EVENT, actor, ts(0),
            json.dumps({"attempt_id": attempt_id, "code": "operator_needed"}),
        )  # fmt: skip

    _after_snapshot(monkeypatch, add_event)
    assert stuck.scan_all(world.db_path, clock=lambda: NOW) == 1
    assert len(calls) == 2
    unknown = [f for f in world.findings("open") if f["code"] == "attempt_outcome_unknown"]
    assert unknown and unknown[0]["evidence"].get("needs_operator") == "operator_needed"


def _salad_world(world):
    from test_campaign_stuck import ts

    world.set_status("blocked", stop_reason="x", age=100)
    attempt_id = world.attempt("running", age=100)
    world.raw(
        "INSERT INTO campaign_salad_attempts (attempt_id, phase, revision, updated_at) "
        "VALUES (?, 'awaiting_lease', 1, ?)",
        attempt_id, ts(100),
    )  # fmt: skip
    return attempt_id


def test_a_salad_phase_change_in_the_window_is_redetected(world, monkeypatch):
    attempt_id = _salad_world(world)
    calls = _spy_detect(monkeypatch)
    _after_snapshot(
        monkeypatch,
        lambda: world.sql(
            "UPDATE campaign_salad_attempts SET phase='leased' WHERE attempt_id=?", attempt_id
        ),
    )
    assert stuck.scan_all(world.db_path, clock=lambda: NOW) == 1
    assert len(calls) == 2


def test_a_same_second_status_change_with_the_same_row_count_is_redetected(world, monkeypatch):
    attempt_id = world.attempt("running", age=100)
    world.set_status("blocked", stop_reason="x", age=100)
    calls = _spy_detect(monkeypatch)
    _after_snapshot(
        monkeypatch,
        lambda: world.sql(
            "UPDATE campaign_stage_attempts SET status='unknown' WHERE id=?", attempt_id
        ),  # updated_at and the row count are untouched
    )
    assert stuck.scan_all(world.db_path, clock=lambda: NOW) == 1
    assert len(calls) == 2


def test_with_no_change_in_the_window_the_snapshot_plan_is_applied_once(world, monkeypatch):
    world.set_status("blocked", stop_reason="x", age=100)
    calls = _spy_detect(monkeypatch)
    _after_snapshot(monkeypatch, lambda: None)
    assert stuck.scan_all(world.db_path, clock=lambda: NOW) == 1
    assert len(calls) == 1 and calls[0]
    assert world.events(stuck.DETECTED)
