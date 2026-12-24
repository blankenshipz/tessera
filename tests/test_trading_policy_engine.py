"""The policy planner, its solver and its inputs (tessera-trading-policy)."""

from __future__ import annotations

import dataclasses
import itertools
import math
import random
import sys
from pathlib import Path

import pytest
from trading_package import trading

trading()
for _name in ("tessera-trading-book", "tessera-trading-forecast", "tessera-trading-policy"):
    _src = Path(__file__).resolve().parents[1] / "packages" / _name / "src"
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

import tessera_trading_book as book  # noqa: E402
import tessera_trading_forecast.records as forecast  # noqa: E402
import tessera_trading_policy as policy  # noqa: E402
from tessera_trading_policy.optimizer import trade_path  # noqa: E402

AS_OF = "2026-01-02T21:00:00Z"
PERIOD = "2026-01-05"
NAMES = tuple("ABCDEF")
SIGMA = 1.2815515655446004  # a normal distribution's 90% quantile


def _history(names=NAMES, sessions=80, seed=1):
    source = random.Random(seed)
    known = tuple(f"2025-{1 + j // 28:02d}-{1 + j % 28:02d}T21:00:00Z" for j in range(sessions))
    shared = [source.gauss(0, 0.008) for _ in range(sessions)]
    return policy.ReturnHistory(
        known, {n: tuple(f + source.gauss(0, 0.015) for f in shared) for n in names}
    )


def _rows(medians, spread=0.015, *, horizon=1, as_of=AS_OF):
    spreads = spread if isinstance(spread, dict) else dict.fromkeys(medians, spread)
    return [
        policy.InputRow(as_of, n, "ret", horizon, "quantile", level, m + z * spreads[n])
        for n, m in medians.items()
        for level, z in (("0.100", -SIGMA), ("0.500", 0.0), ("0.900", SIGMA))
    ]


def _inputs(medians, spread=0.015, **changes):
    fields = {"as_of": AS_OF, "rows": tuple(_rows(medians, spread)), "history": _history()}
    return policy.DecisionInputs(**{**fields, **changes})


MEDIANS = dict(zip(NAMES, (0.006, 0.004, 0.003, 0.001, -0.001, -0.004), strict=True))
HELD = dict.fromkeys(NAMES, 0.15)


def _state(weights=None, period=PERIOD, **market):
    market.setdefault("dollar_volume", dict.fromkeys(NAMES, 1e7))
    state = book.BookState()
    if weights:
        state = state.advance("2026-01-02", weights)
        market.setdefault("returns", dict.fromkeys(weights, 0.0))
    return book.PlanningState(period, state, book.MarketInputs(**market))


def _decide(inputs=None, weights=None, limits=None, envelope=None, market=None, **spec):
    planner = policy.PolicyPlanner(policy.benchmark_spec(**spec), envelope)
    state = _state(weights, **(market or {}))
    planner.plan(inputs or _inputs(MEDIANS), state, limits or book.BookLimits())
    return planner.decisions[PERIOD]


def _refused(code, call):
    with pytest.raises(policy.PolicyError) as caught:
        call()
    assert caught.value.code == code


# Inputs


def test_information_after_the_cutoff_is_refused():
    late = "2026-01-03T21:00:00Z"
    _refused("future_dated_input", lambda: _inputs(MEDIANS, rows=_rows(MEDIANS, as_of=late)))
    history = policy.ReturnHistory((AS_OF, late), {"A": (0.0, 0.0)})
    _refused("future_dated_input", lambda: _inputs(MEDIANS, history=history))
    outcome = policy.ScoredOutcome("A", 1, "2026-01-01T21:00:00Z", late, 1.0, 0.01)
    _refused("future_dated_input", lambda: _inputs(MEDIANS, outcomes=(outcome,)))
    # Inputs that are consistent in themselves but later than the period being planned.
    early = _state(period="2026-01-01")
    planner = policy.PolicyPlanner(policy.benchmark_spec())
    _refused("future_dated_input", lambda: planner.plan(_inputs(MEDIANS), early, book.BookLimits()))


