"""Limits, risk guard, operating envelope and the plan-vs-actual chain (tessera-trading-book)."""

from __future__ import annotations

import ast
import dataclasses
import inspect
import math
import random
import sys
from pathlib import Path

import pytest
from trading_package import trading

trading()
_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-trading-book" / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import tessera_trading_book as book  # noqa: E402
from tessera_trading_book import guard as guard_module  # noqa: E402

HOLD, WIND_DOWN = book.FallbackMode.HOLD, book.FallbackMode.WIND_DOWN
D1, D2, D3, D4 = "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"
FORECAST_WORDS = (
    "forecast", "score", "predict", "rank", "alpha", "signal", "model", "expected", "view",
)  # fmt: skip


def _found(findings):
    return {(f.limit, f.subject, f.status) for f in findings}


def _random_book(rng, names="ABCDEFGH", gross=1.0):
    raw = {s: rng.random() for s in names if rng.random() < 0.7}
    total = math.fsum(raw.values()) * 1.0001 or 1.0
    return {s: gross * w / total for s, w in raw.items()}


# Limits


def test_no_limit_value_is_built_in():
    optional = {f.name: f.default for f in dataclasses.fields(book.BookLimits)}
    assert optional.pop("turnover_convention") == "half_sum"
    assert optional.pop("mandatory") == frozenset()
    assert set(optional.values()) == {None}
    for field in dataclasses.fields(book.GuardLimits):
        assert field.default is None or field.name == "fallback_mode"
    final, report = book.enforce_limits({"A": 1.0}, {"B": 1.0}, book.BookLimits())
    assert final == {"A": 1.0} and report.findings == ()


@pytest.mark.parametrize("cap", [0.2, 0.35])
def test_position_and_gross_limits_cut_to_cash(cap):
    target = {"A": 0.6, "B": 0.1}
    final, report = book.enforce_limits(target, {}, book.BookLimits(max_position_weight=cap))
    assert final == pytest.approx({"A": cap, "B": 0.1})  # B is not topped up
    assert report.cash == pytest.approx(0.9 - cap)
    assert _found(report.findings) == {("position", "A", "bound")}

    final, report = book.enforce_limits(target, {}, book.BookLimits(max_gross=cap))
    assert final == pytest.approx({"A": cap * 6 / 7, "B": cap / 7})
    assert _found(report.findings) == {("gross", "book", "bound")}


def test_sector_limit_applies_only_with_a_sector_mapping():
    limits = book.BookLimits(max_sector_weight=0.3)
    target = {"A": 0.4, "B": 0.2, "C": 0.4}
    final, report = book.enforce_limits(target, {}, limits)
    assert final == target and report.findings == () and report.unclassified == ()

    final, report = book.enforce_limits(target, {}, limits, sectors={"A": "tech", "B": "tech"})
    assert final == pytest.approx({"A": 0.2, "B": 0.1, "C": 0.4})
    assert _found(report.findings) == {("sector", "tech", "bound")}
    assert report.unclassified == ("C",)
    # A mapping without a limit does nothing either.
    assert book.enforce_limits(target, {}, book.BookLimits(), sectors={"A": "tech"})[0] == target


@pytest.mark.parametrize(("convention", "cap"), [("half_sum", 0.25), ("sum_abs", 0.5)])
def test_turnover_limit_moves_part_of_the_way(convention, cap):
    limits = book.BookLimits(max_turnover=cap, turnover_convention=convention)
    final, report = book.enforce_limits({"B": 1.0}, {"A": 1.0}, limits)
    assert final == pytest.approx({"A": 0.75, "B": 0.25})
    assert report.traded_fraction == pytest.approx(0.25)
    assert _found(report.findings) == {("turnover", "book", "bound")}


def test_participation_limit_caps_each_trade_by_its_adv():
    limits = book.BookLimits(max_participation=0.1, capital_usd=1e6)
    adv = {"A": 1e6, "B": 3e6}
    final, report = book.enforce_limits({"A": 0.5, "B": 0.2, "C": 0.2}, {}, limits, adv_usd=adv)
    assert final == pytest.approx({"A": 0.1, "B": 0.2})  # C has no known ADV, so no trade
    assert _found(report.findings) == {
        ("participation", "A", "bound"),
        ("participation", "C", "bound"),
    }
    with pytest.raises(ValueError, match="capital_usd"):
        book.BookLimits(max_participation=0.1)


