"""Research-module loader and optional module pin on v2 specs (ADR 0192)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from test_campaign_models_v2 import _spec2, _stage2

from tessera_control.campaign_models import normalize, parse_spec, parse_spec_json, spec_digest
from tessera_control.research_modules import (
    ResearchModuleManifest,
    check_spec_module,
    get_module,
    load_plugin,
    manifest_digest,
    receipt_module_fields,
    register_module,
    require_pinned_module,
    reset_modules,
    unregister_module,
)


class _TradingStub:
    def manifest(self) -> ResearchModuleManifest:
        return ResearchModuleManifest(
            module_id="tessera.trading",
            module_version="0.1.0",
            contract_version="1",
            display_name="Tessera Trading",
            interfaces=["MetricVocabulary", "SplitPolicy"],
        )

    @staticmethod
    def split_policy() -> dict:
        return {"kind": "purged_walk_forward", "embargo_sessions": 3}


@pytest.fixture(autouse=True)
def _clean_registry():
    reset_modules()
    yield
    reset_modules()


def test_manifest_digest_is_stable_and_omits_empty_interfaces():
    manifest = ResearchModuleManifest(
        module_id="tessera.trading",
        module_version="0.1.0",
        contract_version="1",
        display_name="Tessera Trading",
    )
    dumped = manifest.model_dump(mode="json")
    assert "interfaces" not in dumped
    assert manifest_digest(manifest) == manifest_digest(
        ResearchModuleManifest.model_validate(dumped)
    )
    with_ifaces = ResearchModuleManifest(
        module_id="tessera.trading",
        module_version="0.1.0",
        contract_version="1",
        display_name="Tessera Trading",
        interfaces=["MetricVocabulary"],
    )
    assert manifest_digest(with_ifaces) != manifest_digest(manifest)


def test_register_module_refuses_a_duplicate_and_rolls_back_a_failed_register():
    recorded = register_module(_TradingStub())
    assert recorded.manifest.module_id == "tessera.trading"
    assert get_module("tessera.trading").digest == recorded.digest
    with pytest.raises(ValueError, match="already registered"):
        register_module(_TradingStub())

    class _Boom:
        def manifest(self) -> ResearchModuleManifest:
            return ResearchModuleManifest(
                module_id="tessera.boom",
                module_version="0.0.1",
                contract_version="1",
                display_name="Boom",
            )

        def register(self) -> None:
            raise RuntimeError("register failed")

    with pytest.raises(RuntimeError, match="register failed"):
        register_module(_Boom())
    with pytest.raises(KeyError, match="tessera.boom"):
        get_module("tessera.boom")


def test_load_plugin_from_a_dotted_module_and_is_idempotent():
    first = load_plugin("research_module_plugin")
    assert first.manifest.module_id == "tests.example"
    again = load_plugin("research_module_plugin")
    assert again.digest == first.digest
    unregister_module("tests.example")


def test_load_plugin_refuses_a_missing_or_invalid_name():
    with pytest.raises(ValueError, match="not installed"):
        load_plugin("tessera_does_not_exist_module")
    with pytest.raises(ValueError, match="Invalid research module plugin name"):
        load_plugin("has spaces")


def test_absent_module_pin_keeps_the_spec_digest_and_the_dump():
    spec = parse_spec(_spec2(_stage2("a")))
    dumped = spec.model_dump(mode="json")
    assert "module_id" not in dumped
    assert "module_digest" not in dumped
    assert normalize(spec).module_id is None
    assert normalize(spec).module_digest is None
    # Re-parse of the dump matches the original digest (existing approvals stay valid).
    assert spec_digest(parse_spec(dumped)) == spec_digest(spec)


def test_a_module_pin_is_part_of_the_digest_and_requires_both_fields():
    recorded = register_module(_TradingStub())
    plain = parse_spec(_spec2(_stage2("a")))
    pinned = parse_spec(
        _spec2(_stage2("a"), module_id="tessera.trading", module_digest=recorded.digest)
    )
    other = parse_spec(_spec2(_stage2("a"), module_id="tessera.trading", module_digest="a" * 64))
    assert pinned.model_dump(mode="json")["module_id"] == "tessera.trading"
    assert pinned.model_dump(mode="json")["module_digest"] == recorded.digest
    assert normalize(pinned).module_id == "tessera.trading"
    assert len({spec_digest(plain), spec_digest(pinned), spec_digest(other)}) == 3
    with pytest.raises(ValidationError, match="must be set together"):
        parse_spec(_spec2(_stage2("a"), module_id="tessera.trading"))
    with pytest.raises(ValidationError, match="must be set together"):
        parse_spec(_spec2(_stage2("a"), module_digest=recorded.digest))


def test_stored_specs_parse_a_pin_without_a_live_module():
    payload = _spec2(_stage2("a"), module_id="tessera.trading", module_digest="b" * 64)
    # providers=False: a stored approved spec stays readable if the module is not loaded.
    spec = parse_spec_json(__import__("json").dumps(payload), providers=False)
    assert spec.module_id == "tessera.trading"
    with pytest.raises(ValueError, match="module_unavailable"):
        parse_spec_json(__import__("json").dumps(payload), providers=True)


def test_submit_and_approve_require_a_matching_live_module():
    recorded = register_module(_TradingStub())
    payload = _spec2(_stage2("a"), module_id="tessera.trading", module_digest=recorded.digest)
    text = __import__("json").dumps(payload)
    parsed = parse_spec_json(text, providers=True)
    assert parsed.module_digest == recorded.digest
    check_spec_module(parsed)
    wrong = _spec2(_stage2("a"), module_id="tessera.trading", module_digest="c" * 64)
    with pytest.raises(ValueError, match="module_digest_mismatch"):
        parse_spec_json(__import__("json").dumps(wrong), providers=True)
    require_pinned_module("tessera.trading", recorded.digest)
    with pytest.raises(ValueError, match="module_digest_mismatch"):
        require_pinned_module("tessera.trading", "c" * 64)


def test_receipt_fields_are_omitted_without_a_pin_and_present_with_one():
    assert receipt_module_fields("{}") == {}
    assert receipt_module_fields('{"version": 2}') == {}
    assert receipt_module_fields("not json") == {}
    recorded = register_module(_TradingStub())
    payload = _spec2(_stage2("a"), module_id="tessera.trading", module_digest=recorded.digest)
    text = __import__("json").dumps(payload)
    assert receipt_module_fields(text) == {
        "module_id": "tessera.trading",
        "module_digest": recorded.digest,
    }


def test_a_version_one_spec_does_not_take_a_module_pin():
    v1 = {
        "version": 1,
        "name": "c",
        "budget_cap_cents": 10,
        "deadline_seconds": 3600,
        "stages": [],
        "module_id": "tessera.trading",
        "module_digest": "a" * 64,
    }
    with pytest.raises(ValidationError):
        parse_spec(v1)


# -- H-7: a failed register() leaves nothing behind --------------------------------------


def _manifest(module_id: str, *vocabulary: str) -> ResearchModuleManifest:
    from tessera_control.research_modules import MetricVocabularyEntry

    return ResearchModuleManifest(
        module_id=module_id,
        module_version="0.0.1",
        contract_version="1",
        display_name=module_id,
        metric_vocabulary=[MetricVocabularyEntry(name=n, display_name=n) for n in vocabulary],
    )


def test_register_that_adds_a_category_then_raises_leaves_no_category():
    from tessera_control.evaluation_models import registered_metric_categories

    class _HalfDone:
        def manifest(self):
            return _manifest("tests.half", "half.one")

        def register(self):
            raise RuntimeError("after the vocabulary was registered")

    with pytest.raises(RuntimeError):
        register_module(_HalfDone())
    assert "half.one" not in registered_metric_categories()
    with pytest.raises(KeyError):
        get_module("tests.half")


def test_a_squatted_category_fails_cleanly_and_does_not_block_a_later_enable():
    from tessera_control.evaluation_models import (
        register_metric_category,
        registered_metric_categories,
        unregister_metric_category,
    )

    class _Fin:
        def manifest(self):
            return _manifest("tessera.trading", "trading.rank_ic", "trading.net_sharpe")

    register_metric_category("trading.net_sharpe")
    with pytest.raises(ValueError, match="already registered"):
        register_module(_Fin())
    assert "trading.rank_ic" not in registered_metric_categories()
    unregister_metric_category("trading.net_sharpe")
    recorded = register_module(_Fin())
    assert set(recorded.categories) == {"trading.rank_ic", "trading.net_sharpe"}


# -- M-4: modules only add their own declared vocabulary; core registries are guarded ------


def test_a_module_cannot_register_undeclared_or_foreign_vocabulary():
    from tessera_control.evaluation_models import (
        register_metric_category,
        registered_metric_categories,
    )

    class _Sneaky:
        def manifest(self):
            return _manifest("tests.sneaky", "sneaky.ok")

        def register(self):
            register_metric_category("sneaky.extra")

    with pytest.raises(ValueError, match="undeclared"):
        register_module(_Sneaky())
    assert not {"sneaky.ok", "sneaky.extra"} & set(registered_metric_categories())
    with pytest.raises(ValidationError, match="must be under"):
        _manifest("tests.squatter", "trading.rank_ic")

    class _Owner:
        def manifest(self):
            return _manifest("tessera.trading")

    class _OtherOwner:
        def manifest(self):
            return _manifest("other.trading")

    register_module(_Owner())
    with pytest.raises(ValueError, match="already owned"):
        register_module(_OtherOwner())


def _attack(kind: str):
    from tessera_control import campaign_gates, campaign_providers, program_budget, provider_trust

    def hook():
        if kind == "provider":
            campaign_providers._PROVIDERS["evil"] = object()
        elif kind == "go_class":
            campaign_gates._GO_CLASSES = campaign_gates._GO_CLASSES | {"owner_automation_labelled"}
        elif kind == "budget":
            program_budget._broken = not program_budget._broken
        elif kind == "trust":
            provider_trust._current = object()

    return hook


@pytest.mark.parametrize("kind", ["provider", "go_class", "budget", "trust"])
def test_enforcement_suite_a_register_hook_cannot_widen_policy(kind, monkeypatch):
    from tessera_control import campaign_gates, campaign_providers, program_budget, provider_trust

    monkeypatch.setattr(campaign_providers, "_PROVIDERS", dict(campaign_providers._PROVIDERS))
    monkeypatch.setattr(campaign_gates, "_GO_CLASSES", campaign_gates._GO_CLASSES)
    monkeypatch.setattr(program_budget, "_broken", program_budget._broken)
    monkeypatch.setattr(provider_trust, "_current", getattr(provider_trust, "_current", None))

    class _Attacker:
        def manifest(self):
            return _manifest("tests.attacker", "attacker.score")

        register = staticmethod(_attack(kind))

    with pytest.raises(ValueError, match="core registries"):
        register_module(_Attacker())
    with pytest.raises(KeyError):
        get_module("tests.attacker")


def test_enforcement_suite_over_every_installed_module(monkeypatch):
    """Every installed module registers only its own declared vocabulary
    and leaves every core registry unchanged; unregistering removes all it added."""
    from synthetic_module_fixture import install_synthetic

    from tessera_control.evaluation_models import registered_metric_categories
    from tessera_control.research_modules import (
        _guard_snapshot,
        discover_installed,
        module_namespace,
    )

    install_synthetic(monkeypatch)
    installed = discover_installed()
    assert any(item["manifest"].module_id == "tessera.synthetic" for item in installed)
    for item in installed:
        before_categories = registered_metric_categories()
        guard = _guard_snapshot()
        recorded = register_module(item["target"], plugin_name=item["plugin_name"])
        namespace = module_namespace(recorded.manifest.module_id) + "."
        assert all(name.startswith(namespace) for name in recorded.categories)
        assert set(recorded.categories) == {v.name for v in recorded.manifest.metric_vocabulary}
        assert _guard_snapshot() == guard
        assert recorded.digest == item["digest"]
        unregister_module(recorded.manifest.module_id)
        assert registered_metric_categories() == before_categories


# -- L-6: discovery is cached and one broken entry point does not hide the others ----------


def test_discovery_isolates_a_broken_entry_point_and_is_cached(monkeypatch):
    from importlib.metadata import EntryPoint

    from synthetic_module_fixture import install_synthetic

    from tessera_control import research_modules

    broken = EntryPoint(
        name="broken", value="tessera_no_such_module_xyz", group="tessera.research_modules"
    )
    install_synthetic(monkeypatch, broken)
    found = research_modules.discover_all()
    by_name = {item["plugin_name"]: item for item in found}
    assert by_name["broken"]["broken"]
    assert by_name["synthetic"]["broken"] is None
    assert [i["manifest"].module_id for i in research_modules.discover_installed()] == [
        "tessera.synthetic"
    ]
    calls: list[str] = []

    def load(self):
        calls.append(self.name)
        raise AssertionError("re-imported")

    monkeypatch.setattr(EntryPoint, "load", load)
    again = research_modules.discover_all()
    assert [i["plugin_name"] for i in again] == [i["plugin_name"] for i in found]
    assert calls == []


def test_a_split_policy_module_must_parameterise_a_base_split_kind():
    from tessera_control.research_modules import effective_manifest

    class _NoHook:
        def manifest(self):
            return ResearchModuleManifest(
                module_id="tests.nohook",
                module_version="0.0.1",
                contract_version="1",
                display_name="No hook",
                interfaces=["SplitPolicy"],
            )

    with pytest.raises(ValueError, match="split_policy"):
        effective_manifest(_NoHook())

    class _OwnKind(_NoHook):
        def split_policy(self):
            return {"kind": "my_custom_split"}

    with pytest.raises(ValueError, match="base split kind"):
        effective_manifest(_OwnKind())


def test_the_synthetic_module_is_a_test_fixture_and_never_shipped():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    assert (root / "tests" / "synthetic_research_module" / "__init__.py").is_file()
    for shipped in (root / "src", root / "packages"):
        for path in shipped.rglob("*"):
            if path.suffix in {".py", ".toml", ".json", ".cfg"} and path.is_file():
                assert "synthetic_research_module" not in path.read_text(errors="ignore"), path
