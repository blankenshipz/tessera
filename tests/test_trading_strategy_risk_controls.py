"""Book limits, operating envelope and risk guard of a strategy run (tessera-trading-strategy)."""

from __future__ import annotations

import json
import math
from dataclasses import fields

import pytest
from tessera_trading_forecast.records import (
    ForecastFile,
    parse_forecast_bytes,
    rank_score_rows,
)
from tessera_trading_strategy import StrategySpec, load_strategy_spec, runner
from tessera_trading_strategy.errors import StrategyError
from trading_strategy_short_run import SESSIONS, ShortRuns, files, refused

NEAR = 1e-9
LATE = "synthetic:N007"  # in the universe, but listed too late to have features
ENVELOPE = {"version": "v1", "effective_date": "2010-01-04"}


@pytest.fixture(scope="module")
def short(tmp_path_factory):
    with pytest.MonkeyPatch.context() as patch:
        yield ShortRuns(tmp_path_factory.mktemp("short"), patch)


def _run(short, out, **sections):
    done = runner.run_strategy(short.spec | sections, short.inputs, out)
    record = json.loads((out / "risk_controls.json").read_bytes())
    assert [entry["period"] for entry in record["periods"]] == [p.period for p in done.book.periods]
    assert record["summary"]["periods"] == SESSIONS
    assert set(record["configured"]) == set(sections)
    return done, record


def _gross(done) -> list[float]:
    return [math.fsum(weights.values()) for weights in done.book.result.weights]


def _largest(done) -> float:
    return max(max(weights.values()) for weights in done.book.result.weights)


def test_a_run_without_controls_has_no_record(short):
    assert "risk_controls.json" not in short.files
    assert "risk_controls.json" not in json.loads(short.files["run.json"])["outputs"]
    assert "forecast_source" not in json.loads(short.files["run_settings.json"])


def test_spelled_out_defaults_change_no_byte(short, tmp_path):
    """The fields a plain spec leaves out, given with their default values."""
    settings = {key: value for key, value in short.spec.items() if key != "capital_usd"}
    spec = load_strategy_spec(settings)
    explicit = {field.name: getattr(spec, field.name) for field in fields(StrategySpec)}
    runner.run_strategy(explicit | {"capital_usd": 250_000}, short.inputs, tmp_path / "out")
    assert files(tmp_path / "out") == short.files


@pytest.mark.parametrize(
    ("limits", "measure"),
    [
        ({"max_gross": 0.5}, lambda done: max(_gross(done))),
        ({"max_position_weight": 0.08}, _largest),
        ({"max_turnover": 0.05}, lambda done: max(done.book.result.turnover)),
        ({"max_participation": 0.0002}, lambda done: max(done.book.result.max_participation)),
    ],
)
def test_a_limit_binds_and_is_recorded(short, tmp_path, limits, measure):
    ((name, cap),) = limits.items()
    assert measure(short.base) > cap + NEAR
    done, record = _run(short, tmp_path / "out", limits=limits)
    assert 0 < measure(done) <= cap + NEAR
    assert short.periods(tmp_path / "out") != short.periods(short.outputs)
    finding = {"max_position_weight": "position"}.get(name, name.removeprefix("max_"))
    assert record["summary"]["limit_findings"][f"{finding}:bound"] > 0
    assert any(item["limit"] == finding for item in record["periods"][0]["limits"])
    assert record["configured"]["limits"][name] == cap
    assert record["configured"]["limits"]["capital_usd"] == 250_000


def test_the_capital_combines_with_the_participation_limit(short, tmp_path):
    """Twice the capital under the same limit builds half the book on the first day."""
    limits = {"max_participation": 0.0002}
    small, _ = _run(short, tmp_path / "small", limits=limits)
    spec = short.spec | {"capital_usd": 500_000, "limits": limits}
    large = runner.run_strategy(spec, short.inputs, tmp_path / "large")
    assert _gross(large)[0] == pytest.approx(_gross(small)[0] / 2)