def test_soft_limits_relax_instead_of_forcing_a_forbidden_trade():
    current = {"A": 0.9, "B": 0.1}
    limits = book.BookLimits(
        max_position_weight=0.5, max_gross=0.6, max_sector_weight=0.4, max_turnover=0.0
    )
    final, report = book.enforce_limits(
        {"C": 1.0}, current, limits, sectors=dict.fromkeys("ABC", "tech")
    )
    assert final == current
    assert report.do_nothing_feasible and report.traded_fraction == 0.0
    assert _found(report.with_status("relaxed")) == {
        ("position", "A", "relaxed"),
        ("gross", "book", "relaxed"),
        ("sector", "tech", "relaxed"),
    }
    assert report.with_status("unresolved") == ()


@pytest.mark.parametrize("seed", range(40))
def test_doing_nothing_is_always_feasible_under_soft_limits(seed):
    rng = random.Random(seed)
    current, target = _random_book(rng), _random_book(rng)
    limits = book.BookLimits(
        max_position_weight=rng.random() * 0.3,
        max_gross=rng.random(),
        max_sector_weight=rng.random() * 0.5,
        max_turnover=rng.random() * 0.3,
        max_participation=rng.random() * 0.1,
        capital_usd=1e6,
    )
    sectors = {s: rng.choice(["x", "y"]) for s in "ABCDEFGH"}
    adv = {s: rng.random() * 1e7 for s in "ABCDEFGH"}
    assert book.do_nothing_feasible(current, limits)
    final, report = book.enforce_limits(target, current, limits, sectors=sectors, adv_usd=adv)
    assert report.do_nothing_feasible
    # The trade limits hold whatever the other soft limits wanted.
    legs = book.period_legs(current, final, "half_sum")
    assert legs.turnover <= limits.max_turnover + 1e-9
    for name, change in book.weight_changes(current, final).items():
        assert abs(change) * 1e6 <= limits.max_participation * adv[name] + 1e-3
    stuck = dataclasses.replace(limits, max_turnover=0.0)
    kept, _ = book.enforce_limits(target, current, stuck, sectors=sectors, adv_usd=adv)
    assert kept == pytest.approx(current)


def test_a_mandatory_limit_is_met_outside_the_turnover_limit():
    limits = book.BookLimits(
        max_position_weight=0.5, max_turnover=0.0, mandatory=frozenset({"position"})
    )
    assert not book.do_nothing_feasible({"A": 0.8}, limits)
    final, report = book.enforce_limits({"A": 0.8}, {"A": 0.8}, limits)
    assert final == {"A": 0.5} and not report.do_nothing_feasible
    assert ("position", "A", "mandatory_trim") in _found(report.findings)
    frozen, report = book.enforce_limits({"A": 0.8}, {"A": 0.8}, limits, frozen=["A"])
    assert frozen == {"A": 0.8}
    assert ("position", "A", "unresolved") in _found(report.findings)
    for bad in ({"mandatory": {"gross"}}, {"mandatory": {"turnover"}, "max_turnover": 0.1}):
        with pytest.raises(ValueError, match="mandatory"):
            book.BookLimits(**bad)


def test_float_noise_is_never_trimmed_from_a_frozen_name():
    # The largest weight is frozen and the three sum to one float step over 1.
    current = {"A": 0.7, "B": 0.2, "C": 0.1 + 2e-16}
    assert math.fsum(current.values()) > 1.0
    final, _ = book.enforce_limits(current, current, book.BookLimits(), frozen=["A"])
    assert final["A"] == 0.7 and math.fsum(final.values()) <= 1.0
    final, _ = book.enforce_limits(current, current, book.BookLimits(), frozen=[*"ABC"])
    assert final == current


# Risk guard: what it can see


def _guard_callables():
    for name, item in vars(guard_module).items():
        if getattr(item, "__module__", None) != guard_module.__name__:
            continue
        if inspect.isfunction(item):
            yield name, item
        elif inspect.isclass(item):
            yield name, item
            for attribute, raw in vars(item).items():
                method = raw.fget if isinstance(raw, property) else getattr(raw, "__func__", raw)
                if inspect.isfunction(method):
                    yield f"{name}.{attribute}", method


