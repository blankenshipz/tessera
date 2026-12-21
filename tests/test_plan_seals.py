"""Plan seals: every locked plan version's pinned sealed inputs (trading gate v2, step E1).

Synthetic module and placeholder digests only."""

from __future__ import annotations

import json
import sqlite3
import uuid
from types import SimpleNamespace

import pytest
from synthetic_module_fixture import synthetic, synthetic_plan_content

from tessera_control import research_experiments, research_modules
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.plan_seals import (
    PLAN_SEAL_UNREADABLE,
    PlanSeal,
    PlanSealRefused,
    SealedWindow,
    plan_sealed_digests,
    plan_sealed_snapshot_ids,
    plan_sealed_windows,
    plan_seals,
)
from tessera_control.research_experiments import create_experiment_definition_schema
from tessera_control.research_modules import register_module, reset_modules

NOW = "2026-01-01T00:00:00Z"
PIN_A = {"snapshot_id": "snap_example_a", "digest": "a" * 64}
PIN_B = {"snapshot_id": "snap_example_b", "digest": "b" * 64}


@pytest.fixture(autouse=True)
def _clean():
    reset_modules()
    reset_metric_categories()
    yield
    reset_modules()
    reset_metric_categories()


@pytest.fixture
def connection():
    db = sqlite3.connect(":memory:")
    create_experiment_definition_schema(db)
    yield db
    db.close()


def _extension(pin=None):
    holdout = dict(synthetic().example_experiment()["sealed_holdout"])
    if pin is not None:
        holdout["snapshot"] = pin
    return synthetic_plan_content(sealed_holdout=holdout)


def _experiment(db) -> str:
    experiment_id = "rexp_" + uuid.uuid4().hex
    db.execute(
        "INSERT INTO experiment_definitions VALUES (?, 'plan', 't', 'org_local', ?, 'p')",
        (experiment_id, NOW),
    )
    return experiment_id


