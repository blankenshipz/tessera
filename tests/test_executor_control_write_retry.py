"""Bounded retry for the executor's control writes: fake clocks, plus real SQLite file locks."""

import sqlite3
import threading
import time

import pytest
from test_campaign_salad_executor import FakeControl, Harness

from tessera_control import control_write_retry as retry_module
from tessera_control.control_write_retry import BACKOFF_CAP_SECONDS, retry_control_write
from tessera_control.store import Conflict, _connect

LOCKED = sqlite3.OperationalError("database is locked")


class FakeTime:
    """A clock that only moves when the retry sleeps."""

    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def run(call, events, fake, **over):
    options = dict(
        on_event=lambda action, detail: events.append((action, detail)),
        sleep=fake.sleep,
        clock=fake.clock,
        rng=lambda: 0.5,
    )
    options.update(over)
    return retry_control_write("renewal", call, **options)


def test_succeeds_on_the_third_try_and_reports_the_retry():
    fake, events, calls = FakeTime(), [], []

    def call():
        calls.append(1)
        if len(calls) < 3:
            raise sqlite3.OperationalError("database is locked")
        return "done"

    assert run(call, events, fake) == "done"
    assert len(calls) == 3 and len(fake.sleeps) == 2
    assert [e[0] for e in events] == ["control_write_retried"]
    assert "renewal" in events[0][1] and "attempt 3" in events[0][1]


def test_first_try_success_reports_nothing():
    fake, events = FakeTime(), []
    assert run(lambda: 7, events, fake) == 7
    assert events == [] and fake.sleeps == []


def test_gives_up_after_max_attempts_and_reraises_the_original_error():
    fake, events, calls = FakeTime(), [], []

    def call():
        calls.append(1)
        raise LOCKED

    with pytest.raises(sqlite3.OperationalError) as caught:
        run(call, events, fake, max_attempts=4, budget=1000.0)
    assert caught.value is LOCKED
    assert len(calls) == 4 and len(fake.sleeps) == 3
    assert [e[0] for e in events] == ["control_write_gave_up"]
    assert "renewal" in events[0][1] and "4 attempts" in events[0][1]


def test_gives_up_when_the_budget_is_exhausted_before_max_attempts():
    fake, events, calls = FakeTime(), [], []

    def call():
        calls.append(1)
        raise LOCKED

    with pytest.raises(sqlite3.OperationalError):
        run(call, events, fake, max_attempts=50, budget=1.0)
    assert 1 < len(calls) < 50
    assert fake.now < 1.0  # it never sleeps past the budget
    assert [e[0] for e in events] == ["control_write_gave_up"]


@pytest.mark.parametrize("error", [Conflict("stale epoch"), ValueError("bad"), KeyError("k")])
def test_other_errors_propagate_at_once_without_retry(error):
    fake, events, calls = FakeTime(), [], []

    def call():
        calls.append(1)
        raise error

    with pytest.raises(type(error)):
        run(call, events, fake)
    assert len(calls) == 1 and fake.sleeps == [] and events == []


def test_jitter_stays_within_bounds_and_below_the_cap():
    for rng_value in (0.0, 0.5, 0.999):
        fake = FakeTime()

        def call():
            raise LOCKED

        with pytest.raises(sqlite3.OperationalError):
            run(call, [], fake, max_attempts=10, budget=1e9, rng=lambda v=rng_value: v)
        assert len(fake.sleeps) == 9
        for attempt, delay in enumerate(fake.sleeps, start=1):
            ceiling = min(
                BACKOFF_CAP_SECONDS, retry_module.BACKOFF_BASE_SECONDS * 2 ** (attempt - 1)
            )
            assert 0.5 * ceiling <= delay <= ceiling <= BACKOFF_CAP_SECONDS


# -- real SQLite file locks ----------------------------------------------------------------


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "control.sqlite"
    connection = _connect(path)
    connection.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    connection.close()
    return path


def write_row(path, value):
    def call():
        connection = _connect(path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("INSERT INTO t (v) VALUES (?)", (value,))
            connection.execute("COMMIT")
        finally:
            connection.close()

    return call


def count(path):
    connection = _connect(path)
    try:
        return connection.execute("SELECT COUNT(*) FROM t").fetchone()[0]
    finally:
        connection.close()


def hold_lock(path, seconds):
    """Hold a write lock on a thread; returns once the lock is taken."""
    taken = threading.Event()

    def holder():
        connection = _connect(path)
        connection.execute("BEGIN IMMEDIATE")
        taken.set()
        time.sleep(seconds)
        connection.execute("COMMIT")
        connection.close()

    thread = threading.Thread(target=holder)
    thread.start()
    assert taken.wait(5)
    return thread


def test_real_lock_write_waits_out_a_short_holder(db):
    events = []
    holder = hold_lock(db, 0.6)
    try:
        started = time.monotonic()
        retry_control_write(
            "heartbeat",
            write_row(db, "a"),
            on_event=lambda action, detail: events.append(action),
            attempt_wait=0.05,
            budget=3.0,
        )
        elapsed = time.monotonic() - started
    finally:
        holder.join()
    assert 0.3 < elapsed < 2.5
    assert count(db) == 1
    assert events == ["control_write_retried"]


def test_real_lock_held_past_the_budget_gives_up_visibly(db):
    events = []
    holder = hold_lock(db, 1.5)
    try:
        started = time.monotonic()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            retry_control_write(
                "heartbeat",
                write_row(db, "a"),
                on_event=lambda action, detail: events.append((action, detail)),
                attempt_wait=0.05,
                budget=0.5,
            )
        elapsed = time.monotonic() - started
    finally:
        holder.join()
    assert elapsed < 1.5  # gave up inside the holder's window, not after it
    assert [e[0] for e in events] == ["control_write_gave_up"]
    assert "heartbeat" in events[0][1]
    assert count(db) == 0


def test_concurrent_short_writers_all_succeed(db):
    errors, events = [], []

    def writer(n):
        try:
            for i in range(3):
                retry_control_write(
                    "renewal",
                    write_row(db, f"{n}-{i}"),
                    on_event=lambda action, detail: events.append(action),
                    attempt_wait=0.2,
                    budget=5.0,
                )
        except Exception as error:  # noqa: BLE001 - reported by the assertion below
            errors.append(error)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert count(db) == 18
    assert "control_write_gave_up" not in events


# -- executor wiring -----------------------------------------------------------------------


def test_the_executor_journals_write_events_from_its_control(tmp_path):
    control = FakeControl()
    control.on_write_event = None
    harness = Harness(tmp_path, control)
    assert callable(control.on_write_event)
    control.on_write_event("control_write_gave_up", "renewal OperationalError after 6 attempts")
    control.on_write_event("control_write_retried", "heartbeat succeeded on attempt 2")
    assert harness.executor.log == [
        dict(
            action="control_write_gave_up",
            attempt_id=None,
            detail="renewal OperationalError after 6 attempts",
        ),
        dict(
            action="control_write_retried",
            attempt_id=None,
            detail="heartbeat succeeded on attempt 2",
        ),
    ]
