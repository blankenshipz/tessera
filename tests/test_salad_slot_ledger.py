"""ADR 0241 (control half): one Salad slot ledger across control, executor and guardian limits.

Synthetic rows only: the executor report is a ``worker.heartbeat`` event, the guardian frame a
frame row plus control's own guardian read; nothing here proves a provider behavior."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

from salad_campaign_fixture import (  # noqa: F401
    SaladWorld,
    salad_provider_reset,
)

from tessera_control.campaign_provider_salad import register_provider_instance
from tessera_control.campaign_providers import get_provider
from tessera_control.campaign_salad_slots import (
    CAPACITY_STALE_SECONDS,
    ledger,
    project_ledgers,
)

NOW = "2026-01-01T00:00:00Z"


def _sql(world: SaladWorld, sql: str, *args) -> None:
    connection = sqlite3.connect(world.env.state / "tessera.sqlite3", timeout=30)
    try:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(sql, args)
        connection.commit()
    finally:
        connection.close()


def _ledger(world: SaladWorld, **kwargs):
    connection = sqlite3.connect(world.env.state / "tessera.sqlite3", timeout=30)
    try:
        return ledger(
            connection,
            get_provider("salad"),
            now=datetime.now(UTC),
            project_id=world.env.project["id"],
            **kwargs,
        )
    finally:
        connection.close()


def _grant(world: SaladWorld, grant_id: str, status: str = "active", worker: str | None = None):
    """A grant row with dummy values (foreign keys are off in ``_sql``)."""
    _sql(
        world,
        "INSERT INTO execution_grants (id, project_id, task_id, task_revision, plan_digest, "
        "worker_principal_id, snapshot_id, snapshot_digest, snapshot_release_id, "
        "snapshot_release_expires_at, pinned_image, currency, max_exposure_cents, "
        "acknowledges_unmeasured_infrastructure, status, revision, epoch, expires_at, "
        "created_at, updated_at, created_by_principal_id) VALUES "
        "(?, 'p', ?, 1, 'd', ?, 's', 'd', 'r', ?, 'i', 'USD', 0, 0, ?, 1, 1, ?, ?, ?, 'c')",
        grant_id,
        "task_" + grant_id,
        worker or world.env.worker["id"],
        NOW,
        status,
        NOW,
        NOW,
        NOW,
    )


def _ghost(
    world: SaladWorld, ghost: str, *, status="running", phase="executing", grant="g"
) -> None:
    _sql(
        world,
        "INSERT INTO campaign_stage_attempts (id, campaign_id, stage_key, attempt, status, "
        "hold_cents, grant_id, revision, created_at, updated_at, provider_id) "
        "VALUES (?, 'ghost_campaign', ?, 1, ?, 0, ?, 1, ?, ?, 'salad')",
        ghost,
        ghost,
        status,
        grant,
        NOW,
        NOW,
    )
    _sql(
        world,
        "INSERT INTO campaign_salad_attempts (attempt_id, phase, revision, updated_at) "
        "VALUES (?, ?, 1, ?)",
        ghost,
        phase,
        NOW,
    )


def _heartbeat(world: SaladWorld, **capacity) -> None:
    """The executor's capacity report, as the worker heartbeat event carries it."""
    report = {
        "max_concurrent_paid_routes": 2,
        "in_flight": 0,
        "leased_pending": 0,
        "guardian_open_frames": None,
        "guardian_max_open_frames": None,
        "lease_at_admission": True,
        **capacity,
    }
    project = world.env.project["id"]
    org = world.env.owner["org_id"]
    with world.env.store.runner_connection() as connection:
        world.env.store._event(
            connection,
            {"id": world.env.worker["id"], "org_id": org},
            project,
            None,
            "worker.heartbeat",
            1,
            {"worker_id": "w1", "salad_route_capacity": report},
        )


def _world(tmp_path, width: int | None) -> SaladWorld:
    world = SaladWorld(tmp_path)
    register_provider_instance(world.profiles, guardian_reader=world.guardian, route_width=width)
    return world


def _frame(world: SaladWorld, attempt_id: str, verdict: str, *, sequence: int = 1) -> None:
    _sql(
        world,
        "INSERT INTO execution_frames (frame_id, kind, org_id, project_id, provider_id, "
        "idempotency_key, campaign_attempt_id, hold_cents, created_at, state, revision, "
        "updated_at) VALUES (?, 'stage', 'o', 'p', 'salad', ?, ?, 0, ?, 'requested', 1, ?)",
        "frame_" + attempt_id,
        "key_" + attempt_id,
        attempt_id,
        NOW,
        NOW,
    )
    _sql(
        world,
        "UPDATE execution_frames SET guardian_reservation_id='r', revision=2 WHERE frame_id=?",
        "frame_" + attempt_id,
    )
    _sql(
        world,
        "INSERT INTO execution_frame_guardian_records (frame_id, org_id, project_id, "
        "guardian_reservation_id, verdict, record_sequence, record_digest, read_at) "
        "VALUES (?, 'o', 'p', 'r', ?, ?, ?, ?)",
        "frame_" + attempt_id,
        verdict,
        sequence,
        "a" * 64,
        NOW,
    )


