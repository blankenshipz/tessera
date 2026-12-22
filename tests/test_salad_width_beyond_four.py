"""ADR 0349: a Salad width above four needs WAL and one request count, and status shows it."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_deploy_config import executor_document, write
from test_status_cli import NOW, FakeTransport, _routes

from tessera_control import (
    campaign_providers,
    cli,
    exit_codes,
    maintenance_lock,
    operator_config_freshness,
    status_cli,
)
from tessera_control import campaign_salad_executor as executor_module
from tessera_control.campaign_salad_slots import width_below_control_refusal
from tessera_control.db_journal import (
    DATABASE_NAME,
    FINDING_WIDTH_NEEDS_WAL,
    JournalModeUnreadable,
    recorded_journal_mode,
    switch_journal_mode,
    width_needs_wal_refusal,
)
from tessera_control.route_width import effective_width, request_budget_report
from tessera_control.stage_watch_channel import SaladRouteWatch
from tessera_control.startup_checks import (
    WIDTH_KEYS,
    StartupCheck,
    check_all,
    journal_finding,
    request_budget_finding,
)
from tessera_control.store import initialize_state


def _database(state, mode):
    state.mkdir(mode=0o700, exist_ok=True)
    connection = sqlite3.connect(state / DATABASE_NAME)
    connection.execute(f"PRAGMA journal_mode={mode}")
    connection.execute("CREATE TABLE IF NOT EXISTS t (x)")
    connection.commit()
    connection.close()
    return state


def _reports(control=None, executor=None, guardian=None, sockets=("/run/g.sock", "/run/g.sock")):
    widths = {"serve": control, "salad-executor": executor, "salad-guardian": guardian}
    budget = {"salad-executor": sockets[0], "salad-guardian": sockets[1]}
    return [
        (
            program,
            {
                "widths": {WIDTH_KEYS[program]: width},
                **(request_budget_report(budget[program], width) if program in budget else {}),
            },
        )
        for program, width in widths.items()
        if width is not None
    ]


# -- write-ahead log above four ----------------------------------------------------------------


@pytest.mark.parametrize("level", ["control", "executor", "guardian"])
def test_any_width_above_four_fails_on_a_rollback_journal(tmp_path, level):
    state = _database(tmp_path / "s", "DELETE")
    finding = journal_finding(_reports(**{level: 5}), state)
    assert (finding.check_id, finding.status) == ("startup.width_journal_mode", "fail")
    assert finding.detail["finding"] == FINDING_WIDTH_NEEDS_WAL
    assert finding.detail["journal_mode"] == "delete"


def test_wal_passes_and_four_or_fewer_say_nothing(tmp_path):
    wal = _database(tmp_path / "w", "WAL")
    rollback = _database(tmp_path / "r", "DELETE")
    assert journal_finding(_reports(16, 16, 16), wal).status == "ok"
    assert journal_finding(_reports(4, 4, 4), rollback) is None
    assert journal_finding(_reports(), rollback) is None


def test_an_unreadable_journal_mode_warns_and_is_never_reported_good(tmp_path):
    for state in (None, tmp_path / "absent"):
        assert journal_finding(_reports(executor=8), state).status == "warn"


def _run_checks(tmp_path, mode, width, **kwargs):
    state = _database(tmp_path / mode, mode)

    def runner(argv, **options):
        report = {
            "schema": exit_codes.CONFIG_CHECK_SCHEMA,
            "program": "serve",
            "status": "ok",
            "notes": [],
            "widths": {"salad_max_concurrent_routes": width},
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(report), "")

    checks = [StartupCheck("serve", ("--state-dir", str(state)))]
    return {f.check_id: f.status for f in check_all(checks, runner=runner, **kwargs)}


def test_deploy_check_reads_the_state_directory_of_serve(tmp_path):
    check = "startup.width_journal_mode"
    assert _run_checks(tmp_path, "DELETE", 8)[check] == "fail"
    assert _run_checks(tmp_path, "WAL", 8)[check] == "ok"
    assert check not in _run_checks(tmp_path, "DELETE", 4)


def test_serve_refuses_through_its_existing_width_check(tmp_path, monkeypatch):
    # ``cli serve`` calls this check at ``--check-config`` and at a real start.
    rollback = _database(tmp_path / "r", "DELETE")
    provider = SimpleNamespace(route_width=5)
    monkeypatch.setattr(campaign_providers, "get_provider", lambda name: provider)
    assert width_below_control_refusal(rollback).startswith(FINDING_WIDTH_NEEDS_WAL)
    assert recorded_journal_mode(rollback) == "delete"  # asking changed nothing


def test_only_a_width_above_four_needs_wal(tmp_path):
    rollback = _database(tmp_path / "r", "DELETE")
    for width in (None, 1, 4):
        assert width_needs_wal_refusal(rollback, "w", width) is None
    assert width_needs_wal_refusal(rollback, "w", 5).startswith(FINDING_WIDTH_NEEDS_WAL)
    assert width_needs_wal_refusal(_database(tmp_path / "w", "WAL"), "w", 16) is None


@contextmanager
def _locked(state):
    """Another connection holds the rollback database exclusively, as a long commit does."""
    connection = sqlite3.connect(state / DATABASE_NAME, isolation_level=None)
    connection.execute("BEGIN EXCLUSIVE")
    try:
        yield
    finally:
        connection.close()


def test_an_absent_database_is_refused_only_above_four(tmp_path):
    # The services never create the database; ``tessera init`` does, on the rollback journal.
    assert width_needs_wal_refusal(tmp_path / "absent", "w", 4) is None
    refusal = width_needs_wal_refusal(tmp_path / "absent", "w", 5)
    assert refusal.startswith(FINDING_WIDTH_NEEDS_WAL) and "tessera init" in refusal
    assert not (tmp_path / "absent").exists()
    state = tmp_path / "fresh"
    initialize_state(state)
    assert "delete journal" in width_needs_wal_refusal(state, "w", 5)
    switch_journal_mode(state, "wal")
    assert width_needs_wal_refusal(state, "w", 5) is None


def test_a_locked_or_damaged_database_never_passes(tmp_path):
    state = _database(tmp_path / "r", "DELETE")
    with _locked(state):
        with pytest.raises(JournalModeUnreadable, match="database is locked"):
            width_needs_wal_refusal(state, "w", 5, wait_seconds=0.05)
        assert width_needs_wal_refusal(state, "w", 4, wait_seconds=0.05) is None
    (state / DATABASE_NAME).write_bytes(b"x" * 5000)
    with pytest.raises(JournalModeUnreadable, match="not a database"):
        width_needs_wal_refusal(state, "w", 5, wait_seconds=0.05)
    assert journal_finding(_reports(executor=8), state).status == "warn"


def test_a_short_lock_is_waited_out(tmp_path):
    state = _database(tmp_path / "r", "DELETE")
    connection = sqlite3.connect(
        state / DATABASE_NAME, isolation_level=None, check_same_thread=False
    )
    connection.execute("BEGIN EXCLUSIVE")
    release = threading.Timer(0.2, connection.close)
    release.start()
    refusal = width_needs_wal_refusal(state, "w", 5, wait_seconds=20)
    release.join()
    assert "delete journal" in refusal


def test_a_write_in_progress_does_not_hide_wal(tmp_path):
    state = _database(tmp_path / "w", "WAL")
    with _locked(state):
        assert width_needs_wal_refusal(state, "w", 5, wait_seconds=0.05) is None


@pytest.fixture
def short_wait(monkeypatch):
    monkeypatch.setitem(width_needs_wal_refusal.__kwdefaults__, "wait_seconds", 0.05)


@pytest.mark.parametrize("flag", ["--check-config", None])
@pytest.mark.parametrize("case", ["absent", "locked"])
def test_serve_does_not_start_wide_without_reading_wal(
    tmp_path, capsys, monkeypatch, short_wait, flag, case
):
    provider = SimpleNamespace(route_width=5)
    monkeypatch.setattr(campaign_providers, "get_provider", lambda name: provider)
    monkeypatch.setattr(cli, "create_app", lambda *a, **k: pytest.fail("must not start"))
    monkeypatch.setattr(cli.uvicorn, "run", lambda *a, **k: pytest.fail("must not start"))
    state = tmp_path / "s"
    arguments = ["serve", "--state-dir", str(state), "--port", "9", *([flag] if flag else [])]
    try:
        if case == "absent":
            state.mkdir(mode=0o700)
            assert cli.main(arguments) == exit_codes.CONFIG_REFUSED
        else:
            with _locked(_database(state, "DELETE")):
                # Not exit 2, which a supervisor would never restart.
                assert cli.main(arguments) == (exit_codes.RUNTIME_FAILURE if flag else 78)
    finally:
        operator_config_freshness.clear()
    assert FINDING_WIDTH_NEEDS_WAL in capsys.readouterr().err


@pytest.fixture
def wide_executor(tmp_path, monkeypatch):
    known = {"gpu-main": SimpleNamespace(custody_host="custody.example")}
    monkeypatch.setattr(
        executor_module, "load_profiles", lambda path: SimpleNamespace(get=known.get)
    )
    monkeypatch.setattr(executor_module, "build_executor", lambda c: pytest.fail("must not start"))
    document = dict(executor_document(tmp_path), max_concurrent_paid_routes=5)
    yield Path(document["state_dir"]), str(write(tmp_path, document))
    maintenance_lock._release_process_locks()


@pytest.mark.parametrize("flag", ["--check-config", "--once"])
def test_the_executor_does_not_start_wide_without_reading_wal(
    wide_executor, capsys, short_wait, flag
):
    state, path = wide_executor
    state.mkdir(mode=0o700, exist_ok=True)
    assert executor_module.main(["--config", path, flag]) == exit_codes.CONFIG_REFUSED
    assert "no control database" in capsys.readouterr().err
    with _locked(_database(state, "DELETE")):
        assert executor_module.main(["--config", path, flag]) == exit_codes.RUNTIME_FAILURE
    assert "database is locked" in capsys.readouterr().err


def test_a_wide_executor_start_yields_to_maintenance_before_it_opens_the_database(
    wide_executor, capsys, monkeypatch
):
    state, path = wide_executor
    _database(state, "DELETE")

    def busy(state_dir):
        raise maintenance_lock.MaintenanceBusy("maintenance is running")

    monkeypatch.setattr(maintenance_lock, "hold_shared_for_process", busy)
    assert executor_module.main(["--config", path, "--once"]) == exit_codes.RUNTIME_FAILURE
    assert FINDING_WIDTH_NEEDS_WAL not in capsys.readouterr().err


@pytest.mark.parametrize("flag", ["--check-config", "--once"])
def test_the_executor_refuses_a_wide_config_on_a_rollback_journal(
    tmp_path, capsys, monkeypatch, flag
):
    known = {"gpu-main": SimpleNamespace(custody_host="custody.example")}
    monkeypatch.setattr(
        executor_module, "load_profiles", lambda path: SimpleNamespace(get=known.get)
    )
    document = dict(executor_document(tmp_path), max_concurrent_paid_routes=5)
    _database(Path(document["state_dir"]), "DELETE")
    path = write(tmp_path, document)
    assert executor_module.main(["--config", str(path), flag]) == exit_codes.CONFIG_REFUSED
    assert FINDING_WIDTH_NEEDS_WAL in capsys.readouterr().err
    maintenance_lock._release_process_locks()
    if flag == "--check-config":
        _database(Path(document["state_dir"]), "WAL")
        assert executor_module.main(["--config", str(path), flag]) == exit_codes.OK
        report = json.loads(capsys.readouterr().out)
        assert report["request_budget"]["shared"] is True
        assert document["guardian_socket"] not in json.dumps(report)


# -- one request count -------------------------------------------------------------------------


def test_deploy_check_compares_the_request_ledger_of_both_sides():
    assert request_budget_finding(_reports(executor=8, guardian=8)).status == "ok"
    apart = _reports(executor=8, guardian=8, sockets=("/run/g.sock", "/run/other.sock"))
    assert request_budget_finding(apart).status == "fail"
    without = _reports(executor=8, guardian=8, sockets=("/run/g.sock", None))
    assert request_budget_finding(without).status == "fail"
    assert request_budget_finding(_reports(executor=8, guardian=4)) is None
    assert request_budget_finding(_reports(executor=4, guardian=4)) is None
    assert request_budget_report("/run/g.sock", 4) == {}


# -- one watcher per route ---------------------------------------------------------------------


class Runner:
    def __init__(self, tmp_path):
        self.tmp_path, self.active_operations, self.calls = tmp_path, (), []

    def signals_path(self, operation_id):
        return self.tmp_path / f"{operation_id}.json"

    def on_start_remote(self, info):
        self.active_operations += (info.operation_id,)

    def tick(self):
        self.calls.append(("tick", threading.current_thread().name))

    def on_end(self, operation_id):
        self.calls.append(("end", operation_id))

    def _forget(self, operation_id):
        self.calls.append(("_forget", operation_id))
        self.active_operations = tuple(o for o in self.active_operations if o != operation_id)

    def close(self):
        self.calls.append(("close",))
        self.active_operations = ()


def test_every_route_has_its_own_watcher_and_ending_one_leaves_the_others(tmp_path):
    runner = Runner(tmp_path)
    watch = SaladRouteWatch(runner, 60)
    operations = [digit * 32 for digit in "abc"]
    paths = [
        watch.begin(operation_id=o, lease_id="l", epoch=1, stage_key="s", deadline_seconds=9)
        for o in operations
    ]
    assert len(set(paths)) == 3 and None not in paths
    bodies = [watch.ticking() for _ in operations]
    for body in bodies:
        body.__enter__()
    ticker = watch._thread
    assert ticker.is_alive()
    bodies[1].__exit__(None, None, None)
    watch.end(operations[1])
    assert runner.active_operations == (operations[0], operations[2])
    assert ("_forget", operations[1]) in runner.calls and ("close",) not in runner.calls
    assert watch._thread is ticker and ticker.is_alive()  # one ticker for all routes
    for index in (0, 2):
        bodies[index].__exit__(None, None, None)
        watch.end(operations[index])
    assert not ticker.is_alive() and runner.active_operations == ()


# -- tessera status ----------------------------------------------------------------------------


def _view(limits):
    routes = _routes()
    routes["/projects/p1/salad-slots"][1]["providers"][0]["limits"] = limits
    return status_cli.build_view(status_cli.gather(FakeTransport(routes), "p1"), NOW)


def test_status_shows_the_three_caps_and_the_routes_that_can_run():
    view = _view({"control_width": 16, "executor": {"max": 8}, "guardian": {"max_open_frames": 12}})
    widths = view["slots"]["widths"]
    assert (widths["control"], widths["executor"], widths["guardian"]) == (16, 8, 12)
    assert widths["effective"] == 8 and widths["bound_by"] == ["executor"]
    assert widths["complete"] is True
    assert widths["line"].startswith("Cloud width: 8 at once (platform 16, cloud executor 8")


def test_an_unreported_cap_makes_the_width_an_upper_bound():
    widths = _view({"control_width": 3})["slots"]["widths"]
    assert widths["complete"] is False and widths["effective"] == 3
    assert "at most 3" in widths["line"] and "not reported" in widths["line"]
    assert _view({})["slots"]["widths"] is None


def test_an_unset_control_width_does_not_bind():
    report = effective_width(None, 6, 6)
    assert report["effective"] == 6 and report["bound_by"] == ["executor", "guardian"]
    assert report["complete"] is True
    assert effective_width(True, None, None)["effective"] is None
