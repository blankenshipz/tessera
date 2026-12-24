"""The do-nothing book: the floor a planner is compared with (tessera-trading-book)."""

from __future__ import annotations

import dataclasses
import math
import statistics
import sys
from pathlib import Path

import pytest
from trading_package import trading

trading()
_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-book" / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import tessera_trading_book as book  # noqa: E402

D1, D2, D3 = "2026-01-05", "2026-01-06", "2026-01-07"
MARKET = [
    book.MarketPeriod(D1),
    book.MarketPeriod(D2, {"A": 0.10, "B": -0.10}),
    book.MarketPeriod(D3, {"A": 0.0, "B": 0.20}),
]


def _run(benchmark=None, market=MARKET, **options):
    options.setdefault("cost_bps_per_side", 10)
    return book.run_do_nothing(benchmark or {"A": 0.6, "B": 0.4}, market, **options)


def test_the_benchmark_is_dollar_volume_weights_over_traded_names():
    assert book.benchmark_weights({"A": 3e6, "B": 1e6, "C": 0.0}) == {"A": 0.75, "B": 0.25}


def test_it_buys_once_then_holds_the_drifting_benchmark():
    result = _run()
    # NAV before cost: 0.66 + 0.36 = 1.02, then 0.66 + 0.432 = 1.092.
    assert result.periods == (D1, D2, D3)
    assert result.weights[0] == {"A": 0.6, "B": 0.4}
    assert result.weights[1] == pytest.approx({"A": 0.66 / 1.02, "B": 0.36 / 1.02})
    assert result.weights[2] == pytest.approx({"A": 0.66 / 1.092, "B": 0.432 / 1.092})
    assert result.gross_returns == pytest.approx((0.0, 0.02, 1.092 / 1.02 - 1))


@pytest.mark.parametrize(("convention", "built"), [("half_sum", 0.5), ("sum_abs", 1.0)])
def test_only_building_the_book_trades_and_costs(convention, built):
    result = _run(convention=convention)
    assert [(leg.buys, leg.sells) for leg in result.legs] == [(1.0, 0.0), (0.0, 0.0), (0.0, 0.0)]
    assert result.turnover == (built, 0.0, 0.0)
    assert result.costs == pytest.approx((0.001, 0.0, 0.0))  # the same on either convention
    assert result.net_returns == pytest.approx((-0.001, 0.02, 1.092 / 1.02 - 1))
    assert all(
        book.legs_agree(turned, leg.buys, leg.sells, convention)
        for turned, leg in zip(result.turnover, result.legs, strict=True)
    )


def test_summary_metrics():
    result = _run()
    metrics, net = result.metrics, result.net_returns
    assert metrics.periods == 3
    assert metrics.cumulative_net_return == pytest.approx(0.999 * 1.092 - 1)
    assert metrics.mean_gross_return == pytest.approx(statistics.fmean(result.gross_returns))
    assert metrics.mean_net_return == pytest.approx(statistics.fmean(net))
    assert metrics.net_volatility == pytest.approx(statistics.stdev(net))
    assert metrics.return_ratio == pytest.approx(statistics.fmean(net) / statistics.stdev(net))
    assert metrics.max_drawdown == pytest.approx(0.001)
    assert metrics.mean_turnover == pytest.approx(0.5 / 3)
    assert metrics.total_cost == pytest.approx(0.001)

    falling = book.book_metrics([0.1, -0.2, -0.1, 0.5], [0.0] * 4, [0.0] * 4)
    assert falling.max_drawdown == pytest.approx(1 - 0.8 * 0.9)
    single = _run(market=MARKET[:1]).metrics
    assert single.net_volatility is None and single.return_ratio is None
    with pytest.raises(ValueError):
        book.book_metrics([0.1], [], [0.0])


def test_a_delisted_name_is_paid_out_to_cash_and_not_reinvested():
    market = [
        MARKET[0],
        book.MarketPeriod(D2, {"A": 0.0, "B": -0.5}, delisted=["B"]),
        book.MarketPeriod(D3, {"A": 0.1}),
    ]
    result = _run(market=market)
    assert result.gross_returns[1] == pytest.approx(-0.2)
    assert result.weights[1] == pytest.approx({"A": 0.6 / 0.8})  # B's 0.2 sits in cash
    assert result.gross_returns[2] == pytest.approx(0.075)
    assert result.turnover[1:] == (0.0, 0.0)


