"""Large stage outputs (bytes in the chunk store) placed on a bucket, and uploads continued.

Backend: the local S3 stand-in over a loopback socket, as in test_stage_output_storage."""

# ruff: noqa: F811
from __future__ import annotations

import hashlib
import io
import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from platform_storage_fixture import R2_PROFILE, r2_state, standin_registry
from s3_standin import Fault, s3_standin  # noqa: F401
from test_stage_output_storage import ORG, PROJECT, _add_label, _raw, _refs, _seed, _sha

from tessera_control import snapshot_chunks, stage_output_storage
from tessera_control.stage_output_storage import (
    AGED_IN_PROGRESS_SECONDS,
    RESUME_LEASE_SECONDS,
    fetch_stage_output,
    place_stage_outputs,
    report_failed,
    stage_output_status,
)
from tessera_control.storage_placement_run import placement_run

CHUNK = 64  # stands in for the store's 4 MiB
PART = 100  # stands in for the profile's part size; deliberately not a multiple of CHUNK
BIG = bytes(range(256)) * 2 + b"tail"  # 516 bytes: 9 chunks, 6 parts


@pytest.fixture
def world(tmp_path, s3_standin, monkeypatch):
    monkeypatch.setattr(snapshot_chunks, "CHUNK_BYTES", CHUNK)
    state = r2_state(tmp_path, s3_standin)
    registry = standin_registry(state, s3_standin)
    registry.backend(R2_PROFILE).part_size = PART
    return state, s3_standin, registry


def _store_chunks(state, artifact_id: str, content: bytes, path: str = "out/big.bin") -> None:
    connection = _raw(state)
    try:
        for seq, start in enumerate(range(0, len(content), CHUNK)):
            part = content[start : start + CHUNK]
            connection.execute(
                "INSERT INTO snapshot_chunks (owner_id, seq, relative_path, offset, size, "
                "sha256, content) VALUES (?,?,?,?,?,?,?)",
                (artifact_id, seq, path, start, len(part), _sha(part), part),
            )
    finally:
        connection.close()


def _seed_big(state, content: bytes = BIG, **over) -> str:
    """An output as the worker upload leaves it: empty ``content``, bytes in the chunk store."""
    artifact = _seed(state, {"big": content}, stored={"big": b""}, **over)["big"]
    _store_chunks(state, artifact, content)
    return artifact


def _sql(state, statement: str, *params) -> None:
    connection = _raw(state)
    try:
        connection.execute(statement, params)
    finally:
        connection.close()


def _place(world, **over):
    state, _standin, registry = world
    return place_stage_outputs(state, registry=registry, **over)


def _operations(standin) -> list[str]:
    names = []
    for seen in standin.requests:
        query = "partNumber" if "partNumber" in seen.raw_query else seen.raw_query.split("=")[0]
        names.append(f"{seen.method} {query}".strip())
    return names


# -- chunked bytes ------------------------------------------------------------------------------


def test_a_chunked_output_is_placed_in_parts_and_verified(world):
    state, standin, registry = world
    artifact = _seed_big(state)
    report = _place(world)
    assert report["counts"] == {"verified": 1} and not report_failed(report)
    [ref] = _refs(state)
    assert (ref["state"], ref["verify_level"]) == ("active", "sha256")
    assert ref["artifact_id"] == artifact and ref["size"] == len(BIG)
    [key] = standin.keys()
    assert standin.objects[key].body == BIG and standin.uploads == {}
    assert _operations(standin) == ["POST uploads", *["PUT partNumber"] * 6, "POST uploadId"] + [
        "HEAD",
        "GET",
    ]
    assert stage_output_status(state)["outputs"][0]["status"] == "verified"
    sink = io.BytesIO()
    fetch_stage_output(
        state, org_id=ORG, project_id=PROJECT, sha256=_sha(BIG), sink=sink, registry=registry
    )
    assert sink.getvalue() == BIG


def test_a_chunked_output_that_fits_one_part_is_a_single_put(world):
    state, standin, _ = world
    small = b"x" * (PART - 1)  # two chunks, one part
    _seed_big(state, small)
    assert _place(world)["counts"] == {"verified": 1}
    assert _operations(standin) == ["PUT", "HEAD", "GET"]


