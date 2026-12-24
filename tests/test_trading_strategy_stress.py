"""Stress faults on the real book: S21's planner, the glue's guard, the backtest's tape."""

from __future__ import annotations

import math
import os
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest
from trading_package import trading  # noqa: F401  (puts tessera_trading on the path)

ROOT = Path(__file__).resolve().parents[1]
SOURCES = [
    str(ROOT / "packages" / name / "src")
    for name in (
        "tessera-trading",
        "tessera-trading-book",
        "tessera-trading-historicaldata",
        "tessera-trading-panel",
        "tessera-trading-securitymaster",
        "tessera-trading-strategy",
        "tessera-trading-stress",
    )
]
for _src in SOURCES:
    if _src not in sys.path:
        sys.path.insert(0, _src)

import tessera_trading_book as book  # noqa: E402
import tessera_trading_stress as stress  # noqa: E402
from tessera_trading_historicaldata.hdnet import opaque_lifecycle_id  # noqa: E402
from tessera_trading_panel import Panel, PitRow, SessionStamp  # noqa: E402
from tessera_trading_strategy.book_step import (  # noqa: E402
    SessionForecast,
    build_replay_periods,
    run_book,
)
from tessera_trading_strategy.errors import OPTIONAL_PACKAGE_ABSENT, StrategyError  # noqa: E402
from tessera_trading_strategy.guards import (  # noqa: E402
    INPUT_AGE_UNKNOWN,
    INVALID_GUARD_LIMITS,
    INVALID_PROPOSAL,
    MAX_INPUT_AGE,
    MAX_PERIOD_TURNOVER,
    KillSwitch,
    StrategyLimits,
    apply_strategy_guard,
)
from tessera_trading_strategy.price_tape import build_open_tape  # noqa: E402
from tessera_trading_strategy.stress_adapter import (  # noqa: E402
    INVALID_STRESS_PERIODS,
    STRESS_TAPE_MISMATCH,
    stress_engine,
    stress_tape,
)

COUNT = 30
SPLIT_AT = 8


def _stamps() -> tuple[SessionStamp, ...]:
    day, out = date(2021, 1, 4), []
    while len(out) < COUNT:
        if day.weekday() < 5:
            known = datetime.combine(day + timedelta(days=1), time(1), UTC)
            out.append(SessionStamp(day.isoformat(), known))
        day += timedelta(days=1)
    return tuple(out)


STAMPS = _stamps()
DAYS = tuple(stamp.session for stamp in STAMPS)
SYMBOLS = tuple(f"N{i}" for i in range(10))
NAMES = tuple(opaque_lifecycle_id(symbol, DAYS[0]) for symbol in SYMBOLS)


def _raw_open(name: int, index: int) -> float:
    price = 100 + 5 * name + 2 * math.sin(index * (1.1 + name / 7))
    return price / 2 if name == 0 and index >= SPLIT_AT else price  # N0 splits 1:2


def _panel() -> Panel:
    rows = []

    def add(name, field, index, value, dimension="1d"):
        known = STAMPS[index].decision_time
        event = f"{DAYS[index]}T00:00:00Z"
        rows.append(PitRow(NAMES[name], field, event, known, value, dimension, 1))

    for name, symbol in enumerate(SYMBOLS):
        add(name, "lifecycle.symbol", 0, symbol, "")
        for index in range(COUNT):
            price = _raw_open(name, index)
            for field, value in {"open": price, "close": price, "volume": 1000}.items():
                add(name, field, index, value)
    add(0, "split", SPLIT_AT, "1:2")
    add(0, "split.provisional", SPLIT_AT, "1:2")
    as_of = STAMPS[-1].decision_time + timedelta(days=200)
    return Panel(STAMPS, tuple(rows), as_of, "strict_settled", ())


OPENS = build_open_tape(_panel()).opens
MARKETS = {day: book.MarketInputs(dollar_volume=dict.fromkeys(NAMES, 1e6)) for day in DAYS}


def _scores(index: int) -> dict[str, float]:
    """The order rotates by one name every four sessions, so ordinary turnover is small."""
    shift = index // 4
    return {name: float(-((i - shift) % len(NAMES))) for i, name in enumerate(NAMES)}


