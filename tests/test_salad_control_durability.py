"""Control-side durability of a Salad attempt: a stop is never lost to a stale revision, a
refused attempt never waits out its grant, and a late exit report still settles the run.

Real stores and runner on synthetic state (``SaladWorld``); no network, no provider.
"""

from __future__ import annotations

import sqlite3

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: F401
from test_campaign_salad_settlement import CLEAN
from test_lease_at_executor_admission import _defer

from tessera_control import campaign_bookkeeping_hold as bookkeeping
from tessera_control import campaign_salad as driver_module
from tessera_control import campaign_salad_route_lost as route_lost
from tessera_control.campaign_runner import CampaignRunner
from tessera_control.execution import ExecutionStore
from tessera_control.remote_execution import RemoteExecutionStore
from tessera_control.runtime_packages import RuntimePackageStore
from tessera_control.store import Conflict, canonical_digest


def _intents(world, step):
    return world.env.query(
        "SELECT * FROM campaign_step_intents WHERE campaign_id=? AND step=? ORDER BY ordinal",
        world.campaign_id,
        step,
    )


def _bump_route(world):
    """Another writer (the executor's effects and observes) moves the route's revision."""
    state = world.route_state()
    state["revision"] += 1
    world._append("remote_execution.state", state, state["revision"])


# -- a stale cancel or revoke is rebuilt ----------------------------------------------------------


def test_a_pending_cancel_of_a_route_that_moved_is_rebuilt(tmp_path, monkeypatch):
    world = SaladWorld(tmp_path)
    world.to_route_started()
    real, calls = RemoteExecutionStore.command, []

    def locked_once(self, actor, ident, key, payload):
        if payload["command"] == "cancel":
            calls.append(payload["expected_revision"])
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")
        return real(self, actor, ident, key, payload)

    monkeypatch.setattr(RemoteExecutionStore, "command", locked_once)
    world.cancel()
    world.tick_until(lambda: len(calls) == 1)
    assert [i["status"] for i in _intents(world, "cancel_route")] == ["pending"]
    _bump_route(world)
    world.tick_until(lambda: world.route_state()["desired"] == "stop")
    assert calls[1] == calls[0] + 1
    assert [i["status"] for i in _intents(world, "cancel_route")] == ["abandoned", "done"]
    world.tick_until(lambda: world.status() == "cancelled")
    assert world.events("campaign.step_failed") == []
    assert world.attempt()["settlement_basis"] == "unclaimed_zero"


def test_a_cancel_refused_at_a_moved_revision_is_asked_again(tmp_path, monkeypatch):
    world = SaladWorld(tmp_path)
    world.to_route_started()
    real, moves = RemoteExecutionStore.command, [1, 1, 1]

    def racing(self, actor, ident, key, payload):
        if payload["command"] == "cancel" and moves:
            moves.pop()
            _bump_route(world)
        return real(self, actor, ident, key, payload)

    monkeypatch.setattr(RemoteExecutionStore, "command", racing)
    world.cancel()
    world.tick_until(lambda: world.route_state()["desired"] == "stop")
    found = _intents(world, "cancel_route")
    assert [i["status"] for i in found] == ["abandoned"] * 3 + ["done"]
    assert [bookkeeping.stale_count(i["error_class"]) for i in found[:3]] == [1, 2, 3]
    assert {i["ordinal"] % bookkeeping.REBUILD_STRIDE for i in found} == {found[0]["ordinal"]}
    world.tick_until(lambda: world.status() == "cancelled")
    assert world.events("campaign.step_failed") == []


def test_a_revoke_refused_at_a_moved_revision_is_asked_again(tmp_path, monkeypatch):
    world = SaladWorld(tmp_path)
    world.to_awaiting_review()
    real, refusals = ExecutionStore.revoke_execution_grant, [1, 1]

    def racing(self, *args, **kwargs):
        if refusals:
            refusals.pop()
            raise Conflict("Execution grant is no longer active at the expected revision.")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(ExecutionStore, "revoke_execution_grant", racing)
    world.cancel()
    world.tick_until(lambda: world.status() == "cancelled")
    assert [i["status"] for i in _intents(world, "revoke_grant")] == ["abandoned"] * 2 + ["done"]
    assert world.events("campaign.step_failed") == []


def test_a_cancel_that_is_always_refused_fails_after_its_bound(tmp_path, monkeypatch):
    world = SaladWorld(tmp_path)
    world.to_route_started()
    real, calls = RemoteExecutionStore.command, []

    def refusing(self, actor, ident, key, payload):
        if payload["command"] != "cancel":
            return real(self, actor, ident, key, payload)
        calls.append(1)
        raise Conflict("Review the current exact remote proposal.")

    monkeypatch.setattr(RemoteExecutionStore, "command", refusing)
    world.cancel()
    world.tick(bookkeeping.STALE_REBUILD_LIMIT + 10)
    assert len(calls) == bookkeeping.STALE_REBUILD_LIMIT + 1
    assert [e["step"] for e in world.events("campaign.step_failed")] == ["cancel_route"]


