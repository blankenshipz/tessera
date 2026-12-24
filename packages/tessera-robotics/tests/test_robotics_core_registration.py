"""The module against core's real discovery, registry, plan and activation code."""

from __future__ import annotations

import json
import tomllib
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest
import tessera_robotics as robotics

from tessera_control import availability, research_modules
from tessera_control.evaluation_models import registered_metric_categories, reset_metric_categories
from tessera_control.plan_seals import plan_seals
from tessera_control.research_checks import RequiredCheckRefused
from tessera_control.research_experiments import validate_experiment_content
from tessera_control.research_module_state import secret_field_problems, validate_module_config
from tessera_control.research_split_checks import declared_split_policy
from tessera_control.store import _connect, initialize_state, utc_now

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"
GROUP = "tessera.research_modules"
EXPERIMENT_ID = "rexp_" + "1" * 32


@pytest.fixture(autouse=True)
def installed(monkeypatch):
    """Exactly the entry points this package declares, and nothing else, look installed."""
    declared = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["entry-points"]
    assert declared == {GROUP: {"robotics": "tessera_robotics"}}
    entries = [EntryPoint(name, value, GROUP) for name, value in declared[GROUP].items()]
    monkeypatch.setattr(
        research_modules, "_entry_points", lambda group: entries if group == GROUP else []
    )
    research_modules.reset_modules()
    reset_metric_categories()
    yield
    research_modules.reset_modules()
    reset_metric_categories()


def test_entry_point_is_discovered_and_registers():
    (item,) = research_modules.discover_all()
    assert item["broken"] is None and item["plugin_name"] == "robotics"
    assert research_modules.module_ids() == ()  # installed is not enabled

    recorded = research_modules.load_plugin("robotics")
    assert recorded.manifest.module_id == robotics.MODULE_ID
    assert recorded.digest == item["digest"]
    assert set(recorded.manifest.content_pins) >= {"__init__.py", "models.py", "split.py"}
    assert set(registered_metric_categories()) == set(robotics.ROBOTICS_METRIC_CATEGORIES)
    assert secret_field_problems(robotics.config_model()) == []
    research_modules.unregister_module(robotics.MODULE_ID)
    assert registered_metric_categories() == {}


def locked_plan():
    data = robotics.example_experiment()
    data["status"] = "LOCKED"
    data["sealed_holdout"] |= {"protocol_sha256": "b" * 64, "scoring_rubric_sha256": "c" * 64}
    return data


def enable(database, config):
    """Write the row an approved enable proposal leaves behind."""
    _, config_digest = validate_module_config(robotics.config_model(), config)
    item = research_modules.installed_module(robotics.MODULE_ID)
    connection = _connect(database)
    try:
        connection.execute(
            """INSERT INTO research_module_state
            (module_id, enabled, module_version, module_digest, config_json,
             config_digest, revision, updated_at, updated_by)
            VALUES (?, 1, ?, ?, ?, ?, 1, ?, 'test')""",
            (
                robotics.MODULE_ID,
                item["manifest"].module_version,
                item["digest"],
                json.dumps(config),
                config_digest,
                utc_now(),
            ),
        )
        connection.commit()
    finally:
        connection.close()


def lock(database, extension):
    content, digest = validate_experiment_content(
        {
            "kind": "plan",
            "title": "Robotics plan",
            "question": "Does the policy generalize to unseen cells?",
            "universe": "The tasks of the sealed protocol.",
            "dates": {"start": "2026-01-01", "end": "2026-01-31"},
            "comparison": "None: one policy against its success criteria.",
            "statistic": "Autonomous success rate.",
            "test": "Interval clustered by cell.",
            "mid_test_event_rules": "A safety stop ends the episode.",
            "void_day_rules": "A void day is dropped.",
            "evidence_class": "confirmatory",
            "what_a_pass_would_not_show": "Success at other sites.",
            "metric_categories": ["robotics.task_success"],
            "extensions": {"robotics": extension},
        }
    )
    now = utc_now()
    connection = _connect(database)
    try:
        connection.execute(
            "INSERT INTO experiment_definitions (id, kind, title, org_id, created_at, created_by)"
            " VALUES (?, 'plan', 'Robotics plan', 'org_local', ?, 'test')",
            (EXPERIMENT_ID, now),
        )
        connection.execute(
            """INSERT INTO experiment_definition_versions
            (id, experiment_id, version, status, content_json, content_digest, proposal_digest,
             created_at, created_by, created_org_id, decided_at, decided_by)
            VALUES (?, ?, 1, 'locked', ?, ?, ?, ?, 'test', 'org_local', ?, 'test')""",
            ("rexver_" + "1" * 32, EXPERIMENT_ID, json.dumps(content), digest, digest, now, now),
        )
        connection.commit()
    finally:
        connection.close()
    return {"mode": "plan", "experiment_ref": f"{EXPERIMENT_ID}@{digest}"}


def test_data_only_activates(tmp_path):
    database, _ = initialize_state(tmp_path / "state")
    enable(database, {"mode": "data_only"})
    assert research_modules.configure_modules(database_path=database) == (robotics.MODULE_ID,)


def test_a_locked_plan_activates_and_seals_its_protocol(tmp_path):
    database, _ = initialize_state(tmp_path / "state")
    research_modules.load_plugin("robotics")  # the plan names a robotics.* metric
    config = lock(database, locked_plan())
    enable(database, config)
    assert research_modules.configure_modules(database_path=database) == (robotics.MODULE_ID,)
    connection = _connect(database)
    try:
        (seal,) = plan_seals(connection)
        assert (seal.snapshot_id, seal.digest) == ("example-holdout-protocol", "b" * 64)
        # Core reads a hook named split_policy as purged walk-forward. The module offers none, so
        # admission treats it as declaring no split policy instead of failing to read one.
        assert not hasattr(robotics, "split_policy")
        assert availability._declared_policy(connection, robotics.MODULE_ID, gated=False) is None
        # The documented gap: a core holdout claim needs that policy, so it stays closed.
        with pytest.raises(RequiredCheckRefused, match="declares no split policy"):
            declared_split_policy(connection, robotics.MODULE_ID)
    finally:
        connection.close()


def test_an_unsealed_plan_does_not_activate(tmp_path):
    database, _ = initialize_state(tmp_path / "state")
    research_modules.load_plugin("robotics")
    data = locked_plan()
    data["sealed_holdout"] |= {"protocol_artifact_id": None, "protocol_sha256": None}
    enable(database, lock(database, data))
    research_modules.reset_modules()
    connection = _connect(database)
    try:
        active, problem = research_modules.reconcile_module(connection, robotics.MODULE_ID)
    finally:
        connection.close()
    assert (active, problem) == (False, "config_refused:plan_holdout_not_sealed")
