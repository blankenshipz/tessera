"""Deploys with an unchanged schema take a checkpoint, not a full copy (ADR 0297)."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from test_deploy_upgrade import Fakes, make_plan, run, steps

from tessera_control import deploy_upgrade
from tessera_control.deploy_upgrade_plan import load_plan
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.storage_retention_models import RECEIPT_DIR
from tessera_control.store import DATABASE_NAME, initialize_state


def _with(path, **fields):
    document = json.loads(path.read_text()) | fields
    path.write_text(json.dumps(document))
    path.chmod(0o600)
    return load_plan(path)


def scheduled_receipt(state, hours_ago, *, status="complete", verified=True, mode="apply"):
    """A scheduled backup pass receipt (ADR 0285) finished ``hours_ago`` hours ago."""
    directory = state / RECEIPT_DIR
    directory.mkdir(mode=0o700, exist_ok=True)
    at = datetime.now(UTC) - timedelta(hours=hours_ago)
    stamp = at.strftime("%Y%m%dT%H%M%S%f")
    name = f"backup-auto-{at.strftime('%Y%m%dT%H%M%SZ')}"
    receipt = {
        "kind": "scheduled_backup",
        "mode": mode,
        "status": status,
        "started_at": at.isoformat(),
        "finished_at": at.isoformat(),
        "backup": {"name": name, "verified": verified},
    }
    (directory / f"{stamp}Z-{hours_ago}.backup.json").write_text(json.dumps(receipt))
    return name


def auto_plan(tmp_path, *, behind=False, hours_ago=2, **fields):
    plan, path, state = make_plan(tmp_path, behind=behind)
    if hours_ago is not None:
        scheduled_receipt(state, hours_ago)
    return _with(path, backup_mode="auto", **fields), path, state


def test_an_unchanged_schema_gets_a_checkpoint_and_no_copy(tmp_path):
    plan, _path, _state = auto_plan(tmp_path)
    document = run(plan, Fakes(), execute=True)
    assert document["result"] == "ok", document["steps"]
    backup = document["backup"]
    assert backup["kind"] == deploy_upgrade.CHECKPOINT_KIND
    assert backup["mode"] == "auto"
    assert backup["schema_version"] == LATEST_SCHEMA_VERSION
    assert backup["quick_check"] == "ok"
    assert len(backup["sqlite_schema_sha256"]) == 64
    directory = tmp_path / "backups" / backup["name"]
    assert sorted(p.name for p in directory.iterdir() if p.name.startswith(("check", "snap"))) == [
        deploy_upgrade.CHECKPOINT_MANIFEST
    ]
    assert not (directory / deploy_upgrade.SNAPSHOT_NAME).exists()
    assert ("backup", True) in steps(document)
    latest = backup["latest_scheduled_backup"]
    assert latest["fresh"] is True and latest["max_age_hours"] == 26
    assert 1.9 < latest["latest"]["age_hours"] < 2.1
    assert backup["effective_mode"] == "auto"


def test_full_backup_flag_and_plan_mode_force_the_copy(tmp_path):
    plan, path, _state = auto_plan(tmp_path)
    forced = run(plan, Fakes(), execute=True, full_backup=True)
    assert forced["backup"]["kind"] == "validated"
    assert forced["backup"]["mode"] == "full"
    # A second backup directory: backup names are second-resolution, so a second run into the
    # same directory within one second would collide (product naming is unchanged).
    (tmp_path / "backups-2").mkdir(mode=0o700)
    plan = _with(path, backup_mode="full", backup_dir=str(tmp_path / "backups-2"))
    document = run(plan, Fakes(), execute=True)
    assert document["backup"]["kind"] == "validated"


def test_full_is_the_default_and_auto_is_opt_in(tmp_path):
    plan, path, state = make_plan(tmp_path, behind=False)
    scheduled_receipt(state, 2)
    assert plan.backup_mode == "full" and plan.scheduled_backup_max_age_hours == 26
    document = run(plan, Fakes(), execute=True)
    assert document["backup"]["kind"] == "validated"
    assert document["backup"]["mode"] == "full"
    assert "scheduled_backup" not in document
    assert "latest_scheduled_backup" not in document["backup"]
    # --auto-backup opts in for one run.
    (tmp_path / "backups-2").mkdir(mode=0o700)
    plan = _with(path, backup_dir=str(tmp_path / "backups-2"))
    document = run(plan, Fakes(), execute=True, auto_backup=True)
    assert document["backup"]["kind"] == deploy_upgrade.CHECKPOINT_KIND
    assert document["backup"]["mode"] == "auto"


def test_auto_without_a_scheduled_backup_takes_the_full_copy(tmp_path):
    plan, _path, _state = auto_plan(tmp_path, hours_ago=None)
    planned = run(plan, Fakes(), execute=False)
    assert planned["scheduled_backup"]["fresh"] is False
    assert planned["scheduled_backup"]["latest"] is None
    assert any(
        w.startswith("backup_mode auto will take the full backup: no verified scheduled backup")
        for w in planned["warnings"]
    )
    document = run(plan, Fakes(), execute=True)
    assert document["result"] == "ok", document["steps"]
    backup = document["backup"]
    assert backup["kind"] == "validated"
    assert backup["mode"] == "auto" and backup["effective_mode"] == "full"
    assert "newer than 26 h" in backup["checkpoint_refused"]


def test_auto_with_a_stale_scheduled_backup_takes_the_full_copy(tmp_path):
    plan, path, state = auto_plan(tmp_path, hours_ago=30)
    # A newer pass that failed, was not verified or was a dry run does not count.
    scheduled_receipt(state, 1, status="failed", verified=False)
    scheduled_receipt(state, 3, verified=False)
    scheduled_receipt(state, 4, mode="dry_run")
    document = run(plan, Fakes(), execute=True)
    backup = document["backup"]
    assert backup["kind"] == "validated"
    assert "30.0 h old, over 26 h" in backup["checkpoint_refused"]
    assert 29.9 < backup["latest_scheduled_backup"]["latest"]["age_hours"] < 30.1
    # A wider bound accepts it.
    (tmp_path / "backups-2").mkdir(mode=0o700)
    plan = _with(path, scheduled_backup_max_age_hours=48, backup_dir=str(tmp_path / "backups-2"))
    document = run(plan, Fakes(), execute=True)
    assert document["backup"]["kind"] == deploy_upgrade.CHECKPOINT_KIND


def test_a_pending_migration_still_gets_the_pre_migration_snapshot(tmp_path):
    plan, _path, _state = auto_plan(tmp_path, behind=True)
    document = run(plan, Fakes(), execute=True)
    assert document["backup"]["kind"] == "pre-migration-snapshot"
    assert "not this release's" in document["backup"]["checkpoint_refused"]


def test_a_truncated_database_falls_back_to_the_full_backup(tmp_path, monkeypatch):
    state = tmp_path / "state"
    initialize_state(state)
    (tmp_path / "backups").mkdir()
    with open(state / DATABASE_NAME, "ab") as handle:
        handle.write(b"x" * 10)  # size no longer page_size * page_count
    with pytest.raises(deploy_upgrade.CheckpointRefused):
        deploy_upgrade.take_checkpoint(state, tmp_path / "backups" / "c")
    calls = []
    monkeypatch.setattr(
        deploy_upgrade.recovery,
        "backup_state",
        lambda *a, **k: calls.append(a) or {"ok": True},
    )
    made = deploy_upgrade.take_backup(state, tmp_path / "backups" / "b", mode="auto")
    assert made["kind"] == "validated" and calls
    assert "page_size" in made["checkpoint_refused"]


def test_a_failed_quick_check_falls_back(tmp_path, monkeypatch):
    state = tmp_path / "state"
    initialize_state(state)
    (tmp_path / "backups").mkdir()

    real = sqlite3.connect

    class Wrapped:
        def __init__(self, inner):
            self.inner = inner

        def execute(self, sql, *args):
            if sql == "PRAGMA quick_check":
                return iter([("*** in database main ***",)])
            return self.inner.execute(sql, *args)

        def close(self):
            self.inner.close()

    monkeypatch.setattr(deploy_upgrade.sqlite3, "connect", lambda *a, **k: Wrapped(real(*a, **k)))
    with pytest.raises(deploy_upgrade.CheckpointRefused, match="quick_check"):
        deploy_upgrade.take_checkpoint(state, tmp_path / "backups" / "c")
    assert not (tmp_path / "backups" / "c").exists()


def test_a_live_wal_refuses_rather_than_falls_back(tmp_path):
    state = tmp_path / "state"
    initialize_state(state)
    (tmp_path / "backups").mkdir()
    (state / (DATABASE_NAME + "-wal")).write_bytes(b"frames")
    with pytest.raises(Exception, match="live journal"):
        deploy_upgrade.take_backup(state, tmp_path / "backups" / "b", mode="auto")


def test_the_checkpoint_kind_is_not_rolled_back_from(tmp_path):
    plan, _path, _state = auto_plan(tmp_path)
    document = run(plan, Fakes(), execute=True)
    receipt = deploy_upgrade.write_receipt(plan, document)
    with pytest.raises(deploy_upgrade.RollbackRefused):
        deploy_upgrade.rollback(plan, receipt)


def test_an_unknown_mode_is_refused(tmp_path):
    with pytest.raises(ValueError):
        deploy_upgrade.take_backup(tmp_path, tmp_path / "x", mode="none")
