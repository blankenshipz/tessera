"""The Trading operator CLI (``python -m tessera_trading.operator_cli``): read-only diagnostics.

One module fixture drives a real instance through the governed routes (created, enabled
``data_only``, switched to a synthetic locked plan, disabled) and copies its state directory
at each step; every test works on its own copy. Synthetic data only, no network or provider.
"""

from __future__ import annotations

import ast
import errno
import hashlib
import importlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from test_trading_standalone_instance import _dist_info
from trading_package import TRADING_SRC, insert_locked_trading_plan, install_trading, trading

from tessera_control import migrations, research_modules
from tessera_control.api import create_app
from tessera_control.approval_trust import DESKTOP_OWNER_LABEL
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.store import initialize_state

if str(TRADING_SRC) not in sys.path:
    sys.path.insert(0, str(TRADING_SRC))

from tessera_trading import operator_cli as cli  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
MODULE = "tessera.trading"
DATABASE = "tessera.sqlite3"
COMMANDS = ("status", "doctor", "readiness")
VERSIONS = {"tessera-trading": "1.2.3", "tessera-control": "4.5.6"}
INSTALL_IDS = [
    "python_version",
    "trading_package",
    "trading_data_files",
    "core_package",
    "module_discovery",
    "plugins_switch",
    "historicaldata_package",
    "securitymaster_package",
]
INSTANCE_IDS = [
    "state_dir",
    "database_file",
    "database_readable",
    "schema_version",
    "module_enabled",
    "module_activation",
    "config_mode",
]
STAGE_IDS = [
    "package_installed",
    "core_compatible",
    "instance_readable",
    "schema_current",
    "module_enabled",
    "plan_configured",
]
BASE_KEYS = [
    "command",
    "ok",
    "notice",
    "authorizes_live_trading",
    "state_dir_source",
    "counts",
    "checks",
]
EXTRA_KEYS = {
    "status": ["summary"],
    "doctor": [],
    "readiness": ["verdict", "stages", "blockers"],
}
CANARY = "synthetic-canary-value"


# -- fixtures and helpers -------------------------------------------------------------------


def _reset():
    research_modules.reset_modules()
    reset_metric_categories()


@pytest.fixture(autouse=True)
def _installed(monkeypatch):
    """Trading looks installed: a faked entry point and distribution metadata."""
    _reset()
    install_trading(monkeypatch)
    monkeypatch.setattr(cli, "_dist_version", VERSIONS.get)
    monkeypatch.delenv(cli.STATE_DIR_ENV, raising=False)
    monkeypatch.delenv("TESSERA_TRADING_PLUGINS", raising=False)
    yield
    _reset()


@pytest.fixture(scope="module")
def templates(tmp_path_factory):
    """State directories of one real instance at each step, and the locked plan's ref."""
    root = tmp_path_factory.mktemp("operator-cli")
    live = root / "live"
    paths = {}

    def keep(name):
        paths[name] = shutil.copytree(live, root / name)

    with pytest.MonkeyPatch.context() as patch:
        _reset()
        install_trading(patch)
        initialize_state(live)
        keep("fresh")
        client = TestClient(create_app(live), raise_server_exceptions=False)
        name, value = (live / "owner.header").read_text().strip().split(": ", 1)
        headers = {name: value, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}

        def post(path, key, body):
            reply = client.post(path, headers=headers | {"Idempotency-Key": key}, json=body)
            assert reply.status_code in (200, 201), reply.text
            return reply.json()

        def decide(action, config):
            body = {} if config is None else {"config": config}
            row = post(f"/modules/{MODULE}/{action}", f"propose-{action}", body)
            approval = {"expected_proposal_digest": row["proposal_digest"], "accept_impact": True}
            post(f"/modules/proposals/{row['id']}/approve", f"approve-{action}", approval)

        decide("enable", {"mode": "data_only"})
        keep("data_only")
        holdout = dict(trading().example_experiment()["sealed_holdout"])
        holdout.pop("snapshot")
        holdout["seal_waiver"] = "Synthetic test: nothing is sealed."
        ref = insert_locked_trading_plan(live / DATABASE, sealed_holdout=holdout)
        decide("configure", {"experiment_ref": ref})
        keep("locked")
        decide("disable", None)
        keep("disabled")
        _reset()
    return SimpleNamespace(paths=paths, ref=ref)


@pytest.fixture
def instance(templates, tmp_path):
    """``instance(name)``: a private copy of one template state directory."""
    return lambda name: shutil.copytree(templates.paths[name], tmp_path / f"{name}-instance")


@pytest.fixture
def run(capsys):
    """Run ``main`` in this process: ``(exit code, stdout)``; nothing may reach stderr."""

    def call(*argv):
        capsys.readouterr()
        code = cli.main([str(part) for part in argv])
        out, err = capsys.readouterr()
        assert err == ""
        return code, out

    return call


@pytest.fixture
def report(run):
    def call(command, state=None):
        argv = [command, "--json"] + ([] if state is None else ["--state-dir", state])
        code, out = run(*argv)
        parsed = json.loads(out)
        assert parsed["ok"] is (code == 0)
        return code, parsed

    return call