def test_it_is_deterministic_and_immutable():
    first = _run()
    again = _run({"B": 0.4, "A": 0.6}, [
        dataclasses.replace(step, returns=dict(reversed(step.returns.items()))) for step in MARKET
    ])  # fmt: skip
    assert first == again and first.result_digest() == again.result_digest()
    assert len(first.result_digest()) == 64
    assert _run(cost_bps_per_side=11).result_digest() != first.result_digest()
    with pytest.raises(dataclasses.FrozenInstanceError):
        first.metrics = None
    with pytest.raises(TypeError):
        first.weights[0]["A"] = 1.0


def test_bad_input_is_refused():
    with pytest.raises(TypeError):
        book.run_do_nothing({"A": 1.0}, MARKET)  # the cost has no default
    for benchmark, market in [
        ({"A": 1.0}, []),
        ({"A": 1.0}, [MARKET[1], MARKET[0]]),
        ({"A": 0.7, "B": 0.7}, MARKET),
        ({"A": -0.5}, MARKET),
        ({"C": 1.0}, MARKET),  # held without a return
    ]:
        with pytest.raises(ValueError):
            book.run_do_nothing(benchmark, market, cost_bps_per_side=10)


VOLUME = dict.fromkeys("ABCD", 1e6)
PRICES = [
    dict.fromkeys("ABCD", 10.0),
    {"A": 11.0, "B": 11.0, "C": 9.0, "D": 9.0},
    {"A": 12.1, "B": 12.1, "C": 8.1, "D": 8.1},
]


def _against_floor(scores):
    """The rank-buffer book and the do-nothing book on one price tape at one cost."""
    market = book.MarketInputs(dollar_volume=VOLUME)
    tape = [
        book.ReplayPeriod(period, prices, market, scores)
        for period, prices in zip((D1, D2, D3), PRICES, strict=True)
    ]
    config = book.PlannerConfig(cost_bps_per_side=10)
    planned = book.replay_book(tape, config, book.BookLimits())
    floor = book.run_do_nothing(
        book.benchmark_weights(VOLUME), book.market_periods(tape), cost_bps_per_side=10
    )
    return planned, floor, book.compare_to_floor(planned.net_returns, floor.net_returns)


def test_it_is_the_floor_for_the_rank_buffer_planner():
    planned, floor, good = _against_floor({"A": 4.0, "B": 3.0, "C": 2.0, "D": 1.0})
    assert tuple(r.period for r in planned.records) == floor.periods
    assert planned.weights[0] == {"A": 0.5, "B": 0.5}
    assert floor.weights[0] == dict.fromkeys("ABCD", 0.25)
    # Both pay the same to build, so the first period does not separate them.
    assert planned.net_returns[0] == floor.net_returns[0] == pytest.approx(-0.001)
    assert planned.net_returns == pytest.approx((-0.001, 0.1, 0.1))
    assert floor.net_returns == pytest.approx((-0.001, 0.0, 0.01))
    assert good.excess_net_returns == pytest.approx((0.0, 0.1, 0.09))
    assert good.mean_excess == pytest.approx(0.19 / 3)
    assert good.cumulative_excess == pytest.approx(0.999 * (1.21 - 1.01))
    assert good.cumulative_excess == pytest.approx(
        planned.metrics.cumulative_net_return - floor.metrics.cumulative_net_return
    )
    assert good.above_floor

    _, same_floor, bad = _against_floor({"A": 1.0, "B": 2.0, "C": 3.0, "D": 4.0})
    assert same_floor == floor  # the floor does not depend on the forecasts
    assert not bad.above_floor and bad.cumulative_excess < 0.0


def test_the_floor_compared_with_itself_is_not_above_the_floor():
    net = _run().net_returns
    same = book.compare_to_floor(net, net)
    assert same.mean_excess == same.cumulative_excess == 0.0 and not same.above_floor
    assert math.fsum(same.excess_net_returns) == 0.0
    for other in (net[:2], ()):
        with pytest.raises(ValueError, match="same periods"):
            book.compare_to_floor(net, other)
