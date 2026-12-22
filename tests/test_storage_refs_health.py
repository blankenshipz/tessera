"""``storage_refs_held_after_restore``: raised by a restore, cleared by a releasing verify."""

# ruff: noqa: F811
from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from platform_storage_fixture import r2_state, standin_registry
from s3_standin import s3_standin  # noqa: F401
from test_stage_output_storage import _seed

from tessera_control import storage_cli, storage_refs_health
from tessera_control.api import create_app
from tessera_control.cli import parser
from tessera_control.recovery import backup_state, restore_state
from tessera_control.stage_output_storage import place_stage_outputs
from tessera_control.storage_refs_health import HEALTH_ALERT
from tessera_control.store import initialize_state


def _codes(state: Path) -> list[str]:
    name, value = (state / "owner.header").read_text().strip().split(": ", 1)
    response = TestClient(create_app(state)).get("/operator/health", headers={name: value})
    assert response.status_code == 200
    return [alert["code"] for alert in response.json()["alerts"]]


def _verify(state: Path, registry, *extra: str) -> int:
    arguments = parser().parse_args(["storage", "verify-refs", "--state-dir", str(state), *extra])
    return storage_cli.run(arguments, registry=registry)


@pytest.fixture
def placed(tmp_path, s3_standin):
    state = r2_state(tmp_path, s3_standin)
    _seed(state, {"a": b"first output", "b": b"second output"})
    report = place_stage_outputs(state, registry=standin_registry(state, s3_standin))
    assert report["counts"] == {"verified": 2}
    return state


def _alerts(state: Path, org: str = "org_local") -> list[dict[str, str]]:
    connection = sqlite3.connect(state / "tessera.sqlite3")
    try:
        return storage_refs_health.alerts(connection, org)
    finally:
        connection.close()


def test_a_restore_raises_the_alert_until_verify_refs_releases(
    tmp_path, placed, s3_standin, capsys
):
    assert HEALTH_ALERT not in _codes(placed)
    # The seeded rows skip their parents, which a real backup refuses: give the backup a
    # database whose only addition is the references themselves.
    source = tmp_path / "source"
    initialize_state(source)
    with sqlite3.connect(source / "tessera.sqlite3") as connection:
        connection.execute("ATTACH ? AS placed", (str(placed / "tessera.sqlite3"),))
        connection.execute("UPDATE placed.storage_object_refs SET artifact_id=NULL")
        connection.execute(
            "INSERT INTO storage_object_refs SELECT * FROM placed.storage_object_refs"
        )
    backup, restored = tmp_path / "backup", tmp_path / "restored"
    backup_state(source, backup)
    restore_state(backup, restored)
    assert HEALTH_ALERT in _codes(restored)
    # the profiles and credentials are operator files, not part of a backup
    shutil.copy2(placed / "storage-backends.json", restored)
    shutil.copytree(placed / "storage-backend-secrets", restored / "storage-backend-secrets")
    registry = standin_registry(restored, s3_standin)
    assert _verify(restored, registry) == 0  # verified, but still held
    assert HEALTH_ALERT in _codes(restored)
    kept = s3_standin.objects.pop(s3_standin.keys()[0])
    assert _verify(restored, registry, "--release-held") == 1  # one is missing: none released
    assert HEALTH_ALERT in _codes(restored)
    [missing] = [f for f in _findings(capsys) if f["finding"] == "missing"]
    s3_standin.objects[_remote_key(registry, restored, missing["ref_id"])] = kept
    assert _verify(restored, registry, "--release-held") == 0
    assert HEALTH_ALERT not in _codes(restored)


def _findings(capsys) -> list[dict]:
    text = capsys.readouterr().out
    documents, decoder = [], json.JSONDecoder()
    while text.strip():
        document, end = decoder.raw_decode(text.lstrip())
        documents.append(document)
        text = text.lstrip()[end:]
    return documents[-1]["findings"]


def _remote_key(registry, state: Path, ref_id: str) -> str:
    connection = sqlite3.connect(state / "tessera.sqlite3")
    try:
        profile, *names = connection.execute(
            "SELECT profile_id, tenant_namespace, project_namespace, object_key "
            "FROM storage_object_refs WHERE ref_id=?",
            (ref_id,),
        ).fetchone()
    finally:
        connection.close()
    return registry.backend(profile).remote_key(*names)


def test_only_live_held_references_of_the_organization_count(placed):
    def update(sql: str) -> None:
        with sqlite3.connect(placed / "tessera.sqlite3") as connection:
            connection.execute(sql)

    assert _alerts(placed) == []
    update("UPDATE storage_object_refs SET verify_level='unverified'")
    assert _alerts(placed) == []  # held is the signal
    update("UPDATE storage_object_refs SET held=1")
    assert _alerts(placed) == [{"code": HEALTH_ALERT, "severity": "warning"}]
    assert _alerts(placed, "org_other") == []
    update("UPDATE storage_object_refs SET state='deleted'")
    assert _alerts(placed) == []  # verify-refs does not check it, so it could never clear


def test_health_is_unaffected_without_the_table_or_when_it_is_unreadable(tmp_path):
    state = tmp_path / "state"
    initialize_state(state)
    before = _codes(state)
    assert HEALTH_ALERT not in before
    for statement in (
        "DROP TABLE storage_uploads",
        "DROP TABLE storage_object_refs",
        "CREATE TABLE storage_object_refs (unexpected TEXT)",
    ):
        with sqlite3.connect(state / "tessera.sqlite3") as connection:
            connection.execute(statement)
        connection.close()
        assert _alerts(state) == []
    connection = sqlite3.connect(":memory:")
    assert storage_refs_health.alerts(connection, "org_local") == []
    connection.close()
    with pytest.raises(sqlite3.ProgrammingError):
        connection.execute("SELECT 1")
    assert storage_refs_health.alerts(connection, "org_local") == []


def test_health_endpoint_survives_an_unreadable_reference_table(tmp_path, monkeypatch):
    state = tmp_path / "state"
    initialize_state(state)

    def broken(connection):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(storage_refs_health, "_table_exists", broken)
    assert HEALTH_ALERT not in _codes(state)
