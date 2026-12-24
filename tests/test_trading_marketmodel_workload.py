"""``workloads/trading-marketmodel``: refusals without PyTorch, and the model itself with it.

The tests of the model skip when PyTorch is absent. Every panel here is synthetic.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKLOAD = ROOT / "workloads" / "trading-marketmodel"
for _path in (
    *(
        ROOT / "packages" / name / "src"
        for name in (
            "tessera-trading-marketmodel",
            "tessera-trading-panel",
            "tessera-trading-parity",
            "tessera-trading-forecast",
            "tessera-trading-historicaldata",
            "tessera-trading-book",
            "tessera-trading",
        )
    ),
):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
if str(WORKLOAD) not in sys.path:
    sys.path.append(str(WORKLOAD))

from tessera_trading_book import PlannerConfig  # noqa: E402
from tessera_trading_forecast.records import read_forecast_file  # noqa: E402
from tessera_trading_marketmodel import (  # noqa: E402
    MarketModelRefused,
    MarketModelSpec,
    ParityEvidence,
    RunManifest,
    admit_panel,
    align_tokens,
    check_paths,
    model_code_digest,
    require_head_parity,
    token_batch,
    training_batch,
)
from tessera_trading_panel import (  # noqa: E402
    TOKEN_FIELDS,
    SynthSpec,
    build_batch,
    planted_final_returns,
    synthesize,
    token_definition_digest,
)
from tessera_trading_parity import (  # noqa: E402
    create_history,
    require_parity_pass,
    run_and_record,
    spec_digest,
)

SMALL = MarketModelSpec(d_model=16, n_heads=4, n_layers=2, ffn_dim=24, context_sessions=8)
SMALL_CONFIG = json.dumps(
    {"d_model": 16, "n_heads": 4, "n_layers": 2, "ffn_dim": 24, "context_sessions": 8}
)


def _entry():
    found = importlib.util.spec_from_file_location("marketmodel_entry", WORKLOAD / "entry.py")
    module = importlib.util.module_from_spec(found)
    found.loader.exec_module(module)
    return module


entry = _entry()


@pytest.fixture(scope="module")
def panel():
    return synthesize(SynthSpec(seed=24, sessions=80, names=14))


# -- without PyTorch -----------------------------------------------------------------------


def _imports(path: Path) -> set[str]:
    found = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found |= {alias.name.partition(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            found.add(node.module.partition(".")[0])
    return found


def test_only_the_workload_imports_torch():
    trading = [*(ROOT / "packages").glob("tessera-trading*/src/**/*.py")]
    assert trading
    assert [str(path) for path in trading if "torch" in _imports(path)] == []
    assert "torch" in _imports(WORKLOAD / "model.py")
    # The entrypoint imports it only inside a function, after the data gate.
    top = ast.parse((WORKLOAD / "entry.py").read_text(encoding="utf-8")).body
    names = {alias.name for node in top if isinstance(node, ast.Import) for alias in node.names}
    assert "torch" not in names


def test_the_shape_can_be_inspected_without_torch(capsys):
    assert entry.main(["spec"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["parameter_count"] == sum(out["parameter_breakdown"].values()) == 995_970


@pytest.mark.parametrize("action", ["smoke", "parity"])
def test_a_panel_that_is_not_synthetic_is_refused_and_leaves_nothing(
    action, panel, tmp_path, capsys, monkeypatch
):
    monkeypatch.setattr(entry, "_torch", lambda: pytest.fail("the gate comes first"))
    out = tmp_path / "out"
    for name, changed, code in (
        ("real", {"label": None, "truth": None}, "parity_required"),
        ("forged", {"sources": ({"connector_id": "x"},)}, "synthetic_marker_contradicted"),
    ):
        path = tmp_path / f"{name}.json"
        path.write_bytes(replace(panel, **changed).canonical_bytes())
        assert entry.main([action, "--panel", str(path), "--out", str(out)]) == 2
        assert code in capsys.readouterr().err
        assert not out.exists()


def test_bad_arguments_are_refused(tmp_path, capsys):
    def refusal(*arguments):
        assert entry.main(list(arguments)) == 2
        return capsys.readouterr().err

    out = str(tmp_path / "out")
    assert "rollout_refused" in refusal("spec", "--config", '{"rollout": 5}')
    assert "horizon_unsupported" in refusal("spec", "--config", '{"horizons": [1, 5, 10]}')
    assert "spec_invalid" in refusal("spec", "--config", "{")
    assert "output_exists" in refusal("smoke", "--out", str(tmp_path))
    assert "parameter_invalid" in refusal("smoke", "--steps", "0", "--out", out)
    assert "No such file" in refusal("smoke", "--panel", str(tmp_path / "x"), "--out", out)
    assert not Path(out).exists()


# -- with PyTorch --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def torch():
    found = pytest.importorskip("torch")
    before = found.get_num_threads(), found.are_deterministic_algorithms_enabled()
    entry._torch()
    yield found
    found.set_num_threads(before[0])
    found.use_deterministic_algorithms(before[1])


@pytest.fixture(scope="module")
def mm(torch):
    import model

    return model


@pytest.fixture(scope="module")
def training(panel):
    return training_batch(panel, final_returns=planted_final_returns(panel))


def _random_batch(torch, days=12, stocks=5, seed=0):
    source = torch.Generator().manual_seed(seed)
    values = torch.randn(days, stocks, len(TOKEN_FIELDS), generator=source, dtype=torch.float64)
    mask = torch.rand(days, stocks, generator=source) > 0.25
    return values * mask.unsqueeze(-1), mask


@pytest.mark.parametrize("spec", [MarketModelSpec(), SMALL])
def test_the_model_has_exactly_the_specified_parameters(mm, spec):
    model = mm.seeded_model(spec, 0)
    assert sum(p.numel() for p in model.parameters()) == spec.parameter_count()
    parts = {
        "input_projection": "input_projection",
        "date_attention.": "date_attention",
        "lag_bias": "date_lag_bias",
        "stock_attention.": "stock_attention",
        "expand": "feed_forward",
        "contract": "feed_forward",
        "date_norm": "layer_norms",
        "stock_norm": "layer_norms",
        "ffn_norm": "layer_norms",
        "final_norm": "final_norm",
        "heads.1.": "head_1",
        "heads.5.": "head_5",
    }
    counted = dict.fromkeys(spec.parameter_breakdown(), 0)
    for name, parameter in model.named_parameters():
        (part,) = {part for key, part in parts.items() if key in name}
        counted[part] += parameter.numel()
    assert counted == spec.parameter_breakdown()
    if spec == MarketModelSpec():
        assert 950_000 <= spec.parameter_count() <= 1_050_000


def test_one_direct_head_for_each_horizon(torch, mm):
    values, mask = _random_batch(torch)
    out = mm.seeded_model(SMALL, 0)(values, mask)
    assert set(out) == {1, 5}
    assert all(scores.shape == mask.shape for scores in out.values())
    assert not torch.equal(out[1], out[5])
    assert all(not scores[~mask].any() for scores in out.values())


def test_later_sessions_never_change_earlier_scores(torch, mm):
    model = mm.seeded_model(SMALL, 0)
    values, mask = _random_batch(torch)
    before = model(values, mask)
    for cut in (1, 6, 11):
        changed, present = values.clone(), mask.clone()
        changed[cut:] = 1e3 * torch.randn_like(changed[cut:])
        present[cut:] = ~present[cut:]
        after = model(changed, present)
        for horizon in (1, 5):
            assert torch.equal(after[horizon][:cut], before[horizon][:cut])
            assert not torch.equal(after[horizon][cut:], before[horizon][cut:])


def test_the_date_window_ends_after_its_context(torch, mm):
    spec = replace(SMALL, n_layers=1)
    model = mm.seeded_model(spec, 0)
    values, _ = _random_batch(torch, days=12)
    mask = torch.ones(12, 5, dtype=torch.bool)
    changed = values.clone()
    changed[0] += 1.0
    left, right = model(values, mask)[1], model(changed, mask)[1]
    last = spec.context_sessions  # the first session that can no longer see session 0
    assert torch.equal(left[last:], right[last:])
    assert not torch.equal(left[last - 1], right[last - 1])


def test_an_absent_stock_affects_no_other_and_stocks_do_affect_each_other(torch, mm):
    model = mm.seeded_model(SMALL, 0)
    values, mask = _random_batch(torch)
    before = model(values, mask)
    changed = torch.where(mask.unsqueeze(-1), values, 1e6)
    after = model(changed, mask)
    assert all(torch.equal(after[h], before[h]) for h in (1, 5))
    widened = torch.cat([values, torch.zeros(12, 3, 7, dtype=torch.float64)], 1)
    padded = model(widened, torch.cat([mask, torch.zeros(12, 3, dtype=torch.bool)], 1))
    assert torch.allclose(padded[1][:, :5], before[1], rtol=0, atol=1e-12)

    full = torch.ones_like(mask)
    moved = values.clone()
    moved[-1, 0] += 1.0
    difference = (model(moved, full)[1] - model(values, full)[1])[-1]
    assert difference[1:].abs().min() > 0


def test_seeds_decide_the_weights_and_leave_the_global_generator_alone(torch, mm):
    state = torch.random.get_rng_state()
    digests = [mm.weights_digest(mm.seeded_model(SMALL, seed)) for seed in (3, 3, 4)]
    assert digests[0] == digests[1] != digests[2]
    assert torch.equal(torch.random.get_rng_state(), state)
    values, mask = _random_batch(torch)
    first, second = (mm.seeded_model(SMALL, 3)(values, mask) for _ in range(2))
    assert all(torch.equal(first[h], second[h]) for h in (1, 5))


@pytest.mark.parametrize("dropout", [0.0, 0.2])
def test_a_training_step_is_repeatable_and_moves_every_parameter(torch, mm, training, dropout):
    batch, targets = training

    def trained(seed):
        model = mm.seeded_model(replace(SMALL, dropout=dropout), 0)
        before = {name: value.clone() for name, value in model.state_dict().items()}
        losses = mm.train_steps(model, batch, targets, steps=2, seed=seed)
        return model, before, losses

    (one, before, losses), (two, _, again) = trained(1), trained(1)
    assert losses == again and len(losses) == 2
    assert mm.weights_digest(one) == mm.weights_digest(two)
    assert all(not torch.equal(value, before[name]) for name, value in one.state_dict().items())
    assert (mm.weights_digest(trained(2)[0]) == mm.weights_digest(one)) is (dropout == 0.0)
    assert not one.training


def test_training_reduces_the_loss_on_its_own_batch(mm, training):
    model = mm.seeded_model(SMALL, 0)
    losses = mm.train_steps(model, *training, steps=30, seed=0, learning_rate=1e-3)
    assert losses[-1] < losses[0] / 2


def test_the_model_refuses_real_and_forged_batches(mm, panel, training):
    from parity_adapter import forecast_batch, forecast_day
    from tessera_trading_marketmodel import align_day

    model = mm.seeded_model(SMALL, 0)
    before = mm.weights_digest(model)
    batch, targets = training
    real = replace(panel, label=None, truth=None, sources=({"connector_id": "vendor.x"},))
    rows = build_batch(real, real.sessions)
    bare = align_tokens(rows, real.sessions, as_of=real.as_of, calendar=real.sessions)
    assert (bare.sessions, bare.entities) == (targets.sessions, targets.entities)
    dressed = replace(bare, data_label="synthetic", admission=batch.admission)
    for bad, reason in (
        (bare, "admission_required"),
        (replace(bare, admission=batch.admission), "data_label_mixed"),
        (dressed, "batch_invalid"),
        (replace(batch, admission=None), "admission_required"),
        (replace(batch, data_label=None), "data_label_mixed"),
    ):
        with pytest.raises(MarketModelRefused, match=reason):
            mm.train_steps(model, bad, targets, steps=1, seed=0)
        with pytest.raises(MarketModelRefused, match=reason):
            forecast_batch(model, bad)
    with pytest.raises(MarketModelRefused, match="batch_invalid"):
        mm.train_steps(model, batch, replace(targets, admission=None), steps=1, seed=0)
    with pytest.raises(MarketModelRefused, match="parity_required"):
        token_batch(real)
    last = real.sessions[-1]
    with pytest.raises(MarketModelRefused, match="data_label_mixed"):
        forecast_day(model, align_day(last, rows[last]), model.empty_history())
    assert mm.weights_digest(model) == before


def test_serving_refuses_a_day_out_of_order_and_forgets_old_ones(mm, panel):
    from parity_adapter import forecast_day
    from tessera_trading_marketmodel import day_batch

    model = mm.seeded_model(SMALL, 0)
    history = model.empty_history()
    for session in panel.sessions[:20]:
        _, history = forecast_day(model, day_batch(panel, session), history)
    assert history.present.shape[0] == SMALL.context_sessions - 1
    assert history.last_session == panel.sessions[19]
    with pytest.raises(MarketModelRefused, match="session_misaligned"):
        forecast_day(model, day_batch(panel, panel.sessions[19]), history)


def test_the_path_check_catches_a_model_that_reads_ahead(torch, mm, panel, monkeypatch):
    from parity_adapter import adapter_factory

    build = adapter_factory(mm.seeded_model(SMALL, 0), 1)
    found = check_paths(build(), panel)
    assert found.forecasts > 500 and found.within(1e-12)

    def reads_ahead(self, x, mask):
        reverse = original(self, x.flip(0), mask.flip(0)).flip(0)
        return (original(self, x, mask) + reverse) / 2

    original = mm.Layer.forward
    monkeypatch.setattr(mm.Layer, "forward", reads_ahead)
    assert not check_paths(build(), panel).within(1e-6)


def test_the_path_check_catches_a_lag_bias_read_one_lag_off(torch, mm, panel, monkeypatch):
    """Without training: this holds only because the bias does not start at zero."""
    from parity_adapter import adapter_factory

    build = adapter_factory(mm.seeded_model(SMALL, 0), 1)
    original = mm.Layer.step

    def one_off(self, *given):
        right = self.lag_bias.data
        self.lag_bias.data = right.roll(1, -1)
        try:
            return original(self, *given)
        finally:
            self.lag_bias.data = right

    monkeypatch.setattr(mm.Layer, "step", one_off)
    assert not check_paths(build(), panel).within(entry.PARITY_SPEC.max_abs_difference)


@pytest.mark.parametrize(
    ("spec", "horizon", "steps"),
    [(MarketModelSpec(), 1, 0), (MarketModelSpec(), 5, 0), (SMALL, 1, 1), (SMALL, 5, 1)],
    ids=["full-h1-frozen", "full-h5-frozen", "small-h1-trained", "small-h5-trained"],
)
def test_the_parity_check_passes_with_no_flip(
    torch, mm, panel, training, tmp_path, spec, horizon, steps
):
    from parity_adapter import adapter_factory

    model = mm.seeded_model(spec, 7)
    for layer in model.layers:  # else a lag read at the wrong index would not show
        assert layer.lag_bias.shape == (spec.n_heads, spec.context_sessions)
        assert layer.lag_bias.all()
        assert all(len(set(row)) == spec.context_sessions for row in layer.lag_bias.tolist())
    if steps:
        mm.train_steps(model, *training, steps=steps, seed=7)
    source, weights = entry.workload_source_digest(), mm.weights_digest(model)
    machine = entry.hardware(torch)
    code = model_code_digest(source, spec, horizon, weights)
    pinned = spec_digest(entry.PARITY_SPEC)
    history = tmp_path / "runs.jsonl"
    create_history(history)
    record = run_and_record(
        entry.PARITY_SPEC,
        history,
        model_factory=adapter_factory(model, horizon),
        panel=panel,
        code_digest=code,
        hardware=machine,
        planner=PlannerConfig(cost_bps_per_side=5.0),
    )
    assert (record.verdict, record.blocked_by) == ("pass", ())
    payload = record.payload
    assert payload["flips"]["count"] == 0 and payload["flips"]["compared"] > 0
    assert payload["comparison"]["rerun_bitwise_equal"] is True
    assert payload["comparison"]["rerun_flips"]["total"] == 0
    assert payload["comparison"]["max_abs_difference"] < 1e-12
    for result in payload["perturbations"]:
        assert result["status"] == "checked", result["name"]
        assert all(not item["flips"] for item in (*result["comparisons"], *result["parity"]))
    checked = require_parity_pass(
        record,
        code_digest=code,
        token_digest=token_definition_digest(),
        hardware=machine,
        history=history,
        expected_spec_digest=pinned,
    )
    assert checked.record_digest == record.record_digest
    evidence = ParityEvidence(record, history, source, weights, machine, pinned)
    require_head_parity(spec, horizon, evidence)
    # A pass for this head opens nothing for real data.
    real = replace(panel, label=None, truth=None)
    with pytest.raises(MarketModelRefused, match="parity_required"):
        admit_panel(real, purpose="training", spec=spec, parity={horizon: evidence})


def test_the_smoke_command_writes_a_repeatable_synthetic_run(torch, tmp_path, capsys):
    seen = []
    for name in ("one", "two"):
        out = tmp_path / name
        code = entry.main(["smoke", "--config", SMALL_CONFIG, "--steps", "2", "--out", str(out)])
        assert code == 0
        seen.append(json.loads(capsys.readouterr().out))
        assert json.loads((out / "summary.json").read_bytes()) == seen[-1]
    assert seen[0] == seen[1] and len(seen[0]["losses"]) == 2
    manifest = RunManifest.from_json(json.loads((out / "manifest.json").read_bytes()))
    assert manifest.spec == SMALL and manifest.steps == 2
    forecast = read_forecast_file(out / seen[0]["forecast"]["path"])
    assert forecast.synthetic and {row.horizon for row in forecast.rows} == {1, 5}


def test_the_parity_command_records_a_pass(torch, tmp_path, capsys):
    out = tmp_path / "out"
    asked = ["parity", "--config", SMALL_CONFIG, "--horizon", "5", "--out", str(out)]
    assert entry.main(asked) == 0
    summary = json.loads(capsys.readouterr().out)
    assert json.loads((out / "summary.json").read_bytes()) == summary
    assert summary["verdict"] == "pass" and set(summary["heads"]) == {"5"}
    head = summary["heads"]["5"]
    assert (head["verdict"], head["blocked_by"], head["flips"]) == ("pass", [], 0)
    assert head["decisions_compared"] > 0 and head["max_abs_difference"] < 1e-12
    names = {"manifest.json", "parity-spec.json", "parity-h5.json", "parity-h5.runs.jsonl"}
    assert {path.name for path in out.iterdir()} == {*names, "summary.json"}
    manifest = RunManifest.from_json(json.loads((out / "manifest.json").read_bytes()))
    assert (manifest.kind, manifest.spec, manifest.steps) == ("parity", SMALL, 0)
    # The files it left satisfy the hook, as they would for a later run.
    evidence = ParityEvidence(
        out / "parity-h5.json",
        out / "parity-h5.runs.jsonl",
        entry.workload_source_digest(),
        manifest.weights_digest,
        entry.hardware(torch),
        spec_digest(entry.PARITY_SPEC),
    )
    assert require_head_parity(SMALL, 5, evidence).record_digest == head["record_digest"]


def test_the_parity_command_refuses_with_torch_present(torch, panel, tmp_path, capsys):
    out, real = tmp_path / "out", tmp_path / "real.json"
    real.write_bytes(replace(panel, label=None, truth=None).canonical_bytes())
    for given, reason in (
        (["--panel", str(real)], "parity_required"),
        (["--train-steps", "-1"], "parameter_invalid"),
    ):
        assert entry.main(["parity", "--config", SMALL_CONFIG, *given, "--out", str(out)]) == 2
        captured = capsys.readouterr()
        assert reason in captured.err and not captured.out
        assert not out.exists()


def test_a_batch_without_stocks_has_no_scores(mm, panel):
    from parity_adapter import forecast_batch

    empty = token_batch(panel, panel.sessions[:2])
    assert empty.entities == ()
    found = forecast_batch(mm.seeded_model(SMALL, 0), empty)
    assert found == {h: {session: {} for session in panel.sessions[:2]} for h in (1, 5)}
