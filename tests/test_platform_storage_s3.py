"""s3-compatible-v1 backend, profiles, registry and streaming publication.

Everything runs against the in-memory FakeS3 (httpx.MockTransport): no network, no bucket.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import tracemalloc

import httpx
import pytest
from fake_r2 import S3_BUCKET, S3_HOST, S3_KEY_ID, S3_REGION, S3_SECRET, FakeS3
from platform_storage_fixture import (
    PRIVATE_DETAILS,
    SECRET_VALUES,
    backends_config,
    platform_state,
    registry,
)

from tessera_control import recovery
from tessera_control.project_artifacts import (
    FilesystemProjectArtifactBackend,
    ProjectArtifactStorageError,
    verify_project_artifact_placement,
)
from tessera_control.s3_compatible import (
    S3BackendError,
    S3CompatibleBackend,
    S3CompatibleClient,
    S3Credentials,
    UploadProgress,
    put_stream,
)
from tessera_control.storage_backends import (
    BackendRegistry,
    StorageBackendConfigError,
    describe_backends,
    load_backends_config,
)
from tessera_control.storage_publish import StoragePublisher
from tessera_control.storage_refs import StorageRefError, verify_remote_references

MIB = 1024 * 1024


def _client(fake: FakeS3) -> S3CompatibleClient:
    return S3CompatibleClient(
        endpoint_host=S3_HOST,
        bucket=S3_BUCKET,
        region=S3_REGION,
        credentials=S3Credentials(S3_KEY_ID, S3_SECRET),
        profile_id="b2-private-primary",
        transport=fake.transport(),
    )


def _backend(fake: FakeS3, **over) -> S3CompatibleBackend:
    options = {"profile_id": "b2-private-primary", "prefix": "garage", "part_size": 1024}
    options.update(over)
    return S3CompatibleBackend(_client(fake), min_part_size=1, **options)


def _no_private_text(text: str) -> None:
    for value in (*SECRET_VALUES, *PRIVATE_DETAILS, "https://"):
        assert value not in text, value


class Pattern(io.RawIOBase):
    """``size`` deterministic bytes produced on demand (never held in memory)."""

    def __init__(self, size: int, seed: int = 7):
        self.size, self.pos, self.seed = size, 0, seed

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        count = min(len(buffer), self.size - self.pos)
        block = bytes((self.seed + i) % 251 for i in range(256))
        for offset in range(0, count, 256):
            piece = block[: min(256, count - offset)]
            buffer[offset : offset + len(piece)] = piece
        self.pos += count
        return count

    @classmethod
    def digest(cls, size: int, seed: int = 7) -> str:
        source, digest = cls(size, seed), hashlib.sha256()
        while chunk := source.read(MIB):
            digest.update(chunk)
        return digest.hexdigest()


# -- profiles and the registry ------------------------------------------------------------------


def test_profiles_load_strictly_and_list_without_private_details(tmp_path):
    state = platform_state(tmp_path)
    config = load_backends_config(state)
    listed = describe_backends(config)
    assert listed["placement"]["dated_record"] == "b2-private-primary"
    assert listed["profiles"][0]["lock"] == {"mode": "governance", "retain_days": 365}
    _no_private_text(json.dumps(listed))


@pytest.mark.parametrize(
    ("change", "fragment"),
    [
        (lambda c: c["profiles"]["b2-private-primary"].update(extra=1), "not valid"),
        (lambda c: c["profiles"]["b2-private-primary"].update(audience="public"), "not valid"),
        (
            lambda c: c["profiles"]["b2-private-primary"]["credentials"].update(
                secret_access_key="inline-secret-value"
            ),
            "inline credential",
        ),
        (
            lambda c: c["profiles"]["b2-private-primary"].update(endpoint_host="s3.salad.example"),
            "compute provider",
        ),
        (
            lambda c: c["profiles"]["b2-private-primary"].update(lock={"mode": "governance"}),
            "retain_days",
        ),
        (lambda c: c["placement"].update(dated_record="nope"), "unknown profile"),
        (lambda c: c["placement"].update(hot_tier="b2-private-primary"), "unknown class"),
    ],
)
def test_profile_loader_refuses_unsafe_config(tmp_path, change, fragment):
    config = backends_config()
    change(config)
    state = platform_state(tmp_path, config)
    with pytest.raises(StorageBackendConfigError, match=fragment):
        load_backends_config(state)


def test_profile_file_and_secrets_must_be_private(tmp_path):
    state = platform_state(tmp_path)
    os.chmod(state / "storage-backends.json", 0o644)
    with pytest.raises(StorageBackendConfigError, match="unsafe"):
        load_backends_config(state)
    os.chmod(state / "storage-backends.json", 0o600)
    os.chmod(state / "storage-backend-secrets" / "b2-uploader-secret", 0o644)
    with pytest.raises(StorageBackendConfigError, match="unsafe") as caught:
        BackendRegistry(state).backend("b2-private-primary")
    for value in SECRET_VALUES:  # the credential-ref name may be shown; its value never
        assert value not in str(caught.value)


def test_registry_dispatches_on_the_reference_kind_and_profile(tmp_path):
    state = platform_state(tmp_path)
    fake = FakeS3()
    reg = registry(state, fake)
    backend = reg.backend("b2-private-primary")
    assert backend is reg.backend("b2-private-primary") and backend.kind == "s3-compatible-v1"
    with pytest.raises(StorageRefError, match="storage_profile_unknown"):
        reg.backend("r2-private-replica")
    with pytest.raises(StorageRefError, match="storage_kind_mismatch"):
        reg.backend("b2-private-primary", "filesystem-local-v1")
    assert reg.placement_profile("dated_cut") == "b2-private-primary"
    _no_private_text(repr(backend) + repr(backend.client))


def test_binding_refuses_a_public_bucket_or_a_missing_lock(tmp_path):
    state = platform_state(tmp_path)
    assert registry(state, FakeS3()).check_binding("b2-private-primary")["lock_mode"] == (
        "governance"
    )
    with pytest.raises(StorageRefError, match="storage_bucket_public"):
        registry(state, FakeS3(public=True)).check_binding("b2-private-primary")
    with pytest.raises(StorageRefError, match="storage_lock_missing"):
        registry(state, FakeS3(lock_mode=None)).check_binding("b2-private-primary")


# -- client and backend ------------------------------------------------------------------------


def test_small_object_round_trip_conditional_create_and_ranged_read():
    fake = FakeS3()
    client = _client(fake)
    content = b"dated rows " * 10
    sha = hashlib.sha256(content).hexdigest()
    assert put_stream(client, "k/a", io.BytesIO(content), sha256=sha, size=len(content)) == (
        "created"
    )
    assert put_stream(client, "k/a", io.BytesIO(content), sha256=sha, size=len(content)) == (
        "existing"
    )
    other = b"x" * len(content)
    with pytest.raises(S3BackendError, match="a different object already exists"):
        put_stream(
            client, "k/a", io.BytesIO(other), sha256=hashlib.sha256(other).hexdigest(), size=110
        )
    assert client.get("k/a", expected_sha256=sha) == content
    assert client.get_range("k/a", 6, 9) == b"rows"
    assert client.head("k/a").sha256 == sha
    assert all("content-md5" in r.headers for r in fake.requests if r.method == "PUT")


def test_multipart_upload_records_part_digests_and_reads_back():
    fake = FakeS3()
    backend = _backend(fake)
    content = os.urandom(3000)
    parts, created = [], []
    result = put_stream(
        backend.client,
        "garage/v1/x",
        io.BytesIO(content),
        sha256=hashlib.sha256(content).hexdigest(),
        size=3000,
        part_size=1024,
        min_part_size=1,
        on_create=created.append,
        on_part=parts.append,
    )
    assert result == "created" and len(created) == 1
    assert [p["number"] for p in parts] == [1, 2, 3]
    assert [p["size"] for p in parts] == [1024, 1024, 952]
    assert parts[0]["sha256"] == hashlib.sha256(content[:1024]).hexdigest()
    assert backend.client.get("garage/v1/x") == content


def test_a_declared_digest_mismatch_aborts_the_multipart_upload():
    fake = FakeS3()
    backend = _backend(fake)
    content = os.urandom(2500)
    with pytest.raises(S3BackendError, match="sha256 mismatch"):
        put_stream(
            backend.client,
            "garage/v1/y",
            io.BytesIO(content),
            sha256="0" * 64,
            size=2500,
            part_size=1024,
            min_part_size=1,
        )
    assert fake.uploads == {} and "garage/v1/y" not in fake.objects


def test_multipart_resume_continues_and_a_changed_part_fails_closed():
    fake = FakeS3(fail_with=500, fail_on="PUT?partNumber&uploadId")
    backend = _backend(fake)
    content = os.urandom(3000)
    sha = hashlib.sha256(content).hexdigest()
    progress = UploadProgress(parts=[])

    def created(upload_id):
        progress.upload_id, progress.parts = upload_id, []

    with pytest.raises(S3BackendError, match="HTTP 500"):
        put_stream(
            backend.client,
            "garage/v1/z",
            io.BytesIO(content),
            sha256=sha,
            size=3000,
            part_size=1024,
            min_part_size=1,
            on_create=created,
            on_part=progress.parts.append,
            keep_on_error=True,
        )
    assert progress.upload_id in fake.uploads  # kept for resume
    fake.fail_with = None
    first = {
        "number": 1,
        "etag": backend.client.upload_part("garage/v1/z", progress.upload_id, 1, content[:1024]),
        "sha256": hashlib.sha256(content[:1024]).hexdigest(),
        "size": 1024,
    }
    progress.parts = [first]
    changed = b"\x00" + content[1:]
    with pytest.raises(S3BackendError, match="resumed part sha256 mismatch"):
        put_stream(
            backend.client,
            "garage/v1/z",
            io.BytesIO(changed),
            sha256=sha,
            size=3000,
            part_size=1024,
            min_part_size=1,
            resume=UploadProgress(progress.upload_id, list(progress.parts)),
        )
    assert fake.uploads == {}  # an integrity failure aborts


def test_resume_completes_an_interrupted_upload():
    fake = FakeS3()
    backend = _backend(fake)
    content = os.urandom(3000)
    sha = hashlib.sha256(content).hexdigest()
    upload_id = backend.client.create_multipart(
        "garage/v1/r", sha256=sha, size=3000, lock_mode="none", retain_until=None
    )
    etag = backend.client.upload_part("garage/v1/r", upload_id, 1, content[:1024])
    done = [
        {
            "number": 1,
            "etag": etag,
            "sha256": hashlib.sha256(content[:1024]).hexdigest(),
            "size": 1024,
        }
    ]
    before = len(fake.requests)
    put_stream(
        backend.client,
        "garage/v1/r",
        io.BytesIO(content),
        sha256=sha,
        size=3000,
        part_size=1024,
        min_part_size=1,
        resume=UploadProgress(upload_id, done),
    )
    sent_parts = [r for r in fake.requests[before:] if "partNumber" in r.url.params]
    assert [r.url.params["partNumber"] for r in sent_parts] == ["2", "3"]
    assert backend.client.get("garage/v1/r") == content


def test_streamed_upload_and_read_hold_bounded_memory():
    fake = FakeS3(keep_bytes=False)
    backend = _backend(fake, part_size=8 * MIB)
    size = 96 * MIB
    tracemalloc.start()
    try:
        put_stream(
            backend.client,
            "garage/v1/big",
            Pattern(size),
            sha256=Pattern.digest(size),
            size=size,
            part_size=8 * MIB,
            min_part_size=1,
        )
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 40 * MIB, peak  # a few parts at most, never the whole 96 MiB
    assert backend.client.head("garage/v1/big").size == size


def test_filesystem_streaming_is_bounded_and_bytes_methods_are_unchanged(tmp_path):
    backend = FilesystemProjectArtifactBackend(tmp_path / "objects")
    size = 48 * MIB
    tracemalloc.start()
    try:
        placement = backend.stage_stream(
            "t", "p", "a-big", Pattern(size), Pattern.digest(size), size
        )
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 16 * MIB, peak
    assert backend.verify("t", "p", "a-big", placement)
    assert backend.head("t", "p", "a-big").size == size
    sink = io.BytesIO()
    small = b"small object"
    sha = hashlib.sha256(small).hexdigest()
    stage = backend.stage("t", "p", "a-small", sha, small)
    committed = backend.commit(stage)
    assert backend.read("t", "p", "a-small", committed) == small  # bytes path unchanged
    backend.read_stream("t", "p", "a-small", committed, sink)
    assert sink.getvalue() == small
    verify_project_artifact_placement(backend, "t", "p", "a-small", committed)
    with pytest.raises(ProjectArtifactStorageError, match="checksum does not match"):
        backend.stage_stream("t", "p", "a-bad", io.BytesIO(small), "0" * 64, len(small))


def test_s3_backend_meets_the_project_artifact_contract_with_hashed_inspect():
    fake = FakeS3()
    backend = _backend(fake, lock_mode="none")
    content = b"lease output"
    sha = hashlib.sha256(content).hexdigest()
    placement = backend.commit(backend.stage("org_local", "proj", "artifact_1", sha, content))
    assert backend.read("org_local", "proj", "artifact_1", placement) == content
    assert backend.inspect("org_local", "proj", "artifact_1", sha, len(content)) == placement
    verify_project_artifact_placement(backend, "org_local", "proj", "artifact_1", placement)
    key = backend.remote_key(
        placement.tenant_namespace, placement.project_namespace, placement.object_key
    )
    fake.corrupt(key, b"x" * len(content))  # right size and metadata, wrong bytes
    assert backend.head("org_local", "proj", "artifact_1").size == len(content)
    assert not backend.verify("org_local", "proj", "artifact_1", placement)  # HEAD is not enough
    with pytest.raises(ProjectArtifactStorageError):
        verify_project_artifact_placement(backend, "org_local", "proj", "artifact_1", placement)
    assert backend.delete("org_local", "proj", "artifact_1", placement) is True


def test_provider_errors_never_carry_endpoint_bucket_or_credentials():
    fake = FakeS3(fail_with=500)
    client = _client(fake)
    with pytest.raises(S3BackendError) as failed:
        client.head("garage/v1/" + "a" * 64)
    assert str(failed.value).endswith("'" + "a" * 64 + "': HTTP 500")
    fake.fail_with, fake.raise_transport = None, True
    with pytest.raises(S3BackendError) as transport:
        client.get("garage/v1/" + "b" * 64)
    for text in (str(failed.value), str(transport.value), repr(client)):
        _no_private_text(text)
        assert "garage" not in text  # the operator prefix stays private too


# -- publication through a reference row ------------------------------------------------------


def _publisher(tmp_path, fake=None, **over):
    state = platform_state(tmp_path)
    reg = registry(state, fake or FakeS3())
    return state, StoragePublisher(state, reg, **over)


def _publish(publisher, content: bytes, **over):
    options = {
        "sha256": hashlib.sha256(content).hexdigest(),
        "size": len(content),
        "project_id": "dated-data",
        "retention_class": "dated_record",
        "object_role": "raw",
        "logical_scope": "dated:test.source",
        "logical_name": "raw/one",
        "data_class": "public",
    }
    options.update(over)
    return publisher.publish(io.BytesIO(content), **options)


def test_publish_streams_through_a_reservation_and_records_parts_not_bytes(tmp_path):
    fake = FakeS3()
    state, publisher = _publisher(tmp_path, fake)
    content = os.urandom(11 * MIB)  # three 5 MiB parts
    ref = _publish(publisher, content)
    assert ref.state == "active" and ref.verify_level == "head" and ref.lock_mode == "governance"
    assert ref.retain_until is not None
    key = f"garage/v1/{ref.tenant_namespace}/{ref.project_namespace}/{ref.object_key}"
    assert fake.keys() == [key] and "dated" not in key and "test.source" not in key
    [upload] = publisher.uploads("completed")
    parts = json.loads(upload["parts_json"])
    assert [p["size"] for p in parts] == [5 * MIB, 5 * MIB, MIB]
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        dump = "\n".join(connection.iterdump())
    _no_private_text(dump)
    assert content[:64].hex() not in dump
    sink = io.BytesIO()
    assert publisher.read_to(ref, sink) == len(content) and sink.getvalue() == content
    assert publisher.get(ref.ref_id).verify_level == "sha256"
    assert publisher.read_range(publisher.get(ref.ref_id), 5, 4) == content[5:9]


def test_no_sqlite_write_lock_is_held_while_bytes_are_sent(tmp_path):
    fake = FakeS3()
    state = platform_state(tmp_path)
    probes = []

    def handler(request):
        if request.method == "PUT":
            other = sqlite3.connect(state / "tessera.sqlite3", timeout=0)
            try:
                other.execute("BEGIN IMMEDIATE")
                other.execute("ROLLBACK")
                probes.append("free")
            except sqlite3.OperationalError:
                probes.append("locked")
            finally:
                other.close()
        return fake.handle(request)

    reg = BackendRegistry(state, transport=httpx.MockTransport(handler), min_part_size=1)
    publisher = StoragePublisher(state, reg)
    _publish(publisher, os.urandom(6 * MIB))
    assert probes and set(probes) == {"free"}


def test_a_failed_publish_is_aborted_and_a_dropped_one_can_resume(tmp_path):
    fake = FakeS3()
    state, publisher = _publisher(tmp_path, fake)
    content = os.urandom(11 * MIB)
    with pytest.raises(S3BackendError, match="sha256 mismatch"):
        _publish(publisher, content, sha256="1" * 64)
    [aborted] = publisher.uploads("aborted")
    assert publisher.get(aborted["ref_id"]).state == "aborted" and fake.uploads == {}
    fake.fail_with, fake.fail_on = 503, "POST?uploadId"  # the complete call drops
    with pytest.raises(S3BackendError, match="HTTP 503"):
        _publish(publisher, content, logical_name="raw/two")
    [open_upload] = publisher.uploads("open")
    assert publisher.get(open_upload["ref_id"]).state == "publishing"
    fake.fail_with = None
    ref = publisher.resume(open_upload["upload_id"], io.BytesIO(content))
    assert ref.state == "active" and publisher.uploads("open") == []
    assert ref.ref_id == open_upload["ref_id"]


def test_dated_licensed_is_refused_without_the_gate(tmp_path):
    _state, publisher = _publisher(tmp_path)
    with pytest.raises(StorageRefError, match="licence_gate_required"):
        _publish(
            publisher,
            b"vendor bytes",
            retention_class="dated_licensed",
            data_class="licensed",
            licence_label="vendor-x",
        )


def test_delete_needs_a_tombstone_and_a_lock_defers_it(tmp_path):
    fake = FakeS3()
    _state, publisher = _publisher(tmp_path, fake)
    ref = _publish(publisher, b"locked object")
    with pytest.raises(StorageRefError, match="storage_ref_not_tombstoned"):
        publisher.delete(ref.ref_id)
    publisher.tombstone(ref.ref_id)
    assert publisher.delete(ref.ref_id) == "deferred"
    assert publisher.get(ref.ref_id).state == "delete_deferred"
    key = next(iter(fake.objects))
    fake.objects[key][1]["x-amz-object-lock-retain-until-date"] = "2026-01-01T00:00:00Z"
    assert publisher.delete(ref.ref_id) == "deleted" and fake.keys() == []


def test_published_references_back_up_by_reference_and_verify_against_the_backend(tmp_path):
    fake = FakeS3()
    state, publisher = _publisher(tmp_path, fake)
    first = _publish(publisher, b"first object")
    second = _publish(publisher, b"second object", logical_name="raw/two")
    manifest = recovery.backup_state(state, tmp_path / "backup")
    assert manifest["remote_refs"]["s3-compatible-v1"]["count"] == 2
    restored = tmp_path / "restored"
    recovery.restore_state(tmp_path / "backup", restored)
    key = f"garage/v1/{second.tenant_namespace}/{second.project_namespace}/{second.object_key}"
    fake.corrupt(key, b"tampered byte")
    with sqlite3.connect(restored / "tessera.sqlite3") as connection:
        report = verify_remote_references(connection, registry(state, fake), level="sha256")
    assert [(f["ref_id"], f["finding"]) for f in report.findings] == [
        (second.ref_id, "sha256_mismatch")
    ]
    assert report.verified == 1 and first.ref_id not in json.dumps(report.findings)


# -- the operator CLI ---------------------------------------------------------------------------


def test_storage_cli_lists_backends_and_gates_on_verify(tmp_path, capsys):
    from tessera_control.cli import parser
    from tessera_control.storage_cli import run

    fake = FakeS3()
    state, publisher = _publisher(tmp_path, fake)
    ref = _publish(publisher, b"cli object")
    arguments = parser().parse_args(["storage", "backends", "--state-dir", str(state)])
    assert run(arguments, registry=registry(state, fake)) == 0
    _no_private_text(capsys.readouterr().out)
    arguments = parser().parse_args(["storage", "verify-refs", "--state-dir", str(state)])
    assert run(arguments, registry=registry(state, fake)) == 0
    assert json.loads(capsys.readouterr().out)["verified"] == 1
    fake.objects.clear()
    assert run(arguments, registry=registry(state, fake)) == 1
    captured = capsys.readouterr()
    assert "storage_refs_unrestorable" in captured.err and ref.ref_id in captured.err
    _no_private_text(captured.out + captured.err)