def test_a_stale_forward_step_still_fails():
    assert bookkeeping.REVISION_REBUILD_STEPS == {"cancel_route", "revoke_grant"}
    assert bookkeeping.stale_count(None) == bookkeeping.stale_count("held:3:Conflict") == 0
    assert bookkeeping.stale_count("stale:x") == 0 and bookkeeping.stale_count("stale:4") == 4


# -- an executor refusal after a lease was taken --------------------------------------------------


def _to_awaiting_lease(world):
    world.start()
    world.tick_until(
        lambda: (
            world.row("SELECT source_id FROM campaign_salad_stages WHERE source_id IS NOT NULL")
            is not None
        )
    )
    world.assess_source()
    world.tick_until_phase("awaiting_lease")


def _lease(world):
    _, lease = ExecutionStore(world.env.state).acquire_execution_lease(
        world.worker, world.salad()["grant_id"], world.key("lease"), "lease"
    )
    return lease


def _package(world, lease):
    row = world.salad()
    body = {
        "expected_epoch": lease["epoch"],
        "admitted_attempt_id": row["admitted_attempt_id"],
        "execution_adapter": "kubernetes-job",
    }
    return RuntimePackageStore(world.env.state).execution_package(
        world.worker,
        lease["id"],
        world.key("package"),
        canonical_digest(body),
        lease["epoch"],
        admitted_attempt_id=row["admitted_attempt_id"],
        execution_adapter="kubernetes-job",
    )


def _refuse(world):
    world.env.store.record_salad_refusal(
        world.worker,
        world.salad()["attempt_id"],
        world.key("refuse"),
        {"code": "step_breaker_open", "step": "package"},
    )


def _first(world):
    return world.row(
        "SELECT * FROM campaign_stage_attempts WHERE campaign_id=? ORDER BY attempt",
        world.campaign_id,
    )


def _assert_released(world):
    first = _first(world)
    assert (first["status"], first["failure_class"]) == ("failed_transient", "t1_salad_unclaimed")
    assert first["failure_detail"] == "executor_refused:step_breaker_open"
    assert (first["settled_cents"], first["settlement_basis"]) == (0, "unclaimed_zero")
    grant = world.row("SELECT * FROM execution_grants WHERE id=?", first["grant_id"])
    assert (grant["status"], grant["settlement_cents"]) == ("reconciled", 0)
    assert world.salad(attempt=1)["phase"] == "unclaimed"


def test_a_refusal_after_a_lease_without_a_package_is_released_at_once(tmp_path):
    world = SaladWorld(tmp_path)
    _to_awaiting_lease(world)
    lease = _lease(world)
    _refuse(world)
    world.tick(2)
    _assert_released(world)
    (event,) = world.events(route_lost.EXECUTOR_REFUSED_RELEASE_EVENT)
    assert (event["lease_count"], event["operation_count"]) == (1, 0)
    # The lease the executor still holds can start nothing any more.
    with pytest.raises(Conflict):
        _package(world, lease)


def test_a_refusal_after_an_unrecorded_package_is_unwound_at_once(tmp_path):
    world = SaladWorld(tmp_path)
    _to_awaiting_lease(world)
    _package(world, _lease(world))
    _refuse(world)
    world.tick_until(lambda: _first(world)["settled_cents"] is not None, limit=10)
    _assert_released(world)
    assert world.events(route_lost.EXECUTOR_REFUSED_RELEASE_EVENT) == []


def test_any_effect_evidence_keeps_a_leased_grant(tmp_path):
    from tessera_control.campaign_slot_reclaim import releasable_unpackaged_grant

    world = SaladWorld(tmp_path)
    _to_awaiting_lease(world)

    def releasable():
        with world.env.store.runner_connection() as connection:
            return releasable_unpackaged_grant(connection, world.salad()["attempt_id"])

    assert releasable() is None  # never leased: the other evidence decides
    lease = _lease(world)
    assert releasable()["id"] == world.salad()["grant_id"]
    world._append("execution.package_prepared", {"lease_id": lease["id"]})
    assert releasable() is None


# -- the exit report arrives after the outcome ----------------------------------------------------


def _outcome_without_exit(world, monkeypatch):
    observe = world.observe_exit
    monkeypatch.setattr(world, "observe_exit", lambda: None)
    world.run_to_outcome(guardian_final=CLEAN)
    world.tick_until(lambda: world.attempt()["status"] == "unknown")
    assert world.salad()["waiting_reason"] == driver_module.EXIT_UNOBSERVED
    return observe


