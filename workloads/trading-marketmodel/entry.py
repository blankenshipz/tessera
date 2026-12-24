"""Entrypoint of the market model skeleton: inspect it, train it briefly, check its parity.

``spec`` prints the shape and the exact parameter count and needs no PyTorch. ``smoke`` takes a few
training steps on a synthetic panel. ``parity`` checks each head's training and serving paths and
logs a parity record. Any panel that is not synthetic is refused before PyTorch is even imported.

Exit codes: 0 for success, 2 for a refusal (its code is on stderr) and 3 for a parity check that
finished with the verdict ``blocked``.
"""

from __future__ import annotations

import argparse
import json
import platform
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
_PACKAGES = HERE.parents[1] / "packages"
if _PACKAGES.is_dir():  # a source checkout; otherwise the packages must be installed
    for _name in (
        "tessera-trading-marketmodel",
        "tessera-trading-panel",
        "tessera-trading-parity",
        "tessera-trading-forecast",
        "tessera-trading-historicaldata",
        "tessera-trading-book",
        "tessera-trading",
    ):
        if str(_PACKAGES / _name / "src") not in sys.path:
            sys.path.append(str(_PACKAGES / _name / "src"))
    if str(HERE.parents[1] / "src") not in sys.path:
        sys.path.append(str(HERE.parents[1] / "src"))
if str(HERE) not in sys.path:
    sys.path.append(str(HERE))  # model.py and parity_adapter.py

from tessera_trading_book import PlannerConfig  # noqa: E402
from tessera_trading_forecast.records import (  # noqa: E402
    forecast_filename,
    write_forecast_file,
)
from tessera_trading_marketmodel import (  # noqa: E402
    HORIZONS,
    MarketModelRefused,
    MarketModelSpec,
    ParityEvidence,
    RunManifest,
    admit_panel,
    manifest_digest,
    model_code_digest,
    require_head_parity,
    source_digest,
    spec_digest,
    synthetic_forecast_file,
    training_batch,
)
from tessera_trading_panel import (  # noqa: E402
    Panel,
    SynthSpec,
    planted_final_returns,
    synthesize,
)
from tessera_trading_parity import (  # noqa: E402
    ParitySpec,
    canonical_bytes,
    create_history,
    run_and_record,
    write_spec,
)
from tessera_trading_parity import spec_digest as parity_spec_digest  # noqa: E402
from tessera_trading_parity.record import PASS  # noqa: E402

EXIT_BLOCKED = 3
COST_BPS_PER_SIDE = 5.0  # the parity check's planner needs a quoted cost; the record states it
PARITY_SPEC = ParitySpec("marketmodel-synthetic", max_abs_difference=1e-9, max_flip_count=0)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="trading-marketmodel", description=__doc__.split("\n")[0], allow_abbrev=False
    )
    actions = parser.add_subparsers(dest="action", required=True)

    spec = actions.add_parser("spec", help="print the shape, parameter count and digest")
    spec.add_argument(
        "--check-model", action="store_true", help="also build the PyTorch model and count"
    )

    smoke = actions.add_parser("smoke", help="take training steps on a synthetic panel")
    smoke.add_argument("--steps", type=int, default=1)
    smoke.add_argument("--out", type=Path, required=True, help="a new output directory")

    parity = actions.add_parser("parity", help="record the training/serving parity check")
    parity.add_argument(
        "--train-steps", type=int, default=0, help="train first, then check the frozen result"
    )
    parity.add_argument(
        "--horizon",
        type=int,
        choices=HORIZONS,
        action="append",
        help="check only this head; repeatable (default: both)",
    )
    parity.add_argument("--out", type=Path, required=True, help="a new output directory")

    for command in (spec, smoke, parity):
        command.add_argument("--config", default="{}", help="JSON overrides of the model's shape")
    for command in (smoke, parity):
        command.add_argument("--seed", type=int, default=0, help="of the weights and the training")
        command.add_argument(
            "--panel", type=Path, help="a panel file; refused unless it is synthetic"
        )
        command.add_argument("--panel-seed", type=int, default=24)
        command.add_argument("--sessions", type=int, default=80)
        command.add_argument("--names", type=int, default=14)
    return parser


def _load_spec(text: str) -> MarketModelSpec:
    try:
        given = json.loads(text)
    except (ValueError, RecursionError):
        raise MarketModelRefused("spec_invalid", "--config is not JSON") from None
    return MarketModelSpec.from_json(given)


def _panel(arguments: argparse.Namespace, purpose: str) -> Panel:
    if arguments.panel is None:
        panel = synthesize(
            SynthSpec(seed=arguments.panel_seed, sessions=arguments.sessions, names=arguments.names)
        )
    else:
        panel = Panel.from_bytes(arguments.panel.read_bytes())
    admit_panel(panel, purpose=purpose)
    return panel


def _torch() -> Any:
    try:
        import torch
    except ImportError:
        raise MarketModelRefused(
            "torch_missing", "PyTorch is not installed for this interpreter"
        ) from None
    # One thread: sums are then always taken in the same order, and small batches run faster.
    torch.set_num_threads(1)
    torch.use_deterministic_algorithms(True)
    return torch


def hardware(torch: Any) -> dict[str, Any]:
    """What a run's figures hold for."""
    return {
        "device": "cpu",
        "dtype": "float64",
        "machine": platform.machine(),
        "system": platform.system(),
        "python": f"{platform.python_implementation()} {platform.python_version()}",
        "torch": str(torch.__version__),
        "torch_threads": torch.get_num_threads(),
    }


def workload_source_digest() -> str:
    return source_digest(HERE / "model.py", HERE / "parity_adapter.py")


def _write(path: Path, content: bytes) -> None:
    with path.open("xb") as handle:
        handle.write(content + b"\n")