def test_malformed_and_mixed_rows_are_refused():
    rows = _rows(MEDIANS)
    older = _rows({"G": 0.0}, as_of="2026-01-01T21:00:00Z")
    _refused("mixed_forecast_periods", lambda: _inputs(MEDIANS, rows=rows + older))
    other = [dataclasses.replace(r, target="other") for r in _rows({"G": 0.0})]
    _refused("mixed_forecast_targets", lambda: _inputs(MEDIANS, rows=rows + other))
    for bad in (
        [],
        rows + rows[:1],  # twice
        rows[1:],  # a missing quantile
        [dataclasses.replace(rows[0], value=1.0), *rows[1:]],  # crossing
        [dataclasses.replace(rows[0], value=math.nan), *rows[1:]],
        [dataclasses.replace(rows[0], value="1"), *rows[1:]],
        [dataclasses.replace(rows[0], horizon=2), *rows[1:]],
        [dataclasses.replace(rows[0], output_type="mean"), *rows[1:]],
        rows + _rows({"A": 0.01}, horizon=5),  # five sessions for one name only
    ):
        _refused("forecast_input_invalid", lambda bad=bad: _inputs(MEDIANS, rows=bad))


def test_row_order_does_not_matter():
    rows = _rows(MEDIANS)
    assert _inputs(MEDIANS).inputs_digest == _inputs(MEDIANS, rows=rows[::-1]).inputs_digest


def test_a_forecast_file_is_read_by_the_forecast_package():
    made = "2026-01-01T21:00:00Z"  # before the cutoff
    grids = {
        name: [median + 0.01 * (float(level) - 0.5) for level in forecast.QUANTILE_IDS]
        for name, median in MEDIANS.items()
    }
    rows = (
        *forecast.rank_score_rows(made, "ret", 1, MEDIANS),
        *forecast.quantile_rows(made, "ret", 1, grids),
    )
    file = forecast.ForecastFile("unit", made, rows, synthetic=True)
    read = policy.inputs_from_forecast_file(file.to_bytes(), _history(), as_of=AS_OF)
    assert (read.names, read.synthetic) == (NAMES, True)
    assert (read.as_of, read.forecast_as_of) == (AS_OF, made)
    assert read.scores(1) == MEDIANS and len(read.rows) == len(rows)
    for name, median in MEDIANS.items():
        assert read.quantiles(1)[name] == pytest.approx((median - 0.004, median, median + 0.004))

    with pytest.raises(forecast.ForecastRecordError) as caught:
        policy.inputs_from_forecast_file(b"not a forecast file", _history(), as_of=AS_OF)
    assert caught.value.code == "not_json"


def test_a_stale_forecast_keeps_its_own_time_in_the_plan():
    old = "2024-01-02T21:00:00Z"
    stale = _decide(_inputs(MEDIANS, rows=_rows(MEDIANS, as_of=old)))
    assert (stale.plan.as_of, stale.cutoff) == (old, AS_OF)
    fresh = _decide()
    assert fresh.plan.as_of == fresh.cutoff == AS_OF
    assert stale.plan.target_weights == fresh.plan.target_weights
    assert stale.plan.plan_digest != fresh.plan.plan_digest


def test_returns_too_large_to_be_real_are_refused():
    code = "forecast_input_invalid"
    known = _history().known_at
    for size in (1000.1, 1e200, 1.7e308):
        series = (size, *(0.0,) * (len(known) - 1))
        _refused(code, lambda s=series: policy.ReturnHistory(known, {"A": s}))
        for value in (size, -size):
            _refused(code, lambda v=value: _inputs(MEDIANS | {"A": v}))
            _refused(
                code,
                lambda v=value: policy.ScoredOutcome("A", 1, "2025-12-01T21:00:00Z", AS_OF, 1.0, v),
            )
    # The largest accepted values still end in a plan or a coded fallback.
    history = policy.ReturnHistory(known, _history().returns | {"A": (1000.0,) * len(known)})
    wild = _inputs(MEDIANS | {"A": 900.0, "B": -900.0}, 50.0, history=history)
    plan = _decide(wild, HELD).plan
    assert plan.fallback is None or plan.fallback_reason.startswith("solver:")