@pytest.fixture
def shell(tmp_path):
    """Run the module in a fresh interpreter with a real ``dist-info`` and a minimal
    environment (never the caller's)."""
    site = tmp_path / "site"
    site.mkdir()
    _dist_info(site)

    def call(*argv, env=None, args=("-m", "tessera_trading.operator_cli")):
        return subprocess.run(
            [sys.executable, *args, *[str(part) for part in argv]],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            env={
                "PYTHONPATH": os.pathsep.join(map(str, (site, ROOT / "src", TRADING_SRC))),
                "PYTHONDONTWRITEBYTECODE": "1",
                "PATH": "/usr/bin:/bin",
                "HOME": str(tmp_path),
                **(env or {}),
            },
            timeout=60,
        )

    return call


def _by_id(parsed):
    return {check["id"]: check for check in parsed["checks"]}


def _statuses(parsed):
    return {check["id"]: check["status"] for check in parsed["checks"]}


def _edit(state, sql, *args):
    connection = sqlite3.connect(state / DATABASE)
    try:
        connection.execute(sql, args)
        connection.commit()
    finally:
        connection.close()


def _snapshot(root):
    """Name, type/mode, size, mtime and content digest of the root and everything under it."""
    found = {}
    for path in [root, *sorted(root.rglob("*"))]:
        info = path.lstat()
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        found[str(path.relative_to(root))] = (
            info.st_mode,
            info.st_size,
            info.st_mtime_ns,
            digest,
        )
    return found


def _assert_hard_failure(report, state, failed, summary):
    """``failed`` is the one failed instance check; later ones are skipped; all exit 1."""
    for command in COMMANDS:
        code, parsed = report(command, state)
        assert code == 1, command
    checks = _by_id(parsed)
    position = INSTANCE_IDS.index(failed)
    assert [checks[i]["status"] for i in INSTANCE_IDS] == (
        ["ok"] * position + ["fail"] + ["skip"] * (len(INSTANCE_IDS) - position - 1)
    )
    assert summary in checks[failed]["summary"]
    assert checks[failed]["remediation"]
    assert parsed["verdict"] == "not_ready"


# -- contract with core ---------------------------------------------------------------------


def test_the_expected_schema_is_read_from_core(report, instance, monkeypatch):
    """Not a copy: when core's number moves, the diagnostics move with it."""
    state = instance("locked")
    current = migrations.LATEST_SCHEMA_VERSION
    code, readiness = report("readiness", state)
    assert code == 0 and _statuses(readiness)["schema_version"] == "ok"
    monkeypatch.setattr(migrations, "LATEST_SCHEMA_VERSION", current + 1)
    _, status = report("status", state)
    assert status["summary"]["expected_schema_version"] == current + 1
    check = _by_id(status)["schema_version"]
    assert check["status"] == "fail" and "tessera migrate" in check["remediation"]
    assert check["summary"] == f"database schema {current}, this release needs {current + 1}"


def test_a_core_that_cannot_name_its_schema_is_a_finding(report, run, instance, monkeypatch):
    """The database is still read and its version shown, but nothing is called current."""
    state = instance("locked")
    monkeypatch.setitem(sys.modules, "tessera_control.migrations", None)
    code, status = report("status", state)
    assert code == 0
    assert status["summary"]["schema_version"] == migrations.LATEST_SCHEMA_VERSION
    assert status["summary"]["expected_schema_version"] is None
    assert "expected_schema_version: unknown" in run("status", "--state-dir", state)[1]
    code, doctor = report("doctor", state)
    check = _by_id(doctor)["schema_version"]
    assert code == 1 and check["status"] == "fail" and "core cannot say" in check["summary"]
    code, readiness = report("readiness", state)
    assert code == 1 and "schema_current" in {b["stage"] for b in readiness["blockers"]}


# -- parser ---------------------------------------------------------------------------------


@pytest.mark.parametrize("argv", [["--help"], *[[command, "--help"] for command in COMMANDS]])
def test_help_exits_zero(argv, capsys):
    with pytest.raises(SystemExit) as stopped:
        cli.main(argv)
    assert stopped.value.code == 0
    assert "--state-dir" in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--json"],
        ["trade"],
        ["status", "--live"],
        ["status", "extra"],
        ["status", "--state-dir"],
        ["status", "--state-dir", ""],
        ["--state-dir", "", "status"],
    ],
)
def test_usage_errors_exit_two(argv, capsys):
    with pytest.raises(SystemExit) as stopped:
        cli.main(argv)
    assert stopped.value.code == 2
    out, err = capsys.readouterr()
    assert out == "" and "usage:" in err


@pytest.mark.parametrize("command", COMMANDS)
def test_options_are_accepted_before_or_after_the_command(command, run, tmp_path):
    missing = tmp_path / "missing"
    after = run(command, "--json", "--state-dir", missing)
    assert run("--json", "--state-dir", missing, command) == after
    assert run("--json", command, "--state-dir", missing) == after
    parsed = json.loads(after[1])
    assert parsed["state_dir_source"] == "flag"
    assert _statuses(parsed)["state_dir"] == "fail"


