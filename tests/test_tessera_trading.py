"""Trading module: a separate distribution, its manifest, categories, and the experiment format.

These tests use the experiment schema and the shipped EXAMPLE experiment only. An instance's real
experiment is private to the instance and never appears here."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import shutil
import sys
import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError
from trading_package import SYNTHETIC_POLICY_REF, TRADING_SRC, install_trading, trading

from tessera_control import research_modules
from tessera_control.evaluation_models import MetricGate, reset_metric_categories
from tessera_control.research_modules import (
    InstanceConfigRefused,
    discover_all,
    effective_manifest,
    load_plugin,
    manifest_digest,
    reset_modules,
)

REPO = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clean():
    reset_modules()
    reset_metric_categories()
    yield
    reset_modules()
    reset_metric_categories()


def _gate(category: str) -> MetricGate:
    return MetricGate(
        id="g",
        category=category,
        variant_id="v",
        metric="synthetic_score",
        unit="fraction",
        split_digest="d" * 64,
        procedure="Synthetic fixture; no scientific measurement",
        comparison="ge",
        threshold=0.5,
        minimum_samples=2,
    )


def test_trading_plugin_registers_namespaced_categories_and_ships_the_card(monkeypatch):
    tessera_trading = install_trading(monkeypatch)
    recorded = load_plugin("trading")
    assert recorded.manifest.module_id == tessera_trading.MODULE_ID
    assert recorded.digest
    for name in tessera_trading.TRADING_METRIC_CATEGORIES:
        assert _gate(name).category == name
    experiment = tessera_trading.example_experiment()
    assert experiment["module_id"] == tessera_trading.MODULE_ID
    assert experiment["status"] == "EXAMPLE"
    assert experiment["metric_categories"] == list(tessera_trading.TRADING_METRIC_CATEGORIES)


def test_trading_categories_are_refused_until_the_module_is_loaded():
    with pytest.raises(ValidationError):
        _gate("trading.rank_ic")


# -- M-5: Trading is its own distribution; the default install does not list it ----------


def test_default_install_does_not_ship_or_list_trading():
    main = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    assert "tessera.research_modules" not in main["project"].get("entry-points", {})
    assert "tessera_trading" not in main.get("tool", {}).get("setuptools", {}).get(
        "package-data", {}
    )
    assert not (REPO / "src" / "tessera_trading").exists()
    reset_modules()
    names = [item.get("plugin_name") for item in discover_all()]
    assert "trading" not in names
    package = tomllib.loads(
        (REPO / "packages" / "tessera-trading" / "pyproject.toml").read_text(encoding="utf-8")
    )
    assert package["project"]["name"] == "tessera-trading"
    assert package["project"]["entry-points"]["tessera.research_modules"] == {
        "trading": "tessera_trading"
    }


# -- M-12 / privacy: the package ships the experiment format and an EXAMPLE,
# never a real experiment ----


PACKAGE = TRADING_SRC / "tessera_trading"


def test_the_shipped_schema_is_the_card_model_schema():
    shipped = json.loads((PACKAGE / "experiment.schema.json").read_text("utf-8"))
    assert shipped == trading().experiment_json_schema()
    required = set(shipped["required"])
    for key in ("status", "walk_forward", "embargo_sessions", "portfolio", "features", "kill_rule"):
        assert key in required, key


def test_only_the_example_experiment_ships_and_it_is_plainly_illustrative():
    shipped = sorted(p.name for p in PACKAGE.iterdir() if p.suffix == ".json")
    # distributions.json lists package names only, for the diagnostics.
    assert shipped == ["distributions.json", "example_experiment.json", "experiment.schema.json"]
    experiment = trading().example_experiment()
    assert experiment["status"] == "EXAMPLE"
    assert experiment["status_note"].startswith("EXAMPLE ONLY")
    assert all(re.fullmatch(r"example_feature_\d+", name) for name in experiment["features"])
    assert experiment["walk_forward"]["start"].endswith("-01-01")
    assert experiment["walk_forward"]["end"].endswith("-12-31")
    assert experiment["required_checks"] == list(trading().REQUIRED_CHECKS)
    assert "frozen" not in trading().load_experiment.__doc__.lower()


def test_without_a_locked_plan_there_is_no_experiment_and_no_example_fallback():
    """D-4 / H-4: Trading never falls back to the EXAMPLE; it needs a locked experiment_ref."""
    module = trading()
    with pytest.raises(ValueError, match="needs a locked plan"):
        module.load_experiment(None, resolve=None)
    with pytest.raises(ValidationError):
        module.load_experiment({}, resolve=lambda *a: {})
    with pytest.raises(ValidationError):
        module.TradingModuleConfig.model_validate({})
    with pytest.raises(ValueError, match="needs a locked plan"):
        module.split_policy()
    with pytest.raises(ValidationError):
        # A file path is not a module config any more.
        module.TradingModuleConfig.model_validate({"experiment_path": "/srv/x.json"})
    assert module.split_policy_kind() == "purged_walk_forward"


def _instance_experiment(tmp_path: Path, **changes) -> tuple[Path, dict]:
    experiment = trading().example_experiment() | {
        "status": "LOCKED",
        "status_note": "Synthetic test experiment.",
        "embargo_sessions": 7,
        **changes,
    }
    path = tmp_path / "experiment.json"
    path.write_text(json.dumps(experiment), encoding="utf-8")
    return path, experiment


def test_a_private_file_is_read_only_to_propose_it_as_a_governed_plan(tmp_path):
    module = trading()
    path, experiment = _instance_experiment(tmp_path)
    assert module.read_experiment_file(path) == module.validate_experiment(experiment)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert module.read_experiment_file(path, digest)["embargo_sessions"] == 7
    with pytest.raises(ValueError, match="does not match"):
        module.read_experiment_file(path, "0" * 64)
    with pytest.raises(ValueError, match="unreadable"):
        module.read_experiment_file("/nonexistent/experiment.json")


def test_a_private_file_must_match_the_schema_and_not_be_the_example(tmp_path):
    module = trading()
    path, _ = _instance_experiment(tmp_path, status="EXAMPLE")
    with pytest.raises(ValueError, match="must not be the EXAMPLE"):
        module.read_experiment_file(path)
    path, _ = _instance_experiment(tmp_path, embargo_sessions=-1)
    with pytest.raises(ValidationError):
        module.read_experiment_file(path)
    path, _ = _instance_experiment(tmp_path, unknown_field=1)
    with pytest.raises(ValidationError):
        module.read_experiment_file(path)


# -- H-9: the module digest covers package bytes, the config schema, and the experiment ------------


def _copied_trading(tmp_path: Path, name: str):
    target = tmp_path / name
    shutil.copytree(
        TRADING_SRC / "tessera_trading",
        target,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    spec = importlib.util.spec_from_file_location(
        name, target / "__init__.py", submodule_search_locations=[str(target)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module, target


def test_module_digest_binds_experiment_bytes_code_and_config_schema(tmp_path, monkeypatch):
    original, _ = effective_manifest(trading())
    assert "example_experiment.json" in original.content_pins
    assert "experiment.schema.json" in original.content_pins
    assert "__init__.py" in original.content_pins
    copy, root = _copied_trading(tmp_path, "trading_copy_a")
    try:
        same, _ = effective_manifest(copy)
        assert manifest_digest(same) == manifest_digest(original)
        experiment = root / "example_experiment.json"
        experiment.write_text(
            experiment.read_text(encoding="utf-8").replace("example_feature_3", "example_x")
        )
        changed, _ = effective_manifest(copy)
        assert manifest_digest(changed) != manifest_digest(original)
        # Declared pins must match the installed files.
        declared = original.model_copy(update={"content_pins": original.content_pins})
        monkeypatch.setattr(copy, "manifest", lambda: declared)
        with pytest.raises(ValueError, match="module_content_mismatch"):
            effective_manifest(copy)
    finally:
        sys.modules.pop("trading_copy_a", None)

    class Widened(trading().TradingModuleConfig):
        lookback_sessions: int = 100

    copy_b, _ = _copied_trading(tmp_path, "trading_copy_b")
    try:
        monkeypatch.setattr(copy_b, "config_model", lambda: Widened)
        widened, _ = effective_manifest(copy_b)
        assert widened.config_schema is not None
        assert manifest_digest(widened) != manifest_digest(original)
    finally:
        sys.modules.pop("trading_copy_b", None)
    assert research_modules.MAX_PINNED_FILES >= 2


def _example_plan() -> dict:
    return trading().example_experiment()


@pytest.mark.parametrize(
    "change",
    [
        {"walk_forward": {"test_years": [1990, 2031]}},  # outside start..end
        {"walk_forward": {"test_years": [2005, 2005]}},  # a year twice
        {"embargo_sessions": 0, "label_horizon_sessions": 20},  # embargo shorter than the label
        {"required_checks": []},  # none of the module's checks
        {"required_checks": ["kill_rule"]},  # only some of them
        {"sealed_holdout": {"start": "2005-01-01", "end": "2005-12-31"}},  # inside the folds
    ],
)
def test_an_incoherent_plan_is_refused_by_the_experiment_format(change):
    """Review F-m1 (repro test_m1): cross-field coherence is validated, not just types."""
    plan = _example_plan()
    for key, value in change.items():
        plan[key] = {**plan[key], **value} if isinstance(value, dict) else value
    with pytest.raises(ValueError):
        trading().validate_experiment(plan)
    trading().validate_experiment(_example_plan())  # the unchanged example stays valid


def test_a_plan_that_is_not_locked_is_not_loaded_whatever_the_core_lock_says():
    """Review F-m2 (repro test_m2): the extension's own status must be LOCKED."""
    module = trading()
    config = {"experiment_ref": "rexp_" + "a" * 32 + "@" + "b" * 64}
    for status in ("DRAFT", "EXAMPLE"):
        plan = _example_plan() | {"status": status}
        with pytest.raises(ValueError):
            module.load_experiment(config, resolve=lambda *_args, plan=plan: dict(plan))
    locked = _example_plan() | {
        "status": "LOCKED",
        "delisting_policy_ref": dict(SYNTHETIC_POLICY_REF),
    }
    assert module.load_experiment(config, resolve=lambda *_args: dict(locked))["status"] == "LOCKED"


