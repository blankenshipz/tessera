"""Honest scoring harness (ADR 0201)."""

from __future__ import annotations

import pytest

from tessera_control.scoring_harness import (
    MIXED_EVIDENCE,
    CostModel,
    MemoryDatedRows,
    PeriodReturn,
    ScoringRefused,
    cut_as_of,
    honesty_battery,
    kill_nonpositive_net_sharpe,
    long_top_half,
    pool_results,
    revised_view,
    score_period_returns,
)
from tessera_stats.sharpe import moments_from_returns

TEN_BPS = CostModel(bps_per_turn=10.0)


def test_cost_model_nets_turnover_at_the_stated_bps():
    cost = TEN_BPS
    assert cost.bps_per_turn == 10.0
    assert cost.cost(1.0) == pytest.approx(0.001)
    assert cost.net_return(0.01, 1.0) == pytest.approx(0.009)
    assert cost.net_return(0.0005, 1.0) == pytest.approx(-0.0005)


def test_kill_rule_fires_when_net_sharpe_is_not_positive():
    assert kill_nonpositive_net_sharpe(0.0) is True
    assert kill_nonpositive_net_sharpe(-0.1) is True
    assert kill_nonpositive_net_sharpe(0.1) is False
    # A constant positive series still has undefined / non-finite Sharpe if std is 0,
    # but our moment helper requires variation; the kill on a computed <= 0 is enough.


def test_score_applies_cost_tags_evidence_and_builds_a_block_bootstrap_interval():
    periods = [
        PeriodReturn(period="d1", gross_return=0.02, turnover=0.2),
        PeriodReturn(period="d2", gross_return=0.015, turnover=0.1),
        PeriodReturn(period="d3", gross_return=0.01, turnover=0.1),
        PeriodReturn(period="d4", gross_return=0.012, turnover=0.05),
        PeriodReturn(period="d5", gross_return=0.008, turnover=0.05),
        PeriodReturn(period="d6", gross_return=0.011, turnover=0.1),
        PeriodReturn(period="d7", gross_return=0.009, turnover=0.1),
        PeriodReturn(period="d8", gross_return=0.014, turnover=0.1),
    ]
    result = score_period_returns(
        periods,
        cost_model=CostModel(bps_per_turn=10.0),
        evidence_class="replay",
        n_trials=3,
        n_resamples=200,
        seed=7,
        periods_per_year=100,
    )
    assert result.evidence_class == "replay"
    assert result.role == "gate"
    assert result.periods_per_year == 100
    expected_net = (
        0.02 - 0.2 * 0.001,
        0.015 - 0.1 * 0.001,
        0.01 - 0.1 * 0.001,
        0.012 - 0.05 * 0.001,
        0.008 - 0.05 * 0.001,
        0.011 - 0.1 * 0.001,
        0.009 - 0.1 * 0.001,
        0.014 - 0.1 * 0.001,
    )
    assert result.net_returns == pytest.approx(expected_net)
    per_period = moments_from_returns(result.net_returns).sharpe
    assert result.net_sharpe == pytest.approx(per_period * 10.0)  # sqrt(100): annualised
    assert sum(result.net_returns) < sum(result.gross_returns)
    assert result.kill.fired is False
    assert result.kill.cost_bps == 10.0
    assert result.interval.low <= result.net_sharpe <= result.interval.high
    assert result.interval.method == "moving_block"
    assert result.deflated is not None
    assert result.deflated.n_trials == 3


def test_zero_mean_series_is_killed_and_its_interval_includes_zero():
    # Alternating values: mean ~ 0, Sharpe ~ 0.
    periods = [
        PeriodReturn(period=str(i), gross_return=0.01 if i % 2 == 0 else -0.01, turnover=0.0)
        for i in range(40)
    ]
    result = score_period_returns(periods, cost_model=TEN_BPS, n_resamples=300, seed=3)
    assert result.net_sharpe == pytest.approx(0.0, abs=1e-12)
    assert result.kill.fired is True
    assert result.interval.low <= 0.0 <= result.interval.high


