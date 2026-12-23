"""Deploy upgrade: room for the backup before a stop, and a checked, synced backup before a
migration (audit P2-02)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from test_deploy_upgrade import Fakes, make_plan, run, steps
from test_deploy_upgrade_checkpoint import auto_plan
from test_deploy_upgrade_extra_state_dirs import extra_plan

from tessera_control import deploy_state, deploy_upgrade, disk_guard
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.store import DATABASE_NAME

GIB = 1 << 30


def free(monkeypatch, amount: int) -> None:
    monkeypatch.setattr(disk_guard, "_usage", lambda _p: (100 * GIB, 100 * GIB - amount, amount))


def test_room_is_checked_for_the_database_before_the_backup(tmp_path, monkeypatch):
    plan, _path, state = make_plan(tmp_path)
    free(monkeypatch, 50 * GIB)
    order = []
    real_check, real_backup = disk_guard.check_backup_room, deploy_upgrade.take_backup

    def check(root, estimate, thresholds, **kw):
        order.append(("room", Path(root), estimate))
        return real_check(root, estimate, thresholds, **kw)

    def backup(*args, **kw):
        order.append(("backup",))
        return real_backup(*args, **kw)

    monkeypatch.setattr(disk_guard, "check_backup_room", check)
    size = (state / DATABASE_NAME).stat().st_size
    document = run(plan, Fakes(), execute=True, backup=backup)
    assert document["result"] == "ok", document["steps"]
    assert order == [("room", tmp_path / "backups", size), ("backup",)]
    assert "backup_room" not in document  # only on a refusal


@pytest.mark.parametrize(
    ("amount", "reason"), [(3 * GIB, "disk_insufficient"), (GIB // 2, "disk_floor")]
)
@pytest.mark.parametrize("execute", [True, False])
def test_no_room_fails_the_preflight_and_touches_nothing(
    tmp_path, monkeypatch, amount, reason, execute
):
    plan, _path, _state = make_plan(tmp_path)
    free(monkeypatch, amount)
    fakes = Fakes()
    document = run(plan, fakes, execute=execute)
    assert document["result"] != "ok" and steps(document) == [("preflight", False)]
    (blocker,) = document["preflight"]["blocking"]
    assert blocker.startswith(f"backup.disk_room ({reason}: {amount} bytes free")
    assert document["backup_room"]["reason"] == reason
    assert fakes.calls == [] and list((tmp_path / "backups").iterdir()) == []


def test_unreadable_disk_space_blocks(tmp_path, monkeypatch):
    plan, _path, _state = make_plan(tmp_path)

    def broken(_path):
        raise OSError("no")

    monkeypatch.setattr(disk_guard, "_usage", broken)
    document = run(plan, Fakes(), execute=True)
    assert document["preflight"]["blocking"] == ["backup.disk_room (disk_unreadable: OSError)"]


def test_extra_state_directories_need_room_too(tmp_path, monkeypatch):
    plan, _p, state, extras = extra_plan(tmp_path)
    free(monkeypatch, 50 * GIB)
    seen = []
    real = disk_guard.check_backup_room
    monkeypatch.setattr(
        disk_guard,
        "check_backup_room",
        lambda root, estimate, t, **kw: seen.append(estimate) or real(root, estimate, t, **kw),
    )
    assert run(plan, Fakes(), execute=False)["result"] == "ok"
    assert seen == [sum((d / DATABASE_NAME).stat().st_size for d in (state, extras[0]))]


def test_a_checkpoint_needs_no_room_but_its_full_fallback_does(tmp_path, monkeypatch):
    plan, _path, _state = auto_plan(tmp_path)
    free(monkeypatch, GIB // 2)
    assert run(plan, Fakes(), execute=False)["result"] == "ok"

    def refuse(*_a, **_k):
        raise deploy_upgrade.CheckpointRefused("doubt")

    monkeypatch.setattr(deploy_upgrade, "take_checkpoint", refuse)
    fakes = Fakes()
    document = run(plan, fakes, execute=True)
    step = next(s for s in document["steps"] if s["step"] == "backup")
    assert not step["ok"] and "does not fit: disk_floor" in step["detail"]
    assert ["restart-control"] in fakes.calls  # nothing changed: the services are back
    assert list((tmp_path / "backups").iterdir()) == []


def test_a_checkpoint_deploy_still_verifies_and_passes(tmp_path):
    plan, _path, _state = auto_plan(tmp_path)
    document = run(plan, Fakes(), execute=True)
    assert document["result"] == "ok", document["steps"]
    assert document["backup"]["kind"] == deploy_upgrade.CHECKPOINT_KIND


def test_the_backup_is_on_disk_before_the_migration(tmp_path, monkeypatch):
    plan, _path, _state = make_plan(tmp_path)
    synced: list[Path] = []
    at_migrate: list[Path] = []
    real_fsync, real_migrate = os.fsync, deploy_state.apply_migrate

    def fsync(descriptor):
        synced.append(Path(os.readlink(f"/proc/self/fd/{descriptor}")))
        real_fsync(descriptor)

    def migrate(*args, **kw):
        at_migrate.extend(synced)
        return real_migrate(*args, **kw)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(deploy_state, "apply_migrate", migrate)
    document = run(plan, Fakes(), execute=True)
    assert document["result"] == "ok", document["steps"]
    output = tmp_path / "backups" / document["backup"]["name"]
    assert {
        output / "snapshot.sqlite3",
        output / "snapshot-manifest.json",
        output,
        output.parent,
    } <= set(at_migrate)


@pytest.mark.parametrize("damage", ["changed", "missing"])
def test_a_main_backup_that_fails_its_check_stops_the_deploy(tmp_path, damage):
    plan, _path, state = make_plan(tmp_path)
    real = deploy_upgrade.take_backup

    def backup(source, output, **kw):
        made = real(source, output, **kw)
        if damage == "changed":
            with (output / "snapshot.sqlite3").open("ab") as handle:
                handle.write(b"x")
        else:
            (output / "snapshot.sqlite3").unlink()
        return made

    fakes = Fakes()
    document = run(plan, fakes, execute=True, backup=backup)
    assert document["result"] != "ok" and ("backup", False) in steps(document)
    assert "migrate" not in [name for name, _ in steps(document)]
    assert deploy_state._read_schema_version(state) == LATEST_SCHEMA_VERSION - 1
    assert not any(call[0].startswith("restart-") for call in fakes.calls)


def test_verify_is_called_on_the_main_backup(tmp_path, monkeypatch):
    plan, _path, _state = make_plan(tmp_path)
    seen = []
    real = deploy_upgrade._verify_backup
    monkeypatch.setattr(
        deploy_upgrade, "_verify_backup", lambda made, out: seen.append(out) or real(made, out)
    )
    document = run(plan, Fakes(), execute=True)
    assert seen == [tmp_path / "backups" / document["backup"]["name"]]