def test_an_open_guardian_frame_with_no_live_attempt_is_held(tmp_path):
    world = _world(tmp_path, 2)
    _ghost(world, "done", status="succeeded", phase="settled", grant="gd")
    _frame(world, "done", "open")
    entry = _ledger(world)
    assert [(h["attempt_id"], h["reason"]) for h in entry["held"]] == [
        ("done", "open_frame_no_live_attempt")
    ]
    assert entry["free_slots"] == 1 and entry["binding_limit"] == "control_width"


def test_a_stopped_guardian_frame_holds_nothing(tmp_path):
    world = _world(tmp_path, 2)
    _ghost(world, "done", status="succeeded", phase="settled", grant="gd")
    _frame(world, "done", "stopped")
    assert _ledger(world)["held"] == []


def test_an_unknown_attempt_with_a_reconciled_grant_is_free(tmp_path):
    world = _world(tmp_path, 1)
    _ghost(world, "lost", status="unknown", phase="unknown", grant="gl")
    _sql(world, "UPDATE campaign_salad_attempts SET route_id='route_1' WHERE attempt_id='lost'")
    _grant(world, "gl", "active")
    entry = _ledger(world)
    assert [h["reason"] for h in entry["held"]] == ["unknown_unreconciled"]
    assert entry["free_slots"] == 0
    _sql(world, "UPDATE execution_grants SET status='reconciled' WHERE id='gl'")
    entry = _ledger(world)
    assert entry["held"] == [] and entry["free_slots"] == 1


