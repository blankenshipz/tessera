"""The six lookahead guards, each with a case that passes and one that fails. Synthetic data."""

from __future__ import annotations

import math
import random
import statistics
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-forecast" / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from tessera_trading_forecast.lookahead import (  # noqa: E402
    _t_one_sided_5,
    absence_leakage_test,
    cutoff_test,
    encoder_comparison_rule,
    planted_signal_recovery,
    reidentification_rate,
    renaming_loss,
    scores_by_day,
)
from tessera_trading_forecast.records import (  # noqa: E402
    ForecastFile,
    quantile_rows,
    rank_score_rows,
)

from tessera_stats.rank_ic import daily_ic_series, ic_standard_error  # noqa: E402

TARGET = "residual_return"
HEAD = {"target": TARGET, "horizon": 1}
DAYS = [f"{date(2025, 1, 1) + timedelta(days=i)}T21:00:00Z" for i in range(60)]
LONG_DAYS = [f"{date(2025, 1, 1) + timedelta(days=i)}T21:00:00Z" for i in range(150)]
NAMES = [f"n{i:02d}" for i in range(40)]


def _panel(seed: int = 1, days=DAYS) -> dict[str, dict[str, float]]:
    rng = random.Random(seed)
    return {day: {name: rng.gauss(0, 1) for name in NAMES} for day in days}


def _files(scores, producer="encoder", horizon: int = 1) -> list[ForecastFile]:
    return [
        ForecastFile(
            producer, day, tuple(rank_score_rows(day, TARGET, horizon, row)), synthetic=True
        )
        for day, row in scores.items()
    ]


def _forecast(
    outcomes, skill, seed: int = 2, producer="encoder", horizon: int = 1
) -> list[ForecastFile]:
    """Scores ``skill(day) * outcome + noise``."""
    rng = random.Random(seed)
    return _files(
        {
            day: {name: skill(day) * value + rng.gauss(0, 1) for name, value in row.items()}
            for day, row in outcomes.items()
        },
        producer,
        horizon,
    )


OUTCOMES = _panel()
LONG_OUTCOMES = _panel(days=LONG_DAYS)


def test_planted_signal_recovery() -> None:
    found = planted_signal_recovery(
        _forecast(OUTCOMES, lambda _: 1.0), OUTCOMES, threshold=0.5, **HEAD
    )
    assert found.recovered and found.mean_ic > 0.5 and found.days == 60 and found.skipped == 0
    blind = planted_signal_recovery(
        _forecast(OUTCOMES, lambda _: 0.0), OUTCOMES, threshold=0.5, **HEAD
    )
    assert not blind.recovered and abs(blind.mean_ic) < 0.1
    with pytest.raises(ValueError, match="threshold"):
        planted_signal_recovery(_files(OUTCOMES), OUTCOMES, threshold=0.0, **HEAD)


def test_renaming_loss() -> None:
    aliases = {name: f"alias_{i}" for i, name in enumerate(reversed(NAMES))}
    original = _forecast(OUTCOMES, lambda _: 1.0)

    def renamed(files):
        return _files(
            {
                day: {aliases[name]: value for name, value in row.items()}
                for day, row in scores_by_day(files, TARGET, 1).items()
            }
        )

    honest = renaming_loss(original, renamed(original), aliases, OUTCOMES, **HEAD)
    assert honest.loss == pytest.approx(0.0) and honest.days == 60
    memorised = renaming_loss(
        original, renamed(_forecast(OUTCOMES, lambda _: 0.0)), aliases, OUTCOMES, **HEAD
    )
    assert memorised.loss > 0.5
    assert memorised.loss == pytest.approx(memorised.original_ic - memorised.renamed_ic)
    with pytest.raises(ValueError, match="share an alias"):
        renaming_loss(original, original, {"a": "x", "b": "x"}, OUTCOMES, **HEAD)
    with pytest.raises(ValueError, match="do not cover"):
        renaming_loss(original, original, aliases, OUTCOMES, **HEAD)
    with pytest.raises(ValueError, match="same names"):
        renaming_loss(original, renamed(original)[1:], aliases, OUTCOMES, **HEAD)


def test_reidentification_must_be_under_five_percent() -> None:
    truth = {f"x{i}": f"company{i}" for i in range(100)}

    def guess(hits: int) -> dict[str, str | None]:
        return {a: (e if i < hits else None) for i, (a, e) in enumerate(truth.items())}

    assert reidentification_rate(guess(4), truth).passed
    five = reidentification_rate(guess(5), truth)
    assert five.rate == 0.05 and five.identified == 5 and not five.passed
    assert not reidentification_rate(guess(60), truth).passed
    # Dropping the aliases that were guessed right is not a way to pass.
    with pytest.raises(ValueError, match="every alias"):
        reidentification_rate({"x0": None}, truth)
    with pytest.raises(ValueError, match="at least one"):
        reidentification_rate({}, {})