def test_a_mandatory_limit_is_met_where_a_soft_one_waits_for_turnover(short, tmp_path):
    """Both sell what has drifted above the cap, the soft one only as far as turnover allows."""
    tight = {"max_turnover": 0.05, "max_gross": 0.8, "max_position_weight": 0.11}
    soft_run, soft = _run(short, tmp_path / "soft", limits=tight)
    done, hard = _run(short, tmp_path / "hard", limits=tight | {"mandatory": ["position", "gross"]})
    assert max(soft_run.book.result.turnover) <= 0.05 + NEAR
    assert _largest(soft_run) > 0.11 + 1e-3
    assert soft["summary"]["limit_findings"]["position:relaxed"] > 0
    assert "position:mandatory_trim" not in soft["summary"]["limit_findings"]
    assert max(_gross(done)) <= 0.8 + NEAR
    assert _largest(done) == pytest.approx(0.11)
    assert hard["summary"]["limit_findings"]["position:mandatory_trim"] > 0
    assert "position:relaxed" not in hard["summary"]["limit_findings"]
    assert hard["configured"]["limits"]["mandatory"] == ["gross", "position"]


def test_the_guard_cuts_what_the_plan_would_hold(short, tmp_path):
    done, record = _run(short, tmp_path / "out", guard={"max_gross": 0.4})
    assert max(_gross(done)) <= 0.4 + NEAR < max(_gross(short.base))
    assert record["summary"]["guard_reasons"] == {"max_gross": SESSIONS}
    assert record["summary"]["guard_intervention_periods"] == SESSIONS
    (first,) = record["periods"][0]["guard"]["interventions"]
    assert first["reason"] == "max_gross" and first["fallback"] is None
    # What was trimmed is exactly what the base book holds more.
    assert math.fsum(first["trims"].values()) == pytest.approx(_gross(short.base)[0] - 0.4)
    assert record["periods"][0]["gross"] == pytest.approx(0.4)


def test_a_drawdown_winds_the_book_down_to_cash(short, tmp_path):
    guard = {"max_drawdown": 0.01, "fallback_mode": "wind_down", "wind_down": [0.5, 0]}
    done, record = _run(short, tmp_path / "out", guard=guard)
    assert record["summary"]["guard_reasons"]["max_drawdown"] >= 1
    started = next(i for i, e in enumerate(record["periods"]) if e["guard"]["interventions"])
    gross = _gross(done)
    assert 0 < started < SESSIONS - 2
    assert short.periods(tmp_path / "out")[:started] == short.periods(short.outputs)[:started]
    assert gross[started] == pytest.approx(gross[started - 1] / 2, rel=0.05)
    assert gross[started + 1 :] == [0.0] * (SESSIONS - started - 1)
    later = short.periods(tmp_path / "out")[started + 2 :]
    assert all(row["gross_return"] == row["turnover"] == 0 for row in later)
    assert record["periods"][started]["guard"]["interventions"][0]["fallback"] == "wind_down"


def test_a_period_loss_blocks_buys_while_it_lasts(short, tmp_path):
    done, record = _run(short, tmp_path / "out", guard={"max_period_loss": 0.005})
    assert record["summary"]["guard_reasons"].keys() == {"max_period_loss"}
    breached = [i for i, entry in enumerate(record["periods"]) if entry["guard"]["interventions"]]
    assert 0 < len(breached) < SESSIONS
    for index in breached:
        assert done.book.periods[index].gross_return < -0.005
        orders = done.book.result.records[index].orders
        assert all(order.side == "sell" for order in orders)


def test_thin_coverage_keeps_the_book_from_trading(short, tmp_path):
    """One of 16 members has no features, so the ridge never covers the default 98%."""
    done, record = _run(short, tmp_path / "out", envelope=ENVELOPE)
    assert set(_gross(done)) == {0.0}
    assert record["summary"]["envelope_fallback_periods"] == SESSIONS
    assert record["summary"]["envelope_fallback_reasons"] == {
        "envelope:universe_coverage": SESSIONS
    }
    checks = {c["check"]: c for c in record["periods"][0]["envelope"]["checks"]}
    assert checks["universe_coverage"]["status"] == "fail"
    assert checks["universe_coverage"]["observed"] == 15 / 16
    assert checks["market_volatility"]["status"] == "not_configured"


