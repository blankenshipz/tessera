"""Strategy runs on forecasts made elsewhere (tessera-trading-strategy)."""

from __future__ import annotations

import json
from dataclasses import replace
from hashlib import sha256

import pytest
from tessera_trading_forecast.baselines import residual_quantiles, shifted_quantiles
from tessera_trading_forecast.records import (
    ForecastFile,
    forecast_filename,
    parse_forecast_bytes,
    quantile_rows,
    rank_score_rows,
)
from tessera_trading_strategy import StrategySpec, cli, load_strategy_spec, runner
from tessera_trading_strategy.errors import StrategyError
from tessera_trading_strategy.forecast_source import bundle_files
from trading_strategy_short_run import SESSIONS, ShortRuns, files, refused

TARGET, HORIZON = "open_to_open_1d", 1
FILES = {"forecast_source": {"layout": "files"}}
BUNDLE = {"forecast_source": {"layout": "bundle"}}
LIGHTGBM = {"model_kind": "lightgbm"} | FILES
LATE = "synthetic:N007"  # in the universe, but listed too late to have features
RESIDUALS = [step / 1000 - 0.05 for step in range(101)]


@pytest.fixture(scope="module")
def short(tmp_path_factory):
    with pytest.MonkeyPatch.context() as patch:
        yield ShortRuns(tmp_path_factory.mktemp("short"), patch)


@pytest.fixture(scope="module")
def ridge(short) -> dict[str, bytes]:
    return runner.split_forecasts(short.files["forecasts.jsonl"])


def _named(items) -> dict[str, bytes]:
    return {forecast_filename(item.producer, item.as_of): item.to_bytes() for item in items}


@pytest.fixture(scope="module")
def lightgbm(ridge) -> list[ForecastFile]:
    """Files as the baseline workload writes them for LightGBM, one a session: rank scores and
    all 23 quantiles. The scores are the ridge's reversed, so the book must differ."""
    found = []
    for content in ridge.values():
        as_of = parse_forecast_bytes(content).as_of
        scores = parse_forecast_bytes(content).rank_scores(TARGET, HORIZON)
        predictions = {name: -value for name, value in scores.items()}
        rows = rank_score_rows(as_of, TARGET, HORIZON, predictions)
        spread = shifted_quantiles(predictions, residual_quantiles(RESIDUALS))
        rows += quantile_rows(as_of, TARGET, HORIZON, spread)
        found.append(ForecastFile("lightgbm", as_of, tuple(rows), synthetic=True))
    return found


def _rescored(item: ForecastFile, change) -> ForecastFile:
    scores = dict(item.rank_scores(TARGET, HORIZON))
    change(scores)
    return replace(item, rows=tuple(rank_score_rows(item.as_of, TARGET, HORIZON, scores)))


def test_lightgbm_files_run_to_a_periods_file(short, lightgbm, tmp_path, capsys):
    supplied = _named(lightgbm)
    inputs = short.inputs_with(tmp_path / "in", supplied)
    out = tmp_path / "out"
    done = runner.run_strategy(short.spec | LIGHTGBM, inputs, out)

    periods = short.periods(out)
    assert len(periods) == SESSIONS == len(lightgbm)
    assert periods != short.periods(short.outputs)
    assert [p["period"] for p in periods] == [p["period"] for p in short.periods(short.outputs)]
    # The files leave as they came, and the record says which they were.
    bundle = (out / "forecasts.jsonl").read_bytes()
    assert bundle == bundle_files(supplied)
    assert runner.split_forecasts(bundle) == supplied
    settings = json.loads((out / "run_settings.json").read_bytes())
    source = {
        "layout": "files",
        "producer": "lightgbm",
        "files": SESSIONS,
        "bundle_sha256": sha256(bundle).hexdigest(),
    }
    assert settings["forecast_source"] == source
    assert settings["model"] == {"kind": "lightgbm"}  # no penalty: the run fitted nothing
    assert set(files(out)) == set(short.files)
    assert (
        runner.verify_outputs(out, runner.load_run_settings(short.spec | LIGHTGBM).spec)
        == done.digests
    )

    (inputs / runner.SPEC_FILE).write_text(json.dumps(short.spec | LIGHTGBM))
    assert cli.main(["strategy", "check", "--inputs", str(inputs), "--outputs", str(out)]) == 0
    assert json.loads(capsys.readouterr().out)["forecast_source"] == source