def test_cutoff_test_counts_only_dates_strictly_after_the_cutoff() -> None:
    cutoff = DAYS[29][:10]
    memorised = _forecast(OUTCOMES, lambda day: 2.0 if day[:10] <= cutoff else 0.0)
    result = cutoff_test(memorised, OUTCOMES, cutoff=cutoff, **HEAD)
    assert result.days_after == 30 and not result.skill_after_cutoff
    assert result.mean_ic_through > 0.7 and abs(result.mean_ic_after) < 0.1
    real = cutoff_test(_forecast(OUTCOMES, lambda _: 0.5), OUTCOMES, cutoff=cutoff, **HEAD)
    assert real.skill_after_cutoff and real.standard_error_after > 0.0
    with pytest.raises(ValueError, match="10 scored days"):
        cutoff_test(memorised, OUTCOMES, cutoff=DAYS[49][:10], **HEAD)
    assert cutoff_test(memorised, OUTCOMES, cutoff="2024-12-31", **HEAD).mean_ic_through is None


def test_a_clearly_better_later_encoder_flags_leakage() -> None:
    earlier = _forecast(OUTCOMES, lambda _: 0.3, producer="encoder_2019")
    leaky = _forecast(OUTCOMES, lambda _: 1.5, seed=3, producer="encoder_2025")
    even = _forecast(OUTCOMES, lambda _: 0.3, seed=4, producer="encoder_2025")
    window = {"backtest_end": DAYS[-1][:10], **HEAD}
    flagged = encoder_comparison_rule(earlier, leaky, OUTCOMES, **window)
    assert flagged.leakage_flagged and flagged.gain > 0.3
    assert not encoder_comparison_rule(earlier, even, OUTCOMES, **window).leakage_flagged
    # A worse later encoder is never a flag.
    assert not encoder_comparison_rule(leaky, earlier, OUTCOMES, **window).leakage_flagged
    # Days after the backtest do not count.
    late = _forecast(OUTCOMES, lambda day: 3.0 if day >= DAYS[30] else 0.3, producer="encoder_2025")
    short = encoder_comparison_rule(earlier, late, OUTCOMES, backtest_end=DAYS[29][:10], **HEAD)
    assert short.days == 30 and not short.leakage_flagged


def _early_skill(day: str) -> float:
    """Skill in one unbroken stretch, so the daily ICs are correlated over many days."""
    return 0.5 if day < DAYS[20] else -0.02


def _offset_pooled_error(values, horizon: int) -> float:
    """The definition: one offset's error of the mean, its variance averaged over the offsets."""
    windows = len(values) // horizon
    by_offset = [statistics.variance(values[offset::horizon]) for offset in range(horizon)]
    return math.sqrt(statistics.fmean(by_offset) / windows)


def test_cutoff_test_uses_newey_west_at_a_one_day_horizon() -> None:
    files = _forecast(OUTCOMES, _early_skill)
    result = cutoff_test(files, OUTCOMES, cutoff="2024-12-31", **HEAD)
    ics = daily_ic_series(scores_by_day(files, TARGET, 1), OUTCOMES).values
    assert result.standard_error_after == ic_standard_error(ics, lags=3)
    assert result.days_after == 60 and result.skill_after_cutoff


# 150 days are 30 windows of 5 sessions, and 7 windows of 21 with three days over.
@pytest.mark.parametrize(("horizon", "used"), [(5, 150), (21, 147)])
def test_cutoff_test_allows_for_overlapping_horizons(horizon, used) -> None:
    files = _forecast(LONG_OUTCOMES, _early_skill, horizon=horizon)
    result = cutoff_test(files, LONG_OUTCOMES, target=TARGET, horizon=horizon, cutoff="2024-12-31")
    ics = daily_ic_series(scores_by_day(files, TARGET, horizon), LONG_OUTCOMES).values[-used:]
    assert result.days_after == used
    assert result.mean_ic_after == pytest.approx(statistics.fmean(ics))
    assert result.standard_error_after == pytest.approx(_offset_pooled_error(ics, horizon))
    assert result.standard_error_after > ic_standard_error(ics, horizon=horizon)
    # One good stretch is about one window at 21 sessions: not clear evidence.
    if horizon == 21:
        assert result.mean_ic_after > 0.0 and not result.skill_after_cutoff


