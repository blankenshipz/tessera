"""The extended preflight, its record, and the provider behaviours it must notice."""

# ruff: noqa: F811
from __future__ import annotations

import argparse
import hashlib
import json
import stat

import pytest
from platform_storage_fixture import (
    R2_PLACEHOLDER_HOST,
    R2_PROFILE,
    r2_config,
    r2_profile,
    r2_state,
    standin_registry,
)
from s3_standin import LEAK_CANARY, Fault, s3_standin  # noqa: F401
from test_stage_output_storage import _refs, _seed

from tessera_control import storage_cli, storage_preflight
from tessera_control.research_data_config import write_private
from tessera_control.s3_compatible import (
    LockRefused,
    S3BackendError,
    is_lock_refusal,
)
from tessera_control.stage_output_storage import (
    PREFLIGHT_REQUIRED,
    place_stage_outputs,
    report_failed,
)
from tessera_control.storage_backends import BackendRegistry
from tessera_control.storage_placement_run import placement_run
from tessera_control.storage_preflight import (
    preflight_recorded,
    run_preflight,
    targets_stand_in,
)

EXTENDED = [
    "head_bucket",
    "head_absent",
    "put_create_only",
    "head",
    "get_hashed",
    "range",
    "list",
    "put_again",
    "delete",
    "head_after_delete",
    "multipart_put",
    "multipart_head",
    "multipart_get",
    "multipart_delete",
]
PRESIGNED = ["presigned_put", "presigned_head", "presigned_get", "presigned_delete"]


@pytest.fixture
def probe(tmp_path, s3_standin):
    state = r2_state(tmp_path, s3_standin)
    return state, s3_standin, standin_registry(state, s3_standin)


def _extended(probe, **over):
    return run_preflight(probe[2], R2_PROFILE, extended=True, **over)


def _cli(state, *words, registry=None) -> int:
    parser = argparse.ArgumentParser()
    storage_cli.add_parser(parser.add_subparsers(dest="command"))
    arguments = parser.parse_args(["storage", words[0], "--state-dir", str(state), *words[1:]])
    return storage_cli.run(arguments, registry=registry)


# -- the extended steps ----------------------------------------------------------------------------


def test_the_extended_probe_covers_range_list_and_a_two_part_upload(probe):
    _, standin, _ = probe
    result = _extended(probe)
    assert result["ok"] is True and result["canary_removed"] is True
    assert [step["step"] for step in result["steps"]] == [*EXTENDED, "binding"]
    assert "versions_retained" not in result
    assert standin.objects == {} and standin.uploads == {}
    assert len(standin.requests) == 18
    parts = [seen for seen in standin.requests if "partNumber" in seen.raw_query]
    assert len(parts) == 2 and parts[0].raw_path == parts[1].raw_path
    assert [s.headers["range"] for s in standin.requests if "range" in s.headers] == ["bytes=16-47"]
    for seen in standin.requests:
        assert seen.raw_path == "/standin-bucket" or "/v1/_preflight/" in seen.raw_path


def test_the_extended_probe_with_presign_stays_within_its_bound(probe):
    _, standin, _ = probe
    result = _extended(probe, presign=True)
    assert [s["step"] for s in result["steps"]] == [*EXTENDED, *PRESIGNED, "binding"]
    assert result["ok"] is True and len(standin.requests) == 22 and standin.objects == {}


def test_a_real_provider_gets_a_first_part_of_the_minimum_size(tmp_path, s3_standin):
    state = r2_state(tmp_path, s3_standin)
    s3_standin.min_part_size = 5 * 1024 * 1024
    registry = standin_registry(state, s3_standin, min_part_size=5 * 1024 * 1024)
    assert run_preflight(registry, R2_PROFILE, extended=True)["ok"] is True


@pytest.mark.parametrize(
    ("operation", "nth", "fault", "step"),
    [
        ("GET", 2, Fault("GET", status=501), "range"),
        ("GET", 2, Fault("GET", corrupt_body=True), "range"),
        ("GET?list-type&prefix", 1, Fault("", status=403), "list"),
        ("POST?uploads", 1, Fault("", status=403), "multipart_put"),
        ("PUT?partNumber&uploadId", 2, Fault("", status=500), "multipart_put"),
        ("POST?uploadId", 1, Fault("", status=501), "multipart_put"),
        ("POST?uploadId", 1, Fault("", lose_response=True), "multipart_put"),
        ("HEAD", 5, Fault("", strip_meta=True), "multipart_head"),
        ("GET", 3, Fault("", corrupt_body=True), "multipart_get"),
        ("DELETE", 2, Fault("", status=403), "multipart_delete"),
    ],
)
def test_a_provider_gap_fails_its_step_and_leaves_nothing(
    probe, monkeypatch, operation, nth, fault, step
):
    state, standin, registry = probe
    assert _extended(probe)["recorded"] is True
    seen = []
    real = standin.take_fault

    def take_fault(op):
        if op == operation:
            seen.append(op)
            if len(seen) == nth:
                return fault
        return real(op)

    monkeypatch.setattr(standin, "take_fault", take_fault)
    result = _extended(probe)
    assert result["ok"] is False and result["failed_step"] == step
    assert result["recorded"] is False and not preflight_recorded(registry, R2_PROFILE)
    assert result["binding"] is None and result["canary_removed"] is True
    assert standin.objects == {} and standin.uploads == {}


