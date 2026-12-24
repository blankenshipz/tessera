"""P2-E: every rebuild of a stale cancel or revoke is counted, and only a refusal fails the step.

A transient failure between two Conflicts does not reset the count, and a rebuild made because the
pending request no longer matches adds to it. STALE_REBUILD_LIMIT is enforced on a Conflict alone:
a reduce-only step that nothing refused stays pending, however often it was rebuilt.
Real stores and runner on synthetic state."""

from __future__ import annotations

import sqlite3

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: F401
from test_salad_control_durability import _bump_route, _intents

from tessera_control import campaign_bookkeeping_hold as bookkeeping
from tessera_control import campaign_steps as steps
from tessera_control import runner_faults as faults
from tessera_control.remote_execution import RemoteExecutionStore
from tessera_control.store import Conflict

LIMIT = bookkeeping.STALE_REBUILD_LIMIT


def _cancelling(tmp_path, monkeypatch, refuse):
    """A cancelling campaign whose every ``cancel_route`` call runs ``refuse(world, number)``."""
    world = SaladWorld(tmp_path)
    world.to_route_started()
    real, calls = RemoteExecutionStore.command, []

    def command(self, actor, ident, key, payload):
        if payload["command"] == "cancel":
            calls.append(payload["expected_revision"])
            refuse(world, len(calls))
        return real(self, actor, ident, key, payload)

    monkeypatch.setattr(RemoteExecutionStore, "command", command)
    world.cancel()
    return world, calls


# -- the marker ------------------------------------------------------------------------------------


def test_the_marker_holds_both_counts_and_reads_the_old_forms():
    both = steps._with_stale(faults.replay_marker(3, "TimeoutError"), 2)
    assert both == "transient:3:TimeoutError|stale:2"
    assert faults.replay_count(both) == 3 and steps._stale_rebuilds(both) == 2
    assert steps._with_stale(both, 5) == "transient:3:TimeoutError|stale:5"
    # One count alone is written and read exactly as before.
    assert steps._with_stale("transient:3:TimeoutError", 0) == "transient:3:TimeoutError"
    assert steps._with_stale(None, 4) == "stale:4" and steps._with_stale(None, 0) is None
    assert steps._stale_rebuilds("stale:4") == 4
    unmarked = (None, "", "transient:3:TimeoutError", "held:3:Conflict", "transient:3:X|stale:y")
    for marker in unmarked:
        assert steps._stale_rebuilds(marker) == 0


# -- (a) Conflicts with transients between them ----------------------------------------------------


def test_a_transient_between_conflicts_does_not_reset_the_count(tmp_path, monkeypatch):
    def refuse(world, number):
        if number % 2:
            raise TimeoutError("slow")
        raise Conflict("Review the current exact remote proposal.")

    world, calls = _cancelling(tmp_path, monkeypatch, refuse)
    world.tick_until(lambda: len(calls) == 5)
    found = _intents(world, "cancel_route")
    assert [i["error_class"] for i in found] == [
        "stale:1",
        "stale:2",
        "transient:1:TimeoutError|stale:2",
    ]
    assert [i["status"] for i in found] == ["abandoned", "abandoned", "pending"]
    world.tick(2 * LIMIT + 10)
    assert len(calls) == 2 * (LIMIT + 1)  # the Conflict after LIMIT rebuilds fails the step
    assert [e["step"] for e in world.events("campaign.step_failed")] == ["cancel_route"]
    assert _intents(world, "cancel_route")[-1]["status"] == "failed"


# -- (b) rebuilds of a request that no longer matches ----------------------------------------------


@pytest.mark.parametrize(
    "error", [sqlite3.OperationalError("database is locked"), TimeoutError("slow")]
)
def test_mismatch_rebuilds_are_counted_but_only_a_conflict_past_the_limit_fails(
    tmp_path, monkeypatch, error
):
    conflict = []

    def refuse(world, number):
        if conflict:
            raise Conflict("Review the current exact remote proposal.")
        _bump_route(world)  # another writer moves the route before the next pass
        raise error

    world, calls = _cancelling(tmp_path, monkeypatch, refuse)
    world.tick_until(lambda: len(calls) == 3)
    found = _intents(world, "cancel_route")
    assert [i["status"] for i in found] == ["abandoned", "abandoned", "pending"]
    assert [steps._stale_rebuilds(i["error_class"]) for i in found] == [0, 1, 2]
    world.tick_until(lambda: len(calls) == LIMIT + 5, limit=LIMIT + 20)
    # Nothing refused the step: it is still pending past the limit, with every rebuild counted.
    last = _intents(world, "cancel_route")[-1]
    assert last["status"] == "pending"
    assert steps._stale_rebuilds(last["error_class"]) == LIMIT + 4
    assert world.events("campaign.step_failed") == []

    conflict.append(True)
    world.tick(3)
    assert len(calls) == LIMIT + 6  # the first refusal finds the shared count past its limit
    last = _intents(world, "cancel_route")[-1]
    assert (last["status"], last["error_class"]) == ("failed", "Conflict")
    assert [e["step"] for e in world.events("campaign.step_failed")] == ["cancel_route"]


def test_a_cancel_rebuilt_past_the_limit_without_a_refusal_still_lands(tmp_path, monkeypatch):
    def refuse(world, number):
        if number <= LIMIT + 5:
            _bump_route(world)
            raise sqlite3.OperationalError("database is locked")

    world, calls = _cancelling(tmp_path, monkeypatch, refuse)
    world.tick_until(lambda: world.route_state()["desired"] == "stop", limit=LIMIT + 20)
    assert len(calls) == LIMIT + 6
    last = _intents(world, "cancel_route")[-1]
    assert last["status"] == "done"
    assert world.events("campaign.step_failed") == []


def test_both_kinds_of_rebuild_share_one_count_and_a_success_still_lands(tmp_path, monkeypatch):
    def refuse(world, number):
        if number > 4:
            return
        _bump_route(world)
        if number % 2:
            raise sqlite3.OperationalError("database is locked")
        raise Conflict("Review the current exact remote proposal.")

    world, calls = _cancelling(tmp_path, monkeypatch, refuse)
    world.tick_until(lambda: world.route_state()["desired"] == "stop")
    assert len(calls) == 5
    found = _intents(world, "cancel_route")
    # Call 1 is locked, 2 follows a mismatch and is refused, 3 is locked, 4 as 2, 5 lands.
    assert steps._stale_rebuilds(found[-1]["error_class"]) == 4
    assert found[-1]["status"] == "done"
    assert world.events("campaign.step_failed") == []
