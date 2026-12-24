"""Trading evaluation: trailing-only factor returns and the HAC control regression."""

from __future__ import annotations

import itertools
import math
import random
import sys
from datetime import date, timedelta
from fractions import Fraction
from pathlib import Path

import pytest

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-evaluation" / "src"),
)

from tessera_trading_evaluation import (  # noqa: E402
    CONTROLS,
    FACTORS,
    EvaluationRefused,
    FactorWindows,
    control_regression,
    default_lag,
    factor_returns,
    ols_hac,
)

LATER = "2030-01-01T00:00:00Z"
SMALL = FactorWindows(
    momentum_lookback=5,
    momentum_skip=2,
    reversal_lookback=2,
    volatility_lookback=3,
    leg_fraction=0.3,
)


def _day(index: int) -> str:
    return (date(2024, 1, 1) + timedelta(days=index)).isoformat()


def _row(name, index, earned, cap, **extra):
    day = _day(index)
    known = f"{day}T22:00:00Z"
    return {
        "date": day,
        "instrument": name,
        "return": earned,
        "market_cap": cap,
        "known_at": known,
        **extra,
    }


def _panel(names=12, sessions=60, sectors="XYZ", seed=3):
    rng = random.Random(seed)
    rows = []
    for i in range(names):
        cap = rng.uniform(1, 100)
        for t in range(sessions):
            earned = rng.gauss(0, 0.02)
            cap *= 1 + earned
            extra = {"sector": sectors[i % len(sectors)]} if sectors else {}
            rows.append(_row(f"N{i:02d}", t, earned, cap, **extra))
    return rows


def _code(call, *args, **kwargs) -> str:
    with pytest.raises(EvaluationRefused) as error:
        call(*args, **kwargs)
    return error.value.code


# -- factors ------------------------------------------------------------------------------


def test_market_size_and_reversal_by_hand():
    caps = {"A": 100, "B": 200, "C": 300, "D": 400}
    earned = {
        "A": (0.03, 0.04),
        "B": (0.01, 0.01),
        "C": (0.02, 0.00),
        "D": (-0.01, -0.01),
    }
    # The caps of the session being explained are absurd: only the earlier ones may be used.
    rows = [_row(n, 0, earned[n][0], caps[n]) for n in caps]
    rows += [_row(n, 1, earned[n][1], 10_000 / caps[n]) for n in caps]
    windows = FactorWindows(reversal_lookback=1, leg_fraction=0.5)
    point = factor_returns(rows, decision_time=LATER, windows=windows)["returns"]
    assert len(point) == 1 and point[0]["date"] == _day(1)
    assert point[0]["market"] == pytest.approx((4 + 2 + 0 - 4) / 1000)
    assert point[0]["size"] == pytest.approx(6 / 300 - (-4 / 700))
    # Last session's losers are D and B, its winners A and C.
    assert point[0]["reversal"] == pytest.approx((-4 + 2) / 600 - 4 / 400)
    assert point[0]["momentum"] is None and point[0]["volatility_timed_momentum"] is None


