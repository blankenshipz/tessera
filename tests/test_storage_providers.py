"""the storage-provider seam in core, with no remote provider installed."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest
from test_research_data_api import _agent, _decide, _ingest, _world

from tessera_control import storage_providers
from tessera_control.dated_data_store import LocalDatedDataStorage
from tessera_control.research_data_config import (
    DataConfigError,
    ResearchDataConfig,
    load_data_config,
    write_private,
)
from tessera_control.storage_providers import (
    StorageProviderManifest,
    StorageUnavailable,
    describe_storage,
    discover_storage_providers,
    resolve_storage,
)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _no_plugins(monkeypatch):
    monkeypatch.setattr(storage_providers, "_entry_points", lambda group: [])


def _config(tmp_path, **extra) -> ResearchDataConfig:
    return ResearchDataConfig.model_validate({"data_root": str(tmp_path / "data"), **extra})


def test_unset_storage_resolves_to_local_files(tmp_path):
    storage = resolve_storage(tmp_path, _config(tmp_path))
    assert type(storage) is LocalDatedDataStorage and storage.root == tmp_path / "data"
    explicit = resolve_storage(tmp_path, _config(tmp_path, storage={"provider": "local"}))
    assert type(explicit) is LocalDatedDataStorage


def test_a_named_provider_that_is_not_installed_fails_closed(tmp_path):
    config = _config(tmp_path, storage={"provider": "cloudflare.r2", "settings": {"bucket": "b1"}})
    with pytest.raises(StorageUnavailable, match="^storage_unavailable: .*not installed"):
        resolve_storage(tmp_path, config)


def test_broken_entry_points_are_listed_and_never_shadow_local(monkeypatch, tmp_path):
    broken = EntryPoint("vendor.broken", "no_such_module_del17:Nope", "tessera.storage_providers")
    shadow = EntryPoint("local", "no_such_module_del17:Local", "tessera.storage_providers")
    monkeypatch.setattr(storage_providers, "_entry_points", lambda group: [broken, shadow])
    found = {item.provider_id: item for item in discover_storage_providers()}
    assert found["vendor.broken"].provider is None
    assert found["vendor.broken"].error == "ModuleNotFoundError"
    assert found["local"].provider is storage_providers.LocalStorageProvider
    config = _config(tmp_path, storage={"provider": "vendor.broken"})
    with pytest.raises(StorageUnavailable, match="failed to load"):
        resolve_storage(tmp_path, config)


def test_manifest_refuses_unknown_capabilities_and_has_a_stable_digest():
    with pytest.raises(ValueError, match="unknown storage capabilities"):
        StorageProviderManifest("x", "1", "x", capabilities=frozenset({"teleport"}))
    manifest = storage_providers.LocalStorageProvider.manifest
    assert manifest.digest == StorageProviderManifest(**manifest.__dict__).digest
    assert manifest.to_json()["capabilities"] == ["local_working_copy"]


@pytest.mark.parametrize(
    "storage",
    [
        {"provider": "x.y", "settings": {"secret_access_key": "abc"}},
        {"provider": "x.y", "settings": {"nested": {"api_token": "abc"}}},
        {"provider": "x.y", "settings": {"bucket": "credential-ref:sneaky"}},
        {"provider": "x.y", "secrets": {"secret_access_key": "plain-inline-value"}},
        {"provider": "x.y", "endpoint": "https://example"},
    ],
)
def test_storage_config_refuses_inline_secrets(tmp_path, storage):
    path = tmp_path / "research-data.json"
    write_private(path, json.dumps({"data_root": str(tmp_path / "d"), "storage": storage}))
    with pytest.raises(DataConfigError):
        load_data_config(tmp_path)


def test_storage_listing_names_secrets_never_values(tmp_path):
    config = _config(
        tmp_path,
        storage={"provider": "local", "secrets": {"api_key": "credential-ref:some-ref"}},
    )
    listed = describe_storage(tmp_path, config)
    assert listed["active_provider"] == "local"
    assert listed["configured_secret_names"] == ["api_key"]
    assert "some-ref" not in json.dumps(listed)
    assert [p["provider_id"] for p in listed["providers"]] == ["local", "platform.artifacts"]


def test_data_api_lists_storage_read_only_and_defaults_to_local(tmp_path):
    env, client, owner = _world(tmp_path)
    reader = _agent(env, ["data:read"], "reader")
    listed = client.get("/data/storage", headers=reader)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["active_provider"] == "local" and body["cursor"]
    assert body["providers"][0]["provider_id"] == "local" and body["providers"][0]["active"]
    pinned = client.get("/data/storage", headers=reader, params={"as_of_cursor": body["cursor"]})
    assert pinned.json() == body
    assert client.post("/data/storage", headers=reader, json={}).status_code == 405
    # The local default still runs an ingest end to end.
    proposer = _agent(env, ["data:read", "data:propose"], "proposer")
    row = _ingest(client, proposer).json()
    done = _decide(client, f"/data/ingests/{row['id']}/run", row, owner, "r1").json()
    assert done["status"] == "succeeded" and "storage_sync" not in done["result"]


def test_data_api_refuses_to_run_when_the_named_provider_is_missing(tmp_path):
    env, client, owner = _world(tmp_path)
    path = env.state / "research-data.json"
    config = json.loads(path.read_text())
    config["storage"] = {"provider": "cloudflare.r2", "settings": {"bucket": "b1"}}
    write_private(path, json.dumps(config))
    proposer = _agent(env, ["data:read", "data:propose"], "proposer")
    row = _ingest(client, proposer).json()
    refused = _decide(client, f"/data/ingests/{row['id']}/run", row, owner, "r1")
    assert refused.status_code == 409 and refused.json()["code"] == "storage_unavailable"
    assert client.get(f"/data/requests/{row['id']}", headers=proposer).json()["status"] == (
        "proposed"
    )
    assert not (tmp_path / "data").exists()  # no silent local fallback


def test_core_never_imports_a_remote_storage_provider():
    """Static: no core or MCP module imports a storage plugin, boto or Cloudflare code."""
    banned = re.compile(
        r"^\s*(from|import)\s+(tessera_storage_\w+|boto3|botocore|cloudflare)\b", re.MULTILINE
    )
    offenders = [
        str(path.relative_to(ROOT))
        for package in ("tessera_control", "tessera_mcp")
        for path in (ROOT / "src" / package).rglob("*.py")
        if banned.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []
    # The S3/R2 storage modules are core: they must be scanned and stay plugin-free.
    scanned = {path.name for path in (ROOT / "src" / "tessera_control").rglob("*.py")}
    assert {
        "s3_errors.py",
        "s3_sigv4.py",
        "stage_output_storage.py",
        "storage_preflight.py",
    } <= scanned


def test_core_works_without_the_r2_plugin_installed(tmp_path):
    """A fresh interpreter with only ``src`` on the path (no plugin package) and the plugin
    import blocked: core loads, lists only ``local`` and opens local storage."""
    script = f"""
import sys, json
sys.modules["tessera_storage_cloudflare_r2"] = None  # importing it would fail
from tessera_control import storage_providers, research_data_commands, research_data_api
from tessera_control.research_data_config import ResearchDataConfig
from tessera_control.dated_data_store import LocalDatedDataStorage
ids = [p.provider_id for p in storage_providers.discover_storage_providers()
       if p.provider is not None]
config = ResearchDataConfig.model_validate({{"data_root": {str(tmp_path / "d")!r}}})
storage = storage_providers.resolve_storage({str(tmp_path)!r}, config)
loaded = sorted(m for m in sys.modules if sys.modules[m] is not None and
                any(w in m for w in ("cloudflare", "r2", "boto")))
print(json.dumps({{"ids": ids, "local": type(storage) is LocalDatedDataStorage,
                  "loaded": loaded}}))
"""
    out = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
        cwd=ROOT,
        env={"PYTHONPATH": str(ROOT / "src"), "PATH": "/usr/bin:/bin"},
    )
    result = json.loads(out.stdout.strip().splitlines()[-1])
    assert result["local"] is True and "local" in result["ids"]
    assert "cloudflare.r2" not in result["ids"]
    assert result["loaded"] == []