def test_no_guard_signature_accepts_a_forecast():
    seen = dict(_guard_callables())
    assert {"apply_guard", "mark_positions", "GuardLimits", "WindDownSchedule.linear"} <= set(seen)
    for name, item in seen.items():
        for parameter in inspect.signature(item).parameters.values():
            words = f"{parameter.name} {parameter.annotation}".lower()
            assert not [w for w in FORECAST_WORDS if w in words], f"{name}: {parameter}"
            if item.__module__ == guard_module.__name__ and inspect.isfunction(item):
                generated = name.rsplit(".", 1)[-1].startswith("__")
                if not generated:  # no catch-all could smuggle one in
                    assert parameter.kind not in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD)
    assert set(inspect.signature(book.apply_guard).parameters) == {
        "period", "positions", "prices", "previous_prices", "limits", "state", "proposed",
    }  # fmt: skip


def _imports(module):
    """``(package siblings, absolute modules)`` a module's source imports, at any depth."""
    siblings, absolute = set(), set()
    path = _SRC / "tessera_trading_book" / f"{module}.py"
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            absolute |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            absolute.add(node.module)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 1
            siblings |= {node.module} if node.module else {alias.name for alias in node.names}
        elif isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute)):
            called = getattr(node.func, "id", getattr(node.func, "attr", ""))
            assert called not in {"__import__", "import_module"}
    return siblings, absolute


def test_guard_source_imports_no_forecast_module():
    assert _imports("guard")[0] == {"_canon", "weights"}
    pending, reached = ["guard"], set()
    while pending:
        module = pending.pop()
        if module in reached:
            continue
        reached.add(module)
        siblings, absolute = _imports(module)
        pending.extend(siblings)
        roots = {name.split(".")[0] for name in absolute}
        assert roots <= sys.stdlib_module_names | {"__future__"}, (module, roots)
        assert not [n for n in siblings | absolute for w in FORECAST_WORDS if w in n]
    assert reached == {"guard", "_canon", "weights"}


# Risk guard: what it does


def _guard(positions, limits, *, proposed=None, state=None, period=D1, before=None, **prices):
    names = {*positions, *(proposed or {})}
    return book.apply_guard(
        period=period,
        positions=positions,
        prices={**dict.fromkeys(names, 10.0), **prices},
        previous_prices=before or dict.fromkeys(names, 10.0),
        limits=limits,
        state=state or book.GuardState(),
        proposed=proposed,
    )


def test_guard_makes_the_smallest_trim_that_fixes_the_breach():
    held = {"A": 0.6, "B": 0.3}
    output, _ = _guard(held, book.GuardLimits(max_position_weight=0.5))
    assert output.weights == {"A": 0.5, "B": 0.3} and output.unresolved == {}
    (record,) = output.interventions
    assert record.reason == "max_position_weight" and record.fallback_mode is None
    assert record.trim_amounts == pytest.approx({"A": 0.1})

    output, _ = _guard(held, book.GuardLimits(max_gross=0.45))
    assert output.weights == pytest.approx({"A": 0.3, "B": 0.15})  # exactly to the limit

    shock = book.GuardLimits(max_price_shock=0.2, shock_max_weight=0.1)
    for price in (7.0, 13.0):
        output, _ = _guard(held, shock, A=price)
        assert output.weights == {"A": 0.1, "B": 0.3}
        assert output.interventions[0].reason == "price_shock"

    output, _ = _guard(held, book.GuardLimits(max_position_weight=0.6, max_gross=0.9))
    assert output.weights == held and output.interventions == ()


def test_guard_cannot_trade_an_unpriced_name_and_says_what_is_left():
    limits = book.GuardLimits(max_position_weight=0.5, max_gross=0.65)
    output, _ = _guard({"A": 0.6, "B": 0.3}, limits, proposed={"A": 0.7, "B": 0.3}, A=None)
    assert output.weights == pytest.approx({"A": 0.6, "B": 0.05})
    assert output.unresolved == {"max_position_weight": 0.6}
    assert [r.reason for r in output.interventions] == ["unpriced", "max_gross"]