def test_inline_and_chunked_outputs_go_through_the_same_run(world):
    state, standin, registry = world
    _seed(state, {"small": b"inline bytes", "empty": b""})
    _seed_big(state, campaign="camp-2")
    receipt = placement_run(state, registry=registry)
    assert receipt["counts"] == {"verified": 3} and receipt["exit_code"] == 0
    assert {o.body for o in standin.objects.values()} == {b"inline bytes", b"", BIG}


@pytest.mark.parametrize(
    "damage",
    [
        "UPDATE snapshot_chunks SET content=zeroblob(size) WHERE seq=3",
        "UPDATE snapshot_chunks SET size=size-1, content=substr(content,2) WHERE seq=3",
        "DELETE FROM snapshot_chunks WHERE seq=3",
        "DELETE FROM snapshot_chunks WHERE seq=8",
        "DELETE FROM snapshot_chunks",
        "UPDATE snapshot_chunks SET relative_path='out/other.bin' WHERE seq=3",
        "UPDATE artifacts SET size=size+1",
    ],
)
def test_damaged_chunks_are_local_corrupt_and_nothing_is_sent(world, damage):
    state, standin, _ = world
    _seed_big(state)
    _sql(state, damage)
    for dry_run in (True, False):
        report = _place(world, dry_run=dry_run)
        assert report["counts"] == {"local_corrupt": 1} and report_failed(report)
    assert standin.requests == [] and _refs(state) == []


def test_chunks_that_hash_but_are_another_file_are_local_corrupt(world):
    state, standin, _ = world
    artifact = _seed(state, {"big": BIG}, stored={"big": b""})["big"]
    _store_chunks(state, artifact, bytes(reversed(BIG)))  # every chunk hash is right
    assert _place(world)["counts"] == {"local_corrupt": 1}
    assert standin.requests == []


def test_a_chunk_that_changes_during_the_upload_aborts_it(world, monkeypatch):
    state, standin, _ = world
    _seed_big(state)
    real = standin._part

    def part(key, params, body, resource):
        if params["partNumber"] == "2":  # verified before the upload, damaged during it
            _sql(state, "UPDATE snapshot_chunks SET content=zeroblob(size) WHERE seq=6")
        return real(key, params, body, resource)

    monkeypatch.setattr(standin, "_part", part)
    report = _place(world)
    assert report["counts"] == {"local_corrupt": 1} and report["stopped"] is None
    assert standin.objects == {} and standin.uploads == {}
    assert [r["state"] for r in _refs(state)] == ["aborted"]


def test_a_licensed_chunked_output_stays_local(world):
    state, standin, _ = world
    _seed_big(state, labels=["vendor-x"])
    assert _place(world)["counts"] == {"held_local": 1} and standin.requests == []


def test_the_reader_holds_one_chunk_and_reads_to_the_end(world):
    state, _, _ = world
    artifact = _seed_big(state)
    connection = stage_output_storage._connection(state)
    try:
        reader = stage_output_storage._ChunkReader(connection, artifact, "out/big.bin")
        sizes = []
        whole = hashlib.sha256()
        while piece := reader.read(1000):
            sizes.append(len(piece))
            whole.update(piece)
        assert max(sizes) == CHUNK and whole.hexdigest() == _sha(BIG)
        assert reader.read(1) == b""
    finally:
        connection.close()


# -- open uploads -------------------------------------------------------------------------------


