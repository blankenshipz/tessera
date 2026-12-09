"""Backup object count cap (ADR 0265): 4096 objects within a 4 MiB manifest.

A control database with more than the old 1024 project-artifact placements must back up and
restore; a manifest at the cap must fit the manifest bound even with worst-case identifiers; and
over the cap is still refused with the same error, at backup and at restore."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from test_recovery_artifact_bundle import _object_path, _placed_object

import tessera_control.recovery as recovery
from tessera_control import storage_retention_backups
from tessera_control.store import StoreError

PLACEMENTS = 1500


def _many_placements(tmp_path: Path, count: int = PLACEMENTS) -> Path:
    """One real placement from the artifact path, cloned to ``count`` rows with their objects."""
    state, artifact, placement = _placed_object(tmp_path)
    source = _object_path(state / "project-artifacts", placement)
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        connection.row_factory = sqlite3.Row
        tables = {
            name: dict(
                connection.execute(
                    f"SELECT * FROM {name} WHERE {key}=?",  # noqa: S608 - fixed test table names
                    (artifact["id"],),
                ).fetchone()
            )
            for name, key in (
                ("artifacts", "id"),
                ("project_artifact_placements", "artifact_id"),
                ("project_artifact_retention", "artifact_id"),
            )
        }
        for n in range(1, count):
            artifact_id = f"artifact_{n:032x}"
            object_key = hashlib.sha256(("artifact:" + artifact_id).encode()).hexdigest()
            rows = {
                "artifacts": {
                    **tables["artifacts"],
                    "id": artifact_id,
                    "relative_path": f"clone/{n}",
                },
                "project_artifact_placements": {
                    **tables["project_artifact_placements"],
                    "artifact_id": artifact_id,
                    "object_key": object_key,
                },
                "project_artifact_retention": {
                    **tables["project_artifact_retention"],
                    "artifact_id": artifact_id,
                },
            }
            for name, row in rows.items():
                connection.execute(
                    f"INSERT INTO {name} ({','.join(row)}) VALUES ({','.join('?' * len(row))})",  # noqa: S608
                    tuple(row.values()),
                )
            shutil.copyfile(source, source.parent / object_key)
    return state


def test_a_backup_of_1500_placements_succeeds_and_restores(tmp_path: Path) -> None:
    assert PLACEMENTS > 1024  # the old cap that halted deploy-upgrade
    state = _many_placements(tmp_path)
    backup = tmp_path / "backup"
    manifest = recovery.backup_state(state, backup)
    assert len(manifest["objects"]) == PLACEMENTS
    assert len((backup / recovery.BACKUP_MANIFEST).read_bytes()) < recovery.MAX_MANIFEST_BYTES

    read = recovery._read_manifest(backup)
    assert read["objects"] == manifest["objects"]
    assert storage_retention_backups._bundle_manifest(backup)["backup_id"] == manifest["backup_id"]

    restored = tmp_path / "restored"
    recovery.restore_state(backup, restored)
    with sqlite3.connect(restored / "tessera.sqlite3") as connection:
        assert connection.execute(
            "SELECT count(*) FROM project_artifact_placements"
        ).fetchone() == (PLACEMENTS,)
    assert sum(1 for p in (restored / "project-artifacts").rglob("*") if p.is_file()) == PLACEMENTS


def test_over_the_cap_is_refused_at_backup_and_at_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _many_placements(tmp_path)
    backup = tmp_path / "backup"
    recovery.backup_state(state, backup)

    monkeypatch.setattr(recovery, "MAX_BACKUP_OBJECTS", PLACEMENTS - 1)
    with pytest.raises(StoreError, match="^Backup exceeds its project artifact object count limit"):
        recovery.backup_state(state, tmp_path / "refused")
    assert not (tmp_path / "refused" / recovery.BACKUP_MANIFEST).exists()
    with pytest.raises(StoreError, match="^Backup project artifact manifest is invalid"):
        recovery._read_manifest(backup)
    with pytest.raises(StoreError, match="^Backup project artifact manifest is invalid"):
        recovery.restore_state(backup, tmp_path / "restored")
    assert not (tmp_path / "restored" / recovery.RESTORE_MARKER).exists()


def test_a_worst_case_manifest_at_the_cap_fits_the_manifest_bound() -> None:
    """Both lists full, every identifier at its validated maximum, encoded as backup writes it."""
    assert recovery.MAX_BACKUP_OBJECTS >= 4096
    hex64 = "f" * 64
    objects = [
        {
            "artifact_id": f"{n:0200d}",
            "tenant_namespace": hex64,
            "project_namespace": hex64,
            "object_key": hex64,
            "sha256": hex64,
            "size": recovery.MAX_PROJECT_OBJECT_BYTES,
            "availability": "present",
        }
        for n in range(recovery.MAX_BACKUP_OBJECTS)
    ]
    assert all(recovery._validate_entry(entry) for entry in objects)
    manifest = {
        "backup_id": "f" * 32,
        "created_at": "x" * 64,
        "event_watermark": 2**63 - 1,
        "format_version": recovery.BACKUP_FORMAT_VERSION,
        "schema_version": recovery.LATEST_SCHEMA_VERSION,
        "sha256": hex64,
        "size": recovery.MAX_CONFIGURABLE_BACKUP_BYTES,
        "objects": objects,
        "legacy_artifact_ids": [f"{n:0200d}" for n in range(recovery.MAX_BACKUP_OBJECTS)],
    }
    encoded = (json.dumps(manifest, separators=(",", ":"), sort_keys=True) + "\n").encode()
    assert len(encoded) < recovery.MAX_MANIFEST_BYTES * 0.8  # at least 20% margin