_CONFIG = {"experiment_ref": "rexp_" + "a" * 32 + "@" + "b" * 64}


def test_an_example_plan_refuses_with_a_code():
    """R5: the hook's refusal carries a code core relays as ``config_refused:<code>``."""
    plan = _example_plan() | {"status": "EXAMPLE"}
    with pytest.raises(InstanceConfigRefused, match="must not be the EXAMPLE") as refused:
        trading().load_experiment(_CONFIG, resolve=lambda *_args: dict(plan))
    assert refused.value.code == "plan_status_example"


def test_a_draft_plan_refuses_with_a_code():
    plan = _example_plan() | {"status": "DRAFT"}
    with pytest.raises(InstanceConfigRefused, match="must have status LOCKED") as refused:
        trading().validate_instance_config(_CONFIG, resolve=lambda *_args: dict(plan))
    assert refused.value.code == "plan_status_not_locked"


def test_an_example_policy_pin_refuses_with_its_code():
    trading()
    from tessera_trading import delisting

    plan = _example_plan() | {
        "status": "LOCKED",
        "delisting_policy_ref": {
            "policy_digest": delisting.EXAMPLE_POLICY_DIGEST,
            "accept_assumed": False,
        },
    }
    with pytest.raises(InstanceConfigRefused, match="delisting_policy_is_example") as refused:
        trading().load_experiment(_CONFIG, resolve=lambda *_args: dict(plan))
    assert refused.value.code == "delisting_policy_is_example"
    assert refused.value.detail.startswith("a locked plan must pin")