def test_a_listing_that_misses_the_canary_fails(probe, monkeypatch):
    client = probe[2].backend(R2_PROFILE).client
    monkeypatch.setattr(client, "list_objects", lambda prefix: iter(()))
    result = _extended(probe)
    assert result["failed_step"] == "list" and result["steps"][-1]["code"] == "listing_mismatch"


def test_a_size_ceiling_and_a_rate_limit_fail_the_probe(probe):
    _, standin, _ = probe
    standin.max_object_bytes = 1500  # the first canary fits, the completed two parts do not
    ceiling = _extended(probe)
    assert ceiling["failed_step"] == "multipart_put" and standin.uploads == {}
    assert ceiling["steps"][-1]["status"] == 400
    standin.max_object_bytes = None
    standin.throttle_next = 1
    limited = _extended(probe)
    assert limited["failed_step"] == "head_bucket" and limited["steps"][-1]["status"] == 429


def test_a_versioned_bucket_is_reported(probe):
    _, standin, _ = probe
    standin.versioned = True
    result = _extended(probe)
    assert result["ok"] is True and result["versions_retained"] is True
    marked = [s["step"] for s in result["steps"] if s.get("finding") == "delete_marker"]
    assert marked == ["delete", "multipart_delete"]
    assert standin.objects == {} and len(standin.noncurrent) == 2


def test_a_bucket_lock_fails_the_delete_and_the_leftover_is_reported(probe):
    _, standin, _ = probe
    standin.lock_refusal_code = "ObjectLockedByBucketPolicy"
    result = _extended(probe)
    assert result["failed_step"] == "delete" and result["steps"][-1]["code"] == "lock"
    assert result["canary_removed"] is False and len(standin.objects) == 1


# -- lock refusals ---------------------------------------------------------------------------------


def _error(code: str, message: str = "") -> bytes:
    return f"<Error><Code>{code}</Code><Message>{message}</Message></Error>".encode()


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (403, _error("ObjectLocked"), True),
        (409, _error("ObjectLockedByBucketPolicy"), True),
        (403, _error("ObjectLocked").replace(b"<Error>", b'<Error xmlns="urn:x">'), True),
        (403, _error("AccessDenied", "ObjectLocked"), False),
        (403, _error("NotObjectLocked"), False),
        (403, b"<Error><Resource>/b/ObjectLocked</Resource></Error>", False),
        (403, b"<Other><Code>ObjectLocked</Code></Other>", False),
        (403, b"<Error><Detail><Code>ObjectLocked</Code></Detail></Error>", False),
        (403, b"ObjectLocked", False),
        (403, b"", False),
        (403, b"<!DOCTYPE x><Error><Code>ObjectLocked</Code></Error>", False),
        (403, _error("ObjectLocked", "x" * 70_000), False),
        (500, _error("ObjectLocked"), False),
    ],
)
def test_a_lock_refusal_is_the_code_and_nothing_else(status, body, expected):
    assert is_lock_refusal(status, body) is expected


def test_a_refused_delete_is_a_lock_only_when_its_code_says_so(probe):
    _, standin, registry = probe
    client = registry.backend(R2_PROFILE).client
    key = "garage/v1/ObjectLocked"  # the reply's <Resource> names the key
    client.put(key, b"x", sha256=hashlib.sha256(b"x").hexdigest())
    standin.lock_refusal_code = "AccessDenied"
    with pytest.raises(S3BackendError) as denied:
        client.delete(key)
    assert not isinstance(denied.value, LockRefused) and denied.value.s3_code == "AccessDenied"
    for code in ("ObjectLocked", "ObjectLockedByBucketPolicy"):
        standin.lock_refusal_code = code
        with pytest.raises(LockRefused):
            client.delete(key)
    standin.lock_refusal_code, standin.versioned = None, True
    info = client.delete_info(key)
    assert info.existed and info.delete_marker and client.head(key) is None


