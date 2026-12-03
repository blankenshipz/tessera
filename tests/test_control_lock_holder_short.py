"""Control write lock holders stay short (bounded waits, scan-before-lock, retried keepalive)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time

import pytest
from test_stage_rejections import SECRET, world  # noqa: F401 - world is a fixture

from tessera_control import campaign_salad_executor as executor_module
from tessera_control.campaign_salad_executor import _Keepalive
from tessera_control.control_write_retry import retry_control_write
from tessera_control.stage_rejections import EVENT, MAX_PER_STAGE, record
from tessera_control.store import (
    CONTROL_BUSY_TIMEOUT_SECONDS,
    Conflict,
    Forbidden,
    _connect,
    bounded_lock_wait,
)


def _busy_ms(path) -> int:
    connection = _connect(path)
    try:
        return connection.execute("PRAGMA busy_timeout").fetchone()[0]
    finally:
        connection.close()


# 1. bounded_lock_wait


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "wait.sqlite3"
    sqlite3.connect(path).close()
    return path


def test_default_wait_is_the_control_default(db_path):
    assert _busy_ms(db_path) == CONTROL_BUSY_TIMEOUT_SECONDS * 1000


def test_nested_larger_wait_does_not_raise_it_and_smaller_lowers_it(db_path):
    with bounded_lock_wait(2):
        assert _busy_ms(db_path) == 2000
        with bounded_lock_wait(10):
            assert _busy_ms(db_path) == 2000
        assert _busy_ms(db_path) == 2000
        with bounded_lock_wait(0.5):
            assert _busy_ms(db_path) == 500
        assert _busy_ms(db_path) == 2000
    assert _busy_ms(db_path) == CONTROL_BUSY_TIMEOUT_SECONDS * 1000


def test_wait_resets_after_an_exception_in_the_block(db_path):
    with bounded_lock_wait(3):
        with pytest.raises(RuntimeError):
            with bounded_lock_wait(1):
                assert _busy_ms(db_path) == 1000
                raise RuntimeError("boom")
        assert _busy_ms(db_path) == 3000
    with pytest.raises(RuntimeError):
        with bounded_lock_wait(1):
            raise RuntimeError("boom")
    assert _busy_ms(db_path) == CONTROL_BUSY_TIMEOUT_SECONDS * 1000


@pytest.mark.parametrize("value", [0, -1, -0.5, CONTROL_BUSY_TIMEOUT_SECONDS + 1])
def test_out_of_range_wait_is_refused_and_changes_nothing(db_path, value):
    with pytest.raises(ValueError):
        with bounded_lock_wait(value):
            pass  # pragma: no cover
    assert _busy_ms(db_path) == CONTROL_BUSY_TIMEOUT_SECONDS * 1000


def test_the_default_itself_is_allowed(db_path):
    with bounded_lock_wait(CONTROL_BUSY_TIMEOUT_SECONDS):
        assert _busy_ms(db_path) == CONTROL_BUSY_TIMEOUT_SECONDS * 1000


# 2. stage_rejections.record


def _events(env):
    return [
        json.loads(row["payload_json"])
        for row in env.query(
            "SELECT payload_json FROM events WHERE event_type=? ORDER BY cursor", EVENT
        )
    ]


@pytest.fixture
def writer_lock(world):  # noqa: F811
    """Another connection holding the write lock; record() must not need it to say False."""
    env, _, _ = world
    holder = sqlite3.connect(env.state / "tessera.sqlite3", isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    yield holder
    holder.execute("ROLLBACK")
    holder.close()


def _timed_record(env, step="lease", error=None):
    started = time.monotonic()
    with bounded_lock_wait(0.05):
        result = record(env.store, env.worker, "att_rej", step, error or Conflict(SECRET))
    return result, time.monotonic() - started


def test_duplicate_takes_no_write_lock(world):  # noqa: F811
    env, _, _ = world
    assert record(env.store, env.worker, "att_rej", "lease", Conflict(SECRET)) is True
    holder = sqlite3.connect(env.state / "tessera.sqlite3", isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        result, took = _timed_record(env)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert result is False
    assert took < 5
    assert len(_events(env)) == 1


def test_bounded_out_takes_no_write_lock(world):  # noqa: F811
    env, _, _ = world
    _append_rejection(env, "lease", "seed", count=MAX_PER_STAGE)
    assert len(_events(env)) == MAX_PER_STAGE
    holder = sqlite3.connect(env.state / "tessera.sqlite3", isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        result, took = _timed_record(env, "observe", Conflict("other"))
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert result is False
    assert took < 5


def test_a_needed_write_waits_for_the_lock_and_raises_busy(world, writer_lock):  # noqa: F811
    env, _, _ = world
    with pytest.raises(sqlite3.OperationalError):
        _timed_record(env)
    assert _events(env) == []


def test_the_write_section_does_not_scan_the_project(world, monkeypatch):  # noqa: F811
    """Inside BEGIN IMMEDIATE only the cursor-ranged recheck runs: no unbounded event scan."""
    env, _, _ = world
    scans: list[str] = []
    real = env.store.runner_connection

    from contextlib import contextmanager

    @contextmanager
    def traced():
        with real() as connection:
            connection.set_trace_callback(scans.append)
            try:
                yield connection
            finally:
                connection.set_trace_callback(None)

    monkeypatch.setattr(env.store, "runner_connection", traced)
    assert record(env.store, env.worker, "att_rej", "lease", Conflict(SECRET)) is True
    event_reads = [s for s in scans if "FROM events" in s and "payload_json" in s]
    assert event_reads, "the recheck should still read newer events"
    assert all("cursor > " in s or "cursor > ?" in s or "cursor >" in s for s in event_reads)
    assert not any("MAX(cursor)" in s for s in scans)
    assert not any("cursor <=" in s for s in scans)


def test_parity_first_second_other_code(world):  # noqa: F811
    env, _, _ = world
    assert record(env.store, env.worker, "att_rej", "lease", Conflict(SECRET)) is True
    assert len(_events(env)) == 1
    assert record(env.store, env.worker, "att_rej", "lease", Conflict(SECRET)) is False
    assert len(_events(env)) == 1
    assert record(env.store, env.worker, "att_rej", "lease", Forbidden(SECRET)) is True
    assert len(_events(env)) == 2


def _append_rejection(env, step, code, count=1):
    """Append matching events as another writer would, through the store's own writer."""
    store = env.store
    with store.runner_connection() as connection:
        campaign = connection.execute("SELECT * FROM campaigns").fetchone()
        for i in range(count):
            store.record_runner_event(
                connection,
                campaign,
                EVENT,
                {
                    "campaign_id": campaign["id"],
                    "stage_key": "s1",
                    "attempt": 2,
                    "step": step,
                    "code": code if count == 1 else f"{code}_{i}",
                },
            )