def test_every_factor_matches_a_direct_computation():
    rows = _panel()
    names = sorted({row["instrument"] for row in rows})
    cell = {(row["instrument"], row["date"]): row for row in rows}

    def value(name, t):
        return cell[name, _day(t)]["return"]

    def leg(chosen, t):
        caps = {n: cell[n, _day(t - 1)]["market_cap"] for n in chosen}
        return sum(caps[n] * value(n, t) for n in chosen) / sum(caps.values())

    def spread(signal, t):
        ranked = sorted(names, key=signal)
        return leg(ranked[-3:], t) - leg(ranked[:3], t)  # floor(12 x 0.3) = 3

    def compounded(start, stop):
        return lambda n: math.prod(1 + value(n, s) for s in range(start, stop))

    def momentum(t):
        return spread(compounded(t - 5, t - 2), t)

    result = factor_returns(rows, decision_time=LATER, windows=SMALL)
    assert [point["date"] for point in result["returns"]] == [_day(t) for t in range(1, 60)]
    for t, point in enumerate(result["returns"], start=1):
        assert point["market"] == pytest.approx(leg(names, t))
        assert point["size"] == pytest.approx(
            -spread(lambda n, t=t: cell[n, _day(t - 1)]["market_cap"], t)
        )
        for label in "XYZ":
            part = [n for n in names if cell[n, _day(0)]["sector"] == label]
            assert point["sector"][label] == pytest.approx(leg(part, t) - leg(names, t))
        assert (point["reversal"] is None) == (t < 2)
        assert (point["momentum"] is None) == (t < 5)
        assert (point["volatility_timed_momentum"] is None) == (t < 8)
        if t >= 2:
            assert point["reversal"] == pytest.approx(-spread(compounded(t - 2, t), t))
        if t >= 5:
            assert point["momentum"] == pytest.approx(momentum(t))
        if t >= 8:
            past = [momentum(s) ** 2 for s in range(t - 3, t)]
            scale = 0.12 / math.sqrt(sum(past) / 3 * 252)
            assert point["volatility_timed_momentum"] == pytest.approx(momentum(t) * scale)
    assert result["factors"]["momentum"] == {
        "status": "available",
        "first_date": _day(5),
        "sessions": 55,
    }


def test_the_documented_default_windows():
    windows = factor_returns(_panel(sessions=3), decision_time=LATER)["windows"]
    assert windows == {
        "momentum_lookback": 252,
        "momentum_skip": 21,
        "reversal_lookback": 21,
        "volatility_lookback": 126,
        "target_volatility": 0.12,
        "periods_per_year": 252,
        "leg_fraction": 0.3,
        "formation_utc": "13:30",
    }


def test_a_row_known_after_the_decision_changes_nothing():
    rows = _panel()
    decided = f"{_day(39)}T23:00:00Z"
    visible = [row for row in rows if row["date"] <= _day(39)]
    expected = factor_returns(visible, decision_time=decided, windows=SMALL)
    assert len(expected["returns"]) == 39
    assert factor_returns(rows, decision_time=decided, windows=SMALL) == expected

    late = {"known_at": f"{_day(39)}T23:00:01Z"}
    intruders = [
        {**_row("N00", 10, 5.0, 1e9), **late},  # a correction of a known row
        {**_row("NEW", 10, 5.0, 1e9), **late},  # a new name, in the past, without a sector
        {**_row("N01", 10, None, None), **late},  # unusable, and still not looked at
    ]
    assert factor_returns(visible + intruders, decision_time=decided, windows=SMALL) == expected
    # The boundary is inclusive.
    intruders[1]["known_at"] = decided
    seen = factor_returns(visible + intruders[1:2], decision_time=decided, windows=SMALL)
    assert seen != expected


def test_earlier_sessions_do_not_depend_on_later_ones():
    rows = _panel()
    whole = factor_returns(rows, decision_time=LATER, windows=SMALL)["returns"]
    part = [row for row in rows if row["date"] <= _day(30)]
    assert factor_returns(part, decision_time=LATER, windows=SMALL)["returns"] == whole[:30]


def test_the_first_release_is_used_even_after_a_correction_is_known():
    rows = _panel()
    expected = factor_returns(rows, decision_time=LATER, windows=SMALL)
    correction = {**rows[70], "return": 0.9, "known_at": f"{_day(50)}T00:00:00Z"}
    assert factor_returns([correction, *rows], decision_time=LATER, windows=SMALL) == expected
    assert (
        _code(factor_returns, [rows[0], *rows], decision_time=LATER, windows=SMALL)
        == "duplicate_row"
    )