def test_results_of_different_evidence_classes_cannot_be_pooled():
    periods = [
        PeriodReturn(period="a", gross_return=0.01, turnover=0.0),
        PeriodReturn(period="b", gross_return=0.012, turnover=0.0),
        PeriodReturn(period="c", gross_return=0.011, turnover=0.0),
    ]
    live = score_period_returns(periods, cost_model=TEN_BPS, evidence_class="live", n_resamples=20)
    replay = score_period_returns(
        periods, cost_model=TEN_BPS, evidence_class="replay", n_resamples=20
    )
    with pytest.raises(ScoringRefused) as refused:
        pool_results([live, replay])
    assert refused.value.code == MIXED_EVIDENCE
    assert pool_results([live, live]) == (live, live)


def test_dated_row_cut_hides_later_corrections_and_revised_view_shows_them():
    rows = [
        {
            "entity": "A",
            "field": "px",
            "event_time": "2026-01-02T00:00:00Z",
            "known_at": "2026-01-02T21:00:00Z",
            "value": 10.0,
            "release": 1,
        },
        {
            "entity": "A",
            "field": "px",
            "event_time": "2026-01-02T00:00:00Z",
            "known_at": "2026-01-05T12:00:00Z",
            "value": 12.0,
            "release": 2,
        },
        {
            "entity": "B",
            "field": "px",
            "event_time": "2026-01-02T00:00:00Z",
            "known_at": "2026-01-02T21:00:00Z",
            "value": 5.0,
            "release": 1,
        },
    ]
    replay = cut_as_of(rows, "2026-01-03T00:00:00Z")
    assert [(row.entity, row.value) for row in replay] == [("A", 10.0), ("B", 5.0)]
    revised = revised_view(rows)
    assert [(row.entity, row.value) for row in revised] == [("A", 12.0), ("B", 5.0)]
    source = MemoryDatedRows.from_rows(rows)
    assert [row.value for row in source.cut("2026-01-03T00:00:00Z")] == [10.0, 5.0]
    assert [row.value for row in source.revised()] == [12.0, 5.0]


def test_a_retraction_known_as_of_the_cut_drops_the_key():
    rows = [
        {
            "entity": "A",
            "field": "px",
            "event_time": "2026-01-02T00:00:00Z",
            "known_at": "2026-01-02T21:00:00Z",
            "value": 10.0,
            "release": 1,
        },
        {
            "entity": "A",
            "field": "px",
            "event_time": "2026-01-02T00:00:00Z",
            "known_at": "2026-01-03T12:00:00Z",
            "value": None,
            "release": 2,
            "retracted": True,
        },
    ]
    assert cut_as_of(rows, "2026-01-03T00:00:00Z")[0].value == 10.0
    assert cut_as_of(rows, "2026-01-04T00:00:00Z") == []


def test_honesty_battery_recovers_a_planted_signal_and_does_not_invent_one():
    battery = honesty_battery(
        cost_model=TEN_BPS, n_periods=180, n_names=30, seed=21, n_resamples=200
    )
    planted = battery["planted"]
    null = battery["random_label"]
    trivial = battery["trivial_rule"]
    assert planted.detects_edge is True
    assert planted.kill.fired is False
    assert planted.interval.low > 0.0
    assert planted.net_sharpe > null.net_sharpe
    assert planted.net_sharpe > trivial.net_sharpe
    assert null.detects_edge is False
    assert trivial.detects_edge is False
    # A no-skill rule on zero-mean names should not pass the 10 bps kill rule
    # with a confidence interval that sits entirely above zero.
    assert null.interval.low <= 0.0
    assert trivial.interval.low <= 0.0


def test_long_top_half_is_equal_weighted():
    from tessera_control.scoring_harness import NameObservation

    rows = [
        NameObservation(name="a", score=3, realized_return=0.0),
        NameObservation(name="b", score=2, realized_return=0.0),
        NameObservation(name="c", score=1, realized_return=0.0),
        NameObservation(name="d", score=0, realized_return=0.0),
    ]
    assert long_top_half(rows) == {"a": 0.5, "b": 0.5}


def test_trading_scoring_module_ships_no_cost_or_kill_constants():
    pytest.importorskip("tessera_trading", reason="the optional Trading distribution")
    import tessera_trading.scoring as scoring

    assert set(scoring.__all__) == {"CostModel", "kill_nonpositive_net_sharpe"}
    assert not [name for name in dir(scoring) if "BPS" in name or "BASELINE" in name]