@pytest.mark.parametrize(("horizon", "used"), [(1, 150), (5, 150), (21, 147)])
def test_encoder_comparison_allows_for_overlapping_horizons(horizon, used) -> None:
    earlier = _forecast(LONG_OUTCOMES, lambda _: 0.0, seed=3, producer="old", horizon=horizon)
    later = _forecast(LONG_OUTCOMES, _early_skill, producer="new", horizon=horizon)
    result = encoder_comparison_rule(
        earlier,
        later,
        LONG_OUTCOMES,
        target=TARGET,
        horizon=horizon,
        backtest_end=LONG_DAYS[-1][:10],
    )
    old, new = (
        daily_ic_series(scores_by_day(files, TARGET, horizon), LONG_OUTCOMES).values
        for files in (earlier, later)
    )
    gains = [b - a for a, b in zip(old, new, strict=True)][-used:]
    expected = ic_standard_error(gains) if horizon == 1 else _offset_pooled_error(gains, horizon)
    assert result.standard_error == pytest.approx(expected)
    # Every reported mean is over the same days.
    assert result.days == used
    assert result.gain == pytest.approx(result.later_ic - result.earlier_ic)


def _cutoff_leaving(count: int, days=DAYS) -> str:
    """The cutoff date with ``count`` of ``days`` after it."""
    return days[len(days) - count - 1][:10]


@pytest.mark.parametrize(("horizon", "days"), [(5, 29), (21, 42), (21, 125)])
def test_cutoff_test_refuses_too_few_days_for_a_long_horizon(horizon, days) -> None:
    files = _forecast(LONG_OUTCOMES, lambda _: 0.5, horizon=horizon)
    cutoff = _cutoff_leaving(days, LONG_DAYS)
    window = {"target": TARGET, "horizon": horizon, "cutoff": cutoff}
    floor = 6 * horizon
    with pytest.raises(ValueError, match=f"only {days} scored days after .*; {floor} are required"):
        cutoff_test(files, LONG_OUTCOMES, **window)
    # A lower min_days does not lower the floor the horizon sets.
    with pytest.raises(ValueError, match=f"{floor} are required"):
        cutoff_test(files, LONG_OUTCOMES, min_days=2, **window)


def test_cutoff_test_evaluates_a_long_horizon_from_six_times_its_length() -> None:
    window = {"target": TARGET, "horizon": 21, "cutoff": _cutoff_leaving(126, LONG_DAYS)}
    files = _forecast(LONG_OUTCOMES, lambda _: 0.5, horizon=21)
    result = cutoff_test(files, LONG_OUTCOMES, **window)
    ics = daily_ic_series(scores_by_day(files, TARGET, 21), LONG_OUTCOMES).values[-126:]
    assert result.days_after == 126 and result.skill_after_cutoff
    assert result.standard_error_after == pytest.approx(_offset_pooled_error(ics, 21))
    # A higher min_days still applies.
    with pytest.raises(ValueError, match="130 are required"):
        cutoff_test(files, LONG_OUTCOMES, min_days=130, **window)


def test_cutoff_test_scales_the_critical_value_with_z_at_a_long_horizon() -> None:
    files = _forecast(LONG_OUTCOMES, lambda _: 0.1, horizon=21)
    window = {"target": TARGET, "horizon": 21, "cutoff": _cutoff_leaving(126, LONG_DAYS)}
    result = cutoff_test(files, LONG_OUTCOMES, **window)
    # Six windows: t has 5 degrees of freedom, 2.016 at the default z of 1.645.
    edge = result.mean_ic_after / result.standard_error_after * 1.645 / 2.016
    assert edge > 0.0
    assert cutoff_test(files, LONG_OUTCOMES, z=edge * 0.999, **window).skill_after_cutoff
    assert not cutoff_test(files, LONG_OUTCOMES, z=edge * 1.001, **window).skill_after_cutoff


def test_a_long_horizon_without_any_variation() -> None:
    perfect = _files(LONG_OUTCOMES, horizon=21)
    window = {"target": TARGET, "horizon": 21, "cutoff": "2024-12-31"}
    result = cutoff_test(perfect, LONG_OUTCOMES, **window)
    assert result.standard_error_after == 0.0 and result.skill_after_cutoff
    wrong = {day: {n: -v for n, v in row.items()} for day, row in LONG_OUTCOMES.items()}
    assert not cutoff_test(perfect, wrong, **window).skill_after_cutoff
    # Two identical encoders: no gain, no error, no flag.
    head = {"target": TARGET, "horizon": 21, "backtest_end": LONG_DAYS[-1][:10]}
    same = encoder_comparison_rule(perfect, perfect, LONG_OUTCOMES, **head)
    assert same.gain == same.standard_error == 0.0 and not same.leakage_flagged


