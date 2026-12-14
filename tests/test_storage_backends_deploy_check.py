"""The shipped storage-backends example parses, and deploy-check validates the live file."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tessera_control import deploy_check_cli
from tessera_control.storage_backends import (
    BACKEND_SECRETS_DIR,
    BACKENDS_FILE,
    StorageBackendConfigError,
    deploy_finding,
    load_backends_config,
    parse_backends_document,
)

EXAMPLE = Path(__file__).resolve().parents[1] / "docs/examples/storage-backends.example.json"


def _state(tmp_path: Path, text: str) -> Path:
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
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