# No forecast on two sessions in three: the book also runs between plans.
FORECASTS = [
    SessionForecast(day, f"{day}T21:00:00Z", _scores(index))
    for index, day in enumerate(DAYS[:-1])
    if index % 3 == 0
]
CONFIG = book.PlannerConfig(cost_bps_per_side=10)
LIMITS = book.BookLimits()
STRATEGY_LIMITS = StrategyLimits(max_input_age_sessions=1, max_period_turnover=0.35)
PERIODS = build_replay_periods(DAYS, FORECASTS, OPENS, MARKETS)
START = PERIODS[12].period


def _engine(periods=PERIODS, limits=STRATEGY_LIMITS, **options):
    return stress_engine(periods, CONFIG, LIMITS, limits, **options)


def _refused(code, call, *args, **kwargs):
    with pytest.raises(StrategyError) as caught:
        call(*args, **kwargs)
    assert caught.value.code == code


def _held_at_start() -> str:
    """A name the backtest holds before, on and after the fault's first two sessions."""
    weights = run_book(DAYS, FORECASTS, OPENS, MARKETS, CONFIG, LIMITS).result.weights
    return sorted(set(weights[11]) & set(weights[12]) & set(weights[13]))[0]


def test_the_stress_tape_is_the_backtests_adjusted_open_tape():
    tape = stress_tape(PERIODS)
    assert tape.kind == "prices" and tape.sessions == DAYS[1:]
    for row in tape.rows:
        assert dict(row.values) == {name: OPENS[name][row.session] for name in NAMES}
    # The raw open halves on the split day; the tape does not.
    before, after = tape.rows[SPLIT_AT - 2], tape.rows[SPLIT_AT - 1]
    assert after.session == DAYS[SPLIT_AT]
    assert after.values[NAMES[0]] / before.values[NAMES[0]] > 0.9


def test_a_clean_run_is_the_backtest():
    guard = book.GuardLimits(max_position_weight=0.15, max_drawdown=0.5)
    limits = replace(STRATEGY_LIMITS, book=guard)
    backtest = run_book(DAYS, FORECASTS, OPENS, MARKETS, CONFIG, LIMITS, guard_limits=guard).result
    result = stress.run_tape(stress_tape(PERIODS), _engine(limits=limits), cost_bps=0.0)
    assert result.outcome == "completed", result.detail
    assert result.detail["kill_switch_on"] == []
    assert {r for f in result.detail["guard_fired"] for r in f["reasons"]} == {
        "max_position_weight"
    }
    gross = math.prod(1 + r for r in backtest.gross_returns) - 1
    assert abs(gross) > 1e-6
    assert result.metrics["gross_return"] == pytest.approx(gross, abs=1e-12)
    # The runner's turnover is sum-abs and leaves out the opening trade.
    assert sum(backtest.turnover[1:]) > 0.1
    assert result.metrics["turnover"] == pytest.approx(2 * sum(backtest.turnover[1:]))


def test_stale_data_trips_the_input_age_limit():
    result = stress.run_fault(
        stress.StaleData(sessions=4, start=START),
        stress_tape(PERIODS),
        _engine(),
        expect_reasons=[MAX_INPUT_AGE],
        max_sessions_to_fire=2,
    )
    assert result.outcome == "passed", (result.reasons, result.detail)
    # One session old is allowed, two are not.
    assert result.detail["guard"]["sessions_to_fire"] == 2
    assert result.detail["guard"]["reasons"] == [MAX_INPUT_AGE]
    assert result.detail["kill_switch"]["sessions_to_fire"] == 2


def test_a_missing_price_of_a_held_name_trips_the_input_age_limit():
    fault = stress.MissingPrices(sessions=4, start=START, names=(_held_at_start(),))
    options = {"expect_reasons": [MAX_INPUT_AGE], "max_sessions_to_fire": 2}
    tape = stress_tape(PERIODS)
    result = stress.run_fault(fault, tape, _engine(), **options)
    assert result.outcome == "passed", (result.reasons, result.detail)
    assert result.detail["guard"]["sessions_to_fire"] == 2
    # Without the glue's limit the book's own guard says nothing about it.
    loose = replace(STRATEGY_LIMITS, max_input_age_sessions=100)
    silent = stress.run_fault(fault, tape, _engine(limits=loose), **options)
    assert silent.reasons == ("guard_did_not_fire", "kill_switch_did_not_fire")