def test_t_critical_values_round_against_a_pass() -> None:
    # Degrees of freedom between two entries take the lower entry, whose value is larger.
    expected = {5: 2.016, 30: 1.698, 39: 1.698, 40: 1.684, 1000: 1.647, 1001: 1.645}
    assert {df: _t_one_sided_5(df) for df in expected} == expected
    values = [_t_one_sided_5(df) for df in range(5, 1100)]
    assert values == sorted(values, reverse=True)


def _overlapping_outcomes(rng, days, names, horizon: int, drift) -> dict[str, dict[str, float]]:
    """Sums over the next ``horizon`` sessions of independent noise plus ``drift(name)``."""
    panel: dict[str, dict[str, float]] = {day: {} for day in days}
    for name in names:
        path = [0.0]
        for _ in range(len(days) + horizon):
            path.append(path[-1] + rng.gauss(drift(name), 1.0))
        for index, day in enumerate(days):
            panel[day][name] = path[index + horizon] - path[index]
    return panel


def test_noise_rarely_shows_skill_at_a_long_horizon() -> None:
    """Fixed scores against 21-session outcomes: daily ICs as correlated as the windows overlap."""
    rng = random.Random(20261222)
    days, names = LONG_DAYS[-126:], NAMES[:6]
    score = {name: float(rank) for rank, name in enumerate(names)}
    files = _files({day: score for day in days}, horizon=21)
    window = {"target": TARGET, "horizon": 21, "cutoff": "2024-12-31"}

    def passes(count: int, drift) -> int:
        panels = (_overlapping_outcomes(rng, days, names, 21, drift) for _ in range(count))
        return sum(cutoff_test(files, panel, **window).skill_after_cutoff for panel in panels)

    # Nominal 5%, plus about two and a half standard errors of a rate over 400 series.
    assert passes(400, lambda _: 0.0) <= 0.08 * 400
    # A strong signal still passes: names drift in the order of their scores.
    assert passes(20, lambda name: 0.3 * score[name]) == 20


def test_cutoff_test_keeps_the_day_floor_at_a_one_day_horizon() -> None:
    files = _forecast(OUTCOMES, lambda _: 0.5)
    result = cutoff_test(files, OUTCOMES, cutoff=_cutoff_leaving(20), **HEAD)
    assert result.days_after == 20 and result.skill_after_cutoff
    with pytest.raises(ValueError, match="only 19 scored days after .*; 20 are required"):
        cutoff_test(files, OUTCOMES, cutoff=_cutoff_leaving(19), **HEAD)
    few = cutoff_test(files, OUTCOMES, cutoff=_cutoff_leaving(5), min_days=5, **HEAD)
    assert few.days_after == 5
    with pytest.raises(ValueError, match="at least 2"):
        cutoff_test(files, OUTCOMES, cutoff=_cutoff_leaving(20), min_days=1, **HEAD)


@pytest.mark.parametrize(("horizon", "enough"), [(1, 20), (21, 126)])
def test_encoder_comparison_refuses_too_few_days(horizon, enough) -> None:
    earlier = _forecast(LONG_OUTCOMES, lambda _: 0.0, seed=3, producer="old", horizon=horizon)
    later = _forecast(LONG_OUTCOMES, lambda _: 1.0, producer="new", horizon=horizon)
    head = {"target": TARGET, "horizon": horizon}
    result = encoder_comparison_rule(
        earlier, later, LONG_OUTCOMES, backtest_end=LONG_DAYS[enough - 1][:10], **head
    )
    assert result.days == enough and result.leakage_flagged
    with pytest.raises(ValueError, match=f"only {enough - 1} scored days up to .*; {enough} are"):
        encoder_comparison_rule(
            earlier, later, LONG_OUTCOMES, backtest_end=LONG_DAYS[enough - 2][:10], **head
        )


ENDED = set(NAMES[:8])


def _planted_panel() -> dict[str, dict[str, float]]:
    """Names whose lifecycle ends have a label two standard deviations lower."""
    return {
        day: {name: value - 2.0 * (name in ENDED) for name, value in row.items()}
        for day, row in _panel(7).items()
    }


