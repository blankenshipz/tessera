"""Trading evaluation: results at other transaction costs, break-even and liquidity scaling."""

from __future__ import annotations

import json
import math
import statistics
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for _name in (
    "tessera-trading",
    "tessera-trading-book",
    "tessera-trading-evaluation",
    "tessera-trading-forecast",
    "tessera-trading-historicaldata",
    "tessera-trading-panel",
    "tessera-trading-strategy",
):
    _src = str(ROOT / "packages" / _name / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from tessera_trading.turnover import TurnoverConvention  # noqa: E402
from tessera_trading_book import break_even_cost  # noqa: E402
from tessera_trading_evaluation import (  # noqa: E402
    DEFAULT_BPS_GRID,
    CostSettings,
    EvaluationRefused,
    LiquidityCostModel,
    break_even_bps,
    build_record,
    canonical_bytes,
    cost_sensitivity,
    evaluation_views,
    liquidity_scaled_sensitivity,
)
from tessera_trading_evaluation import cli as evaluation_cli  # noqa: E402
from tessera_trading_strategy import evaluation_adapter  # noqa: E402

GROSS = [0.010, -0.004, 0.006, 0.000]
TRADED = [2.0, 1.0, 0.5, 0.5]  # 12 bps of return over 4 units: break-even at 30 bps


def _code(call, *args, **options) -> str:
    with pytest.raises(EvaluationRefused) as error:
        call(*args, **options)
    return error.value.code


def _rows(days=3, **changes):
    """Four names; B trades a hundredth of what the others do."""
    names = {"A": (4, 0.02, 300), "B": (3, 0.01, 3), "C": (2, 0.0, 300), "D": (1, -0.01, 300)}
    return [
        {
            "date": f"2024-01-0{day}",
            "instrument": name,
            # The order turns round every day, so the book trades.
            "score": score if day % 2 else -score,
            "forward_return": move if day % 2 else -move,
            "market_cap": 100.0,
            "dollar_volume": volume,
            **changes,
        }
        for day in range(1, days + 1)
        for name, (score, move, volume) in names.items()
    ]


# -- the grid --------------------------------------------------------------------------------


def test_the_grid_by_hand():
    found = cost_sensitivity(GROSS, TRADED, periods_per_year=252)
    assert DEFAULT_BPS_GRID == (5.0, 10.0, 20.0)
    assert [point["bps"] for point in found["points"]] == [5.0, 10.0, 20.0]
    for point in found["points"]:
        net = [g - t * point["bps"] / 1e4 for g, t in zip(GROSS, TRADED, strict=True)]
        mean, ratio = statistics.fmean(net), statistics.fmean(net) / statistics.stdev(net)
        assert point["mean_net_active_return"] == pytest.approx(mean)
        assert point["annualized_net_active_return"] == pytest.approx(mean * 252)
        assert point["information_ratio"] == pytest.approx(ratio)
        assert point["annualized_information_ratio"] == pytest.approx(ratio * math.sqrt(252))
        compounded = math.prod(1 + value for value in net) - 1
        assert point["cumulative_net_active_return"] == pytest.approx(compounded)
        assert point["positive_edge"] is True
    assert found["mean_gross_active_return"] == pytest.approx(0.003)
    assert found["mean_traded"] == 1.0 and found["periods"] == 4
    assert found["positive_edge_at_every_cost"] is True
    assert "one-way" in found["cost_basis"]


def test_nothing_is_annualised_without_a_period_count():
    for point in cost_sensitivity(GROSS, TRADED)["points"]:
        assert point["annualized_net_active_return"] is None
        assert point["annualized_information_ratio"] is None


def test_the_edge_is_lost_above_the_break_even_cost():
    found = cost_sensitivity(GROSS, TRADED, bps_grid=(29, 31))
    assert found["break_even"] == {"status": "ok", "bps": pytest.approx(30.0)}
    assert [point["positive_edge"] for point in found["points"]] == [True, False]
    assert found["positive_edge_at_every_cost"] is False
    at = cost_sensitivity(GROSS, TRADED, bps_grid=[found["break_even"]["bps"]])["points"][0]
    assert at["mean_net_active_return"] == pytest.approx(0.0, abs=1e-15)


def test_break_even_agrees_with_the_books_per_side_cost():
    book = break_even_cost(GROSS, TRADED, TurnoverConvention.SUM_ABS)
    assert break_even_bps(GROSS, TRADED)["bps"] == pytest.approx(book.bps_per_side)
    halved = [traded / 2 for traded in TRADED]
    half_sum = break_even_cost(GROSS, halved, TurnoverConvention.HALF_SUM)
    assert half_sum.bps_per_side == pytest.approx(30.0)


@pytest.mark.parametrize(
    ("gross", "traded", "expected"),
    [
        ([0.0, 0.0], [1.0, 1.0], {"status": "ok", "bps": 0.0}),
        ([0.01, -0.02], [1.0, 1.0], {"status": "negative_gross", "bps": None}),
        ([0.01, 0.02], [0.0, 0.0], {"status": "no_turnover", "bps": None}),
        ([-0.01], [0.0], {"status": "no_turnover", "bps": None}),
        ([0.01], [5e-324], {"status": "no_turnover", "bps": None}),
    ],
)
def test_break_even_edge_cases_stay_in_json(gross, traded, expected):
    assert break_even_bps(gross, traded) == expected
    found = cost_sensitivity(gross, traded, periods_per_year=12)
    assert found["break_even"] == expected
    canonical_bytes(found)  # refuses NaN and infinity


def test_a_ratio_needs_variation():
    for gross in ([0.01], [0.01, 0.01, 0.01]):
        found = cost_sensitivity(gross, [0.1] * len(gross), periods_per_year=12)
        for point in found["points"]:
            assert point["information_ratio"] is point["annualized_information_ratio"] is None


def test_a_benchmark_makes_the_return_active():
    bench = [0.004, 0.0, 0.002, 0.0]
    found = cost_sensitivity(GROSS, TRADED, benchmark_returns=bench, bps_grid=(10,))
    (point,) = found["points"]
    assert found["benchmark"] is True
    assert found["break_even"]["bps"] == pytest.approx((0.012 - 0.006) / 4 * 1e4)
    assert point["mean_net_active_return"] == pytest.approx(0.0015 - 0.001)
    net = [g - t * 1e-3 for g, t in zip(GROSS, TRADED, strict=True)]
    excess = math.prod(1 + v for v in net) - math.prod(1 + v for v in bench)
    assert point["cumulative_net_active_return"] == pytest.approx(excess)


def test_a_total_loss_is_not_compounded_past():
    (point,) = cost_sensitivity([-0.999, 5.0], [2.0, 0.0], bps_grid=(20,))["points"]
    assert point["cumulative_net_active_return"] == -1.0


def test_dated_series_must_cover_the_same_days():
    days = ["2024-01-02", "2024-01-03"]
    gross = [{"date": day, "value": 0.01} for day in days]
    traded = [{"date": day, "value": 1.0} for day in reversed(days)]
    assert break_even_bps(gross, traded)["bps"] == pytest.approx(100.0)
    other = [{**traded[0], "date": "2024-01-04"}, traded[1]]
    assert _code(break_even_bps, gross, other) == "series_misaligned"
    assert _code(break_even_bps, GROSS, TRADED[:3]) == "series_misaligned"
    short = {"benchmark_returns": GROSS[:3]}
    assert _code(cost_sensitivity, GROSS, TRADED, **short) == "series_misaligned"
    pairs = [[(1.0, 1.0)]] * 4
    assert _code(liquidity_scaled_sensitivity, GROSS, pairs, **short) == "series_misaligned"
    assert _code(liquidity_scaled_sensitivity, GROSS, pairs[:3]) == "series_misaligned"


def test_bad_parameters_are_refused():
    for grid in ((), (10, 5), (5, 5), (-1,), (float("nan"),), (True,), "5", 5):
        assert _code(cost_sensitivity, GROSS, TRADED, bps_grid=grid) == "parameter_invalid"
        assert _code(CostSettings, bps_grid=grid) == "parameter_invalid"
    assert _code(cost_sensitivity, GROSS, TRADED, periods_per_year=0) == "parameter_invalid"
    assert _code(cost_sensitivity, GROSS, [-1.0] * 4) == "value_invalid"
    assert _code(cost_sensitivity, [1e308, 1e308], [0, 0]) == "value_invalid"
    for bad in (
        {"reference_dollar_volume": 0},
        {"exponent": -1},
        {"min_multiplier": 0},
        {"min_multiplier": 3, "max_multiplier": 2},
        {"tier_ratios": ()},
        {"tier_ratios": (0.1, 1.0)},
    ):
        assert _code(LiquidityCostModel, **bad) == "parameter_invalid"


# -- liquidity scaling -----------------------------------------------------------------------


def test_the_multiplier_grows_as_volume_falls_and_is_bounded():
    model = LiquidityCostModel()
    assert model.multiplier(100, 100) == 1.0
    assert model.multiplier(1e9, 100) == 1.0  # never below the flat cost
    assert model.multiplier(25, 100) == pytest.approx(2.0)
    assert model.multiplier(0.001, 100) == 10.0
    assert model.multiplier(0, 100) == model.multiplier(0, 0) == 10.0
    assert model.multiplier(5, 0) == 1.0
    assert model.multiplier(5e-324, 1.7e308) == 10.0
    assert LiquidityCostModel(min_multiplier=0.5).multiplier(1600, 100) == 0.5
    assert LiquidityCostModel(exponent=0).multiplier(1, 100) == 1.0


def test_scaled_costs_by_hand():
    # Reference 100: the first name pays 1x, the second 2x, the third the cap of 10x.
    trades = [[(1.0, 100.0), (0.5, 25.0)], [(0.5, 0.0), (0.0, 1.0)]]
    model = LiquidityCostModel(reference_dollar_volume=100)
    found = liquidity_scaled_sensitivity([0.02, 0.01], trades, model=model, bps_grid=(10,))
    (point,) = found["points"]
    assert point["effective_bps"] == pytest.approx(10 * (1 + 1 + 5) / 2)
    assert point["mean_net_active_return"] == pytest.approx((0.03 - 7 * 1e-3) / 2)
    assert found["break_even"]["bps"] == pytest.approx(0.03 / 7 * 1e4)
    tiers = found["tiers"]
    assert [(t["tier"], t["min_ratio"], t["max_ratio"]) for t in tiers] == [
        (1, 1.0, None),
        (2, 0.1, 1.0),
        (3, 0.0, 0.1),
    ]
    assert [t["share_of_traded"] for t in tiers] == pytest.approx([0.5, 0.25, 0.25])
    assert [t["points"][0]["effective_bps"] for t in tiers] == pytest.approx([10, 20, 100])
    costs = math.fsum(t["points"][0]["mean_cost"] for t in tiers)
    assert costs == pytest.approx(0.015 - point["mean_net_active_return"])
    assert found["parameters"]["reference"] == "fixed"


def test_no_trades_and_no_volume_stay_in_json():
    quiet = liquidity_scaled_sensitivity([0.01, 0.01], [[], []])
    assert quiet["break_even"]["status"] == "no_turnover"
    assert quiet["points"][0]["effective_bps"] is None
    assert quiet["tiers"][0]["share_of_traded"] is None
    dead = liquidity_scaled_sensitivity([0.01], [[(1.0, 0.0)]], bps_grid=(5,))
    assert dead["points"][0]["effective_bps"] == 50.0
    for found in (quiet, dead):
        canonical_bytes(found)
    assert _code(liquidity_scaled_sensitivity, [0.01], [[(1.0, -1.0)]]) == "value_invalid"
    assert _code(liquidity_scaled_sensitivity, [0.01], [[1.0]]) == "rows_invalid"


# -- in the views ----------------------------------------------------------------------------


def test_each_view_reports_its_costs_beside_unchanged_numbers():
    section = evaluation_views(_rows(), quantile=0.5)
    for view in section["views"]:
        found = view["cost_sensitivity"]
        ten = found["points"][1]
        # The view's own 10 bps numbers, to the last bit.
        assert ten["mean_net_active_return"] == view["mean_net_return"]
        assert ten["cumulative_net_active_return"] == view["cumulative_net_return"]
        assert found["mean_traded"] == view["mean_traded"]
        ratio = view["mean_net_return"] / view["stdev_net_return"]
        assert ten["information_ratio"] == pytest.approx(ratio)
    first, _, liquid = (view["cost_sensitivity"] for view in section["views"])
    # B is thin: it costs ten times the flat 10 bps, in the views that hold it.
    scaled = first["liquidity_scaled"]
    assert scaled["points"][1]["effective_bps"] > 10
    assert scaled["tiers"][2]["points"][1]["effective_bps"] == pytest.approx(100.0)
    assert scaled["break_even"]["bps"] < first["break_even"]["bps"]
    assert liquid["liquidity_scaled"]["points"][1]["effective_bps"] == pytest.approx(10.0)
    record = build_record({"views": section}, evidence_class="replay")
    assert json.loads(canonical_bytes(record))["views"]["views"][0]["cost_sensitivity"]


def test_a_name_that_leaves_the_view_is_charged_at_its_last_volume():
    gone = [row for row in _rows(2) if (row["date"], row["instrument"]) != ("2024-01-02", "B")]
    first = evaluation_views(gone, quantile=0.5)["views"][0]["cost_sensitivity"]
    thin = first["liquidity_scaled"]["tiers"][2]
    assert thin["mean_traded"] > 0 and thin["points"][0]["effective_bps"] == pytest.approx(50.0)


def test_settings_change_only_the_cost_report():
    settings = CostSettings((1, 50), 252, LiquidityCostModel(reference_dollar_volume=3))
    plain = evaluation_views(_rows(), quantile=0.5)
    changed = evaluation_views(_rows(), quantile=0.5, costs=settings)
    found = changed["views"][0]["cost_sensitivity"]
    assert [point["bps"] for point in found["points"]] == [1.0, 50.0]
    assert found["points"][0]["annualized_net_active_return"] is not None
    assert found["liquidity_scaled"]["points"][0]["effective_bps"] == pytest.approx(1.0)
    for section in (plain, changed):
        for view in section["views"]:
            del view["cost_sensitivity"]
    assert plain == changed


def test_the_command_reads_cost_settings():
    costs = {"bps_grid": [3], "periods_per_year": 12, "liquidity": {"max_multiplier": 2}}
    payload = {"evidence_class": "replay", "rows": _rows(), "quantile": 0.5, "costs": costs}
    view = evaluation_cli.evaluate("views", payload)["record"]["views"]["views"][0]
    found = view["cost_sensitivity"]
    assert found["points"][0]["bps"] == 3.0 and found["periods_per_year"] == 12.0
    assert found["liquidity_scaled"]["parameters"]["max_multiplier"] == 2.0
    for bad in ({"grid": [3]}, {"liquidity": {"cap": 2}}, [3]):
        assert _code(evaluation_cli.evaluate, "views", {**payload, "costs": bad}) == "input_invalid"


def test_the_strategy_adapter_passes_the_settings_on():
    table = evaluation_adapter.EvaluationRows(tuple(_rows()), ())
    plain = evaluation_adapter.dollar_volume_views(table, quantile=0.5)["views"][0]
    assert len(plain["cost_sensitivity"]["points"]) == 3
    costs = CostSettings(bps_grid=(7,))
    found = evaluation_adapter.dollar_volume_views(table, quantile=0.5, costs=costs)["views"][0]
    assert [point["bps"] for point in found["cost_sensitivity"]["points"]] == [7.0]