def test_an_outcome_is_not_known_before_its_horizon_can_have_passed():
    before_open, at_close = "2026-01-05T13:00:00Z", "2026-01-05T21:00:00Z"
    for horizon, made, known in (
        (1, before_open, "2026-01-05T12:00:00Z"),  # before the forecast
        (1, before_open, before_open),
        (5, before_open, "2026-01-05T21:00:00Z"),
        (5, before_open, "2026-01-08T23:00:00Z"),  # Thursday: four sessions at most
        (1, at_close, "2026-01-05T23:00:00Z"),  # the same evening: no session since
        (1, "2026-01-05T17:30:00Z", "2026-01-05T23:00:00Z"),  # the first post-close time
        (5, at_close, "2026-01-09T21:00:00Z"),  # Friday: four sessions at most
    ):
        _refused(
            "forecast_input_invalid",
            lambda h=horizon, m=made, k=known: policy.ScoredOutcome("A", h, m, k, 1.0, 0.01),
        )


@pytest.mark.parametrize(
    ("horizon", "made", "known"),
    [
        # Monday before the open: that day's session is the first.
        (1, "2026-01-05T13:00:00Z", "2026-01-05T21:00:00Z"),
        (5, "2026-01-05T13:00:00Z", "2026-01-09T21:00:00Z"),
        # The last time that may still count the day's session.
        (1, "2026-01-05T17:29:59Z", "2026-01-05T21:00:00Z"),
        # At the close: the first session is the next day's. The bound is in calendar days.
        (1, "2026-01-05T21:00:00Z", "2026-01-06T21:00:00Z"),
        (5, "2026-01-05T21:00:00Z", "2026-01-10T21:00:00Z"),
        # At the close, with an early close at the end.
        (1, "2025-12-01T21:00:00Z", "2025-12-02T18:00:00Z"),
        (5, "2025-12-01T21:00:00Z", "2025-12-08T18:00:00Z"),
    ],
)
def test_an_outcome_known_when_its_horizon_ends_is_accepted(horizon, made, known):
    outcome = policy.ScoredOutcome("A", horizon, made, known, 1.0, 0.01)
    assert (outcome.as_of, outcome.known_at) == (made, known)


# Spec


def test_spec_is_pinned_and_live_is_refused():
    spec = policy.benchmark_spec()
    assert policy.load_policy_spec(spec.to_dict(), expected_digest=spec.spec_digest) == spec
    assert policy.benchmark_spec(risk_aversion=3).spec_digest == spec.spec_digest
    changed = spec.to_dict() | {"risk_aversion": 4.0}
    _refused(
        "policy_spec_digest_mismatch",
        lambda: policy.load_policy_spec(changed, expected_digest=spec.spec_digest),
    )
    _refused("policy_spec_invalid", lambda: policy.load_policy_spec({"mode": "paper"}))
    _refused("policy_spec_invalid", lambda: policy.load_policy_spec(changed | {"extra": 1}))
    for mode in ("live", "LIVE", "live_trading"):
        _refused("live_execution_refused", lambda mode=mode: policy.benchmark_spec(mode=mode))


# Returns, risk and scenarios


def test_later_periods_share_what_the_five_session_forecast_adds():
    rows = _rows({"A": 0.01, "B": 0.0}) + _rows({"A": 0.03, "B": -0.004}, 0.04, horizon=5)
    mapped = policy.map_returns(
        policy.DecisionInputs(AS_OF, tuple(rows), _history()), policy.benchmark_spec()
    )
    assert mapped.expected["A"] == pytest.approx((0.01, 0.005, 0.005))
    assert mapped.expected["B"] == pytest.approx((0.0, -0.001, -0.001))
    later = 0.04 / math.sqrt(5)
    assert mapped.uncertainty["A"] == pytest.approx((0.015, later, later))


def _ranked(outcomes=()):
    rows = [
        policy.InputRow(AS_OF, n, "ret", 1, "rank_score", "score", m) for n, m in MEDIANS.items()
    ]
    return _inputs(MEDIANS, rows=_rows(MEDIANS) + rows, outcomes=outcomes)