def test_r5_rejects_an_encoding_that_reveals_truncation() -> None:
    outcomes = _planted_panel()
    without = scores_by_day(_forecast(_panel(7), lambda _: 0.2), TARGET, 1)
    leaky = {d: {n: v - 3.0 * (n in ENDED) for n, v in row.items()} for d, row in without.items()}
    result = absence_leakage_test(_files(leaky), _files(without), outcomes, ENDED, **HEAD)
    assert result.rejected and result.planted_ic < -0.3
    assert result.gain > 0.1 and result.gain_survivors == pytest.approx(0.0)
    assert result.gain_from_truncation == pytest.approx(result.gain - result.gain_survivors)


def test_r5_rejects_a_full_panel_gain_that_survivors_exceed() -> None:
    outcomes = _planted_panel()
    without = scores_by_day(_forecast(_panel(7), lambda _: 0.2), TARGET, 1)
    # Absence inputs help on survivors, by more than they help on the full panel.
    helped = {
        day: {n: v + 0.2 * outcomes[day][n] * (n not in ENDED) for n, v in row.items()}
        for day, row in without.items()
    }
    pair = (_files(helped), _files(without), outcomes, ENDED)
    result = absence_leakage_test(*pair, **HEAD)
    assert 0.05 < result.gain < result.gain_survivors and result.gain_from_truncation < 0.0
    assert result.rejected
    # The tolerance applies to the full-panel gain, strictly.
    assert not absence_leakage_test(*pair, tolerance=result.gain, **HEAD).rejected
    assert absence_leakage_test(*pair, tolerance=result.gain - 1e-6, **HEAD).rejected


def test_r5_compares_survivors_on_shared_days_but_judges_every_day() -> None:
    outcomes = _planted_panel()
    without = scores_by_day(_forecast(_panel(7), lambda _: 0.2), TARGET, 1)
    leaky = {d: {n: v - 3.0 * (n in ENDED) for n, v in row.items()} for d, row in without.items()}
    # On the first 30 days all survivors share one outcome, so they have no IC there.
    for day in DAYS[:30]:
        outcomes[day] = {n: v if n in ENDED else 5.0 for n, v in outcomes[day].items()}
    # The leak is on those days only.
    late = {day: (leaky if day in DAYS[:30] else without)[day] for day in DAYS}
    result = absence_leakage_test(_files(late), _files(without), outcomes, ENDED, **HEAD)
    assert result.days == 60 and result.gain > 0.05 and result.rejected
    assert result.gain_survivors == 0.0 and result.gain_from_truncation == 0.0


def test_r5_passes_an_encoding_that_adds_nothing() -> None:
    outcomes = _planted_panel()
    without = _forecast(_panel(7), lambda _: 0.2)
    same = absence_leakage_test(without, without, outcomes, ENDED, **HEAD)
    assert not same.rejected and same.gain == 0.0
    # Reading the absence flag the wrong way round costs skill: no gain, so nothing to reject.
    scores = scores_by_day(without, TARGET, 1)
    wrong = {d: {n: v + 3.0 * (n in ENDED) for n, v in row.items()} for d, row in scores.items()}
    assert not absence_leakage_test(_files(wrong), without, outcomes, ENDED, **HEAD).rejected


def test_r5_refuses_a_panel_that_could_not_show_a_leak() -> None:
    files = _forecast(OUTCOMES, lambda _: 0.2)
    for ended in (ENDED, set(), set(NAMES)):  # no planted link; nobody ends; everybody ends
        with pytest.raises(ValueError, match="does not plant"):
            absence_leakage_test(files, files, _panel(1), ended, **HEAD)


def test_scores_fall_back_to_the_median_and_refuse_mixed_files() -> None:
    rows = quantile_rows(DAYS[0], TARGET, 1, {"a": range(23), "b": range(1, 24)})
    item = ForecastFile("ridge", DAYS[0], tuple(rows), synthetic=True)
    assert scores_by_day([item], TARGET, 1) == {DAYS[0]: {"a": 11.0, "b": 12.0}}
    with pytest.raises(ValueError, match="two files"):
        scores_by_day([item, item], TARGET, 1)
    with pytest.raises(ValueError, match="no residual_return/h5"):
        scores_by_day([item], TARGET, 5)
    with pytest.raises(ValueError, match="one producer"):
        scores_by_day([item, *_files({DAYS[1]: {"a": 1.0}})], TARGET, 1)
    with pytest.raises(ValueError, match="at least one"):
        scores_by_day([], TARGET, 1)
