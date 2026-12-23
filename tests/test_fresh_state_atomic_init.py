"""A first start that stops half way never leaves a database that reads as current."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys

import pytest

from tessera_control import cli, people, storage_refs, store
from tessera_control.deploy_stored_state import check_stored_state
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.recovery import _expected_tables, _table_shapes
from tessera_control.store import DATABASE_NAME, Store, initialize_state, migrate_state


class Crash(BaseException):
    """Not an ``Exception``: the process is gone, so no handler of the code under test runs."""


def _rows(state, sql):
    connection = sqlite3.connect(state / DATABASE_NAME)
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


def _assert_not_current(state):
    assert _rows(state, "SELECT * FROM schema_meta") == []
    with pytest.raises(ValueError, match="initialization did not finish"):
        Store(state)
    with pytest.raises(ValueError):  # no version to migrate from
        migrate_state(state)
    assert {finding.status for finding in check_stored_state(state)} == {"skipped"}
    # A second init does not take over the half-made directory either.
    with pytest.raises(ValueError, match="already exists"):
        initialize_state(state)


# One helper in the middle and the last one.
@pytest.mark.parametrize(
    ("module", "helper"),
    [(people, "create_people_schema"), (storage_refs, "create_platform_storage_schema")],
)
@pytest.mark.parametrize("error", [Crash, sqlite3.OperationalError])
def test_a_crash_while_creating_tables_leaves_no_version(
    tmp_path, monkeypatch, module, helper, error
):
    def stop(connection):
        raise error("synthetic")

    monkeypatch.setattr(module, helper, stop)
    state = tmp_path / "state"
    with pytest.raises(error):
        initialize_state(state)
    # The tables made before the crash are there: only the missing version tells.
    assert _rows(state, "SELECT count(*) FROM sqlite_master WHERE type='table'")[0][0] > 20
    _assert_not_current(state)


def test_a_crash_before_the_owner_is_committed_leaves_no_version(tmp_path, monkeypatch):
    record = store._record_schema_version

    def stop(connection):
        record(connection)
        assert connection.in_transaction  # the version and the owner are one commit
        raise Crash

    monkeypatch.setattr(store, "_record_schema_version", stop)
    state = tmp_path / "state"
    with pytest.raises(Crash):
        initialize_state(state)
    assert _rows(state, "SELECT * FROM principals") == []
    _assert_not_current(state)


def test_a_killed_process_leaves_no_version(tmp_path):
    state = tmp_path / "state"
    script = (
        "import os, sys, pathlib\n"
        "from tessera_control import people, store\n"
        "people.create_people_schema = lambda connection: os._exit(9)\n"
        "store.initialize_state(pathlib.Path(sys.argv[1]))\n"
    )
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, sys.path))}
    done = subprocess.run([sys.executable, "-c", script, str(state)], env=environment, timeout=60)
    assert done.returncode == 9
    _assert_not_current(state)


def test_a_normal_init_records_the_version_last_with_every_table(tmp_path, monkeypatch, capsys):
    record, seen = store._record_schema_version, []

    def last(connection):
        assert connection.execute("SELECT count(*) FROM schema_meta").fetchone()[0] == 0
        assert _table_shapes(connection) == _expected_tables()
        seen.append(connection.execute("SELECT count(*) FROM credentials").fetchone()[0])
        record(connection)

    monkeypatch.setattr(store, "_record_schema_version", last)
    state = tmp_path / "state"
    assert cli.main(["init", "--state-dir", str(state)]) == 0
    assert seen == [1]
    assert _rows(state, "SELECT * FROM schema_meta") == [(1, LATEST_SCHEMA_VERSION)]
    token = (state / "owner.header").read_text().strip().removeprefix("Authorization: Bearer ")
    assert Store(state).authenticate(token)["kind"] == "local_owner"
    assert migrate_state(state) == LATEST_SCHEMA_VERSION
    capsys.readouterr()