def test_a_characteristic_known_after_formation_is_not_used_for_that_session():
    rows = [_row(n, t, 0.01 * (i + 1), 100) for i, n in enumerate("AB") for t in range(3)]
    at_open = {**rows[3], "known_at": f"{_day(1)}T13:30:00Z"}  # B, session 0
    after = {**rows[3], "known_at": f"{_day(1)}T13:30:01Z"}

    def market(changed):
        found = factor_returns([*rows[:3], changed, *rows[4:]], decision_time=LATER)
        return [point["market"] for point in found["returns"]]

    assert market(at_open) == pytest.approx([0.015, 0.015])
    assert market(after) == pytest.approx([0.01, 0.015])


def test_equal_releases_are_refused_in_any_order():
    rows = _panel(sessions=4)
    first = rows[0]
    second = {**first, "return": 0.5, "known_at": f"{_day(2)}T00:00:00Z"}
    # The same instant as ``second``, written with another offset.
    twin = {**second, "return": 0.6, "known_at": f"{_day(2)}T01:00:00+01:00"}
    for order in itertools.permutations((first, second, twin)):
        changed = [*order, *rows[1:]]
        assert _code(factor_returns, changed, decision_time=LATER) == "duplicate_row"
    # Distinct releases are fine in any order, and the earliest is the one used.
    expected = factor_returns(rows, decision_time=LATER)
    third = {**twin, "known_at": f"{_day(3)}T00:00:00Z"}
    for order in itertools.permutations((first, second, third)):
        assert factor_returns([*order, *rows[1:]], decision_time=LATER) == expected
    # Equal releases the decision could not see do not matter.
    decided = f"{_day(1)}T23:00:00Z"
    unseen = factor_returns([second, twin, *rows], decision_time=decided)
    assert unseen == factor_returns(rows, decision_time=decided)


def test_a_window_session_released_after_formation_gives_no_signal():
    # A is the clear winner of session 0, and its session 1 row is on time, so at session 2 it
    # is formed. Only the release of its session 0 row, inside both windows, is late.
    earned = {
        "A": (0.10, 0.0, 0.40),
        "B": (0.03, 0.0, 0.03),
        "C": (0.02, 0.0, 0.02),
        "D": (0.01, 0.0, 0.01),
    }
    windows = FactorWindows(
        momentum_lookback=2, momentum_skip=1, reversal_lookback=2, leg_fraction=0.5
    )

    def last_point(known_at):
        rows = [_row(n, t, earned[n][t], 100) for n in earned for t in range(3)]
        rows[0]["known_at"] = known_at
        return factor_returns(rows, decision_time=LATER, windows=windows)["returns"][1]

    on_time = last_point(f"{_day(2)}T13:30:00Z")
    late = last_point(f"{_day(2)}T13:30:01Z")
    # With A: long A and B, short C and D.
    assert on_time["momentum"] == pytest.approx(0.215 - 0.015)
    assert on_time["reversal"] == pytest.approx(0.015 - 0.215)
    # Without A: three names, one a leg, B against D.
    assert late["momentum"] == pytest.approx(0.03 - 0.01)
    assert late["reversal"] == pytest.approx(0.01 - 0.03)
    # A is still held in the factors that need no window.
    assert late["market"] == on_time["market"] == pytest.approx(0.46 / 4)


def test_volatility_timing_ignores_a_past_value_that_was_not_known_yet():
    windows = FactorWindows(
        momentum_lookback=3,
        momentum_skip=2,
        reversal_lookback=1,
        volatility_lookback=2,
        leg_fraction=0.5,  # every formed name is held
    )

    def points(known_at):
        rows = _panel(sessions=7)
        assert (rows[3]["instrument"], rows[3]["date"]) == ("N00", _day(3))
        rows[3]["known_at"] = known_at
        return [None, *factor_returns(rows, decision_time=LATER, windows=windows)["returns"]]

    # Momentum of session 3 needs N00's return of session 3. Session 5 scales by the momentum
    # of sessions 3 and 4, so that return must be known when session 5 is formed.
    on_time = points(f"{_day(5)}T13:30:00Z")
    late = points(f"{_day(5)}T13:30:01Z")
    timed = "volatility_timed_momentum"
    for found, sessions in ((on_time, (5, 6)), (late, (6,))):
        for t in sessions:
            past = [found[s]["momentum"] ** 2 for s in (t - 2, t - 1)]
            scale = 0.12 / math.sqrt(sum(past) / 2 * 252)
            assert found[t][timed] == pytest.approx(found[t]["momentum"] * scale)
    assert late[5][timed] is None
    # Nothing else changes: the momentum values themselves are all there.
    assert late[5]["momentum"] is not None
    on_time[5][timed] = None
    assert late == on_time


