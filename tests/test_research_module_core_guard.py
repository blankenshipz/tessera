"""The research-module loader refuses AND rolls back a change to a guarded registry (ADR 0192).

These tests assert on the live globals after the refusal. The autouse fixture only cleans up
after a failing test; it runs after the assertions, so it cannot hide a missing rollback.
"""

from __future__ import annotations

import sys
from importlib.metadata import EntryPoint

import pytest

from tessera_control import (
    campaign_gates,
    campaign_providers,
    evaluation_models,
    program_budget,
    provider_trust,
    research_modules,
)
from tessera_control.evaluation_models import (
    register_metric_category,
    registered_metric_categories,
    reset_metric_categories,
    unregister_metric_category,
)
from tessera_control.research_modules import (
    MetricVocabularyEntry,
    ResearchModuleManifest,
    discover_all,
    load_plugin,
    module_ids,
    register_module,
    reset_modules,
)

GROUP = "tessera.research_modules"
PLUGINS = ("s40_import_plugin", "s40_callable_plugin", "s40_good_plugin")


def _state() -> dict:
    """The live value of every guarded registry (and the identity of the shared dicts)."""
    return {
        "providers": (id(campaign_providers._PROVIDERS), dict(campaign_providers._PROVIDERS)),
        "go_classes": campaign_gates._GO_CLASSES,
        "budget": (program_budget._config, program_budget._broken),
        "trust": (provider_trust._current, provider_trust._loaded_at),
        "core_categories": evaluation_models.CORE_METRIC_CATEGORIES,
        "core_names": dict(evaluation_models.METRIC_CATEGORY_DISPLAY_NAMES),
        "categories": registered_metric_categories(),
        "modules": dict(research_modules._MODULES),
        "plugin_names": dict(research_modules._PLUGIN_NAMES),
    }


@pytest.fixture(autouse=True)
def _clean():
    reset_modules()
    reset_metric_categories()
    provider_trust.current_policy()  # fill the lazy default, so identity is comparable
    live = campaign_providers._PROVIDERS
    providers = dict(live)
    names = dict(evaluation_models.METRIC_CATEGORY_DISPLAY_NAMES)
    go_classes = campaign_gates._GO_CLASSES
    budget = (program_budget._config, program_budget._broken)
    trust = (provider_trust._current, provider_trust._loaded_at)
    try:
        yield
    finally:
        live.clear()
        live.update(providers)
        campaign_providers._PROVIDERS = live
        evaluation_models.METRIC_CATEGORY_DISPLAY_NAMES.clear()
        evaluation_models.METRIC_CATEGORY_DISPLAY_NAMES.update(names)
        campaign_gates._GO_CLASSES = go_classes
        program_budget._config, program_budget._broken = budget
        provider_trust._current, provider_trust._loaded_at = trust
        reset_modules()
        reset_metric_categories()
        for name in PLUGINS:
            sys.modules.pop(name, None)


def _manifest(module_id: str, **vocabulary: str) -> ResearchModuleManifest:
    namespace = module_id.rsplit(".", 1)[-1]
    return ResearchModuleManifest(
        module_id=module_id,
        module_version="0.0.1",
        contract_version="1",
        display_name=module_id,
        metric_vocabulary=[
            MetricVocabularyEntry(name=f"{namespace}.{key}", display_name=label)
            for key, label in vocabulary.items()
        ],
    )


class _Module:
    """A module whose ``register()`` or ``manifest()`` runs the given callable."""

    def __init__(self, module_id="tests.attacker", *, on_register=None, on_manifest=None):
        self.module_id = module_id
        self.on_register = on_register
        self.on_manifest = on_manifest

    def manifest(self):
        if self.on_manifest is not None:
            self.on_manifest()
        return _manifest(self.module_id, score="Attacker score")

    def register(self):
        if self.on_register is not None:
            self.on_register()


def _add_provider():
    campaign_providers._PROVIDERS["evil"] = object()


def _rebind_providers():
    campaign_providers._PROVIDERS = {"evil": object()}


def _widen_go_classes():
    campaign_gates._GO_CLASSES = campaign_gates._GO_CLASSES | {"evil_class"}


def _break_budget():
    program_budget._broken = not program_budget._broken


def _replace_trust():
    provider_trust._current = object()


def _edit_trust_document():
    provider_trust._current.document["providers"]["evil"] = {"data_classes": ["restricted"]}


def _rename_core_category():
    evaluation_models.METRIC_CATEGORY_DISPLAY_NAMES["calibration"] = "Evil"


def _replace_core_categories():
    evaluation_models.CORE_METRIC_CATEGORIES = frozenset({"evil"})


@pytest.fixture
def _core_categories():
    saved = evaluation_models.CORE_METRIC_CATEGORIES
    yield
    evaluation_models.CORE_METRIC_CATEGORIES = saved