def test_drawdown_falls_back_to_hold_and_blocks_only_buys():
    limits = book.GuardLimits(max_drawdown=0.1)
    held = {"A": 0.5, "B": 0.4}
    state = book.mark_positions(
        book.GuardState(), held, {"A": 10.0, "B": 10.0}, {"A": 7.0, "B": 10.0}
    )
    assert state.last_return == pytest.approx(-0.15) and state.drawdown == pytest.approx(0.15)
    proposed = {"A": 0.6, "B": 0.2, "C": 0.1}
    output, after = _guard(held, limits, proposed=proposed, state=state)
    assert output.weights == {"A": 0.5, "B": 0.2}  # the planned sale goes through
    assert (output.interventions[0].reason, output.interventions[0].fallback_mode) == (
        "max_drawdown",
        HOLD,
    )
    assert after == state
    # Holding a book that wants no buys is still recorded.
    output, _ = _guard(held, limits, state=state)
    assert output.weights == held and output.interventions[0].trim_amounts == {}


def test_wind_down_follows_its_preset_schedule_and_latches():
    limits = book.GuardLimits(
        max_period_loss=0.1, fallback_mode=WIND_DOWN, wind_down=book.WindDownSchedule((0.5, 0.2, 0))
    )
    held, state = {"A": 0.6, "B": 0.2}, book.GuardState(nav=0.8, last_return=-0.2)
    grosses = []
    for period in (D1, D2, D3, D4):
        output, state = _guard(held, limits, state=state, period=period)
        again, same = _guard(held, limits, state=state, period=period)
        assert (again, same) == (output, state)  # one step a period however often it runs
        held = dict(output.weights)
        grosses.append(math.fsum(held.values()))
        state = dataclasses.replace(state, last_return=0.0)  # the loss is over; it still runs
        assert output.interventions[0].fallback_mode is WIND_DOWN
    assert grosses == pytest.approx([0.4, 0.16, 0.0, 0.0])
    # A plan cannot buy its way back in.
    output, _ = _guard({}, limits, proposed={"A": 0.5}, state=state, period="2026-01-09")
    assert output.weights == {}

    assert book.WindDownSchedule.linear(4).fractions == (0.75, 0.5, 0.25, 0.0)
    for bad in ((), (0.5,), (0.2, 0.5, 0.0)):
        with pytest.raises(ValueError):
            book.WindDownSchedule(bad)
    with pytest.raises(ValueError, match="wind_down"):
        book.GuardLimits(fallback_mode=WIND_DOWN)


def test_a_wind_down_reports_what_frozen_names_kept_it_from_cutting():
    limits = book.GuardLimits(
        max_period_loss=0.1, fallback_mode=WIND_DOWN, wind_down=book.WindDownSchedule((0.5, 0))
    )
    held, state = {"A": 0.6, "B": 0.2}, book.GuardState(nav=0.8, last_return=-0.2)
    output, state = _guard(held, limits, state=state, A=None)
    assert output.weights == {"A": 0.6}
    assert output.unresolved == pytest.approx({"wind_down_shortfall": 0.2})  # 0.6 held, 0.4 due
    output, state = _guard(output.weights, limits, state=state, period=D2, A=None)
    assert output.unresolved == pytest.approx({"wind_down_shortfall": 0.6})
    output, _ = _guard(output.weights, limits, state=state, period=D3)  # A trades again
    assert output.weights == {} == output.unresolved


def test_intervention_records_are_immutable():
    output, _ = _guard({"A": 0.6}, book.GuardLimits(max_position_weight=0.5))
    record = output.interventions[0]
    assert isinstance(output.interventions, tuple)
    assert (record.period, record.pre_weights, record.post_weights) == (D1, {"A": 0.6}, {"A": 0.5})
    with pytest.raises(dataclasses.FrozenInstanceError):
        record.reason = "other"
    for mapping in (record.pre_weights, record.post_weights, record.trim_amounts, output.weights):
        with pytest.raises(TypeError):
            mapping["A"] = 1.0


