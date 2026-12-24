"""Stage entrypoint of the stage-1 baseline: feature table in, forecast files out.

For every as-of time it fits one model (``ridge`` or ``lightgbm``) on the labels known by then and
writes one ``tessera-trading-forecast-v1`` file per producer: the model and the comparators. It
also writes ``trial_count.json``, the plan's declaration of how many configurations were tried,
and ``run.json``, a summary with every fingerprint. See README.md for the table and the options.

The ridge path needs only the standard library, ``tessera_stats`` and ``tessera_trading_forecast``.
LightGBM and NumPy are imported here, inside the lightgbm path, and nowhere else.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

# In the image the two packages sit beside this file, and ``python3 -I`` ignores PYTHONPATH.
_LIB = Path(__file__).resolve().parent
if (_LIB / "tessera_trading_forecast").is_dir():
    sys.path.insert(0, str(_LIB))

from tessera_trading_forecast.baselines import (  # noqa: E402
    FEATURE_COMPARATORS,
    MIN_RESIDUALS,
    PRICE_FEATURES,
    FeatureRow,
    by_as_of,
    design_matrix,
    feature_row,
    fit_ridge,
    random_ranking,
    rank_normalize,
    residual_quantiles,
    shifted_quantiles,
    training_rows,
)
from tessera_trading_forecast.records import (  # noqa: E402
    ForecastFile,
    ForecastRecordError,
    forecast_filename,
    quantile_rows,
    rank_score_rows,
    write_forecast_file,
)

from tessera_stats.rank_ic import daily_ic_series  # noqa: E402

Matrix = Sequence[Sequence[float]]
Predict = Callable[[Matrix], Sequence[float]]

DECLARATION_VERSION = "tessera-stage-declaration-v1"
#: The last fifth of the training dates is held back to choose a configuration and its residuals.
VALIDATION_SHARE = 5

RIDGE_DEFAULTS: dict[str, Any] = {"penalty": 0.1}
LIGHTGBM_DEFAULTS: dict[str, Any] = {
    "num_boost_round": 200,
    "learning_rate": 0.05,
    "num_leaves": 31,
    "min_data_in_leaf": 100,
    "lambda_l2": 1.0,
    "feature_fraction": 1.0,
}
DEFAULTS = {"ridge": RIDGE_DEFAULTS, "lightgbm": LIGHTGBM_DEFAULTS}


class StageError(ValueError):
    """A run that cannot be done as asked."""


def _canonical(payload: Any) -> bytes:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False
    ).encode("ascii")


def read_features(path: Path) -> list[FeatureRow]:
    """Rows of a ``.csv`` or ``.jsonl`` feature table."""
    if path.suffix == ".csv":
        with path.open(newline="", encoding="utf-8") as handle:
            rows = [feature_row(record, PRICE_FEATURES) for record in csv.DictReader(handle)]
    elif path.suffix == ".jsonl":
        with path.open(encoding="utf-8") as handle:
            rows = [
                feature_row(json.loads(line), PRICE_FEATURES) for line in handle if line.strip()
            ]
    else:
        raise StageError("the feature table must be .csv or .jsonl")
    if not rows:
        raise StageError("the feature table is empty")
    return rows


def parse_configs(model: str, texts: Sequence[str]) -> list[dict[str, Any]]:
    """The configurations to try: each JSON object overrides the model's defaults."""
    defaults = DEFAULTS[model]
    configs: list[dict[str, Any]] = []
    for text in texts or ["{}"]:
        given = json.loads(text)
        if not isinstance(given, dict) or set(given) - set(defaults):
            raise StageError(f"a {model} config is an object with keys from {sorted(defaults)}")
        if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in given.values()):
            raise StageError("config values must be numbers")
        # In the default's type, so 1 and 1.0 are one configuration.
        config = {key: type(default)(given.get(key, default)) for key, default in defaults.items()}
        if any(config[key] != value for key, value in given.items()):
            raise StageError(f"{given} has a fraction where a whole number is needed")
        if config in configs:
            raise StageError(f"configuration {config} is given twice")
        configs.append(config)
    return configs


