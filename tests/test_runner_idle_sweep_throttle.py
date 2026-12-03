"""An idle runner skips the two reconcile sweeps until something changes.

After a full-cycle pass that found nothing, `_tick` skips `_free_idle_releases` and the
reconciled-unknown sweep until the idle marker moves or IDLE_SWEEP_RECHECK_SECONDS pass on
the runner clock."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

from campaign_runner_harness import World
from test_idle_sweep_cursor import _finished_holder, _own_worker

from tessera_control import campaign_reconciled_unknown, campaign_runner
from tessera_control.campaign_runner import IDLE_SWEEP_RECHECK_SECONDS


class Counts:
    def __init__(self) -> None:
        self.free = 0
        self.unknown = 0


def _spy(world: World, monkeypatch) -> Counts:
    counts = Counts()
    real_free = world.runner._free_idle_releases
    real_sweep = campaign_reconciled_unknown.sweep

    def free() -> None:
        counts.free += 1
        real_free()

    def sweep(*args, **kwargs):
        counts.unknown += 1
        return real_sweep(*args, **kwargs)

    monkeypatch.setattr(world.runner, "_free_idle_releases", free)
    monkeypatch.setattr(campaign_reconciled_unknown, "sweep", sweep)
    return counts


def _clock(world: World) -> list[datetime]:
    moment = [datetime(2030, 1, 1, tzinfo=UTC)]
    world.runner.now = lambda: moment[0]
    return moment


def _idle(tmp_path, monkeypatch) -> tuple[World, Counts, list[datetime]]:
    world = World(tmp_path)
    clock = _clock(world)
    counts = _spy(world, monkeypatch)
    world.runner.tick()
    assert (counts.free, counts.unknown) == (1, 1)
    assert world.runner._quiet_marker is not None
    return world, counts, clock


def test_quiet_pass_skips_both_sweeps_until_something_changes(tmp_path, monkeypatch):
    world, counts, clock = _idle(tmp_path, monkeypatch)
    for _ in range(5):
        clock[0] += timedelta(seconds=1)
        world.runner.tick()
    assert (counts.free, counts.unknown) == (1, 1)


def test_sweeps_run_again_after_the_recheck_interval(tmp_path, monkeypatch):
    world, counts, clock = _idle(tmp_path, monkeypatch)
    clock[0] += timedelta(seconds=IDLE_SWEEP_RECHECK_SECONDS - 1)
    world.runner.tick()
    assert (counts.free, counts.unknown) == (1, 1)
    clock[0] += timedelta(seconds=1)
    world.runner.tick()
    assert (counts.free, counts.unknown) == (2, 2)
    # The re-check was quiet too, so the window restarts.
    world.runner.tick()
    assert (counts.free, counts.unknown) == (2, 2)


def test_new_event_makes_the_next_tick_sweep(tmp_path, monkeypatch):
    world, counts, _ = _idle(tmp_path, monkeypatch)
    world.runner.tick()
    assert counts.free == 1
    _emit_event(world)
    world.runner.tick()
    assert (counts.free, counts.unknown) == (2, 2)
    world.runner.tick()
    assert (counts.free, counts.unknown) == (2, 2)


def _emit_event(world: World) -> None:
    connection = sqlite3.connect(world.env.state / "tessera.sqlite3")
    try:
        columns = [row[1] for row in connection.execute("PRAGMA table_info(events)")]
        row = connection.execute("SELECT * FROM events ORDER BY cursor DESC LIMIT 1").fetchone()
        assert row is not None, "the runner lease or setup should have emitted an event"
        values = dict(zip(columns, row, strict=True))
        del values["cursor"]
        marks = ",".join("?" for _ in values)
        connection.execute(
            f"INSERT INTO events ({','.join(values)}) VALUES ({marks})", tuple(values.values())
        )
        connection.commit()
    finally:
        connection.close()


def test_attempt_status_change_makes_the_next_tick_sweep(tmp_path, monkeypatch):
    world = World(tmp_path)
    cid, _ = _finished_holder(world)
    world.env.execute("UPDATE campaigns SET status='failed' WHERE id=?", cid)
    world.restart_runner()
    clock = _clock(world)
    counts = _spy(world, monkeypatch)
    for _ in range(3):
        world.runner.tick()
        if world.runner._quiet_marker is not None:
            break
    assert world.runner._quiet_marker is not None
    before = counts.free
    world.runner.tick()
    assert counts.free == before
    world.env.execute(
        "UPDATE campaign_stage_attempts SET status='unknown', updated_at='2031-01-01T00:00:00Z' "
        "WHERE campaign_id=?",
        cid,
    )
    clock[0] += timedelta(seconds=1)
    world.runner.tick()
    assert counts.free == before + 1


def test_pass_that_freed_a_release_is_not_quiet(tmp_path, monkeypatch):
    world = World(tmp_path)
    cid, release_id = _finished_holder(world)
    _own_worker(world, release_id, 0)
    world.restart_runner()
    _clock(world)
    counts = _spy(world, monkeypatch)
    world.runner.tick()
    status = world.row("SELECT status FROM snapshot_releases WHERE id=?", release_id)["status"]
    assert status == "revoked"
    assert world.runner._quiet_marker is None
    world.runner.tick()
    assert counts.free == 2


def test_unreadable_marker_sweeps_every_tick(tmp_path, monkeypatch):
    world = World(tmp_path)
    _clock(world)
    counts = _spy(world, monkeypatch)

    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(campaign_runner, "_connect", broken, raising=False)
    monkeypatch.setattr("tessera_control.store._connect", broken)
    assert world.runner._idle_marker() is None
    for count in range(1, 4):
        world.runner.tick()
        assert (counts.free, counts.unknown) == (count, count)
    assert world.runner._quiet_marker is None


def test_pass_that_did_not_start_a_cycle_is_not_quiet(tmp_path, monkeypatch):
    world = World(tmp_path)
    _clock(world)
    counts = _spy(world, monkeypatch)
    world.runner._idle_cursor = "camp_midway"

    def free() -> None:
        counts.free += 1
        world.runner._idle_cursor = None  # the pass wrapped the cycle, but did not start it

    monkeypatch.setattr(world.runner, "_free_idle_releases", free)
    world.runner.tick()
    assert counts.free == 1
    assert world.runner._quiet_marker is None
    world.runner.tick()  # a whole cycle that finds nothing is quiet
    assert counts.free == 2
    assert world.runner._quiet_marker is not None
