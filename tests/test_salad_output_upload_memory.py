"""The Salad executor uploads outputs in bounded memory, with every control check unchanged.

Real control stores (``SaladWorld``), no network, no provider. The executor's control port
(``StoreControl``) sends a file of at most 16 MiB as the one request it always sent (same key,
payload and digest, one database write), building it from bounded reads, and a larger file
through the chunked large-artifact upload. The earlier upload is kept here only as
``_whole_file_upload``, to compare peak memory, storage writes and results against it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tracemalloc
from pathlib import Path

import pytest
from salad_campaign_fixture import (  # noqa: F401
    SaladWorld,
    salad_provider_reset,
    salad_spec_v2,
    salad_stage_v2,
)

from tessera_control import artifact_limits
from tessera_control.artifact_limits import CHUNK_BYTES, LEGACY_INLINE_BYTES, MiB
from tessera_control.artifacts import ArtifactStore
from tessera_control.campaign_salad_executor import StoreControl, _key
from tessera_control.large_artifacts import LargeArtifactStore
from tessera_control.project_artifact_store import ProjectArtifactStore
from tessera_control.salad_output_upload import OutputUploadError, single_request_digest
from tessera_control.store import Conflict, canonical_digest

ELEVEN_MB = 11 * 1000 * 1000


def _world(tmp_path: Path, outputs: dict[str, int]) -> SaladWorld:
    """A Salad stage declaring exactly these output files (name: max_bytes), at route_started."""
    tmp_path.mkdir(parents=True, exist_ok=True, mode=0o700)
    world = SaladWorld(tmp_path)
    declared = [
        {"name": f"out{index}", "path": path, "max_bytes": cap}
        for index, (path, cap) in enumerate(sorted(outputs.items()))
    ]
    stage = salad_stage_v2(world.env, "g1", outputs=declared)
    stage["provider_config"]["workload"]["outputs"] = [
        {"name": item["path"], "max_bytes": item["max_bytes"]} for item in declared
    ]
    world.spec = salad_spec_v2(world.env, [stage])
    world.to_route_started()
    return world


def _write(directory: Path, files: dict[str, bytes]) -> list[dict]:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    entries = []
    for name, content in sorted(files.items()):
        (directory / name).write_bytes(content)
        entries.append(
            dict(name=name, sha256=hashlib.sha256(content).hexdigest(), bytes=len(content))
        )
    return entries


def _content(size: int, seed: int = 0) -> bytes:
    """Incompressible-looking bytes of exactly ``size`` (hash-chained 32-byte blocks)."""
    block, out = hashlib.sha256(str(seed).encode()).digest(), bytearray()
    while len(out) < size:
        block = hashlib.sha256(block).digest()
        out += block * 256
    return bytes(out[:size])


def _upload(world: SaladWorld, directory: Path, files: list[dict], partial: bool = False):
    row = world.salad()
    control = StoreControl(world.env.state, world.worker)
    return control.upload_outputs(
        row["lease_id"], row["epoch"], row["operation_id"], directory, files, partial=partial
    )


def _whole_file_upload(world: SaladWorld, directory: Path, files: list[dict]):
    """The executor's earlier upload, verbatim: each file read whole and sent as one base64
    payload through the single-BLOB path, then placement and the manifest."""
    row = world.salad()
    control = StoreControl(world.env.state, world.worker)
    lease_id, epoch, operation_id = row["lease_id"], row["epoch"], row["operation_id"]
    entries = []
    for entry in files:
        data = (Path(directory) / entry["name"]).read_bytes()
        payload = dict(
            expected_epoch=epoch,
            operation_id=operation_id,
            relative_path=entry["name"],
            sha256=entry["sha256"],
            content_base64=base64.b64encode(data).decode("ascii"),
        )
        key = _key("upload-" + entry["name"], operation_id)
        _, uploaded = control.artifacts.upload_artifact(
            control.worker, lease_id, key, canonical_digest(payload), payload
        )
        entries.append(
            dict(
                id=uploaded["id"],
                relative_path=entry["name"],
                sha256=entry["sha256"],
                size=len(data),
            )
        )
    placement = dict(
        expected_epoch=epoch,
        operation_id=operation_id,
        artifacts=[{name: item[name] for name in ("id", "sha256", "size")} for item in entries],
    )
    control.artifacts.commit_project_artifacts(
        control.worker,
        lease_id,
        _key("placement", operation_id),
        canonical_digest(placement),
        placement,
    )
    payload = dict(expected_epoch=epoch, operation_id=operation_id, artifacts=entries)
    return control.artifacts.create_manifest(
        control.worker, lease_id, _key("manifest", operation_id), canonical_digest(payload), payload
    )[1]


def _peak(call) -> tuple[int, object]:
    """Peak traced Python allocation (bytes) above the baseline while ``call`` runs."""
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        base = tracemalloc.get_traced_memory()[0]
        result = call()
        return tracemalloc.get_traced_memory()[1] - base, result
    finally:
        tracemalloc.stop()


def _stored(world: SaladWorld) -> list[tuple[str, str, int, bytes]]:
    rows = world.env.query(
        "SELECT relative_path, sha256, size, content FROM artifacts ORDER BY relative_path"
    )
    return [(r["relative_path"], r["sha256"], r["size"], bytes(r["content"])) for r in rows]


def _shape(manifest: dict) -> dict:
    """What a manifest says about its files and state, without the per-world identities."""
    return dict(
        artifacts=[{k: v for k, v in item.items() if k != "id"} for item in manifest["artifacts"]],
        total_bytes=manifest["total_bytes"],
        status=manifest["status"],
        classification=manifest["classification"],
        partial=manifest.get("partial"),
    )


@pytest.fixture
def small_inline(monkeypatch):
    """Lower the inline bound so files of a few MiB take the chunked large-artifact path
    (Salad outputs are capped at 16 MiB in total, so the real bound is never crossed there)."""
    monkeypatch.setattr(artifact_limits, "LEGACY_INLINE_BYTES", 1 * MiB)


# -- peak memory -------------------------------------------------------------------------


def _written() -> int | None:
    """Bytes this process has caused to be written to storage so far (Linux), else None."""
    try:
        with open("/proc/self/io", encoding="ascii") as handle:
            fields = dict(line.split(": ") for line in handle.read().splitlines() if line)
        return int(fields["write_bytes"])
    except (OSError, KeyError, ValueError):
        return None


def _measured(call) -> tuple[int, int | None, object]:
    """(peak traced bytes, storage bytes written or None, result) of one upload."""
    before = _written()
    peak, result = _peak(call)
    after = _written()
    return peak, None if before is None or after is None else after - before, result


CASES = {
    "one 11 MB output": {"pretrain_state.pt": ELEVEN_MB},
    "four 3 MiB outputs": {f"shard{i}.bin": 3 * MiB + i * 1000 for i in range(4)},
    "one 16 MiB output": {"state.pt": 16 * MiB},
}


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.replace(" ", "-"))
def test_the_upload_keeps_the_old_writes_and_peaks_below_the_whole_file_upload(
    tmp_path, record_property, case
):
    sizes = CASES[case]
    caps = {name: max(size, 4096) for name, size in sizes.items()}
    old_world, new_world = _world(tmp_path / "old", caps), _world(tmp_path / "new", caps)
    contents = {name: _content(size, i) for i, (name, size) in enumerate(sizes.items())}
    files = _write(tmp_path / "out", contents)
    del contents
    old_peak, old_writes, old = _measured(
        lambda: _whole_file_upload(old_world, tmp_path / "out", files)
    )
    new_peak, new_writes, new = _measured(lambda: _upload(new_world, tmp_path / "out", files))
    for name, value in (("old_peak", old_peak), ("new_peak", new_peak)):
        record_property(name, value)
    record_property("old_writes", old_writes)
    record_property("new_writes", new_writes)
    writes = (
        ""
        if old_writes is None or new_writes is None
        else f"; writes {old_writes / MiB:.0f} -> {new_writes / MiB:.0f} MiB"
    )
    print(f"\n{case}: peak {old_peak / MiB:.1f} -> {new_peak / MiB:.1f} MiB{writes}")
    # Same result: identical stored bytes and manifest, and no resumable staging rows.
    assert _shape(new) == _shape(old)
    assert _stored(new_world) == _stored(old_world)
    assert new_world.env.query("SELECT 1 FROM artifact_uploads") == []
    # No whole-file bytes or whole-request JSON beside the request's base64 any more.
    assert new_peak < old_peak * 0.8
    largest = max(sizes.values())
    # The request's base64 and control's decode of it: about 3.7 times the file, so at most
    # about 64 MiB at the 16 MiB bound, whatever the number of files.
    assert new_peak < 4 * largest
    if old_writes is not None and new_writes is not None:
        # One database write per file, as before (not one rewrite of the file per 256 KiB).
        assert new_writes < old_writes * 1.25 + 2 * MiB


def test_a_chunked_upload_peaks_at_a_few_chunks_whatever_the_file_size(
    tmp_path, small_inline, record_property
):
    peaks = {}
    for size in (5 * MiB + 7, 14 * MiB + 3):
        world = _world(tmp_path / f"w{size}", {"weights.pt": 15 * MiB})
        files = _write(tmp_path / f"out{size}", {"weights.pt": _content(size)})
        peaks[size], manifest = _peak(
            lambda w=world, d=tmp_path / f"out{size}", f=files: _upload(w, d, f)
        )
        assert manifest["artifacts"][0]["size"] == size
        # Stored in the chunk store, not as one BLOB; never placed in the project store.
        (row,) = world.env.query("SELECT id, length(content) AS held FROM artifacts")
        assert row["held"] == 0
        assert world.env.query("SELECT 1 FROM project_artifact_placements") == []
        assert world.env.query(
            "SELECT count(*) AS n FROM snapshot_chunks WHERE owner_id=?", row["id"]
        )[0]["n"] == -(-size // CHUNK_BYTES)
    record_property("chunked_peaks", json.dumps(peaks))
    print(
        "\nchunked peaks (MiB): "
        + ", ".join(f"{s / MiB:.0f}: {p / MiB:.1f}" for s, p in peaks.items())
    )
    small, large = peaks.values()
    assert max(small, large) < 4 * CHUNK_BYTES  # bounded by the chunk, not the file
    assert large < small + CHUNK_BYTES  # nearly three times the file, about the same peak


# -- same results, same refusals -------------------------------------------------------------


def test_the_streamed_upload_records_what_the_whole_file_upload_did(tmp_path):
    files_content = {
        "metrics.json": b'{"loss": 0.25}',
        "model.pt": _content(700_000),
        "state.pt": _content(MiB + 300_001, 3),
        "empty.txt": b"",
    }
    caps = {name: 2 * MiB for name in files_content}
    old_world, new_world = _world(tmp_path / "old", caps), _world(tmp_path / "new", caps)
    files = _write(tmp_path / "out", files_content)
    old = _whole_file_upload(old_world, tmp_path / "out", files)
    new = _upload(new_world, tmp_path / "out", files)
    assert _shape(new) == _shape(old)
    assert _stored(new_world) == _stored(old_world)
    for world in (old_world, new_world):
        placed = world.env.query("SELECT sha256, size FROM project_artifact_placements")
        assert sorted((p["sha256"], p["size"]) for p in placed) == sorted(
            (f["sha256"], f["bytes"]) for f in files
        )
    # Every file was the very request the executor always sent: no resumable staging rows.
    assert new_world.env.query("SELECT 1 FROM artifact_uploads") == []


def test_a_partial_upload_takes_the_same_path(tmp_path, monkeypatch):
    world = _world(tmp_path / "w", {"state.bin": 2 * MiB, "result.json": 4096})
    files = _write(tmp_path / "out", {"state.bin": _content(MiB + 5)})
    sent = []
    real = ArtifactStore.upload_artifact

    def counted(self, worker, lease_id, key, digest, payload):
        sent.append(payload["relative_path"])
        return real(self, worker, lease_id, key, digest, payload)

    monkeypatch.setattr(ArtifactStore, "upload_artifact", counted)
    seen = {}

    def manifest(self, worker, lease_id, key, digest, payload):
        seen.update(payload)
        raise Conflict("A partial artifact manifest needs an interrupted attempt.")

    monkeypatch.setattr(ProjectArtifactStore, "create_manifest", manifest)
    with pytest.raises(Conflict):
        _upload(world, tmp_path / "out", files, partial=True)
    # The file went as one request, and the manifest is asked for as partial (control's own
    # records still decide whether it is admitted; see the admission tests).
    assert sent == ["state.bin"]
    assert seen["partial"] is True
    assert [a["relative_path"] for a in seen["artifacts"]] == ["state.bin"]


def test_a_file_that_differs_from_its_entry_is_refused_before_anything_is_sent(tmp_path):
    world = _world(tmp_path / "w", {"model.pt": MiB})
    files = _write(tmp_path / "out", {"model.pt": _content(400_000)})
    (tmp_path / "out" / "model.pt").write_bytes(_content(400_000, seed=9))
    with pytest.raises(OutputUploadError):
        _upload(world, tmp_path / "out", files)
    assert world.env.query("SELECT 1 FROM artifact_uploads") == []
    assert world.env.query("SELECT 1 FROM artifacts") == []
    assert world.env.query("SELECT 1 FROM artifact_manifests") == []


def test_a_file_changed_after_it_was_read_is_refused(tmp_path, monkeypatch):
    world = _world(tmp_path / "w", {"model.pt": 2 * MiB})
    files = _write(tmp_path / "out", {"model.pt": _content(MiB + 600_000)})
    real = ArtifactStore.upload_artifact

    def tamper(self, *args, **kwargs):
        result = real(self, *args, **kwargs)
        with open(tmp_path / "out" / "model.pt", "r+b") as handle:
            handle.seek(MiB + 500_000)
            handle.write(b"\x00" * 10)
        return result

    monkeypatch.setattr(ArtifactStore, "upload_artifact", tamper)
    with pytest.raises(OutputUploadError, match="changed"):
        _upload(world, tmp_path / "out", files)
    # Control kept the verified bytes it was sent; nothing was placed or put in a manifest.
    assert world.env.query("SELECT 1 FROM project_artifact_placements") == []
    assert world.env.query("SELECT 1 FROM artifact_manifests") == []


def test_a_symlinked_output_is_refused(tmp_path):
    world = _world(tmp_path / "w", {"model.pt": MiB})
    files = _write(tmp_path / "elsewhere", {"model.pt": b"x"})
    (tmp_path / "out").mkdir(mode=0o700)
    os.symlink(tmp_path / "elsewhere" / "model.pt", tmp_path / "out" / "model.pt")
    with pytest.raises(OSError):
        _upload(world, tmp_path / "out", files)
    assert world.env.query("SELECT 1 FROM artifact_uploads") == []


# -- retries --------------------------------------------------------------------------------


def test_a_retry_after_a_lost_reply_replays_without_storing_twice(tmp_path, monkeypatch):
    world = _world(tmp_path / "w", {"model.pt": 2 * MiB, "notes.txt": 4096})
    files = _write(tmp_path / "out", {"model.pt": _content(MiB + 11), "notes.txt": b"done"})
    real = ArtifactStore.upload_artifact
    lost: list[str] = []

    def flaky(self, worker, lease_id, key, digest, payload):
        result = real(self, worker, lease_id, key, digest, payload)
        if payload["relative_path"] == "model.pt" and not lost:
            lost.append(key)
            raise ConnectionError("reply lost after control stored the file")
        return result

    monkeypatch.setattr(ArtifactStore, "upload_artifact", flaky)
    with pytest.raises(ConnectionError):
        _upload(world, tmp_path / "out", files)
    assert world.env.query("SELECT 1 FROM artifact_manifests") == []
    manifest = _upload(world, tmp_path / "out", files)  # a fresh control port, as after a restart
    assert [a["relative_path"] for a in manifest["artifacts"]] == ["model.pt", "notes.txt"]
    assert len(world.env.query("SELECT 1 FROM artifacts")) == 2
    # A third call replays: same manifest, nothing new.
    again = _upload(world, tmp_path / "out", files)
    assert again["id"] == manifest["id"]
    assert len(world.env.query("SELECT 1 FROM artifacts")) == 2
    assert len(world.env.query("SELECT 1 FROM artifact_manifests")) == 1


def test_a_retry_after_a_failed_chunk_resumes_the_chunked_upload(
    tmp_path, small_inline, monkeypatch
):
    size = 3 * CHUNK_BYTES + 99
    world = _world(tmp_path / "w", {"weights.pt": 15 * MiB})
    files = _write(tmp_path / "out", {"weights.pt": _content(size)})
    real = LargeArtifactStore.put_chunk
    sent: list[int] = []

    def flaky(self, worker, lease_id, upload_id, seq, payload):
        sent.append(seq)
        if seq == 2 and sent.count(2) == 1:
            raise ConnectionError("control unreachable")
        return real(self, worker, lease_id, upload_id, seq, payload)

    monkeypatch.setattr(LargeArtifactStore, "put_chunk", flaky)
    with pytest.raises(ConnectionError):
        _upload(world, tmp_path / "out", files)
    manifest = _upload(world, tmp_path / "out", files)
    assert sent == [0, 1, 2, 2, 3]  # resumed at the first chunk control does not hold
    assert manifest["artifacts"][0]["size"] == size
    assert _upload(world, tmp_path / "out", files)["id"] == manifest["id"]


@pytest.mark.parametrize("size", [300_000, 3 * MiB + 1], ids=["small", "3MiB"])
def test_a_file_an_earlier_executor_uploaded_whole_is_replayed(tmp_path, size):
    # The request is the very one the earlier executor sent, so control replays its answer.
    world = _world(tmp_path / "w", {"a.bin": 4 * MiB, "b.bin": MiB})
    files = _write(tmp_path / "out", {"a.bin": _content(size), "b.bin": _content(200_000, 1)})
    row = world.salad()
    control = StoreControl(world.env.state, world.worker)
    # The earlier executor sent a.bin whole, then stopped before b.bin and the manifest.
    data = (tmp_path / "out" / "a.bin").read_bytes()
    payload = dict(
        expected_epoch=row["epoch"],
        operation_id=row["operation_id"],
        relative_path="a.bin",
        sha256=files[0]["sha256"],
        content_base64=base64.b64encode(data).decode(),
    )
    control.artifacts.upload_artifact(
        world.worker,
        row["lease_id"],
        _key("upload-a.bin", row["operation_id"]),
        canonical_digest(payload),
        payload,
    )
    manifest = _upload(world, tmp_path / "out", files)
    assert [a["relative_path"] for a in manifest["artifacts"]] == ["a.bin", "b.bin"]
    assert len(world.env.query("SELECT 1 FROM artifacts")) == 2


@pytest.mark.parametrize("size", [300_000, 3 * MiB + 1], ids=["small", "3MiB"])
def test_a_different_file_already_at_the_path_is_still_refused(tmp_path, size):
    world = _world(tmp_path / "w", {"a.bin": 4 * MiB})
    files = _write(tmp_path / "out", {"a.bin": _content(size)})
    row = world.salad()
    control = StoreControl(world.env.state, world.worker)
    other = b"something else"
    payload = dict(
        expected_epoch=row["epoch"],
        operation_id=row["operation_id"],
        relative_path="a.bin",
        sha256=hashlib.sha256(other).hexdigest(),
        content_base64=base64.b64encode(other).decode(),
    )
    control.artifacts.upload_artifact(
        world.worker, row["lease_id"], "earlier", canonical_digest(payload), payload
    )
    with pytest.raises(Conflict, match="immutable"):
        _upload(world, tmp_path / "out", files)
    assert world.env.query("SELECT 1 FROM artifact_manifests") == []


def test_the_bound_that_decides_the_path():
    assert LEGACY_INLINE_BYTES == 16 * MiB  # Salad outputs (16 MiB in total) stay one request


@pytest.mark.parametrize(
    "content", [b"", b"x", b"ab", b"abc", _content(1_000_003)], ids=["0", "1", "2", "3", "1M"]
)
def test_the_streamed_request_digest_is_the_canonical_digest(content):
    fields = dict(
        expected_epoch=7,
        operation_id="a" * 32,
        relative_path="dir/name-1.pt",
        sha256=hashlib.sha256(content).hexdigest(),
    )
    payload = dict(fields, content_base64=base64.b64encode(content).decode("ascii"))
    assert single_request_digest(fields, payload) == canonical_digest(payload)


@pytest.mark.parametrize("size", [13, 3 * MiB + 2], ids=["small", "3MiB"])
def test_an_output_is_the_request_the_executor_always_sent(tmp_path, monkeypatch, size):
    content = b'{"loss": 0.5}' if size == 13 else _content(size)
    world = _world(tmp_path / "w", {"metrics.json": 4 * MiB})
    files = _write(tmp_path / "out", {"metrics.json": content})
    seen = []
    real = ArtifactStore.upload_artifact

    def spy(self, worker, lease_id, key, digest, payload):
        seen.append((key, digest, payload))
        return real(self, worker, lease_id, key, digest, payload)

    monkeypatch.setattr(ArtifactStore, "upload_artifact", spy)
    _upload(world, tmp_path / "out", files)
    row = world.salad()
    expected = dict(
        expected_epoch=row["epoch"],
        operation_id=row["operation_id"],
        relative_path="metrics.json",
        sha256=files[0]["sha256"],
        content_base64=base64.b64encode(content).decode("ascii"),
    )
    assert seen == [
        (_key("upload-metrics.json", row["operation_id"]), canonical_digest(expected), expected)
    ]
    assert world.env.query("SELECT 1 FROM artifact_uploads") == []