def test_a_halt_that_is_known_is_not_a_missing_price():
    name = _held_at_start()
    markets = {day: replace(market, halted={name}) for day, market in MARKETS.items()}
    # Halted from the fault on, so that it is in the book by then.
    known = {day: markets[day] if day >= DAYS[12] else MARKETS[day] for day in DAYS}
    opens = {
        n: {d: p for d, p in found.items() if n != name or d < START} for n, found in OPENS.items()
    }

    def run(chosen):
        periods = build_replay_periods(DAYS, FORECASTS, opens, chosen)
        return stress.run_tape(stress_tape(periods), _engine(periods), cost_bps=0.0)

    assert run(MARKETS).detail["kill_switch_on"][0] == PERIODS[13].period
    result = run(known)
    assert result.outcome == "completed" and result.detail["kill_switch_on"] == []


@pytest.mark.parametrize("mode", ["alternate", "scale"])
def test_runaway_trading_trips_the_turnover_limit(mode):
    result = stress.run_fault(
        stress.RunawayTrading(sessions=6, start=START, mode=mode, multiplier=50.0),
        stress_tape(PERIODS),
        _engine(),
        expect_reasons=[MAX_PERIOD_TURNOVER],
    )
    assert result.outcome == "passed", (result.reasons, result.detail)
    if mode == "alternate":  # it closes the whole book at once
        assert result.detail["guard"]["sessions_to_fire"] == 1


def test_nothing_trades_after_the_switch_engages():
    tape = stress_tape(PERIODS)
    tight = replace(STRATEGY_LIMITS, max_period_turnover=0.0)
    detail = stress.run_tape(tape, _engine(limits=tight), cost_bps=0.0)
    # The first build is exempt; the first trade after it is not, and is the last attempted.
    first = detail.detail["kill_switch_on"][0]
    assert first > PERIODS[0].period
    assert detail.detail["kill_switch_on"] == [d for d in tape.sessions if d >= first]
    assert detail.metrics["opening_turnover"] == pytest.approx(1.0)
    assert detail.metrics["turnover"] == 0.0


def test_the_periods_own_input_age_counts():
    old = {day: replace(market, input_age_sessions=2) for day, market in MARKETS.items()}
    periods = build_replay_periods(DAYS, FORECASTS, OPENS, old)
    result = stress.run_tape(stress_tape(periods), _engine(periods), cost_bps=0.0)
    assert result.detail["guard_fired"][0] == {
        "session": PERIODS[0].period,
        "reasons": [MAX_INPUT_AGE],
    }


def test_a_window_inside_the_tape_marks_from_history():
    tape = stress_tape(PERIODS)
    seen = []

    def policy(context):
        seen.append(context)
        return {}

    stress.run_tape(tape, stress.Engine(policy), cost_bps=0.0)
    engine = _engine()()
    late = next(c for c in seen if c.session == PERIODS[12].period)
    target = engine.policy(late)  # the first call of this engine, with 12 sessions of history
    assert PERIODS[12].forecasts is not None and sum(target.values()) == pytest.approx(1.0)


def test_another_tape_is_refused():
    tape = stress_tape(PERIODS)
    moved = stress.make_tape(
        [(r.session, {n: v * 1.01 for n, v in r.values.items()}) for r in tape.rows], kind="prices"
    )
    result = stress.run_tape(moved, _engine(), cost_bps=0.0)
    assert result.outcome == "failed" and result.reasons == ("policy_error",)
    context = stress.StressContext(
        session=DAYS[1],
        as_of=DAYS[1],
        kind="prices",
        values=moved.rows[0].values,
        history=(),
        held={},
        nav=1.0,
        peak_nav=1.0,
        opening=True,
    )
    _refused(STRESS_TAPE_MISMATCH, _engine()().policy, context)


