"""Extra state directories in the upgrade plan are backed up, verified and migrated in order."""

from __future__ import annotations

import json
import sqlite3

import pytest
from test_deploy_upgrade import Fakes, make_plan, run, steps

from tessera_control import deploy_state, deploy_upgrade
from tessera_control.deploy_upgrade_plan import PlanError, UpgradePlan, load_plan
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.store import DATABASE_NAME, initialize_state


def extra_plan(tmp_path, *, count=1, behind=True, **kwargs):
    plan, path, state = make_plan(tmp_path, **kwargs)
    extras = []
    for i in range(count):
        extra = tmp_path / f"extra{i}"
        initialize_state(extra)
        if behind:
            with sqlite3.connect(extra / DATABASE_NAME) as db:
                db.execute("UPDATE schema_meta SET schema_version=?", (LATEST_SCHEMA_VERSION - 1,))
        extras.append(str(extra))
    document = json.loads(path.read_text())
    document["extra_state_dirs"] = extras
    path.write_text(json.dumps(document))
    return load_plan(path), path, state, [tmp_path / f"extra{i}" for i in range(count)]


def test_an_extra_dir_is_backed_up_before_it_is_migrated(tmp_path):
    plan, _p, _s, extras = extra_plan(tmp_path)
    document = run(plan, Fakes(), execute=True)
    assert document["result"] == "ok", document["steps"]
    order = [s["step"] for s in document["steps"]]
    assert order.index("migrate") < order.index("backup:0") < order.index("migrate:0")
    assert order.index("migrate:0") < order.index("config-fixes")
    assert deploy_state._read_schema_version(extras[0]) == LATEST_SCHEMA_VERSION
    row = document["extra_state_dirs"][0]
    assert row["backup_schema_version"] == LATEST_SCHEMA_VERSION - 1
    assert row["schema_version"] == {
        "before": LATEST_SCHEMA_VERSION - 1,
        "after": LATEST_SCHEMA_VERSION,
    }
    assert (plan_backup(plan) / row["backup"]).is_dir()


def plan_backup(plan):
    from pathlib import Path

    return Path(plan.backup_dir)


def test_a_missing_backup_parent_is_created(tmp_path):
    plan, _p, _s, _e = extra_plan(tmp_path)
    real = deploy_upgrade.take_backup
    calls = []

    def backup(state, output, **kw):
        if state != plan.state_dir and not output.parent.exists():
            raise AssertionError("parent missing")
        calls.append(output)
        if len(calls) == 1:
            # the main backup runs first; remove the parent afterwards to simulate a missing one
            made = real(state, output, **kw)
            import shutil

            shutil.rmtree(output.parent)
            return made
        return real(state, output, **kw)

    document = run(plan, Fakes(), execute=True, backup=backup)
    assert document["result"] == "ok", document["steps"]
    assert len(calls) == 2 and calls[1].is_dir()


def test_an_extra_dir_already_current_is_a_noop(tmp_path):
    plan, _p, _s, extras = extra_plan(tmp_path, behind=False)
    document = run(plan, Fakes(), execute=True)
    assert document["result"] == "ok", document["steps"]
    assert ("migrate:0", True) in steps(document)
    assert deploy_state._read_schema_version(extras[0]) == LATEST_SCHEMA_VERSION
    assert not [f for f in document["fixes"] if "state_dir_index" in f]


def test_a_failing_extra_backup_stops_the_run_and_touches_nothing_later(tmp_path):
    plan, _p, _s, extras = extra_plan(tmp_path, count=2)
    real = deploy_upgrade.take_backup

    def backup(state, output, **kw):
        if state == extras[0]:
            raise ValueError("no space")
        return real(state, output, **kw)

    fakes = Fakes()
    document = run(plan, fakes, execute=True, backup=backup)
    assert document["result"] != "ok"
    assert ("backup:0", False) in steps(document)
    assert all(s[0] != "backup:1" and not s[0].startswith("restart") for s in steps(document))
    assert not any(c[0].startswith("restart") for c in fakes.calls)
    assert deploy_state._read_schema_version(extras[0]) == LATEST_SCHEMA_VERSION - 1
    assert deploy_state._read_schema_version(extras[1]) == LATEST_SCHEMA_VERSION - 1