def _after_snapshot(monkeypatch, action):
    """Run ``action`` (another writer) once, right after record()'s read snapshot is released
    and before its write transaction: the window the recheck exists for."""
    from contextlib import contextmanager

    from tessera_control import store as store_module

    real = store_module._read_snapshot
    fired = []

    @contextmanager
    def snapshot(connection):
        with real(connection):
            yield
        if not fired:
            fired.append(1)
            action()

    monkeypatch.setattr(store_module, "_read_snapshot", snapshot)


def test_event_appended_after_the_snapshot_is_honored_for_dedup(world, monkeypatch):  # noqa: F811
    env, _, _ = world
    _after_snapshot(monkeypatch, lambda: _append_rejection(env, "lease", "refused_conflict"))
    assert record(env.store, env.worker, "att_rej", "lease", Conflict(SECRET)) is False
    assert len(_events(env)) == 1  # only the racing writer's event


def test_events_appended_after_the_snapshot_count_toward_the_bound(world, monkeypatch):  # noqa: F811
    env, _, _ = world
    _append_rejection(env, "lease", "seed", count=MAX_PER_STAGE - 1)
    _after_snapshot(monkeypatch, lambda: _append_rejection(env, "package", "racer"))
    assert record(env.store, env.worker, "att_rej", "observe", Conflict(SECRET)) is False
    assert len(_events(env)) == MAX_PER_STAGE


def test_unrelated_event_after_the_snapshot_does_not_block_a_write(world, monkeypatch):  # noqa: F811
    env, _, _ = world
    _after_snapshot(monkeypatch, lambda: _append_rejection(env, "package", "other_code"))
    assert record(env.store, env.worker, "att_rej", "lease", Conflict(SECRET)) is True
    assert len(_events(env)) == 2


# 3. _Keepalive with the retry


def _locked():
    return sqlite3.OperationalError("database is locked")


class RetryingControl:
    """Mirrors the executor's control: renewals go through retry_control_write."""

    def __init__(self, failures, sleep):
        self.failures = failures
        self.sleep = sleep
        self.calls = 0
        self.renewed = 0
        self.events: list[tuple[str, str]] = []

    def heartbeat(self):
        return None

    def _renew_once(self):
        self.calls += 1
        if self.calls <= self.failures:
            raise _locked()
        self.renewed += 1

    def renew(self, lease_id, epoch):
        retry_control_write(
            f"renewal {lease_id}",
            self._renew_once,
            on_event=lambda kind, detail: self.events.append((kind, detail)),
            sleep=self.sleep,
        )


def test_a_beat_survives_a_lock_that_clears_after_two_tries():
    slept: list[float] = []
    control = RetryingControl(2, slept.append)
    keepalive = _Keepalive(control, {"att": ("lease", 1)}, 60)
    keepalive.beat()
    record_ = keepalive.snapshot()
    assert control.calls == 3
    assert control.renewed == 1
    assert len(slept) == 2 and all(0 < d <= 1.5 for d in slept)
    assert record_["transient"] == {} and record_["refused"] == {}
    assert [kind for kind, _ in control.events] == ["control_write_retried"]
    assert "att" in keepalive.leases


def test_a_beat_past_the_retry_budget_is_transient_not_fenced():
    control = RetryingControl(10**6, lambda _d: None)
    keepalive = _Keepalive(control, {"att": ("lease", 1)}, 60)
    keepalive.beat()
    record_ = keepalive.snapshot()
    assert record_["transient"] == {"att": 1}
    assert record_["refused"] == {}
    assert control.events[-1][0] == "control_write_gave_up"


def test_stop_does_not_hang_while_a_backoff_sleep_is_pending(monkeypatch):
    monkeypatch.setattr(executor_module, "KEEPALIVE_JOIN_SECONDS", 0.3)
    sleeping = threading.Event()
    release = threading.Event()

    def blocked_sleep(_delay):
        sleeping.set()
        release.wait(30)

    control = RetryingControl(1, blocked_sleep)
    keepalive = _Keepalive(control, {"att": ("lease", 1)}, 0.01)
    started = None
    try:
        with keepalive:
            assert sleeping.wait(10), "the beat never reached its backoff sleep"
            started = time.monotonic()
        stopped_in = time.monotonic() - started
        assert stopped_in < 5
        assert keepalive.snapshot()["join_timed_out"] is True
    finally:
        release.set()
        keepalive.thread.join(10)
    assert not keepalive.thread.is_alive()
