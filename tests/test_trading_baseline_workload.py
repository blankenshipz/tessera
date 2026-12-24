"""The stage-1 baselines and a CPU smoke of ``workloads/trading-baseline`` with the ridge.

Every table here is made up and every output is labelled synthetic. Nothing below runs LightGBM
or builds the image.
"""

from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import math
import random
import re
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "packages" / "tessera-trading-forecast" / "src"
WORKLOAD = ROOT / "workloads" / "trading-baseline"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tessera_trading_forecast.baselines import (  # noqa: E402
    FEATURE_COMPARATORS,
    FEATURE_HISTORY,
    PRICE_FEATURES,
    FeatureRow,
    cholesky_solve,
    fit_har,
    fit_ridge,
    long_run_average_variance,
    price_features,
    random_ranking,
    rank_normalize,
    residual_quantiles,
    training_rows,
)
from tessera_trading_forecast.records import read_forecast_file  # noqa: E402

from tessera_stats.rank_ic import daily_ic_series  # noqa: E402

DAYS = [date(2025, 1, 1) + timedelta(days=i) for i in range(60)]
NAMES = [f"syn_{i:02d}" for i in range(30)]


def _at(day: date) -> str:
    return f"{day}T21:00:00Z"


def _table(seed: int = 4) -> list[dict[str, object]]:
    """Random features, and a label that is mostly ``ret_5``. A label is known two days later."""
    rng = random.Random(seed)
    rows = []
    for day in DAYS:
        for name in NAMES:
            row: dict[str, object] = {feature: rng.gauss(0, 1) for feature in PRICE_FEATURES}
            row["vol_63"] = abs(float(row["vol_63"])) + 0.1
            row["label"] = 0.02 * float(row["ret_5"]) + rng.gauss(0, 0.01)
            row["label_known_at"] = _at(day + timedelta(days=2))
            rows.append({"as_of": _at(day), "instrument": name, **row})
    return rows


def _write(path: Path, rows: list[dict[str, object]]) -> Path:
    if path.suffix == ".jsonl":
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return path
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return path


def _args(table: Path, out: Path, *more: str) -> list[str]:
    fixed = ["--target", "residual_return", "--horizon", "1", "--stage-key", "fold0"]
    fixed += ["--rule-id", "example-rule", "--synthetic"]
    return ["--features", str(table), "--out", str(out), *fixed, *more]


