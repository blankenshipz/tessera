"""``tessera storage preflight``: the bounded, opt-in probe, run only against the local stand-in."""

# ruff: noqa: F811
from __future__ import annotations

import argparse
import json

import pytest
from platform_storage_fixture import R2_PLACEHOLDER_HOST, R2_PROFILE, r2_state, standin_registry
from s3_standin import LEAK_CANARY, Fault, s3_standin  # noqa: F401

from tessera_control import storage_cli
from tessera_control.storage_preflight import PUBLIC_UNVERIFIABLE, run_preflight
from tessera_control.storage_refs import StorageRefError

STEPS = [
    "head_bucket",
    "head_absent",
    "put_create_only",
    "head",
    "get_hashed",
    "put_again",
    "delete",
    "head_after_delete",
]
PRESIGNED = ["presigned_put", "presigned_head", "presigned_get", "presigned_delete"]


@pytest.fixture
def probe(tmp_path, s3_standin):
    state = r2_state(tmp_path, s3_standin)
    return state, s3_standin, standin_registry(state, s3_standin)


def test_preflight_passes_against_the_standin_and_leaves_no_object(probe):
    _state, standin, registry = probe
    result = run_preflight(registry, R2_PROFILE)
    assert result["ok"] is True and result["failed_step"] is None
    assert [step["step"] for step in result["steps"]] == [*STEPS, "binding"]
    assert result["binding"]["public"] is None
    assert result["binding"]["public_note"] == PUBLIC_UNVERIFIABLE
    assert result["binding"]["probes"] == "not_available_on_provider"
    assert result["canary_removed"] is True and standin.objects == {}
    assert len(standin.requests) == 8 and {s.auth_mode for s in standin.requests} == {"header"}
    paths = {seen.raw_path for seen in standin.requests if seen.raw_path != "/standin-bucket"}
    assert len(paths) == 1 and "/v1/_preflight/" in paths.pop()


def test_preflight_with_presign_exercises_put_head_get_delete(probe):
    _state, standin, registry = probe
    result = run_preflight(registry, R2_PROFILE, presign=True)
    assert result["ok"] is True
    assert [step["step"] for step in result["steps"]] == [*STEPS, *PRESIGNED, "binding"]
    assert len(standin.requests) == 12  # the documented bound for an R2 profile
    assert [s.auth_mode for s in standin.requests][-4:] == ["query"] * 4
    assert [s.method for s in standin.requests][-4:] == ["PUT", "HEAD", "GET", "DELETE"]
    assert standin.objects == {}


@pytest.mark.parametrize(
    ("fault", "step", "status", "code"),
    [
        (Fault("PUT", status=403, code="AccessDenied"), "put_create_only", 403, "AccessDenied"),
        (Fault("HEAD", status=404, code="NoSuchBucket"), "head_bucket", 404, "NoSuchBucket"),
        (Fault("GET", status=500, code="InternalError"), "get_hashed", 500, "InternalError"),
        (Fault("GET", corrupt_body=True), "get_hashed", None, "integrity"),
        (Fault("HEAD", status=403), "head_absent", 403, None),
    ],
)
def test_each_injected_fault_fails_the_right_step_with_its_code(probe, fault, step, status, code):
    _state, standin, registry = probe
    if step == "head_absent":
        # HeadBucket passes; the object HEAD answers 403 (a bucket-scoped token may do this)
        registry.backend(R2_PROFILE).client.head_bucket = lambda: True
    standin.inject(fault)
    result = run_preflight(registry, R2_PROFILE)
    assert result["ok"] is False and result["failed_step"] == step
    failed = [item for item in result["steps"] if not item["ok"]]
    assert len(failed) == 1
    assert (failed[0]["status"], failed[0]["code"]) == (status, code)
    if step == "head_absent":
        assert failed[0]["finding"] == "head_absent_not_404"
    assert result["binding"] is None and result["canary_removed"] is True
    assert standin.objects == {}


def test_the_canary_is_deleted_when_a_later_step_fails(probe):
    _state, standin, registry = probe
    standin.inject(Fault("GET", status=500))
    result = run_preflight(registry, R2_PROFILE)
    assert result["failed_step"] == "get_hashed" and result["canary_removed"] is True
    assert standin.objects == {}
    assert [seen.method for seen in standin.requests][-1] == "DELETE"
    standin.inject(Fault("GET", status=500))
    with_presign = run_preflight(registry, R2_PROFILE, presign=True)
    assert with_presign["failed_step"] == "get_hashed" and standin.objects == {}


def test_a_failed_presigned_step_still_removes_the_canary(probe):
    _state, standin, registry = probe
    real = registry.backend(R2_PROFILE).client.presigned_preflight_url

    def presigned(method, key, **kwargs):
        if method == "GET":  # the signed steps are done: fail the presigned GET only
            standin.inject(Fault("GET", status=403, code="AccessDenied"))
        return real(method, key, **kwargs)

    registry.backend(R2_PROFILE).client.presigned_preflight_url = presigned
    result = run_preflight(registry, R2_PROFILE, presign=True)
    assert result["failed_step"] == "presigned_get"
    assert result["steps"][-1]["code"] == "AccessDenied"
    assert result["canary_removed"] is True and standin.objects == {}


def _cli(state, *words, registry=None) -> int:
    parser = argparse.ArgumentParser()
    subcommands = parser.add_subparsers(dest="command")
    storage_cli.add_parser(subcommands)
    arguments = parser.parse_args(["storage", "preflight", "--state-dir", str(state), *words])
    return storage_cli.run(arguments, registry=registry)


def test_preflight_output_is_redacted(probe, capsys):
    state, standin, registry = probe
    assert _cli(state, "--profile", R2_PROFILE, "--presign", registry=registry) == 0
    standin.inject(Fault("PUT", status=403, code="SignatureDoesNotMatch"))
    assert _cli(state, "--profile", R2_PROFILE, registry=registry) == 1
    output = capsys.readouterr()
    text = output.out + output.err
    assert json.loads(output.out.split("\n}\n")[0] + "\n}")["ok"] is True
    for private in (
        standin.endpoint,
        standin.bucket,
        standin.access_key_id,
        standin.secret,
        LEAK_CANARY,
        R2_PLACEHOLDER_HOST,
        "X-Amz-",
        "_preflight",
        *standin.signatures_seen(),
    ):
        assert private not in text
    assert "SignatureDoesNotMatch" in text and PUBLIC_UNVERIFIABLE in text


def test_preflight_refuses_an_unknown_profile(probe, capsys):
    state, standin, registry = probe
    with pytest.raises(StorageRefError, match="storage_profile_unknown"):
        run_preflight(registry, "no-such-profile")
    assert _cli(state, "--profile", "no-such-profile", registry=registry) == 1
    assert "storage_profile_unknown" in capsys.readouterr().err
    assert standin.requests == []
