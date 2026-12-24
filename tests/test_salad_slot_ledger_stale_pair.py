"""P2-A: a guardian limit without a fresh open-frame count never stops every placement.

The executor reports the two figures only together, and control's ledger reads an older
executor's limit-only report as "no guardian bound". Synthetic rows and fakes only."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_executor_guardian_resample import GuardianControl
from test_lease_at_executor_admission import _executor
from test_salad_executor_concurrent_routes import GatedRunner
from test_salad_slot_ledger import _heartbeat, _ledger, _world

from tessera_control.campaign_salad_executor import GUARDIAN_SAMPLE_MAX_AGE_SECONDS
from tessera_control.campaign_salad_slots import CAPACITY_STALE_SECONDS
from tessera_control.worker_models import SaladRouteCapacity


def _now_stamp(age_seconds: int = 0) -> str:
    return (datetime.now(UTC) - timedelta(seconds=age_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _aged_count_fresh_limit(tmp_path):
    control = GuardianControl(0, capacity=None)
    executor = _executor(tmp_path, control, GatedRunner(), 2)
    executor._guardian_seen, executor._guardian_sampled_at = (2, 2), control.now()
    control.clock = GUARDIAN_SAMPLE_MAX_AGE_SECONDS + 1
    executor._guardian_limit_seen, executor._guardian_limit_at = 2, control.now()
    return executor


def test_the_executor_reports_the_pair_or_nothing(tmp_path):
    executor = _aged_count_fresh_limit(tmp_path)
    report = executor.capacity_report()
    assert report["guardian_open_frames"] is None
    assert report["guardian_max_open_frames"] is None
    assert report["guardian_sampled_at"] is None
    SaladRouteCapacity(**report)  # the wire model takes it

    executor._guardian_seen, executor._guardian_sampled_at = (1, 2), executor.wall_clock()
    report = executor.capacity_report()
    assert (report["guardian_open_frames"], report["guardian_max_open_frames"]) == (1, 2)
    assert report["guardian_sampled_at"] is not None
    SaladRouteCapacity(**report)


def test_the_executors_report_with_an_aged_count_defers_nothing(tmp_path):
    executor_root, world_root = tmp_path / "executor", tmp_path / "world"
    executor_root.mkdir()
    world_root.mkdir()
    report = _aged_count_fresh_limit(executor_root).capacity_report()
    world = _world(world_root, 3)
    _heartbeat(world, **report)
    entry = _ledger(world)
    assert entry["defer_reason"] is None
    assert entry["limits"]["guardian"] is None
    assert entry["free_slots"] == 2 and entry["binding_limit"] == "executor_route_limit"


@pytest.mark.parametrize("age", [0, CAPACITY_STALE_SECONDS + 60])
def test_an_older_executors_limit_only_report_is_no_bound(tmp_path, age):
    world = _world(tmp_path, 3)
    _heartbeat(world, guardian_max_open_frames=1, guardian_sampled_at=_now_stamp(age))
    entry = _ledger(world)
    assert entry["defer_reason"] is None
    assert entry["limits"]["guardian"] is None
    assert entry["free_slots"] == 2


@pytest.mark.parametrize(
    "figures",
    [
        {"guardian_max_open_frames": 3},  # no sample time
        {"guardian_max_open_frames": 3, "guardian_sampled_at": "not a time"},
        {"guardian_max_open_frames": 0, "guardian_sampled_at": "2026-01-01T00:00:00Z"},
        {"guardian_open_frames": 1, "guardian_sampled_at": "2026-01-01T00:00:00Z"},  # no limit
    ],
)
def test_a_malformed_pair_still_defers(tmp_path, figures):
    world = _world(tmp_path, 3)
    _heartbeat(world, **figures)
    entry = _ledger(world)
    assert entry["defer_reason"] == "guardian_open_frames_unreadable"
    assert entry["free_slots"] == 0


def test_a_fresh_full_pair_still_binds(tmp_path):
    world = _world(tmp_path, 3)
    _heartbeat(
        world,
        guardian_open_frames=2,
        guardian_max_open_frames=2,
        guardian_sampled_at=_now_stamp(),
    )
    entry = _ledger(world)
    assert entry["defer_reason"] is None and entry["free_slots"] == 0