@pytest.mark.parametrize("layout", ["files", "bundle"])
def test_a_ridge_runs_own_forecasts_reproduce_it(short, ridge, tmp_path, layout):
    bundle = short.files["forecasts.jsonl"]
    supplied = ridge if layout == "files" else {"forecasts.jsonl": bundle}
    pins = {
        "layout": layout,
        "bundle_sha256": sha256(bundle).hexdigest(),
        "files_sha256": {name: sha256(content).hexdigest() for name, content in ridge.items()},
    }
    inputs = short.inputs_with(tmp_path / "in", supplied)
    runner.run_strategy(short.spec | {"forecast_source": pins}, inputs, tmp_path / "out")
    written = files(tmp_path / "out")
    same = {name for name in short.files if written[name] == short.files[name]}
    # These three name the spec, which now has a forecast_source.
    assert set(short.files) - same == {"run.json", "run_settings.json", "trial_count.json"}


def test_a_forecasts_directory_is_ignored_unless_the_spec_asks_for_it(short, tmp_path):
    inputs = short.inputs_with(tmp_path / "in", {"stray.jsonl": b"not a forecast"})
    runner.run_strategy(short.spec, inputs, tmp_path / "out")
    assert files(tmp_path / "out") == short.files
    detail = refused(
        "invalid_strategy_spec", short.spec | {"model_kind": "lightgbm"}, inputs, tmp_path / "no"
    )
    assert "forecast_source" in detail


def _drop(items):
    del items[7]


def _future(items):
    """The last session's forecast, made a day after its decision time."""
    late = "2011-03-06T01:00:00Z"
    assert late > items[-1].as_of
    rows = tuple(replace(row, as_of=late) for row in items[-1].rows)
    items[-1] = replace(items[-1], as_of=late, rows=rows)


def _off_by_a_second(items):
    """Close to a decision time is not a decision time."""
    moved = items[3].as_of.replace(":00Z", ":01Z")
    rows = tuple(replace(row, as_of=moved) for row in items[3].rows)
    items[3] = replace(items[3], as_of=moved, rows=rows)


def _lose_a_name(items):
    items[5] = _rescored(items[5], lambda scores: scores.pop(min(scores)))


def _other_horizon(items):
    rows = tuple(replace(row, horizon=5) for row in items[5].rows)
    items[5] = replace(items[5], rows=rows)


def _quantiles_only(items):
    rows = tuple(row for row in items[5].rows if row.output_type == "quantile")
    items[5] = replace(items[5], rows=rows)


def _other_producer(items):
    items[5] = replace(items[5], producer="ridge")


def _not_synthetic(items):
    items[5] = replace(items[5], synthetic=False)


@pytest.mark.parametrize(
    ("code", "change"),
    [
        ("forecast_session_missing", _drop),
        ("forecast_as_of_mismatch", _future),
        ("forecast_as_of_mismatch", _off_by_a_second),
        ("forecast_names_missing", _lose_a_name),
        ("forecast_without_scores", _other_horizon),
        ("forecast_without_scores", _quantiles_only),
        ("forecast_producer_mismatch", _other_producer),
        ("forecast_synthetic_mismatch", _not_synthetic),
    ],
)
def test_forecasts_that_do_not_fit_the_run_are_refused(short, lightgbm, tmp_path, code, change):
    items = list(lightgbm)
    change(items)
    inputs = short.inputs_with(tmp_path / "in", _named(items))
    refused(code, short.spec | LIGHTGBM, inputs, tmp_path / "out")


def test_only_names_in_the_universe_at_that_time_may_be_scored(short, lightgbm, tmp_path):
    """A member without features may be scored; any other name the panel prices may not."""
    first = lightgbm[0]
    scored = first.rank_scores(TARGET, HORIZON).keys()
    outside = min(
        {row.entity for row in short.panel.rows if row.field == "close"} - scored - {LATE}
    )
    may = [_rescored(item, lambda scores: scores.update({LATE: 0.0})) for item in lightgbm]
    inputs = short.inputs_with(tmp_path / "may", _named(may))
    runner.run_strategy(short.spec | LIGHTGBM, inputs, tmp_path / "out")

    may[0] = _rescored(first, lambda scores: scores.update({outside: 9.0}))
    inputs = short.inputs_with(tmp_path / "may_not", _named(may))
    detail = refused(
        "forecast_names_unexpected", short.spec | LIGHTGBM, inputs, tmp_path / "refused"
    )
    assert outside in detail