def test_a_held_name_without_a_return_is_counted():
    rows = _panel(sessions=10)
    gone = [r for r in rows if not (r["instrument"] == "N00" and r["date"] >= _day(6))]
    assert factor_returns(rows, decision_time=LATER)["names_without_return"] == 0
    assert factor_returns(gone, decision_time=LATER)["names_without_return"] == 1


def test_a_total_loss_is_a_valid_signal():
    rows = _panel(sessions=10)
    for row in rows:
        if row["instrument"] == "N00" and row["date"] == _day(3):
            row["return"] = -1.0
    assert factor_returns(rows, decision_time=LATER, windows=SMALL)["returns"][4]["reversal"]


def test_factor_inputs_are_checked():
    rows = _panel(sessions=4)

    def code(change=None, **kwargs):
        changed = [{**rows[0], **(change or {})}, *rows[1:]]
        return _code(factor_returns, changed, **{"decision_time": LATER, **kwargs})

    assert code({"known_at": None}) == "known_at_missing"
    assert code({"known_at": "2024-01-01T22:00:00"}) == "time_invalid"
    assert code({"known_at": "2023-12-31T22:00:00Z"}) == "known_before_session"
    assert code({"market_cap": None}) == "market_cap_missing"
    assert code({"market_cap": 0}) == "value_invalid"
    assert code({"return": None}) == "return_missing"
    assert code({"return": -1.5}) == "value_invalid"
    assert code({"market_cap": 10**400}) == "value_invalid"
    assert code({"return": -(10**400)}) == "value_invalid"
    assert code(decision_time="2024-01-01") == "time_invalid"
    assert code(decision_time=f"{_day(0)}T23:00:00Z") == "too_few_sessions"
    for bad in (
        {"momentum_lookback": 0},
        {"momentum_lookback": 21},
        {"leg_fraction": 0.6},
        {"target_volatility": 0},
        {"target_volatility": 10**400},
        {"periods_per_year": 10**400},
        {"formation_utc": "9h"},
    ):
        assert _code(FactorWindows, **bad) == "parameter_invalid"


# -- regression ---------------------------------------------------------------------------


def test_the_intercept_only_hac_error_by_hand():
    # Residuals -1.5 -.5 .5 1.5: gamma0 = 5, gamma1 = 1.25, weight 1/2, so 6.25/16 x 4/3.
    fit = ols_hac([1, 2, 3, 4], {}, lag=1)
    assert fit["alpha"]["estimate"] == pytest.approx(2.5)
    assert fit["alpha"]["std_error"] == pytest.approx(math.sqrt(6.25 / 16 * 4 / 3))
    assert fit["alpha"]["t_stat"] == pytest.approx(2.5 / math.sqrt(6.25 / 12))


