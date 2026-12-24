"""The rank-buffer book, its band and the one-plan-per-period planner (tessera-trading-book)."""

from __future__ import annotations

import copy
import dataclasses
import math
import sys
from pathlib import Path

import pytest
from trading_package import trading

trading()
_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-book" / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import tessera_trading_book as book  # noqa: E402

ENTRY, RETAIN, EXIT = book.Decision.ENTRY, book.Decision.RETAIN, book.Decision.EXIT
TEN = {name: 10.0 - rank for rank, name in enumerate("ABCDEFGHIJ")}  # A best, J worst
EVEN = dict.fromkeys("ABCDEFGHIJ", 1e6)


def _plan(planner, scores, period="2026-01-05", state=None, limits=None, **market):
    market.setdefault("dollar_volume", EVEN)
    inputs = book.MarketInputs(**market)
    planning = book.PlanningState(period, state or book.BookState(), inputs)
    return planner.plan(scores, planning, limits or book.BookLimits())


def _planner(envelope=None, **config):
    return book.RankBufferPlanner(book.PlannerConfig(cost_bps_per_side=10, **config), envelope)


def test_enter_top_half_and_retain_to_seventy_percent():
    assert dict(book.decide(TEN, ())) == dict.fromkeys("ABCDE", ENTRY)
    # F and G are inside the buffer, H is the first name below it; I never had a score rank to keep.
    assert dict(book.decide(TEN, [*"AFGHI"])) == {
        **dict.fromkeys("BCDE", ENTRY),
        **dict.fromkeys("AFG", RETAIN),
        **dict.fromkeys("HI", EXIT),
    }


def test_defaults_are_the_card_values_and_the_fractions_are_validated():
    config = book.RankBufferConfig()
    assert (config.enter_top_fraction, config.retain_top_fraction) == (0.50, 0.70)
    wide = book.RankBufferConfig(0.2, 0.9)
    assert dict(book.decide(TEN, [*"I"], wide)) == {"A": ENTRY, "B": ENTRY, "I": RETAIN}
    for bad in [(0.7, 0.5), (0.0, 0.5), (0.5, 1.1), (math.nan, 0.7), (True, 1.0)]:
        with pytest.raises(ValueError):
            book.RankBufferConfig(*bad)


@pytest.mark.parametrize(
    ("count", "fraction", "expected"),
    [(5, 0.5, 2), (10, 0.7, 7), (100, 0.29, 29), (30, 0.7, 21), (1, 0.5, 0), (0, 0.5, 0)],
)
def test_the_cutoff_rounds_down_without_float_slips(count, fraction, expected):
    assert book.names_in_top(count, fraction) == expected


def test_ties_break_by_symbol_whatever_the_input_order():
    scores = {"D": 1.0, "B": 1.0, "C": 1.0, "A": 0.5}
    assert book.rank_names(scores) == ("B", "C", "D", "A")
    assert book.rank_names(dict(reversed(scores.items()))) == ("B", "C", "D", "A")
    assert set(book.decide(scores, ())) == {"B", "C"}
    with pytest.raises(ValueError, match="finite"):
        book.rank_names({"A": math.nan})


def test_barring_a_name_leaves_every_other_decision_alone():
    before = book.decide(TEN, [*"AF"])
    after = book.decide(TEN, [*"AF"], barred=[*"A"])
    assert after["A"] is EXIT
    assert {k: v for k, v in after.items() if k != "A"} == {
        k: v for k, v in before.items() if k != "A"
    }
    assert book.decide(TEN, [*"J"], frozen=[*"J"])["J"] is RETAIN  # it cannot be sold
    assert "A" not in book.decide(TEN, (), frozen=[*"A"])
    assert book.decide(TEN, ["GONE"])["GONE"] is EXIT  # held, no longer scored


def test_drift_handles_losses_to_zero_and_cash():
    drifted = book.drift_weights({"A": 0.4, "B": 0.4}, {"A": 0.5, "B": -1.0})
    assert dict(drifted) == {"A": pytest.approx(0.6 / 0.8)}
    assert dict(book.drift_weights({"A": 1.0}, {"A": -1.0})) == {}
    with pytest.raises(ValueError, match="no realized return"):
        book.drift_weights({"A": 1.0}, {})
    with pytest.raises(ValueError):
        book.drift_weights({"A": 1.0}, {"A": -1.5})