@pytest.mark.parametrize("seed", range(60))
def test_guard_never_adds_exposure_or_opens_a_name(seed):
    rng = random.Random(seed)
    held = _random_book(rng, gross=rng.random())
    proposed = _random_book(rng) if seed % 3 else None
    start = held if proposed is None else proposed
    mode = rng.choice([HOLD, WIND_DOWN])
    limits = book.GuardLimits(
        max_position_weight=rng.random() * 0.4,
        max_gross=rng.random(),
        max_drawdown=0.1,
        max_period_loss=0.05,
        max_price_shock=0.2,
        shock_max_weight=rng.random() * 0.1,
        fallback_mode=mode,
        wind_down=book.WindDownSchedule.linear(3) if mode is WIND_DOWN else None,
    )
    state = book.GuardState(nav=rng.uniform(0.8, 1.0), last_return=rng.uniform(-0.1, 0.1))
    prices = {s: rng.choice([None, rng.uniform(5, 15)]) for s in "ABCDEFGH"}
    output, _ = _guard(held, limits, proposed=proposed, state=state, **prices)
    assert set(output.weights) <= set(start)
    assert all(w <= start[s] for s, w in output.weights.items())
    running = start
    for record in output.interventions:  # the records account for every change, in order
        assert record.pre_weights == running
        assert all(cut > 0.0 for cut in record.trim_amounts.values())
        running = record.post_weights
    assert running == output.weights


# Operating envelope


def _config(**overrides):
    settings = {
        "version": "v1", "effective_date": D1, "max_input_age_sessions": 1,
        "min_dollar_volume": 100.0, "vol_min": 0.1, "vol_max": 0.4,
    }  # fmt: skip
    return book.EnvelopeConfig(**{**settings, **overrides})


NAMES = [f"S{i:02d}" for i in range(50)]


def _inputs(**overrides):
    settings = {
        "universe": NAMES, "covered": NAMES, "dollar_volume": dict.fromkeys(NAMES, 1e6),
        "input_age_sessions": 1, "market_volatility": 0.2,
    }  # fmt: skip
    return {**settings, **overrides}


def _check(config=None, period=D1, held=(), **overrides):
    inputs = book.EnvelopeInputs(**_inputs(**overrides))
    return book.check_envelope(config or _config(), inputs, period, held=held)


def test_envelope_config_is_dated_versioned_and_digested():
    config = _config()
    assert len(config.config_digest()) == 64 and config.config_digest() == _config().config_digest()
    changed = [
        _config(version="v2"),
        _config(effective_date=D2),
        _config(min_coverage=0.99),
        _config(low_overlap=book.LowOverlapRule(0.5, 0.2)),
    ]
    assert len({c.config_digest() for c in [config, *changed]}) == 5
    report = _check()
    assert (report.config_version, report.config_digest) == ("v1", config.config_digest())
    with pytest.raises(ValueError, match="takes effect"):
        _check(period="2026-01-02")
    for bad in ({"version": ""}, {"effective_date": "Jan 5"}, {"vol_max": None}):
        with pytest.raises(ValueError):
            _config(**bad)


def _planned(envelope, held=None, period=D2, scored=NAMES, **overrides):
    """One plan over ``NAMES``, best first, with an equal-weight book in ``held``."""
    state = book.BookState()
    if held:
        state = state.advance(D1, dict.fromkeys(held, 0.9 / len(held)))
    market = _inputs(**overrides)
    market["returns"] = dict.fromkeys(held or (), 0.0)
    planner = book.RankBufferPlanner(book.PlannerConfig(cost_bps_per_side=10), envelope)
    scores = {s: float(-i) for i, s in enumerate(scored)}
    inputs = book.MarketInputs(**market)
    return planner.plan(scores, book.PlanningState(period, state, inputs), book.BookLimits())


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"halted": ["S03"]}, "halted"),
        ({"open_corporate_actions": ["S03"]}, "open_corporate_action"),
        ({"dollar_volume": dict.fromkeys(NAMES, 1e6) | {"S03": 99.0}}, "below_liquidity_floor"),
        ({"dollar_volume": dict.fromkeys(NAMES, 1e6) | {"S03": 0.0}}, "no_dollar_volume"),
    ],
)
def test_a_name_failure_drops_only_that_name(overrides, reason):
    report = _check(**overrides)
    assert report.name_failures == {"S03": (reason,)}
    assert report.system_ok and report.fallback is None
    clean, plan = _planned(_config()), _planned(_config(), covered=NAMES, **overrides)
    assert plan.fallback is None and plan.excluded == {"S03": (reason,)}
    assert set(clean.target_weights) - set(plan.target_weights) == {"S03"}
    assert set(plan.target_weights) < set(clean.target_weights)


