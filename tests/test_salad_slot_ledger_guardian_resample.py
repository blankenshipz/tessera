"""ADR 0241 liveness: a full guardian report cannot wedge grants once re-sampled or dropped."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: F401
from test_salad_slot_ledger import _heartbeat, _ledger, _sql, _until_ready, _world


def _stamp(seconds_ago: int = 0) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _full(world: SaladWorld) -> None:
    _heartbeat(
        world,
        guardian_open_frames=2,
        guardian_max_open_frames=2,
        guardian_sampled_at=_stamp(),
    )


@pytest.mark.parametrize("next_report", ["dropped", "resampled"])
def test_a_full_guardian_wait_ends_when_the_executor_drops_or_resamples(tmp_path, next_report):
    world = _world(tmp_path, 4)
    _until_ready(world)
    _full(world)
    world.tick(10)
    assert world.attempt("g1")["grant_id"] is None
    assert [w["limit"] for w in world.events("campaign.stage_waiting_slot")] == [
        "guardian_frame_limit"
    ]
    # The waiting attempt is requeued; the executor keeps heartbeating.
    world.tick(3)
    if next_report == "dropped":
        _heartbeat(world, guardian_open_frames=None, guardian_max_open_frames=None)
    else:
        _heartbeat(
            world,
            guardian_open_frames=0,
            guardian_max_open_frames=2,
            guardian_sampled_at=_stamp(),
        )
    world.tick_until(lambda: world.attempt("g1")["grant_id"] is not None)


def test_figures_sampled_ten_minutes_ago_defer_as_stale(tmp_path):
    world = _world(tmp_path, 4)
    _heartbeat(
        world,
        guardian_open_frames=0,
        guardian_max_open_frames=2,
        guardian_sampled_at=_stamp(600),
    )
    entry = _ledger(world)
    assert entry["defer_reason"] == "guardian_capacity_stale" and entry["free_slots"] == 0
    assert "re-samples the guardian" in entry["limits"]["guardian"]["exit"]
    _until_ready(world)
    world.tick(10)
    assert world.attempt("g1")["grant_id"] is None
    assert [w["limit"] for w in world.events("campaign.stage_waiting_slot")] == [
        "guardian_capacity_stale"
    ]
    _sql(world, "DELETE FROM events WHERE event_type='worker.heartbeat'")
    _heartbeat(world, guardian_open_frames=None, guardian_max_open_frames=None)
    assert _ledger(world)["defer_reason"] is None
