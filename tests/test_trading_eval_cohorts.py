"""Trading evaluation: decile gap, drawdown, IC stability and relative skill."""

from __future__ import annotations

import math
import sys
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-evaluation" / "src"),
)

from tessera_trading_evaluation import (  # noqa: E402
    EvaluationRefused,
    decile_gap,
    ic_stability,
    pairwise_relative_skill,
    relative_skill_table,
    traded_names_scores,
    worst_drawdown,
)


def _code(call, *args, **kwargs) -> str:
    with pytest.raises(EvaluationRefused) as error:
        call(*args, **kwargs)
    return error.value.code


def _day(names: int, date: str, slope: float) -> list[dict]:
    return [
        {"date": date, "instrument": f"N{i:02d}", "score": i, "forward_return": slope * i}
        for i in range(names)
    ]


def _points(*values):
    return [{"date": f"2024-01-{i + 1:02d}", "value": value} for i, value in enumerate(values)]


# -- decile gap ---------------------------------------------------------------------------


def test_the_decile_gap_by_hand():
    # 20 names: the top two average 18.5 slopes and the bottom two 0.5, a gap of 18.
    rows = _day(20, "2024-01-02", 0.001) + _day(20, "2024-01-03", -0.0005)
    result = decile_gap(rows)
    assert [point["gap"] for point in result["series"]] == pytest.approx([0.018, -0.009])
    assert result["series"][0]["top_mean"] == pytest.approx(0.0185)
    assert result["series"][0]["names_per_tenth"] == 2
    assert result["mean_gap"] == pytest.approx(0.0045)
    assert result["stdev_gap"] == pytest.approx(0.027 / math.sqrt(2))
    assert result["share_of_dates_positive"] == 0.5
    assert decile_gap(list(reversed(rows))) == result


def test_the_decile_gap_needs_ten_names_and_full_rows():
    assert decile_gap(_day(19, "2024-01-02", 0.001))["series"][0]["names_per_tenth"] == 1
    assert _code(decile_gap, _day(9, "2024-01-02", 0.001)) == "too_few_names"
    assert _code(decile_gap, []) == "rows_empty"
    rows = _day(10, "2024-01-02", 0.001)
    rows[4]["forward_return"] = None  # a middle name, which no tenth uses
    assert _code(decile_gap, rows) == "forward_return_missing"
    flat = [{**row, "score": 1} for row in _day(10, "2024-01-02", 0.001)]
    assert _code(decile_gap, flat) == "scores_constant"


# -- drawdown -----------------------------------------------------------------------------


def test_the_worst_drawdown_by_hand():
    # Equity 1.1, .88, .968, .7744, 1.1616: from 1.1 down to .7744.
    result = worst_drawdown(_points(0.1, -0.2, 0.1, -0.2, 0.5))
    assert result["worst_drawdown"] == pytest.approx(1 - 0.7744 / 1.1)
    assert (result["peak"], result["trough"]) == ("2024-01-01", "2024-01-04")
    curve = worst_drawdown([100, 120, 90, 130, 104], kind="equity")
    assert curve["worst_drawdown"] == pytest.approx(0.25)
    assert (curve["peak"], curve["trough"]) == (1, 2)


def test_a_loss_from_the_starting_capital_counts():
    result = worst_drawdown([-0.1, -0.1, 0.5])
    assert result["worst_drawdown"] == pytest.approx(0.19)
    assert (result["peak"], result["trough"]) == (None, 1)
    assert worst_drawdown([0.5, -1.0, 0.2])["worst_drawdown"] == 1.0


def test_drawdown_edges():
    rising = worst_drawdown([0.1, 0.0, 0.2])
    assert rising["worst_drawdown"] == 0.0 and rising["trough"] is None
    shuffled = list(reversed(_points(0.1, -0.2, 0.3)))
    assert worst_drawdown(shuffled) == worst_drawdown(_points(0.1, -0.2, 0.3))
    assert _code(worst_drawdown, []) == "series_empty"
    assert _code(worst_drawdown, None) == "series_invalid"
    assert _code(worst_drawdown, [-1.1]) == "value_invalid"
    assert _code(worst_drawdown, [1.0, 0.0], kind="equity") == "value_invalid"
    assert _code(worst_drawdown, [0.1], kind="log") == "parameter_invalid"
    assert _code(worst_drawdown, [0.1, *_points(0.1)]) == "series_invalid"
    assert _code(worst_drawdown, _points(0.1) * 2) == "duplicate_row"


# -- IC stability -------------------------------------------------------------------------


def test_ic_stability_by_hand():
    result = ic_stability([0.02, 0.04, -0.03, 0.05], window=2)
    assert result["mean_ic"] == pytest.approx(0.02)
    assert result["stdev_ic"] == pytest.approx(math.sqrt(0.0038 / 3))
    assert result["mean_over_stdev"] == pytest.approx(0.02 / math.sqrt(0.0038 / 3))
    assert result["share_positive"] == 0.75
    rolling = result["rolling"]
    assert rolling["windows"] == 3
    assert rolling["lowest_mean"] == pytest.approx(0.005)
    assert rolling["highest_mean"] == pytest.approx(0.03)
    assert rolling["latest_mean"] == pytest.approx(0.01)
    assert rolling["share_positive"] == 1.0


