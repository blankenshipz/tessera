"""The stuck scan's write fingerprint covers the provider-wide Salad slot ledger (ADR 0241).

``salad_slot_mismatch`` counts holders across every project, so a route slot taken or freed in
another project between the read snapshot and the write lock must send the scan back to detect."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: F401
from test_campaign_stuck_short_lock import _after_snapshot, _spy_detect
from test_salad_slot_ledger import _ghost, _grant, _heartbeat, _sql, _until_ready, _world

from tessera_control import campaign_stuck as stuck


@pytest.fixture
def world(tmp_path) -> SaladWorld:
    world = _world(tmp_path, 4)
    _until_ready(world)
    world.tick_until(lambda: world.attempt("g1")["grant_id"] is not None)
    # The guardian reports two open frames; control's ledger holds one slot: a mismatch.
    _heartbeat(
        world,
        max_concurrent_paid_routes=4,
        in_flight=0,
        guardian_open_frames=2,
        guardian_max_open_frames=4,
    )
    return world


def _db(world):
    return world.env.state / "tessera.sqlite3"


def _inputs(world):
    connection = sqlite3.connect(_db(world))
    connection.row_factory = sqlite3.Row
    try:
        return stuck._slot_ledger_inputs(connection)
    finally:
        connection.close()


def _scan(world) -> int:
    return stuck.scan_all(_db(world), clock=lambda: datetime.now(UTC))


def _scan_failures(world) -> list[str]:
    connection = sqlite3.connect(_db(world))
    try:
        return [
            r[0]
            for r in connection.execute(
                "SELECT payload_json FROM events WHERE event_type='campaign.stuck_scan_failed'"
            )
        ]
    finally:
        connection.close()


def _codes(plan) -> list[str]:
    return [f["code"] for f in plan]


def _other_project_takes_a_slot(world, phase="route_started") -> None:
    """An attempt in another campaign takes a route slot on the same worker. The default phase
    holds a slot without being ``executing``, so only the held-slot inputs can see it."""
    _grant(world, "g_other")
    _ghost(world, "other_attempt", grant="g_other", phase=phase)


def test_baseline_the_snapshot_alone_plans_a_mismatch(world, monkeypatch):
    calls = _spy_detect(monkeypatch)
    _scan(world)
    assert len(calls) == 1
    assert "salad_slot_mismatch" in _codes(calls[0])


def test_a_slot_taken_in_another_project_in_the_window_is_redetected(world, monkeypatch):
    calls = _spy_detect(monkeypatch)
    _after_snapshot(monkeypatch, lambda: _other_project_takes_a_slot(world))
    # a stale mismatch written now would fail (its code is not storable), so a clean scan with
    # nothing written proves the plan was recomputed
    assert _scan(world) == 1
    assert "salad_slot_mismatch" in _codes(calls[0])  # the stale plan had it
    assert len(calls) == 2  # re-detected under the lock
    assert "salad_slot_mismatch" not in _codes(
        calls[1]
    )  # held is 2: the two open frames are not over
    assert _scan_failures(world) == []


def test_a_slot_freed_in_another_project_in_the_window_is_redetected(world, monkeypatch):
    _other_project_takes_a_slot(world)
    # With the other attempt holding a slot there is no mismatch; freeing it creates one. An open
    # finding keeps the write lock in play (an empty plan with nothing open never takes it).
    _sql(
        world,
        "INSERT INTO campaign_stuck_findings (id, org_id, project_id, campaign_id, code, subject, "
        "suggested_action, status, occurrences, first_seen_at, last_seen_at, evidence_json, "
        "receipt_sha256) SELECT 'f_old', org_id, project_id, id, 'no_progress', 'x', 'y', 'open', "
        "1, 't', 't', '{}', 'r' FROM campaigns",
    )
    calls = _spy_detect(monkeypatch)
    _after_snapshot(
        monkeypatch,
        lambda: _sql(
            world,
            "UPDATE campaign_salad_attempts SET phase='settled' WHERE attempt_id='other_attempt'",
        ),
    )
    _scan(world)
    assert "salad_slot_mismatch" not in _codes(calls[0])
    assert len(calls) == 2
    assert "salad_slot_mismatch" in _codes(calls[1])  # re-detected from the fresh counts


def test_nothing_changed_detects_once(world, monkeypatch):
    calls = _spy_detect(monkeypatch)
    _after_snapshot(monkeypatch, lambda: None)
    _scan(world)
    assert len(calls) == 1


def test_the_inputs_move_with_a_slot_change_and_not_without(world):
    before = _inputs(world)
    assert _inputs(world) == before
    _other_project_takes_a_slot(world)
    taken = _inputs(world)
    assert taken != before and _inputs(world) == taken
    _sql(
        world, "UPDATE campaign_salad_attempts SET phase='settled' WHERE attempt_id='other_attempt'"
    )
    assert _inputs(world) == before


def test_no_salad_provider_gives_a_stable_sentinel(world, monkeypatch):
    from tessera_control import campaign_providers

    def missing(_name):
        raise KeyError("salad")

    monkeypatch.setattr(campaign_providers, "get_provider", missing)
    first = _inputs(world)
    assert first == _inputs(world)
    assert first == "no-salad-provider"


def test_a_held_read_failure_never_repeats(world, monkeypatch):
    from tessera_control import campaign_salad_slots

    def boom(*_args, **_kwargs):
        raise RuntimeError("unreadable")

    monkeypatch.setattr(campaign_salad_slots, "held_unverified", boom)
    first, second = _inputs(world), _inputs(world)
    assert first != second
