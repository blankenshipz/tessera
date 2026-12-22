"""Turnover conventions and cost quote bases (``tessera_trading.turnover``)."""

from __future__ import annotations

import importlib

import pytest
from trading_package import trading

from tessera_control.scoring_harness import CostModel, NameObservation, period_from_positions

trading()
turnover = importlib.import_module("tessera_trading.turnover")
HALF, SUM = turnover.TurnoverConvention.HALF_SUM, turnover.TurnoverConvention.SUM_ABS
SIDE, ROUND = turnover.CostBasis.PER_SIDE, turnover.CostBasis.ROUND_TRIP


def test_a_full_switch_is_one_half_sum_turn_and_two_units_of_notional():
    assert turnover.turnover_between({"A": 1.0}, {"B": 1.0}, HALF) == 1.0
    assert turnover.turnover_between({"A": 1.0}, {"B": 1.0}, SUM) == 2.0


def test_first_period_unchanged_and_long_short_books():
    assert turnover.turnover_between(None, {"A": 0.5, "B": 0.5}, HALF) == 0.5
    assert turnover.turnover_between({"A": 0.5}, {"A": 0.5}, SUM) == 0.0
    assert turnover.turnover_between({"A": 0.5, "B": -0.5}, {"A": -0.5, "B": 0.5}, SUM) == 2.0
    assert turnover.turnover_between({"A": 1.0}, {}, "sum_abs") == 1.0


def test_half_sum_matches_the_scoring_harness():
    previous, book = {"A": 0.6, "B": 0.4}, {"B": 0.1, "C": 0.9}
    names = [NameObservation(name, 0.0, 0.0) for name in "ABC"]
    period, _ = period_from_positions("p", names, previous, positions=book)
    assert turnover.turnover_between(previous, book, HALF) == pytest.approx(period.turnover)


@pytest.mark.parametrize("weight", [float("nan"), float("inf"), "0.5", True])
def test_bad_weights_are_refused(weight):
    with pytest.raises(ValueError, match="weight of 'A'"):
        turnover.turnover_between({}, {"A": weight}, HALF)


def test_conversions_round_trip():
    assert turnover.convert_turnover(1.0, HALF, SUM) == 2.0
    assert turnover.convert_turnover(2.0, SUM, HALF) == 1.0
    assert turnover.convert_turnover(0.3, SUM, SUM) == 0.3
    assert turnover.convert_cost(10, SIDE, ROUND) == 20.0
    assert turnover.convert_cost(20, ROUND, SIDE) == 10.0
    with pytest.raises(ValueError):
        turnover.convert_turnover(1.0, "weekly", SUM)


@pytest.mark.parametrize(
    ("quoted", "basis", "convention", "required"),
    [
        (10, SIDE, HALF, 20.0),
        (10, SIDE, SUM, 10.0),
        (20, ROUND, HALF, 20.0),
        (20, ROUND, SUM, 10.0),
    ],
)
def test_every_combination_charges_the_same_trades_the_same(quoted, basis, convention, required):
    assert turnover.required_bps_per_turn(quoted, basis, convention) == required
    assert (
        turnover.check_cost_declaration(
            convention=convention, basis=basis, quoted_bps=quoted, bps_per_turn=required
        )
        == required
    )
    # A 100% switch trades 2 units of notional at 10 bps a side: 20 bps, whatever the convention.
    turns = turnover.turnover_between({"A": 1.0}, {"B": 1.0}, convention)
    assert turnover.turnover_cost(turns, required) == pytest.approx(0.0020)
    assert turnover.turnover_cost(turns, required) == CostModel(required).cost(turns)


def test_a_per_side_quote_locked_as_a_half_sum_turn_is_refused():
    with pytest.raises(turnover.TurnoverCostMismatch) as refused:
        turnover.check_cost_declaration(
            convention="half_sum", basis="per_side", quoted_bps=10, bps_per_turn=10
        )
    assert str(refused.value) == (
        "turnover_cost_mismatch: 10 bps per_side with half_sum turnover requires bps_per_turn 20, "
        "not 10; it would charge 0.5x the quoted cost"
    )
    with pytest.raises(turnover.TurnoverCostMismatch, match="requires bps_per_turn 10, not 20.*2x"):
        turnover.check_cost_declaration(convention=SUM, basis=SIDE, quoted_bps=10, bps_per_turn=20)


def test_zero_and_fractional_costs():
    zero = {"convention": HALF, "basis": SIDE, "quoted_bps": 0}
    assert turnover.check_cost_declaration(**zero, bps_per_turn=0) == 0
    with pytest.raises(turnover.TurnoverCostMismatch, match="requires bps_per_turn 0, not 1$"):
        turnover.check_cost_declaration(**zero, bps_per_turn=1)
    assert turnover.check_cost_declaration(
        convention=HALF, basis=SIDE, quoted_bps=0.1, bps_per_turn=0.2
    )


@pytest.mark.parametrize("bad", [-1, float("nan"), float("inf"), True, "10"])
def test_bad_costs_are_refused(bad):
    with pytest.raises(ValueError, match="bps_per_turn must be"):
        turnover.check_cost_declaration(
            convention=HALF, basis=SIDE, quoted_bps=10, bps_per_turn=bad
        )
    with pytest.raises(ValueError, match="quoted_bps must be"):
        turnover.check_cost_declaration(
            convention=HALF, basis=SIDE, quoted_bps=bad, bps_per_turn=20
        )