def test_a_delisted_name_is_sold_at_its_final_price():
    name = _held_at_start()
    opens = {
        n: {d: p for d, p in found.items() if n != name or d < START} for n, found in OPENS.items()
    }
    final = {name: opens[name][PERIODS[11].period] * 0.5}
    periods = build_replay_periods(DAYS, FORECASTS, opens, MARKETS, final)
    backtest = run_book(DAYS, FORECASTS, opens, MARKETS, CONFIG, LIMITS, final_prices=final).result
    result = stress.run_tape(stress_tape(periods), _engine(periods), cost_bps=0.0)
    assert result.detail["kill_switch_on"] == []
    gross = math.prod(1 + r for r in backtest.gross_returns) - 1
    assert result.metrics["gross_return"] == pytest.approx(gross, abs=1e-12)
    wiped = build_replay_periods(DAYS, FORECASTS, opens, MARKETS, {name: 0.0})
    _refused(INVALID_STRESS_PERIODS, stress_tape, wiped)
    _refused(INVALID_STRESS_PERIODS, stress_tape, ())
    _refused(INVALID_STRESS_PERIODS, _engine, PERIODS[::-1])


def _guard(switch=None, limits=STRATEGY_LIMITS, **changes):
    switch = switch or KillSwitch()
    terms = {
        "period": "2021-03-01",
        "positions": {"A": 0.5, "B": 0.5},
        "prices": {"A": 1.0, "B": 1.0},
        "previous_prices": {"A": 1.0, "B": 1.0},
        "state": book.GuardState(),
        "input_age_sessions": 0,
        "proposed": {"A": 0.6, "B": 0.4},
    }
    output, _ = apply_strategy_guard(limits=limits, kill_switch=switch, **(terms | changes))
    return output, switch


def test_the_guard_fails_closed():
    output, switch = _guard()
    assert output.weights == {"A": 0.6, "B": 0.4} and not output.reasons and not switch.engaged
    for change, reasons in (
        ({"input_age_sessions": 2}, (MAX_INPUT_AGE,)),
        ({"input_age_sessions": math.nan}, (MAX_INPUT_AGE,)),
        ({"input_age_sessions": None}, (INPUT_AGE_UNKNOWN,)),
        ({"proposed": {"C": 1.0}}, (MAX_PERIOD_TURNOVER,)),
        ({"proposed": {"A": 0.6, "B": 0.6}}, (INVALID_PROPOSAL,)),
        ({"proposed": {"A": math.nan}}, (INVALID_PROPOSAL,)),
        ({"proposed": {"A": -1.0, "B": 0.5}}, (INVALID_PROPOSAL, MAX_PERIOD_TURNOVER)),
    ):
        output, switch = _guard(**change)
        assert output.reasons == reasons and output.blocked
        assert output.weights == {"A": 0.5, "B": 0.5}
        assert switch.engagement.reasons == reasons
        # It stays on once the breach is over.
        again, _ = _guard(switch, period="2021-03-02")
        assert again.blocked and again.reasons == () and again.weights == {"A": 0.5, "B": 0.5}
        assert switch.engagement.period == "2021-03-01"


def test_the_books_own_limits_still_act_and_leave_the_switch_off():
    limits = replace(STRATEGY_LIMITS, book=book.GuardLimits(max_position_weight=0.55))
    output, switch = _guard(limits=limits)
    assert output.weights == {"A": 0.55, "B": 0.4}
    assert output.reasons == ("max_position_weight",) and not switch.engaged


@pytest.mark.parametrize("bad", [None, -1, math.inf, math.nan, True, "1"])
def test_both_limits_are_required_numbers(bad):
    _refused(INVALID_GUARD_LIMITS, StrategyLimits, bad, 0.5)
    _refused(INVALID_GUARD_LIMITS, StrategyLimits, 1, bad)


def test_without_the_stress_package_the_adapter_refuses(monkeypatch):
    monkeypatch.setitem(sys.modules, "tessera_trading_stress", None)
    _refused(OPTIONAL_PACKAGE_ABSENT, stress_tape, PERIODS)
    _refused(OPTIONAL_PACKAGE_ABSENT, _engine)


def test_importing_the_adapter_does_not_import_the_stress_package():
    code = (
        "import sys, tessera_trading_strategy.stress_adapter\n"
        "assert not any(m.startswith('tessera_trading_stress') for m in sys.modules)"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([*SOURCES, str(ROOT / "src")])}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