def test_there_is_no_default_cost_and_the_default_evidence_class_is_replay():
    periods = [
        {"period": f"d{i}", "gross_return": 0.001 * (i % 3), "turnover": 0.1} for i in range(10)
    ]
    with pytest.raises(TypeError):
        score_period_returns(periods)  # type: ignore[call-arg]
    assert (
        score_period_returns(periods, cost_model=TEN_BPS, n_resamples=20).evidence_class == "replay"
    )
    battery = honesty_battery(cost_model=TEN_BPS, n_periods=60, n_names=20, n_resamples=40)
    assert {item.evidence_class for item in battery.values()} == {"replay"}


def test_net_sharpe_is_annualised_by_periods_per_year():
    values = [0.001 * ((-1) ** i) + 0.0005 for i in range(60)]
    periods = [
        {"period": f"d{i}", "gross_return": g, "turnover": 0.0} for i, g in enumerate(values)
    ]
    daily = score_period_returns(periods, cost_model=TEN_BPS, n_resamples=20)
    weekly = score_period_returns(periods, cost_model=TEN_BPS, n_resamples=20, periods_per_year=52)
    per_period = moments_from_returns(values).sharpe
    assert daily.periods_per_year == 252
    assert daily.net_sharpe == pytest.approx(per_period * 252**0.5)
    assert weekly.net_sharpe == pytest.approx(per_period * 52**0.5)
    assert daily.interval.low <= daily.net_sharpe <= daily.interval.high
    for bad in (0, -1, 1.5, True):
        with pytest.raises(ValueError):
            score_period_returns(periods, cost_model=TEN_BPS, n_resamples=20, periods_per_year=bad)


def test_the_kill_rule_uses_the_threshold_on_the_annualised_scale():
    periods = [
        {"period": f"d{i}", "gross_return": -0.002 + 0.001 * (i % 2), "turnover": 0.5}
        for i in range(60)
    ]
    low = score_period_returns(periods, cost_model=TEN_BPS, n_resamples=20, kill_threshold=-1000.0)
    assert low.net_sharpe < 0 and low.kill.fired is False  # the threshold is the plan's to set
    high = score_period_returns(periods, cost_model=TEN_BPS, n_resamples=20)
    assert high.kill.fired is True


def test_honesty_check_passes_for_sane_terms_and_is_cached():
    from tessera_control.scoring_harness import honesty_check, honesty_problems

    assert honesty_check(5.0, 0.0, 252) == ()
    assert honesty_check(5.0, 0.0, 252) is honesty_check(5.0, 0.0, 252)
    battery = honesty_battery(cost_model=TEN_BPS, n_periods=60, n_names=20, n_resamples=40)
    assert isinstance(honesty_problems(battery), list)
    # A threshold no signal can clear means the planted edge is not recovered under these terms.
    assert honesty_check(5.0, 500.0, 252) != ()


# -- reference-adjusted series ----------------------------------------------------------------

_THREE_KEY = [
    {"period": "d1", "gross_return": 0.02, "turnover": 0.5},
    {"period": "d2", "gross_return": -0.01, "turnover": 0.25},
    {"period": "d3", "gross_return": 0.03, "turnover": 0.0},
    {"period": "d4", "gross_return": 0.01, "turnover": 1.0},
]
_REFERENCE = [
    {
        "period": "d1",
        "gross_return": 0.02,
        "turnover": 0.5,
        "reference_return": 0.01,
        "reference_scale": 0.5,
    },
    {
        "period": "d2",
        "gross_return": -0.01,
        "turnover": 0.25,
        "reference_return": -0.02,
        "reference_scale": 1.0,
    },
    {
        "period": "d3",
        "gross_return": 0.03,
        "turnover": 0.0,
        "reference_return": 0.02,
        "reference_scale": 2.0,
    },
]


def test_an_absolute_score_is_unchanged_by_the_new_fields():
    plain = score_period_returns(_THREE_KEY, cost_model=TEN_BPS, n_resamples=50, seed=1)
    tagged = score_period_returns(
        [{**row, "reference_return": 0.5, "reference_scale": 3.0} for row in _THREE_KEY],
        cost_model=TEN_BPS,
        n_resamples=50,
        seed=1,
    )
    for result in (plain, tagged):
        assert result.series == "absolute"
        assert result.book_gross_returns == ()
        assert result.reference_returns == ()
        assert result.reference_scales == ()
        assert result.gross_returns == (0.02, -0.01, 0.03, 0.01)
    assert tagged == plain


