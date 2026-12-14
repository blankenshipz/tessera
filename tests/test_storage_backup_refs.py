"""Backups record large remote objects by reference, never by copy."""

from __future__ import annotations

import hashlib
import json
import socket
import sqlite3
import time
from pathlib import Path

import pytest
from test_recovery_artifact_bundle import _placed_object

import tessera_control.recovery as recovery
from tessera_control.storage_refs import (
    ObjectHead,
    StorageRef,
    StorageRefError,
    live_references,
    namespaces,
    new_ref_id,
    opaque_key,
    require_references_restorable,
    verify_remote_references,
)
from tessera_control.store import StoreError, initialize_state

BIG = 256 * 1024 * 1024  # a 256 MiB object: far over the 16 MiB per-object copy cap


def _ref_row(ref_id: str, *, size: int = BIG, kind: str = "s3-compatible-v1", **over) -> dict:
    tenant, project = namespaces("org_local", "dated-data")
    row = {
        "ref_id": ref_id,
        "project_id": "dated-data",
        "artifact_id": None,
        "backend_kind": kind,
        "profile_id": "b2-private-primary",
        "tenant_namespace": tenant,
        "project_namespace": project,
        "object_key": opaque_key(ref_id),
        "object_role": "raw",
        "logical_scope": "dated:test.source",
        "logical_name": "raw/" + ref_id,
        "segment_offset": None,
        "sha256": hashlib.sha256(ref_id.encode()).hexdigest(),
        "size": size,
        "retention_class": "dated_record",
        "state": "active",
        "held": 0,
        "verify_level": "sha256",
        "verified_at": "2026-11-27T00:00:00Z",
        "lock_mode": "governance",
        "retain_until": "2027-11-27T00:00:00Z",
        "data_class": "public",
        "licence_label": None,
        "licence_policy_digest": None,
        "placement_digest": "0" * 64,
        "created_at": "2026-11-27T00:00:00Z",
        "published_at": "2026-11-27T00:00:01Z",
    }
    row.update(over)
    return row


def _insert(state: Path, rows: list[dict]) -> None:
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        names = list(rows[0])
        connection.executemany(
            f"INSERT INTO storage_object_refs ({','.join(names)}) "
            f"VALUES ({','.join('?' for _ in names)})",
            [tuple(row[name] for name in names) for row in rows],
        )