def _age_uploads(state, seconds: float, *columns: str) -> None:
    then = (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")
    for column in columns or ("updated_at",):
        _sql(state, f"UPDATE storage_uploads SET {column}=? WHERE state='open'", then)


def _fail_part(monkeypatch, standin, number: int):
    """Answer 503 to one part, once."""
    real, failed = standin._part, []

    def part(key, params, body, resource):
        if params["partNumber"] == str(number) and not failed:
            failed.append(number)
            return standin.error(503, "ServiceUnavailable", "injected", resource)
        return real(key, params, body, resource)

    monkeypatch.setattr(standin, "_part", part)


def test_an_interrupted_upload_is_continued_after_the_lease(world, monkeypatch):
    state, standin, _ = world
    _seed_big(state)
    _fail_part(monkeypatch, standin, 4)
    first = _place(world)
    assert first["counts"] == {"failed": 1} and first["stopped"]["error_kind"] == "server"
    [ref] = _refs(state)
    assert ref["state"] == "publishing" and len(standin.uploads) == 1
    waiting = _place(world)  # within the lease another process may still be sending
    assert waiting["counts"] == {"in_progress": 1} and not report_failed(waiting)
    _age_uploads(state, RESUME_LEASE_SECONDS + 1)
    standin.requests.clear()
    assert _place(world)["counts"] == {"verified": 1}
    assert _operations(standin) == ["PUT partNumber"] * 3 + ["POST uploadId", "HEAD", "GET"]
    [done] = _refs(state)
    assert done["ref_id"] == ref["ref_id"] and done["state"] == "active"
    [key] = standin.keys()
    assert standin.objects[key].body == BIG and standin.uploads == {}


def test_taking_over_an_upload_renews_its_lease(world, monkeypatch):
    state, standin, registry = world
    _seed_big(state)
    _fail_part(monkeypatch, standin, 2)
    _place(world)
    _age_uploads(state, RESUME_LEASE_SECONDS + 1)
    nested = []
    real = standin._part

    def part(key, params, body, resource):
        if not nested:  # a second run while the first one continues the upload
            nested.append(place_stage_outputs(state, registry=standin_registry(state, standin)))
        return real(key, params, body, resource)

    monkeypatch.setattr(standin, "_part", part)
    assert _place(world)["counts"] == {"verified": 1}
    assert nested[0]["counts"] == {"in_progress": 1}
    assert len(_refs(state)) == 1 and len(standin.keys()) == 1


def test_the_first_sender_never_deletes_what_the_takeover_completed(world, monkeypatch):
    state, standin, _ = world
    _seed_big(state)
    nested = []
    real = standin._part

    def part(key, params, body, resource):
        if params["partNumber"] == "3" and not nested:
            nested.append(None)  # the takeover's own parts pass
            _age_uploads(state, RESUME_LEASE_SECONDS + 1)
            second = standin_registry(state, standin)
            second.backend(R2_PROFILE).part_size = PART  # another process, the same profile
            nested[0] = place_stage_outputs(state, registry=second)
            standin.inject(Fault("HEAD", status=503))  # the first sender cannot look
        return real(key, params, body, resource)  # its multipart upload is gone: 404

    monkeypatch.setattr(standin, "_part", part)
    first = _place(world)
    assert nested[0]["counts"] == {"verified": 1} and first["counts"] == {"failed": 1}
    [ref] = _refs(state)
    assert (ref["state"], ref["verify_level"]) == ("active", "sha256")
    [key] = standin.keys()
    assert standin.objects[key].body == BIG
    connection = _raw(state)
    try:
        uploads = connection.execute("SELECT state FROM storage_uploads").fetchall()
    finally:
        connection.close()
    assert [row["state"] for row in uploads] == ["completed"]


def test_a_label_added_meanwhile_stops_the_continuation(world, monkeypatch):
    state, standin, _ = world
    _seed_big(state)
    _fail_part(monkeypatch, standin, 3)
    _place(world)
    _age_uploads(state, RESUME_LEASE_SECONDS + 1)
    standin.requests.clear()
    real, calls = stage_output_storage.classify, []

    def label_after_the_first(connection, **scope):
        labels = real(connection, **scope)
        if not calls:
            _add_label(state, "camp-1", "a", "vendor-x")
        calls.append(labels)
        return labels

    monkeypatch.setattr(stage_output_storage, "classify", label_after_the_first)
    report = _place(world)
    assert report["counts"] == {"refused": 1} and standin.requests == []


def test_an_open_upload_without_parts_to_continue_is_sent_anew(world, monkeypatch):
    state, standin, registry = world
    _seed_big(state)
    _fail_part(monkeypatch, standin, 3)
    _place(world)
    _age_uploads(state, RESUME_LEASE_SECONDS + 1)
    registry.backend(R2_PROFILE).part_size = PART * 2  # the recorded parts no longer fit
    assert _place(world)["counts"] == {"verified": 1}
    assert sorted(r["state"] for r in _refs(state)) == ["aborted", "active"]
    assert len(standin.keys()) == 1 and standin.uploads == {}


def test_stale_uploads_are_settled_when_a_batch_starts(world, monkeypatch):
    state, standin, _ = world
    _seed_big(state)
    _fail_part(monkeypatch, standin, 3)
    _place(world)
    _age_uploads(state, AGED_IN_PROGRESS_SECONDS + 1)
    # Out of scope for the batch itself (another project), but its profile and organization.
    report = _place(world, project_id="proj-other")
    assert [item["outcome"] for item in report["settled"]] == ["expired"]
    assert standin.uploads == {} and [r["state"] for r in _refs(state)] == ["aborted"]
    assert "settled" not in _place(world, project_id="proj-other")
    assert _place(world, dry_run=True)["counts"] == {"pending": 1}
    assert _place(world)["counts"] == {"verified": 1}


def test_the_receipt_counts_settled_uploads(world, monkeypatch):
    state, standin, registry = world
    _seed_big(state)
    _fail_part(monkeypatch, standin, 3)
    _place(world)
    _age_uploads(state, AGED_IN_PROGRESS_SECONDS + 1)
    receipt = placement_run(state, registry=registry)
    assert receipt["settled"] == {"expired": 1} and receipt["counts"] == {"verified": 1}
    assert "settled" not in placement_run(state, registry=registry)


def test_settling_leaves_other_organizations_and_classes_alone(world, monkeypatch):
    state, standin, _ = world
    _seed_big(state)
    _fail_part(monkeypatch, standin, 3)
    _place(world)
    _age_uploads(state, AGED_IN_PROGRESS_SECONDS + 1)
    assert "settled" not in _place(world, org_id="org-other")
    _sql(state, "UPDATE storage_object_refs SET retention_class='dated_cut'")
    assert "settled" not in _place(world, project_id="proj-other")
    assert len(standin.uploads) == 1


def test_an_old_upload_that_never_ends_fails_the_run(world, monkeypatch):
    state, standin, registry = world
    _seed_big(state)
    _fail_part(monkeypatch, standin, 3)
    _place(world)
    _age_uploads(state, AGED_IN_PROGRESS_SECONDS + 1, "created_at")  # but it moved just now
    report = _place(world)
    assert report["counts"] == {"in_progress_aged": 1} and report_failed(report)
    receipt = placement_run(state, registry=registry)
    assert (receipt["reason"], receipt["exit_code"]) == ("failing_outcomes", 1)


def test_a_stale_upload_the_backend_cannot_answer_for_is_aged(world, monkeypatch):
    state, standin, _ = world
    _seed_big(state)
    _fail_part(monkeypatch, standin, 3)
    _place(world)
    _age_uploads(state, AGED_IN_PROGRESS_SECONDS + 1, "updated_at", "created_at")
    standin.inject(Fault("HEAD", status=503, times=2))  # at the settle, then at the publish
    report = _place(world)
    assert [item["outcome"] for item in report["settled"]] == ["uncertain"]
    assert report["counts"] == {"in_progress_aged": 1} and report_failed(report)
    assert _refs(state)[0]["state"] == "publishing"  # nothing was guessed
    assert _place(world)["counts"] == {"verified": 1}


def test_a_rate_limited_upload_stays_open_and_a_size_ceiling_aborts(world):
    state, standin, _ = world
    _seed_big(state)
    standin.max_object_bytes = len(BIG) - 1
    refused = _place(world)
    [outcome] = refused["outcomes"]
    assert (outcome["outcome"], outcome["error_kind"]) == ("failed", "client")
    assert refused["stopped"] is None and standin.uploads == {} and standin.objects == {}
    standin.max_object_bytes = None
    real = standin._create

    def create(*args):
        standin.throttle_next = 1  # the first part is answered 429
        return real(*args)

    standin._create = create
    throttled = _place(world)
    assert throttled["stopped"]["error_kind"] == "server" and len(standin.uploads) == 1
    standin._create = real
    _age_uploads(state, RESUME_LEASE_SECONDS + 1)
    assert _place(world)["counts"] == {"verified": 1}


def test_no_schema_change_and_the_index_is_only_read(world):
    state, _, _ = world
    _seed_big(state)

    def dump() -> str:
        with sqlite3.connect(state / "tessera.sqlite3") as connection:
            version = connection.execute("SELECT schema_version FROM schema_meta").fetchone()
            rows = connection.execute("SELECT * FROM campaign_stage_io").fetchall()
        return json.dumps([version, rows])

    before = dump()
    _place(world)
    assert dump() == before and json.loads(before)[0] == [103]