def test_the_periods_writer_writes_the_bytes_a_gate_score_binds_to(tmp_path):
    """GB-m1: a stage writing its returns with ``write_periods_output`` produces a file whose
    sha256 is ``periods_digest`` of the rows the score API parses (integers become floats)."""
    import io

    from tessera_control.attempt_ledger_api import PeriodReturnBody
    from tessera_control.score_terms import periods_digest

    module = trading()
    rows = [
        {"period": "d01", "gross_return": 0.01, "turnover": 0},
        {"period": "d02", "gross_return": -1, "turnover": 1},
    ]
    parsed = [PeriodReturnBody.model_validate(row).model_dump() for row in rows]
    path = tmp_path / "returns.json"
    returned = module.write_periods_output(rows, path)
    written = hashlib.sha256(path.read_bytes()).hexdigest()
    assert written == returned == periods_digest(parsed)
    assert b'"turnover":0.0' in path.read_bytes()
    buffer = io.BytesIO()
    module.write_periods_output(rows, buffer)
    assert buffer.getvalue() == module.periods_bytes(rows) == path.read_bytes()


def test_the_series_and_declaration_writers_write_the_bytes_a_gate_score_binds_to(tmp_path):
    import io

    from tessera_control.score_terms import (
        DECLARATION_VERSION,
        declaration_digest,
        series_digest,
    )

    module = trading()
    rows = [{"period": "d01", "value": 0}, {"period": "d02", "value": 0.5}]
    path = tmp_path / "series.json"
    returned = module.write_series_output("example_statistic", rows, path)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == returned
    assert returned == series_digest("example_statistic", rows)
    buffer = io.BytesIO()
    module.write_series_output("example_statistic", rows, buffer)
    assert buffer.getvalue() == path.read_bytes()

    declaration = {
        "version": DECLARATION_VERSION,
        "kind": "row_exclusion",
        "name": "example_exclusion",
        "rule_id": "example-rule",
        "stage_key": "fold0",
        "candidate_rows": 1000,
        "excluded_rows": 0,
        "excluded_digest": "a" * 64,
    }
    path = tmp_path / "declaration.json"
    returned = module.write_declaration_output(declaration, path)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == returned
    assert returned == declaration_digest(declaration)
    with pytest.raises(ValueError):
        module.write_declaration_output(declaration | {"extra": 1}, tmp_path / "bad.json")
    assert not (tmp_path / "bad.json").exists()
