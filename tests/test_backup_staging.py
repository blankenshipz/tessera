"""Deploy and operator backups appear only complete (ADR 0352, P0-01): a run that stops between
the snapshot and the manifest leaves neither the final name nor its staging directory."""

from __future__ import annotations

import errno
import json
import os
import sqlite3
import stat
from pathlib import Path

import pytest

from tessera_control import backup_staging, cli, deploy_check, deploy_upgrade, recovery
from tessera_control.migrations import LATEST_SCHEMA_VERSION
from tessera_control.storage_retention_models import STAGING_RE, is_reserved_backup_name
from tessera_control.store import initialize_state

STAMP = "backup-20260101T000000Z"
ERRORS = [
    KeyboardInterrupt(),
    SystemExit(1),
    OSError(errno.ENOSPC, "No space left on device"),
    recovery.StoreError("Recovery operation exceeded its time limit."),
]


@pytest.fixture
def world(tmp_path: Path) -> tuple[Path, Path]:
    state, root = tmp_path / "state", tmp_path / "backups"
    initialize_state(state)
    root.mkdir()
    return state, root


def older(state: Path) -> None:
    connection = sqlite3.connect(state / "tessera.sqlite3")
    connection.execute("UPDATE schema_meta SET schema_version=?", (LATEST_SCHEMA_VERSION - 1,))
    connection.commit()
    connection.close()


def failing(root: Path, error: BaseException, seen: list[str]):
    """Raises, after checking the snapshot is on disk in a staging directory only."""

    def fail(*_args, **_kwargs):
        (staging,) = os.listdir(root)
        assert STAGING_RE.fullmatch(staging) and is_reserved_backup_name(staging)
        assert (root / staging / "snapshot.sqlite3").stat().st_size > 0
        seen.append(staging)
        raise error

    return fail


@pytest.mark.parametrize("error", ERRORS, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize(
    "target", [(deploy_upgrade, "_hash_file"), (deploy_check, "write_private_json")]
)
def test_a_stopped_pre_migration_snapshot_leaves_nothing(world, monkeypatch, error, target):
    state, root = world
    older(state)
    seen: list[str] = []
    monkeypatch.setattr(*target, failing(root, error, seen))
    with pytest.raises(type(error)) as caught:
        deploy_upgrade.take_backup(state, root / STAMP)
    assert caught.value is error
    assert len(seen) == 1 and os.listdir(root) == []


@pytest.mark.parametrize("error", ERRORS, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("step", ["_validate_snapshot", "_sha256", "_write_exclusive"])
def test_a_stopped_full_bundle_leaves_nothing(world, monkeypatch, error, step):
    state, root = world
    seen: list[str] = []
    monkeypatch.setattr(recovery, step, failing(root, error, seen))
    with pytest.raises(type(error)) as caught:
        deploy_upgrade.take_backup(state, root / STAMP)
    assert caught.value is error
    assert len(seen) == 1 and os.listdir(root) == []


def test_a_failed_tessera_backup_command_leaves_nothing(world, monkeypatch, capsys):
    state, root = world
    error = recovery.StoreError("Recovery operation exceeded its time limit.")
    monkeypatch.setattr(recovery, "_sha256", failing(root, error, []))
    arguments = ["backup", "--state-dir", str(state), "--output", str(root / STAMP)]
    assert cli.main(arguments) == 1
    assert "exceeded its time limit" in capsys.readouterr().err
    assert os.listdir(root) == []


def test_a_failed_rename_leaves_nothing(world, monkeypatch):
    state, root = world

    def refuse(*_args):
        raise OSError(errno.EIO, "rename failed")

    monkeypatch.setattr(backup_staging.os, "rename", refuse)
    with pytest.raises(OSError, match="rename failed"):
        recovery.backup_state(state, root / STAMP)
    assert os.listdir(root) == []


def test_an_output_that_appears_meanwhile_is_not_replaced(tmp_path):
    output = tmp_path / STAMP
    with pytest.raises(FileExistsError):
        with backup_staging.staged_backup(output, kind="bundle", manifest="manifest.json") as made:
            (made / "manifest.json").write_text("{}")
            output.mkdir()
    assert os.listdir(tmp_path) == [STAMP] and os.listdir(output) == []


def test_a_directory_without_its_manifest_is_never_renamed(tmp_path):
    with pytest.raises(FileNotFoundError):
        with backup_staging.staged_backup(
            tmp_path / STAMP, kind="bundle", manifest="manifest.json"
        ) as made:
            (made / "snapshot.sqlite3").write_bytes(b"x")
    assert os.listdir(tmp_path) == []


@pytest.mark.parametrize("old", [True, False], ids=["snapshot", "bundle"])
def test_a_finished_backup_has_its_manifest_and_private_modes(world, old):
    state, root = world
    if old:
        older(state)
    made = deploy_upgrade.take_backup(state, root / STAMP)
    assert os.listdir(root) == [STAMP]
    manifest = "snapshot-manifest.json" if old else "manifest.json"
    assert sorted(os.listdir(root / STAMP)) == sorted([manifest, "snapshot.sqlite3"])
    assert stat.S_IMODE((root / STAMP).stat().st_mode) == 0o700
    for name in os.listdir(root / STAMP):
        assert stat.S_IMODE((root / STAMP / name).stat().st_mode) == 0o600
    if old:
        assert made == json.loads((root / STAMP / manifest).read_text())
        assert made["kind"] == "pre-migration-snapshot"
    else:
        assert made == {
            "kind": "validated",
            "schema_version": LATEST_SCHEMA_VERSION,
            "manifest": True,
        }
        recovery.verify_restorable(root / STAMP)


def test_the_scheduled_pass_still_writes_into_its_own_staging_directory(world, monkeypatch):
    """``in_place``: a failure leaves the directory for the caller, which keeps it as evidence."""
    state, root = world
    staging = root / ".backup-auto-20260101T000000Z.partial"

    def fail(*_args):
        raise recovery.StoreError("stopped")

    monkeypatch.setattr(recovery, "_sha256", fail)
    with pytest.raises(recovery.StoreError):
        recovery.backup_state(state, staging, record_health=False, in_place=True)
    assert os.listdir(root) == [staging.name]
    assert (staging / "snapshot.sqlite3").is_file()