def test_an_envelope_that_is_met_changes_nothing_but_the_record(short, tmp_path):
    envelope = ENVELOPE | {"min_coverage": 0.9, "max_input_age_sessions": 0}
    _, record = _run(short, tmp_path / "out", envelope=envelope)
    assert short.periods(tmp_path / "out") == short.periods(short.outputs)
    assert record["summary"]["envelope_fallback_periods"] == 0
    assert record["periods"][0]["envelope"]["fallback"] is None


def _covering(short, sessions_without: set[int]) -> dict[str, bytes]:
    """The base run's forecasts, which also score the late listing except in these sessions."""
    found = {}
    ridge = runner.split_forecasts(short.files["forecasts.jsonl"])
    for index, (name, content) in enumerate(sorted(ridge.items())):
        item = parse_forecast_bytes(content)
        scores = item.rank_scores("open_to_open_1d", 1)
        if index not in sessions_without:
            scores[LATE] = -1.0  # last, so never bought
        rows = rank_score_rows(item.as_of, "open_to_open_1d", 1, scores)
        found[name] = ForecastFile("ridge", item.as_of, tuple(rows), synthetic=True).to_bytes()
    return found


@pytest.mark.parametrize("mode", ["hold", "wind_down"])
def test_a_breach_part_way_holds_or_winds_down_the_book(short, tmp_path, mode):
    """Coverage of external forecasts falls short in two sessions, and only there."""
    inputs = short.inputs_with(tmp_path / "in", _covering(short, {10, 11}))
    envelope = ENVELOPE | {"fallback_mode": mode}
    if mode == "wind_down":
        envelope["wind_down"] = [0.5, 0.25, 0]
    spec = short.spec | {"forecast_source": {"layout": "files"}, "envelope": envelope}
    done = runner.run_strategy(spec, inputs, tmp_path / "out")
    record = json.loads((tmp_path / "out" / "risk_controls.json").read_bytes())
    fell_back = [i for i, e in enumerate(record["periods"]) if e["envelope"]["fallback"]]
    assert fell_back == [10, 11]
    assert record["periods"][10]["envelope"]["fallback"] == mode
    gross, turnover = _gross(done), done.book.result.turnover
    if mode == "hold":
        assert turnover[10] == turnover[11] == 0
        assert turnover[9] > 0 and turnover[12] > 0
    else:
        assert gross[10] == pytest.approx(gross[9] / 2, rel=0.05)
        assert gross[11] == pytest.approx(gross[9] / 4, rel=0.05)
        assert gross[12] > 0.9  # the check passes again, and the plan rebuilds the book
    settings = json.loads((tmp_path / "out" / "run_settings.json").read_bytes())
    assert settings["forecast_source"]["files"] == SESSIONS


def test_the_record_is_covered_by_the_output_checks(short, tmp_path):
    out = tmp_path / "out"
    done, _ = _run(short, out, guard={"max_gross": 0.4})
    assert set(done.digests) == {*runner.OUTPUT_FILES, "risk_controls.json"}
    spec = runner.load_run_settings(short.spec | {"guard": {"max_gross": 0.4}}).spec
    assert runner.verify_outputs(out, spec) == done.digests

    path = out / "risk_controls.json"
    content = path.read_bytes()
    path.write_bytes(content.replace(b"max_gross", b"max_grosz", 1))
    with pytest.raises(StrategyError, match=r"risk_controls\.json is not the file"):
        runner.verify_outputs(out)
    path.unlink()
    with pytest.raises(StrategyError, match=r"risk_controls\.json could not be read"):
        runner.verify_outputs(out)

    # A record beside a run that had no controls is not that run's, and blocks a new run.
    plain = tmp_path / "plain"
    plain.mkdir()
    for name, data in short.files.items():
        (plain / name).write_bytes(data)
    runner.verify_outputs(plain)
    (plain / "risk_controls.json").write_bytes(content)
    with pytest.raises(StrategyError, match="output_digest_mismatch"):
        runner.verify_outputs(plain)
    alone = tmp_path / "alone"
    alone.mkdir()
    (alone / "risk_controls.json").write_bytes(content)
    with pytest.raises(StrategyError, match="outputs_exist"):
        runner.run_strategy(short.spec, short.inputs, alone)
    assert set(files(alone)) == {"risk_controls.json"}