def test_rank_sources():
    pinned = policy.benchmark_spec(return_source="pinned_rank", rank_scale_1d=0.01)
    mapped = policy.map_returns(_ranked(), pinned)
    assert mapped.expected["A"][0] == 0.01 and mapped.expected["F"][0] == -0.01

    spec = policy.benchmark_spec(
        return_source="calibrated_rank", calibration_min_dates=10, calibration_half_weight_dates=10
    )

    def outcomes(sign, dates=10):
        return tuple(
            policy.ScoredOutcome(
                n, 1, f"2025-03-{d:02d}T21:00:00Z", f"2025-03-{d + 1:02d}T21:00:00Z", s, sign * r
            )
            for d in range(1, dates + 1)
            for n, s, r in (("A", 1.0, 0.01), ("B", 0.0, -0.01))
        )

    # The raw slope is 0.01; ten dates at a half-weight of ten keep half of it.
    assert policy.map_returns(_ranked(outcomes(1)), spec).slopes["1"] == pytest.approx(0.005)
    assert policy.map_returns(_ranked(outcomes(-1)), spec).is_zero
    with pytest.raises(policy.CannotPlan, match="calibration_insufficient"):
        policy.map_returns(_ranked(outcomes(1, 9)), spec)


def test_a_source_uses_only_the_five_session_rows_it_reads():
    five = {n: 3 * m for n, m in MEDIANS.items()}
    quantiles = _inputs(MEDIANS, rows=(*_ranked().rows, *_rows(five, horizon=5)))
    scored = [
        policy.InputRow(AS_OF, n, "ret", 5, "rank_score", "score", m) for n, m in five.items()
    ]
    scores = _inputs(MEDIANS, rows=(*_ranked().rows, *scored))
    pinned = policy.benchmark_spec(
        return_source="pinned_rank", rank_scale_1d=0.01, rank_scale_5d=0.03
    )
    median = policy.benchmark_spec()
    for inputs, spec, first, later in (
        (quantiles, pinned, 0.01, 0.0),
        (scores, pinned, 0.01, 0.005),
        (scores, median, 0.006, 0.0),
        (quantiles, median, 0.006, 0.003),
    ):
        mapped = policy.map_returns(inputs, spec)
        assert mapped.expected["A"] == pytest.approx((first, later, later))
        assert ("5" in mapped.slopes) == (inputs is scores and spec is pinned)


def test_covariance_is_symmetric_and_positive():
    risk = policy.estimate_risk(_history(), NAMES, policy.benchmark_spec())
    matrix = risk.covariance(NAMES)
    policy.check_covariance(matrix)
    direct = math.fsum(
        0.15 * 0.15 * matrix[i][j] for i in range(len(NAMES)) for j in range(len(NAMES))
    )
    assert risk.variance(HELD) == pytest.approx(direct)
    for bad in ([[1.0, 2.0], [2.0, 1.0]], [[1.0, 0.5], [0.0, 1.0]], [[math.nan]], [[1.0, 0.0]]):
        _refused("risk_model_invalid", lambda bad=bad: policy.check_covariance(bad))


def test_scenarios_are_seeded_and_their_mean_is_the_forecast():
    spec = policy.benchmark_spec()
    returns = policy.map_returns(_inputs(MEDIANS), spec)
    risk = policy.estimate_risk(_history(), NAMES, spec)
    draws = [policy.draw_scenarios(returns, risk, NAMES, count=50, seed=s) for s in (7, 7, 8)]
    assert draws[0] == draws[1] != draws[2]
    assert draws[0].label == "model_derived"
    for k, i in itertools.product(range(3), range(len(NAMES))):
        mean = math.fsum(d[k][i] for d in draws[0].draws) / 50
        assert mean == pytest.approx(returns.expected[NAMES[i]][k], abs=1e-15)


# Solver


