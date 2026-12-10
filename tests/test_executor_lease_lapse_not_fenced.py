"""A merely lapsed soft lease is not a platform fence (renewal diagnostics).

The executor's plain store refuses to renew a lapsed soft lease while the live-check child's
trusted store renews it; a lapse must therefore not read as ``running_lease_fenced`` nor fence
an adopted, still-live attempt. A real epoch move or inactive grant behaves exactly as before.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from test_salad_route_ended_promptly import (
    RenewalControl,
    _hour_long_world,
    _iso,
    _running,
)

from tessera_control.execution import LEASE_SECONDS, ExecutionStore, LeaseFenced, LeaseLapsed
from tessera_control.store import Conflict, canonical_digest


def test_lease_lapsed_is_a_lease_fenced_subclass():
    assert issubclass(LeaseLapsed, LeaseFenced) and issubclass(LeaseLapsed, Conflict)
    # Still reported as a Conflict wherever a type name is recorded.
    assert LeaseLapsed.__name__ == "Conflict"


def test_store_distinguishes_a_lapse_from_a_moved_epoch_and_trusted_renewal_succeeds(
    tmp_path, monkeypatch
):
    world = _hour_long_world(tmp_path)
    lease = dict(world.row("SELECT * FROM execution_leases WHERE id=?", world.lease["id"]))
    store = ExecutionStore(world.env.state)
    payload = canonical_digest({"lease_id": lease["id"], "expected_epoch": lease["epoch"]})
    world.env.execute(
        "UPDATE worker_registry SET last_seen_at=? WHERE worker_principal_id=?",
        _iso(datetime.now(UTC) + timedelta(seconds=LEASE_SECONDS * 3)),
        world.worker["id"],
    )
    later = datetime.now(UTC) + timedelta(seconds=LEASE_SECONDS + 50)
    monkeypatch.setattr(ExecutionStore, "_now", staticmethod(lambda: later))
    from tessera_control.workers import WorkerRegistryStore

    monkeypatch.setattr(WorkerRegistryStore, "_now", staticmethod(lambda: later))

    with pytest.raises(LeaseLapsed):
        store.renew_execution_lease(world.worker, lease["id"], "r1", payload, lease["epoch"])
    # The trusted renewal of the same lapsed lease still succeeds.
    renewed = store.renew_execution_lease(
        world.worker, lease["id"], "r2", payload, lease["epoch"], renew_lapsed=True
    )[1]
    assert renewed["expires_at"]
    # A moved epoch is a plain fence, never a lapse, even for the trusted renewal.
    with pytest.raises(LeaseFenced) as moved:
        store.renew_execution_lease(
            world.worker, lease["id"], "r3", payload, lease["epoch"] + 1, renew_lapsed=True
        )
    assert not isinstance(moved.value, LeaseLapsed)


def test_a_lapsed_running_lease_is_noted_lapsed_once_and_not_fenced(tmp_path):
    control, runner, executor, lease_id = _running(tmp_path)
    assert isinstance(control, RenewalControl)
    control.renew_errors[lease_id] = lambda: LeaseLapsed("Execution lease is no longer current.")
    logs = [executor.run_once() for _ in range(4)]
    flat = [a for log in logs for a in log]
    assert len([a for a in flat if a["action"] == "running_lease_lapsed"]) == 1
    assert not [a for a in flat if a["action"] == "running_lease_fenced"]
    assert "att_1" not in executor.fenced and "att_1" in executor._in_flight
    assert executor._running_lease_fenced == set()
    # A later successful renewal clears the mark (a new lapse is noted again).
    del control.renew_errors[lease_id]
    executor.run_once()
    assert executor._running_lease_lapsed == set()


def test_a_real_fence_is_still_running_lease_fenced(tmp_path):
    control, runner, executor, lease_id = _running(tmp_path)
    control.renew_errors[lease_id] = lambda: LeaseFenced("Execution grant epoch is no longer.")
    logs = [executor.run_once() for _ in range(3)]
    flat = [a for log in logs for a in log]
    assert len([a for a in flat if a["action"] == "running_lease_fenced"]) == 1
    assert not [a for a in flat if a["action"] == "running_lease_lapsed"]
    assert executor._running_lease_fenced == {"att_1"}


def test_keepalive_of_an_executing_attempt_notes_a_lapse_without_fencing_a_real_fence_fences(
    tmp_path,
):
    control, runner, executor, lease_id = _running(tmp_path)
    item = {"attempt_id": "att_1", "phase": "executing"}
    control.renew_errors[lease_id] = lambda: LeaseLapsed("lapsed")
    executor.log.clear()
    executor._keepalive(item)
    executor._keepalive(item)
    assert "att_1" not in executor.fenced
    assert [n["action"] for n in executor.log if n["action"].startswith("running_")] == [
        "running_lease_lapsed"
    ]
    control.renew_errors[lease_id] = lambda: LeaseFenced("epoch moved")
    executor._keepalive(item)
    assert "att_1" in executor.fenced
    # A lapse before launch (route_started) stays a fence: nothing is launched on a lapsed lease.
    executor.fenced.clear()
    control.renew_errors[lease_id] = lambda: LeaseLapsed("lapsed")
    executor._keepalive({"attempt_id": "att_1", "phase": "route_started"})
    assert "att_1" in executor.fenced


def test_a_lapsed_lease_of_an_inactive_grant_is_a_plain_fence(tmp_path, monkeypatch):
    world = _hour_long_world(tmp_path)
    lease = dict(world.row("SELECT * FROM execution_leases WHERE id=?", world.lease["id"]))
    store = ExecutionStore(world.env.state)
    payload = canonical_digest({"lease_id": lease["id"], "expected_epoch": lease["epoch"]})
    world.env.execute(
        "UPDATE worker_registry SET last_seen_at=? WHERE worker_principal_id=?",
        _iso(datetime.now(UTC) + timedelta(seconds=LEASE_SECONDS * 3)),
        world.worker["id"],
    )
    world.env.execute(
        "UPDATE execution_grants SET status='cancel_requested' WHERE id=?", lease["grant_id"]
    )
    later = datetime.now(UTC) + timedelta(seconds=LEASE_SECONDS + 50)
    monkeypatch.setattr(ExecutionStore, "_now", staticmethod(lambda: later))
    from tessera_control.workers import WorkerRegistryStore

    monkeypatch.setattr(WorkerRegistryStore, "_now", staticmethod(lambda: later))
    with pytest.raises(LeaseFenced) as fenced:
        store.renew_execution_lease(world.worker, lease["id"], "r1", payload, lease["epoch"])
    assert not isinstance(fenced.value, LeaseLapsed)


class _LapsingControl:
    def __init__(self, errors):
        self.errors = errors

    def heartbeat(self):
        return None

    def renew(self, lease_id, epoch):
        error = self.errors.get(lease_id)
        if error is not None:
            raise error


def test_the_keepalive_thread_keeps_a_lapse_apart_from_a_fence():
    from tessera_control.campaign_salad_executor import _Keepalive

    control = _LapsingControl(
        {
            "lease_exec": LeaseLapsed("lapsed"),
            "lease_pre": LeaseLapsed("lapsed"),
            "lease_gone": LeaseFenced("epoch moved"),
            "lease_own": LeaseLapsed("lapsed"),
        }
    )
    keepalive = _Keepalive(
        control,
        {"att_exec": ("lease_exec", 1), "att_pre": ("lease_pre", 1), "att_gone": ("lease_gone", 1)},
        60.0,
        own=("att_own", ("lease_own", 1)),
    )
    keepalive.beat()
    record = keepalive.snapshot()
    assert record["lapsed"] == {"att_exec": "Conflict", "att_pre": "Conflict"}
    assert record["refused"] == {
        "att_exec": "Conflict",
        "att_pre": "Conflict",
        "att_gone": "Conflict",
    }
    assert record["own_lapsed"] is True and record["own_fenced"] is False


def test_applying_the_keepalive_fences_only_a_real_fence_or_a_pre_launch_lapse(tmp_path):
    from tessera_control.campaign_salad_executor import _Keepalive

    control, runner, executor, lease_id = _running(tmp_path)
    keepalive = _Keepalive(
        _LapsingControl(
            {
                "lease_exec": LeaseLapsed("lapsed"),
                "lease_pre": LeaseLapsed("lapsed"),
                "lease_gone": LeaseFenced("epoch moved"),
                "lease_own": LeaseLapsed("lapsed"),
            }
        ),
        {"att_exec": ("lease_exec", 1), "att_pre": ("lease_pre", 1), "att_gone": ("lease_gone", 1)},
        60.0,
        own=("att_own", ("lease_own", 1)),
    )
    keepalive.beat()
    executor._pass_items = [
        {"attempt_id": "att_exec", "phase": "executing"},
        {"attempt_id": "att_pre", "phase": "route_started"},
        {"attempt_id": "att_gone", "phase": "executing"},
    ]
    executor.fenced.clear()
    executor.log.clear()
    executor._apply_keepalive(keepalive)
    assert "att_exec" not in executor.fenced
    assert {"att_pre", "att_gone"} <= set(executor.fenced)
    assert "att_own" not in executor._running_lease_fenced
    lapsed_notes = sorted(
        n.get("attempt_id") or n.get("attempt") or ""
        for n in executor.log
        if n["action"] == "running_lease_lapsed"
    )
    assert len(lapsed_notes) == 2
    assert executor._running_lease_lapsed >= {"att_exec", "att_own"}
