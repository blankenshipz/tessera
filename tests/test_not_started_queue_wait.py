"""ADR 0241 addendum: a release before the route caused only by an executor queue wait.

Fakes only (real stores and runner on synthetic state through ``SaladWorld``). No network, no
live Salad.
"""

from __future__ import annotations

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: F401
from test_lease_at_executor_admission import CAPACITY, _defer, _heartbeat
from test_salad_runtime_window_capacity import _age_lease

from tessera_control.campaign_autoreconcile import NOT_STARTED, not_started_count
from tessera_control.campaign_salad_lease_lapse import (
    QUEUE_WAIT_DEFERRALS,
    QUEUE_WAIT_HOLD_EVENT,
    QUEUE_WAIT_TOKEN,
    is_queue_wait,
    queue_wait_releases,
)

FULL = dict(CAPACITY, in_flight=2, leased_pending=0)
FREE = dict(CAPACITY, in_flight=1, leased_pending=0)


def _attempt(world, number):
    return world.row(
        "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? AND stage_key='g1' "
        "AND attempt=?",
        world.campaign_id,
        number,
    )


def _release_first(world, deferral, capacity=None):
    """Take attempt 1 to ``route_proposed``, record ``deferral`` (if any), shorten its lease
    window and tick until control releases it before the route."""
    world.to_awaiting_review()
    world.resolve_decisions()
    world.tick_until_phase("route_proposed", limit=120)
    if deferral is not None:
        assert _defer(world, deferral)[0] == 200
    if capacity is not None:
        assert _heartbeat(world, {"salad_route_capacity": capacity}, "hb-full")[0] == 200
    _age_lease(world, remaining_vs_window=-100)
    world.tick_until(
        lambda: _attempt(world, 1)["status"] in {"failed_transient", "failed_permanent"},
        limit=120,
    )
    return _attempt(world, 1)


def _world(tmp_path):
    from salad_campaign_fixture import salad_stage

    return SaladWorld(
        tmp_path, stages=lambda env: [salad_stage(env, attempts=3)], max_task_cents=1000
    )


def test_the_capacity_tokens_are_exactly_the_executor_queue_waits():
    assert QUEUE_WAIT_DEFERRALS == {
        "draining_after_no_receipt",
        "executor_route_limit",
        "guardian_frame_limit",
        "guardian_limit_unknown",
        "provider_unreadable",  # ADR 0298
    }


@pytest.mark.parametrize("deferral", ["draining_after_no_receipt", "guardian_frame_limit"])
def test_a_queue_wait_release_is_marked_and_stays_not_started(tmp_path, deferral):
    world = _world(tmp_path)
    first = _release_first(world, deferral)
    assert first["failure_class"] == NOT_STARTED
    assert first["status"] == "failed_transient"
    assert first["failure_detail"].startswith(QUEUE_WAIT_TOKEN)
    assert "lease_window_short_before_route" in first["failure_detail"]
    assert f"executor deferral: {deferral}" in first["failure_detail"]
    assert is_queue_wait(first)


@pytest.mark.parametrize("deferral", ["lease_unreadable", "guardian_capacity_unreadable", None])
def test_other_deferrals_are_not_queue_waits(tmp_path, deferral):
    world = _world(tmp_path)
    first = _release_first(world, deferral)
    assert first["failure_class"] == NOT_STARTED
    assert QUEUE_WAIT_TOKEN not in first["failure_detail"]
    assert not is_queue_wait(first)


def test_a_full_executor_holds_the_next_attempt_number_until_it_has_room(tmp_path):
    world = _world(tmp_path)
    first = _release_first(world, "draining_after_no_receipt", FULL)
    assert is_queue_wait(first)
    for _ in range(5):
        world.tick()
    # No attempt number was spent on another wait while the executor reports itself full.
    assert _attempt(world, 2) is None
    stage = world.row(
        "SELECT status, attempts_used FROM campaign_stages WHERE campaign_id=? AND stage_key='g1'",
        world.campaign_id,
    )
    assert stage["attempts_used"] == 1 and stage["status"] not in {"failed", "skipped"}
    assert len(world.events(QUEUE_WAIT_HOLD_EVENT)) == 1
    # Room again: the next attempt is placed promptly with a fresh grant.
    assert _heartbeat(world, {"salad_route_capacity": FREE}, "hb-free")[0] == 200
    world.tick_until(lambda: _attempt(world, 2) is not None, limit=60)
    second = _attempt(world, 2)
    assert second["grant_id"] is None or second["grant_id"] != first["grant_id"]


def test_a_non_queue_wait_release_is_not_held_by_a_full_executor(tmp_path):
    world = _world(tmp_path)
    first = _release_first(world, "lease_unreadable", FULL)
    assert not is_queue_wait(first)
    world.tick_until(lambda: _attempt(world, 2) is not None, limit=60)
    assert world.events(QUEUE_WAIT_HOLD_EVENT) == []


def test_a_stale_or_missing_capacity_report_never_holds(tmp_path):
    world = _world(tmp_path)
    first = _release_first(world, "executor_route_limit")
    assert is_queue_wait(first)
    world.tick_until(lambda: _attempt(world, 2) is not None, limit=60)
    assert world.events(QUEUE_WAIT_HOLD_EVENT) == []


