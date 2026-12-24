"""Adaptive ranges from matured outcomes, and the demotion flag. All data is synthetic."""

from __future__ import annotations

import json
import math
import random
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from statistics import NormalDist

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "packages" / "tessera-trading-forecast"
if str(PACKAGE / "src") not in sys.path:
    sys.path.insert(0, str(PACKAGE / "src"))

from tessera_trading_forecast.conformal_live import (  # noqa: E402
    MISS_STREAK,
    WINDOW_MISS_RATE,
    CalibrationError,
    DemotionRule,
    RangeForecast,
    calibrate_ranges,
    range_at,
    range_forecasts,
)
from tessera_trading_forecast.records import (  # noqa: E402
    QUANTILE_LEVELS,
    ForecastFile,
    ForecastRecordError,
    quantile_rows,
)
from tessera_trading_forecast.surprise import Outcome, pit_from_quantiles  # noqa: E402

from tessera_stats.conformal import AciState  # noqa: E402

START = datetime(2020, 1, 1, 21, tzinfo=UTC)
TARGET = "residual_return"
NORMAL = tuple(NormalDist().inv_cdf(level) for level in QUANTILE_LEVELS)


def _time(day: int, hours: int = 0) -> str:
    return (START + timedelta(days=day, hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _forecast(day: int, name: str = "aa", horizon: int = 1, quantiles=NORMAL) -> RangeForecast:
    return RangeForecast(_time(day), name, TARGET, horizon, quantiles)


def _outcome(
    day: int, value: float, name: str = "aa", horizon: int = 1, known: str | None = None
) -> Outcome:
    return Outcome(_time(day), name, TARGET, horizon, value, known or _time(day + horizon))


def _history(values: list[float], horizon: int = 1):
    """One name: a standard normal forecast each day, plus one for today without an outcome."""
    forecasts = [_forecast(day, horizon=horizon) for day in range(len(values) + horizon)]
    return forecasts, [_outcome(day, v, horizon=horizon) for day, v in enumerate(values)]


def _code(call, *args, **kwargs) -> str:
    with pytest.raises((CalibrationError, ForecastRecordError)) as refused:
        call(*args, **kwargs)
    return refused.value.code


# -- the range at a level -------------------------------------------------------------------


def test_the_range_is_read_off_the_grid() -> None:
    at_ten, extrapolated = range_at(NORMAL, 0.1)
    assert (at_ten.lower, at_ten.upper) == (NORMAL[2], NORMAL[-3]) and not extrapolated
    between, _ = range_at(NORMAL, 0.15)
    assert between.lower == pytest.approx((NORMAL[2] + NORMAL[3]) / 2)
    assert between.upper == pytest.approx((NORMAL[-3] + NORMAL[-4]) / 2)
    skewed = tuple(math.exp(value) for value in NORMAL)
    last = None
    for level in (1e-300, 1e-4, 0.02, 0.05, 0.1, 0.33, 0.9, 1.0 - 1e-16):
        found, _ = range_at(skewed, level)
        assert found.lower <= skewed[11] <= found.upper
        if last is not None:  # nested: a higher miss level is never wider
            assert last.lower <= found.lower and found.upper <= last.upper
        last = found


def test_the_tail_is_the_one_the_surprise_log_uses() -> None:
    found, extrapolated = range_at(NORMAL, 0.002)
    assert extrapolated
    assert pit_from_quantiles(found.lower, NORMAL)[0] == pytest.approx(0.001)
    assert pit_from_quantiles(found.upper, NORMAL)[0] == pytest.approx(0.999)


def test_levels_outside_zero_to_one_and_degenerate_forecasts() -> None:
    for level in (0.0, -0.2):
        assert range_at(NORMAL, level)[0].covers(1e300)
    for level in (1.0, 1.3):
        assert range_at(NORMAL, level)[0].is_empty
    point = [2.0] * 23
    for level in (0.001, 0.1, 0.9):
        found, _ = range_at(point, level)
        assert (found.lower, found.upper) == (2.0, 2.0) and found.covers(2.0)
    assert range_at(point, 0.0)[0].covers(5.0)
    with pytest.raises(ValueError, match="finite"):
        range_at(NORMAL, math.nan)


def test_inverted_quantiles_are_refused() -> None:
    crossed = list(NORMAL)
    crossed[2], crossed[-3] = crossed[-3], crossed[2]
    assert _code(_forecast, 0, quantiles=crossed) == "quantile_crossing"
    assert _code(range_at, crossed, 0.1) == "quantile_crossing"
    assert _code(_forecast, 0, quantiles=NORMAL[:-1]) == "quantile_grid_incomplete"
    assert _code(_forecast, 0, quantiles=[*NORMAL[:-1], math.inf]) == "value_invalid"
    assert _code(_forecast, 0, name="a a") == "instrument_invalid"


# -- maturity -------------------------------------------------------------------------------


def test_an_empty_history_issues_the_forecast_unchanged() -> None:
    result = calibrate_ranges([_forecast(0)], [], as_of=_time(0))
    (row,) = result.ranges
    assert row.interval == row.nominal and row.kind == "bounded"
    assert result.effective_level == result.alpha == 0.1
    assert result.steps == () and result.miss_rate is None and result.miss_rate_bound is None
    assert result.pending == ((_time(0), "aa"),)
    assert not result.demotion.flagged and result.demotion.detail == "no matured outcome yet"
    assert result.as_dict()["adjusted"] is False


def test_the_update_is_aci_on_the_matured_miss_fraction() -> None:
    names = ["aa", "bb", "cc", "dd"]
    forecasts = [_forecast(day, name) for day in range(3) for name in names]
    outcomes = [_outcome(0, 9.0 if name == "aa" else 0.0, name) for name in names]
    outcomes += [_outcome(1, 0.0, name) for name in names]
    result = calibrate_ranges(forecasts, outcomes, as_of=_time(2), gamma=0.02)
    first = 0.1 + 0.02 * (0.1 - 0.25)
    second = first + 0.02 * 0.1
    assert [step.level_after for step in result.steps] == pytest.approx([first, second])
    assert [step.issued_level for step in result.steps] == pytest.approx([0.1, first])
    assert [(step.names, step.misses) for step in result.steps] == [(4, 1), (4, 0)]
    assert result.effective_level == pytest.approx(second)
    assert [row.instrument for row in result.ranges] == names
    assert result.ranges[0].interval == range_at(NORMAL, second)[0]
    reference = AciState(0.1, 0.02)
    reference.update(0.25)
    reference.update(0.0)
    assert result.effective_level == reference.alpha_t
    assert result.miss_rate == reference.miss_rate
    assert result.miss_rate_bound == pytest.approx(reference.miss_rate_bound)


def test_an_outcome_known_after_as_of_is_counted_and_never_used() -> None:
    forecasts, outcomes = _history([0.0, 9.0, 0.0, 9.0, 0.0])
    base = calibrate_ranges(forecasts, outcomes, as_of=_time(3))
    assert base.matured == 3 and base.immature_excluded == 2
    assert base.pending == ((_time(3), "aa"),) and base.later_forecasts_excluded == 2
    for value in (0.0, 1e6):
        changed = [*outcomes[:3], _outcome(3, value), _outcome(4, value)]
        assert calibrate_ranges(forecasts, changed, as_of=_time(3)) == base
    without = calibrate_ranges(forecasts[:4], outcomes[:3], as_of=_time(3))
    assert without.immature_excluded == without.later_forecasts_excluded == 0
    assert without.ranges == base.ranges and without.steps == base.steps
    # Known exactly at as_of counts; one hour later does not.
    late = [*outcomes[:2], _outcome(2, 9.0, known=_time(3, 1))]
    held = calibrate_ranges(forecasts, late, as_of=_time(3))
    assert held.matured == 2 and held.pending == ((_time(2), "aa"), (_time(3), "aa"))


def test_an_outcome_is_judged_on_the_range_issued_for_it() -> None:
    """Five sessions ahead, the level moves between issuing a range and judging it."""
    values = [9.0] * 6 + [1.9] * 6
    forecasts, outcomes = _history(values, horizon=5)
    result = calibrate_ranges(forecasts, outcomes, as_of=_time(16), gamma=0.05)
    # The first step matures on day 5, so days 0 to 4 were all issued at the target level.
    assert [step.issued_level for step in result.steps[:5]] == [0.1] * 5
    assert result.steps[5].issued_level == result.steps[0].level_after
    # Day 6 was issued after two misses, at 0.01, whose range covers 1.9; the nominal does not.
    day_six = result.steps[6]
    assert day_six.issued_level == pytest.approx(0.01)
    assert (day_six.misses, day_six.nominal_misses) == (0, 1)
    assert result.max_delay_steps == 4
    assert result.matured == 12 and len(result.pending) == 5
    # Every past range is the one a run at its own time issued.
    for step in result.steps:
        then = calibrate_ranges(forecasts, outcomes, as_of=step.as_of, gamma=0.05)
        assert then.effective_level == step.issued_level


def test_names_that_mature_at_different_times_are_separate_steps_applied_once() -> None:
    forecasts = [_forecast(day, name) for day in range(4) for name in ("aa", "bb")]
    outcomes = [
        _outcome(1, 9.0, "aa"),
        _outcome(0, 9.0, "bb", known=_time(2)),
        _outcome(0, 0.0, "aa"),
        _outcome(1, 0.0, "bb"),
    ]
    result = calibrate_ranges(forecasts, outcomes, as_of=_time(3))
    order = [(step.known_at, step.as_of, step.names, step.misses) for step in result.steps]
    assert order == [
        (_time(1), _time(0), 1, 0),
        (_time(2), _time(0), 1, 1),
        (_time(2), _time(1), 2, 1),
    ]
    assert result.matured == 4


def test_input_order_does_not_matter_and_the_output_is_json() -> None:
    rng = random.Random(5)
    names = ["aa", "bb", "cc"]
    forecasts = [_forecast(day, name, 5) for day in range(40) for name in names]
    outcomes = [_outcome(d, rng.gauss(0, 2), n, 5) for d in range(40) for n in names]
    base = calibrate_ranges(forecasts, outcomes, as_of=_time(39), gamma=0.1)
    text = json.dumps(base.as_dict(), allow_nan=False)
    rng.shuffle(forecasts)
    rng.shuffle(outcomes)
    again = calibrate_ranges(forecasts, outcomes, as_of=_time(39), gamma=0.1)
    assert again == base and json.dumps(again.as_dict(), allow_nan=False) == text


def test_the_level_is_not_clipped_and_unbounded_ranges_are_reported() -> None:
    forecasts, outcomes = _history([99.0, 99.0])
    low = calibrate_ranges(forecasts, outcomes, as_of=_time(2), gamma=0.1)
    assert low.effective_level == pytest.approx(-0.08)
    assert low.ranges[0].kind == "unbounded" and low.ranges[0].interval.covers(1e300)
    row = json.loads(json.dumps(low.as_dict(), allow_nan=False))["ranges"][0]
    assert row["lower"] is None and row["upper"] is None and row["kind"] == "unbounded"
    forecasts, outcomes = _history([0.0] * 3)
    high = calibrate_ranges(
        forecasts,
        outcomes,
        as_of=_time(3),
        alpha=0.6,
        gamma=0.5,
        rule=DemotionRule(step_miss_fraction=1.0),
    )
    assert [step.misses for step in high.steps] == [0, 0, 1]  # the third range was empty
    first_two = calibrate_ranges(
        forecasts,
        outcomes,
        as_of=_time(2),
        alpha=0.6,
        gamma=0.5,
        rule=DemotionRule(step_miss_fraction=1.0),
    )
    assert first_two.ranges[0].kind == "empty"


# -- coverage -------------------------------------------------------------------------------


@pytest.mark.parametrize("horizon", [1, 5])
def test_coverage_recovers_after_a_planted_shift(horizon: int) -> None:
    """The variance doubles halfway while the forecast stays the same."""
    rng = random.Random(11)
    names = [f"n{index}" for index in range(10)]
    days, shift = 1200, 600
    forecasts = [_forecast(day, name, horizon) for day in range(days) for name in names]
    outcomes = [
        _outcome(day, rng.gauss(0.0, 1.0 if day < shift else math.sqrt(2.0)), name, horizon)
        for day in range(days - horizon)
        for name in names
    ]
    result = calibrate_ranges(forecasts, outcomes, as_of=_time(days - 1), gamma=0.02)

    def rates(first: int, last: int) -> tuple[float, float]:
        part = [step for step in result.steps if _time(first) <= step.as_of < _time(last)]
        names_judged = sum(step.names for step in part)
        return (
            sum(step.misses for step in part) / names_judged,
            sum(step.nominal_misses for step in part) / names_judged,
        )

    assert rates(0, shift)[0] == pytest.approx(0.1, abs=0.015)
    adjusted, nominal = rates(shift + 100, days)
    assert nominal > 0.2
    assert adjusted == pytest.approx(0.1, abs=0.015)
    assert result.miss_rate == pytest.approx(0.1, abs=0.015)
    assert result.effective_level < 0.05
    assert result.ranges[0].interval.upper > result.ranges[0].nominal.upper


@pytest.mark.parametrize("horizon", [1, 5])
def test_the_miss_rate_bound_holds_for_a_hostile_sequence(horizon: int) -> None:
    """Outcomes far outside for long stretches, then far inside, with a large step size."""
    values = [1e9 if (day // 25) % 2 == 0 else 0.01 for day in range(300)]
    forecasts, outcomes = _history(values, horizon)
    result = calibrate_ranges(forecasts, outcomes, as_of=_time(299 + horizon), gamma=0.1)
    assert result.max_delay_steps == horizon - 1
    assert abs(result.miss_rate - 0.1) <= result.miss_rate_bound < 0.06
    slack = 0.1 * horizon + 1e-9
    assert all(-slack <= step.level_after <= 1.0 + slack for step in result.steps)


# -- demotion -------------------------------------------------------------------------------


def test_a_streak_of_matured_misses_raises_the_flag_and_recovery_clears_it() -> None:
    forecasts, outcomes = _history([0.0] * 3 + [50.0] * 4 + [0.0] * 3)
    before = calibrate_ranges(forecasts, outcomes, as_of=_time(6))
    # The fourth miss exists but is not known yet.
    assert before.demotion.streak == 3 and not before.demotion.flagged
    assert before.immature_excluded == 4
    flagged = calibrate_ranges(forecasts, outcomes, as_of=_time(7)).demotion
    assert flagged.flagged and flagged.reasons == (MISS_STREAK,)
    assert flagged.streak == 4 and "4 cross-sections in a row" in flagged.detail
    assert flagged.since == flagged.last_flagged_at == _time(7)
    assert flagged.effective_level == pytest.approx(0.1 + 0.01 * (7 * 0.1 - 4))
    after = calibrate_ranges(forecasts, outcomes, as_of=_time(10)).demotion
    assert not after.flagged and after.reasons == () and after.since is None
    assert after.streak == 0 and after.last_flagged_at == _time(7)


def test_sustained_under_coverage_raises_the_window_flag() -> None:
    rule = DemotionRule(streak=5, window=20, margin=0.1, min_steps=10)
    forecasts, outcomes = _history([50.0 if day % 3 == 0 else 0.0 for day in range(30)])
    early = calibrate_ranges(forecasts, outcomes, as_of=_time(9), gamma=0.001, rule=rule)
    assert early.demotion.window_miss_rate == pytest.approx(1 / 3)
    assert not early.demotion.flagged  # fewer than min_steps
    late = calibrate_ranges(forecasts, outcomes, as_of=_time(30), gamma=0.001, rule=rule).demotion
    assert late.flagged and late.reasons == (WINDOW_MISS_RATE,) and late.window_steps == 20
    assert late.window_miss_rate == pytest.approx(0.3) and "0.2000" in late.detail
    assert late.since == _time(10) and late.last_flagged_at == _time(30)


def test_a_cross_section_counts_towards_a_streak_by_its_miss_fraction() -> None:
    names = ["aa", "bb", "cc", "dd"]
    forecasts = [_forecast(day, name) for day in range(5) for name in names]

    def flagged(outside: int) -> bool:
        outcomes = [
            _outcome(day, 50.0 if index < outside else 0.0, name)
            for day in range(4)
            for index, name in enumerate(names)
        ]
        return calibrate_ranges(forecasts, outcomes, as_of=_time(4)).demotion.flagged

    assert not flagged(1) and flagged(2)


TEN = [f"n{index}" for index in range(10)]


def test_misses_of_one_day_that_arrive_apart_are_not_a_streak() -> None:
    forecasts = [_forecast(0, name) for name in TEN]
    hits = [_outcome(0, 0.0, name) for name in TEN[4:]]
    # Four misses an hour apart, before or after the six names that were covered.
    for first, flagged_streak in ((1, 0), (-5, 1)):
        misses = [
            _outcome(0, 50.0, name, known=_time(1, first + index))
            for index, name in enumerate(TEN[:4])
        ]
        result = calibrate_ranges(forecasts, [*hits, *misses], as_of=_time(2))
        assert [step.names for step in result.steps].count(1) == 4  # the level still moves by step
        demotion = result.demotion
        assert demotion.streak == 0 and demotion.last_flagged_at is None
        assert demotion.window_miss_rate == 0.4 and demotion.window_steps == 1
        # Partly matured, the day is judged on the names known so far, and is still one day.
        partial = calibrate_ranges(forecasts, [*hits, *misses], as_of=misses[-1].known_at)
        assert partial.demotion.streak == flagged_streak and not partial.demotion.flagged


def test_a_late_covered_name_does_not_hide_a_streak() -> None:
    forecasts = [_forecast(day, name) for day in range(5) for name in TEN]
    outcomes = [_outcome(day, 50.0, name) for day in range(5) for name in TEN[1:]]
    outcomes += [_outcome(day, 0.0, TEN[0], known=_time(day + 1, 1)) for day in range(5)]
    result = calibrate_ranges(forecasts, outcomes, as_of=_time(5, 1))
    assert len(result.steps) == 10
    demotion = result.demotion
    assert demotion.reasons == (MISS_STREAK,) and demotion.streak == 5
    assert demotion.window_steps == 5 and demotion.window_miss_rate == pytest.approx(0.9)
    assert demotion.since == _time(4) and demotion.last_flagged_at == _time(5, 1)
    # An outcome that arrives very late joins its own day, not the end of the streak.
    old = [*outcomes[1:], _outcome(0, 0.0, TEN[1], known=_time(5, 1))]
    assert calibrate_ranges(forecasts, old, as_of=_time(5, 1)).demotion.streak == 5


def test_the_flag_history_has_only_states_that_could_be_observed() -> None:
    forecasts = [_forecast(day) for day in range(7)]
    # Four misses and a hit become known together: no run ever sees the four alone.
    outcomes = [_outcome(day, 50.0, known=_time(5)) for day in range(4)]
    outcomes.append(_outcome(4, 0.0, known=_time(5)))
    result = calibrate_ranges(forecasts, outcomes, as_of=_time(5))
    assert result.demotion.last_flagged_at is None
    assert all(step.reasons == () for step in result.steps)
    # A flag that holds before and after a shared time is not reset within it.
    rule = DemotionRule(streak=2)
    outcomes = [_outcome(day, 50.0) for day in range(2)]
    outcomes += [_outcome(2, 0.0, known=_time(6))]
    outcomes += [_outcome(day, 50.0, known=_time(6)) for day in (3, 4)]
    demotion = calibrate_ranges(forecasts, outcomes, as_of=_time(6), rule=rule).demotion
    assert demotion.flagged and demotion.since == _time(2)


@pytest.mark.parametrize("seed", range(5))
def test_random_delays_agree_with_a_direct_replay(seed: int) -> None:
    rng = random.Random(seed)
    names, days, alpha, gamma = ["aa", "bb", "cc", "dd"], 40, 0.1, 0.03
    rule = DemotionRule(streak=2, window=10, min_steps=5)
    settings = {"alpha": alpha, "gamma": gamma, "rule": rule}
    forecasts = [_forecast(day, name) for day in range(days) for name in names]
    outcomes = [
        _outcome(day, rng.gauss(0, 2), name, known=_time(day, rng.choice((1, 2, 24, 25, 72, 200))))
        for day in range(days)
        for name in names
        if rng.random() < 0.9
    ]
    result = calibrate_ranges(forecasts, outcomes, as_of=_time(days + 10), **settings)
    assert result.matured == len(outcomes) and result.max_delay_steps > 0
    for step in result.steps:
        known = [other for other in result.steps if other.known_at <= step.as_of]
        level = alpha + gamma * math.fsum(alpha - other.miss_fraction for other in known)
        assert step.issued_level == pytest.approx(level, abs=1e-12)
    assert abs(result.miss_rate - alpha) <= result.miss_rate_bound

    flagged = []
    for now in sorted({step.known_at for step in result.steps}):
        then = calibrate_ranges(forecasts, outcomes, as_of=now, **settings)
        changed = [
            replace(item, value=rng.choice((0.0, 1e6))) if item.known_at > now else item
            for item in outcomes
        ]
        assert calibrate_ranges(forecasts, changed, as_of=now, **settings) == then
        # The history of the full run is what a run at the time reported.
        assert then.steps == tuple(step for step in result.steps if step.known_at <= now)
        assert then.steps[-1].reasons == then.demotion.reasons
        # Pooled by forecast time, computed here from the inputs.
        pooled: dict[str, list[bool]] = {}
        level_of = {step.as_of: step.issued_level for step in then.steps}
        for item in outcomes:
            if item.known_at <= now:
                covered = range_at(NORMAL, level_of[item.as_of])[0].covers(item.value)
                pooled.setdefault(item.as_of, []).append(not covered)
        fractions = [sum(pooled[made]) / len(pooled[made]) for made in sorted(pooled)]
        assert then.demotion.window_miss_rate == pytest.approx(
            math.fsum(fractions[-10:]) / len(fractions[-10:])
        )
        calm = [index for index, value in enumerate(fractions) if value < 0.5]
        assert then.demotion.streak == len(fractions) - 1 - (calm[-1] if calm else -1)
        if then.demotion.flagged:
            flagged.append(now)
    assert flagged and result.demotion.last_flagged_at == flagged[-1]


def test_tied_quantiles_are_the_exception_to_agreement_with_the_surprise_log() -> None:
    tied = (0.0,) * 5 + NORMAL[12:] + (3.0,) * (18 - len(NORMAL[12:]))
    level = 2 * QUANTILE_LEVELS[4]
    assert range_at(tied, level)[0].covers(0.0)
    assert 2 * pit_from_quantiles(0.0, tied)[0] < level


def test_an_as_of_without_a_forecast_has_no_ranges() -> None:
    forecasts, outcomes = _history([0.0, 9.0])
    result = calibrate_ranges(forecasts, outcomes, as_of=_time(2, 1))
    assert result.ranges == () and result.matured == 2
    assert result.effective_level == result.steps[-1].level_after


# -- refusals -------------------------------------------------------------------------------


def test_repeated_mixed_and_unmatched_inputs_are_refused() -> None:
    forecasts, outcomes = _history([0.0, 0.0])

    def code(given, results) -> str:
        return _code(calibrate_ranges, given, results, as_of=_time(2))

    assert code([], outcomes) == "no_forecasts"
    assert code([*forecasts, forecasts[0]], outcomes) == "duplicate_forecast"
    assert code(forecasts, [*outcomes, outcomes[1]]) == "duplicate_outcome"
    assert code([*forecasts, _forecast(0, horizon=5)], outcomes) == "mixed_heads"
    assert code(forecasts, [_outcome(0, 0.0, horizon=5)]) == "mixed_heads"
    assert code(forecasts[1:], outcomes) == "no_forecast"
    at_once = [_outcome(1, 0.0, known=_time(1))]
    assert code(forecasts, at_once) == "outcome_known_at_forecast"


@pytest.mark.parametrize(
    "changes",
    [
        {"alpha": 0.0},
        {"alpha": 1.0},
        {"alpha": math.nan},
        {"gamma": 0.0},
        {"gamma": -0.1},
        {"gamma": math.inf},
        {"alpha": 0.5},  # not below step_miss_fraction
        {"rule": DemotionRule(margin=0.95)},
        {"as_of": "2020-01-01"},
    ],
)
def test_bad_settings_are_refused(changes: dict) -> None:
    with pytest.raises(ValueError):
        calibrate_ranges([_forecast(0)], [], **{"as_of": _time(0), **changes})


@pytest.mark.parametrize(
    "changes",
    [
        {"streak": 0},
        {"window": True},
        {"min_steps": 61},
        {"step_miss_fraction": 0.0},
        {"margin": -0.1},
        {"margin": math.nan},
    ],
)
def test_a_bad_demotion_rule_is_refused(changes: dict) -> None:
    with pytest.raises(ValueError):
        DemotionRule(**changes)


def test_forecasts_come_from_a_forecast_file() -> None:
    grid = {"bb": NORMAL, "aa": [2 * value for value in NORMAL]}
    rows = [*quantile_rows(_time(0), TARGET, 5, grid), *quantile_rows(_time(0), TARGET, 1, grid)]
    file = ForecastFile("ridge", _time(0), tuple(rows), synthetic=True)
    found = range_forecasts(file, TARGET, 5)
    assert [(item.instrument, item.horizon) for item in found] == [("aa", 5), ("bb", 5)]
    assert found[1].quantiles == NORMAL
    result = calibrate_ranges(found, [], as_of=_time(0))
    assert result.ranges[0].interval.upper == 2 * result.ranges[1].interval.upper