def test_trade_path_matches_a_grid_search():
    source = random.Random(3)
    grid = [i / 20 for i in range(21)]
    for _ in range(15):
        wanted = [source.choice(grid) for _ in range(3)]
        start, price = source.choice(grid), source.choice((0.0, 0.05, 0.2))

        def value(path, wanted=wanted, start=start, price=price):
            steps = zip((start, *path), path, strict=False)
            return math.fsum((x - w) ** 2 / 2 for x, w in zip(path, wanted, strict=True)) + (
                price * math.fsum(abs(b - a) for a, b in steps)
            )

        found = trade_path(wanted, start, price, (0.0,) * 3, (0.8, 0.7, 0.9))
        assert all(0.0 <= x <= top for x, top in zip(found, (0.8, 0.7, 0.9), strict=True))
        best = min(value(p) for p in itertools.product(grid[:17], grid[:15], grid[:19]))
        assert value(found) <= best + 1e-12


def _problem(**changes):
    n = 3
    fields = {
        "names": ("A", "B", "C"),
        "start": (0.2, 0.3, 0.0),
        "expected": ((0.004, 0.001, 0.003),) * 2,
        "uncertainty": ((0.0,) * n,) * 2,
        "beta": (1.0, 0.8, 1.2),
        "factor_variance": 1e-4,
        "specific_variance": (2e-4, 1e-4, 3e-4),
        "risk_aversion": 5.0,
        "uncertainty_aversion": 0.0,
        "cost_rate": 0.0005,
        "penalty_rate": 0.0,
        "lower": ((0.0,) * n,) * 2,
        "upper": ((0.6,) * n,) * 2,
        "gross": (0.9, 0.9),
        "sectors": (policy.SectorCap((0, 2), (0.7, 0.7)),),
    }
    return policy.Problem(**{**fields, **changes})


def test_no_nearby_feasible_path_beats_the_solution():
    problem = _problem()
    result = policy.solve(problem, max_iterations=20_000, tolerance=1e-9)
    assert result.status == "solved"
    source = random.Random(5)
    for _ in range(3000):
        size = source.choice((0.1, 0.01, 0.001))
        path = [[w + source.uniform(-size, size) for w in row] for row in result.path]
        feasible = all(
            all(0.0 <= w <= 0.6 for w in row) and sum(row) <= 0.9 and row[0] + row[2] <= 0.7
            for row in path
        )
        if feasible:
            assert policy.evaluate(problem, path).total <= result.objective.total + 1e-9


def test_solver_never_returns_a_partial_answer():
    early = policy.solve(_problem(), max_iterations=1, tolerance=1e-9)
    assert (early.status, early.path, early.objective) == ("max_iterations", None, None)
    stuck = policy.solve(_problem(lower=((0.5,) * 3,) * 2), max_iterations=100, tolerance=1e-7)
    assert (stuck.status, stuck.path) == ("infeasible", None)


# Planner


def test_equal_inputs_give_an_equal_plan():
    first, second = _decide(weights=HELD), _decide(weights=HELD)
    assert first.plan.turnover > 0.0
    assert first.plan.plan_digest == second.plan.plan_digest
    assert first == second


def test_one_plan_a_period():
    planner = policy.PolicyPlanner(policy.benchmark_spec())
    assert isinstance(planner, book.Planner)
    planner.plan(_inputs(MEDIANS), _state(), book.BookLimits())
    with pytest.raises(book.IntraPeriodReplanRefused):
        planner.plan(_inputs(MEDIANS), _state(), book.BookLimits())


def test_zero_signal_trades_nothing():
    flat = dict.fromkeys(NAMES, 0.0)
    held = _decide(_inputs(flat), HELD)
    assert held.solver.status == "no_signal" and held.plan.fallback is None
    assert dict(held.plan.target_weights) == HELD and held.plan.turnover == 0.0
    assert not _decide(_inputs(flat)).plan.target_weights


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"solver_max_iterations": 1}, "solver:max_iterations"),
        ({"risk_min_history": 100}, "inputs:risk_history_insufficient"),
    ],
)
def test_failure_holds_the_book(changes, reason):
    decision = _decide(weights=HELD, **changes)
    plan = decision.plan
    assert (plan.fallback, plan.fallback_reason) == (book.FallbackMode.HOLD, reason)
    assert dict(plan.target_weights) == HELD and plan.turnover == 0.0
    assert not decision.planned_path