# -- report shape ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", COMMANDS)
def test_json_has_stable_keys_and_a_fixed_check_order(command, report, instance):
    for state in (None, instance("locked")):
        _, parsed = report(command, state)
        assert list(parsed) == BASE_KEYS + EXTRA_KEYS[command]
        assert parsed["command"] == command
        assert parsed["authorizes_live_trading"] is False
        assert "authorizes nothing live" in parsed["notice"]
        assert [check["id"] for check in parsed["checks"]] == INSTALL_IDS + INSTANCE_IDS
        assert len(parsed["checks"]) == 15
        assert list(parsed["counts"]) == ["ok", "warn", "fail", "skip"]
        assert sum(parsed["counts"].values()) == 15
        for check in parsed["checks"]:
            assert list(check) == ["id", "status", "summary", "remediation"]
            assert parsed["counts"][check["status"]] > 0
            assert (check["remediation"] is None) is (check["status"] == "ok")
        if command == "status":
            assert list(parsed["summary"]) == [
                "trading_version",
                "core_version",
                "plugins_switched_off",
                "schema_version",
                "expected_schema_version",
                "module_state",
                "config_mode",
            ]
        if command == "readiness":
            assert [stage["id"] for stage in parsed["stages"]] == STAGE_IDS


def test_text_output_of_each_command(run, instance):
    state = instance("data_only")
    for command in COMMANDS:
        _, out = run(command, "--state-dir", state)
        assert out.startswith(f"tessera trading operator {command}\n{cli.NOTICE}\n")
        assert out.splitlines()[-1].startswith("checks: ")
        assert "[warn] config_mode: " in out and "    fix: Lock a plan" in out
    _, status = run("status", "--state-dir", state)
    assert "module_state: enabled" in status and "config_mode: data_only" in status
    assert "plugins_switched_off: no" in status and "[ok]" not in status
    _, doctor = run("doctor", "--state-dir", state)
    assert sum(line.startswith("[") for line in doctor.splitlines()) == 15
    _, readiness = run("readiness", "--state-dir", state)
    assert "verdict: not_ready" in readiness and "blockers:" in readiness
    assert "[blocked] plan_configured" in readiness
    assert "[ready] module_enabled" in readiness


# -- where the state directory comes from ---------------------------------------------------


def test_without_a_state_directory_the_instance_checks_are_skipped(report, monkeypatch, instance):
    monkeypatch.chdir(instance("locked"))  # the current directory is never assumed
    for command, expected in (("status", 0), ("doctor", 0), ("readiness", 1)):
        code, parsed = report(command)
        assert code == expected
        assert parsed["state_dir_source"] is None
        for check_id in INSTANCE_IDS:
            check = _by_id(parsed)[check_id]
            assert check["status"] == "skip"
            assert "--state-dir" in check["remediation"]
            assert cli.STATE_DIR_ENV in check["remediation"]
    assert parsed["verdict"] == "not_ready"


def test_the_environment_names_the_state_directory_and_the_flag_wins(
    report, monkeypatch, instance, tmp_path
):
    state = instance("locked")
    monkeypatch.setenv(cli.STATE_DIR_ENV, str(state))
    code, parsed = report("readiness")
    assert (code, parsed["state_dir_source"]) == (0, "environment")
    code, parsed = report("status", tmp_path / "missing")
    assert (code, parsed["state_dir_source"]) == (1, "flag")
    monkeypatch.setenv(cli.STATE_DIR_ENV, str(tmp_path / "missing"))
    code, parsed = report("status")
    assert (code, parsed["state_dir_source"]) == (1, "environment")
    code, parsed = report("readiness", state)
    assert (code, parsed["state_dir_source"]) == (0, "flag")
    monkeypatch.setenv(cli.STATE_DIR_ENV, "")
    assert report("status")[1]["state_dir_source"] is None


# -- governed instance states ---------------------------------------------------------------


def test_a_fresh_instance_is_readable_but_not_ready(report, instance):
    state = instance("fresh")
    code, status = report("status", state)
    assert code == 0
    assert status["summary"] == {
        "trading_version": "1.2.3",
        "core_version": "4.5.6",
        "plugins_switched_off": False,
        "schema_version": migrations.LATEST_SCHEMA_VERSION,
        "expected_schema_version": migrations.LATEST_SCHEMA_VERSION,
        "module_state": "not_configured",
        "config_mode": "none",
    }
    code, doctor = report("doctor", state)
    assert code == 0
    statuses = _statuses(doctor)
    assert [statuses[i] for i in INSTANCE_IDS] == ["ok"] * 4 + ["warn", "skip", "skip"]
    assert "tessera modules approve" in _by_id(doctor)["module_enabled"]["remediation"]
    code, readiness = report("readiness", state)
    assert code == 1 and readiness["verdict"] == "not_ready"
    assert {b["stage"] for b in readiness["blockers"]} == {"module_enabled", "plan_configured"}


def test_a_locked_plan_is_ready_for_dry_run(report, instance):
    state = instance("locked")
    code, readiness = report("readiness", state)
    assert code == 0, readiness["blockers"]
    assert readiness["verdict"] == "ready_for_dry_run"
    assert readiness["blockers"] == [] and all(s["ready"] for s in readiness["stages"])
    assert readiness["authorizes_live_trading"] is False
    code, status = report("status", state)
    assert code == 0
    assert status["summary"]["module_state"] == "enabled"
    assert status["summary"]["config_mode"] == "locked_plan_ref"
    code, doctor = report("doctor", state)
    assert code == 0 and doctor["counts"]["warn"] == doctor["counts"]["fail"] == 0


def test_data_only_warns_and_blocks_only_the_plan_stage(report, instance):
    state = instance("data_only")
    code, doctor = report("doctor", state)
    assert code == 0
    assert _statuses(doctor)["config_mode"] == "warn"
    assert _statuses(doctor)["module_activation"] == "ok"
    code, readiness = report("readiness", state)
    assert code == 1
    assert [(b["stage"], b["id"]) for b in readiness["blockers"]] == [
        ("plan_configured", "config_mode")
    ]


