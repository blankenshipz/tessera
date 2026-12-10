"""The Salad executor's per-pass control reads and writes keep its open files bounded.

On Python 3.11+ every ``sqlite3.Connection`` is in a reference cycle (its statement cache
is an ``lru_cache`` wrapped around the connection), so a connection that is not closed is
freed only by a full cyclic garbage collection, which a long-lived process with a large heap
runs rarely. ``with connection:`` commits or rolls back and does not close. A long-running
executor that opened a connection this way on each pass kept one database descriptor (two
in WAL mode) per call until it hit the soft open-files limit. These tests turn the cyclic
collector off while they drive the per-pass paths, as a rarely collecting process would,
and require the descriptor count to stay flat.
"""

from __future__ import annotations

import gc
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest
from salad_campaign_fixture import SaladWorld  # noqa: F401

from tessera_control.campaign_salad_executor import StoreControl
from tessera_control.remote_execution import RemoteExecutionStore
from tessera_control.store import Forbidden, NotFound

ITERATIONS = 200
ALLOWED_GROWTH = 5


def _open_fds() -> int:
    return len(os.listdir("/proc/self/fd"))


def _db_handles(database: Path) -> int:
    count, name = 0, str(database)
    for entry in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink(f"/proc/self/fd/{entry}")
        except OSError:
            continue
        if target.startswith(name):
            count += 1
    return count


@contextmanager
def _no_cyclic_gc():
    gc.collect()
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()
        gc.collect()


pytestmark = pytest.mark.skipif(
    not Path("/proc/self/fd").is_dir(), reason="needs /proc/self/fd to count descriptors"
)


@pytest.fixture
def world(tmp_path):
    world = SaladWorld(tmp_path)
    world.to_route_started()
    return world


def _guardian_status(_state):
    return {"status": "running", "max_open_billable_frames": 4}


def _guardian_open_frames(_state):
    return 4, 4


def _drive(label, call, database):
    before_fds, before_db = _open_fds(), _db_handles(database)
    with _no_cyclic_gc():
        for _ in range(ITERATIONS):
            call()
        after_fds, after_db = _open_fds(), _db_handles(database)
    growth = (after_fds - before_fds, after_db - before_db)
    print(f"{label}: process fds {before_fds}->{after_fds}, db handles {before_db}->{after_db}")
    return growth


def test_a_deferred_pass_keeps_open_files_bounded(world):
    """The calls one deferred pass makes (``guardian_frame_limit`` deferral: capacity, frame
    limit and route reads, the deferral record, heartbeat and renewal), 200 times."""
    control = StoreControl(world.env.state, world.worker, _guardian_status, _guardian_open_frames)
    try:
        row = world.salad()
        route_id, attempt = row["route_id"], world.attempt()["id"]

        def one_pass():
            control.work()
            control.guardian_capacity(route_id)
            control.guardian_frame_limit(route_id)
            control.route(route_id)
            control.record_deferral(attempt, "guardian_frame_limit", {"open": 4, "limit": 4})
            control.heartbeat()
            control.renew(row["lease_id"], row["epoch"])

        fds, handles = _drive("deferred pass", one_pass, world.env.state / "tessera.sqlite3")
        assert fds <= ALLOWED_GROWTH and handles <= ALLOWED_GROWTH, (fds, handles)
    finally:
        control.close()


@pytest.mark.parametrize(
    "method",
    ["route", "guardian_stop", "guardian_capacity", "guardian_frame_limit", "guardian_final"],
)
def test_each_route_read_closes_its_connection(world, method):
    control = StoreControl(world.env.state, world.worker, _guardian_status, _guardian_open_frames)
    try:
        route_id = world.salad()["route_id"]
        call = getattr(control, method)
        fds, handles = _drive(method, lambda: call(route_id), world.env.state / "tessera.sqlite3")
        assert fds <= ALLOWED_GROWTH and handles <= ALLOWED_GROWTH, (fds, handles)
    finally:
        control.close()


def test_a_refused_route_read_closes_its_connection_too(world):
    """A read that raises (an unknown route) must not keep the connection either."""
    store = RemoteExecutionStore(world.env.state)

    def refused():
        with pytest.raises((NotFound, Forbidden)):
            store.get(world.worker, "route_missing")

    fds, handles = _drive("refused get", refused, world.env.state / "tessera.sqlite3")
    assert fds <= ALLOWED_GROWTH and handles <= ALLOWED_GROWTH, (fds, handles)


def test_a_fresh_store_per_read_is_bounded(world):
    """``trusted_importer`` and ``trusted_observer`` build a store per call and read the route."""
    route_id = world.salad()["route_id"]

    def read():
        RemoteExecutionStore(world.env.state).get(world.worker, route_id)

    fds, handles = _drive("fresh-store read", read, world.env.state / "tessera.sqlite3")
    assert fds <= ALLOWED_GROWTH and handles <= ALLOWED_GROWTH, (fds, handles)


def test_connected_closes_on_success_and_on_error_and_keeps_transaction_semantics(tmp_path):
    from tessera_control.store import _connected

    database = tmp_path / "t.sqlite3"
    with _connected(database) as db:
        db.execute("CREATE TABLE t (x INTEGER)")
        db.execute("BEGIN")
        db.execute("INSERT INTO t VALUES (1)")
    with pytest.raises(sqlite3.ProgrammingError):
        db.execute("SELECT 1")  # closed
    with pytest.raises(RuntimeError):
        with _connected(database) as db:
            db.execute("BEGIN")
            db.execute("INSERT INTO t VALUES (2)")
            raise RuntimeError("boom")
    with pytest.raises(sqlite3.ProgrammingError):
        db.execute("SELECT 1")
    with _connected(database) as db:
        assert [r[0] for r in db.execute("SELECT x FROM t")] == [1]  # committed, rolled back