@pytest.mark.parametrize("lag", [0, 1, 3])
def test_hac_matches_an_exact_double_sum(lag):
    x = [Fraction(v) for v in (1, 4, 2, 8, 5, 7, 3, 9, 6, 11)]
    y = [Fraction(v) for v in (3, 5, 2, 13, 9, 10, 8, 12, 11, 20)]
    n = len(x)
    sx, sxx, sy = sum(x), sum(v * v for v in x), sum(y)
    sxy = sum(a * b for a, b in zip(x, y, strict=True))
    det = n * sxx - sx * sx
    inverse = [[sxx / det, -sx / det], [-sx / det, n / det]]
    alpha = inverse[0][0] * sy + inverse[0][1] * sxy
    beta = inverse[1][0] * sy + inverse[1][1] * sxy
    residual = [b - alpha - beta * a for a, b in zip(x, y, strict=True)]
    design = [(Fraction(1), a) for a in x]

    def variance(c):
        """(X'X)^-1 [sum over s, t of w(|s - t|) e_s e_t x_s x_t'] (X'X)^-1, at (c, c)."""
        loading = [sum(inverse[c][i] * row[i] for i in range(2)) for row in design]
        total = Fraction(0)
        for s in range(n):
            for t in range(n):
                if abs(s - t) <= lag:
                    weight = 1 - Fraction(abs(s - t), lag + 1)
                    total += weight * residual[s] * residual[t] * loading[s] * loading[t]
        return total * Fraction(n, n - 2)

    fit = ols_hac(y=[float(v) for v in y], columns={"x": [float(v) for v in x]}, lag=lag)
    assert fit["alpha"]["estimate"] == pytest.approx(float(alpha))
    assert fit["betas"]["x"]["estimate"] == pytest.approx(float(beta))
    assert fit["alpha"]["std_error"] == pytest.approx(math.sqrt(variance(0)))
    assert fit["betas"]["x"]["std_error"] == pytest.approx(math.sqrt(variance(1)))
    assert fit["standard_errors"]["lag"] == lag
    assert fit["standard_errors"]["lag_rule"] == "explicit"


def test_the_default_lag_rule():
    assert [default_lag(n) for n in (2, 50, 100, 250, 1000)] == [1, 3, 4, 4, 6]
    fit = ols_hac([float(i % 7) for i in range(100)], {})
    assert fit["standard_errors"]["lag"] == 4
    assert fit["standard_errors"]["lag_rule"] == "floor(4*(T/100)^(2/9))"


def test_regression_refusals_and_an_exact_fit():
    y = [1.0, 3.0, 2.0, 5.0, 4.0, 6.0]
    x = [1.0, 2.0, 3.0, 4.0, 5.0, 7.0]
    double = [2 * v + 1 for v in x]
    assert _code(ols_hac, y, {"x": x, "again": double}) == "design_singular"
    assert _code(ols_hac, y, {"flat": [0.1] * 6}) == "design_singular"
    assert _code(ols_hac, y[:2], {"x": x[:2]}) == "too_few_observations"
    assert _code(ols_hac, y, {"x": x[:5]}) == "series_invalid"
    assert _code(ols_hac, [*y[:5], math.inf], {"x": x}) == "value_invalid"
    for lag in (-1, 6, 1.0, True):
        assert _code(ols_hac, y, {"x": x}, lag=lag) == "parameter_invalid"
    exact = ols_hac(double, {"x": x})
    assert exact["betas"]["x"]["estimate"] == pytest.approx(2.0)
    assert exact["alpha"]["estimate"] == pytest.approx(1.0)
    assert exact["alpha"]["std_error"] == 0.0 and exact["alpha"]["t_stat"] is None


def test_estimates_do_not_depend_on_units():
    rng = random.Random(1)
    x = [rng.gauss(0, 1) for _ in range(40)]
    y = [2 + 3 * v + rng.gauss(0, 1) for v in x]
    plain = ols_hac(y, {"x": x})
    tiny = ols_hac(y, {"x": [v * 1e-9 for v in x]})
    assert tiny["alpha"]["t_stat"] == pytest.approx(plain["alpha"]["t_stat"])
    assert tiny["betas"]["x"]["estimate"] == pytest.approx(plain["betas"]["x"]["estimate"] * 1e9)


# -- controls -----------------------------------------------------------------------------


def _factors(**kwargs):
    return factor_returns(_panel(sessions=120, **kwargs), decision_time=LATER, windows=SMALL)


def _strategy(factors, alpha=0.001, noise=0.0005):
    rng = random.Random(9)
    return [
        {
            "date": p["date"],
            "value": alpha + 0.8 * p["market"] + 0.3 * p["size"] + rng.gauss(0, noise),
        }
        for p in factors["returns"]
    ]