def test_a_disabled_module(report, instance):
    state = instance("disabled")
    code, status = report("status", state)
    assert code == 0 and status["summary"]["module_state"] == "disabled"
    assert status["summary"]["config_mode"] == "unknown"
    code, doctor = report("doctor", state)
    assert code == 0 and "disabled" in _by_id(doctor)["module_enabled"]["summary"]
    assert _statuses(doctor)["module_enabled"] == "warn"
    assert report("readiness", state)[0] == 1


@pytest.mark.parametrize(
    ("step", "hint"), [(-1, "tessera migrate"), (1, "do not downgrade")], ids=["older", "newer"]
)
def test_a_schema_mismatch_fails_with_a_hint(report, instance, step, hint):
    state = instance("locked")
    version = migrations.LATEST_SCHEMA_VERSION + step
    _edit(state, "UPDATE schema_meta SET schema_version = ? WHERE singleton = 1", version)
    code, status = report("status", state)
    assert code == 0 and status["summary"]["schema_version"] == version
    code, doctor = report("doctor", state)
    check = _by_id(doctor)["schema_version"]
    assert code == 1 and check["status"] == "fail"
    assert str(version) in check["summary"] and hint in check["remediation"]
    code, readiness = report("readiness", state)
    assert code == 1
    assert "schema_current" in {b["stage"] for b in readiness["blockers"]}


def test_an_approved_digest_that_is_not_the_installed_one(report, instance):
    state = instance("locked")
    _edit(state, "UPDATE research_module_state SET module_digest = ?", "0" * 64)
    code, doctor = report("doctor", state)
    check = _by_id(doctor)["module_activation"]
    assert code == 1 and check["status"] == "fail"
    assert "(digest_mismatch)" in check["summary"]
    assert f"POST /modules/{MODULE}/configure" in check["remediation"]


@pytest.mark.parametrize(
    ("config", "mode"),
    [
        ("{}", "none"),
        ("null", "none"),
        ("{not json", "invalid"),
        (json.dumps({"mode": CANARY}), "invalid"),
        (json.dumps({"experiment_ref": CANARY}), "invalid"),
        (json.dumps([CANARY]), "invalid"),
    ],
)
def test_an_unusable_config_fails_without_being_shown(report, run, instance, config, mode):
    state = instance("locked")
    _edit(state, "UPDATE research_module_state SET config_json = ?", config)
    code, status = report("status", state)
    assert code == 0 and status["summary"]["config_mode"] == mode
    code, doctor = report("doctor", state)
    assert code == 1
    assert _statuses(doctor)["config_mode"] == "fail"
    assert _statuses(doctor)["module_activation"] == "fail"
    for command in COMMANDS:
        assert CANARY not in run(command, "--state-dir", state)[1]
        assert CANARY not in run(command, "--json", "--state-dir", state)[1]


# -- unreadable instances -------------------------------------------------------------------


def test_a_missing_state_directory(report, tmp_path):
    state = tmp_path / "missing"
    _assert_hard_failure(report, state, "state_dir", "does not exist")
    assert not state.exists()


def test_a_state_directory_that_is_a_file(report, tmp_path):
    state = tmp_path / "file"
    state.write_text("not a directory")
    _assert_hard_failure(report, state, "state_dir", "is not a directory")


def test_a_missing_database_is_reported_and_not_created(report, tmp_path):
    state = tmp_path / "empty"
    state.mkdir()
    _assert_hard_failure(report, state, "database_file", "does not exist")
    assert list(state.iterdir()) == []


def test_a_database_that_is_a_directory(report, tmp_path):
    (tmp_path / "state" / DATABASE).mkdir(parents=True)
    _assert_hard_failure(report, tmp_path / "state", "database_file", "is not a regular file")


@pytest.mark.parametrize(
    ("content", "summary"),
    [
        (CANARY.encode() * 500, "is not a SQLite database"),
        (b"SQLite format 3\x00" + b"\xff" * 8192, "corrupt or is not a SQLite database"),
    ],
    ids=["text", "bad-header"],
)
def test_a_file_that_is_not_a_database(report, tmp_path, content, summary):
    state = tmp_path / "state"
    state.mkdir()
    (state / DATABASE).write_bytes(content)
    before = _snapshot(state)
    _assert_hard_failure(report, state, "database_readable", summary)
    assert _snapshot(state) == before


def test_a_truncated_database_is_corrupt(report, instance):
    state = instance("locked")
    with open(state / DATABASE, "r+b") as handle:
        handle.truncate(8192)
    before = _snapshot(state)
    _assert_hard_failure(report, state, "database_readable", "corrupt")
    assert _snapshot(state) == before


def test_an_empty_database_file_has_no_tessera_schema(report, tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / DATABASE).touch()
    code, status = report("status", state)
    assert code == 0 and status["summary"]["schema_version"] is None
    code, doctor = report("doctor", state)
    assert code == 1
    statuses = _statuses(doctor)
    assert (statuses["database_readable"], statuses["schema_version"]) == ("ok", "fail")
    assert statuses["module_enabled"] == "fail"
    assert (state / DATABASE).stat().st_size == 0