def test_a_failing_extra_migrate_stops_the_run(tmp_path, monkeypatch):
    plan, _p, _s, extras = extra_plan(tmp_path, count=2)
    real = deploy_state.apply_migrate

    def migrate(state, receipts, **kw):
        if state == extras[0]:
            raise ValueError("boom")
        return real(state, receipts, **kw)

    monkeypatch.setattr(deploy_state, "apply_migrate", migrate)
    fakes = Fakes()
    document = run(plan, fakes, execute=True)
    assert ("migrate:0", False) in steps(document)
    assert all(s[0] != "backup:1" for s in steps(document))
    assert not any(c[0].startswith("restart") for c in fakes.calls)
    assert deploy_state._read_schema_version(extras[1]) == LATEST_SCHEMA_VERSION - 1


def test_empty_extra_dirs_behaves_as_before(tmp_path):
    plan, _p, _s = make_plan(tmp_path)
    assert plan.extra_state_dirs == []
    document = run(plan, Fakes(), execute=True)
    order = [s["step"] for s in document["steps"]]
    assert order[:5] == ["preflight", "stop:executor", "stop:control", "backup", "migrate"]
    assert "backup:0" not in order and document["extra_state_dirs"] == []


def test_the_dry_run_reports_ok_and_changes_nothing(tmp_path):
    plan, _p, _s, extras = extra_plan(tmp_path)
    document = run(plan, Fakes(), execute=False)
    assert document["result"] == "ok"
    assert deploy_state._read_schema_version(extras[0]) == LATEST_SCHEMA_VERSION - 1


def test_validation_rejects_relative_paths_and_duplicates(tmp_path):
    _plan, path, state = make_plan(tmp_path)
    base = json.loads(path.read_text())

    def load(extra):
        path.write_text(json.dumps(base | {"extra_state_dirs": extra}))
        return load_plan(path)

    for bad in (["relative/dir"], [str(state)], [str(tmp_path / "a"), str(tmp_path / "a")]):
        with pytest.raises(PlanError):
            load(bad)
    assert isinstance(load([str(tmp_path / "a")]), UpgradePlan)


def test_validation_normalizes_paths_before_the_distinct_check(tmp_path):
    _plan, path, state = make_plan(tmp_path)
    base = json.loads(path.read_text())
    real = tmp_path / "a"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)

    def load(extra):
        path.write_text(json.dumps(base | {"extra_state_dirs": extra}))
        return load_plan(path)

    a = str(tmp_path / "a")
    for bad in (
        [a, a + "/"],
        [a, a + "/b/.."],
        [a, str(link)],
        [str(state) + "/"],
        [str(state / "x" / "..")],
        [str(tmp_path / "nope"), str(tmp_path / "nope") + "/"],
    ):
        with pytest.raises(PlanError):
            load(bad)
    assert isinstance(load([a, str(tmp_path / "other")]), UpgradePlan)


def test_warns_when_only_one_service_can_be_stopped(tmp_path):
    plan, _p, _s, _e = extra_plan(tmp_path, services=("control",))
    document = run(plan, Fakes(), execute=False)
    assert any("extra_state_dirs[0]" in w for w in document["warnings"])


def test_no_warning_when_the_local_control_service_has_a_stop_argv(tmp_path):
    plan, _p, _s, _e = extra_plan(tmp_path, services=("control", "local-control"))
    document = run(plan, Fakes(), execute=False)
    assert not any("extra_state_dirs" in w for w in document.get("warnings", []))


def test_a_missing_snapshot_file_fails_verification(tmp_path):
    plan, _p, _s, extras = extra_plan(tmp_path)
    real = deploy_upgrade.take_backup

    def backup(state, output, **kw):
        if state != extras[0]:
            return real(state, output, **kw)
        output.mkdir(mode=0o700)
        return {"kind": "validated"}

    document = run(plan, Fakes(), execute=True, backup=backup)
    assert document["result"] != "ok"
    assert ("backup:0", False) in steps(document)
    assert deploy_state._read_schema_version(extras[0]) == LATEST_SCHEMA_VERSION - 1
