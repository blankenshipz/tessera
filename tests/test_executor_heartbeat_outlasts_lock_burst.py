"""The executor heartbeat outlasts a long control lock burst without stalling the pass."""

from __future__ import annotations

import functools
import sqlite3
import threading
import time

import pytest
from salad_campaign_fixture import SaladWorld  # noqa: F401

from tessera_control import campaign_salad_executor as executor_module
from tessera_control import control_write_retry
from tessera_control.campaign_salad_executor import StoreControl
from tessera_control.store import Conflict, _connect

LOCKED = sqlite3.OperationalError("database is locked")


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
        functools.partial(
            original, attempt_wait=0.05, budget=0.2, max_attempts=2, sleep=lambda _s: None
        ),
    )
    control = StoreControl(world.env.state, world.worker)
    control.events = []
    control.on_write_event = lambda action, detail: control.events.append((action, detail))
    yield control
    control.close()


class FakeRegistry:
    """Raises the scripted errors, one per call, then succeeds."""

    def __init__(self, errors):
        self.errors = list(errors)
        self.calls = []
        self.done = threading.Event()

    def heartbeat(self, worker, key, digest, payload):
        self.calls.append((key, payload))
        if self.errors:
            raise self.errors.pop(0)
        self.done.set()


def _fake_time(control):
    """Injected clock and wait: each wait advances a fake clock and records the delay."""
    state = {"now": 0.0, "delays": []}
    lock = threading.Lock()

    def wait(delay):
        with lock:
            state["delays"].append(delay)
            state["now"] += delay
        return control._persist_stop.is_set()

    control.persist_wait = wait
    control.persist_clock = lambda: state["now"]
    control.persist_rng = lambda: 1.0
    return state


def _join(control):
    thread = control._persist_thread
    assert thread is not None
    thread.join(5)
    assert not thread.is_alive()


def _actions(control):
    return [a for a, _ in control.events]


def test_burst_is_retried_in_the_background_until_success(control):
    control.registry = FakeRegistry([LOCKED] * 60)
    state = _fake_time(control)
    control.set_route_capacity({"width": 3})
    with pytest.raises(sqlite3.OperationalError):
        control.heartbeat()
    _join(control)
    assert control.registry.done.is_set()
    assert _actions(control).count("control_write_gave_up") == 1
    assert _actions(control).count("heartbeat_recovered") == 1
    assert "heartbeat_outage_persisting" in _actions(control)
    recovered = [d for a, d in control.events if a == "heartbeat_recovered"][0]
    assert "attempts" in recovered and "s" in recovered
    # Fresh key per try, latest payload each time.
    keys = [k for k, _ in control.registry.calls]
    assert len(set(keys)) == len(keys)
    assert all(p == {"salad_route_capacity": {"width": 3}} for _, p in control.registry.calls)
    assert state["now"] > 600


def test_backoff_is_capped_and_jittered_within_bounds(control):
    control.registry = FakeRegistry([LOCKED] * 40)
    state = _fake_time(control)
    control.persist_rng = lambda: 0.0
    with pytest.raises(sqlite3.OperationalError):
        control.heartbeat()
    _join(control)
    delays = state["delays"]
    cap = executor_module.HEARTBEAT_PERSIST_CAP_SECONDS
    base = executor_module.HEARTBEAT_PERSIST_BASE_SECONDS
    assert max(delays) <= cap
    assert delays[0] == pytest.approx(base * 0.5)
    assert delays[-1] == pytest.approx(cap * 0.5)
    assert all(a <= b for a, b in zip(delays, delays[1:], strict=False))


def test_persisting_events_are_at_most_every_five_minutes(control):
    control.registry = FakeRegistry([LOCKED] * 100)
    state = _fake_time(control)
    with pytest.raises(sqlite3.OperationalError):
        control.heartbeat()
    _join(control)
    notes = _actions(control).count("heartbeat_outage_persisting")
    assert 1 <= notes <= state["now"] / 300


def test_non_lock_error_stops_the_thread_and_is_journaled(control):
    control.registry = FakeRegistry([LOCKED, LOCKED, Conflict("Worker revoked.")])
    _fake_time(control)
    with pytest.raises(sqlite3.OperationalError):
        control.heartbeat()
    _join(control)
    failed = [d for a, d in control.events if a == "heartbeat_persistence_failed"]
    assert len(failed) == 1 and "Conflict" in failed[0]
    assert "heartbeat_recovered" not in _actions(control)


def test_non_lock_error_in_pass_is_raised_and_starts_no_thread(control):
    control.registry = FakeRegistry([Conflict("nope")])
    with pytest.raises(Conflict):
        control.heartbeat()
    assert control._persist_thread is None


def test_only_one_thread_under_repeated_give_ups(control):
    release = threading.Event()
    control.registry = FakeRegistry([LOCKED] * 1000)
    control.persist_wait = lambda delay: release.wait(0.01) or control._persist_stop.is_set()
    for _ in range(5):
        with pytest.raises(sqlite3.OperationalError):
            control.heartbeat()
    threads = [t for t in threading.enumerate() if t.name == "salad-heartbeat-persist"]
    assert len(threads) == 1
    control.close()
    assert not control._persist_thread.is_alive()


def test_stop_ends_the_thread_promptly(control):
    control.registry = FakeRegistry([LOCKED] * 1000)
    with pytest.raises(sqlite3.OperationalError):
        control.heartbeat()
    assert control._persist_thread.is_alive()
    started = time.monotonic()
    control.close()
    assert time.monotonic() - started < 2
    assert not control._persist_thread.is_alive()
    with pytest.raises(sqlite3.OperationalError):
        control.heartbeat()
    assert not control._persist_thread.is_alive()


def test_in_pass_call_raises_within_the_existing_bound(control):
    control.registry = FakeRegistry([LOCKED] * 1000)
    control.persist_wait = lambda delay: control._persist_stop.wait(30)
    started = time.monotonic()
    with pytest.raises(sqlite3.OperationalError):
        control.heartbeat()
    assert time.monotonic() - started < 2
    assert _actions(control).count("control_write_gave_up") == 1


def test_a_newer_in_pass_success_supersedes_the_thread(control):
    gate = threading.Event()
    control.registry = FakeRegistry([LOCKED] * 3)
    control.persist_wait = lambda delay: (gate.wait(5), control._persist_stop.is_set())[1]
    with pytest.raises(sqlite3.OperationalError):
        control.heartbeat()
    control.registry.errors.clear()
    control.heartbeat()
    gate.set()
    _join(control)
    assert "superseded" in [d for a, d in control.events if a == "heartbeat_recovered"][0]


def test_real_sqlite_lock_burst_finally_lands(world, control):
    control.persist_wait = lambda delay: control._persist_stop.wait(0.05)
    ready, release = threading.Event(), threading.Event()

    def hold():
        connection = _connect(world.env.state / "tessera.sqlite3")
        try:
            connection.execute("BEGIN IMMEDIATE")
            ready.set()
            release.wait(30)
            connection.execute("ROLLBACK")
        finally:
            connection.close()

    holder = threading.Thread(target=hold)
    holder.start()
    assert ready.wait(5)
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            control.heartbeat()
        threading.Timer(1.0, release.set).start()
        _join(control)
    finally:
        release.set()
        holder.join(5)
    assert _actions(control).count("control_write_gave_up") == 1
    assert "heartbeat_recovered" in _actions(control)