def test_a_foreign_schema_table_is_not_a_tessera_schema(report, tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    _edit(state, "CREATE TABLE schema_meta (name TEXT)")
    checks = _by_id(report("doctor", state)[1])
    assert checks["database_readable"]["status"] == "ok"
    assert checks["schema_version"]["status"] == "fail"
    assert "records no Tessera schema" in checks["schema_version"]["summary"]


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root ignores file permissions"
)
def test_permission_denied(report, instance):
    state = instance("locked")
    (state / DATABASE).chmod(0)
    _assert_hard_failure(report, state, "database_readable", "(PermissionError)")
    state.chmod(0)
    try:
        _assert_hard_failure(report, state, "database_file", "(PermissionError)")
    finally:
        state.chmod(0o700)


def test_a_locked_database(report, instance, monkeypatch):
    monkeypatch.setattr(cli, "SQLITE_TIMEOUT_SECONDS", 0.01)
    state = instance("locked")
    holder = sqlite3.connect(state / DATABASE, isolation_level=None)
    try:
        holder.execute("BEGIN EXCLUSIVE")
        _assert_hard_failure(report, state, "database_readable", "locked by another process")
        holder.execute("ROLLBACK")
    finally:
        holder.close()
    assert report("readiness", state)[0] == 0


# -- read-only guarantee --------------------------------------------------------------------


def _run_all(run, state):
    return {
        (command, form): run(command, *form, "--state-dir", state)
        for command in COMMANDS
        for form in ((), ("--json",))
    }


@pytest.mark.parametrize("name", ["fresh", "data_only", "locked", "disabled"])
def test_no_command_changes_the_state_directory(run, instance, name):
    state = instance(name)
    before = _snapshot(state)
    _run_all(run, state)
    assert _snapshot(state) == before
    assert not [n for n in before if n.endswith(("-wal", "-shm", "-journal"))]


def test_the_connection_refuses_writes(instance):
    with cli._open_read_only(instance("locked") / DATABASE) as connection:
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("UPDATE schema_meta SET schema_version = 1")
        connection.execute("PRAGMA query_only = OFF")  # mode=ro holds by itself
        with pytest.raises(sqlite3.OperationalError):
            connection.execute("UPDATE schema_meta SET schema_version = 1")


def test_a_closed_write_ahead_log_database_gets_no_sidecars(run, instance):
    state = instance("locked")
    _edit(state, "PRAGMA journal_mode = WAL")
    before = _snapshot(state)
    assert f"{DATABASE}-wal" not in before
    results = _run_all(run, state)
    assert results["readiness", ("--json",)][0] == 0
    assert _snapshot(state) == before


# Commits one change that stays in the log, says so, and waits for a line on stdin. It then
# exits without closing the connection, so the log is left behind.
WAL_WRITER = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute("PRAGMA journal_mode = WAL")
db.execute("PRAGMA wal_autocheckpoint = 0")
db.execute("UPDATE schema_meta SET schema_version = schema_version + 1")
print("ready", flush=True)
sys.stdin.readline()
os._exit(0)
"""


def test_a_live_or_crashed_write_ahead_log_is_left_as_it_is(run, report, instance):
    state = instance("locked")
    # A separate process: readers in the writer's own process share its -shm mapping.
    writer = subprocess.Popen(
        [sys.executable, "-c", WAL_WRITER, str(state / DATABASE)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert writer.stdout.readline() == "ready\n"
        before = _snapshot(state)
        assert {f"{DATABASE}-wal", f"{DATABASE}-shm"} <= set(before)
        _run_all(run, state)
        summary = report("status", state)[1]["summary"]
        assert (
            summary["schema_version"] == migrations.LATEST_SCHEMA_VERSION + 1
        )  # read from the log
        assert _snapshot(state) == before
    finally:
        writer.communicate("\n", timeout=30)
    # Crashed, no live writer, both side files: still readable, still untouched.
    before = _snapshot(state)
    assert {f"{DATABASE}-wal", f"{DATABASE}-shm"} <= set(before)
    _run_all(run, state)
    summary = report("status", state)[1]["summary"]
    assert summary["schema_version"] == migrations.LATEST_SCHEMA_VERSION + 1
    assert _snapshot(state) == before
    (state / f"{DATABASE}-shm").unlink()
    before = _snapshot(state)
    _assert_hard_failure(report, state, "database_readable", "not closed cleanly")
    assert _snapshot(state) == before


def _wal_instance(instance):
    """A cleanly closed write-ahead-log instance: no side files."""
    state = instance("locked")
    _edit(state, "PRAGMA journal_mode = WAL")
    assert not list(state.glob(f"{DATABASE}-*"))
    return state


def test_a_side_file_uri_without_side_files_creates_nothing(report, instance, monkeypatch):
    """SQLite itself would create an empty ``-wal`` for this URI, then fail."""
    state = _wal_instance(instance)
    monkeypatch.setattr(
        cli, "_database_uri", lambda real, header: f"{Path(real).as_uri()}?mode=ro&readonly_shm=1"
    )
    before = _snapshot(state)
    _assert_hard_failure(report, state, "database_readable", "side files changed")
    assert _snapshot(state) == before


def test_side_files_that_vanish_before_the_open_are_looked_at_again(report, instance, monkeypatch):
    state = _wal_instance(instance)
    before = _snapshot(state)
    real_check, answers = cli._has_side_files, [True]  # there at first, gone when checked again
    monkeypatch.setattr(
        cli, "_has_side_files", lambda real: answers.pop() if answers else real_check(real)
    )
    assert report("readiness", state)[0] == 0
    assert answers == [] and _snapshot(state) == before


def test_a_journal_mode_switch_before_the_open_creates_nothing(report, instance, monkeypatch):
    state = _wal_instance(instance)
    before = _snapshot(state)
    real_uri, forced = cli._database_uri, ["?mode=ro"]  # chosen for the old, rollback mode
    monkeypatch.setattr(
        cli,
        "_database_uri",
        lambda real, header: (
            Path(real).as_uri() + forced.pop() if forced else real_uri(real, header)
        ),
    )
    assert report("readiness", state)[0] == 0
    assert forced == [] and _snapshot(state) == before


# Holds the database open with side files present, and closes it cleanly on a line on stdin.
WAL_CLOSER = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute("UPDATE schema_meta SET schema_version = schema_version")
print("ready", flush=True)
sys.stdin.readline()
db.close()
"""