def test_one_continuous_book_drifts_and_counts_sessions():
    planner = _planner()
    first = _plan(planner, TEN)
    assert first.target_weights == pytest.approx(dict.fromkeys("ABCDE", 0.2))
    returns = {"A": 0.5, "B": 0.0, "C": 0.0, "D": 0.0, "E": -1.0}
    scores = {**TEN, "B": 0.5}  # B falls to last
    second = _plan(planner, scores, "2026-01-06", first.next_state, returns=returns)
    assert second.previous_weights == pytest.approx({"A": 0.3 / 0.9} | dict.fromkeys("BCD", 2 / 9))
    assert second.decisions == {
        "A": RETAIN, "B": EXIT, "C": RETAIN, "D": RETAIN, "E": EXIT, "F": ENTRY,
    }  # fmt: skip
    holdings = {h.symbol: h for h in second.next_state.holdings}
    assert {s: (h.entry_period, h.holding_sessions) for s, h in holdings.items()} == {
        "A": ("2026-01-05", 1),
        "C": ("2026-01-05", 1),
        "D": ("2026-01-05", 1),
        "F": ("2026-01-06", 0),
    }
    shares = second.next_state.share_by_holding_sessions()
    assert shares == pytest.approx({0: 0.25, 1: 0.75})


def test_a_name_that_leaves_and_returns_starts_counting_again():
    state = book.BookState().advance("2026-01-05", {"A": 0.5, "B": 0.5})
    state = state.advance("2026-01-06", {"A": 1.0}).advance("2026-01-07", {"A": 0.5, "B": 0.5})
    assert [(h.symbol, h.holding_sessions) for h in state.holdings] == [("A", 2), ("B", 0)]
    assert state.settle({"A": 0.4}).weights == {"A": 0.4}
    with pytest.raises(ValueError, match="raise"):
        state.settle({"A": 0.6})


def test_a_delisted_holding_becomes_cash_without_a_trade():
    planner = _planner()
    first = _plan(planner, {"A": 2.0, "B": 1.0})
    second = _plan(
        planner, {"C": 2.0, "D": 1.0}, "2026-01-06", first.next_state,
        returns={"A": 0.1}, delisted=["A"],
    )  # fmt: skip
    assert second.decisions["A"] is EXIT
    assert second.previous_weights == {} and second.legs["legs_sells"] == 0.0


def test_band_suppresses_dust_and_only_dust():
    current = {"A": 0.5, "B": 0.4990, "C": 0.001}
    target = {"A": 0.5010, "B": 0.4985, "D": 0.0005}
    result = book.apply_band(target, current)
    assert book.DEFAULT_BAND_WEIGHT == 0.0010
    assert result.weights["A"] == 0.5 and result.weights["B"] == 0.4990
    assert set(result.suppressed) == {"A", "B"}
    assert "C" not in result.weights  # an exit is not dust, however small
    assert result.weights["D"] == 0.0005  # nor is an entry
    assert result.cash_residual == pytest.approx(0.0005)


def test_band_trades_a_change_just_over_it():
    result = book.apply_band({"A": 0.5011}, {"A": 0.5})
    assert result.weights == {"A": 0.5011} and result.suppressed == ()
    assert book.apply_band({"A": 0.51}, {"A": 0.5}, 0.0).weights == {"A": 0.51}


def test_band_sells_just_enough_dust_to_fund_real_buys():
    current = {"A": 0.5, "B": 0.5}
    result = book.apply_band({"A": 0.4995, "B": 0.4999, "C": 0.0006}, current)
    assert result.funding_sells == ("A", "B")
    assert math.fsum(result.weights.values()) <= 1.0
    assert result.weights["C"] == 0.0006
    partial = book.apply_band({"A": 0.4995, "B": 0.4998, "C": 0.0004}, current)
    assert partial.weights["A"] == pytest.approx(0.4996) and partial.weights["B"] == 0.5


def test_an_unchanged_view_only_drifts_and_does_not_trade():
    planner = _planner()
    first = _plan(planner, TEN)
    tiny = dict.fromkeys("ABCDE", 0.0) | {"A": 0.004}
    second = _plan(planner, TEN, "2026-01-06", first.next_state, returns=tiny)
    assert second.turnover == 0.0
    assert second.target_weights == second.previous_weights != first.target_weights