def _state(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    initialize_state(state)
    return state


@pytest.fixture
def no_network(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("network I/O inside backup/restore/verify_restorable")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def test_backup_without_references_keeps_the_legacy_format(tmp_path, no_network):
    state = _state(tmp_path)
    manifest = recovery.backup_state(state, tmp_path / "b")
    assert manifest["format_version"] == 1
    assert "remote_refs" not in manifest and "objects" not in manifest
    assert recovery.verify_restorable(tmp_path / "b")["backup_id"] == manifest["backup_id"]


def test_fifty_thousand_references_back_up_by_aggregate_inside_every_cap(tmp_path, no_network):
    state = _state(tmp_path)
    refs = [_ref_row(new_ref_id()) for _ in range(50_000)]
    _insert(state, refs)
    started = time.monotonic()
    manifest = recovery.backup_state(state, tmp_path / "b")
    assert time.monotonic() - started < recovery.MAX_BACKUP_SECONDS
    assert manifest["format_version"] == recovery.BACKUP_REFS_FORMAT_VERSION
    aggregate = manifest["remote_refs"]["s3-compatible-v1"]
    assert aggregate["count"] == 50_000
    assert aggregate["total_size"] == 50_000 * BIG  # ~13 TB, never against the 1 GiB cap
    assert manifest["objects"] == [] and not (tmp_path / "b" / "objects").exists()
    encoded = (tmp_path / "b" / "manifest.json").read_bytes()
    assert len(encoded) < 4096 < recovery.MAX_MANIFEST_BYTES  # no per-object entries
    assert recovery.verify_restorable(tmp_path / "b")["remote_refs"] == manifest["remote_refs"]


def test_mixed_local_bytes_and_remote_references_round_trip_held_and_unverified(
    tmp_path, no_network
):
    state, artifact, placement = _placed_object(tmp_path)
    _insert(state, [_ref_row(new_ref_id()), _ref_row(new_ref_id(), size=10)])
    backup = tmp_path / "backup"
    manifest = recovery.backup_state(state, backup)
    assert manifest["format_version"] == 3
    assert [entry["artifact_id"] for entry in manifest["objects"]] == [artifact["id"]]
    assert manifest["remote_refs"]["s3-compatible-v1"]["count"] == 2
    recovery.verify_restorable(backup)
    restored = tmp_path / "restored"
    recovery.restore_state(backup, restored)
    with sqlite3.connect(restored / "tessera.sqlite3") as connection:
        rows = connection.execute(
            "SELECT held, verify_level, verified_at, state FROM storage_object_refs"
        ).fetchall()
    assert rows == [(1, "unverified", None, "active")] * 2
    path = restored / "project-artifacts" / placement["tenant"] / placement["project"]
    assert (path / placement["key"]).read_bytes() == b"bundle object bytes"


def _rewrite_manifest(backup: Path, change) -> None:
    path = backup / "manifest.json"
    path.chmod(0o600)
    manifest = json.loads(path.read_text())
    change(manifest)
    path.write_text(json.dumps(manifest, separators=(",", ":"), sort_keys=True) + "\n")


@pytest.mark.parametrize(
    "change",
    [
        lambda m: m["remote_refs"]["s3-compatible-v1"].update(count=1),
        lambda m: m["remote_refs"]["s3-compatible-v1"].update(refs_sha256="f" * 64),
        lambda m: m["remote_refs"]["s3-compatible-v1"].update(total_size=0),
        lambda m: m.update(remote_refs={"unknown-kind-v1": m["remote_refs"]["s3-compatible-v1"]}),
        lambda m: (m.pop("remote_refs"), m.update(format_version=2)),  # hide the references
    ],
)
def test_a_tampered_or_hidden_reference_declaration_is_refused(tmp_path, change, no_network):
    state = _state(tmp_path)
    _insert(state, [_ref_row(new_ref_id()), _ref_row(new_ref_id())])
    backup = tmp_path / "b"
    recovery.backup_state(state, backup)
    _rewrite_manifest(backup, change)
    with pytest.raises(StoreError):
        recovery.verify_restorable(backup)
    with pytest.raises(StoreError):
        recovery.restore_state(backup, tmp_path / "restored")


@pytest.mark.parametrize(
    "over",
    [
        {"backend_kind": "made-up-v9"},
        {"object_key": "a" * 64},  # not the opaque key derived from the ref id
    ],
)
def test_backup_fails_closed_on_unknown_kind_or_identity(tmp_path, over, no_network):
    state = _state(tmp_path)
    _insert(state, [_ref_row(new_ref_id(), **over)])
    with pytest.raises(StoreError, match="storage reference metadata is unsupported"):
        recovery.backup_state(state, tmp_path / "b")


# -- remote verification: separate from backup; fails closed after restore ---------------------


class FakeBackends:
    kind = "s3-compatible-v1"

    def __init__(self):
        self.heads: dict[str, ObjectHead | None] = {}
        self.good: dict[str, bool] = {}
        self.broken: set[str] = set()

    def for_ref(self, ref):
        return self

    def head_ref(self, ref):
        if ref.ref_id in self.broken:
            raise StorageRefError("storage_unavailable", f"{ref.backend_kind} {ref.object_key}")
        return self.heads.get(ref.ref_id)

    def verify_ref(self, ref):
        return self.good.get(ref.ref_id, False)


def test_verify_remote_reports_every_kind_of_finding_with_fixed_text(tmp_path):
    state = _state(tmp_path)
    ids = [new_ref_id() for _ in range(6)]
    _insert(state, [_ref_row(i, size=10, verify_level="unverified", verified_at=None) for i in ids])
    fake = FakeBackends()
    sha = {i: hashlib.sha256(i.encode()).hexdigest() for i in ids}
    ok, missing, short, wrong, unlocked, corrupt = ids
    fake.heads = {
        ok: ObjectHead(10, sha[ok], "governance"),
        short: ObjectHead(9, sha[short], "governance"),
        wrong: ObjectHead(10, "e" * 64, "governance"),
        unlocked: ObjectHead(10, sha[unlocked], "none"),
        corrupt: ObjectHead(10, sha[corrupt], "governance"),
    }
    fake.good = {ok: True, corrupt: False}
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        report = verify_remote_references(connection, fake, level="sha256")
        findings = {item["ref_id"]: item["finding"] for item in report.findings}
        assert findings == {
            missing: "missing",
            short: "size_mismatch",
            wrong: "sha256_mismatch",
            unlocked: "lock_downgrade",
            corrupt: "sha256_mismatch",
        }
        assert report.verified == 1 and report.checked == 6
        levels = dict(connection.execute("SELECT ref_id, verify_level FROM storage_object_refs"))
        assert levels[ok] == "sha256" and levels[missing] == "unverified"
    text = json.dumps(report.to_json())
    assert "http" not in text and "b2-private-primary" in text
    with pytest.raises(StorageRefError, match="storage_refs_unrestorable") as caught:
        require_references_restorable(report)
    assert missing in str(caught.value) and "(missing)" in str(caught.value)


def test_head_level_never_claims_content_and_outage_is_unavailable(tmp_path):
    state = _state(tmp_path)
    a, b = new_ref_id(), new_ref_id()
    _insert(state, [_ref_row(a, size=10), _ref_row(b, size=10)])
    fake = FakeBackends()
    fake.heads = {a: ObjectHead(10, None, "governance")}
    fake.broken = {b}
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        report = verify_remote_references(connection, fake, level="head")
        assert report.verified == 1
        assert report.findings == [
            {
                "backend_kind": "s3-compatible-v1",
                "finding": "unavailable",
                "level": "head",
                "object_key": opaque_key(b),
                "profile_id": "b2-private-primary",
                "ref_id": b,
            }
        ]
        level = connection.execute(
            "SELECT verify_level FROM storage_object_refs WHERE ref_id=?", (a,)
        ).fetchone()
    assert level == ("head",)


def test_deleted_and_aborted_references_are_not_expected_on_the_backend(tmp_path):
    state = _state(tmp_path)
    live, gone, aborted = new_ref_id(), new_ref_id(), new_ref_id()
    _insert(
        state,
        [_ref_row(live), _ref_row(gone, state="deleted"), _ref_row(aborted, state="aborted")],
    )
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        assert [ref.ref_id for ref in live_references(connection)] == [live]
        assert isinstance(live_references(connection)[0], StorageRef)
