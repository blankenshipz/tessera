"""The idle-sweep quiet wait never hides a later page, a busy store or an unreadable ledger.

A pass is quiet only if it started a whole cycle of both sweeps, swept without a busy store, took
no action and left both cursors at the start of their rotation."""

from __future__ import annotations

import sqlite3
from datetime import timedelta

from campaign_runner_harness import World
from test_runner_idle_sweep_throttle import _clock, _spy

from tessera_control import (
    campaign_reconciled_unknown,
    campaign_salad_slots,
    campaign_stuck,
)

PAGE = 2


def _candidates(world: World, monkeypatch, ids: list[str]):
    """Serve fake reconciled-unknown candidates (ordered, paged by the real SQL parameters),
    record each id the sweep visits, and shrink the page to PAGE."""
    visited: list[str] = []
    cursors: list[str] = []
    real_rows = world.runner._rows
    real_sweep = campaign_reconciled_unknown.sweep

    def rows(sql, params=()):
        if sql == campaign_reconciled_unknown._CANDIDATES:
            after, limit = params
            return [{"id": i} for i in sorted(ids) if i > after][:limit]
        return real_rows(sql, params)

    def sweep(runner, state, limit=PAGE):
        result = real_sweep(runner, state, limit=PAGE)
        cursors.append(state.cursor)
        return result

    def one_attempt(runner, state, row, now, actions):
        visited.append(row["id"])  # inert: backing off or inside the owner grace

    monkeypatch.setattr(world.runner, "_rows", rows)
    monkeypatch.setattr(campaign_reconciled_unknown, "sweep", sweep)
    monkeypatch.setattr(campaign_reconciled_unknown, "_one_attempt", one_attempt)
    return visited, cursors


def test_paged_candidates_are_all_visited_and_no_pre_wrap_pass_is_quiet(tmp_path, monkeypatch):
    world = World(tmp_path)
    clock = _clock(world)
    ids = ["a1", "a2", "a3", "a4", "a5"]
    visited, cursors = _candidates(world, monkeypatch, ids)
    world.runner._quiet_marker = None
    for _ in range(3):  # pages [a1 a2] [a3 a4] [a5], wrapping to ""
        clock[0] += timedelta(seconds=1)
        world.runner.tick()
        assert world.runner._quiet_marker is None
    assert visited == ids
    assert cursors == ["a2", "a4", ""]
    # The pass that wrapped did not start at "": still not quiet, and the rotation restarts.
    # With this many candidates a pass starting at "" ends mid-rotation, so it never goes quiet.
    for _ in range(3):
        clock[0] += timedelta(seconds=1)
        world.runner.tick()
        assert world.runner._quiet_marker is None
    assert visited[5:] == ids

    # Candidates settle down to one page: the next pass that starts at "" and ends at "" is quiet.
    del ids[1:]
    for _ in range(3):
        clock[0] += timedelta(seconds=1)
        world.runner.tick()
        if world.runner._quiet_marker is not None:
            break
    assert world.runner._quiet_marker is not None
    assert world.runner._reconciled_unknown.cursor == ""
    assert world.runner._idle_cursor is None
    counts = _spy(world, monkeypatch)
    for _ in range(5):
        clock[0] += timedelta(seconds=1)
        world.runner.tick()
    assert (counts.free, counts.unknown) == (0, 0)


def test_first_page_alone_never_marks_the_pass_quiet(tmp_path, monkeypatch):
    world = World(tmp_path)
    _clock(world)
    visited, cursors = _candidates(world, monkeypatch, ["b1", "b2", "b3"])
    world.runner.tick()
    assert visited == ["b1", "b2"]
    assert cursors == ["b2"]
    assert world.runner._quiet_marker is None


def _busy(*_args, **_kwargs):
    raise sqlite3.OperationalError("database is locked")


def test_busy_idle_release_read_is_not_quiet_and_the_next_tick_sweeps(tmp_path, monkeypatch):
    world = World(tmp_path)
    _clock(world)
    counts = _spy(world, monkeypatch)
    real = world.runner.store.runner_connection
    runner = world.runner

    def free() -> None:
        counts.free += 1
        monkeypatch.setattr(runner.store, "runner_connection", _busy)
        try:
            type(runner)._free_idle_releases(runner)
        finally:
            monkeypatch.setattr(runner.store, "runner_connection", real)
        assert runner._sweep_busy

    monkeypatch.setattr(runner, "_free_idle_releases", free)
    runner.tick()
    assert runner._quiet_marker is None
    runner.tick()
    assert counts.free == 2


def test_busy_reconciled_unknown_read_is_not_quiet_and_the_next_tick_sweeps(tmp_path, monkeypatch):
    world = World(tmp_path)
    _clock(world)
    counts = _spy(world, monkeypatch)
    real_rows = world.runner._rows

    def rows(sql, params=()):
        if sql == campaign_reconciled_unknown._CANDIDATES:
            raise sqlite3.OperationalError("database is locked")
        return real_rows(sql, params)

    monkeypatch.setattr(world.runner, "_rows", rows)
    world.runner.tick()
    assert world.runner._sweep_busy
    assert world.runner._quiet_marker is None
    world.runner.tick()
    assert counts.unknown == 2
    monkeypatch.setattr(world.runner, "_rows", real_rows)
    world.runner.tick()
    assert world.runner._quiet_marker is not None


def test_slot_ledger_inputs_are_stable_only_without_a_salad_provider(tmp_path, monkeypatch):
    connection = sqlite3.connect(tmp_path / "x.sqlite3")
    connection.row_factory = sqlite3.Row

    def no_provider(_name):
        raise KeyError("salad")

    monkeypatch.setattr("tessera_control.campaign_providers.get_provider", no_provider)
    assert campaign_stuck._slot_ledger_inputs(connection) == "no-salad-provider"
    assert campaign_stuck._slot_ledger_inputs(connection) == "no-salad-provider"

    monkeypatch.undo()

    def provider(_name):
        return object()

    def held_missing(*_args, **_kwargs):
        raise KeyError("missing")

    monkeypatch.setattr("tessera_control.campaign_providers.get_provider", provider)
    monkeypatch.setattr(campaign_salad_slots, "_held", held_missing)
    first = campaign_stuck._slot_ledger_inputs(connection)
    second = campaign_stuck._slot_ledger_inputs(connection)
    assert first != "no-salad-provider"
    assert first != second
    connection.close()