def test_one_plan_per_period_and_no_way_to_replan():
    planner = _planner()
    first = _plan(planner, TEN)
    with pytest.raises(book.IntraPeriodReplanRefused):
        _plan(planner, TEN)  # the same period on the same state
    with pytest.raises(book.IntraPeriodReplanRefused):
        _plan(planner, dict.fromkeys("AB", 1.0))  # nor with a changed view
    with pytest.raises(book.IntraPeriodReplanRefused):
        _plan(_planner(), TEN, state=first.next_state)  # nor through a fresh planner
    assert isinstance(planner, book.Planner)
    assert [n for n in dir(planner) if not n.startswith("_")] == ["config", "envelope", "plan"]


def test_a_refused_input_does_not_use_up_the_period():
    planner = _planner()
    with pytest.raises(ValueError):
        _plan(planner, {"A": math.inf})
    assert _plan(planner, TEN).period == "2026-01-05"


def test_plans_are_deterministic_and_immutable():
    first = _plan(_planner(), TEN)
    again = _plan(
        _planner(), dict(reversed(TEN.items())), dollar_volume=dict(reversed(EVEN.items()))
    )
    assert first.plan_digest == again.plan_digest == first.computed_digest()
    assert len(first.plan_digest) == 64
    assert _plan(_planner(), {**TEN, "J": 0.9}).plan_digest != first.plan_digest
    with pytest.raises(dataclasses.FrozenInstanceError):
        first.turnover = 0.0
    with pytest.raises(TypeError):
        first.target_weights["A"] = 1.0
    assert copy.deepcopy(first) == first
    assert dataclasses.asdict(first)["target_weights"] == first.target_weights


def test_a_plan_has_the_fields_a_paper_executor_reads():
    plan = _plan(_planner(), TEN)
    assert plan.plan_id == plan.plan_digest == plan.computed_digest()
    assert plan.decision_date == plan.period == "2026-01-05"
    assert plan.cost_model == book.CostModel(bps_per_side=10.0)
    assert plan.cost_model.bps_per_side == plan.cost_bps_per_side == 10.0
    assert plan.target_weights == pytest.approx(dict.fromkeys("ABCDE", 0.2))

    content = plan.to_dict()
    assert content["plan_id"] == content["plan_digest"] == plan.plan_id
    assert content["decision_date"] == content["period"] == "2026-01-05"
    assert content["cost_model"] == plan.cost_model.to_dict() == {"bps_per_side": 10.0}
    assert content["cost_bps_per_side"] == 10.0
    assert content["target_weights"] == dict(plan.target_weights)


def test_forecast_records_give_the_same_plan_as_scores():
    def record(name, value, **extra):
        return {
            "as_of": "2026-01-02", "instrument": name, "target": "residual", "horizon": 5,
            "output_type": "rank_score", "output_id": "score", "value": value, **extra,
        }  # fmt: skip

    records = [record(s, v) for s, v in TEN.items()]
    plan = _plan(_planner(), records)
    assert plan.as_of == "2026-01-02"
    assert plan.target_weights == _plan(_planner(), TEN).target_weights
    for bad in [
        [record("A", 1.0), record("A", 2.0)],
        [record("A", 1.0), record("B", 2.0, horizon=1)],
        [record("A", 1.0), record("B", 2.0, as_of="2026-01-01")],
        [record("A", 1.0, output_type="quantile")],
        [record("A", 1.0, as_of="2026-01-06T00:00:00Z")],
    ]:
        with pytest.raises(ValueError):
            _plan(_planner(), bad)


def test_dollar_volume_weights():
    weights = book.dollar_volume_weights([*"AB"], {"A": 3e9, "B": 1e9, "C": 5e9})
    assert dict(weights) == {"A": 0.75, "B": 0.25}
    assert book.dollar_volume_weights((), {}) == {}
    many = {f"S{i}": 1.0 + i / 7 for i in range(997)}
    total = math.fsum(book.dollar_volume_weights(many, many).values())
    assert total <= 1.0 and total == pytest.approx(1.0, abs=1e-12)
    for volumes in ({"A": 1.0}, {"A": 1.0, "B": 0.0}, {"A": 1.0, "B": math.nan}):
        with pytest.raises(ValueError):
            book.dollar_volume_weights([*"AB"], volumes)