def fit(model: str, config: Mapping[str, Any], rows: Sequence[FeatureRow], seed: int) -> Predict:
    features, labels = design_matrix(rows)
    if model == "ridge":
        return fit_ridge(features, labels, config["penalty"]).predict
    return _fit_lightgbm(config, features, labels, seed)


def _fit_lightgbm(
    config: Mapping[str, Any], features: Matrix, labels: Sequence[float], seed: int
) -> Predict:
    import lightgbm
    import numpy

    params = {
        "objective": "regression",
        "verbosity": -1,
        "seed": seed,
        "deterministic": True,
        "force_row_wise": True,
        "num_threads": 1,
        **{key: value for key, value in config.items() if key != "num_boost_round"},
    }
    data = lightgbm.Dataset(numpy.asarray(features, dtype=float), numpy.asarray(labels))
    booster = lightgbm.train(params, data, num_boost_round=config["num_boost_round"])

    def predict(matrix: Matrix) -> list[float]:
        return [float(value) for value in booster.predict(numpy.asarray(matrix, dtype=float))]

    return predict


def predict_names(predict: Predict, rows: Sequence[FeatureRow]) -> dict[str, float]:
    """``{instrument: prediction}`` for the rows of one as-of time."""
    values = predict(rank_normalize(rows))
    return {row.instrument: float(v) for row, v in zip(rows, values, strict=True)}