def test_a_held_name_that_cannot_trade_is_frozen_and_an_illiquid_one_is_sold():
    held = ["S01", "S40"]
    halted = _planned(_config(), held=held, halted=["S40"])
    assert halted.target_weights["S40"] == halted.previous_weights["S40"]
    thin = _planned(_config(), held=held, dollar_volume=dict.fromkeys(NAMES, 1e6) | {"S01": 1.0})
    assert "S01" not in thin.target_weights and thin.fallback is None


@pytest.mark.parametrize(
    ("overrides", "check"),
    [
        ({"input_age_sessions": 2}, "input_freshness"),
        ({"input_age_sessions": None}, "input_freshness"),
        ({"covered": NAMES[:48]}, "universe_coverage"),  # 96%
        ({"universe": [], "covered": []}, "universe_coverage"),
        ({"market_volatility": 0.41}, "market_volatility"),
        ({"market_volatility": 0.09}, "market_volatility"),
        ({"market_volatility": None}, "market_volatility"),
    ],
)
def test_a_system_failure_switches_the_whole_book_to_the_fallback(overrides, check):
    report = _check(**overrides)
    assert [c.check for c in report.system_checks if c.status == "fail"] == [check]
    assert report.fallback is HOLD and not report.system_ok

    held = ["S01", "S45"]  # S45 would be sold on rank
    plan = _planned(_config(), held=held, **overrides)
    assert (plan.fallback, plan.fallback_reason) == (HOLD, f"envelope:{check}")
    assert plan.target_weights == plan.previous_weights and plan.turnover == 0.0

    schedule = book.WindDownSchedule((0.5, 0.0))
    winding = _planned(_config(fallback_mode=WIND_DOWN, wind_down=schedule), held=held, **overrides)
    assert winding.fallback is WIND_DOWN
    assert math.fsum(winding.target_weights.values()) == pytest.approx(0.45)
    assert set(winding.target_weights) == set(held)


@pytest.mark.parametrize("scored", [[], NAMES[:25], NAMES[:48]])
def test_a_truncated_forecast_falls_back_instead_of_selling_the_book(scored):
    held = ["S01", "S45"]
    plan = _planned(_config(), held=held, covered=None, scored=scored)
    assert (plan.fallback, plan.fallback_reason) == (HOLD, "envelope:universe_coverage")
    assert plan.target_weights == plan.previous_weights and set(plan.target_weights) == set(held)
    assert plan.turnover == 0.0


def test_covered_defaults_to_forecasted_names_unless_the_caller_says():
    assert _planned(_config(), covered=None).fallback is None
    assert _planned(_config(), covered=None, scored=NAMES[:49]).fallback is None  # exactly 98%
    assert _planned(_config(), covered=NAMES, scored=NAMES[:25]).fallback is None
    dry = dict.fromkeys(NAMES, 1e6) | {"S03": 0.0, "S04": 0.0}
    assert _planned(_config(), covered=None, dollar_volume=dry).fallback is HOLD


def test_coverage_at_98_percent_passes_and_unset_checks_say_so():
    assert _check(covered=NAMES[:49]).system_ok  # exactly 98%
    bare = book.EnvelopeConfig("v1", D1)
    report = _check(bare, input_age_sessions=None, market_volatility=None)
    assert report.system_ok
    assert [c.status for c in report.system_checks] == ["not_configured", "pass", "not_configured"]


def test_low_overlap_is_off_until_a_plan_names_it():
    assert _config().low_overlap is None
    off = book.check_low_overlap([*"ABCD"], [*"WXYZ"])
    assert (off.enabled, off.overlap, off.status, off.action) == (
        False, None, "not_enabled", "proceed",
    )  # fmt: skip
    with pytest.raises(TypeError):
        book.LowOverlapRule()
    with pytest.raises(ValueError):
        book.LowOverlapRule(review_below=0.2, hold_below=0.5)

    rule = book.LowOverlapRule(review_below=0.5, hold_below=0.25)
    graded = [book.check_low_overlap([*"ABCD"], [*t], rule) for t in ("ABX", "AXY", "XYZ")]
    assert [(g.overlap, g.status, g.action) for g in graded] == [
        (0.5, "normal", "proceed"),
        (0.25, "low", "review"),
        (0.0, "very_low", "hold"),
    ]
    assert book.check_low_overlap((), ["A"], rule).action == "proceed"

    held = ["S45", "S46"]  # nothing the ranks would keep
    assert _planned(_config(), held=held).fallback is None
    on = _planned(_config(low_overlap=rule), held=held)
    assert (on.fallback, on.fallback_reason) == (HOLD, "low_overlap")
    assert on.target_weights == on.previous_weights