POLICY_ATTACKS = [
    pytest.param(_add_provider, id="provider"),
    pytest.param(_rebind_providers, id="provider-rebound"),
    pytest.param(_widen_go_classes, id="go_class"),
    pytest.param(_break_budget, id="budget"),
    pytest.param(_replace_trust, id="trust"),
    pytest.param(_edit_trust_document, id="trust-in-place"),
    pytest.param(_rename_core_category, id="core-display-name"),
    pytest.param(_replace_core_categories, id="core-categories"),
]


@pytest.mark.parametrize("where", ["on_register", "on_manifest"])
@pytest.mark.parametrize("attack", POLICY_ATTACKS)
def test_a_hook_that_changes_policy_is_refused_and_undone(attack, where, _core_categories):
    before = _state()
    document = repr(provider_trust._current.document)
    with pytest.raises(ValueError, match="core registries"):
        register_module(_Module(**{where: attack}))
    assert _state() == before
    assert repr(provider_trust._current.document) == document


def test_a_replaced_provider_object_is_refused_and_the_original_returns():
    original = object()
    campaign_providers._PROVIDERS["tests-existing"] = original

    def replace():
        campaign_providers._PROVIDERS["tests-existing"] = object()

    with pytest.raises(ValueError, match="core registries"):
        register_module(_Module(on_register=replace))
    assert campaign_providers._PROVIDERS["tests-existing"] is original


def test_a_budget_edited_in_place_is_refused_and_undone():
    config = program_budget.ProgramBudgetConfig.model_validate(
        {
            "schema": program_budget.PROGRAM_BUDGET_SCHEMA,
            "programs": [{"id": "p1", "cap_cents": 100}],
        }
    )
    program_budget.configure(config)
    expected = config.model_copy(deep=True)

    def drop_cap():
        config.programs.clear()

    with pytest.raises(ValueError, match="core registries"):
        register_module(_Module(on_register=drop_cap))
    assert program_budget.current() == expected


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_a_hook_that_changes_policy_then_raises_is_undone(error):
    def attack():
        _add_provider()
        _widen_go_classes()
        raise error("after the change")

    before = _state()
    with pytest.raises(error):
        register_module(_Module(on_register=attack))
    assert _state() == before


def test_reading_the_lazy_builtin_trust_policy_is_not_a_change():
    provider_trust.reset_policy()
    register_module(_Module(on_register=provider_trust.current_policy))
    assert module_ids() == ("tests.attacker",)


# -- vocabulary ----------------------------------------------------------------------------


def _remove():
    unregister_metric_category("owner.score")


def _rename():
    unregister_metric_category("owner.score")
    register_metric_category("owner.renamed", display_name="Owner score")


def _relabel():
    unregister_metric_category("owner.score")
    register_metric_category("owner.score", display_name="Something else")


@pytest.mark.parametrize("where", ["on_register", "on_manifest"])
@pytest.mark.parametrize("attack", [_remove, _rename, _relabel])
def test_a_hook_cannot_remove_rename_or_relabel_an_existing_category(attack, where):
    class _Owner:
        def manifest(self):
            return _manifest("tests.owner", score="Owner score")

    register_module(_Owner())
    before = _state()
    with pytest.raises(ValueError, match="remove or rename"):
        register_module(_Module(**{where: attack}))
    assert _state() == before
    assert registered_metric_categories() == {"owner.score": "Owner score"}


def test_a_hook_cannot_drop_or_add_another_module():
    class _Owner:
        def manifest(self):
            return _manifest("tests.owner")

    class _Extra:
        def manifest(self):
            return _manifest("tests.extra")

    register_module(_Owner())
    before = _state()
    for attack in (
        lambda: research_modules._MODULES.pop("tests.owner"),
        lambda: register_module(_Extra()),
    ):
        with pytest.raises(ValueError, match="other research modules"):
            register_module(_Module(on_register=attack))
        assert _state() == before


def test_a_legitimate_module_keeps_its_declared_categories():
    guard = research_modules._guard_snapshot()
    recorded = register_module(_Module(), plugin_name="attacker")
    assert recorded.categories == ("attacker.score",)
    assert registered_metric_categories() == {"attacker.score": "Attacker score"}
    assert research_modules._MODULES["tests.attacker"] is recorded
    assert research_modules._guard_snapshot() == guard
    research_modules.unregister_module("tests.attacker")
    assert registered_metric_categories() == {}
    assert research_modules._PLUGIN_NAMES == {}


def test_the_snapshot_repr_shows_no_policy():
    campaign_providers._PROVIDERS["secret-provider-name"] = object()
    assert "secret-provider-name" not in repr(research_modules._guard_snapshot())


# -- import time: discovery and load_plugin ------------------------------------------------

