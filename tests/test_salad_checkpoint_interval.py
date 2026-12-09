"""A stage's checkpoint_every_seconds: spec validation, the adapter manifest and the runtime."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_gpu_runtime_failure_custody import OUTPUTS, Custody, full, rt
from test_gpu_runtime_v1 import BLOBS, OP, WATCHDOG, deadline, mf, opener_for, sha
from test_gpu_runtime_v1 import manifest_for as manifest_for_blobs
from test_salad_stage_adapter import near  # noqa: F401

from tessera_control import campaign_models as models
from tessera_control import salad_workload_contract as contract
from tessera_control.campaign_models import parse_spec_json
from tessera_control.campaign_salad_adapter import _manifest, adapted_manifest

IMAGE = "python@sha256:" + "a" * 64
ARGV = ["python", "-m", "job"]


def _stage(max_duration=1200, outputs=("checkpoint.bin", "runtime-diagnostic.log"), **extra):
    return {
        "key": "train",
        "provider": "local-docker",
        "runtime": "docker-cpu-v1",
        "image": IMAGE,
        "argv": ARGV,
        "outputs": [
            {"name": f"o{i}", "path": p, "kind": "other", "max_bytes": 1024}
            for i, p in enumerate(outputs)
        ],
        "max_duration_seconds": max_duration,
        "max_exposure_cents": 100,
        "inputs": [
            {
                "kind": "snapshot",
                "name": "data",
                "snapshot_id": "snapshot_1",
                "digest": "d" * 64,
                "data_class": "public",
            }
        ],
        **extra,
    }


def _parse(stage):
    spec = {
        "version": 2,
        "name": "a study",
        "budget_cap_cents": 500,
        "deadline_seconds": 7200,
        "stages": [stage],
    }
    return parse_spec_json(json.dumps(spec)).stages[0]


# -- the spec ------------------------------------------------------------------------------


def test_an_absent_interval_is_omitted_from_the_dump():
    stage = _parse(_stage())
    assert stage.checkpoint_every_seconds is None
    assert "checkpoint_every_seconds" not in stage.model_dump(mode="json")


def test_a_valid_interval_is_accepted_and_dumped():
    stage = _parse(_stage(checkpoint_every_seconds=300))
    assert stage.model_dump(mode="json")["checkpoint_every_seconds"] == 300


def test_the_interval_needs_the_checkpoint_and_diagnostic_outputs():
    with pytest.raises(ValueError, match="needs declared outputs"):
        _parse(_stage(outputs=("checkpoint.bin",), checkpoint_every_seconds=300))
    with pytest.raises(ValueError, match="needs declared outputs"):
        _parse(_stage(outputs=("runtime-diagnostic.log",), checkpoint_every_seconds=300))


def test_an_interval_above_the_duration_is_refused():
    with pytest.raises(ValueError, match="exceeds its max_duration_seconds"):
        _parse(_stage(max_duration=600, checkpoint_every_seconds=900))


def test_an_interval_too_short_for_eight_uploads_names_the_minimum():
    with pytest.raises(ValueError, match=r"use at least 150 for max_duration_seconds 1200"):
        _parse(_stage(max_duration=1200, checkpoint_every_seconds=100))
    assert _parse(_stage(max_duration=1200, checkpoint_every_seconds=150))


def test_bounds_and_types_are_enforced():
    for bad in (59, 3601, True, "300", 300.5):
        with pytest.raises(ValueError):
            _parse(_stage(max_duration=7200, checkpoint_every_seconds=bad))


def test_the_constants_match_the_contract():
    assert models.CHECKPOINT_PERIODIC_UPLOADS == contract.MAX_CHECKPOINT_UPLOADS - 2
    assert models.CHECKPOINT_OUTPUT_PATH == contract.CHECKPOINT_OUTPUT_NAME
    assert models.DIAGNOSTIC_OUTPUT_PATH == contract.DIAGNOSTIC_OUTPUT_NAME


# -- the adapter manifest ------------------------------------------------------------------


def test_the_manifest_has_no_key_when_absent_and_keeps_its_bytes():
    plain = adapted_manifest(ARGV, [], [])
    assert "checkpoint_every_seconds" not in plain
    assert adapted_manifest(ARGV, [], [], None) == plain
    assert _manifest(ARGV, [], []) == _manifest(ARGV, [], [], None)
    legacy = {
        "schema": contract.GPU_RUNTIME_MANIFEST_SCHEMA,
        "fetches": [plain["fetches"][0]],
    }
    expected = json.dumps(legacy, sort_keys=True, separators=(",", ":")).encode()
    assert _manifest(ARGV, [], []) == expected


def test_the_manifest_carries_the_key_when_set():
    manifest = adapted_manifest(ARGV, [], [], 300)
    assert manifest["checkpoint_every_seconds"] == 300
    assert json.loads(_manifest(ARGV, [], [], 300))["checkpoint_every_seconds"] == 300
    assert _manifest(ARGV, [], [], 300) != _manifest(ARGV, [], [])


def test_the_contract_accepts_the_key_in_range_only():
    manifest = adapted_manifest(ARGV, [], [], 300)
    contract.check_gpu_runtime_manifest_rules(manifest, False)
    for bad in (59, 3601, True, "300"):
        with pytest.raises(ValueError, match="checkpoint_every_seconds"):
            contract.check_gpu_runtime_manifest_rules(adapted_manifest(ARGV, [], [], bad), False)


# -- the runtime ---------------------------------------------------------------------------


def _with_key(value):
    return {**manifest_for_blobs(BLOBS), "checkpoint_every_seconds": value}


def test_the_runtime_accepts_the_key_in_range():
    for good in (60, 120, 3600):
        assert rt.validate_manifest(_with_key(good))["checkpoint_every_seconds"] == good


@pytest.mark.parametrize("bad", [True, False, 59, 3601, "300", 300.0, None])
def test_the_runtime_refuses_a_bad_key(bad):
    with pytest.raises(rt.Failure) as caught:
        rt.validate_manifest(_with_key(bad))
    assert caught.value.code == "manifest"


def _request(manifest):
    raw = mf.canonical(manifest)
    total = str(sum(o["max_bytes"] for o in OUTPUTS))
    argv = ["v1", OP, "7", "custody.example.com", WATCHDOG, "120", total, str(len(OUTPUTS)),
            sha(raw), *mf.refs(raw)]  # fmt: skip
    return rt.parse_argv(argv)


def _interval_seen(tmp_path, manifest):
    seen = {}
    custody = Custody([], OUTPUTS)

    def entry_runner(path, work, site, out_dir, dl, supervisor=None):
        out_dir = Path(out_dir)
        seen["interval"] = supervisor.interval
        full(out_dir, supervisor)

    rt.execute(
        _request(manifest), deadline(), str(tmp_path / "work"),
        custody_factory=lambda b, d: custody, opener=opener_for(BLOBS),
        installer=lambda *a: "site", entry_runner=entry_runner,
    )  # fmt: skip
    return seen["interval"]


def test_the_supervisor_uses_the_manifest_interval(tmp_path):
    assert _interval_seen(tmp_path, _with_key(300)) == 300


def test_the_supervisor_keeps_the_default_without_the_key(tmp_path):
    interval = _interval_seen(tmp_path, manifest_for_blobs(BLOBS))
    assert interval == rt.CHECKPOINT_UPLOAD_INTERVAL_SECONDS == 120


# -- an adapted Salad stage, end to end through spec validation -------------------------------


def test_an_adapted_stage_with_an_interval_validates_and_its_manifest_carries_it(
    tmp_path,
    near,  # noqa: F811
):
    from test_salad_stage_adapter import cpu_world, spec_of

    world = cpu_world(tmp_path, near)
    env = world.env
    outputs = [
        {"name": "output", "path": "output.json", "max_bytes": 4096},
        {"name": "checkpoint", "path": "checkpoint.bin", "max_bytes": 4096},
        {"name": "diagnostic", "path": "runtime-diagnostic.log", "max_bytes": 4096},
    ]
    body = {"spec": spec_of(world, outputs=outputs, checkpoint_every_seconds=120)}
    checked = env.store.validate_campaign_spec(env.owner, env.project["id"], body)
    assert checked["valid"] is True, checked
    stage = checked["expanded_spec"]["stages"][0]
    assert stage["checkpoint_every_seconds"] == 120
    config = stage["alternate_providers"][0]["provider_config"]
    template = config["workload"]["argv_template"]
    encoded = "".join(token[4:] for token in template if token.startswith("b64:"))
    import base64

    raw = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
    assert json.loads(raw)["checkpoint_every_seconds"] == 120


# -- the runtime capability floor ------------------------------------------------------------


def test_a_salad_candidate_with_an_interval_needs_the_checkpoint_interval_capability():
    from types import SimpleNamespace

    from tessera_control.campaign_placement import (
        RUNTIME_FLOOR_REASON,
        required_runtime_capabilities,
        runtime_floor_skip,
    )
    from tessera_control.campaign_providers import CHECKPOINT_INTERVAL, RUNTIME_CAPABILITIES
    from tessera_control.salad_campaign_profiles import _RuntimeCapability

    assert CHECKPOINT_INTERVAL in RUNTIME_CAPABILITIES
    assert CHECKPOINT_INTERVAL in _RuntimeCapability.__args__

    def stage(provider, every):
        return SimpleNamespace(provider=provider, inputs=(), checkpoint_every_seconds=every)

    assert required_runtime_capabilities(stage("salad", 300)) == {CHECKPOINT_INTERVAL}
    assert required_runtime_capabilities(stage("salad", None)) == frozenset()
    # Only the Salad runtime reads the interval; another candidate needs nothing for it.
    assert required_runtime_capabilities(stage("local-docker", 300)) == frozenset()

    class _Declares:
        def __init__(self, declared):
            self.declared = declared

        def runtime_capabilities(self, _stage):
            return self.declared

    older = runtime_floor_skip(_Declares(frozenset()), stage("salad", 300))
    assert older is not None and older.reason == RUNTIME_FLOOR_REASON
    assert CHECKPOINT_INTERVAL in older.detail
    assert (
        runtime_floor_skip(_Declares(frozenset({CHECKPOINT_INTERVAL})), stage("salad", 300)) is None
    )
    assert runtime_floor_skip(_Declares(None), stage("salad", None)) is None