def test_a_late_exit_report_resumes_and_settles_the_attempt(tmp_path, monkeypatch):
    world = SaladWorld(tmp_path)
    world.to_route_started()
    observe = _outcome_without_exit(world, monkeypatch)
    world.tick(3)
    assert world.attempt()["status"] == "unknown" and world.status() == "blocked"
    observe()
    world.tick_until(lambda: world.events(driver_module.EXIT_OBSERVED_RESUMED_EVENT) != [])
    (event,) = world.events(driver_module.EXIT_OBSERVED_RESUMED_EVENT)
    assert event["verdict"] == "ok"
    assert world.attempt()["failure_class"] is None
    assert world.attempt()["status"] != "unknown" and world.phase() != "unknown"


def test_the_unknown_phase_and_status_are_one_write(tmp_path, monkeypatch):
    world = SaladWorld(tmp_path)
    world.to_route_started()
    attempt, before = world.attempt(), world.salad()
    real = CampaignRunner._touch

    def failing(self, connection, table, *args, **kwargs):
        if table == failing.table:
            raise RuntimeError("crash between the writes")
        return real(self, connection, table, *args, **kwargs)

    monkeypatch.setattr(CampaignRunner, "_touch", failing)
    for failing.table in ("campaign_stage_attempts", "campaign_salad_attempts"):
        with pytest.raises(RuntimeError):
            world.driver._unknown(attempt, "reason")
        assert world.attempt()["status"] == attempt["status"]
        assert world.salad()["phase"] == before["phase"]


def test_a_charge_after_an_unclaimed_settlement_is_still_absorbed(tmp_path):
    world = SaladWorld(tmp_path)
    world.to_awaiting_review()
    world.cancel()
    world.tick_until(lambda: world.status() == "cancelled")
    assert world.phase() == "unclaimed" and world.attempt()["settled_cents"] == 0
    world.record_charge(9)
    world.tick_until(lambda: world.events("campaign.late_charge") != [])
    world.tick(2)
    assert [e["delta_cents"] for e in world.events("campaign.late_charge")] == [9]


# -- the guardian's stored final ------------------------------------------------------------------


@pytest.mark.parametrize("later", [None, dict(CLEAN, status="armed", reason="armed")])
def test_an_outcome_never_erases_a_stored_terminal_final(tmp_path, monkeypatch, later):
    world = SaladWorld(tmp_path)
    world.to_route_started()
    row = world.salad()
    world.env.store.mark_salad_executing(world.worker, row["attempt_id"], world.key("mark"))
    world.env.store.record_salad_route_lost(
        world.worker,
        row["attempt_id"],
        world.key("lost"),
        {"route_id": row["route_id"], "guardian_final": CLEAN},
    )
    stored = world.salad()["guardian_final_json"]
    assert '"stopped"' in stored
    # Already executing: the outcome double's own mark has nothing left to do.
    monkeypatch.setattr(world.env.store, "mark_salad_executing", lambda *a: None)
    world.run_to_outcome(guardian_final=later)
    assert world.phase() == "outcome_recorded"
    assert world.salad()["guardian_final_json"] == stored


# -- deferral tokens ------------------------------------------------------------------------------


def test_recording_the_package_clears_a_deferral_made_while_waiting(tmp_path):
    from tessera_control.campaign_salad_executor import StoreControl

    world = SaladWorld(tmp_path)
    _to_awaiting_lease(world)
    control = StoreControl(world.env.state, world.worker)
    attempt = world.salad()["attempt_id"]
    control.record_deferral(attempt, "executor_route_limit")
    assert world.salad()["waiting_reason"] == "executor_deferred:executor_route_limit"
    world.lease_and_package()
    assert world.salad()["waiting_reason"] is None
    # The same wait reported again after the package is a new report, never a replay.
    control.record_deferral(attempt, "executor_route_limit")
    assert world.salad()["waiting_reason"] == "executor_deferred:executor_route_limit"


@pytest.mark.parametrize("token", ["guardian_frame_limit", "provider_unreadable"])
def test_a_short_window_never_hides_the_queue_wait_that_caused_it(tmp_path, token):
    world = SaladWorld(tmp_path)
    world.to_awaiting_review()
    _defer(world, token)
    _defer(world, "lease_window_short")
    assert world.salad()["waiting_reason"] == "executor_deferred:" + token
    assert [e["reason"] for e in world.events("campaign.salad_route_deferred")] == [
        token,
        "lease_window_short",
    ]
    _defer(world, "executor_route_limit")  # another queue wait still replaces it
    assert world.salad()["waiting_reason"] == "executor_deferred:executor_route_limit"