def _trained(
    panel: Panel, spec: MarketModelSpec, seed: int, steps: int, kind: str, machine: dict[str, Any]
) -> tuple[Any, list[float], RunManifest, Any]:
    """The seeded model after ``steps`` steps, its losses, manifest and token batch."""
    from model import seeded_model, train_steps, weights_digest

    model = seeded_model(spec, seed)
    initial = weights_digest(model)
    losses, batch = [], None
    if steps:
        finals = () if panel.truth is None else planted_final_returns(panel)
        batch, targets = training_batch(panel, final_returns=finals)
        losses = train_steps(model, batch, targets, steps=steps, seed=seed)
    manifest = RunManifest(
        kind=kind,
        spec=spec,
        seed=seed,
        steps=steps,
        panel_digest=panel.digest,
        source_digest=workload_source_digest(),
        initial_weights_digest=initial,
        weights_digest=weights_digest(model) if steps else initial,
        hardware=machine,
    )
    return model, losses, manifest, batch


def _spec(arguments: argparse.Namespace) -> dict[str, Any]:
    spec = _load_spec(arguments.config)
    out = {
        "spec": spec.to_json(),
        "spec_digest": spec_digest(spec),
        "parameter_count": spec.parameter_count(),
        "parameter_breakdown": spec.parameter_breakdown(),
    }
    if arguments.check_model:
        _torch()
        from model import seeded_model

        model = seeded_model(spec, 0)
        out["model_parameter_count"] = sum(p.numel() for p in model.parameters())
    return out


def _smoke(arguments: argparse.Namespace) -> dict[str, Any]:
    spec = _load_spec(arguments.config)
    if arguments.steps < 1:
        raise MarketModelRefused("parameter_invalid", "--steps must be at least 1")
    panel = _panel(arguments, "training")
    machine = hardware(_torch())
    from parity_adapter import forecast_batch

    model, losses, manifest, batch = _trained(
        panel, spec, arguments.seed, arguments.steps, "smoke_training", machine
    )
    last = panel.stamps[-1]
    scores = forecast_batch(model, batch)
    forecast = synthetic_forecast_file(
        last.to_json()["decision_time"], {h: scores[h][last.session] for h in HORIZONS}
    )
    arguments.out.mkdir(parents=True)
    _write(arguments.out / "manifest.json", manifest.canonical_bytes())
    name = forecast_filename(forecast.producer, forecast.as_of)
    fingerprint = write_forecast_file(arguments.out / name, forecast)
    summary = {
        "data_label": manifest.data_label,
        "manifest_digest": manifest_digest(manifest),
        "parameter_count": spec.parameter_count(),
        "losses": losses,
        "forecast": {"path": name, "sha256": fingerprint},
    }
    _write(arguments.out / "summary.json", canonical_bytes(summary))
    return summary


def _parity(arguments: argparse.Namespace) -> dict[str, Any]:
    spec = _load_spec(arguments.config)
    if arguments.train_steps < 0:
        raise MarketModelRefused("parameter_invalid", "--train-steps must be at least 0")
    panel = _panel(arguments, "evaluation")
    machine = hardware(_torch())
    from parity_adapter import adapter_factory

    model, _, manifest, _ = _trained(
        panel, spec, arguments.seed, arguments.train_steps, "parity", machine
    )
    arguments.out.mkdir(parents=True)
    _write(arguments.out / "manifest.json", manifest.canonical_bytes())
    write_spec(PARITY_SPEC, arguments.out / "parity-spec.json")
    heads = {}
    for horizon in sorted(set(arguments.horizon or HORIZONS)):
        # One log per head: a blocked run of one must not be mistaken for the other's.
        history = arguments.out / f"parity-h{horizon}.runs.jsonl"
        create_history(history)
        record = run_and_record(
            PARITY_SPEC,
            history,
            model_factory=adapter_factory(model, horizon),
            panel=panel,
            code_digest=model_code_digest(
                manifest.source_digest, spec, horizon, manifest.weights_digest
            ),
            hardware=machine,
            planner=PlannerConfig(cost_bps_per_side=COST_BPS_PER_SIDE),
        )
        record.write(arguments.out / f"parity-h{horizon}.json")
        terms = record.plan_terms()
        heads[str(horizon)] = {
            "verdict": record.verdict,
            "blocked_by": list(record.blocked_by),
            "record_digest": record.record_digest,
            "max_abs_difference": terms["measured_max_abs_difference"],
            "flips": terms["measured_flip_count"],
            "decisions_compared": terms["decisions_compared"],
        }
        if record.verdict == PASS:  # present it to the hook, as a later run would
            require_head_parity(
                spec,
                horizon,
                ParityEvidence(
                    record,
                    history,
                    manifest.source_digest,
                    manifest.weights_digest,
                    machine,
                    parity_spec_digest(PARITY_SPEC),
                ),
            )
    passed = all(head["verdict"] == PASS for head in heads.values())
    summary = {
        "data_label": manifest.data_label,
        "manifest_digest": manifest_digest(manifest),
        "verdict": PASS if passed else "blocked",
        "heads": heads,
    }
    _write(arguments.out / "summary.json", canonical_bytes(summary))
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        out = getattr(arguments, "out", None)
        if out is not None and out.exists():
            raise MarketModelRefused("output_exists", f"{out} is not overwritten")
        action = {"spec": _spec, "smoke": _smoke, "parity": _parity}[arguments.action]
        summary = action(arguments)
    except (ValueError, OSError) as error:  # every coded refusal is a ValueError
        print(f"trading-marketmodel: {error}", file=sys.stderr)
        return 2
    print(json.dumps(summary, sort_keys=True))
    return EXIT_BLOCKED if summary.get("verdict") == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