def test_planted_alpha_and_betas_are_recovered():
    factors = _factors()
    result = control_regression(_strategy(factors), factors)
    assert result["controls_complete"] is True
    assert tuple(result["controls"]) == CONTROLS
    assert {item["status"] for item in result["controls"].values()} == {"applied"}
    assert result["controls"]["sector"]["reference_sector"] == "X"
    assert set(result["betas"]) == {*FACTORS, "sector:Y", "sector:Z"}
    assert result["alpha"]["estimate"] == pytest.approx(0.001, abs=3e-4)
    assert result["betas"]["market"]["estimate"] == pytest.approx(0.8, abs=0.05)
    assert result["betas"]["size"]["estimate"] == pytest.approx(0.3, abs=0.05)
    assert result["observations"] == 112  # sessions 8 to 119
    assert result["sessions_with_incomplete_factors"] == 7
    assert result["sessions_without_factors"] == 0


def test_a_missing_sector_is_control_unavailable_and_never_silent():
    factors = _factors(sectors="")
    assert factors["sector"]["status"] == "control_unavailable"
    assert factors["sector"]["reason"] == "sector_missing"
    assert all("sector" not in point for point in factors["returns"])
    result = control_regression(_strategy(factors), factors)
    assert result["controls"]["sector"] == {
        "status": "control_unavailable",
        "reason": "sector_missing",
    }
    assert result["controls_complete"] is False
    assert not any(name.startswith("sector") for name in result["betas"])
    assert result["controls"]["market"]["status"] == "applied"


def test_one_row_without_a_sector_is_enough_to_lose_the_control():
    rows = _panel(sessions=5)
    rows[7]["sector"] = None
    found = factor_returns(rows, decision_time=LATER)["sector"]
    assert found == {
        "status": "control_unavailable",
        "reason": "sector_missing",
        "rows_without_sector": 1,
    }
    single = factor_returns(_panel(sessions=5, sectors="X"), decision_time=LATER)["sector"]
    assert single == {"status": "control_unavailable", "reason": "single_sector"}


def test_a_factor_without_enough_history_is_unavailable_too():
    windows = FactorWindows(momentum_lookback=500, reversal_lookback=2)
    factors = factor_returns(_panel(sessions=120), decision_time=LATER, windows=windows)
    result = control_regression(_strategy(factors), factors)
    for name in ("momentum", "volatility_timed_momentum"):
        assert result["controls"][name] == {
            "status": "control_unavailable",
            "reason": "insufficient_history_or_names",
        }
    assert result["controls_complete"] is False


def test_control_refusals():
    factors = _factors()
    strategy = _strategy(factors)
    # 8 coefficients and 20 residual degrees of freedom need 28 complete sessions.
    assert control_regression(strategy[7:35], factors)["observations"] == 28
    assert _code(control_regression, strategy[7:34], factors) == "too_few_observations"
    assert _code(control_regression, strategy + strategy[:1], factors) == "duplicate_row"
    assert _code(control_regression, [], factors) == "rows_empty"
    assert _code(control_regression, strategy, {}) == "rows_invalid"
    bare = {"returns": [{"date": row["date"]} for row in strategy]}
    assert _code(control_regression, strategy, bare) == "no_controls"
    undated = [{k: v for k, v in factors["returns"][0].items() if k != "date"}]
    for bad in (undated, [{**undated[0], "date": None}], [{**undated[0], "date": ["2024"]}]):
        changed = {**factors, "returns": [*factors["returns"][1:], *bad]}
        assert _code(control_regression, strategy, changed) == "date_invalid"


def test_controls_do_not_mix_evidence_classes():
    factors = {**_factors(), "evidence_class": "revised"}
    strategy = _strategy(factors)
    assert control_regression(strategy, factors)["evidence_class"] == "revised"
    live = [{**row, "evidence_class": "live"} for row in strategy]
    assert _code(control_regression, live, factors) == "mixed_evidence_class"