def test_a_reference_adjusted_series_subtracts_scale_times_reference_then_cost():
    result = score_period_returns(
        _REFERENCE, cost_model=TEN_BPS, n_resamples=50, series="reference_adjusted"
    )
    expected_gross = (0.02 - 0.5 * 0.01, -0.01 - 1.0 * -0.02, 0.03 - 2.0 * 0.02)
    assert result.series == "reference_adjusted"
    assert result.gross_returns == pytest.approx(expected_gross)
    assert result.net_returns == pytest.approx(
        (expected_gross[0] - 0.5 * 0.001, expected_gross[1] - 0.25 * 0.001, expected_gross[2])
    )
    assert result.book_gross_returns == (0.02, -0.01, 0.03)
    assert result.reference_returns == (0.01, -0.02, 0.02)
    assert result.reference_scales == (0.5, 1.0, 2.0)


def test_unit_scale_ignores_the_supplied_scale():
    result = score_period_returns(
        _REFERENCE, cost_model=TEN_BPS, n_resamples=50, series="reference_unit_scale"
    )
    assert result.gross_returns == pytest.approx((0.02 - 0.01, -0.01 + 0.02, 0.03 - 0.02))
    assert result.reference_scales == (1.0, 1.0, 1.0)
    # The scale is not needed, so a row without it is still scored.
    unscaled = [{k: v for k, v in row.items() if k != "reference_scale"} for row in _REFERENCE]
    again = score_period_returns(
        unscaled, cost_model=TEN_BPS, n_resamples=50, series="reference_unit_scale"
    )
    assert again.gross_returns == result.gross_returns


@pytest.mark.parametrize(
    ("series", "drop", "value"),
    [
        ("reference_adjusted", "reference_return", None),
        ("reference_adjusted", "reference_scale", None),
        ("reference_unit_scale", "reference_return", None),
        ("reference_adjusted", "reference_return", float("nan")),
        ("reference_adjusted", "reference_scale", float("inf")),
    ],
)
def test_a_missing_reference_field_is_refused(series, drop, value):
    rows = [dict(row) for row in _REFERENCE]
    if value is None:
        del rows[1][drop]
    else:
        rows[1][drop] = value
    with pytest.raises(ScoringRefused) as caught:
        score_period_returns(rows, cost_model=TEN_BPS, n_resamples=50, series=series)
    assert caught.value.code == "score_series_incomplete"
    # Three-key rows cannot be scored as a reference series either.
    with pytest.raises(ScoringRefused) as caught:
        score_period_returns(_THREE_KEY, cost_model=TEN_BPS, n_resamples=50, series=series)
    assert caught.value.code == "score_series_incomplete"


@pytest.mark.parametrize("series", ["reference_adjusted", "reference_unit_scale"])
def test_an_all_zero_reference_is_refused(series):
    rows = [{**row, "reference_return": 0.0} for row in _REFERENCE]
    with pytest.raises(ScoringRefused) as caught:
        score_period_returns(rows, cost_model=TEN_BPS, n_resamples=50, series=series)
    assert caught.value.code == "score_series_incomplete"
    assert "reference leg is empty" in str(caught.value)


def test_the_reference_leg_is_not_costed():
    # Same book and turnover; only the reference differs. The net difference is exactly the
    # scaled reference difference: no cost is charged on the reference leg.
    low = [{**row, "reference_return": 0.01, "reference_scale": 1.0} for row in _THREE_KEY]
    high = [{**row, "reference_return": 0.05, "reference_scale": 1.0} for row in _THREE_KEY]
    a = score_period_returns(low, cost_model=TEN_BPS, n_resamples=50, series="reference_adjusted")
    b = score_period_returns(high, cost_model=TEN_BPS, n_resamples=50, series="reference_adjusted")
    plain = score_period_returns(_THREE_KEY, cost_model=TEN_BPS, n_resamples=50)
    for x, y, p in zip(a.net_returns, b.net_returns, plain.net_returns, strict=True):
        assert x - y == pytest.approx(0.04)
        assert x == pytest.approx(p - 0.01)


def test_an_unknown_series_kind_is_refused():
    with pytest.raises(ValueError):
        score_period_returns(_THREE_KEY, cost_model=TEN_BPS, series="relative")
