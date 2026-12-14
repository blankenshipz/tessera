"""ADR 0313: the executor profiles file named by --salad-executor-config is fingerprinted too."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: F401

from tessera_control import operator_config_freshness as fresh


@pytest.fixture(autouse=True)
def _clean():
    fresh.clear()
    yield
    fresh.clear()


def _write_profiles(path: Path, profile, **over) -> Path:
    document = {
        "schema": "tessera.salad.campaign-profiles.v1",
        "profiles": [{**profile.model_dump(mode="json", by_alias=True), **over}],
    }
    path.write_text(json.dumps(document))
    path.chmod(0o600)
    return path


def _executor(tmp_path: Path, profile) -> tuple[Path, Path, Path]:
    """A served providers file, an executor config and the profiles file it names, under a
    directory whose name must never reach health."""
    directory = tmp_path / "operator-secret-dir"
    (directory / "salad").mkdir(parents=True)
    providers = directory / "campaign-providers.json"
    providers.write_text(json.dumps({"salad": {"width": 3}}))
    profiles = _write_profiles(directory / "salad" / "profiles.json", profile)
    config = directory / "executor.json"
    config.write_text(json.dumps({"profiles_file": str(profiles), "profile": profile.name}))
    config.chmod(0o600)
    return providers, config, profiles


def _profile(tmp_path: Path):
    return SaladWorld(tmp_path).profiles.profiles[0]


def _no_leak(section: dict, tmp_path: Path) -> None:
    text = json.dumps(section)
    for leak in (str(tmp_path), "operator-secret-dir", "salad/profiles.json", '"ZZ"'):
        assert leak not in text, leak


def test_unchanged_executor_profiles_are_fresh(tmp_path):
    profile = _profile(tmp_path)
    providers, config, _profiles = _executor(tmp_path, profile)
    fresh.record([providers], executor_config=config)
    assert fresh.health() == {"status": "fresh", "stale_files": []}
    assert fresh.launch_check(profile.name, profile) is None


def test_an_executor_profiles_edit_is_stale_and_alerts(tmp_path):
    profile = _profile(tmp_path)
    providers, config, profiles = _executor(tmp_path, profile)
    fresh.record([providers], executor_config=config)
    generation = fresh.generation()
    _write_profiles(profiles, profile, country="ZZ")  # a valid edit after start
    found = fresh.launch_check(profile.name, profile)
    assert (found.code, found.hold) == ("operator_config_stale", True)
    assert found.files == ("profiles.json",) and found.invalid == ()
    section = fresh.health()
    assert section["status"] == "stale"
    assert section["stale_files"] == ["profiles.json"]
    assert section["stale_kinds"] == [{"file": "profiles.json", "kind": "executor_profiles"}]
    assert section["fix_first_files"] == [] and section["launch_only_files"] == []
    assert section["remedy"] == fresh.PROFILES_RESTART_REMEDY
    assert "match control's profile" in section["remedy"]
    assert "operator_profile_mismatch" in section["remedy"]
    assert "profiles.json" not in section["remedy"] and str(tmp_path) not in section["remedy"]
    _no_leak(section, tmp_path)
    # A restart records the edited file: fresh again (and a new generation).
    fresh.record([providers], executor_config=config)
    assert fresh.health()["status"] == "fresh"
    assert fresh.generation() != generation


def test_the_alert_is_raised_on_operator_health(tmp_path):
    from fastapi.testclient import TestClient

    from tessera_control.api import create_app
    from tessera_control.store import initialize_state

    profile = _profile(tmp_path)
    providers, config, profiles = _executor(tmp_path, profile)
    state = tmp_path / "health-state"
    initialize_state(state)
    name, value = state.joinpath("owner.header").read_text().strip().split(": ", 1)
    client = TestClient(create_app(state))
    fresh.record([providers], executor_config=config)
    _write_profiles(profiles, profile, country="ZZ")
    health = client.get("/operator/health", headers={name: value}).json()
    alerts = [a for a in health["alerts"] if a["code"] == "operator_config_stale"]
    assert alerts and alerts[0]["severity"] == "warning"
    assert health["operator_config"]["stale_files"] == ["profiles.json"]
    _no_leak(health["operator_config"], tmp_path)


@pytest.mark.parametrize("change", ["remove", "invalid"])
def test_a_broken_executor_profiles_file_is_fix_first_launch_only(tmp_path, change):
    profile = _profile(tmp_path)
    providers, config, profiles = _executor(tmp_path, profile)
    fresh.record([providers], executor_config=config)
    if change == "remove":
        profiles.unlink()
    else:
        profiles.write_text('{"not": "ZZ"}')
    section = fresh.health()
    assert section["stale_files"] == ["profiles.json"]
    assert section["fix_first_files"] == ["profiles.json"]
    assert section["launch_only_files"] == ["profiles.json"]
    assert "fix or restore the named file(s) first" in section["remedy"]
    assert "launches cannot proceed on it (profiles.json)" in section["remedy"]
    assert "a restart now would fail" not in section["remedy"]
    _no_leak(section, tmp_path)
    found = fresh.launch_check(profile.name, profile)
    assert (found.code, found.hold) == ("operator_config_stale", True)
    assert found.invalid == (() if change == "remove" else ("profiles.json",))


def test_a_served_file_with_the_same_name_keeps_its_restart_reason(tmp_path):
    """A served ``profiles.json`` and the executor's ``salad/profiles.json`` share a name: each
    broken one is classified by its own path."""
    profile = _profile(tmp_path)
    providers, config, profiles = _executor(tmp_path, profile)
    served = _write_profiles(providers.parent / "profiles.json", profile)
    fresh.record(
        [served, providers],
        executor_config=config,
        validators={served: lambda path: json.loads(path.read_text())["profiles"]},
        kinds={served: "salad_campaign_profiles"},
    )
    profiles.unlink()
    section = fresh.health()
    assert section["launch_only_files"] == ["profiles.json"]
    assert "a restart now would fail" not in section["remedy"]
    served.unlink()
    section = fresh.health()
    assert section["stale_kinds"] == [
        {"file": "profiles.json", "kind": "executor_profiles"},
        {"file": "profiles.json", "kind": "salad_campaign_profiles"},
    ]
    assert "a restart now would fail (profiles.json)" in section["remedy"]
    assert "launches cannot proceed on it (profiles.json)" in section["remedy"]


def test_the_same_file_served_and_named_by_the_executor_is_recorded_once(tmp_path):
    profile = _profile(tmp_path)
    providers, config, profiles = _executor(tmp_path, profile)
    fresh.record([profiles, providers], executor_config=config)
    profiles.unlink()
    section = fresh.health()
    assert section["stale_kinds"] == [{"file": "profiles.json", "kind": "operator_file"}]
    assert section["launch_only_files"] == []  # served at start: a restart would fail
    assert "a restart now would fail (profiles.json)" in section["remedy"]


def test_a_retargeted_profiles_file_is_judged_by_the_new_target(tmp_path):
    """The executor config now names another profiles file: the config is stale; the old file
    is no longer the executor's copy, so removing it is not a fix-first item. A broken new
    target is, through the executor config's own validator."""
    profile = _profile(tmp_path)
    providers, config, old = _executor(tmp_path, profile)

    def executor_validator(path: Path) -> object:
        from tessera_control.deploy_state import _config_names
        from tessera_control.salad_campaign_profiles import load_profiles

        return load_profiles(_config_names(path)[0])

    fresh.record([providers], executor_config=config, validators={config: executor_validator})
    new = _write_profiles(old.parent / "profiles-v2.json", profile)
    config.write_text(json.dumps({"profiles_file": str(new), "profile": profile.name}))
    old.unlink()
    section = fresh.health()
    assert section["stale_files"] == ["executor.json", "profiles.json"]
    assert section["fix_first_files"] == []
    assert section["remedy"] == fresh.PROFILES_RESTART_REMEDY
    found = fresh.launch_check(profile.name, profile)
    assert (found.code, found.hold, found.invalid) == ("operator_config_stale", True, ())
    new.write_text("{broken")
    section = fresh.health()
    assert section["fix_first_files"] == ["executor.json"]
    assert section["launch_only_files"] == ["executor.json"]
    _no_leak(section, tmp_path)


def test_an_unreadable_executor_config_at_start_records_no_profiles_file(tmp_path):
    profile = _profile(tmp_path)
    providers, config, profiles = _executor(tmp_path, profile)
    config.write_text("{not json")
    fresh.record([providers], executor_config=config)
    profiles.unlink()  # never recorded: not stale (the launch is refused on the config)
    assert fresh.health() == {"status": "fresh", "stale_files": []}
    assert fresh.launch_problem(profile.name, profile) == "operator_profile_mismatch"