def _version(db, experiment_id, version, status, extensions):
    content = {"kind": "plan", "title": "t", "extensions": extensions}
    db.execute(
        """INSERT INTO experiment_definition_versions
        (id, experiment_id, version, status, content_json, content_digest, proposal_digest,
         created_at, created_by, created_org_id, decided_at)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (
            "rexver_" + uuid.uuid4().hex,
            experiment_id,
            version,
            status,
            json.dumps(content, sort_keys=True),
            "c" * 64,
            "c" * 64,
            NOW,
            "p",
            "org_local",
            None if status == "proposed" else NOW,
        ),
    )


def test_a_locked_plan_pin_is_a_seal(connection):
    register_module(synthetic())
    experiment_id = _experiment(connection)
    _version(connection, experiment_id, 1, "locked", {"synthetic": _extension(PIN_A)})
    assert plan_seals(connection) == [
        PlanSeal("tessera.synthetic", experiment_id, PIN_A["snapshot_id"], PIN_A["digest"])
    ]
    assert plan_sealed_digests(connection) == frozenset({PIN_A["digest"]})
    assert plan_sealed_snapshot_ids(connection) == frozenset({PIN_A["snapshot_id"]})


def test_a_locked_plan_without_a_pin_seals_nothing(connection):
    register_module(synthetic())
    _version(connection, _experiment(connection), 1, "locked", {"synthetic": _extension()})
    assert plan_seals(connection) == []


def test_a_superseded_locked_version_still_seals(connection):
    register_module(synthetic())
    experiment_id = _experiment(connection)
    _version(connection, experiment_id, 1, "locked", {"synthetic": _extension(PIN_A)})
    _version(connection, experiment_id, 2, "locked", {"synthetic": _extension()})
    assert plan_sealed_digests(connection) == frozenset({PIN_A["digest"]})
    _version(connection, experiment_id, 3, "locked", {"synthetic": _extension(PIN_B)})
    assert plan_sealed_digests(connection) == frozenset({PIN_A["digest"], PIN_B["digest"]})
    assert plan_sealed_snapshot_ids(connection) == frozenset(
        {PIN_A["snapshot_id"], PIN_B["snapshot_id"]}
    )


@pytest.mark.parametrize("status", ["proposed", "rejected"])
def test_a_proposed_or_rejected_version_seals_nothing(connection, status):
    register_module(synthetic())
    _version(connection, _experiment(connection), 1, status, {"synthetic": _extension(PIN_A)})
    assert plan_seals(connection) == []
    assert plan_sealed_digests(connection) == frozenset()


def _owner_without_the_hook(monkeypatch):
    target = SimpleNamespace(experiment_extension_model=synthetic().experiment_extension_model)
    monkeypatch.setattr(
        research_experiments,
        "_extension_model_for_namespace",
        lambda namespace: ("tessera.synthetic", target),
    )


@pytest.mark.parametrize("pin", [PIN_A, None])
def test_a_module_without_the_hook_is_refused_when_its_namespace_has_a_locked_plan(
    connection, monkeypatch, pin
):
    # A downgrade to a version without the hook must not drop the seals silently; the
    # version's pins cannot be read, so even a plan that may pin nothing refuses.
    _owner_without_the_hook(monkeypatch)
    _version(connection, _experiment(connection), 1, "locked", {"synthetic": _extension(pin)})
    with pytest.raises(PlanSealRefused) as refused:
        plan_seals(connection)
    assert refused.value.code == PLAN_SEAL_UNREADABLE
    assert "tessera.synthetic" in refused.value.detail
    assert "snap_example" not in refused.value.detail


@pytest.mark.parametrize("status", ["proposed", "rejected"])
def test_a_module_without_the_hook_and_no_locked_plan_seals_nothing(
    connection, monkeypatch, status
):
    _owner_without_the_hook(monkeypatch)
    _version(connection, _experiment(connection), 1, status, {"synthetic": _extension(PIN_A)})
    assert plan_seals(connection) == []


def _raises(extension):
    raise RuntimeError("broken hook")


@pytest.mark.parametrize(
    "hook",
    [
        _raises,
        lambda extension: None,
        lambda extension: {"snapshot_id": "snap_example_a", "digest": "a" * 64},
        lambda extension: ["snap_example_a"],
        lambda extension: [{"name": "sealed_holdout", "digest": "a" * 64}],
        lambda extension: [{"name": "sealed_holdout", "snapshot_id": "", "digest": "a" * 64}],
        lambda extension: [{"name": "sealed_holdout", "snapshot_id": 7, "digest": "a" * 64}],
        lambda extension: [{"name": "sealed_holdout", "snapshot_id": "s", "digest": "A" * 64}],
        lambda extension: [{"name": "sealed_holdout", "snapshot_id": "s", "digest": "a" * 63}],
        lambda extension: [{"name": "sealed_holdout", "snapshot_id": "s"}],
        lambda extension: [{"snapshot_id": "s", "digest": "a" * 64}],
    ],
)
def test_a_hook_that_raises_or_returns_garbage_is_refused(connection, monkeypatch, hook):
    module = synthetic()
    register_module(module)
    monkeypatch.setattr(module, "plan_sealed_inputs", hook)
    _version(connection, _experiment(connection), 1, "locked", {"synthetic": _extension(PIN_A)})
    for read in (plan_seals, plan_sealed_digests, plan_sealed_snapshot_ids):
        with pytest.raises(PlanSealRefused) as raised:
            read(connection)
        assert raised.value.code == PLAN_SEAL_UNREADABLE


def test_an_invalid_extension_is_refused_not_skipped(connection):
    register_module(synthetic())
    _version(connection, _experiment(connection), 1, "locked", {"synthetic": {"x": 1}})
    with pytest.raises(PlanSealRefused) as raised:
        plan_seals(connection)
    assert raised.value.code == PLAN_SEAL_UNREADABLE


def test_an_extension_with_no_installed_module_is_skipped(connection, monkeypatch):
    monkeypatch.setattr(research_modules, "discover_all", lambda: ())
    register_module(synthetic())
    experiment_id = _experiment(connection)
    _version(
        connection,
        experiment_id,
        1,
        "locked",
        {
            "nobody_installed": {"sealed_holdout": {"snapshot": PIN_B}},
            "synthetic": _extension(PIN_A),
        },
    )
    assert plan_sealed_digests(connection) == frozenset({PIN_A["digest"]})


_BROKEN = {"plugin_name": "example_plugin", "broken": "ImportError: example"}


@pytest.mark.parametrize(
    "broken",
    [
        _BROKEN,
        {**_BROKEN, "manifest": SimpleNamespace(module_id="tessera.nobody_installed")},
    ],
    ids=["without-module-id", "owning-the-namespace"],
)
def test_a_broken_installed_module_is_refused_not_skipped(connection, monkeypatch, broken):
    monkeypatch.setattr(research_modules, "discover_all", lambda: (broken,))
    _version(
        connection,
        _experiment(connection),
        1,
        "locked",
        {"nobody_installed": {"sealed_holdout": {"snapshot": PIN_B}}},
    )
    with pytest.raises(PlanSealRefused) as raised:
        plan_seals(connection)
    assert raised.value.code == PLAN_SEAL_UNREADABLE


def test_a_broken_module_owning_another_namespace_does_not_refuse(connection, monkeypatch):
    broken = {**_BROKEN, "manifest": SimpleNamespace(module_id="tessera.someone_else")}
    monkeypatch.setattr(research_modules, "discover_all", lambda: (broken,))
    _version(
        connection,
        _experiment(connection),
        1,
        "locked",
        {"nobody_installed": {"sealed_holdout": {"snapshot": PIN_B}}},
    )
    assert plan_seals(connection) == []


def test_an_instance_without_the_experiment_tables_has_no_seals():
    db = sqlite3.connect(":memory:")
    try:
        assert plan_seals(db) == []
    finally:
        db.close()


# -- sealed windows by date (ADR 0345) -------------------------------------------------------


def _windowed(pin=None, connectors=("example.connector",)):
    extension = _extension(pin)
    extension["sealed_holdout"] = {**extension["sealed_holdout"], "connectors": list(connectors)}
    return extension


def test_a_locked_plan_with_connectors_declares_its_windows(connection):
    register_module(synthetic())
    experiment_id = _experiment(connection)
    _version(
        connection,
        experiment_id,
        1,
        "locked",
        {"synthetic": _windowed(connectors=("example.connector", "other.connector"))},
    )
    assert plan_sealed_windows(connection) == [
        SealedWindow(
            "tessera.synthetic",
            experiment_id,
            "sealed_holdout",
            connector,
            "2010-01-01",
            "2010-12-31",
        )
        for connector in ("example.connector", "other.connector")
    ]


def test_windows_of_a_superseded_version_still_count_and_proposals_do_not(connection):
    register_module(synthetic())
    experiment_id = _experiment(connection)
    _version(connection, experiment_id, 1, "locked", {"synthetic": _windowed()})
    _version(connection, experiment_id, 2, "locked", {"synthetic": _extension()})
    _version(connection, experiment_id, 3, "proposed", {"synthetic": _windowed(("x.y",))})
    assert [w.connector_id for w in plan_sealed_windows(connection)] == ["example.connector"]


def test_a_module_without_the_window_hook_declares_no_window(connection, monkeypatch):
    module = synthetic()
    register_module(module)
    monkeypatch.delattr(module, "plan_sealed_windows")
    _version(connection, _experiment(connection), 1, "locked", {"synthetic": _windowed()})
    assert plan_sealed_windows(connection) == []


def test_unreadable_byte_seals_trip_the_window_reader(connection, monkeypatch):
    # The tripwire: a module rolled back past ``connectors`` cannot parse the locked version,
    # so its plan_sealed_inputs raises, and the windows are unreadable too.
    module = synthetic()
    register_module(module)
    monkeypatch.delattr(module, "plan_sealed_windows")
    monkeypatch.setattr(module, "plan_sealed_inputs", _raises)
    _version(connection, _experiment(connection), 1, "locked", {"synthetic": _windowed()})
    with pytest.raises(PlanSealRefused) as raised:
        plan_sealed_windows(connection)
    assert raised.value.code == PLAN_SEAL_UNREADABLE


def test_a_downgraded_strict_model_refuses_a_locked_plan_with_connectors(connection, monkeypatch):
    module = synthetic()
    register_module(module)
    _version(connection, _experiment(connection), 1, "locked", {"synthetic": _windowed()})

    def strict_old_inputs(extension):
        if "connectors" in extension["sealed_holdout"]:
            raise ValueError("extra field not permitted")
        return []

    monkeypatch.delattr(module, "plan_sealed_windows")
    monkeypatch.setattr(module, "plan_sealed_inputs", strict_old_inputs)
    with pytest.raises(PlanSealRefused):
        plan_sealed_windows(connection)


_GOOD = {
    "name": "sealed_holdout",
    "connector_id": "a.b",
    "start": "2010-01-01",
    "end": "2010-01-01",
}


@pytest.mark.parametrize(
    "hook",
    [
        _raises,
        lambda extension: None,
        lambda extension: _GOOD,
        lambda extension: ["a.b"],
        lambda extension: [{k: v for k, v in _GOOD.items() if k != "end"}],
        lambda extension: [{**_GOOD, "extra": 1}],
        lambda extension: [{**_GOOD, "name": ""}],
        lambda extension: [{**_GOOD, "connector_id": ""}],
        lambda extension: [{**_GOOD, "connector_id": "A-b"}],
        lambda extension: [{**_GOOD, "connector_id": 7}],
        lambda extension: [{**_GOOD, "start": "2010-02-30"}],
        lambda extension: [{**_GOOD, "start": "2010-1-01"}],
        lambda extension: [{**_GOOD, "end": "2010-01-01T00:00:00Z"}],
        lambda extension: [{**_GOOD, "start": "2010-01-02"}],
    ],
)
def test_a_window_hook_that_raises_or_returns_garbage_is_refused(connection, monkeypatch, hook):
    module = synthetic()
    register_module(module)
    monkeypatch.setattr(module, "plan_sealed_windows", hook)
    _version(connection, _experiment(connection), 1, "locked", {"synthetic": _extension()})
    with pytest.raises(PlanSealRefused) as raised:
        plan_sealed_windows(connection)
    assert raised.value.code == PLAN_SEAL_UNREADABLE


def test_a_well_formed_window_hook_is_read(connection, monkeypatch):
    module = synthetic()
    register_module(module)
    monkeypatch.setattr(module, "plan_sealed_windows", lambda extension: [_GOOD])
    _version(connection, _experiment(connection), 1, "locked", {"synthetic": _extension()})
    (window,) = plan_sealed_windows(connection)
    assert (window.connector_id, window.start, window.end) == ("a.b", "2010-01-01", "2010-01-01")


def test_an_instance_without_the_experiment_tables_has_no_windows():
    db = sqlite3.connect(":memory:")
    try:
        assert plan_sealed_windows(db) == []
    finally:
        db.close()
