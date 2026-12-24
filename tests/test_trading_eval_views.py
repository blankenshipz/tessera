"""Trading evaluation: the three views, their fixed order, their weights and their costs."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-evaluation" / "src"),
)

from tessera_trading_evaluation import (  # noqa: E402
    REPORT_ORDER,
    EvaluationRefused,
    check_report_order,
    evaluation_views,
    strategy_from_view,
)

# instrument: (score, forward_return, market_cap, dollar_volume)
FOUR = {
    "A": (4, 0.10, 300, 50),
    "B": (3, 0.00, 100, 1),
    "C": (2, 0.05, 100, 40),
    "D": (1, -0.05, 300, 30),
}


def _rows(names=FOUR, date="2024-01-02", **extra):
    return [
        {
            "date": date,
            "instrument": name,
            "score": score,
            "forward_return": earned,
            "market_cap": cap,
            "dollar_volume": volume,
            **extra,
        }
        for name, (score, earned, cap, volume) in names.items()
    ]


def _code(call, *args, **kwargs) -> str:
    with pytest.raises(EvaluationRefused) as error:
        call(*args, **kwargs)
    assert str(error.value).startswith(f"{error.value.code}: ")
    return error.value.code


def _wide(count: int) -> dict[str, tuple]:
    """``count`` names, largest first, with scores and returns unrelated to size."""
    return {
        f"N{i:04d}": ((i * 7919) % 1009, ((i * 31) % 17 - 8) / 100, 10_000 - i, 1_000 + i * 13 % 97)
        for i in range(count)
    }


def test_the_report_order_is_the_pdfs():
    assert REPORT_ORDER == (
        "value_weighted_top500_net_10bps",
        "equal_weighted",
        "without_least_liquid_third",
    )
    result = evaluation_views(_rows(), quantile=0.5)
    assert [view["view"] for view in result["views"]] == list(REPORT_ORDER)
    assert [view["position"] for view in result["views"]] == [1, 2, 3]
    assert result["report_order"] == list(REPORT_ORDER)


def test_a_report_cannot_reorder_omit_repeat_or_add_views():
    views = evaluation_views(_rows(), quantile=0.5)["views"]
    check_report_order(views)
    first, second, third = views
    assert _code(check_report_order, [second, first, third]) == "report_order_violated"
    assert _code(check_report_order, [first, third, second]) == "report_order_violated"
    assert _code(check_report_order, [*views, first]) == "report_order_violated"
    assert _code(check_report_order, [*views, {"view": "mine"}]) == "report_order_violated"
    assert _code(check_report_order, [second, third]) == "report_view_missing"
    assert _code(check_report_order, [first]) == "report_view_missing"
    assert _code(check_report_order, []) == "report_view_missing"
    assert _code(check_report_order, None) == "report_view_missing"


def test_value_equal_and_liquid_views_by_hand():
    value, equal, liquid = evaluation_views(_rows(), quantile=0.5)["views"]
    # Long A .75 and B .25, short D .75 and C .25: .075 - (-.0375 + .0125).
    assert value["mean_gross_return"] == pytest.approx(0.10)
    # Long A and B at .5, short C and D at .5: .05 - 0.
    assert equal["mean_gross_return"] == pytest.approx(0.05)
    # B is the least liquid of four: one of three names a leg is left, A against D.
    assert liquid["mean_gross_return"] == pytest.approx(0.15)
    assert (liquid["series"][0]["names"], liquid["series"][0]["names_per_leg"]) == (3, 1)
    # Building a book of gross 2 costs 2 x 10 bps.
    for view in (value, equal, liquid):
        assert view["cost_bps"] == 10.0
        assert view["series"][0]["traded"] == pytest.approx(2.0)
        assert view["mean_net_return"] == pytest.approx(view["mean_gross_return"] - 0.002)
        assert view["stdev_net_return"] is None


def test_later_costs_are_on_what_is_traded_against_drifted_weights():
    rows = _rows() + _rows(date="2024-01-03")
    value = evaluation_views(rows, quantile=0.5)["views"][0]
    # A .75 -> .75, B .25 -> .25/1.1, C -.25 -> -.2625/1.1, D -.75 -> -.7125/1.1.
    traded = (0.25 - 0.25 / 1.1) + (0.2625 / 1.1 - 0.25) * -1 + (0.75 - 0.7125 / 1.1)
    second = value["series"][1]
    assert traded == pytest.approx(0.15 / 1.1)
    assert second["traded"] == pytest.approx(traded)
    assert second["net_return"] == pytest.approx(0.10 - traded * 0.001)
    assert value["cumulative_net_return"] == pytest.approx(1.098 * (1.1 - traded * 0.001) - 1)


def test_only_the_500_largest_names_count():
    big = _wide(500)
    small = {f"S{i}": (5_000 + i, 0.9, 1 + i, 10_000_000) for i in range(10)}
    alone = evaluation_views(_rows(big))
    crowded = evaluation_views(_rows({**small, **big}))
    assert crowded["views"] == alone["views"]
    assert crowded["views"][0]["series"][0]["names"] == 500
    assert crowded["views"][0]["series"][0]["names_per_leg"] == 50
    assert crowded["dates_below_top_names"] == 0
    # The third is dropped from the 500, not from the whole market.
    assert crowded["views"][2]["series"][0]["names"] == 500 - 166


def test_fewer_than_500_names_is_visible():
    assert evaluation_views(_rows(), quantile=0.5)["dates_below_top_names"] == 1


def test_the_least_liquid_third_cannot_affect_the_last_view():
    names = _wide(30)
    ranked = sorted(names, key=lambda n: (names[n][3], n))
    changed = dict(names)
    for name in ranked[:10]:
        score, _, cap, volume = names[name]
        changed[name] = (score, 0.5, cap, volume)
    before = evaluation_views(_rows(names), quantile=0.3)["views"]
    after = evaluation_views(_rows(changed), quantile=0.3)["views"]
    assert after[2] == before[2]
    assert after[0] != before[0]


def test_the_quantile_is_read_exactly():
    # 0.29 x 100 is 28.999... in floating point.
    view = evaluation_views(_rows(_wide(100)), quantile=0.29)["views"][0]
    assert view["series"][0]["names_per_leg"] == 29


@pytest.mark.parametrize("key", ["market_cap", "dollar_volume", "score", "forward_return"])
@pytest.mark.parametrize("absent", [True, False])
def test_a_missing_input_is_refused(key, absent):
    rows = _rows()
    if absent:
        del rows[2][key]
    else:
        rows[2][key] = None
    assert _code(evaluation_views, rows, quantile=0.5) == f"{key}_missing"


def test_bad_inputs_are_refused():
    def changed(**fields):
        rows = _rows()
        rows[0].update(fields)
        return rows

    def code(rows, quantile=0.5):
        return _code(evaluation_views, rows, quantile=quantile)

    assert code([]) == "rows_empty"
    assert code({"rows": []}) == "rows_invalid"
    assert code([1]) == "rows_invalid"
    assert code(_rows() + _rows()) == "duplicate_row"
    assert code(changed(market_cap=0)) == "value_invalid"
    assert code(changed(market_cap=float("nan"))) == "value_invalid"
    assert code(changed(market_cap=10**400)) == "value_invalid"
    assert code(changed(score=-(10**400))) == "value_invalid"
    assert code(changed(score=True)) == "value_invalid"
    assert code(changed(dollar_volume=-1)) == "value_invalid"
    assert code(changed(forward_return=-1.01)) == "value_invalid"
    assert code(changed(date="2024-02-30")) == "date_invalid"
    assert code(_rows(), quantile=0.1) == "too_few_names"
    assert code(_rows(), quantile=0.6) == "parameter_invalid"
    assert code(_rows(), quantile=0) == "parameter_invalid"
    assert code([{**row, "score": 1} for row in _rows()]) == "scores_constant"
    assert code(_rows({k: FOUR[k] for k in "AD"})) == "too_few_names"
    ruin = {**FOUR, "C": (2, 9.0, 100, 40), "D": (1, 9.0, 300, 30)}
    assert code(_rows(ruin)) == "portfolio_wiped_out"


def test_ties_across_a_leg_boundary_are_reported_and_deterministic():
    tied = {**FOUR, "B": (2, 0.0, 100, 1)}
    result = evaluation_views(_rows(tied), quantile=0.5)
    assert result["views"][0]["dates_with_tied_boundary"] == 1
    assert evaluation_views(list(reversed(_rows(tied))), quantile=0.5) == result
    assert evaluation_views(_rows(), quantile=0.5)["views"][0]["dates_with_tied_boundary"] == 0


def test_ties_at_the_500_name_boundary_are_counted():
    def ties(names):
        return evaluation_views(_rows(names))["dates_with_tied_cap_boundary"]

    names = _wide(501)  # caps fall by 1 a name, so N0499 is the last one in
    assert ties(names) == 0
    score, earned, _, volume = names["N0500"]
    assert ties({**names, "N0500": (score, earned, names["N0499"][2], volume)}) == 1
    # A tie inside the 500 decides nothing, and neither does one with nobody left out.
    score, earned, _, volume = names["N0499"]
    assert ties({**names, "N0499": (score, earned, names["N0498"][2], volume)}) == 0
    assert ties({name: (*row[:2], 100, row[3]) for name, row in _wide(500).items()}) == 0


def test_ties_at_the_liquidity_boundary_are_counted():
    def ties(rows):
        return evaluation_views(rows, quantile=0.5)["dates_with_tied_liquidity_boundary"]

    # One of four names is dropped: B (1), and the next least liquid is D (30).
    assert ties(_rows()) == 0
    tied = {**FOUR, "B": (3, 0.00, 100, 30)}
    assert ties(_rows(tied)) == 1
    assert ties(_rows(tied) + _rows(date="2024-01-03")) == 1
    assert ties(_rows({**FOUR, "C": (2, 0.05, 100, 30)})) == 0  # C and D, both kept


def test_a_row_known_after_its_decision_is_refused():
    times = {"known_at": "2024-01-02T21:00:00Z", "decision_time": "2024-01-02T22:00:00Z"}
    rows = _rows(**times)
    assert evaluation_views(rows, quantile=0.5)["point_in_time_checked"] is True
    assert evaluation_views(_rows(), quantile=0.5)["point_in_time_checked"] is False
    rows[1]["known_at"] = "2024-01-02T22:00:01Z"
    assert _code(evaluation_views, rows, quantile=0.5) == "not_point_in_time"
    rows[1]["known_at"] = "2024-01-02T21:00:00"
    assert _code(evaluation_views, rows, quantile=0.5) == "time_invalid"


def test_return_dates_are_carried_to_the_controls():
    rows = _rows(return_date="2024-01-03") + _rows(date="2024-01-03", return_date="2024-01-04")
    result = evaluation_views(rows, quantile=0.5)
    strategy = strategy_from_view(result)
    assert [row["date"] for row in strategy] == ["2024-01-03", "2024-01-04"]
    assert strategy[0]["value"] == pytest.approx(0.098)

    undated = evaluation_views(_rows(), quantile=0.5)
    assert _code(strategy_from_view, undated) == "return_date_missing"
    assert _code(strategy_from_view, result, "mine") == "parameter_invalid"
    early = _rows(return_date="2024-01-01")
    assert _code(evaluation_views, early, quantile=0.5) == "return_date_invalid"
    repeated = _rows(return_date="2024-01-04") + _rows(date="2024-01-03", return_date="2024-01-04")
    assert _code(evaluation_views, repeated, quantile=0.5) == "return_date_invalid"


def test_rows_of_several_evidence_classes_are_not_pooled():
    rows = _rows(evidence_class="replay")
    assert evaluation_views(rows, quantile=0.5)["evidence_class"] == "replay"
    rows[0]["evidence_class"] = "live"
    assert _code(evaluation_views, rows, quantile=0.5) == "mixed_evidence_class"
    del rows[0]["evidence_class"]
    assert _code(evaluation_views, rows, quantile=0.5) == "evidence_class_missing"