def test_envelope_failure_does_not_reach_the_solver():
    envelope = book.EnvelopeConfig(
        version="v1",
        effective_date="2025-12-01",
        max_input_age_sessions=1,
        fallback_mode=book.FallbackMode.HOLD,
    )
    decision = _decide(weights=HELD, envelope=envelope, market={"input_age_sessions": 5})
    assert decision.solver.status == "not_run"
    assert decision.plan.fallback is book.FallbackMode.HOLD
    assert dict(decision.plan.target_weights) == HELD


def test_higher_cost_or_turnover_penalty_never_raises_turnover():
    for name in ("cost_bps_per_side", "turnover_penalty_bps"):
        turnover = [
            _decide(weights=HELD, **{name: bps}).plan.turnover for bps in (0, 5, 10, 20, 40, 80)
        ]
        assert all(b <= a + 1e-6 for a, b in itertools.pairwise(turnover)), (name, turnover)
        assert turnover[-1] < turnover[0]


def test_higher_risk_aversion_never_raises_risk():
    risk = policy.estimate_risk(_history(), NAMES, policy.benchmark_spec())
    variances = [
        risk.variance(_decide(risk_aversion=a).plan.target_weights) for a in (1, 3, 10, 30, 100)
    ]
    assert all(b <= a + 1e-9 for a, b in itertools.pairwise(variances)), variances
    assert 0.0 < variances[-1] < variances[0]


def test_wider_uncertainty_gives_smaller_positions():
    weights = []
    for width in (0.005, 0.03, 0.06, 0.12):
        spread = dict.fromkeys(NAMES, 0.015) | {"A": width}
        decision = _decide(_inputs(MEDIANS, spread), risk_aversion=20.0)
        weights.append(decision.plan.target_weights.get("A", 0.0))
    assert all(b <= a + 1e-6 for a, b in itertools.pairwise(weights)), weights
    assert weights[-1] < weights[0]


def test_bands_widen_with_uncertainty_and_hold_small_changes():
    spec = policy.benchmark_spec()
    widths = policy.band_widths(("A", "B", "C"), {"A": 0.01, "B": 0.1, "C": 9.0}, spec)
    assert spec.band_weight < widths["A"] < widths["B"] < widths["C"] == spec.max_band_weight
    now = {"A": 0.3, "B": 0.3}
    banded = policy.apply_name_bands({"A": 0.303, "B": 0.303}, now, widths)
    assert dict(banded.weights) == {"A": 0.303, "B": 0.3}


def test_plans_respect_every_limit():
    limits = book.BookLimits(
        max_position_weight=0.25,
        max_gross=0.8,
        max_sector_weight=0.4,
        max_turnover=0.3,
        max_participation=0.05,
        capital_usd=1e6,
    )
    sectors = dict(zip(NAMES, "XXYYZZ", strict=True))
    adv = dict.fromkeys(NAMES, 1e7) | {"C": 1e6}
    for held in (None, HELD):
        plan = _decide(
            weights=held, limits=limits, market={"sectors": sectors, "adv_usd": adv}
        ).plan
        target, before = plan.target_weights, plan.previous_weights
        assert plan.fallback is None
        assert all(0.0 <= w <= 0.25 + 1e-9 for w in target.values())
        assert sum(target.values()) <= 0.8 + 1e-9
        assert target.get("A", 0.0) + target.get("B", 0.0) <= 0.4 + 1e-9
        assert plan.turnover <= 0.3 + 1e-9
        assert abs(target.get("C", 0.0) - before.get("C", 0.0)) <= 0.05 + 1e-9


def test_names_that_cannot_be_planned():
    held = HELD | {"G": 0.05}  # no forecast and no history
    volume = dict.fromkeys((*NAMES, "G"), 1e7)
    decision = _decide(weights=held, market={"dollar_volume": volume, "halted": ("F",)})
    assert decision.unmodelled == ("G",)
    assert decision.plan.target_weights["G"] == 0.05
    assert decision.plan.target_weights["F"] == 0.15  # halted, though its forecast is the worst
