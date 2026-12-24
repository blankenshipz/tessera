"""Module registration (ADR 0192), vocabulary and digests."""

from __future__ import annotations

import sys
import tomllib
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
for _src in sorted(REPO.glob("packages/tessera-worldsim*/src")):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

import tessera_worldsim as worldsim  # noqa: E402

from tessera_control import evaluation_models, research_modules  # noqa: E402
from tessera_control.research_module_state import validate_module_config  # noqa: E402
from tessera_control.store import canonical_digest as core_digest  # noqa: E402


@pytest.fixture(autouse=True)
def clean_registry():
    research_modules.reset_modules()
    yield
    research_modules.reset_modules()


def test_registers_with_its_vocabulary_and_unregisters_cleanly():
    recorded = research_modules.register_module(worldsim)
    assert recorded.manifest.module_id == "tessera.worldsim"
    assert recorded.manifest.contract_version == worldsim.CONTRACT_VERSION
    assert "plan.py" in recorded.manifest.content_pins
    labels = evaluation_models.registered_metric_categories()
    assert set(labels) == set(worldsim.WORLDSIM_METRICS) == set(recorded.categories)
    assert labels["worldsim.failure_horizon"] == "Failure horizon"
    research_modules.reset_modules()
    assert evaluation_models.registered_metric_categories() == {}


def test_a_second_registration_is_refused():
    research_modules.register_module(worldsim)
    with pytest.raises(ValueError, match="already registered"):
        research_modules.register_module(worldsim)


def test_vocabulary_covers_every_battery():
    batteries = {item.battery for item in worldsim.WORLDSIM_METRICS.values()}
    assert batteries == {
        "scene_validity",
        "multi_view_consistency",
        "long_horizon_stability",
        "action_response",
        "physical_accuracy",
        "downstream_value",
        "visual_quality",
    }
    assert all(name.startswith("worldsim.") for name in worldsim.WORLDSIM_METRICS)


def test_declared_entry_points_are_discovered_once(monkeypatch):
    project = tomllib.loads(
        (REPO / "packages" / "tessera-worldsim" / "pyproject.toml").read_text()
    )["project"]
    declared = {
        group: [EntryPoint(name, value, group) for name, value in rows.items()]
        for group, rows in project["entry-points"].items()
    }
    assert set(declared) == set(research_modules.ENTRY_POINT_GROUPS)
    monkeypatch.setattr(research_modules, "_entry_points", lambda group: declared[group])
    (item,) = research_modules.discover_all()
    assert item["broken"] is None
    assert item["manifest"].module_id == worldsim.MODULE_ID
    assert research_modules.module_ids() == ()  # discovery enables nothing
    assert research_modules.load_plugin("worldsim").digest == item["digest"]


def test_config_has_no_settings():
    assert validate_module_config(worldsim.config_model(), {})[0] == {}
    with pytest.raises(ValueError, match="invalid module config"):
        validate_module_config(worldsim.config_model(), {"mode": "x"})


def test_digest_is_canonical_and_matches_core():
    value = {"b": [1, 2.5, None], "a": "\u00e9"}
    assert worldsim.canonical_json(value) == b'{"a":"\\u00e9","b":[1,2.5,null]}'
    assert worldsim.canonical_digest(value) == core_digest(value)
    assert worldsim.canonical_digest({"a": 1, "b": 2}) == worldsim.canonical_digest(
        {"b": 2, "a": 1}
    )
    with pytest.raises(ValueError):
        worldsim.canonical_digest({"a": float("nan")})
