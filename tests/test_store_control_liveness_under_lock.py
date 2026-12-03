"""StoreControl liveness writes against a real store while another connection holds the lock."""

from __future__ import annotations

import functools
import sqlite3
import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from salad_campaign_fixture import SaladWorld  # noqa: F401

from tessera_control import control_write_retry
from tessera_control.campaign_salad_executor import StoreControl
from tessera_control.store import Conflict, Forbidden, Store, _connect

FORMAT = "%Y-%m-%dT%H:%M:%SZ"


@pytest.fixture
def world(tmp_path):
    world = SaladWorld(tmp_path)
    world.to_awaiting_review()
    return world


@pytest.fixture
def control(world, monkeypatch):
    original = control_write_retry.retry_control_write
    monkeypatch.setattr(
        control_write_retry,
        "retry_control_write",
        functools.partial(original, attempt_wait=0.15, budget=2.0, max_attempts=6),
    )
    control = StoreControl(world.env.state, world.worker)
    control.events = []
    control.on_write_event = lambda action, detail: control.events.append((action, detail))
    return control


def _lease(world):
    row = world.salad()
    return row["lease_id"], row["epoch"]


@contextmanager
def _locked(world, hold_seconds=None):
    """Hold BEGIN IMMEDIATE on a second connection; release after ``hold_seconds`` or on exit."""
    ready, release = threading.Event(), threading.Event()

    def hold():
        connection = _connect(world.env.state / "tessera.sqlite3")
        try:
            connection.execute("BEGIN IMMEDIATE")
            ready.set()
            release.wait(hold_seconds if hold_seconds is not None else 30)
            connection.execute("ROLLBACK")
        finally:
            connection.close()

    thread = threading.Thread(target=hold)
    thread.start()
    assert ready.wait(5)
    try:
        yield release
    finally:
        release.set()
        thread.join(5)


def _expires(world, lease_id):
    return world.row("SELECT expires_at FROM execution_leases WHERE id=?", lease_id)["expires_at"]


def test_heartbeat_retries_until_the_holder_commits(world, control):
    with _locked(world, hold_seconds=0.6):
        control.heartbeat()
    retried = [d for a, d in control.events if a == "control_write_retried"]
    assert retried and retried[0].startswith("heartbeat succeeded on attempt")
    assert not [a for a, _ in control.events if a == "control_write_gave_up"]


def test_heartbeat_gives_up_visibly_when_the_lock_outlasts_the_budget(world, control):
    with _locked(world):
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            control.heartbeat()
    gave_up = [d for a, d in control.events if a == "control_write_gave_up"]
    assert len(gave_up) == 1 and gave_up[0].startswith("heartbeat ")


def test_renew_retries_then_succeeds_and_names_the_lease(world, control):
    lease_id, epoch = _lease(world)
    world.env.execute("UPDATE execution_leases SET renewed_at='marker' WHERE id=?", lease_id)
    with _locked(world, hold_seconds=0.6):
        control.renew(lease_id, epoch)
    retried = [d for a, d in control.events if a == "control_write_retried"]
    assert retried and retried[0].startswith(f"renewal {lease_id} succeeded on attempt")
    renewed = world.row("SELECT renewed_at FROM execution_leases WHERE id=?", lease_id)
    assert renewed["renewed_at"] != "marker"


def test_renew_gives_up_with_the_lease_id_in_the_detail(world, control):
    lease_id, epoch = _lease(world)
    with _locked(world):
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            control.renew(lease_id, epoch)
    gave_up = [d for a, d in control.events if a == "control_write_gave_up"]
    assert len(gave_up) == 1 and gave_up[0].startswith(f"renewal {lease_id} ")


def test_record_rejection_retries_and_gives_up_naming_the_attempt(world, control):
    attempt_id = world.attempt()["id"]
    error = Conflict("Worker heartbeat is stale.")
    with _locked(world, hold_seconds=0.6):
        control.record_rejection(attempt_id, "lease", error)
    retried = [d for a, d in control.events if a == "control_write_retried"]
    assert retried and retried[0].startswith(f"rejection {attempt_id} succeeded on attempt")
    control.events.clear()
    with _locked(world):
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            control.record_rejection(attempt_id, "package", error)
    gave_up = [d for a, d in control.events if a == "control_write_gave_up"]
    assert len(gave_up) == 1 and gave_up[0].startswith(f"rejection {attempt_id} ")


def _stall_denial(monkeypatch):
    """Make the denial record stall on a lock, as it would behind another writer."""
    calls = []

    def stalled(self, *args, **kwargs):
        calls.append(args)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Store, "_record_denial", stalled)
    return calls


def test_a_conflict_is_not_retried_even_when_the_denial_record_stalls(world, control, monkeypatch):
    lease_id, epoch = _lease(world)
    denials = _stall_denial(monkeypatch)
    calls = []
    real = control.executions.renew_execution_lease

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(control.executions, "renew_execution_lease", counting)
    with pytest.raises(Conflict):
        control.renew(lease_id, epoch + 7)
    assert len(calls) == 1
    assert len(denials) <= 1  # a stalled denial record (if attempted at all) never masks Conflict
    assert control.events == []


def test_a_forbidden_is_not_retried_even_when_the_denial_record_stalls(world, control, monkeypatch):
    lease_id, epoch = _lease(world)
    # A held restore refuses every mutation; its denial record is stalled on a lock too.
    world.env.execute("UPDATE control_recovery SET state='held_restore' WHERE singleton=1")
    held = []

    def stalled_held(*args, **kwargs):
        held.append(1)
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("tessera_control.observability.record_held_denial", stalled_held)
    calls = []
    real = control.executions.renew_execution_lease

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(control.executions, "renew_execution_lease", counting)
    with pytest.raises(Forbidden):
        control.renew(lease_id, epoch)
    assert len(calls) == 1
    assert len(held) == 1  # the stalled denial record ran once and did not replace Forbidden
    assert control.events == []


def test_renew_never_extends_past_the_hard_expiry_even_after_retries(world, control):
    lease_id, epoch = _lease(world)
    hard = (datetime.now(UTC) + timedelta(seconds=20)).strftime(FORMAT)
    world.env.execute("UPDATE execution_leases SET hard_expires_at=? WHERE id=?", hard, lease_id)
    with _locked(world, hold_seconds=0.6):
        control.renew(lease_id, epoch)
    assert any(a == "control_write_retried" for a, _ in control.events)
    assert _expires(world, lease_id) <= hard


def test_a_lease_at_its_hard_expiry_is_refused_once_and_not_retried(world, control, monkeypatch):
    lease_id, epoch = _lease(world)
    past = (datetime.now(UTC) - timedelta(seconds=30)).strftime(FORMAT)
    world.env.execute(
        "UPDATE execution_leases SET expires_at=?, hard_expires_at=? WHERE id=?",
        past,
        past,
        lease_id,
    )
    calls = []
    real = control.executions.renew_execution_lease

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(control.executions, "renew_execution_lease", counting)
    with pytest.raises(Conflict):
        control.renew(lease_id, epoch)
    assert len(calls) == 1
    assert _expires(world, lease_id) == past
    assert control.events == []


def test_a_non_lock_operational_error_is_not_retried(world, control, monkeypatch):
    calls = []

    def readonly(*args, **kwargs):
        calls.append(1)
        raise sqlite3.OperationalError("attempt to write a readonly database")

    monkeypatch.setattr(control.registry, "heartbeat", readonly)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        control.heartbeat()
    assert len(calls) == 1
    assert control.events == []
