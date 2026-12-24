"""Test against this checkout's sources, whether or not the packages are installed."""

from __future__ import annotations

import sys
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1]
for source in (PACKAGE.parents[1] / "src", PACKAGE / "src"):
    if source.is_dir():
        sys.path.insert(0, str(source))


@pytest.fixture
def clean_registry():
    from tessera_control.evaluation_models import reset_metric_categories
    from tessera_control.research_modules import reset_modules

    reset_modules()
    reset_metric_categories()
    yield
    reset_modules()
    reset_metric_categories()


@pytest.fixture
def installed(clean_registry, monkeypatch):
    """Discovery sees exactly this module, through the entry point pyproject.toml declares."""
    import tomllib

    from tessera_control import research_modules

    project = tomllib.loads((PACKAGE / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    points = [
        EntryPoint(name=name, value=value, group=group)
        for group, rows in project["entry-points"].items()
        for name, value in rows.items()
    ]
    monkeypatch.setattr(
        research_modules,
        "_entry_points",
        lambda group: [point for point in points if point.group == group],
    )
    research_modules._DISCOVERY.clear()


@pytest.fixture
def locked_plan():
    """``locked_plan(**changes)``: a synthetic plan that passes every LOCKED check."""
    import tessera_materials

    def build(**changes):
        plan = tessera_materials.example_experiment()
        plan["status"] = "LOCKED"
        plan["status_note"] = "Synthetic test plan."
        plan["cascade"]["spec_digest"] = "1" * 64
        plan["hazard_screen"]["policy_digest"] = "2" * 64
        plan["reference_set"]["digest"] = "3" * 64
        plan["sibling_packages"]["tessera-materials-structures"]["digest"] = "4" * 64
        plan["sealed_holdout"] |= {
            "snapshot": {"snapshot_id": "snap_example", "digest": "5" * 64},
            "claim_scope": "materials-example",
        }
        return plan | changes

    return build
