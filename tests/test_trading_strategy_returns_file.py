"""The strategy stage's output files, as core's scorer reads them (tessera-trading-strategy)."""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from trading_package import trading  # noqa: F401  (puts tessera_trading on the path)

from tessera_control import score_terms
from tessera_control.scoring_harness import CostContract, CostModel, check_cost_legs

_PACKAGES = Path(__file__).resolve().parents[1] / "packages"
for _name in ("tessera-trading", "tessera-trading-book", "tessera-trading-strategy"):
    if str(_PACKAGES / _name / "src") not in sys.path:
        sys.path.insert(0, str(_PACKAGES / _name / "src"))

import tessera_trading_book as book  # noqa: E402
from tessera_trading.turnover import TurnoverConvention, turnover_between  # noqa: E402
from tessera_trading_strategy import (  # noqa: E402
    INVALID_PERIOD_COUNT,
    SEALED_WINDOW_FORBIDDEN,
    StrategyError,
    StrategySpec,
    strategy_spec_digest,
)
from tessera_trading_strategy.book_step import SessionForecast, run_book  # noqa: E402
from tessera_trading_strategy.returns_writer import (  # noqa: E402
    BOOK_COST_MISMATCH,
    INVALID_RETURNS_INPUTS,
    TrialCount,
    bps_per_turn,
    check_period_count,
    write_returns,
)

SESSIONS = ("2022-03-10", "2022-03-11", "2022-03-14", "2022-03-15", "2022-03-16", "2022-03-17")
MARKET = book.MarketInputs(dollar_volume={"A": 1e6, "B": 1e6}, adv_usd={"A": 1e6, "B": 1e6})
TAPE = {
    "A": dict(zip(SESSIONS, (100.0, 101.0, 103.0, 99.0, 104.0, 105.0), strict=True)),
    "B": dict(zip(SESSIONS, (50.0, 50.5, 49.0, 51.0, 50.0, 52.0), strict=True)),
}
CONFIG = book.PlannerConfig(
    cost_bps_per_side=10, rank_buffer=book.RankBufferConfig(0.5, 0.5), band_weight=0.0
)
# Half the book at most in one name, so cash is held and the weights drift.
LIMITS = book.BookLimits(max_position_weight=0.5, capital_usd=100_000.0)
SPEC = StrategySpec(
    target="open_to_open_1d",
    horizon=1,
    universe_size=2,
    max_excluded_label_share=0.1,
    max_unresolved_delisting_share=0.0,
)
PANEL, CUT_A, CUT_B = "a" * 64, "b" * 64, "c" * 64
TRIALS = TrialCount("trials", "strategy_trials_v1", "strategy", [{"buffer": 70}, {"buffer": 80}])
EXCLUSIONS = {
    "labels": [{"entity": "Z", "reason": "halted"}, {"entity": "Y", "reason": "halted"}],
    "short_history": [],
}
FILES = {
    "periods.json",
    "legs_buys.json",
    "legs_sells.json",
    "max_participation.json",
    "trial_count.json",
    "exclusions.json",
    "run.json",
}


def _run(sessions=SESSIONS, config=CONFIG, limits=LIMITS, tape=TAPE):
    """A and B are favoured in turn, so every period after the first sells one for the other."""
    forecasts = [
        SessionForecast(t, f"{t}T21:00:00Z", {n: float(n == "AB"[i % 2]) for n in "AB"})
        for i, t in enumerate(sessions[:-1])
    ]
    opens = {name: {s: prices[s] for s in sessions} for name, prices in tape.items()}
    return run_book(sessions, forecasts, opens, dict.fromkeys(sessions, MARKET), config, limits)


def _write(out, run=None, spec=SPEC, **changes):
    given = {
        "panel_digest": PANEL,
        "cut_ids": [CUT_B, CUT_A],
        "trials": TRIALS,
        "exclusions": EXCLUSIONS,
        "unresolved_delistings": {"periods": 0},
    }
    return write_returns(run or _run(), spec, out, **given | changes)