# -- the record and the gate -----------------------------------------------------------------------


def test_only_an_extended_pass_is_recorded_and_a_failure_removes_it(probe):
    state, standin, registry = probe
    assert run_preflight(registry, R2_PROFILE)["ok"] and not preflight_recorded(
        registry, R2_PROFILE
    )
    assert _extended(probe)["recorded"] is True and preflight_recorded(registry, R2_PROFILE)
    [path] = (state / storage_preflight.RECORDS).iterdir()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    text = path.read_text()
    assert json.loads(text)["steps"] == [*EXTENDED, "binding"]
    for private in (standin.endpoint, standin.bucket, standin.access_key_id, "garage"):
        assert private not in text
    standin.inject(Fault("GET", status=500))
    assert run_preflight(registry, R2_PROFILE)["ok"] is False
    assert not preflight_recorded(registry, R2_PROFILE)


def test_a_record_binds_the_settings_and_the_kind_of_target(probe):
    state, standin, registry = probe
    _extended(probe)
    assert not preflight_recorded(BackendRegistry(state), R2_PROFILE)  # a stand-in is no bucket
    config = r2_config(**{R2_PROFILE: r2_profile(bucket="another-bucket")})
    write_private(state / "storage-backends.json", json.dumps(config))
    assert not preflight_recorded(standin_registry(state, standin), R2_PROFILE)
    write_private(state / "storage-backends.json", json.dumps(r2_config()))
    assert preflight_recorded(standin_registry(state, standin), R2_PROFILE)
    [path] = (state / storage_preflight.RECORDS).iterdir()
    for damaged in ("", "[]", '{"version": 1}'):
        path.write_text(damaged)
        assert not preflight_recorded(registry, R2_PROFILE)


def test_an_unwritable_record_is_reported(probe, monkeypatch, capsys):
    state, _, registry = probe
    monkeypatch.setattr(storage_preflight, "_record", lambda *args: False)
    assert _cli(state, "preflight", "--profile", R2_PROFILE, registry=registry) == 1
    assert json.loads(capsys.readouterr().out)["recorded"] is False


def test_placement_needs_a_recorded_preflight(probe):
    state, standin, registry = probe
    _seed(state, {"result": b"bytes"})
    options = {"registry": registry, "require_preflight": True}
    refused = place_stage_outputs(state, **options)
    assert refused["stopped"] == {"profile_id": R2_PROFILE, "error_kind": PREFLIGHT_REQUIRED}
    assert report_failed(refused) and refused["outcomes"] == [] and refused["scanned"] == 0
    dry = place_stage_outputs(state, dry_run=True, **options)
    assert dry[PREFLIGHT_REQUIRED] is True and dry["counts"] == {"pending": 1}
    receipt = placement_run(state, **options)
    assert (receipt["status"], receipt["reason"]) == ("stopped", PREFLIGHT_REQUIRED)
    assert receipt["exit_code"] == 1 and standin.requests == [] and _refs(state) == []
    assert _extended(probe)["recorded"] is True
    assert place_stage_outputs(state, **options)["counts"] == {"verified": 1}
    assert PREFLIGHT_REQUIRED not in place_stage_outputs(state, dry_run=True, **options)


def test_a_configured_endpoint_is_gated_by_default(probe, capsys):
    """No injected registry, as in production: refused from local files, before any request."""
    state, standin, registry = probe
    _seed(state, {"result": b"bytes"})
    assert targets_stand_in(registry, R2_PROFILE)
    assert not targets_stand_in(BackendRegistry(state), R2_PROFILE)
    for secret in (state / "storage-backend-secrets").iterdir():
        secret.unlink()  # none is read
    assert _cli(state, "place-stage-outputs") == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["stopped"]["error_kind"] == PREFLIGHT_REQUIRED
    assert f"tessera storage preflight --profile {R2_PROFILE}" in captured.err
    assert _cli(state, "placement-run") == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["reason"] == PREFLIGHT_REQUIRED
    assert "tessera storage preflight" in captured.err
    assert standin.requests == [] and _refs(state) == []


def test_the_command_runs_the_extended_probe_and_stays_redacted(probe, capsys):
    state, standin, registry = probe
    assert _cli(state, "preflight", "--profile", R2_PROFILE, registry=registry) == 0
    output = capsys.readouterr()
    assert json.loads(output.out)["recorded"] is True
    for private in (
        standin.endpoint,
        standin.bucket,
        standin.access_key_id,
        LEAK_CANARY,
        R2_PLACEHOLDER_HOST,
        "_preflight/",
        *standin.signatures_seen(),
    ):
        assert private not in output.out + output.err
