"""Honest scoring harness (ADR 0201)."""

from __future__ import annotations

import pytest

from tessera_control.scoring_harness import (
    MIXED_EVIDENCE,
    TRADING_BASELINE_COST,
    TRADING_TURN_COST_BPS,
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


def test_cost_model_nets_turnover_at_ten_bps():
    cost = TRADING_BASELINE_COST
    assert cost.bps_per_turn == TRADING_TURN_COST_BPS == 10.0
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
        evidence_class="live",
        n_trials=3,
        n_resamples=200,
        seed=7,
    )
    assert result.evidence_class == "live"
    assert result.role == "gate"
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
    assert result.net_sharpe == pytest.approx(moments_from_returns(result.net_returns).sharpe)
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
    result = score_period_returns(periods, n_resamples=300, seed=3)
    assert result.net_sharpe == pytest.approx(0.0, abs=1e-12)
    assert result.kill.fired is True
    assert result.interval.low <= 0.0 <= result.interval.high


def test_results_of_different_evidence_classes_cannot_be_pooled():
    periods = [
        PeriodReturn(period="a", gross_return=0.01, turnover=0.0),
        PeriodReturn(period="b", gross_return=0.012, turnover=0.0),
        PeriodReturn(period="c", gross_return=0.011, turnover=0.0),
    ]
    live = score_period_returns(periods, evidence_class="live", n_resamples=20)
    replay = score_period_returns(periods, evidence_class="replay", n_resamples=20)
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
    battery = honesty_battery(n_periods=180, n_names=30, seed=21, n_resamples=200)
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


def test_trading_vocabulary_is_the_ten_bps_kill_rule():
    pytest.importorskip("tessera_trading", reason="the optional Trading distribution")
    from tessera_trading.scoring import (
        BASELINE_COST,
        BASELINE_KILL_NET_SHARPE,
        BASELINE_TURN_COST_BPS,
        kill_baseline,
    )

    assert BASELINE_TURN_COST_BPS == 10.0
    assert BASELINE_KILL_NET_SHARPE == 0.0
    assert BASELINE_COST.bps_per_turn == 10.0
    assert kill_baseline(0.0) is True
    assert kill_baseline(0.01) is False
