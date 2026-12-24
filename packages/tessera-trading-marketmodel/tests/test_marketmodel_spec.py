"""The specification, the manifest, the workload contract, and the absence of PyTorch."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import tomllib
from dataclasses import replace
from pathlib import Path

import pytest
import tessera_trading_marketmodel as marketmodel
from tessera_trading_marketmodel import (
    HORIZONS,
    MarketModelRefused,
    MarketModelSpec,
    RunManifest,
    check_heads,
    check_paths,
    manifest_digest,
    model_code_digest,
    source_digest,
    spec_digest,
    synthetic_forecast_file,
)
from tessera_trading_panel import SynthSpec, synthesize
from tessera_trading_parity.reference_model import failing_reference_model, reference_model

SOURCE = Path(marketmodel.__file__).resolve().parent
A, B = "a" * 64, "b" * 64


def _reason(call, *args, **kwargs) -> str:
    with pytest.raises(MarketModelRefused) as refused:
        call(*args, **kwargs)
    assert refused.value.code == refused.value.reason
    assert str(refused.value) == f"{refused.value.reason}: {refused.value.detail}"
    return refused.value.reason


# -- specification -------------------------------------------------------------------------


def test_the_default_has_about_a_million_parameters_and_the_parts_add_up():
    spec = MarketModelSpec()
    assert spec.parameter_count() == 995_970
    assert sum(spec.parameter_breakdown().values()) == spec.parameter_count()
    assert spec.horizons == HORIZONS == (1, 5)
    assert spec.dropout == 0.0


def test_the_count_of_a_tiny_model_done_by_hand():
    spec = MarketModelSpec(d_model=2, n_heads=1, n_layers=1, ffn_dim=3, context_sessions=4)
    assert spec.parameter_breakdown() == {
        "input_projection": 7 * 2 + 2,
        "date_attention": 4 * (2 * 2 + 2),
        "date_lag_bias": 1 * 4,
        "stock_attention": 4 * (2 * 2 + 2),
        "feed_forward": (2 * 3 + 3) + (3 * 2 + 2),
        "layer_norms": 3 * 4,
        "final_norm": 4,
        "head_1": 3,
        "head_5": 3,
    }


def test_canonical_json_round_trips_and_the_digest_is_pinned():
    spec = MarketModelSpec()
    assert MarketModelSpec.from_json(json.loads(spec.canonical_bytes())) == spec
    assert MarketModelSpec.from_json({}) == spec
    assert spec_digest(spec) == "25048b9a47770463cf8ba29147b1a95fe1917591aabff0431e31e998e943ecd8"
    assert spec_digest(MarketModelSpec(dropout=0)) == spec_digest(MarketModelSpec(dropout=-0.0))
    assert spec_digest(replace(spec, n_layers=3)) != spec_digest(spec)


@pytest.mark.parametrize(
    "horizons", [(1,), (5,), (5, 1), (1, 5, 10), (1, 2, 3, 4, 5), (True, 5), (1.0, 5), 5, "15"]
)
def test_only_the_one_and_five_session_heads_exist(horizons):
    assert _reason(MarketModelSpec, horizons=horizons) == "horizon_unsupported"


@pytest.mark.parametrize(
    "name", ["autoregressive", "rollout_steps", "auto_regressive", "recursive", "multi_step"]
)
def test_a_rollout_setting_is_refused_even_when_off(name):
    assert _reason(MarketModelSpec.from_json, {name: False}) == "rollout_refused"


@pytest.mark.parametrize(
    "change",
    [
        {"d_model": 130},
        {"n_layers": 0},
        {"n_heads": True},
        {"ffn_dim": 4.0},
        {"input_dim": 8},
        {"dropout": 1.0},
        {"dropout": float("nan")},
        {"dropout": "0"},
    ],
)
def test_malformed_parameters_are_refused(change):
    assert _reason(MarketModelSpec.from_json, change) == "parameter_invalid"


def test_unknown_fields_and_other_versions_are_refused():
    assert _reason(MarketModelSpec.from_json, {"width": 3}) == "spec_field_unknown"
    assert _reason(MarketModelSpec.from_json, {"version": "v0"}) == "spec_invalid"
    assert _reason(MarketModelSpec.from_json, []) == "spec_invalid"


# -- manifest ------------------------------------------------------------------------------


def _manifest(**changes) -> RunManifest:
    return RunManifest(
        **{
            "kind": "smoke_training",
            "spec": MarketModelSpec(),
            "seed": 0,
            "steps": 1,
            "panel_digest": A,
            "source_digest": A,
            "initial_weights_digest": A,
            "weights_digest": B,
            "hardware": {"device": "cpu"},
            **changes,
        }
    )


def test_a_manifest_round_trips_and_its_digest_covers_every_field():
    manifest = _manifest()
    payload = json.loads(manifest.canonical_bytes())
    assert RunManifest.from_json(payload) == manifest
    assert payload["parameter_count"] == 995_970 and payload["data_label"] == "synthetic"
    changed = [{"seed": 1}, {"steps": 2}, {"panel_digest": B}, {"hardware": {"device": "x"}}]
    digests = {manifest_digest(_manifest(**change)) for change in ({}, *changed)}
    assert len(digests) == 5
    for name, value in (("parameter_count", 1), ("spec_digest", A), ("extra", 1)):
        assert _reason(RunManifest.from_json, {**payload, name: value}) == "manifest_invalid"
    assert _reason(RunManifest.from_json, {}) == "manifest_invalid"


def test_a_manifest_that_cannot_be_true_is_refused():
    assert _reason(_manifest, data_label="real") == "manifest_invalid"
    assert _reason(_manifest, kind="live") == "manifest_invalid"
    assert _reason(_manifest, steps=0) == "manifest_invalid"
    assert _reason(_manifest, hardware={}) == "manifest_invalid"
    assert _reason(_manifest, panel_digest="A" * 64) == "digest_invalid"


# -- contract ------------------------------------------------------------------------------


def test_heads_must_be_the_two_direct_ones_over_the_same_stocks():
    heads = {5: {"b": 2, "a": 1.0}, 1: {"a": 0.5, "b": 0.25}}
    assert check_heads(heads) == {1: {"a": 0.5, "b": 0.25}, 5: {"a": 1.0, "b": 2.0}}
    assert _reason(check_heads, {1: {}}) == "horizon_unsupported"
    assert _reason(check_heads, {1: {}, 2: {}, 5: {}}) == "horizon_unsupported"
    assert _reason(check_heads, {1: {"a": 1.0}, 5: {}}) == "heads_misaligned"
    assert _reason(check_heads, {1: {"a": 1.0}, 5: {"a": float("nan")}}) == "value_invalid"


def test_a_forecast_file_is_synthetic_and_has_both_horizons():
    found = synthetic_forecast_file("2024-01-03T01:00:00Z", {1: {"s:a": 1.0}, 5: {"s:a": 2.0}})
    assert found.synthetic is True
    assert [(row.horizon, row.value) for row in found.rows] == [(1, 1.0), (5, 2.0)]


def test_a_code_digest_tells_models_apart():
    spec = MarketModelSpec()
    digests = {
        model_code_digest(A, spec, 1, A),
        model_code_digest(A, spec, 5, A),
        model_code_digest(A, spec, 1, B),
        model_code_digest(B, spec, 1, A),
        model_code_digest(A, replace(spec, n_layers=3), 1, A),
    }
    assert len(digests) == 5
    assert _reason(model_code_digest, A, spec, 2, A) == "horizon_unsupported"


def test_the_source_digest_covers_the_library_and_the_given_files(tmp_path):
    file = tmp_path / "model.py"
    file.write_text("x = 1\n")
    first = source_digest(file)
    file.write_text("x = 2\n")
    assert source_digest(file) != first != source_digest()
    assert _reason(source_digest, tmp_path / "absent.py") == "code_unreadable"


def test_the_path_check_passes_a_causal_model_and_fails_a_leaking_one():
    panel = synthesize(SynthSpec(seed=24, sessions=80, names=14))
    good = check_paths(reference_model(), panel, panel.sessions[:30])
    assert good.forecasts > 0 and good.within(0.0)
    assert not check_paths(failing_reference_model(), panel, panel.sessions[:30]).within(1e-9)
    real = replace(panel, label=None, truth=None)
    assert _reason(check_paths, reference_model(), real) == "parity_required"


# -- no PyTorch ----------------------------------------------------------------------------


def test_the_package_imports_only_the_standard_library_and_its_declared_peers():
    peers = {"tessera_trading_panel", "tessera_trading_parity", "tessera_trading_forecast"}
    allowed = set(sys.stdlib_module_names) | peers
    files = sorted(SOURCE.rglob("*.py"))
    assert files
    for path in files:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module]
            assert {name.partition(".")[0] for name in names} <= allowed, path.name
    project = tomllib.loads((SOURCE.parents[1] / "pyproject.toml").read_text())["project"]
    assert {name.replace("-", "_") for name in project["dependencies"]} == peers


def test_importing_the_package_loads_no_torch():
    path = [entry for entry in sys.path if entry]
    code = (
        f"import sys; sys.path[:0] = {path!r}; sys.modules['torch'] = None;"
        "import tessera_trading_marketmodel; print('loaded')"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    assert done.stdout.strip() == "loaded", done.stderr