@pytest.fixture(scope="module")
def entry():
    spec = importlib.util.spec_from_file_location("trading_baseline_entry", WORKLOAD / "entry.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_cpu_smoke_on_synthetic_data(tmp_path) -> None:
    """The stage as a process, in an interpreter that can see only the two source trees."""
    table = _write(tmp_path / "features.csv", _table())
    out = tmp_path / "out"
    as_ofs = [_at(day) for day in DAYS[-10:]]
    more = [token for as_of in as_ofs for token in ("--as-of", as_of)]
    more += ["--config", '{"penalty": 0.01}', "--config", '{"penalty": 100}']
    done = subprocess.run(
        [sys.executable, "-S", str(WORKLOAD / "entry.py"), *_args(table, out, *more)],
        env={"PYTHONPATH": f"{ROOT / 'src'}:{SRC}", "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    summary = json.loads((out / "run.json").read_text())
    producers = {"ridge", "random_ranking", *FEATURE_COMPARATORS}
    assert summary["synthetic"] is True and len(summary["forecasts"]) == 10 * len(producers)
    files = {}
    for item in summary["forecasts"]:
        content = (out / item["path"]).read_bytes()
        assert hashlib.sha256(content).hexdigest() == item["sha256"]
        forecast = read_forecast_file(out / item["path"])
        assert forecast.synthetic and forecast.heads() == (("residual_return", 1),)
        files[forecast.producer, forecast.as_of] = forecast
    assert {producer for producer, _ in files} == producers

    labels: dict[str, dict[str, float]] = {}
    for row in _table():
        labels.setdefault(str(row["as_of"]), {})[str(row["instrument"])] = float(row["label"])

    def ic(producer: str) -> float:
        scores = {t: files[producer, t].rank_scores("residual_return", 1) for t in as_ofs}
        return daily_ic_series(scores, labels).mean

    # The planted link is recovered; the comparators do not see it.
    assert ic("ridge") > 0.6
    assert all(abs(ic(name)) < 0.3 for name in producers - {"ridge"})
    last = files["ridge", as_ofs[-1]].quantiles("residual_return", 1)
    assert len(last) == len(NAMES) and all(len(values) == 23 for values in last.values())

    declared = (out / "trial_count.json").read_bytes()
    declaration = json.loads(declared)
    assert declaration == {
        "version": "tessera-stage-declaration-v1",
        "kind": "trial_count",
        "name": "configs",
        "rule_id": "example-rule",
        "stage_key": "fold0",
        "configurations_tried": 2,
        "configurations_digest": declaration["configurations_digest"],
    }
    assert re.fullmatch("[0-9a-f]{64}", declaration["configurations_digest"])
    assert declared == json.dumps(declaration, sort_keys=True, separators=(",", ":")).encode()


def test_runs_repeat_and_the_table_format_does_not_matter(tmp_path, entry) -> None:
    rows = _table()
    outs = []
    for name in ("a.csv", "b.jsonl"):
        out = tmp_path / name.replace(".", "_")
        assert entry.main(_args(_write(tmp_path / name, rows), out)) == 0
        outs.append({p.name: p.read_bytes() for p in out.glob("*.jsonl")})
        assert (out / "trial_count.json").exists()
    assert outs[0] == outs[1] and len(outs[0]) == 6


def test_labels_not_yet_known_do_not_reach_the_forecast(tmp_path, entry) -> None:
    rows = _table()
    as_of = _at(DAYS[40])
    changed = [
        {**row, "label": 99.0} if str(row["label_known_at"]) > as_of else row for row in rows
    ]
    found = []
    for name, table in (("a", rows), ("b", changed)):
        path = _write(tmp_path / f"{name}.csv", table)
        assert entry.main(_args(path, tmp_path / name, "--as-of", as_of)) == 0
        found.append(next((tmp_path / name).glob("ridge__*.jsonl")).read_bytes())
    assert found[0] == found[1]


def test_the_configuration_digest_ignores_order_and_the_stage(entry) -> None:
    common = {"name": "configs", "rule_id": "r"}
    one = entry.trial_count_declaration(
        stage_key="fold0", configurations=[{"penalty": 1.0}, {"penalty": 2.0}], **common
    )
    two = entry.trial_count_declaration(
        stage_key="fold1", configurations=[{"penalty": 2.0}, {"penalty": 1.0}], **common
    )
    assert one["configurations_digest"] == two["configurations_digest"]


@pytest.mark.parametrize(
    ("more", "message"),
    [
        (["--config", '{"depth": 3}'], "keys from"),
        (["--config", '{"penalty": 1}', "--config", '{"penalty": 1.0}'], "given twice"),
        (["--config", '{"penalty": -1}'], "penalty must be"),
        (["--as-of", "2030-01-01T00:00:00Z"], "no rows as of"),
        (["--as-of", _at(DAYS[0])], "fewer than two labels"),
        (["--model", "lightgbm", "--config", '{"num_leaves": 3.5}'], "whole number"),
        (["--as-of", _at(DAYS[2]), "--config", "{}", "--config", '{"penalty": 9}'], "too little"),
    ],
)
def test_refusals_write_nothing(tmp_path, capsys, entry, more, message) -> None:
    table = _write(tmp_path / "t.csv", _table())
    assert entry.main(_args(table, tmp_path / "out", *more)) == 2
    assert message in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_a_bad_table_is_refused_and_outputs_are_not_overwritten(tmp_path, capsys, entry) -> None:
    rows = _table()
    short = [{k: v for k, v in row.items() if k != "skew_63"} for row in rows]
    early = [{**row, "label_known_at": row["as_of"]} for row in rows]
    for bad, message in ((short, "skew_63"), (early, "at or before"), (rows + rows[:1], "twice")):
        assert entry.main(_args(_write(tmp_path / "bad.csv", bad), tmp_path / "no")) == 2
        assert message in capsys.readouterr().err
    table = _write(tmp_path / "t.csv", rows)
    assert entry.main(_args(table, tmp_path / "out")) == 0
    assert entry.main(_args(table, tmp_path / "out")) == 2


# -- baselines ------------------------------------------------------------------------------


def test_price_features() -> None:
    n = FEATURE_HISTORY
    flat = price_features([0.0] * n, [5.0] * n, [0.01] * n)
    assert tuple(flat) == PRICE_FEATURES and len(PRICE_FEATURES) == 20
    assert flat["ret_252"] == flat["skew_63"] == flat["drawdown_252"] == 0.0
    assert flat["rel_volume_1_21"] == flat["rel_volume_5_63"] == 1.0
    assert price_features([0.0] * n, [0.0] * n, [0.0] * n)["rel_volume_1_21"] == 1.0
    # A jump last month is in the 12-month return and not in 12-1 momentum.
    late = price_features([0.0] * (n - 1) + [0.5], [5.0] * n, [0.01] * n)
    assert late["ret_252"] == pytest.approx(0.5) and late["mom_12_1"] == 0.0
    fell = price_features([0.0] * (n - 30) + [-0.2] + [0.0] * 29, [5.0] * n, [0.01] * n)
    assert fell["drawdown_252"] == pytest.approx(-0.2) == fell["mom_12_1"]
    # Only the last 252 sessions are read.
    assert price_features([9.0] + [0.0] * n, [1.0] + [5.0] * n, [1.0] + [0.01] * n) == flat
    for returns, volumes in (([0.0] * (n - 1), [5.0] * (n - 1)), ([-1.5] * n, [5.0] * n)):
        with pytest.raises(ValueError):
            price_features(returns, volumes, [0.01] * len(returns))
    with pytest.raises(ValueError, match="finite"):
        price_features([math.nan] * n, [5.0] * n, [0.01] * n)


def test_cholesky_and_ridge() -> None:
    assert cholesky_solve([[4.0, 2.0], [2.0, 3.0]], [10.0, 9.0]) == pytest.approx([1.5, 2.0])
    with pytest.raises(ValueError, match="positive definite"):
        cholesky_solve([[1.0, 1.0], [1.0, 1.0]], [1.0, 1.0])
    rng = random.Random(8)
    x = [[rng.gauss(0, 1), rng.gauss(0, 1)] for _ in range(300)]
    y = [3.0 + 2.0 * a - b for a, b in x]
    model = fit_ridge(x, y, 1e-9)
    assert model.coefficients == pytest.approx((2.0, -1.0), abs=1e-6)
    assert model.intercept == pytest.approx(3.0, abs=1e-6)
    # One feature has a closed form: cov / (var + penalty).
    single = [[row[0]] for row in x]
    mean_x, mean_y = sum(r[0] for r in single) / 300, sum(y) / 300
    cov = sum((r[0] - mean_x) * (v - mean_y) for r, v in zip(single, y, strict=True)) / 300
    var = sum((r[0] - mean_x) ** 2 for r in single) / 300
    assert fit_ridge(single, y, 0.5).coefficients[0] == pytest.approx(cov / (var + 0.5))
    # Duplicate features are solvable and share the coefficient.
    twin = fit_ridge([[r[0], r[0]] for r in single], y, 0.1).coefficients
    assert twin[0] == pytest.approx(twin[1])
    for penalty in (0.0, -1.0, math.inf):
        with pytest.raises(ValueError, match="penalty"):
            fit_ridge(x, y, penalty)


def _row(name: str, as_of: str = "2025-01-01T21:00:00Z", **features: float) -> FeatureRow:
    return FeatureRow(as_of, name, features)


def test_rank_normalize_stays_within_one_date() -> None:
    rows = [_row("a", ret_1=5.0), _row("b", ret_1=-1.0), _row("c"), _row("d", ret_1=0.0)]
    assert rank_normalize(rows, ["ret_1", "ret_5"]) == [[0.5, 0], [-0.5, 0], [0, 0], [0, 0]]
    with pytest.raises(ValueError, match="one as-of"):
        rank_normalize([rows[0], _row("b", "2025-01-02T21:00:00Z")])


def test_training_rows_and_feature_row_dates() -> None:
    row = FeatureRow("2025-01-01T21:00:00Z", "a", {}, 0.1, "2025-01-03T21:00:00Z")
    assert training_rows([row, _row("b")], "2025-01-03T21:00:00Z") == [row]
    assert training_rows([row], "2025-01-03T20:59:59Z") == []
    with pytest.raises(ValueError, match="together"):
        FeatureRow("2025-01-01T21:00:00Z", "a", {}, 0.1)


def test_comparators() -> None:
    rows = [
        _row("a", mom_12_1=0.2, vol_63=0.04, ret_21=0.1),
        _row("b", mom_12_1=0.1, vol_63=0.01, ret_21=-0.1),
        _row("c", ret_21=0.0),
    ]

    def order(name: str) -> list[str]:
        scores = FEATURE_COMPARATORS[name](rows)
        return sorted(scores, key=scores.__getitem__, reverse=True)

    assert order("momentum_12_1") == ["a", "b"]
    assert order("volatility_timed_momentum") == ["b", "a"]
    assert order("reversal") == ["b", "c", "a"]
    assert order("low_volatility") == ["b", "a"]
    first = random_ranking(rows, 1)
    assert first == random_ranking(rows[::-1], 1) != random_ranking(rows, 2)
    tomorrow = [_row(r.instrument, "2025-01-02T21:00:00Z") for r in rows]
    assert first != random_ranking(tomorrow, 1)


def test_residual_quantiles_need_enough_residuals() -> None:
    spread = residual_quantiles([float(i) for i in range(101)])
    assert spread[0] == pytest.approx(1.0) and spread[11] == pytest.approx(50.0)
    with pytest.raises(ValueError, match="at least 100"):
        residual_quantiles([0.0] * 99)


def test_variance_references() -> None:
    assert long_run_average_variance([1.0, 2.0, 6.0]) == pytest.approx(3.0)
    rng = random.Random(6)
    values = [1.0]
    for _ in range(600):  # persistent and positive
        values.append(0.1 + 0.9 * values[-1] * math.exp(rng.gauss(0, 0.1)))
    model = fit_har(values, horizon=5)
    calm, stormy = model.forecast([0.5] * 22), model.forecast([3.0] * 22)
    assert 0.0 < calm < stormy
    assert model.forecast([0.0] * 22) >= min(values)
    with pytest.raises(ValueError, match="22 sessions"):
        model.forecast([1.0] * 21)
    with pytest.raises(ValueError, match="30 training"):
        fit_har(values[:40])
    with pytest.raises(ValueError, match="vary"):
        fit_har([1.0] * 100)


# -- the image recipe -----------------------------------------------------------------------


def test_the_recipe_is_pinned_and_lightgbm_stays_in_the_stage() -> None:
    recipe = (WORKLOAD / "Dockerfile").read_text()
    assert re.search(r"^ARG BASELINE_PYTHON_BASE$", recipe, re.M), "the base has no default"
    assert re.findall(r"^FROM .*$", recipe, re.M) == [
        "FROM --platform=linux/amd64 ${BASELINE_PYTHON_BASE}"
    ]
    assert "@sha256:[a-f0-9]{64}$" in recipe and "--require-hashes" in recipe
    lock = [
        line
        for line in (WORKLOAD / "requirements.lock").read_text().splitlines()
        if not line.startswith("#")
    ]
    pin = re.compile(r"[A-Za-z0-9_.-]+==[0-9.]+ --hash=sha256:[0-9a-f]{64}")
    assert all(pin.fullmatch(line) for line in lock)
    assert any(line.startswith("lightgbm==") for line in lock)
    for source in re.findall(r"^COPY (\S+) ", recipe, re.M):
        assert (ROOT / source).exists(), source
    assert not [p for p in SRC.rglob("*.py") if "import lightgbm" in p.read_text("utf-8")]