def _refused(code, out, *args, **changes) -> str:
    with pytest.raises(StrategyError) as caught:
        _write(out, *args, **changes)
    assert caught.value.code == code
    assert not out.exists()  # nothing was written
    return caught.value.detail


def _json(path):
    return json.loads(path.read_bytes())


def test_periods_are_the_bytes_and_digest_the_scorer_binds_to(tmp_path):
    run = _run()
    digests = _write(tmp_path, run)
    rows = [
        {"period": p.period, "gross_return": p.gross_return, "turnover": p.turnover}
        for p in run.periods
    ]
    data = (tmp_path / "periods.json").read_bytes()
    assert data == score_terms.periods_bytes(rows)
    assert digests["periods.json"] == score_terms.periods_digest(rows) == sha256(data).hexdigest()
    assert all(set(row) == {"gross_return", "period", "turnover"} for row in json.loads(data))
    assert [row["period"] for row in json.loads(data)] == list(SESSIONS[1:])
    assert any(row["gross_return"] for row in rows)


def test_series_and_declaration_are_the_scorers_bytes(tmp_path):
    run = _run()
    digests = _write(tmp_path, run)
    expected = {
        "legs_buys": [legs["legs_buys"] for legs in run.result.legs],
        "legs_sells": [legs["legs_sells"] for legs in run.result.legs],
        "max_participation": run.result.max_participation,
    }
    for name, values in expected.items():
        rows = [{"period": p.period, "value": v} for p, v in zip(run.periods, values, strict=True)]
        assert (tmp_path / f"{name}.json").read_bytes() == score_terms.series_bytes(name, rows)
        assert digests[f"{name}.json"] == score_terms.series_digest(name, rows)
    assert max(expected["max_participation"]) > 0

    declared = _json(tmp_path / "trial_count.json")
    assert declared["kind"] == "trial_count" and declared["configurations_tried"] == 2
    assert declared["stage_key"] == "strategy"
    assert digests["trial_count.json"] == score_terms.declaration_digest(declared)


def test_run_and_exclusions_say_what_was_run(tmp_path):
    digests = _write(tmp_path)
    assert {path.name for path in tmp_path.iterdir()} == set(digests) == FILES
    for name, digest in digests.items():
        assert sha256((tmp_path / name).read_bytes()).hexdigest() == digest
    summary = _json(tmp_path / "run.json")
    assert summary["spec_digest"] == strategy_spec_digest(SPEC)
    assert summary["panel_digest"] == PANEL
    assert summary["unresolved_delistings"] == {"periods": 0}
    assert summary["cut_ids"] == [CUT_A, CUT_B]
    assert summary["weight_basis"] == "trailing_dollar_volume"
    assert summary["outputs"] == {k: v for k, v in digests.items() if k != "run.json"}
    listed = _json(tmp_path / "exclusions.json")
    assert listed["counts"] == {"labels": 2, "short_history": 0}
    assert [row["entity"] for row in listed["exclusions"]["labels"]] == ["Y", "Z"]


def test_a_rerun_is_byte_identical_whatever_the_input_order(tmp_path):
    first = _write(tmp_path / "one")
    again = _write(
        tmp_path / "two",
        cut_ids=[CUT_A, CUT_B],
        trials=replace(TRIALS, configurations=TRIALS.configurations[::-1]),
        exclusions={kind: rows[::-1] for kind, rows in reversed(EXCLUSIONS.items())},
    )
    assert first == again