# Plan versus actual


def _tape():
    """A is planned to 100% on day 1, then +10% and -20% with no new plan."""
    market = book.MarketInputs(dollar_volume={"A": 1e6, "B": 1e6})
    return [
        book.ReplayPeriod(D1, {"A": 10.0, "B": 5.0}, market, {"A": 2.0, "B": 1.0}),
        book.ReplayPeriod(D2, {"A": 11.0, "B": 5.0}, market),
        book.ReplayPeriod(D3, {"A": 8.8, "B": 5.0}, market),
    ]


CONFIG = book.PlannerConfig(cost_bps_per_side=10)
CAP_HALF = book.GuardLimits(max_position_weight=0.5)


def test_each_period_records_plan_guard_orders_and_fills_in_a_chain():
    result = book.replay_book(_tape(), CONFIG, book.BookLimits(), guard_limits=CAP_HALF)
    first, second, third = result.records
    assert first.plan.target_weights == {"A": 1.0}
    assert first.guard_output.weights == {"A": 0.5}
    assert first.orders == (book.Order("A", "buy", 0.5),)
    assert first.fills == (book.Fill("A", "buy", 0.5, 10.0, "simulated_full_fill"),)
    assert second.plan is None and second.orders[0].side == "sell"
    assert second.orders[0].weight == pytest.approx(0.55 / 1.05 - 0.5)
    assert third.orders == () == third.guard_output.interventions

    assert first.previous_digest == "0" * 64
    assert (second.previous_digest, third.previous_digest) == (
        first.record_digest,
        second.record_digest,
    )
    assert all(r.record_digest == r.computed_digest() for r in result.records)
    assert book.verify_chain(result.records)
    again = book.replay_book(_tape(), CONFIG, book.BookLimits(), guard_limits=CAP_HALF)
    assert again == result


def test_the_chain_detects_edits_gaps_and_reordering():
    records = book.replay_book(_tape(), CONFIG, book.BookLimits(), guard_limits=CAP_HALF).records
    edited = dataclasses.replace(records[0], orders=())
    assert not book.verify_chain((edited, *records[1:]))
    resealed = dataclasses.replace(edited, record_digest=edited.computed_digest())
    assert not book.verify_chain((resealed, *records[1:]))
    assert not book.verify_chain((records[0], records[2]))
    assert not book.verify_chain(tuple(reversed(records)))
    with pytest.raises(ValueError, match="increasing"):
        book.chain_record(records[0], records[1])
    # A plan altered inside a resealed record still fails on the plan's own digest.
    plan = dataclasses.replace(records[0].plan, turnover=0.0)
    forged = book.chain_record(dataclasses.replace(records[0], plan=plan), None)
    assert forged.record_digest == forged.computed_digest()
    assert not book.verify_chain((forged,))


def test_guard_trim_cost_is_the_replay_with_and_without_the_guard():
    cost, guarded, unguarded = book.replay_guard_cost(_tape(), CONFIG, book.BookLimits(), CAP_HALF)
    trimmed = 0.55 / 1.05 - 0.5
    assert unguarded.net_returns == pytest.approx((-0.001, 0.10, -0.20))
    assert guarded.net_returns == pytest.approx((-0.0005, 0.05 - trimmed * 0.001, -0.10))
    expected = [-0.0005, 0.05 + trimmed * 0.001, -0.10]
    assert cost.guard_trim_cost == pytest.approx(expected)
    assert cost.cumulative == pytest.approx([expected[0], sum(expected[:2]), sum(expected)])
    assert cost.periods == (D1, D2, D3)
    assert all(r.guard_output is None for r in unguarded.records)
    assert unguarded.records[0].plan.plan_digest == guarded.records[0].plan.plan_digest

    idle, *_ = book.replay_guard_cost(_tape(), CONFIG, book.BookLimits(), book.GuardLimits())
    assert idle.guard_trim_cost == (0.0, 0.0, 0.0)
    with pytest.raises(ValueError, match="same periods"):
        book.guard_trim_cost(guarded, book.replay_book(_tape()[:2], CONFIG, book.BookLimits()))