def choose(
    model: str, configs: Sequence[Mapping[str, Any]], known: Sequence[FeatureRow], seed: int
) -> tuple[int, list[float]]:
    """The index of the best configuration and its out-of-sample residuals.

    Each configuration is fitted on the earlier dates and judged by mean daily rank IC on the held
    back ones, using only labels that were known when the held-back period began. Ties go to the
    configuration listed first. With too little history a single configuration needs no choice and
    gets no residuals; several are refused.
    """
    dates = list(by_as_of(known))
    held = dates[-max(1, len(dates) // VALIDATION_SHARE) :] if len(dates) > 1 else []
    early = training_rows(known, held[0]) if held else []
    if len(early) < 2:
        if len(configs) > 1:
            raise StageError("too little history to choose between configurations")
        return 0, []
    late = by_as_of([row for row in known if row.as_of >= held[0]])
    labels = {day: {row.instrument: row.label for row in rows} for day, rows in late.items()}
    best: tuple[float, int, list[float]] | None = None
    for index, config in enumerate(configs):
        predict = fit(model, config, early, seed)
        predicted = {day: predict_names(predict, rows) for day, rows in late.items()}
        series = daily_ic_series(predicted, labels)
        # No defined IC (constant predictions) is worse than any IC.
        score = series.mean if series.days else -2.0
        if best is None or score > best[0]:
            residuals = [
                labels[day][name] - value
                for day, names in predicted.items()
                for name, value in names.items()
            ]
            best = (score, index, residuals)
    assert best is not None
    return best[1], best[2]


def trial_count_declaration(
    *, name: str, rule_id: str, stage_key: str, configurations: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """The ``trial_count`` stage declaration. The count is declared by this code, not observed.

    ``configurations_digest`` is the sha256 of the canonical JSON list of configurations, sorted by
    their own canonical bytes, so fold stages that try the same list declare the same digest.
    """
    ordered = sorted(configurations, key=_canonical)
    return {
        "version": DECLARATION_VERSION,
        "kind": "trial_count",
        "name": name,
        "rule_id": rule_id,
        "stage_key": stage_key,
        "configurations_tried": len(ordered),
        "configurations_digest": hashlib.sha256(_canonical(ordered)).hexdigest(),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="trading-baseline", description=__doc__.split("\n")[0])
    parser.add_argument("--features", type=Path, required=True, help=".csv or .jsonl table")
    parser.add_argument("--out", type=Path, required=True, help="output directory")
    parser.add_argument("--model", choices=sorted(DEFAULTS), default="ridge")
    parser.add_argument(
        "--config", action="append", default=[], help="JSON overrides; repeat to try several"
    )
    parser.add_argument("--target", required=True)
    parser.add_argument("--horizon", type=int, required=True, help="sessions ahead, direct")
    parser.add_argument(
        "--as-of", action="append", default=[], help="forecast time; repeatable (default: last)"
    )
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--stage-key", required=True)
    parser.add_argument("--declaration-name", default="configs")
    parser.add_argument("--rule-id", required=True, help="the plan's trial_count rule_id")
    parser.add_argument("--synthetic", action="store_true", help="label every output synthetic")
    return parser


def run(arguments: argparse.Namespace) -> dict[str, Any]:
    if arguments.seed < 0 or arguments.seed >= 2**31:
        raise StageError("seed must be in [0, 2^31)")
    configs = parse_configs(arguments.model, arguments.config)
    rows = read_features(arguments.features)
    tables = by_as_of(rows)
    as_ofs = sorted(set(arguments.as_of)) or [max(tables)]
    absent = [as_of for as_of in as_ofs if as_of not in tables]
    if absent:
        raise StageError(f"the feature table has no rows as of {absent}")

    files: list[ForecastFile] = []
    chosen: dict[str, dict[str, Any]] = {}
    for as_of in as_ofs:
        known = training_rows(rows, as_of)
        if len(known) < 2:
            raise StageError(f"fewer than two labels were known by {as_of}")
        index, residuals = choose(arguments.model, configs, known, arguments.seed)
        today = tables[as_of]
        head = (as_of, arguments.target, arguments.horizon)
        predictions = predict_names(
            fit(arguments.model, configs[index], known, arguments.seed), today
        )
        outputs = {arguments.model: rank_score_rows(*head, predictions)}
        if len(residuals) >= MIN_RESIDUALS:
            spread = shifted_quantiles(predictions, residual_quantiles(residuals))
            outputs[arguments.model] += quantile_rows(*head, spread)
        outputs["random_ranking"] = rank_score_rows(*head, random_ranking(today, arguments.seed))
        for name, comparator in FEATURE_COMPARATORS.items():
            scores = comparator(today)
            if scores:
                outputs[name] = rank_score_rows(*head, scores)
        files.extend(
            ForecastFile(producer, as_of, tuple(found), synthetic=arguments.synthetic)
            for producer, found in outputs.items()
        )
        chosen[as_of] = {
            "config": configs[index],
            "training_rows": len(known),
            "held_out_residuals": len(residuals),
        }

    configurations = [
        {
            "model": arguments.model,
            "config": config,
            "features": list(PRICE_FEATURES),
            "target": arguments.target,
            "horizon": arguments.horizon,
            "seed": arguments.seed,
        }
        for config in configs
    ]
    declaration = trial_count_declaration(
        name=arguments.declaration_name,
        rule_id=arguments.rule_id,
        stage_key=arguments.stage_key,
        configurations=configurations,
    )
    # Nothing is written until everything above has succeeded.
    arguments.out.mkdir(parents=True, exist_ok=True)
    written = []
    for item in files:
        name = forecast_filename(item.producer, item.as_of)
        written.append({"path": name, "sha256": write_forecast_file(arguments.out / name, item)})
    with (arguments.out / "trial_count.json").open("xb") as handle:
        handle.write(_canonical(declaration))
    summary: dict[str, Any] = {
        "model": arguments.model,
        "target": arguments.target,
        "horizon": arguments.horizon,
        "seed": arguments.seed,
        "features_sha256": hashlib.sha256(arguments.features.read_bytes()).hexdigest(),
        "configurations": configurations,
        "chosen": chosen,
        "forecasts": written,
    }
    if arguments.synthetic:
        summary["synthetic"] = True
    with (arguments.out / "run.json").open("x", encoding="ascii") as handle:
        json.dump(summary, handle, indent=2, sort_keys=True)
        handle.write("\n")
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    arguments = _parser().parse_args(argv)
    try:
        summary = run(arguments)
    except (ForecastRecordError, StageError, ValueError, FileExistsError) as error:
        print(f"trading-baseline: {error}", file=sys.stderr)
        return 2
    print(json.dumps({"forecasts": len(summary["forecasts"]), "out": str(arguments.out)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
