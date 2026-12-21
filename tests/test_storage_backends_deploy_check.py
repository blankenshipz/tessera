"""The shipped storage-backends example parses, and deploy-check validates the live file."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tessera_control import deploy_check_cli, storage_providers
from tessera_control.storage_backends import (
    BACKEND_SECRETS_DIR,
    BACKENDS_FILE,
    StorageBackendConfigError,
    deploy_finding,
    deploy_findings,
    load_backends_config,
    parse_backends_document,
    r2_plugin_finding,
    stage_output_finding,
)
from tessera_control.storage_providers import DiscoveredStorageProvider

EXAMPLE = Path(__file__).resolve().parents[1] / "docs/examples/storage-backends.example.json"
R2_EXAMPLE = EXAMPLE.with_name("storage-backends.r2.example.json")
ACCOUNT_HOST = "0" * 32 + ".r2.cloudflarestorage.com"


def _state(tmp_path: Path, text: str) -> Path:
    state = tmp_path / "state"
    state.mkdir(mode=0o700, parents=True)
    os.chmod(state, 0o700)
    path = state / BACKENDS_FILE
    path.write_text(text, encoding="utf-8")
    os.chmod(path, 0o600)
    return state


def _secrets(state: Path, *names: str) -> None:
    directory = state / BACKEND_SECRETS_DIR
    directory.mkdir(mode=0o700, exist_ok=True)
    os.chmod(directory, 0o700)
    for name in names:
        path = directory / name
        path.write_text("placeholder-value\n", encoding="utf-8")
        os.chmod(path, 0o600)


def test_the_shipped_example_parses_and_uses_placeholders_only():
    text = EXAMPLE.read_text(encoding="utf-8")
    config = parse_backends_document(text)
    assert set(config.placement) == {"dated_record", "dated_licensed", "dated_cut"}
    for profile in config.profiles.values():
        assert profile.endpoint_host.endswith(".example")
        assert profile.audience == "private"
        assert profile.credentials.access_key_id.startswith("credential-ref:")


def test_the_example_loads_from_a_state_dir(tmp_path):
    state = _state(tmp_path, EXAMPLE.read_text(encoding="utf-8"))
    assert load_backends_config(state) is not None


def test_deploy_check_skips_when_unconfigured(tmp_path):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    finding = deploy_finding(state)
    assert (finding.check_id, finding.area, finding.status) == (
        "config.storage_backends",
        "config",
        "skipped",
    )


def test_deploy_check_warns_on_missing_credential_files_without_reading_values(tmp_path):
    state = _state(tmp_path, EXAMPLE.read_text(encoding="utf-8"))
    finding = deploy_finding(state)
    assert finding.status == "warn"
    assert finding.detail["profiles_missing_credentials"] == ["private-primary"]
    _secrets(state, "example-uploader-key-id", "example-uploader-secret")
    finding = deploy_finding(state)
    assert finding.status == "ok" and finding.detail["profiles"] == 1
    assert "placeholder-value" not in json.dumps(finding.payload())


@pytest.mark.parametrize(
    ("mutate", "needle"),
    [
        (lambda d: d["profiles"]["private-primary"].update(audience="public"), "not valid"),
        (lambda d: d.update(extra=1), "not valid"),
        (
            lambda d: d["profiles"]["private-primary"]["credentials"].update(
                secret_access_key="inline-secret-value"
            ),
            "",
        ),
        (lambda d: d["placement"].update(dated_record="nope"), "unknown profile"),
    ],
)
def test_deploy_check_fails_on_an_invalid_file(tmp_path, mutate, needle):
    document = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    mutate(document)
    with pytest.raises(StorageBackendConfigError):
        parse_backends_document(json.dumps(document))
    state = _state(tmp_path, json.dumps(document))
    finding = deploy_finding(state)
    assert finding.status == "fail" and needle in finding.summary
    assert "inline-secret-value" not in finding.summary


def test_gather_includes_the_storage_backends_finding(tmp_path, monkeypatch):
    from tessera_control import deploy_state

    state = _state(tmp_path, "{not json")
    ok = deploy_check_cli.Finding("state.schema", "migrations", "ok", "stub")
    monkeypatch.setattr(deploy_state, "check_schema", lambda _s: ok)
    monkeypatch.setattr(deploy_state, "check_backup_cap", lambda _s, _m: ok)
    findings = deploy_check_cli.gather(
        state_dir=state,
        executor_configs=[],
        live_configs=[],
        providers_file=None,
        max_backup_bytes=None,
        smoke=False,
    )
    by_id = {f.check_id: f for f in findings}
    assert by_id["config.storage_backends"].status == "fail"


# -- Cloudflare R2 profiles (C1), artifact_large placement (G4), stage-output findings ----------


def _r2_document() -> dict:
    return json.loads(R2_EXAMPLE.read_text(encoding="utf-8"))


def _r2(document: dict) -> dict:
    return document["profiles"]["r2-private"]


def test_the_r2_example_parses_and_uses_placeholders_only():
    text = R2_EXAMPLE.read_text(encoding="utf-8")
    config = parse_backends_document(text)
    assert config.placement == {"artifact_large": "r2-private"}
    profile = config.profiles["r2-private"]
    assert profile.provider_label == "cloudflare-r2" and profile.region == "auto"
    assert profile.endpoint_host == ACCOUNT_HOST  # all-zero account placeholder
    assert profile.lock.mode == "none" and profile.audience == "private"
    assert profile.bucket.startswith("example-")
    assert profile.credentials.secret_access_key.startswith("credential-ref:example-")


@pytest.mark.parametrize(
    ("change", "needle"),
    [
        ({"endpoint_host": "s3.region-1.storage.example"}, "R2 account S3 endpoint"),
        ({"endpoint_host": "abc.r2.cloudflarestorage.com"}, "R2 account S3 endpoint"),
        ({"endpoint_host": "0" * 32 + ".apac.r2.cloudflarestorage.com"}, "R2 account S3"),
        ({"endpoint_host": "storage.example-cdn.example"}, "R2 account S3 endpoint"),
        ({"region": "us-east-1"}, "region auto"),
        ({"region": "wnam"}, "region auto"),
        ({"lock": {"mode": "governance", "retain_days": 30}}, "lock none"),
        ({"cloud": "aws"}, "cloud cloudflare"),
    ],
)
def test_an_r2_profile_needs_the_account_host_region_auto_and_no_lock(change, needle):
    document = _r2_document()
    _r2(document).update(change)
    with pytest.raises(StorageBackendConfigError, match=needle) as refused:
        parse_backends_document(json.dumps(document))
    assert "r2-private" in str(refused.value) and "example-r2" not in str(refused.value)


@pytest.mark.parametrize("jurisdiction", ["", ".eu", ".fedramp", ".us"])
def test_r2_jurisdiction_hosts_are_accepted(jurisdiction):
    document = _r2_document()
    _r2(document)["endpoint_host"] = "0" * 32 + jurisdiction + ".r2.cloudflarestorage.com"
    assert parse_backends_document(json.dumps(document)).profiles["r2-private"]


@pytest.mark.parametrize("label", ["s3-other", "aws-s3", "backblaze-b2", "wasabi"])
def test_an_r2_host_under_another_label_is_refused(label):
    document = _r2_document()
    _r2(document)["provider_label"] = label
    with pytest.raises(StorageBackendConfigError, match="R2 endpoint under another"):
        parse_backends_document(json.dumps(document))


@pytest.mark.parametrize(
    ("host", "owner"),
    [
        ("s3.us-east-1.amazonaws.com", "aws-s3"),
        ("s3.us-west-004.backblazeb2.com", "backblaze-b2"),
        ("s3.eu-central-1.wasabisys.com", "wasabi"),
    ],
)
def test_a_known_provider_host_under_another_label_is_refused(host, owner):
    for label in ("s3-other", "aws-s3", "backblaze-b2", "wasabi"):
        document = _r2_document()
        _r2(document).update(provider_label=label, endpoint_host=host, cloud="x", region="r")
        if label == owner:
            assert parse_backends_document(json.dumps(document)).profiles["r2-private"]
            continue
        with pytest.raises(StorageBackendConfigError, match=f"{owner} endpoint under another"):
            parse_backends_document(json.dumps(document))


@pytest.mark.parametrize("label", ["cloudflare-r2", "s3-other"])
def test_an_r2_dev_host_is_refused(label):
    document = _r2_document()
    _r2(document).update(provider_label=label, endpoint_host="pub-" + "0" * 32 + ".r2.dev")
    with pytest.raises(StorageBackendConfigError, match="public r2.dev host"):
        parse_backends_document(json.dumps(document))


def test_artifact_large_must_be_placed_on_a_private_profile(tmp_path):
    document = _r2_document()
    _r2(document)["audience"] = "shared"
    with pytest.raises(StorageBackendConfigError, match="artifact_large must name a private"):
        parse_backends_document(json.dumps(document))
    document["placement"] = {"dated_cut": "r2-private"}  # a shared bucket is fine elsewhere
    assert parse_backends_document(json.dumps(document)).profiles["r2-private"].audience == (
        "shared"
    )
    document["placement"] = {"artifact_large": "r2-private"}
    finding = deploy_finding(_state(tmp_path, json.dumps(document)))
    assert finding.status == "fail" and "private" in finding.summary


def test_stage_output_finding_is_skipped_when_unconfigured_and_ok_when_placed(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir(mode=0o700)
    assert stage_output_finding(empty).status == "skipped"
    without = json.loads(EXAMPLE.read_text(encoding="utf-8"))  # no artifact_large placement
    state = _state(tmp_path / "a", json.dumps(without))
    skipped = stage_output_finding(state)
    assert skipped.status == "skipped" and "stay local" in skipped.summary
    state = _state(tmp_path / "b", R2_EXAMPLE.read_text(encoding="utf-8"))
    warned = stage_output_finding(state)
    assert warned.status == "warn" and warned.detail["profile_id"] == "r2-private"
    _secrets(state, "example-r2-key-id", "example-r2-secret")
    placed = stage_output_finding(state)
    assert placed.status == "ok" and placed.detail == {
        "placement": "artifact_large",
        "profile_id": "r2-private",
        "provider_label": "cloudflare-r2",
        "audience": "private",
    }
    invalid = _state(tmp_path / "c", "{not json")
    assert stage_output_finding(invalid).status == "skipped"
    assert deploy_finding(invalid).status == "fail"


def test_r2_plugin_finding_is_skipped_when_the_package_is_absent(monkeypatch):
    monkeypatch.setattr(storage_providers, "_entry_points", lambda group: [])
    assert r2_plugin_finding().status == "skipped"
    broken = DiscoveredStorageProvider("cloudflare.r2", None, "ImportError")
    monkeypatch.setattr(storage_providers, "discover_storage_providers", lambda: (broken,))
    finding = r2_plugin_finding()
    assert finding.status == "warn" and finding.detail == {"error_type": "ImportError"}

    class Loaded:
        class manifest:  # noqa: N801 - stands in for a provider class's manifest
            provider_version = "0.1.1"

    loaded = DiscoveredStorageProvider("cloudflare.r2", Loaded)
    monkeypatch.setattr(storage_providers, "discover_storage_providers", lambda: (loaded,))
    assert r2_plugin_finding().status == "ok"


def test_all_three_storage_findings_are_skipped_on_a_fresh_state_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(storage_providers, "_entry_points", lambda group: [])
    state = tmp_path / "fresh"
    state.mkdir(mode=0o700)
    findings = {f.check_id: f.status for f in deploy_findings(state)}
    assert findings == {
        "config.storage_backends": "skipped",
        "config.storage_stage_outputs": "skipped",
        "config.storage_r2_plugin": "skipped",
    }


def test_findings_never_carry_host_bucket_or_secret_ref_names(tmp_path):
    state = _state(tmp_path, R2_EXAMPLE.read_text(encoding="utf-8"))
    _secrets(state, "example-r2-key-id", "example-r2-secret")
    text = json.dumps([f.payload() for f in deploy_findings(state)])
    for private in (
        ACCOUNT_HOST,
        "r2.cloudflarestorage",
        "example-r2-private-bucket",
        "example-r2-key-id",
        "example-r2-secret",
        "placeholder-value",
        'tessera"',
    ):
        assert private not in text
    assert "cloudflare-r2" in text and "r2-private" in text


def test_gather_includes_every_storage_finding(tmp_path, monkeypatch):
    from tessera_control import deploy_state

    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    ok = deploy_check_cli.Finding("state.schema", "migrations", "ok", "stub")
    monkeypatch.setattr(deploy_state, "check_schema", lambda _s: ok)
    monkeypatch.setattr(deploy_state, "check_backup_cap", lambda _s, _m: ok)
    findings = deploy_check_cli.gather(
        state_dir=state,
        executor_configs=[],
        live_configs=[],
        providers_file=None,
        max_backup_bytes=None,
        smoke=False,
    )
    ids = {f.check_id for f in findings}
    assert {"config.storage_stage_outputs", "config.storage_r2_plugin"} <= ids
