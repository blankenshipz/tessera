"""The volatility head: HAR realized-variance forecasts per name and horizon. Synthetic data."""

from __future__ import annotations

import json
import math
import random
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "packages" / "tessera-trading-forecast"
if str(PACKAGE / "src") not in sys.path:
    sys.path.insert(0, str(PACKAGE / "src"))

import tessera_trading_forecast as package  # noqa: E402
from tessera_trading_forecast.baselines import fit_har  # noqa: E402
from tessera_trading_forecast.risk_heads import (  # noqa: E402
    NO_KNOWN_OBSERVATIONS,
    NO_POSITIVE_VARIANCE,
    NO_VARIATION,
    NUMERIC_FAILURE,
    RECENT_WINDOW_INCOMPLETE,
    TOO_FEW_TRAINING_ROWS,
    RealizedVariance,
    har_forecasts,
)

START = datetime(2024, 1, 1, 21, tzinfo=UTC)


def _time(day: int, hours: int = 0) -> str:
    return (START + timedelta(days=day, hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


CALENDAR = [_time(day) for day in range(400)]


def _path(seed: int, length: int, scale: float = 1e-4) -> list[float]:
    """Persistent and positive."""
    rng = random.Random(seed)
    level, out = 1.0, []
    for _ in range(length):
        level = 0.1 + 0.9 * level * math.exp(rng.gauss(0.0, 0.15))
        out.append(scale * level * math.exp(rng.gauss(0.0, 0.3)))
    return out


def _observed(name: str, values: list[float], hours: int = 0) -> list[RealizedVariance]:
    return [
        RealizedVariance(name, CALENDAR[day], value, _time(day, hours))
        for day, value in enumerate(values)
    ]


def _run(observations, day: int, **changes):
    given = {"as_of": CALENDAR[day], "sessions": CALENDAR, "horizons": (1,)}
    return har_forecasts(observations, **{**given, **changes})


def _least_squares(rows: list[list[float]], targets: list[float]) -> list[float]:
    """Ordinary least squares with an intercept: normal equations by Gauss-Jordan elimination."""
    design = [[1.0, *row] for row in rows]
    n = len(design[0])
    system = [
        [math.fsum(r[i] * r[j] for r in design) for j in range(n)]
        + [math.fsum(r[i] * y for r, y in zip(design, targets, strict=True))]
        for i in range(n)
    ]
    for i in range(n):
        pivot = max(range(i, n), key=lambda k: abs(system[k][i]))
        system[i], system[pivot] = system[pivot], system[i]
        system[i] = [cell / system[i][i] for cell in system[i]]
        for k in range(n):
            if k != i:
                factor = system[k][i]
                system[k] = [a - factor * b for a, b in zip(system[k], system[i], strict=True)]
    return [row[-1] for row in system]


@pytest.mark.parametrize("horizon", [1, 3])
def test_the_fit_matches_least_squares_worked_out_here(horizon: int) -> None:
    values = [2.0, 1.0, 4.0, 3.0, 6.0, 2.0, 5.0, 9.0, 4.0, 7.0, 3.0, 8.0, 6.0, 5.0]
    report = _run(
        _observed("aa", values),
        13,
        horizons=(horizon,),
        windows=(1, 2, 4),
        min_training_rows=5,
        ridge_share=1e-12,
    )
    rows, targets = [], []
    for end in range(4, len(values) - horizon + 1):
        rows.append(
            [values[end - 1], sum(values[end - 2 : end]) / 2, sum(values[end - 4 : end]) / 4]
        )
        targets.append(sum(values[end : end + horizon]) / horizon)
    intercept, *slopes = _least_squares(rows, targets)
    (found,) = report.forecasts
    assert found.fit.training_rows == len(rows) == 11 - horizon
    assert found.fit.intercept == pytest.approx(intercept, rel=1e-6)
    assert found.fit.coefficients == pytest.approx(slopes, rel=1e-6)
    assert found.terms == (5.0, 5.5, 5.5)
    expected = intercept + slopes[0] * 5.0 + (slopes[1] + slopes[2]) * 5.5
    assert found.unfloored == pytest.approx(expected, rel=1e-6)
    assert found.variance == found.unfloored and not found.floor_applied
    assert found.fit.first_training_session == CALENDAR[3]
    assert found.fit.last_training_session == CALENDAR[13 - horizon]
    assert found.fit.last_target_session == found.last_session == CALENDAR[13]


def test_the_defaults_equal_the_undated_baseline() -> None:
    values = _path(1, 200)
    report = _run(_observed("aa", values), 199, horizons=(1, 5, 22))
    assert [row.horizon for row in report.forecasts] == [1, 5, 22]
    for row in report.forecasts:
        baseline = fit_har(values, row.horizon)
        assert row.variance == pytest.approx(baseline.forecast(values), rel=1e-12)
        assert row.fit.floor == baseline.floor == min(values)
    assert len({row.variance for row in report.forecasts}) == 3  # a fit of its own per horizon


def test_each_name_has_its_own_fit() -> None:
    first, second = _observed("aa", _path(1, 150)), _observed("bb", _path(2, 150, 1e-2))
    both = _run([*first, *second], 149)
    alone = [_run(rows, 149).forecasts[0] for rows in (first, second)]
    assert list(both.forecasts) == alone
    assert both.variances(1) == {"aa": alone[0].variance, "bb": alone[1].variance}
    assert both.variances(5) == {}


def test_nothing_known_after_as_of_changes_a_fit_or_forecast() -> None:
    values = _path(3, 200)
    honest = _observed("aa", values)
    cut = 120
    base = _run(honest, cut, horizons=(1, 5))
    assert base.forecasts and base.forecasts[0].excluded_not_yet_known == 200 - cut - 1

    changed = [
        RealizedVariance("aa", row.session, row.value * 1e3 + 7.0) if day > cut else row
        for day, row in enumerate(honest)
    ]
    assert _run(changed, cut, horizons=(1, 5)).as_dict() == base.as_dict()
    # Added, removed, or a later restatement of a known session: only the count moves.
    restated = [*honest, RealizedVariance("aa", CALENDAR[50], 9.0, CALENDAR[cut + 1])]
    for rows, excluded in ((restated, 80), (honest[: cut + 1], 0)):
        report = _run(rows, cut, horizons=(1, 5))
        assert report.forecasts == base.forecasts
        assert report.forecasts[0].excluded_not_yet_known == excluded
    assert _run(honest, cut, horizons=(1, 5), sessions=CALENDAR[: cut + 1]) == base
    # The same change to something already known does move the forecast.
    known = [RealizedVariance("aa", CALENDAR[cut], 9.0), *honest[:cut]]
    assert _run(known, cut, horizons=(1, 5)).forecasts != base.forecasts


def test_a_target_that_completes_after_as_of_is_not_trained_on() -> None:
    rows = _observed("aa", _path(4, 200))
    for horizon in (1, 5, 22):
        fit = _run(rows, 120, horizons=(horizon,)).forecasts[0].fit
        assert fit.last_target_session == CALENDAR[120]
        assert fit.last_training_session == CALENDAR[120 - horizon]
        assert fit.training_rows == 121 - 22 - horizon + 1


def test_a_variance_published_later_is_unusable_until_then() -> None:
    rows = _observed("aa", _path(5, 121), hours=12)
    early = _run(rows, 120)
    assert early.forecasts == ()
    assert early.unavailable[0].reason == RECENT_WINDOW_INCOMPLETE
    assert early.unavailable[0].excluded_not_yet_known == 1
    morning = _run(rows, 120, as_of=_time(120, 12))
    assert morning.forecasts[0].last_session == CALENDAR[120]


def test_missing_and_short_names_are_reported_with_counts() -> None:
    long = _observed("aa", _path(6, 150))
    late_start = [
        RealizedVariance("cc", CALENDAR[day], value)
        for day, value in zip(range(100, 150), _path(8, 50), strict=True)
    ]
    report = _run([*long, *late_start], 149, instruments=["dd", "cc", "aa", "bb"])
    assert [row.instrument for row in report.forecasts] == ["aa"]
    reasons = {row.instrument: row for row in report.unavailable}
    assert list(reasons) == ["bb", "cc", "dd"]
    assert reasons["bb"].reason == reasons["dd"].reason == NO_KNOWN_OBSERVATIONS
    assert reasons["cc"].reason == TOO_FEW_TRAINING_ROWS
    assert (reasons["cc"].observations, reasons["cc"].training_rows) == (50, 28)
    assert "30 training rows" in reasons["cc"].detail
    # Two more sessions are exactly enough.
    enough = _observed("cc", _path(8, 52))
    assert _run(enough, 51).forecasts[0].fit.training_rows == 30
    assert _run(enough, 51, horizons=(1, 2)).unavailable[0].horizon == 2


def test_a_gap_is_never_bridged() -> None:
    rows = _observed("aa", _path(9, 200))
    whole = _run(rows, 199).forecasts[0].fit
    gap = [row for row in rows if row.session != CALENDAR[100]]
    fit = _run(gap, 199).forecasts[0].fit
    # The gap spoils the 22 rows with it in their terms and the one with it as the target.
    assert fit.rows_skipped_for_gaps == 23
    assert fit.training_rows == whole.training_rows - 23
    recent = [row for row in rows if row.session != CALENDAR[185]]
    report = _run(recent, 199)
    assert report.forecasts == () and report.unavailable[0].reason == RECENT_WINDOW_INCOMPLETE
    assert "14 are known" in report.unavailable[0].detail
    # A name that stopped trading is not forecast from its old values.
    assert _run(rows[:150], 199).unavailable[0].reason == RECENT_WINDOW_INCOMPLETE


def test_the_floor() -> None:
    values = [2.0, 1.0, 4.0, 3.0, 6.0, 2.0, 5.0, 9.0, 4.0, 7.0, 3.0, 8.0, 6.0, 5.0]
    small = {"windows": (1, 2, 4), "min_training_rows": 5}
    rows = _observed("aa", values)
    free = _run(rows, 13, **small).forecasts[0]
    assert free.fit.floor == 1.0
    raised = _run(rows, 13, floor=50.0, **small).forecasts[0]
    assert raised.floor_applied and raised.variance == 50.0
    assert raised.unfloored == free.unfloored
    # A steep decline extrapolates below zero; the smallest positive training variance holds.
    falling = [100.0 - 7.0 * day + (day % 3) for day in range(14)] + [0.5, 0.0]
    low = _run(_observed("aa", falling), 15, **small).forecasts[0]
    assert low.unfloored < 0.5 and low.floor_applied and low.variance == 0.5


def test_histories_without_information_are_reported() -> None:
    assert _run(_observed("aa", [0.0] * 80), 79).unavailable[0].reason == NO_POSITIVE_VARIANCE
    assert _run(_observed("aa", [0.1] * 80), 79).unavailable[0].reason == NO_VARIATION


def test_extreme_variances_do_not_abort_the_other_names() -> None:
    fine = _observed("aa", _path(1, 80))
    alone = _run(fine, 79).forecasts
    huge = [value * 1e4 for value in _path(2, 80)]
    spike = [*_path(3, 79), 1e200]  # in the last target and today's terms only
    for values in ([v * 1e160 for v in huge], [v * 1e306 for v in huge], spike):
        report = _run([*fine, *_observed("bb", values)], 79)
        assert report.forecasts == alone
        (row,) = report.unavailable
        assert (row.instrument, row.reason, row.training_rows) == ("bb", NUMERIC_FAILURE, 58)
        json.dumps(report.as_dict(), allow_nan=False)


def test_terms_outside_the_training_range_are_marked() -> None:
    values = _path(12, 150)
    inside = _run(_observed("aa", [*values, sorted(values)[75]]), 150).forecasts[0]
    assert not inside.extrapolated and inside.as_dict()["extrapolated"] is False
    for extreme in (max(values) * 2, min(values) / 2):
        assert _run(_observed("aa", [*values, extreme]), 150).forecasts[0].extrapolated


def test_the_age_of_the_calendar_is_reported() -> None:
    rows = _observed("aa", _path(1, 80))
    current = _run(rows, 79)
    assert current.last_session == CALENDAR[79] and current.days_since_last_session == 0.0
    stale = _run(rows, 79, as_of=_time(179, 12), sessions=CALENDAR[:80])
    assert stale.forecasts[0].variance == current.forecasts[0].variance
    assert stale.last_session == CALENDAR[79] and stale.days_since_last_session == 100.5
    assert stale.as_dict()["days_since_last_session"] == 100.5
    empty = _run([], 0, sessions=[], instruments=["aa"])
    assert empty.last_session is None and empty.days_since_last_session is None


def test_input_order_does_not_matter_and_the_output_is_json() -> None:
    rows = [*_observed("aa", _path(10, 150)), *_observed("bb", _path(11, 150)[:40])]
    first = _run(rows, 149, horizons=(1, 5), instruments=["aa", "bb"])
    random.Random(0).shuffle(rows)
    again = _run(rows, 149, horizons=(1, 5), instruments=["bb", "aa"])
    text = json.dumps(first.as_dict(), allow_nan=False)
    assert again == first and json.dumps(again.as_dict(), allow_nan=False) == text
    fit = json.loads(text)["forecasts"][0]["fit"]
    assert (fit["method"], fit["version"], fit["windows"]) == ("har_direct_ridge", 1, [1, 5, 22])


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"windows": (1, 5, 5)}, "strictly increasing"),
        ({"windows": (0, 5, 22)}, "whole number"),
        ({"windows": (1, 5)}, "daily, a weekly and a monthly"),
        ({"horizons": ()}, "non-empty"),
        ({"horizons": (True,)}, "whole number"),
        ({"min_training_rows": 4}, "at least 5"),
        ({"ridge_share": 0.0}, "ridge_share"),
        ({"floor": 0.0}, "floor"),
        ({"floor": math.nan}, "floor"),
        ({"instruments": "aa"}, "collection"),
        ({"instruments": ["aa", "a a"]}, "'a a' is not an instrument id"),
        ({"instruments": [None]}, "None is not an instrument id"),
        ({"instruments": [["aa"]]}, "not an instrument id"),
        ({"as_of": "2024-01-01"}, "time_invalid"),
        ({"sessions": [CALENDAR[1], CALENDAR[0]]}, "strictly increasing"),
        ({"sessions": CALENDAR[1:]}, "not one of the sessions"),
    ],
)
def test_bad_settings_are_refused(changes: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _run(_observed("aa", _path(1, 80)), 79, **changes)


def test_bad_observations_are_refused() -> None:
    for value in (-1.0, math.nan, math.inf, True, "1"):
        with pytest.raises(ValueError):
            RealizedVariance("aa", CALENDAR[0], value)
    with pytest.raises(ValueError, match="before the session ended"):
        RealizedVariance("aa", CALENDAR[1], 1.0, CALENDAR[0])
    with pytest.raises(ValueError, match="instrument id"):
        RealizedVariance("a a", CALENDAR[0], 1.0)
    assert RealizedVariance("aa", CALENDAR[0], 1).known_at == CALENDAR[0]
    rows = _observed("aa", _path(1, 80))
    with pytest.raises(ValueError, match="two variances"):
        _run([*rows, rows[3]], 79)


def test_the_package_exports_resolve() -> None:
    assert len(set(package.__all__)) == len(package.__all__)
    assert all(hasattr(package, name) for name in package.__all__)
    assert package.har_forecasts is har_forecasts