def test_ic_stability_edges():
    short = ic_stability([0.01, 0.02])
    assert short["rolling"] == {"window": 63, "status": "series_too_short"}
    assert ic_stability([0.5, 0.5])["mean_over_stdev"] is None
    assert _code(ic_stability, []) == "series_empty"
    assert _code(ic_stability, [0.1]) == "too_few_observations"
    assert _code(ic_stability, [0.1, 1.2]) == "value_invalid"
    assert _code(ic_stability, [0.1, None]) == "value_invalid"
    assert _code(ic_stability, [0.1, 0.2], window=0) == "parameter_invalid"


# -- relative skill -----------------------------------------------------------------------


def _losses(**days):
    """``d2={"A": 1.0}`` is a loss of 1 on name A on 2 January."""
    return [
        {"date": f"2024-01-{int(day[1:]):02d}", "instrument": name, "loss": loss}
        for day, names in days.items()
        for name, loss in names.items()
    ]


def test_only_the_common_support_counts():
    # a misses day 4, b joins on day 3 and never covers C.
    a = _losses(d2={"A": 90, "B": 90}, d3={"A": 1, "B": 3, "C": 90}, d5={"A": 4})
    b = _losses(d3={"A": 2, "B": 2}, d4={"A": 90}, d5={"A": 8, "B": 90})
    result = pairwise_relative_skill("a", a, "b", b)
    # Day 3: 2 against 2. Day 5: 4 against 8. Days count equally: 3 against 5.
    assert result["mean_loss_a"] == pytest.approx(3.0)
    assert result["mean_loss_b"] == pytest.approx(5.0)
    assert result["loss_ratio"] == pytest.approx(0.6)
    assert result["relative_skill"] == pytest.approx(0.4)
    assert result["support"] == {
        "common": {"days": 2, "instruments": 2, "pairs": 3},
        "a": {"days": 3, "instruments": 3, "pairs": 6},
        "b": {"days": 3, "instruments": 2, "pairs": 5},
    }
    back = pairwise_relative_skill("b", b, "a", a)
    assert back["loss_ratio"] == pytest.approx(1 / 0.6)


def test_pairwise_refusals_and_a_perfect_opponent():
    a, b = _losses(d2={"A": 1}), _losses(d3={"A": 1})
    assert _code(pairwise_relative_skill, "a", a, "b", b) == "no_common_support"
    assert _code(pairwise_relative_skill, "a", a, "a", a) == "parameter_invalid"
    assert _code(pairwise_relative_skill, "a", a, "b", []) == "rows_empty"
    assert _code(pairwise_relative_skill, "a", a, "b", _losses(d2={"A": -1})) == "value_invalid"
    assert _code(pairwise_relative_skill, "a", a, "b", _losses(d2={"A": None})) == "loss_missing"
    assert _code(pairwise_relative_skill, "a", a, "b", b + b) == "duplicate_row"
    perfect = pairwise_relative_skill("a", a, "b", _losses(d2={"A": 0}))
    assert perfect["loss_ratio"] is None and perfect["relative_skill"] is None
    tagged = [{**row, "evidence_class": "live"} for row in a]
    other = [{**row, "evidence_class": "replay"} for row in a]
    assert _code(pairwise_relative_skill, "a", tagged, "b", other) == "mixed_evidence_class"


def test_the_table_is_in_name_order_and_survives_an_empty_pair():
    rows = {
        "c": _losses(d9={"A": 1}),
        "b": _losses(d2={"A": 2}),
        "a": _losses(d2={"A": 1}),
    }
    result = relative_skill_table(rows)
    assert [(p["a"], p["b"], p["status"]) for p in result["pairs"]] == [
        ("a", "b", "compared"),
        ("a", "c", "no_common_support"),
        ("b", "c", "no_common_support"),
    ]
    assert result["pairs"][1]["support"]["common"]["pairs"] == 0
    assert relative_skill_table(dict(sorted(rows.items()))) == result
    assert _code(relative_skill_table, {"a": rows["a"]}) == "too_few_contestants"


def test_scores_on_the_names_actually_traded():
    losses = _losses(d2={"A": 1, "B": 3, "C": 8}, d3={"A": 6})
    traded = [
        {"date": "2024-01-02", "instrument": "A"},
        {"date": "2024-01-02", "instrument": "B"},
        {"date": "2024-01-03", "instrument": "A"},
        {"date": "2024-01-03", "instrument": "Z"},
    ]
    result = traded_names_scores("a", losses, traded)
    assert result["role"] == "secondary"
    assert result["mean_loss_traded"] == pytest.approx((2 + 6) / 2)
    assert result["mean_loss_all"] == pytest.approx((4 + 6) / 2)
    assert result["traded"]["pairs"] == 4 and result["traded_and_scored"]["pairs"] == 3
    assert result["traded_without_score"] == 1
    assert traded_names_scores("a", losses, traded[3:])["mean_loss_traded"] is None

    both = {"a": losses, "b": losses}
    table = relative_skill_table(both, {"a": traded})
    assert [score["contestant"] for score in table["traded_names"]["scores"]] == ["a"]
    assert _code(relative_skill_table, both, {"z": traded}) == "contestant_unknown"
    live = [{**row, "evidence_class": "live"} for row in losses]
    replayed = [{**row, "evidence_class": "replay"} for row in traded]
    assert _code(traded_names_scores, "a", live, replayed) == "mixed_evidence_class"
    mixed = {"a": live, "b": live}
    assert _code(relative_skill_table, mixed, {"a": replayed}) == "mixed_evidence_class"