def test_a_removed_record_is_noticed_when_the_spec_is_given(short, tmp_path):
    out = tmp_path / "out"
    _run(short, out, guard={"max_gross": 0.4})
    spec = runner.load_run_settings(short.spec | {"guard": {"max_gross": 0.4}}).spec
    (out / "risk_controls.json").unlink()
    run = json.loads((out / "run.json").read_bytes())
    del run["outputs"]["risk_controls.json"]
    (out / "run.json").write_text(json.dumps(run), "utf-8")
    with pytest.raises(StrategyError, match=r"needs risk_controls\.json"):
        runner.verify_outputs(out, spec)
    assert set(runner.verify_outputs(out)) == set(runner.OUTPUT_FILES)  # not known without it

    plain = runner.load_run_settings(short.spec).spec
    assert set(runner.verify_outputs(short.outputs, plain)) == set(runner.OUTPUT_FILES)


@pytest.mark.parametrize(
    ("section", "value", "says"),
    [
        *[(name, value, "object") for name in ("limits", "envelope", "guard") for value in (1, [])],
        *[(name, {"unheard_of": 1}, "unheard_of") for name in ("limits", "envelope", "guard")],
        ("limits", {}, "sets none"),
        ("limits", {"mandatory": []}, "sets none"),
        ("limits", {"max_gross": 1.5}, "max_gross"),
        ("limits", {"max_gross": "1"}, "max_gross"),
        ("limits", {"max_gross": True}, "max_gross"),
        ("limits", {"max_gross": 10**400}, "limits"),
        ("limits", {"max_turnover": math.nan}, "max_turnover"),
        ("limits", {"max_gross": 0.5, "mandatory": ["turnover"]}, "mandatory"),
        ("limits", {"max_gross": 0.5, "mandatory": ["position"]}, "needs a value"),
        ("limits", {"max_gross": 0.5, "mandatory": "gross"}, "list"),
        ("limits", {"max_gross": 0.5, "mandatory": [["gross"]]}, "limits"),
        ("limits", {"max_gross": 0.5, "capital_usd": 1}, "beside"),
        ("limits", {"max_sector_weight": 0.2}, "sector"),
        ("guard", {}, "sets none"),
        ("guard", {"max_drawdown": -0.1}, "max_drawdown"),
        ("guard", {"max_price_shock": 0.2}, "go together"),
        ("guard", {"max_drawdown": 0.1, "fallback_mode": "stop"}, "stop"),
        ("guard", {"max_drawdown": 0.1, "fallback_mode": "wind_down"}, "schedule"),
        ("guard", {"max_drawdown": 0.1, "wind_down": [0.5, 0]}, "schedule"),
        (
            "guard",
            {"max_drawdown": 0.1, "fallback_mode": "wind_down", "wind_down": [0.5]},
            "end at 0",
        ),
        (
            "guard",
            {"max_gross": 0.5, "fallback_mode": "wind_down", "wind_down": [0]},
            "only acts with",
        ),
        ("envelope", {}, "version"),
        ("envelope", {"version": "v1"}, "effective_date"),
        ("envelope", ENVELOPE | {"effective_date": "soon"}, "envelope"),
        ("envelope", ENVELOPE | {"min_coverage": None}, "min_coverage"),
        ("envelope", ENVELOPE | {"vol_min": 0.1, "vol_max": 0.2}, "volatility"),
        ("envelope", ENVELOPE | {"low_overlap": {"review_below": 0.5}}, "hold_below"),
        ("envelope", ENVELOPE | {"low_overlap": 0.5}, "object"),
    ],
)
def test_invalid_settings_are_refused(short, tmp_path, section, value, says):
    detail = refused(
        "invalid_strategy_spec", short.spec | {section: value}, short.inputs, tmp_path / "out"
    )
    assert says in detail


def test_an_envelope_must_be_in_force_from_the_first_period(short, tmp_path):
    late = ENVELOPE | {"effective_date": short.base.book.periods[1].period}
    detail = refused(
        "invalid_strategy_spec", short.spec | {"envelope": late}, short.inputs, tmp_path / "out"
    )
    assert short.base.book.periods[0].period in detail
    first = ENVELOPE | {"effective_date": short.base.book.periods[0].period, "min_coverage": 0.9}
    _run(short, tmp_path / "in_force", envelope=first)
