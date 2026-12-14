"""The ``platform.artifacts`` provider behind the storage-provider seam."""

from __future__ import annotations

import shutil

import pytest
from fake_r2 import FakeS3
from platform_storage_fixture import platform_state, registry

from tessera_control import storage_providers
from tessera_control.connector_kit import RawPayload
from tessera_control.dated_rows import DatedRowLog, NewObservation
from tessera_control.platform_artifacts_storage import (
    PlatformArtifactsSettings,
    PlatformArtifactsStorage,
    PlatformArtifactsStorageProvider,
)
from tessera_control.research_data_config import ResearchDataConfig
from tessera_control.storage_providers import (
    StorageReplication,
    StorageUnavailable,
    describe_storage,
    resolve_storage,
)

CID = "local.files"


def _obs(value, known_at):
    return NewObservation(
        entity="e1",
        field="close",
        event_time="2026-01-02T21:00:00Z",
        known_at=known_at,
        source=CID,
        payload_sha256="a" * 64,
        value=value,
    )


def _storage(tmp_path, fake, **settings):
    state = platform_state(tmp_path)
    return state, PlatformArtifactsStorageProvider.open(
        data_root=tmp_path / "data",
        settings=PlatformArtifactsSettings(**settings),
        secrets={},
        state_dir=state,
        registry=registry(state, fake),
    )


def _ingest(storage, values):
    log = storage.log(CID)
    for value in values:
        known = f"2026-01-{int(value) + 2:02d}T00:00:00Z"
        log.append([_obs(value, known)], recorded_at=known)
    custody = storage.custody(CID)
    for value in values:
        custody.keep(
            RawPayload(f"file:{value}", f"raw {value}".encode(), "2026-01-03T00:00:00Z"), CID
        )


def test_registered_behind_the_seam_and_resolved_with_the_state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_providers, "_entry_points", lambda group: [])
    state = platform_state(tmp_path)
    config = ResearchDataConfig(
        data_root=str(tmp_path / "data"), storage={"provider": "platform.artifacts"}
    )
    storage = resolve_storage(state, config)
    assert isinstance(storage, PlatformArtifactsStorage) and isinstance(storage, StorageReplication)
    listed = {p["provider_id"]: p for p in describe_storage(state, config)["providers"]}
    assert listed["platform.artifacts"]["active"] and listed["local"]["active"] is False
    assert "example-private-bucket" not in str(listed) and "redacted" in repr(storage)
    bad = ResearchDataConfig(
        data_root=str(tmp_path / "data"),
        storage={"provider": "platform.artifacts", "settings": {"bucket": "b"}},
    )
    with pytest.raises(StorageUnavailable, match="settings are invalid"):
        resolve_storage(state, bad)


def test_sync_places_blobs_then_append_only_segments_and_reads_through(tmp_path):
    fake = FakeS3()
    _state, storage = _storage(tmp_path, fake)
    _ingest(storage, [1.0, 2.0])
    first = storage.sync_connector(CID)
    assert first["objects_written"] == 2 + 1 + 1  # two blobs, the raw index, one log segment
    assert storage.sync_connector(CID)["objects_written"] == 0  # idempotent
    _ingest(storage, [3.0])
    second = storage.sync_connector(CID)
    assert second["objects_written"] == 1 + 1 + 1  # one new blob and one segment each
    segments = storage.publisher.find("dated:local.files", "log/rows.jsonl")
    assert [s.segment_offset for s in segments][0] == 0 and len(segments) == 2
    assert all(s.retention_class == "dated_record" for s in segments)
    assert not any("local.files" in key or "rows" in key for key in fake.keys())
    log_bytes = (tmp_path / "data/logs" / CID / "rows.jsonl").read_bytes()
    raw_before = sorted(p.name for p in (tmp_path / "data/custody" / CID).rglob("*") if p.is_file())
    shutil.rmtree(tmp_path / "data")
    assert storage.has_log(CID)
    log = storage.log(CID)  # rebuilt from two hashed segments, chain intact
    assert (tmp_path / "data/logs" / CID / "rows.jsonl").read_bytes() == log_bytes
    assert len(log) == 3 and log.head_digest == DatedRowLog(log.path).head_digest
    custody = storage.custody(CID)
    raw_after = sorted(p.name for p in (tmp_path / "data/custody" / CID).rglob("*") if p.is_file())
    assert raw_after == raw_before and len(custody.index()) == 3


def test_a_rewritten_local_log_fails_closed(tmp_path):
    fake = FakeS3()
    _state, storage = _storage(tmp_path, fake)
    _ingest(storage, [1.0])
    storage.sync_connector(CID)
    path = tmp_path / "data/logs" / CID / "rows.jsonl"
    path.write_bytes(path.read_bytes().replace(b"1.0", b"9.0"))
    with pytest.raises(StorageUnavailable, match="diverged from its placed copy"):
        storage.sync_connector(CID)


def test_a_corrupt_placed_segment_never_reaches_the_working_copy(tmp_path):
    fake = FakeS3()
    _state, storage = _storage(tmp_path, fake)
    _ingest(storage, [1.0])
    storage.sync_connector(CID)
    [segment] = storage.publisher.find("dated:local.files", "log/rows.jsonl")
    key = storage.publisher.registry.for_ref(segment).remote_key(
        segment.tenant_namespace, segment.project_namespace, segment.object_key
    )
    fake.corrupt(key, b"x" * segment.size)
    shutil.rmtree(tmp_path / "data")
    with pytest.raises(StorageUnavailable, match="sha256 mismatch"):
        storage.log(CID)
    assert not (tmp_path / "data/logs" / CID / "rows.jsonl").exists()
    assert storage.publisher.get(segment.ref_id).state == "degraded"


def test_cuts_are_placed_as_dated_cut_and_a_changed_file_is_refused(tmp_path):
    fake = FakeS3()
    _state, storage = _storage(tmp_path, fake)
    cut_id = "dreq_" + "1" * 32
    directory = storage.cut_directory(cut_id)
    directory.mkdir(parents=True)
    (directory / "dated-rows.jsonl").write_bytes(b'{"row": 1}\n')
    (directory / "dated-rows.json").write_bytes(b'{"rows": 1}')
    assert storage.publish_cut(cut_id)["objects_written"] == 2
    refs = storage.publisher.find(f"cut:{cut_id}")
    assert {r.retention_class for r in refs} == {"dated_cut"}
    shutil.rmtree(directory)
    assert (storage.cut_directory(cut_id) / "dated-rows.jsonl").read_bytes() == b'{"row": 1}\n'
    (directory / "dated-rows.json").write_bytes(b'{"rows": 2}')
    with pytest.raises(StorageUnavailable, match="differs"):
        storage.publish_cut(cut_id)


def test_a_licensed_connector_cannot_place_raw_bytes_without_the_gate(tmp_path):
    fake = FakeS3()
    state = platform_state(tmp_path)
    storage = PlatformArtifactsStorageProvider.open(
        data_root=tmp_path / "data",
        settings=PlatformArtifactsSettings(licensed_connectors={CID: "vendor-x"}),
        secrets={},
        state_dir=state,
        registry=registry(state, fake),
        admission=lambda request, connection: (_ for _ in ()).throw(
            storage_providers.StorageUnavailable("gate says no")
        ),
    )
    _ingest(storage, [1.0])
    with pytest.raises(StorageUnavailable, match="gate says no"):
        storage.sync_connector(CID)
    assert fake.keys() == []