def test_counting_reads_only_the_token_on_not_started_rows():
    rows = [
        {"failure_class": NOT_STARTED, "failure_detail": f"{QUEUE_WAIT_TOKEN} x"},
        {"failure_class": NOT_STARTED, "failure_detail": "x; executor deferral: lease_unreadable"},
        {"failure_class": NOT_STARTED, "failure_detail": None},
        {"failure_class": "infra_salad_executor_lost", "failure_detail": QUEUE_WAIT_TOKEN},
    ]
    assert queue_wait_releases(rows) == 1
    # Every not-started release still uses an attempt number exactly as before.
    assert not_started_count(rows) == 3


GUARDIAN_FULL = dict(FREE, guardian_open_frames=2, guardian_max_open_frames=2)


def test_a_wait_that_outlasted_its_lease_is_still_a_queue_wait(tmp_path):
    """The executor checks the lease first, so the short window is the last thing it reports."""
    world = _world(tmp_path)
    world.to_awaiting_review()
    _defer(world, "guardian_frame_limit")
    first = _release_resumed(world, "lease_window_short")
    assert first["failure_class"] == NOT_STARTED and is_queue_wait(first)
    assert "executor deferral: guardian_frame_limit" in first["failure_detail"]


def _release_resumed(world, deferral):
    world.resolve_decisions()
    world.tick_until_phase("route_proposed", limit=120)
    _defer(world, deferral)
    _age_lease(world, remaining_vs_window=-100)
    world.tick_until(lambda: _attempt(world, 1)["status"] == "failed_transient", limit=120)
    return _attempt(world, 1)


def test_a_full_guardian_holds_the_next_attempt_even_with_a_free_executor_slot(tmp_path):
    from datetime import UTC, datetime

    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    world = _world(tmp_path)
    first = _release_first(
        world, "guardian_frame_limit", dict(GUARDIAN_FULL, guardian_sampled_at=now)
    )
    assert is_queue_wait(first)
    world.tick(5)
    assert _attempt(world, 2) is None
    (held,) = world.events(QUEUE_WAIT_HOLD_EVENT)
    assert (held["guardian_open_frames"], held["guardian_max_open_frames"]) == (2, 2)


def test_an_old_guardian_sample_holds_nothing(tmp_path):
    world = _world(tmp_path)
    old = dict(GUARDIAN_FULL, guardian_sampled_at="2026-01-01T00:00:00Z")
    _release_first(world, "guardian_frame_limit", old)
    world.tick_until(lambda: _attempt(world, 2) is not None, limit=60)
    assert world.events(QUEUE_WAIT_HOLD_EVENT) == []


def test_a_lapse_during_a_provider_outage_backs_off_the_next_placement():
    from datetime import UTC, datetime, timedelta

    from tessera_control import campaign_salad_provider_wait as provider_wait

    ended = datetime(2026, 1, 1, tzinfo=UTC)
    lapsed = {
        "failure_class": NOT_STARTED,
        "failure_detail": f"x {QUEUE_WAIT_TOKEN}; executor deferral: provider_unreadable",
        "updated_at": ended.isoformat(),
        "completed_at": ended.isoformat(),
        "created_at": ended.isoformat(),
    }
    assert provider_wait.hold_until([lapsed]) == ended + timedelta(seconds=60)
    other = dict(lapsed, failure_detail=lapsed["failure_detail"].replace("provider_un", "lease_un"))
    assert provider_wait.hold_until([other]) is None
    # Only a create that was refused for the outage counts toward its bounded window.
    assert provider_wait.within_window([lapsed], ended + timedelta(days=1))


def test_a_non_zero_reconcile_is_never_written_as_not_started(tmp_path, monkeypatch):
    world = _world(tmp_path)
    world.to_awaiting_review()
    world.resolve_decisions()
    world.tick_until_phase("route_proposed", limit=120)
    driver = world.driver

    def charged(ctx, key, attempt):
        with world.runner.store.runner_connection() as connection:
            world.runner._settle(connection, attempt["id"], 4, "human_reconcile")
        return True

    monkeypatch.setattr(driver, "unwind", charged)
    _age_lease(world, remaining_vs_window=-100)
    world.tick_until(lambda: _attempt(world, 1)["status"] == "failed_transient", limit=30)
    first = _attempt(world, 1)
    assert first["failure_class"] == "t1_salad_unclaimed" and first["settled_cents"] == 4
    assert "settled at 4 cents (human_reconcile)" in first["failure_detail"]


def test_a_lease_credit_by_a_runner_that_lost_its_lease_raises(tmp_path, monkeypatch):
    from datetime import UTC, datetime

    from tessera_control.campaign_runner import _LeaseLost
    from tessera_control.campaign_salad_lease_lapse import stall_credit

    world = _world(tmp_path)
    world.to_awaiting_review()

    def lost(connection):
        raise _LeaseLost()

    monkeypatch.setattr(world.runner, "_hold_lease", lost)
    with pytest.raises(_LeaseLost):
        stall_credit(world.driver, None, world.attempt(), world.salad(), 60, datetime.now(UTC))