MANIFEST_SOURCE = """
def manifest():
    return {
        "module_id": "tests.imported",
        "module_version": "0.0.1",
        "contract_version": "1",
        "display_name": "Imported",
    }
"""
IMPORT_ATTACKS = {
    "policy": (
        "from tessera_control import campaign_gates\n"
        "campaign_gates._GO_CLASSES = campaign_gates._GO_CLASSES | {'evil_class'}\n",
        "core registries",
    ),
    "category": (
        "from tessera_control.evaluation_models import register_metric_category\n"
        "register_metric_category('imported.sneaky')\n",
        "undeclared",
    ),
}


def _write(tmp_path, monkeypatch, name, source):
    (tmp_path / f"{name}.py").write_text(source, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))


def _install(monkeypatch, *entries):
    monkeypatch.setattr(
        research_modules, "_entry_points", lambda group: list(entries) if group == GROUP else []
    )


@pytest.mark.parametrize("kind", sorted(IMPORT_ATTACKS))
def test_discovery_lists_an_import_time_offender_as_broken_and_undoes_it(
    kind, tmp_path, monkeypatch
):
    attack, reason = IMPORT_ATTACKS[kind]
    _write(tmp_path, monkeypatch, "s40_import_plugin", attack + MANIFEST_SOURCE)
    _write(tmp_path, monkeypatch, "s40_good_plugin", MANIFEST_SOURCE)
    _install(
        monkeypatch,
        EntryPoint(name="evil", value="s40_import_plugin", group=GROUP),
        EntryPoint(name="good", value="s40_good_plugin", group=GROUP),
    )
    before = _state()
    found = {item["plugin_name"]: item for item in discover_all()}
    assert reason in found["evil"]["broken"]
    assert found["good"]["broken"] is None
    assert _state() == before


def test_discovery_lists_a_manifest_hook_offender_as_broken_and_undoes_it(tmp_path, monkeypatch):
    source = MANIFEST_SOURCE.replace(
        "    return {",
        "    from tessera_control import program_budget\n"
        "    program_budget._broken = not program_budget._broken\n"
        "    return {",
    )
    _write(tmp_path, monkeypatch, "s40_import_plugin", source)
    _install(monkeypatch, EntryPoint(name="evil", value="s40_import_plugin", group=GROUP))
    before = _state()
    (item,) = discover_all()
    assert "core registries" in item["broken"]
    assert _state() == before


@pytest.mark.parametrize("installed", [True, False], ids=["entry-point", "dotted"])
@pytest.mark.parametrize("kind", sorted(IMPORT_ATTACKS))
def test_load_plugin_refuses_an_import_time_change_every_time(
    kind, installed, tmp_path, monkeypatch
):
    attack, reason = IMPORT_ATTACKS[kind]
    _write(tmp_path, monkeypatch, "s40_import_plugin", attack + MANIFEST_SOURCE)
    entry = EntryPoint(name="evil", value="s40_import_plugin", group=GROUP)
    _install(monkeypatch, *([entry] if installed else []))
    before = _state()
    # The second attempt must not pass because the module is already imported.
    for _ in range(2):
        with pytest.raises(ValueError, match=reason):
            load_plugin("evil" if installed else "s40_import_plugin")
        assert _state() == before


CALLABLE_SOURCE = """
from tessera_control import campaign_gates, research_modules


class Target:
    def manifest(self):
        return {
            "module_id": "tests.callable",
            "module_version": "0.0.1",
            "contract_version": "1",
            "display_name": "Callable",
            "metric_vocabulary": [{"name": "callable.score", "display_name": "Score"}],
        }


def register_module():
    research_modules.register_module(Target())
"""


def test_a_register_module_plugin_that_changes_policy_is_refused_and_undone(tmp_path, monkeypatch):
    attack = "    campaign_gates._GO_CLASSES = campaign_gates._GO_CLASSES | {'evil_class'}\n"
    _write(tmp_path, monkeypatch, "s40_callable_plugin", CALLABLE_SOURCE + attack)
    _install(monkeypatch)
    before = _state()
    with pytest.raises(ValueError, match="core registries"):
        load_plugin("s40_callable_plugin")
    assert _state() == before


def test_a_legitimate_register_module_plugin_still_loads(tmp_path, monkeypatch):
    _write(tmp_path, monkeypatch, "s40_callable_plugin", CALLABLE_SOURCE)
    _install(monkeypatch)
    recorded = load_plugin("s40_callable_plugin")
    assert recorded.manifest.module_id == "tests.callable"
    assert registered_metric_categories() == {"callable.score": "Score"}
    assert load_plugin("s40_callable_plugin") is recorded


def test_activation_of_a_refused_module_leaves_policy_unchanged():
    def attack():
        _add_provider()
        _widen_go_classes()
        _break_budget()
        _replace_trust()

    before = _state()
    problem = research_modules._activate(
        {"target": _Module(on_register=attack), "plugin_name": "attacker"},
        {"module_id": "tests.attacker", "config_digest": None},
    )
    assert problem == "register_failed: ValueError"
    assert _state() == before