def test_file_bytes_and_names_are_checked(short, lightgbm, tmp_path):
    good = _named(lightgbm)
    first, second = sorted(good)[:2]
    rest = {name: content for name, content in good.items() if name != first}
    cases = {
        "spaced": ("forecast_file_invalid", rest | {first: good[first] + b"\n"}),
        "cut": ("forecast_file_invalid", rest | {first: good[first][:-40]}),
        "empty": ("forecast_file_invalid", rest | {first: b""}),
        "misnamed": ("forecast_file_invalid", rest | {"mine.jsonl": good[first]}),
        "swapped": (
            "forecast_as_of_mismatch",
            good | {first: good[second], second: good[first]},
        ),
        "stray": ("forecast_source_invalid", good | {"run.json": b"{}"}),
        "both": ("forecast_source_invalid", good | {"forecasts.jsonl": bundle_files(good)}),
        "none": ("forecast_source_invalid", {}),
    }
    for name, (code, supplied) in cases.items():
        inputs = short.inputs_with(tmp_path / name, supplied)
        refused(code, short.spec | LIGHTGBM, inputs, tmp_path / "out")
    refused("forecast_source_invalid", short.spec | LIGHTGBM, short.inputs, tmp_path / "out")


def test_pinned_digests_must_match(short, lightgbm, tmp_path):
    good = _named(lightgbm)
    pins = {name: sha256(content).hexdigest() for name, content in good.items()}
    first = min(pins)
    inputs = short.inputs_with(tmp_path / "in", good)
    unpinned = {name: digest for name, digest in pins.items() if name != first}
    for bad in (
        {"files_sha256": pins | {first: "0" * 64}},
        {"files_sha256": unpinned},
        {"files_sha256": pins | {"lightgbm__20300101T000000Z.jsonl": "0" * 64}},
        {"bundle_sha256": "0" * 64},
    ):
        spec = short.spec | LIGHTGBM | {"forecast_source": {"layout": "files"} | bad}
        refused("forecast_digest_mismatch", spec, inputs, tmp_path / "out")
    # A changed score in a valid file is what a pin is for.
    lightgbm = [_rescored(lightgbm[0], lambda s: s.update({min(s): 1.0})), *lightgbm[1:]]
    changed = short.inputs_with(tmp_path / "changed", _named(lightgbm))
    pinned = {"forecast_source": {"layout": "files", "files_sha256": pins}}
    detail = refused(
        "forecast_digest_mismatch", short.spec | LIGHTGBM | pinned, changed, tmp_path / "out"
    )
    assert first in detail


def test_a_bundle_must_be_whole(short, tmp_path):
    good = short.files["forecasts.jsonl"]
    lines = good.splitlines(keepends=True)
    cases = {
        "edited": ("forecast_digest_mismatch", good.replace(b"rank_score", b"rank_scorf", 1)),
        "short": ("forecast_session_missing", b"".join(lines[:-1])),
        "twice": ("forecast_source_invalid", b"".join([lines[0], *lines])),
        "reordered": ("forecast_source_invalid", b"".join(reversed(lines))),
        "not_json": ("forecast_source_invalid", good + b"{\n"),
        "other_keys": ("forecast_source_invalid", b'{"name":"a"}\n'),
        "not_text": ("forecast_source_invalid", b'{"content":1,"name":"a","sha256":"b"}\n'),
        "surrogate": (
            "forecast_source_invalid",
            b'{"content":"\\ud800","name":"a","sha256":"b"}\n',
        ),
    }
    for name, (code, bundle) in cases.items():
        inputs = short.inputs_with(tmp_path / name, {"forecasts.jsonl": bundle})
        refused(code, short.spec | BUNDLE, inputs, tmp_path / "out")


@pytest.mark.parametrize(
    "source",
    [
        "files",
        [],
        {},
        {"layout": "directory"},
        {"layout": ["files"]},
        {"layout": "files", "path": "elsewhere"},
        {"layout": "files", "bundle_sha256": "A" * 64},
        {"layout": "files", "bundle_sha256": 1},
        {"layout": "files", "files_sha256": {}},
        {"layout": "files", "files_sha256": {"a": "b"}},
        {"layout": "files", "files_sha256": {"a": None}},
        {"layout": "files", "files_sha256": "ab"},
    ],
)
def test_a_bad_declaration_is_refused(short, source):
    with pytest.raises(StrategyError) as caught:
        runner.load_run_settings(short.spec | {"forecast_source": source})
    assert caught.value.code == "invalid_strategy_spec"
    assert "forecast_source" in caught.value.detail


def test_the_declaration_is_part_of_the_spec_digest(short):
    settings = {key: value for key, value in short.spec.items() if key != "capital_usd"}
    plain = load_strategy_spec(settings)
    unset = load_strategy_spec(settings | {"forecast_source": None})
    source = load_strategy_spec(settings | FILES)
    pinned = load_strategy_spec(
        settings | {"forecast_source": {"layout": "files", "bundle_sha256": "0" * 64}}
    )
    digests = [runner.strategy_spec_digest(spec) for spec in (plain, unset, source, pinned)]
    assert digests[0] == digests[1] and len(set(digests)) == 3
    assert StrategySpec(**settings, forecast_source=source.forecast_source) == source