@pytest.mark.skipif(cli.fcntl is None, reason="needs POSIX file locks")
def test_a_control_plane_that_closes_during_the_open_keeps_its_side_files(instance):
    state = _wal_instance(instance)
    closer = subprocess.Popen(
        [sys.executable, "-c", WAL_CLOSER, str(state / DATABASE)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert closer.stdout.readline() == "ready\n"
        before = _snapshot(state)
        assert {f"{DATABASE}-wal", f"{DATABASE}-shm"} <= set(before)
        with cli._open_read_only(state / DATABASE) as connection:
            # The open read transaction holds the shared lock, before any query of the tool.
            closer.communicate("\n", timeout=30)
            assert closer.returncode == 0
            assert set(_snapshot(state)) == set(before)
            assert cli._schema_version(connection) == migrations.LATEST_SCHEMA_VERSION
        assert set(_snapshot(state)) == set(before)
    finally:
        closer.kill()
        closer.wait(timeout=30)


# Tries once, without waiting, to turn on write-ahead logging.
WAL_SWITCH = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], timeout=0, isolation_level=None)
try:
    print(db.execute("PRAGMA journal_mode = WAL").fetchone()[0])
except sqlite3.OperationalError as error:
    print(error.sqlite_errorname)
db.close()
"""


def test_a_journal_mode_switch_between_two_statements_is_kept_out(instance):
    state = instance("locked")

    def switch():
        argv = [sys.executable, "-c", WAL_SWITCH, str(state / DATABASE)]
        return subprocess.run(argv, capture_output=True, text=True, timeout=30).stdout.strip()

    before = _snapshot(state)
    with cli._open_read_only(state / DATABASE) as connection:
        assert cli._schema_version(connection) == migrations.LATEST_SCHEMA_VERSION
        assert switch() == "SQLITE_BUSY"
        assert cli._has_table(connection, "research_module_state")
        assert _snapshot(state) == before
    assert _snapshot(state) == before
    assert switch() == "wal"  # nothing but the read kept it out


# Holds an uncommitted change, and commits it on a line on stdin.
ROLLBACK_WRITER = """
import sqlite3, sys
db = sqlite3.connect(sys.argv[1], timeout=30, isolation_level=None)
db.execute("BEGIN IMMEDIATE")
db.execute("UPDATE schema_meta SET schema_version = schema_version + 1")
print("ready", flush=True)
sys.stdin.readline()
db.execute("COMMIT")
print("committed", flush=True)
"""


@pytest.mark.skipif(cli.fcntl is None, reason="needs POSIX file locks")
def test_a_commit_during_the_open_does_not_stall_either_side(instance, monkeypatch):
    monkeypatch.setattr(cli, "SQLITE_TIMEOUT_SECONDS", 10.0)  # a stall would last this long
    state = instance("locked")
    writer = subprocess.Popen(
        [sys.executable, "-c", ROLLBACK_WRITER, str(state / DATABASE)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    real_lock, blocked_at = cli._lock_shared, []

    def commit_once_locked(handle, *args):
        real_lock(handle, *args)
        if blocked_at:
            return
        writer.stdin.write("\n")
        writer.stdin.flush()
        # The writer now takes SQLite's PENDING byte and waits for the lock held here.
        shared, pending = cli.fcntl.LOCK_SH | cli.fcntl.LOCK_NB, 0x40000000
        give_up = time.monotonic() + 30
        while time.monotonic() < give_up:
            try:
                cli.fcntl.lockf(handle, shared, 1, pending)
            except (BlockingIOError, PermissionError):
                blocked_at.append(time.monotonic())
                return
            cli.fcntl.lockf(handle, cli.fcntl.LOCK_UN, 1, pending)
            time.sleep(0.005)
        raise AssertionError("the writer never reached its commit")

    monkeypatch.setattr(cli, "_lock_shared", commit_once_locked)
    try:
        assert writer.stdout.readline() == "ready\n"
        with cli._open_read_only(state / DATABASE) as connection:
            version = cli._schema_version(connection)
        elapsed = time.monotonic() - blocked_at[0]
        assert version == migrations.LATEST_SCHEMA_VERSION + 1  # the commit went first
        assert writer.communicate(timeout=30)[0] == "committed\n"
        assert writer.returncode == 0
        assert elapsed < 5
    finally:
        writer.kill()
        writer.wait(timeout=30)


@pytest.mark.skipif(cli.fcntl is None, reason="needs POSIX file locks")
def test_a_filesystem_without_locks_is_named(report, instance, monkeypatch):
    def refuse(*args):
        raise OSError(errno.ENOLCK, CANARY)

    monkeypatch.setattr(cli.fcntl, "lockf", refuse)
    _assert_hard_failure(
        report, instance("locked"), "database_readable", "file locking is unavailable"
    )


def _sqlite_error(code, kind=sqlite3.OperationalError):
    error = kind("synthetic")
    error.sqlite_errorcode = code
    return error


def _corrupt_error():
    return _sqlite_error(sqlite3.SQLITE_CORRUPT, sqlite3.DatabaseError)


@pytest.mark.parametrize("failures", [1, 2])
def test_corruption_in_a_lock_free_read_is_read_once_more(report, instance, monkeypatch, failures):
    state = _wal_instance(instance)
    before = _snapshot(state)
    real, calls = cli._schema_version, []

    def torn(connection):
        calls.append(1)
        if len(calls) <= failures:
            raise _corrupt_error()
        return real(connection)

    monkeypatch.setattr(cli, "_schema_version", torn)
    code, parsed = report("readiness", state)
    assert len(calls) == 2
    assert _snapshot(state) == before
    if failures == 1:
        assert code == 0
    else:
        check = _by_id(parsed)["database_readable"]
        assert (code, check["status"]) == (1, "fail")
        assert check["remediation"] == (
            "Run again with the control plane stopped; if it persists, restore a verified backup."
        )


def test_corruption_under_a_lock_is_not_retried(report, instance, monkeypatch):
    calls = []

    def corrupt(connection):
        calls.append(1)
        raise _corrupt_error()

    monkeypatch.setattr(cli, "_schema_version", corrupt)
    code, parsed = report("status", instance("locked"))
    assert (code, len(calls)) == (1, 1)
    assert "corrupt" in _by_id(parsed)["database_readable"]["summary"]


def test_corruption_met_by_the_module_hook_is_about_the_database(report, instance, monkeypatch):
    calls = []

    def torn(*args):
        calls.append(1)
        if len(calls) == 1:
            raise _corrupt_error()

    monkeypatch.setattr(research_modules, "activation_problem", torn)
    assert report("readiness", _wal_instance(instance))[0] == 0
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("code", "summary"),
    [
        (sqlite3.SQLITE_BUSY_SNAPSHOT, "locked by another process"),
        (sqlite3.SQLITE_IOERR_READ, "cannot be read"),
    ],
    ids=["busy", "io"],
)
def test_storage_trouble_in_the_module_hook_is_about_the_database(
    report, instance, monkeypatch, code, summary
):
    def fail(*args):
        raise _sqlite_error(code)

    monkeypatch.setattr(research_modules, "activation_problem", fail)
    _assert_hard_failure(report, instance("locked"), "database_readable", summary)


@pytest.mark.parametrize(
    "error", [_sqlite_error(sqlite3.SQLITE_ERROR), sqlite3.ProgrammingError("synthetic")]
)
def test_a_bad_statement_in_the_module_hook_is_about_the_module(
    report, instance, monkeypatch, error
):
    def fail(*args):
        raise error

    monkeypatch.setattr(research_modules, "activation_problem", fail)
    checks = _by_id(report("doctor", instance("locked"))[1])
    assert checks["database_readable"]["status"] == "ok"
    assert "(check_failed_" in checks["module_activation"]["summary"]


def test_the_tool_imports_only_the_standard_library_and_three_core_modules():
    """No network or process module; core is imported only inside a function."""
    tree = ast.parse(Path(cli.__file__).read_text(encoding="utf-8"))
    lazy = {
        id(node)
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef)
        for node in ast.walk(function)
    }
    found = {True: set(), False: set()}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found[id(node) in lazy].update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            found[id(node) in lazy].add(node.module)
    assert found[False] == {
        "__future__",
        "argparse",
        "collections.abc",
        "contextlib",
        "dataclasses",
        "fcntl",
        "importlib",
        "importlib.metadata",
        "json",
        "os",
        "pathlib",
        "re",
        "sqlite3",
        "stat",
        "sys",
        "time",
        "typing",
    }
    assert found[True] == {
        "tessera_control.migrations",
        "tessera_control.research_modules",
        "tessera_control.trading_plugins",
    }


# -- output hygiene -------------------------------------------------------------------------


def test_output_never_holds_paths_config_or_environment_values(
    run, instance, templates, monkeypatch, tmp_path
):
    broken = instance("disabled")
    (broken / DATABASE).write_bytes(CANARY.encode() * 100)
    refused = instance("data_only")
    unknown = f"rexp_{'0' * 32}@{'1' * 64}"  # well formed, names no plan
    _edit(
        refused,
        "UPDATE research_module_state SET config_json = ?",
        json.dumps({"experiment_ref": unknown}),
    )
    locked = instance("locked")
    token = (locked / "owner.header").read_text().strip().rsplit(" ", 1)[1]
    experiment_id, digest = templates.ref.split("@")
    monkeypatch.setenv("TESSERA_SYNTHETIC_SETTING", CANARY)
    monkeypatch.setenv(cli.STATE_DIR_ENV, str(tmp_path / "from-environment"))
    outputs = [run(command, *form)[1] for command in COMMANDS for form in ((), ("--json",))]
    for state in (locked, refused, broken, tmp_path / "missing"):
        outputs += [out for _, out in _run_all(run, state).values()]
    forbidden = (
        str(tmp_path),
        "from-environment",
        "-instance",
        experiment_id,
        digest,
        *unknown.split("@"),
        token,
        CANARY,
        "seal_waiver",
    )
    for out in outputs:
        assert [text for text in forbidden if text in out] == []


# -- broken installations -------------------------------------------------------------------


def test_a_bare_source_path_is_not_an_installation(report, instance, monkeypatch):
    monkeypatch.setattr(cli, "_dist_version", lambda name: None)
    state = instance("locked")
    code, doctor = report("doctor", state)
    assert code == 0
    assert _statuses(doctor)["trading_package"] == _statuses(doctor)["core_package"] == "warn"
    code, readiness = report("readiness", state)
    assert code == 1
    assert {b["id"] for b in readiness["blockers"]} == {"trading_package", "core_package"}


def test_an_undiscovered_module_fails_and_skips_activation(report, instance, monkeypatch):
    monkeypatch.setattr(research_modules, "_entry_points", lambda group: [])
    code, doctor = report("doctor", instance("locked"))
    assert code == 1
    assert _statuses(doctor)["module_discovery"] == "fail"
    assert _statuses(doctor)["module_activation"] == "skip"


def test_core_that_cannot_be_imported_is_a_finding(report, monkeypatch):
    for name in ("research_modules", "trading_plugins"):
        monkeypatch.delattr(importlib.import_module("tessera_control"), name, raising=False)
        monkeypatch.setitem(sys.modules, f"tessera_control.{name}", None)
    code, doctor = report("doctor")
    assert code == 1
    assert _statuses(doctor)["module_discovery"] == "fail"
    assert _statuses(doctor)["plugins_switch"] == "skip"


def test_plugins_switched_off_blocks_readiness(report, instance, monkeypatch):
    monkeypatch.setenv("TESSERA_TRADING_PLUGINS", "off")
    state = instance("locked")
    code, status = report("status", state)
    assert code == 0 and status["summary"]["plugins_switched_off"] is True
    code, readiness = report("readiness", state)
    assert code == 1
    assert "plugins_switch" in {b["id"] for b in readiness["blockers"]}


def test_an_old_python_and_bad_data_files_fail(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "MIN_PYTHON", (99, 0))
    assert cli._python_check().status == "fail"
    (tmp_path / cli.DATA_FILES[0]).write_text("{")
    check = cli._data_files_check(tmp_path)
    assert check.status == "fail"
    assert all(name in check.summary for name in cli.DATA_FILES)


# -- subprocess smoke -----------------------------------------------------------------------


@pytest.mark.parametrize("command", COMMANDS)
def test_smoke_in_a_fresh_interpreter(command, shell, instance):
    """Real metadata and entry-point discovery, nothing patched."""
    state = instance("locked")
    before = _snapshot(state)
    text = shell(command, "--state-dir", state)
    assert (text.returncode, text.stderr) == (0, "")
    assert text.stdout.startswith(f"tessera trading operator {command}\n")
    result = shell(command, "--json", env={cli.STATE_DIR_ENV: str(state)})
    assert (result.returncode, result.stderr) == (0, "")
    parsed = json.loads(result.stdout)
    assert list(parsed) == BASE_KEYS + EXTRA_KEYS[command]
    assert parsed["state_dir_source"] == "environment"
    assert [check["id"] for check in parsed["checks"]] == INSTALL_IDS + INSTANCE_IDS
    assert parsed["counts"]["warn"] == parsed["counts"]["fail"] == 0
    assert _snapshot(state) == before


def test_expected_problems_print_no_traceback(shell, tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / DATABASE).write_bytes(b"not a database")
    for argv, expected in (
        (["status", "--state-dir", tmp_path / "missing"], 1),
        (["doctor", "--state-dir", state], 1),
        (["readiness"], 1),
    ):
        result = shell(*argv)
        assert (result.returncode, result.stderr) == (expected, ""), argv
        assert result.stdout
    usage = shell("trade")
    assert usage.returncode == 2 and usage.stdout == ""
    assert "usage:" in usage.stderr and "Traceback" not in usage.stderr


def test_run_by_path_reports_a_missing_core(shell, instance):
    """The documented fallback: without core, ``python -m`` cannot import the package."""
    path = ("-S", str(Path(cli.__file__)))
    state = instance("locked")
    result = shell("status", "--json", "--state-dir", state, args=path, env={"PYTHONPATH": ""})
    assert (result.returncode, result.stderr) == (0, "")
    parsed = json.loads(result.stdout)
    assert parsed["summary"]["schema_version"] == migrations.LATEST_SCHEMA_VERSION
    assert parsed["summary"]["expected_schema_version"] is None
    assert _statuses(parsed)["schema_version"] == "fail"
    result = shell("doctor", "--json", args=("-S", str(Path(cli.__file__))), env={"PYTHONPATH": ""})
    assert (result.returncode, result.stderr) == (1, "")
    statuses = _statuses(json.loads(result.stdout))
    assert statuses["core_package"] == statuses["module_discovery"] == "fail"


def test_an_unreadable_package_catalog_is_reported_and_stops_nothing(tmp_path):
    (tmp_path / cli.CATALOG_FILE).write_text("[]")
    assert cli._optional_checks(tmp_path) == []
    (tmp_path / cli.CATALOG_FILE).unlink()
    assert cli._optional_checks(tmp_path) == []
    assert cli.CATALOG_FILE in cli._data_files_check(tmp_path).summary
