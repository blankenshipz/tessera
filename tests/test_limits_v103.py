"""The raised input bounds of schema 103's release: snapshot reads and the worker."""

from __future__ import annotations

import hashlib
import json

import pytest

from tessera_control.artifact_limits import MiB, operator_limits
from tessera_control.snapshots import SnapshotStore
from tessera_control.store import Conflict
from tessera_worker import cpu, runtime

GIB = 1024**3


def _manifest(sizes):
    """Inventory only: no byte of these files exists."""
    entries = [
        {
            "relative_path": f"segments/a.b/{number:05d}.jsonl",
            "size": size,
            "sha256": "a" * 64,
            "provenance": "imported_unverified",
            "classification": "unclassified",
        }
        for number, size in enumerate(sizes)
    ]
    manifest = {
        "root": "synthetic",
        "entries": entries,
        "exclusions": [],
        "total_bytes": sum(sizes),
    }
    return json.dumps(manifest, sort_keys=True, separators=(",", ":"))


def _respond(encoded, *, chunked=True):
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    return SnapshotStore._response(
        {"id": "s", "digest": digest, "manifest_json": encoded, "chunked": int(chunked)}
    )


def test_a_chunked_snapshot_is_bounded_by_the_operator_limit():
    limit = operator_limits().max_artifact_bytes
    assert limit > 3 * GIB
    assert _respond(_manifest([3 * GIB]))["manifest"]["total_bytes"] == 3 * GIB
    assert _respond(_manifest([limit - 1, 1]))["manifest"]["total_bytes"] == limit
    with pytest.raises(Conflict):
        _respond(_manifest([limit, 1]))
    with pytest.raises(Conflict):  # the inline bound is unchanged
        _respond(_manifest([16 * MiB + 1]), chunked=False)


def test_the_bound_follows_the_operator_setting(monkeypatch):
    from tessera_control import snapshots
    from tessera_control.artifact_limits import ArtifactLimits

    monkeypatch.setattr(
        snapshots, "operator_limits", lambda: ArtifactLimits(max_artifact_bytes=32 * GIB)
    )
    assert _respond(_manifest([16 * GIB]))["manifest"]["total_bytes"] == 16 * GIB


def test_the_worker_accepts_a_panel_sized_manifest_and_refuses_one_file_too_many():
    read = cpu.DockerCpuAdapter._manifest_entries
    encoded = _manifest([1] * 1500)
    assert len(encoded) < 4 * MiB
    expected, directories, _digest = read(encoded)
    assert len(expected) == 1500 and directories == {"segments", "segments/a.b"}
    full = _manifest([1] * 10_000)
    assert MiB < len(full) < 4 * MiB
    assert len(read(full)[0]) == 10_000
    with pytest.raises(cpu.CpuError):
        read(_manifest([1] * 10_001))


def test_the_worker_limit_constants():
    assert cpu.MAX_INPUT_FILES == 10_000
    assert cpu.MAX_INPUT_MANIFEST_BYTES == 4 * MiB
    assert runtime.MAX_DESCRIPTOR_BYTES == 16 * MiB