def test_free_slots_never_exceed_the_executor_or_guardian_limit(tmp_path):
    world = _world(tmp_path, 4)
    _heartbeat(world, max_concurrent_paid_routes=3, in_flight=2, leased_pending=0)
    entry = _ledger(world)
    # Control holds nothing, but the executor reports 2 of 3 routes in flight.
    assert entry["free_slots"] == 1 and entry["binding_limit"] == "executor_route_limit"
    # Control's own count of the worker's leased attempts wins when it is larger.
    for n in range(3):
        _grant(world, f"g{n}", "active")
        _ghost(world, f"h{n}", grant=f"g{n}")
    entry = _ledger(world)
    assert entry["limits"]["executor"]["control_count"] == 3
    assert entry["free_slots"] == 0
    # The guardian's open frames bind below both.
    _heartbeat(
        world,
        max_concurrent_paid_routes=4,
        in_flight=0,
        guardian_open_frames=2,
        guardian_max_open_frames=3,
        guardian_sampled_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    for n in range(3):
        _sql(world, "UPDATE campaign_stage_attempts SET status='succeeded' WHERE id=?", f"h{n}")
    entry = _ledger(world)
    assert entry["free_slots"] == 1 and entry["binding_limit"] == "guardian_frame_limit"
    assert entry["limits"]["guardian"] == {"max_open_frames": 3, "open_frames": 2}


def test_absent_guardian_figures_never_block(tmp_path):
    world = _world(tmp_path, 4)
    _heartbeat(world, guardian_open_frames=None, guardian_max_open_frames=None)
    entry = _ledger(world)
    assert entry["defer_reason"] is None and entry["free_slots"] == 2


def test_an_unreadable_guardian_count_defers(tmp_path):
    world = _world(tmp_path, 4)
    _heartbeat(world, guardian_open_frames=None, guardian_max_open_frames=3)
    entry = _ledger(world)
    assert entry["defer_reason"] == "guardian_open_frames_unreadable"
    assert entry["free_slots"] == 0


def test_a_stale_report_defers_and_a_never_reported_executor_keeps_control_width(tmp_path):
    world = _world(tmp_path, 3)
    entry = _ledger(world)
    assert entry["legacy"] is True and entry["limits"]["executor"] is None
    assert entry["free_slots"] == 3 and entry["defer_reason"] is None
    _heartbeat(world, in_flight=0)
    assert _ledger(world)["free_slots"] == 2  # executor max 2 binds
    old = (datetime.now(UTC) - timedelta(seconds=CAPACITY_STALE_SECONDS + 60)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    _sql(world, "UPDATE events SET created_at=? WHERE event_type='worker.heartbeat'", old)
    entry = _ledger(world)
    assert entry["defer_reason"] == "executor_capacity_stale"
    assert entry["free_slots"] == 0 and entry["limits"]["executor"]["fresh"] is False
    assert entry["legacy"] is False


def _until_ready(world: SaladWorld) -> None:
    world.start()
    world.tick_until(
        lambda: (
            world.row("SELECT source_id FROM campaign_salad_stages WHERE source_id IS NOT NULL")
            is not None
        )
    )
    world.assess_source("g1")


def test_the_grant_gate_waits_naming_the_executor_limit(tmp_path):
    world = _world(tmp_path, 4)
    _until_ready(world)
    _heartbeat(world, max_concurrent_paid_routes=2, in_flight=2)
    world.tick(10)
    attempt = world.attempt("g1")
    assert attempt is not None and attempt["grant_id"] is None, world.dump()
    waits = world.events("campaign.stage_waiting_slot")
    assert [w["limit"] for w in waits] == ["executor_route_limit"]
    assert waits[0]["stage_key"] == "g1" and waits[0]["since"] and waits[0]["exit"]
    # The executor reports room: the wait ends and the grant is issued.
    _heartbeat(world, max_concurrent_paid_routes=2, in_flight=1)
    world.tick_until(lambda: world.attempt("g1")["grant_id"] is not None)


def test_the_grant_gate_defers_on_a_stale_report(tmp_path):
    world = _world(tmp_path, 4)
    _until_ready(world)
    _heartbeat(world, in_flight=0)
    old = (datetime.now(UTC) - timedelta(seconds=CAPACITY_STALE_SECONDS + 60)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    _sql(world, "UPDATE events SET created_at=? WHERE event_type='worker.heartbeat'", old)
    world.tick(10)
    assert world.attempt("g1")["grant_id"] is None
    assert [w["limit"] for w in world.events("campaign.stage_waiting_slot")] == [
        "executor_capacity_stale"
    ]


def test_the_read_route_returns_the_ledger(tmp_path):
    from fastapi.testclient import TestClient

    from tessera_control.api import create_app

    world = _world(tmp_path, 4)
    _heartbeat(world, in_flight=1)
    _ghost(world, "busy", grant="gb")
    world.start()
    _sql(
        world, "UPDATE campaign_stage_attempts SET campaign_id=? WHERE id='busy'", world.campaign_id
    )
    state = world.env.state
    # create_app re-registers providers from its own (empty) config in some paths; keep ours.
    client = TestClient(create_app(state))
    header = (state / "owner.header").read_text().strip().split(": ", 1)[1]
    project = world.env.project["id"]
    response = client.get(f"/projects/{project}/salad-slots", headers={"Authorization": header})
    assert response.status_code == 200, response.text
    body = response.json()
    entry = body["providers"][0]
    assert body["project_id"] == project
    assert [h["attempt_id"] for h in entry["held"]] == ["busy"]
    assert entry["limits"]["control_width"] == 4
    assert entry["limits"]["executor"]["max"] == 2
    assert entry["free_slots"] == 1 and entry["binding_limit"] == "executor_route_limit"
    assert client.get(f"/projects/{project}/salad-slots").status_code == 401
    assert project_ledgers(world.env.store, world.human, project)["providers"][0]["held"]


def test_the_stuck_scan_reports_a_slot_mismatch(tmp_path):
    from tessera_control import campaign_stuck

    world = _world(tmp_path, 4)
    _until_ready(world)
    world.tick_until(lambda: world.attempt("g1")["grant_id"] is not None)
    # The executor has two routes in flight; control has no executing attempt.
    _heartbeat(world, max_concurrent_paid_routes=4, in_flight=2)
    project = world.env.project["id"]
    connection = sqlite3.connect(world.env.state / "tessera.sqlite3")
    connection.row_factory = sqlite3.Row
    try:
        found = campaign_stuck.detect(
            connection,
            world.env.owner["org_id"],
            project,
            {"unchanged_seconds": 10**6, "lease_grace_seconds": 10**5},
            datetime.now(UTC),
        )
    finally:
        connection.close()
    mismatch = [f for f in found if f["code"] == "salad_slot_mismatch"]
    assert len(mismatch) == 1, found
    assert mismatch[0]["suggested_action"] == "reconcile_the_slot_ledger_with_executor_and_guardian"
    assert mismatch[0]["evidence"]["executor_in_flight"] == 2
    assert mismatch[0]["evidence"]["control_executing"] == 0