@pytest.mark.parametrize("count", [0, 2, 10_001])
def test_too_few_or_too_many_periods_are_refused_before_writing(tmp_path, count):
    run = _run()
    run = replace(run, periods=(run.periods * (count // len(run.periods) + 1))[:count])
    assert len(run.periods) == count
    _refused(INVALID_PERIOD_COUNT, tmp_path / "out", run)


def test_the_period_bounds_themselves_are_accepted(tmp_path):
    check_period_count(10_000)
    _write(tmp_path, _run(SESSIONS[:4]))
    assert len(_json(tmp_path / "periods.json")) == 3


def test_turnover_is_half_sum_and_ten_bps_a_side_is_twenty_a_turn(tmp_path):
    run = _run()
    _write(tmp_path, run)
    assert SPEC.cost_bps_per_side == 10.0
    assert bps_per_turn(SPEC) == 2 * SPEC.cost_bps_per_side == 20.0
    assert _json(tmp_path / "run.json")["bps_per_turn"] == 20.0

    # The first period buys from cash: half of what was bought.
    rows = _json(tmp_path / "periods.json")
    held = run.result.weights[0]
    assert rows[0]["turnover"] == turnover_between(None, held, "half_sum") == 0.25

    # Core's own check of the files against a plan that quotes the spec's cost per side.
    series = {
        name: [row["value"] for row in _json(tmp_path / f"{name}.json")["rows"]]
        for name in ("legs_buys", "legs_sells")
    }
    contract = CostContract(
        quoted_bps=SPEC.cost_bps_per_side,
        basis="per_side",
        convention="half_sum",
        turnover_basis="drifted_pre_trade",
        buys="legs_buys",
        sells="legs_sells",
    )
    turnover = [row["turnover"] for row in rows]
    check_cost_legs([row["period"] for row in rows], turnover, contract, series)
    # At 20 bps a turn the scorer charges 10 bps on everything bought and sold, as the book did.
    charged = [CostModel(bps_per_turn(SPEC)).cost(value) for value in turnover]
    traded = [b + s for b, s in zip(series["legs_buys"], series["legs_sells"], strict=True)]
    assert charged == pytest.approx([value * SPEC.cost_bps_per_side / 10_000 for value in traded])
    assert charged == pytest.approx(run.result.costs)


@pytest.mark.parametrize(
    "change",
    [
        {"convention": TurnoverConvention.SUM_ABS},
        {"turnover_basis": "previous_target"},
        {"cost_bps_per_side": 5},
    ],
)
def test_a_book_on_another_convention_basis_or_cost_is_refused(tmp_path, change):
    _refused(BOOK_COST_MISMATCH, tmp_path / "out", _run(config=replace(CONFIG, **change)))


def test_a_fill_in_the_sealed_window_is_refused(tmp_path):
    # The last forecast is before the window, but it fills on the first session inside it.
    sessions = ("2022-12-28", "2022-12-29", "2022-12-30", "2023-01-03")
    tape = {name: dict.fromkeys(sessions, 100.0) for name in "AB"}
    _refused(SEALED_WINDOW_FORBIDDEN, tmp_path / "out", _run(sessions, tape=tape))


def test_a_book_without_capital_has_no_participation_to_write(tmp_path):
    run = _run(limits=book.BookLimits(max_position_weight=0.5))
    assert "capital_usd" in _refused(INVALID_RETURNS_INPUTS, tmp_path / "out", run)


@pytest.mark.parametrize(
    "changes",
    [
        {"panel_digest": "abc"},
        {"cut_ids": []},
        {"cut_ids": ["latest"]},
        {"trials": replace(TRIALS, configurations=[])},
        {"trials": replace(TRIALS, stage_key="")},
        {"exclusions": {"labels": [{"value": float("nan")}]}},
        {"exclusions": {"labels": [{"value": object()}]}},
    ],
)
def test_bad_provenance_is_refused_before_writing(tmp_path, changes):
    _refused(INVALID_RETURNS_INPUTS, tmp_path / "out", **changes)


def test_periods_of_another_replay_are_refused(tmp_path):
    mixed = replace(_run(), periods=_run(SESSIONS[:5]).periods)
    _refused(INVALID_RETURNS_INPUTS, tmp_path / "out", mixed)
