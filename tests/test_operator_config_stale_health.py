"""ADR 0312: /operator/health raises operator_config_stale while launches are held on it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tessera_control import operator_config_freshness as fresh
from tessera_control.api import create_app
from tessera_control.store import initialize_state


@pytest.fixture(autouse=True)
def _clean():
    fresh.clear()
    yield
    fresh.clear()


def _setup(tmp_path: Path) -> tuple[TestClient, dict[str, str]]:
    state = tmp_path / "state"
    initialize_state(state)
    name, value = state.joinpath("owner.header").read_text().strip().split(": ", 1)
    return TestClient(create_app(state)), {name: value}


def _config(tmp_path: Path) -> tuple[Path, Path]:
    directory = tmp_path / "operator-secret-dir"
    directory.mkdir()
    profiles = directory / "salad-profiles.json"
    providers = directory / "campaign-providers.json"
    profiles.write_text(json.dumps({"profiles": [{"name": "cpu", "country": "GB"}]}))
    providers.write_text(json.dumps({"salad": {"width": 3}}))
    return profiles, providers


def _alerts(health: dict) -> list[dict]:
    return [a for a in health["alerts"] if a["code"] == "operator_config_stale"]


def test_not_recorded_raises_nothing(tmp_path):
    client, owner = _setup(tmp_path)
    health = client.get("/operator/health", headers=owner).json()
    assert _alerts(health) == []
    assert health["operator_config"] == {"status": "not_recorded", "stale_files": []}


def test_fresh_config_raises_nothing(tmp_path):
    client, owner = _setup(tmp_path)
    profiles, providers = _config(tmp_path)
    fresh.record([profiles, providers])
    health = client.get("/operator/health", headers=owner).json()
    assert _alerts(health) == []
    assert health["operator_config"] == {"status": "fresh", "stale_files": []}


@pytest.mark.parametrize("change", ["edit", "remove"])
def test_stale_config_raises_a_warning_naming_files_only_and_clears(tmp_path, change):
    client, owner = _setup(tmp_path)
    profiles, providers = _config(tmp_path)
    original = profiles.read_bytes()
    fresh.record([profiles, providers])
    if change == "edit":
        profiles.write_text(json.dumps({"profiles": [{"name": "cpu", "country": "US"}]}))
    else:
        profiles.unlink()
    health = client.get("/operator/health", headers=owner).json()
    assert _alerts(health) == [{"code": "operator_config_stale", "severity": "warning"}]
    section = health["operator_config"]
    assert section["status"] == "stale"
    assert section["stale_files"] == ["salad-profiles.json"]
    if change == "edit":
        # A valid edit: a restart applies it.
        assert section["fix_first_files"] == []
        assert section["remedy"].startswith("restart control")
    else:
        # A removed file: a restart would fail on it, so fix or restore it first.
        assert section["fix_first_files"] == ["salad-profiles.json"]
        assert (
            "fix or restore the named file(s) first; a restart now would fail" in section["remedy"]
        )
        assert section["launch_only_files"] == []
        assert not section["remedy"].startswith("restart control")
    body = json.dumps(health)
    for leak in (str(tmp_path), "operator-secret-dir", '"country"'):
        assert leak not in body, leak
    # Undoing the change (the same bytes as at start) clears the alert without a restart.
    profiles.write_bytes(original)
    health = client.get("/operator/health", headers=owner).json()
    assert _alerts(health) == []
    assert health["operator_config"]["status"] == "fresh"


def test_a_restart_on_the_changed_file_clears_it(tmp_path):
    client, owner = _setup(tmp_path)
    profiles, providers = _config(tmp_path)
    fresh.record([profiles, providers])
    providers.write_text(json.dumps({"salad": {"width": 3}, "note": 1}))
    assert _alerts(client.get("/operator/health", headers=owner).json())
    fresh.record([profiles, providers])  # what tessera serve does at its next start
    assert not _alerts(client.get("/operator/health", headers=owner).json())


def _strict(path: Path) -> object:
    document = json.loads(path.read_text())
    if not isinstance(document.get("profiles"), list):
        raise ValueError(f"bad document: {path.read_text()}")
    return document


def test_an_invalid_change_says_fix_first_not_restart(tmp_path):
    client, owner = _setup(tmp_path)
    profiles, providers = _config(tmp_path)
    fresh.record([profiles, providers], validators={profiles: _strict})
    profiles.write_text(json.dumps({"country-secret": "XX"}))
    section = client.get("/operator/health", headers=owner).json()["operator_config"]
    assert section["status"] == "stale"
    assert section["fix_first_files"] == ["salad-profiles.json"]
    assert "fix or restore the named file(s) first; a restart now would fail" in section["remedy"]
    assert "salad-profiles.json" in section["remedy"]
    # No validator error text (which quotes contents) and no path in the view.
    for leak in ("country-secret", "bad document", str(tmp_path)):
        assert leak not in json.dumps(section), leak
    # A valid edit of the same file goes back to the restart remedy.
    profiles.write_text(json.dumps({"profiles": [{"name": "cpu", "country": "US"}]}))
    section = client.get("/operator/health", headers=owner).json()["operator_config"]
    assert section["fix_first_files"] == []
    assert section["remedy"].startswith("restart control")


def test_mixed_stale_files_name_only_the_broken_one(tmp_path):
    profiles, providers = _config(tmp_path)
    fresh.record([profiles, providers], validators={profiles: _strict})
    profiles.write_text(json.dumps({"profiles": [{"name": "cpu", "country": "US"}]}))
    providers.unlink()
    section = fresh.health()
    assert section["stale_files"] == ["campaign-providers.json", "salad-profiles.json"]
    assert section["fix_first_files"] == ["campaign-providers.json"]
    assert "a restart now would fail (campaign-providers.json)" in section["remedy"]


def test_a_removed_executor_config_blocks_launches_but_not_a_restart(tmp_path):
    profiles, providers = _config(tmp_path)
    executor = profiles.parent / "executor.json"
    executor.write_text(json.dumps({"profiles": str(profiles)}))
    fresh.record([profiles, providers], executor_config=executor)
    executor.unlink()
    section = fresh.health()
    assert section["stale_files"] == ["executor.json"]
    assert section["fix_first_files"] == ["executor.json"]
    assert section["launch_only_files"] == ["executor.json"]
    assert "fix or restore the named file(s) first" in section["remedy"]
    assert "launches cannot proceed on it (executor.json)" in section["remedy"]
    assert "a restart now would fail" not in section["remedy"]
    assert str(tmp_path) not in json.dumps(section)


def test_executor_and_provider_files_both_broken_name_each_reason(tmp_path):
    profiles, providers = _config(tmp_path)
    executor = profiles.parent / "executor.json"
    executor.write_text("{}")
    fresh.record([profiles, providers], executor_config=executor)
    executor.unlink()
    providers.unlink()
    section = fresh.health()
    assert section["launch_only_files"] == ["executor.json"]
    assert "a restart now would fail (campaign-providers.json)" in section["remedy"]
    assert "launches cannot proceed on it (executor.json)" in section["remedy"]


def test_health_logs_nothing_while_stale(tmp_path, caplog):
    profiles, providers = _config(tmp_path)
    fresh.record([profiles, providers], validators={profiles: _strict})
    profiles.write_text("{not json")
    with caplog.at_level("DEBUG"):
        assert fresh.health()["fix_first_files"] == ["salad-profiles.json"]
    assert caplog.records == []
