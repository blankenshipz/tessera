"""The book on the real tape and on resampled ones: rebuilt forecasts, flags, stable bytes."""

from __future__ import annotations

import itertools
import json
import math
import os
import random
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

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
import tessera_trading_strategy as strategy  # noqa: E402
import tessera_trading_stress as stress  # noqa: E402
from tessera_trading_historicaldata.hdnet import opaque_lifecycle_id  # noqa: E402
from tessera_trading_panel import Panel, PitRow, SessionStamp  # noqa: E402
from tessera_trading_strategy import (  # noqa: E402
    FLAG_FRAGILE,
    FLAG_NONE,
    FLAG_OVERFIT,
    INVALID_RESAMPLED_REPLAY,
    NON_SESSION_ROW,
    OPTIONAL_PACKAGE_ABSENT,
    REPLAY_BOOK_REFUSED,
    REPLAY_FORECAST_INVALID,
    REPLAY_NOT_COMPARABLE,
    RESAMPLE_REFUSED,
    OverfitThresholds,
    ReplayBook,
    ReplayTape,
    StrategyError,
    _replay_tape,
    replay_tape_from_panel,
    run_resampled_replay,
)
from tessera_trading_strategy.book_step import (  # noqa: E402
    INVALID_BOOK_INPUTS,
    SessionForecast,
    run_book,
)
from tessera_trading_strategy.price_tape import build_open_tape  # noqa: E402
from tessera_trading_strategy.resampled_replay import (  # noqa: E402
    COLLAPSED,
    UPPER_TAIL,
    _compare,
    _reasons,
)

COUNT = 161
WARM_UP = 20
NAMES = tuple(f"N{i}" for i in range(8))
BLOCK = 15
DRAWS = 19  # the fewest that can reach the default p-value of 0.05


def _weekdays(count: int, start: date = date(2019, 1, 2)) -> tuple[str, ...]:
    day, found = start, []
    while len(found) < count:
        if day.weekday() < 5:
            found.append(day.isoformat())
        day += timedelta(days=1)
    return tuple(found)


DAYS = _weekdays(COUNT)
TIMES = {day: f"{day}T23:00:00Z" for day in DAYS}


def _tape(seed: int = 1, drift: float = 0.0) -> ReplayTape:
    """Noise, plus a lasting return that rises with the name's number."""
    rng = random.Random(seed)
    opens = {}
    for number, name in enumerate(NAMES):
        level, found = 1.0, {}
        for day in DAYS:
            found[day] = level
            level *= 1.0 + rng.gauss(drift * (number - 3.5), 0.01)
        opens[name] = found
    return ReplayTape(DAYS, opens, TIMES)


REAL = _tape()
# Volume differs by session, so that a market taken from the wrong one shows.
MARKETS = {
    day: book.MarketInputs(dollar_volume=dict.fromkeys(NAMES, 1e6 + index))
    for index, day in enumerate(DAYS)
}
TOP_QUARTER = book.RankBufferConfig(enter_top_fraction=0.25, retain_top_fraction=0.25)
BOOK = ReplayBook(
    book.PlannerConfig(cost_bps_per_side=1, rank_buffer=TOP_QUARTER), book.BookLimits()
)


def _by_session(tape: ReplayTape, score) -> tuple[SessionForecast, ...]:
    """A forecast for every fifth session after the warm-up."""
    return tuple(
        SessionForecast(
            tape.sessions[index],
            tape.decision_times[tape.sessions[index]],
            {name: score(tape, name, index) for name in sorted(tape.opens)},
        )
        for index in range(WARM_UP, len(tape.sessions) - 1, 5)
    )


def _momentum(tape: ReplayTape) -> tuple[SessionForecast, ...]:
    def score(tape, name, index):
        found = tape.opens[name]
        return found[tape.sessions[index]] / found[tape.sessions[index - WARM_UP]]

    return _by_session(tape, score)


def _constant(tape: ReplayTape) -> tuple[SessionForecast, ...]:
    return _by_session(tape, lambda *_: 1.0)


def _memorizer(real: ReplayTape):
    """Knows, by date and name, what rose most after each session of ``real``."""

    def later(tape, name, index):
        found = real.opens[name]
        end = min(index + 6, len(real.sessions) - 1)
        return found[real.sessions[end]] / found[real.sessions[index + 1]]

    return lambda tape: _by_session(tape, later)


def _run(forecaster, tape: ReplayTape = REAL, markets=MARKETS, chosen=BOOK, **options):
    settings = {"seed": 3, "n_resamples": DRAWS, "block_sessions": BLOCK} | options
    return run_resampled_replay(tape, forecaster, markets, chosen, **settings)


def _refused(code, call, *args, **kwargs) -> str:
    with pytest.raises(StrategyError) as caught:
        call(*args, **kwargs)
    assert caught.value.code == code
    return caught.value.detail


class _Recorder:
    """Keeps every call of the resampler, the forecaster and the book, in order."""

    def __init__(self) -> None:
        self.resamples, self.tapes, self.made, self.steps = [], [], [], []

    def resample_blocks(self, tape, **options):
        self.resamples.append(stress.resample_blocks(tape, **options))
        return self.resamples[-1]

    def forecaster(self, tape):
        self.tapes.append(tape)
        self.made.append(_momentum(tape))
        return self.made[-1]

    def book_step(self, sessions, forecasts, opens, markets, config, limits, **options):
        self.steps.append((forecasts, opens, markets))
        return run_book(sessions, forecasts, opens, markets, config, limits, **options)


# -- forecasts are rebuilt -------------------------------------------------------------------


def test_each_tape_gets_its_own_forecasts_and_the_book_trades_those():
    seen = _Recorder()
    report = _run(seen.forecaster, resample_blocks=seen.resample_blocks, book_step=seen.book_step)
    assert len(seen.tapes) == len(seen.steps) == DRAWS + 1 and len(seen.resamples) == DRAWS
    assert seen.tapes[0] is REAL
    outcomes = [report.real, *(draw.outcome for draw in report.draws)]
    assert [found.tape_digest for found in outcomes] == [tape.digest for tape in seen.tapes]
    assert len({found.tape_digest for found in outcomes}) == DRAWS + 1
    assert len({found.forecast_digest for found in outcomes}) == DRAWS + 1
    for tape, made, (forecasts, opens, _) in zip(seen.tapes, seen.made, seen.steps, strict=True):
        assert opens is tape.opens
        assert len(forecasts) == len(made)
        assert all(a is b for a, b in zip(forecasts, made, strict=True))
    for draw, resample in zip(report.draws, seen.resamples, strict=True):
        assert (draw.seed, draw.block_starts) == (resample.seed, resample.block_starts)
    assert len({draw.seed for draw in report.draws}) == DRAWS


def test_a_resampled_tape_holds_the_drawn_returns_and_their_markets():
    seen = _Recorder()
    _run(seen.forecaster, resample_blocks=seen.resample_blocks, book_step=seen.book_step)
    before = dict(zip(DAYS[1:], DAYS, strict=False))
    for tape, resample, step in zip(seen.tapes[1:], seen.resamples, seen.steps[1:], strict=True):
        assert tape.sessions == DAYS and tape.decision_times == REAL.decision_times
        rows, markets = resample.tape.rows, step[2]
        assert set(markets) == set(DAYS)
        assert markets[DAYS[0]] is MARKETS[before[rows[0].source_session]]
        for row in rows:
            source = row.source_session
            assert markets[row.session] is MARKETS[source]
            for name in NAMES:
                move = tape.opens[name][row.session] / tape.opens[name][before[row.session]]
                real = REAL.opens[name][source] / REAL.opens[name][before[source]]
                assert move == pytest.approx(real, abs=1e-12)


def test_the_real_replay_is_the_backtest():
    report = _run(_momentum)
    direct = run_book(DAYS, _momentum(REAL), REAL.opens, MARKETS, BOOK.config, BOOK.limits)
    assert report.real.metrics == {
        name: getattr(direct.result.metrics, name) for name in report.real.metrics
    }
    assert report.real.metrics["mean_turnover"] > 0


def test_a_forecaster_cannot_change_the_tape():
    def vandal(tape):
        tape.opens["N0"][DAYS[0]] = 5.0

    with pytest.raises(TypeError):
        _run(vandal)


# -- the flags -------------------------------------------------------------------------------


@pytest.mark.parametrize("history", range(4))
def test_a_policy_that_memorized_the_dates_is_overfit(history):
    real = _tape(history)
    for seed in (1, 2):
        report = _run(_memorizer(real), real, seed=seed)
        found = report.comparison("cumulative_net_return")
        assert found.real > 0.5 and found.quantiles["max"] < found.real
        assert found.p_value == pytest.approx(1 / (DRAWS + 1)) and found.percentile == 1.0
        assert found.retention < 0.5 and found.gap > 0.5
        assert report.reasons == (UPPER_TAIL, COLLAPSED)
        assert report.overfit and report.fragile and report.flag == FLAG_OVERFIT


@pytest.mark.parametrize("history", range(4))
def test_a_signal_that_persists_is_not_flagged(history):
    real = _tape(history, drift=0.001)
    report = _run(_momentum, real)
    found = report.comparison("cumulative_net_return")
    assert found.real > 0.2 and found.quantiles["q50"] > 0.2
    assert report.flag == FLAG_NONE and report.reasons == ()


@pytest.mark.parametrize("history", range(4))
def test_a_policy_without_skill_is_not_overfit(history):
    report = _run(_constant, _tape(history))
    assert not report.overfit
    assert report.comparison("cumulative_net_return").p_value > 0.05


@pytest.mark.parametrize("history", [0, 2, 3, 5])
def test_a_policy_that_trades_on_noise_is_not_overfit(history):
    """It reads the tape, and there is nothing there to find. History 3 is ``fragile`` by chance."""
    report = _run(_momentum, _tape(history))
    assert report.real.metrics["mean_turnover"] > 0
    assert not report.overfit and UPPER_TAIL not in report.reasons
    assert report.flag == (FLAG_FRAGILE if history == 3 else FLAG_NONE)


def test_what_the_check_cannot_see():
    """Names keep their own returns, so names memorized over the whole history win anywhere, and
    a forecaster that reads ahead on its own tape wins on every tape."""
    real = _tape(drift=0.001)

    def best_names(tape):
        return _by_session(tape, lambda _, name, __: real.opens[name][DAYS[-1]])

    def reads_ahead(tape):
        return _memorizer(tape)(tape)

    assert _run(best_names, real).flag == FLAG_NONE
    assert _run(reads_ahead).flag == FLAG_NONE


def test_the_comparison_arithmetic():
    drawn = [0.0, 0.1, 0.2, 0.3]
    found = _compare("cumulative_net_return", True, 0.3, drawn)
    assert found.p_value == pytest.approx(2 / 5)  # the tie counts as at least as good
    assert found.percentile == pytest.approx(3.5 / 4)
    assert found.gap == pytest.approx(0.15) and found.retention == pytest.approx(0.5)
    assert found.quantiles["q25"] == pytest.approx(0.075)
    assert (found.quantiles["min"], found.quantiles["max"]) == (0.0, 0.3)
    drawdown = _compare("max_drawdown", False, 0.0, drawn)  # less is better
    assert drawdown.p_value == pytest.approx(2 / 5) and drawdown.retention is None
    assert _compare("mean_turnover", None, 0.3, drawn).p_value is None
    assert _compare("cumulative_net_return", True, -0.1, drawn).retention is None
    undefined = _compare("return_ratio", True, 0.3, [None, 0.1])
    assert undefined.undefined_draws == 1 and undefined.gap is None


@pytest.mark.parametrize(
    ("real", "drawn", "reasons"),
    [
        (1.0, [0.9] * 19, (UPPER_TAIL,)),
        (1.0, [0.1] * 17 + [2.0] * 2, (COLLAPSED,)),
        (1.0, [0.1] * 19, (UPPER_TAIL, COLLAPSED)),
        (1.0, [1.1] * 19, ()),
        (-0.1, [-0.5] * 19, (UPPER_TAIL,)),  # a loss has nothing to retain
    ],
)
def test_the_reasons(real, drawn, reasons):
    found = _compare("cumulative_net_return", True, real, drawn)
    assert _reasons([found], OverfitThresholds()) == reasons


def test_the_thresholds_decide():
    real = _tape(0)
    for options, reasons, flag in (
        ({}, (UPPER_TAIL, COLLAPSED), FLAG_OVERFIT),
        ({"min_retention": 0.01}, (UPPER_TAIL,), FLAG_FRAGILE),  # the median copy keeps 5%
    ):
        report = _run(_memorizer(real), real, thresholds=OverfitThresholds(**options))
        assert (report.reasons, report.flag) == (reasons, flag)


def test_the_chosen_metric_decides():
    """The median copy keeps 19% of this return and 27% of this return ratio."""
    for metric, reasons, flag in (
        ("cumulative_net_return", (COLLAPSED,), FLAG_FRAGILE),
        ("return_ratio", (), FLAG_NONE),
    ):
        limits = OverfitThresholds(metric=metric, min_retention=0.23)
        report = _run(_momentum, _tape(3), thresholds=limits)
        assert (report.reasons, report.flag) == (reasons, flag)


# -- the record ------------------------------------------------------------------------------


def test_equal_seeds_give_equal_bytes_and_other_seeds_do_not():
    first, again, other = (_run(_momentum, seed=seed).canonical_bytes() for seed in (7, 7, 8))
    assert first == again != other
    record = json.loads(first)
    canonical = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    assert canonical == first
    assert record["label"] == "resampled" and record["gate_verdict"] is False
    assert "not a gate verdict" in record["payload"]["note"]
    assert stress.verify_record(record) == record["record_digest"]
    drawn = [json.loads(b)["payload"]["draws"] for b in (first, other)]
    assert not {d["seed"] for d in drawn[0]} & {d["seed"] for d in drawn[1]}
    assert drawn[0][0]["block_starts"] and set(drawn[0][0]["block_starts"]) <= set(DAYS)


def test_the_bytes_do_not_depend_on_the_process_or_the_input_order():
    code = (
        "import sys; sys.path[:0] = sys.argv[1:]\n"
        "import test_trading_strategy_resampled_replay as t\n"
        "opens = dict(reversed(t.REAL.opens.items()))\n"
        "tape = t.ReplayTape(t.DAYS, opens, t.TIMES)\n"
        "sys.stdout.buffer.write(t._run(t._momentum, tape).canonical_bytes())\n"
    )
    paths = [str(ROOT / "tests"), str(ROOT / "src"), *SOURCES]
    outputs = {
        subprocess.run(
            [sys.executable, "-c", code, *paths],
            env={**os.environ, "PYTHONHASHSEED": seed},
            capture_output=True,
            check=True,
        ).stdout
        for seed in ("1", "2")
    }
    assert outputs == {_run(_momentum).canonical_bytes()}


def test_a_planner_label_is_in_the_settings_digest():
    def planned(**options):
        def make():
            return book.RankBufferPlanner(BOOK.config)

        return _run(_constant, chosen=replace(BOOK, make_planner=make, **options)).settings_digest

    unnamed, first, again, other = (
        planned(),
        planned(planner_label="mine v1"),
        planned(planner_label="mine v1"),
        planned(planner_label="mine v2"),
    )
    assert first == again and len({unnamed, first, other}) == 3
    for label in ("", "  ", 1):
        _refused(INVALID_RESAMPLED_REPLAY, planned, planner_label=label)
    _refused(INVALID_RESAMPLED_REPLAY, replace, BOOK, planner_label="nothing to name")


def test_the_settings_digest_covers_the_book_and_the_markets():
    base = _run(_momentum).settings_digest
    costly = replace(BOOK, config=replace(BOOK.config, cost_bps_per_side=2))
    assert _run(_momentum, chosen=costly).settings_digest != base
    halted = MARKETS | {DAYS[5]: replace(MARKETS[DAYS[5]], halted={"N0"})}
    assert _run(_momentum, markets=halted).settings_digest != base


# -- names that come and go, and the panel ---------------------------------------------------


class _Books(_Recorder):
    """Also keeps every run of the book and the settlements it was given."""

    def __init__(self) -> None:
        super().__init__()
        self.runs, self.options = [], []

    def book_step(self, *args, **options):
        self.runs.append(super().book_step(*args, **options))
        self.options.append(options)
        return self.runs[-1]

    def unpriced(self, number: int) -> list[float]:
        """The weight without a price, for each period of one replay."""
        opens, run = self.steps[number][1], self.runs[number]
        return [
            sum(weight for name, weight in held.items() if step.period not in opens.get(name, {}))
            for step, held in zip(run.periods, run.result.weights, strict=True)
        ]


def _cut(tape: ReplayTape, name: str, keep) -> ReplayTape:
    """``tape`` with only the opens of ``name`` whose session index passes ``keep``."""
    opens = dict(tape.opens)
    opens[name] = {day: p for i, (day, p) in enumerate(opens[name].items()) if keep(i)}
    return ReplayTape(DAYS, opens, TIMES)


def _joins(resample) -> set[str]:
    """The sessions whose source does not follow the source of the session before."""
    rows = resample.tape.rows
    following = dict(itertools.pairwise(DAYS))
    return {
        row.session
        for last, row in itertools.pairwise(rows)
        if following.get(last.source_session) != row.source_session
    }


EQUAL = ReplayBook(
    book.PlannerConfig(
        cost_bps_per_side=0,
        rank_buffer=book.RankBufferConfig(enter_top_fraction=1.0, retain_top_fraction=1.0),
    ),
    book.BookLimits(),
)


def test_a_payout_is_made_in_every_session_drawn_from_it():
    last, paid = DAYS[80], DAYS[81]
    tape = _cut(REAL, "N0", lambda index: index <= 80)
    final = {"N0": tape.opens["N0"][last] / 2}
    seen = _Books()

    def constant(tape):
        seen.tapes.append(tape)
        return _constant(tape)

    _run(
        constant,
        tape,
        chosen=EQUAL,
        final_prices=final,
        resample_blocks=seen.resample_blocks,
        book_step=seen.book_step,
    )
    assert max(seen.tapes[0].opens["N0"]) == last  # the forecaster is not shown the payout
    assert "settlements" not in seen.options[0] and seen.options[0]["final_prices"] == final
    held_payouts = 0
    for number, resample in enumerate(seen.resamples, 1):
        opens = seen.tapes[number].opens
        settled = seen.options[number].get("settlements", {})
        run = seen.runs[number]
        held = dict(zip((step.period for step in run.periods), run.result.weights, strict=True))
        gross = {step.period: step.gross_return for step in run.periods}
        for before, row in itertools.pairwise(resample.tape.rows):
            day, source = row.session, row.source_session
            assert (day in opens.get("N0", {})) == (source <= last)  # nor is it here
            if source != paid or before.session not in opens["N0"]:
                continue
            assert settled[day]["N0"] == pytest.approx(opens["N0"][before.session] / 2)
            had = held.get(before.session, {})
            if not had.get("N0"):
                continue
            held_payouts += 1
            assert "N0" not in held[day]  # paid in cash, at a loss of one half
            others = sum(
                weight * (opens[name][day] / opens[name][before.session] - 1)
                for name, weight in had.items()
                if name != "N0"
            )
            assert gross[day] == pytest.approx(others - had["N0"] / 2)
            assert sum(held[day].values()) <= 1 + 1e-12
        assert max(seen.unpriced(number)) == 0.0
    assert held_payouts
    _refused(INVALID_RESAMPLED_REPLAY, _run, _constant, tape, final_prices={"N0": 0.0})


def test_a_name_that_a_join_leaves_behind_is_cashed_at_its_last_price():
    """N0 leaves and N1 arrives. Both are held before some joins that they do not survive, and
    are bought again when a later block lists them."""
    tape = _cut(_cut(REAL, "N0", lambda index: index <= 80), "N1", lambda index: index >= 60)
    seen = _Books()
    _run(
        _constant,
        tape,
        chosen=EQUAL,
        final_prices={"N0": tape.opens["N0"][DAYS[80]]},
        resample_blocks=seen.resample_blocks,
        book_step=seen.book_step,
    )
    settled_at_joins, bought_again = set(), set()
    for number, resample in enumerate(seen.resamples, 1):
        joins = _joins(resample)
        source = {row.session: row.source_session for row in resample.tape.rows}
        opens = seen.steps[number][1]
        periods = [step.period for step in seen.runs[number].periods]
        for day, paid in seen.options[number].get("settlements", {}).items():
            for name, price in paid.items():
                assert day not in opens[name]
                if source[day] == DAYS[81] and name == "N0":
                    continue
                assert day in joins
                assert source[day] > DAYS[80] if name == "N0" else source[day] <= DAYS[60]
                assert price == opens[name][max(d for d in opens[name] if d < day)]
                settled_at_joins.add(name)
                weights = zip(periods, seen.runs[number].result.weights, strict=True)
                if any(period > day and held.get(name) for period, held in weights):
                    bought_again.add(name)
        assert max(seen.unpriced(number)) == 0.0
    assert settled_at_joins == bought_again == {"N0", "N1"}


def test_a_halt_stays_frozen_and_is_never_settled():
    """N0 has no opens for a while within its listed life."""
    tape = _cut(REAL, "N0", lambda index: not 70 <= index < 90)
    seen = _Books()
    _run(
        _constant,
        tape,
        chosen=EQUAL,
        resample_blocks=seen.resample_blocks,
        book_step=seen.book_step,
    )
    assert max(seen.unpriced(0)) > 0.0
    assert any(max(seen.unpriced(number)) > 0.0 for number in range(1, DRAWS + 1))
    # So the book was called exactly as it is on the real tape.
    assert all("settlements" not in options for options in seen.options)


def test_a_name_without_a_final_price_is_frozen_until_a_join():
    tape = _cut(REAL, "N0", lambda index: index <= 80)
    seen = _Books()
    _run(
        _constant,
        tape,
        chosen=EQUAL,
        resample_blocks=seen.resample_blocks,
        book_step=seen.book_step,
    )
    assert seen.unpriced(0)[-1] > 0.0  # nothing says what a holder was paid
    settled = 0
    for resample, options in zip(seen.resamples, seen.options[1:], strict=True):
        days = set(options.get("settlements", {}))
        assert days <= _joins(resample)
        settled += len(days)
    assert settled


MANY = tuple(f"M{i:02d}" for i in range(24))


def _changing_names(history: int, noise: float = 0.01) -> tuple[ReplayTape, dict[str, float]]:
    """24 names with one drift. A third are delisted and paid, and a third are listed late."""
    rng = random.Random(1000 + history)
    opens, finals = {}, {}
    for number, name in enumerate(MANY):
        level, found = 1.0, {}
        for day in DAYS:
            found[day] = level
            level *= 1.0 + rng.gauss(0.002, noise)
        change = DAYS[rng.randrange(40, 121)]
        if number % 3 == 1:
            finals[name] = found[change]
            found = {day: price for day, price in found.items() if day <= change}
        elif number % 3 == 2:
            found = {day: price for day, price in found.items() if day >= change}
        opens[name] = found
    return ReplayTape(DAYS, opens, TIMES), finals


def _rotating(tape: ReplayTape) -> tuple[SessionForecast, ...]:
    """Holds other names every week, picked without looking at a price or a date."""
    made = []
    for index in range(WARM_UP, len(tape.sessions) - 1, 5):
        day = tape.sessions[index]
        scores = {
            name: random.Random(f"{name}:{index}").random()
            for name in MANY
            if day in tape.opens.get(name, {})
        }
        made.append(SessionForecast(day, tape.decision_times[day], scores))
    return tuple(made)


def _rotated(tape: ReplayTape, finals: dict[str, float]):
    """The report and the books, after checking that none held any weight without a price."""
    markets = dict.fromkeys(DAYS, book.MarketInputs(dollar_volume=dict.fromkeys(MANY, 1e6)))
    seen = _Books()
    report = _run(_rotating, tape, markets, final_prices=finals, book_step=seen.book_step)
    assert sum("settlements" in options for options in seen.options) == DRAWS
    for number in range(DRAWS + 1):
        assert max(seen.unpriced(number)) == 0.0
    return report, seen


def test_names_that_come_and_go_leave_a_resampled_book_invested():
    """Without noise every name rises alike, so a book earns that on all it has invested."""
    report, seen = _rotated(*_changing_names(0, noise=0.0))
    for (_, opens, _), run in zip(seen.steps, seen.runs, strict=True):
        for held, step in zip(run.result.weights, run.periods[1:], strict=False):
            earning = [w for name, w in held.items() if step.period in opens.get(name, {})]
            assert step.gross_return == pytest.approx(0.002 * sum(earning), abs=1e-12)
    # What is left is cash from a join or a payout, which waits for the next forecast.
    assert report.comparison("cumulative_net_return").retention > 0.95


@pytest.mark.parametrize("history", [2, 3, 5])
def test_names_that_come_and_go_raise_no_flag(history):
    """With noise, about one history in twenty is in the upper tail by chance. These are not."""
    report, _ = _rotated(*_changing_names(history))
    assert report.flag == FLAG_NONE


def test_the_book_refuses_a_settlement_it_cannot_make():
    def direct(settlements, tape=REAL, **options):
        return run_book(
            DAYS,
            _constant(tape),
            tape.opens,
            MARKETS,
            BOOK.config,
            BOOK.limits,
            settlements=settlements,
            **options,
        )

    assert direct({}) == direct(None)
    _refused(NON_SESSION_ROW, direct, {"2019-01-05": {"N0": 1.0}})
    _refused(INVALID_BOOK_INPUTS, direct, {DAYS[50]: {"N0": 1.0}})  # it has an open there
    gone = _cut(REAL, "N0", lambda index: index <= 80)
    twice = {DAYS[81]: {"N0": 1.0}}
    _refused(INVALID_BOOK_INPUTS, direct, twice, gone, final_prices={"N0": 1.0})


def _panel(count: int = 70) -> Panel:
    names = [opaque_lifecycle_id(symbol, DAYS[0]) for symbol in ("AAA", "BBB", "CCC")]
    stamps = [
        SessionStamp(
            day, datetime.combine(date.fromisoformat(day) + timedelta(days=1), time(1), UTC)
        )
        for day in DAYS[:count]
    ]
    rows = []
    for number, name in enumerate(names):
        for index, stamp in enumerate(stamps):
            event = f"{stamp.session}T00:00:00Z"
            price = 50 + 10 * number + math.sin(index * (1.1 + number))
            for field, value in {"open": price, "close": price, "volume": 1000}.items():
                rows.append(PitRow(name, field, event, stamp.decision_time, value, "1d", 1))
    as_of = stamps[-1].decision_time + timedelta(days=200)
    return Panel(tuple(stamps), tuple(rows), as_of, "strict_settled", ())


def test_a_tape_from_a_panel():
    panel = _panel()
    tape = replay_tape_from_panel(panel)
    assert tape.sessions == panel.sessions and tape.opens == build_open_tape(panel).opens
    assert tape.decision_times[DAYS[0]] == "2019-01-03T01:00:00Z"
    part = replay_tape_from_panel(panel, first=DAYS[2], last=DAYS[68])
    assert part.sessions == DAYS[2:69] and all(
        set(o) == set(DAYS[2:69]) for o in part.opens.values()
    )
    markets = {
        day: book.MarketInputs(dollar_volume=dict.fromkeys(part.opens, 1e6))
        for day in part.sessions
    }
    assert len(_run(_momentum, part, markets).draws) == DRAWS


# -- refusals --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "code"),
    [
        ({"seed": -1}, INVALID_RESAMPLED_REPLAY),
        ({"seed": True}, INVALID_RESAMPLED_REPLAY),
        ({"n_resamples": 0}, INVALID_RESAMPLED_REPLAY),
        ({"n_resamples": 10_001}, INVALID_RESAMPLED_REPLAY),
        ({"n_resamples": 18}, INVALID_RESAMPLED_REPLAY),  # cannot reach 0.05
        ({"block_sessions": 41}, INVALID_RESAMPLED_REPLAY),  # fewer than four blocks
        ({"block_sessions": 15.0}, INVALID_RESAMPLED_REPLAY),
        ({"block_sessions": 9}, RESAMPLE_REFUSED),  # the stress package's own limit
        (
            {"resample_blocks": lambda tape, **_: stress.Resample(tape, 0, 15, (), "")},
            RESAMPLE_REFUSED,
        ),
        ({"markets": {d: MARKETS[d] for d in DAYS[1:]}}, INVALID_RESAMPLED_REPLAY),
        ({"markets": MARKETS | {"2019-01-05": MARKETS[DAYS[0]]}}, NON_SESSION_ROW),
        ({"final_prices": {"N0": math.nan}}, INVALID_RESAMPLED_REPLAY),
    ],
)
def test_bad_settings_are_refused_before_anything_is_forecast(options, code):
    called = []
    _refused(code, _run, called.append, **options)
    assert not called


def test_bad_forecasts_are_refused():
    for made in (None, (), [{"N0": 1.0}]):
        _refused(REPLAY_FORECAST_INVALID, _run, lambda _, made=made: made)

    def not_a_number(tape):
        return _by_session(tape, lambda *_: math.nan)

    assert "the real tape" in _refused(REPLAY_BOOK_REFUSED, _run, not_a_number)
    late = lambda tape: _momentum(tape)[0 if tape is REAL else 1 :]  # noqa: E731
    assert "draw 0" in _refused(REPLAY_NOT_COMPARABLE, _run, late)


def test_a_metric_that_is_undefined_cannot_decide():
    nobody = {day: replace(market, halted=set(NAMES)) for day, market in MARKETS.items()}
    ratio = OverfitThresholds(metric="return_ratio")
    _refused(REPLAY_NOT_COMPARABLE, _run, _constant, markets=nobody, thresholds=ratio)
    report = _run(_constant, markets=nobody)  # nothing trades anywhere
    assert report.flag == FLAG_NONE and report.comparison("return_ratio").real is None


def test_bad_tapes_and_thresholds_are_refused():
    opens = {"N0": {DAYS[0]: 1.0}}
    _refused(INVALID_RESAMPLED_REPLAY, ReplayTape, DAYS[::-1], opens, TIMES)
    _refused(INVALID_RESAMPLED_REPLAY, ReplayTape, DAYS, {}, TIMES)
    _refused(INVALID_RESAMPLED_REPLAY, ReplayTape, DAYS, opens, {})
    _refused(NON_SESSION_ROW, ReplayTape, DAYS, {"N0": {"2019-01-05": 1.0}}, TIMES)
    for price in (0.0, -1.0, math.inf, "1", None):
        _refused(INVALID_RESAMPLED_REPLAY, ReplayTape, DAYS, {"N0": {DAYS[0]: price}}, TIMES)
    for bad in (
        {"metric": "max_drawdown"},
        {"max_p_value": 0.0},
        {"max_p_value": 1.0},
        {"min_retention": math.nan},
    ):
        _refused(INVALID_RESAMPLED_REPLAY, OverfitThresholds, **bad)


def test_the_sealed_holdout_is_refused():
    days = _weekdays(COUNT, date(2022, 9, 1))
    opens = {name: dict(zip(days, REAL.opens[name].values(), strict=True)) for name in NAMES}
    tape = ReplayTape(days, opens, {day: f"{day}T23:00:00Z" for day in days})
    markets = dict(zip(days, MARKETS.values(), strict=True))
    assert "holdout_sealed" in _refused(RESAMPLE_REFUSED, _run, _momentum, tape, markets)


def test_the_stress_package_is_optional(monkeypatch):
    monkeypatch.setitem(sys.modules, "tessera_trading_stress", None)
    _refused(OPTIONAL_PACKAGE_ABSENT, _run, _momentum)


def _own_blocks(tape, *, seed, block_sessions):
    """A caller's resampler: the stress package's draws, made without it."""
    rng = random.Random(seed)
    count = len(tape.rows)
    starts = [rng.randrange(count - block_sessions + 1) for _ in range(-(-count // block_sessions))]
    picked = [tape.rows[start + step] for start in starts for step in range(block_sessions)]
    rows = tuple(
        replace(row, session=day, as_of=day)
        for day, row in zip(tape.sessions, picked, strict=False)
    )
    return SimpleNamespace(
        tape=replace(tape, rows=rows, origin="resampled"),
        seed=seed,
        block_starts=tuple(tape.sessions[start] for start in starts),
    )


def test_a_custom_resampler_runs_without_the_stress_package(monkeypatch):
    """The whole run and its record, with names that come and go, in the default's bytes."""
    tape, finals = _changing_names(1)
    expected = _run(_rotating, tape, final_prices=finals)
    record = expected.as_dict()
    assert stress.make_record(record["kind"], stress.RESAMPLED, record["payload"]) == record
    assert stress.canonical_bytes(record) == expected.canonical_bytes()

    monkeypatch.setitem(sys.modules, "tessera_trading_stress", None)
    custom = {"resample_blocks": _own_blocks, "final_prices": finals}
    report = _run(_rotating, tape, **custom)
    assert len(report.draws) == DRAWS and report.real.tape_digest == tape.digest
    assert report.canonical_bytes() == expected.canonical_bytes()
    assert _run(_rotating, tape, block_sessions=None, **custom).block_sessions == 15


def test_a_custom_resampler_is_checked_without_the_stress_package(monkeypatch):
    monkeypatch.setitem(sys.modules, "tessera_trading_stress", None)

    def refuses(tape, **options):
        return replace(tape, rows=())

    def not_labelled(tape, **options):
        return SimpleNamespace(tape=tape, seed=0, block_starts=())

    def breaks(tape, **options):
        raise ValueError("a bug, not a refusal")

    called = []
    detail = _refused(RESAMPLE_REFUSED, _run, called.append, resample_blocks=refuses)
    assert "tape_empty" in detail
    _refused(RESAMPLE_REFUSED, _run, called.append, resample_blocks=not_labelled)

    def nothing(tape, **options):
        return None

    def bare_tape(tape, **options):
        return _own_blocks(tape, **options).tape

    def without_starts(tape, **options):
        return SimpleNamespace(tape=bare_tape(tape, **options), seed=0)

    for wrong in (nothing, bare_tape, without_starts):
        detail = _refused(RESAMPLE_REFUSED, _run, called.append, resample_blocks=wrong)
        assert "tape, seed and block_starts" in detail
    with pytest.raises(ValueError, match="a bug"):
        _run(called.append, resample_blocks=breaks)
    _refused(INVALID_RESAMPLED_REPLAY, _run, called.append, resample_blocks=_own_blocks, seed=-1)
    days = _weekdays(COUNT, date(2022, 9, 1))
    opens = {name: dict(zip(days, REAL.opens[name].values(), strict=True)) for name in NAMES}
    sealed = ReplayTape(days, opens, {day: f"{day}T23:00:00Z" for day in days})
    markets = dict(zip(days, MARKETS.values(), strict=True))
    detail = _refused(
        RESAMPLE_REFUSED, _run, called.append, sealed, markets, resample_blocks=_own_blocks
    )
    assert "holdout_sealed" in detail
    assert not called


def test_the_own_tape_follows_the_stress_package():
    assert _replay_tape.SEALED_WINDOW_START == stress.HOLDOUT_START
    for name in ("DEFAULT_BLOCK_SESSIONS", "RECORD_FORMAT", "RESAMPLED", "SYNTHETIC"):
        assert getattr(_replay_tape, name) == getattr(stress, name)
    for name in ("RETURNS", "PRICES", "ORIGINS"):
        assert getattr(_replay_tape, name) == getattr(stress.tape, name)

    def tapes(kit):
        days = [("2020-01-02", {"B": 2, "A": 1.0}), ("2020-01-03", {"A": None, "B": 3.0})]
        days.append(("2020-01-06", {"A": 1.5, "B": 2.5}))
        prices = kit.make_tape(days, kind="prices")
        returns = kit.returns_from_prices(prices)
        return [t.as_dict() for t in (prices, returns, kit.prices_from_returns(returns, base=1.0))]

    assert tapes(_replay_tape) == tapes(stress)
    value = {"b": -0.0, "a": [1, (0.1, None, True)], "c": "\u00e9"}
    assert _replay_tape.canonical_bytes(value) == stress.canonical_bytes(value)
    day = "2020-01-02"
    for bad in (
        lambda kit: kit.make_tape([]),
        lambda kit: kit.make_tape([(day, {"A": -1.5})]),
        lambda kit: kit.make_tape([(day, {"A": 0.0})], kind="prices"),
        lambda kit: kit.make_tape([(day, {"A": math.nan})]),
        lambda kit: kit.make_tape([(day, {"A": True})]),
        lambda kit: kit.make_tape([(day, {"": 0.0})]),
        lambda kit: kit.make_tape([(day, None)]),
        lambda kit: kit.make_tape([(day, {}), (day, {})]),
        lambda kit: kit.make_tape([("2020-1-2", {})]),
        lambda kit: kit.make_tape([("2023-01-01", {})]),
        lambda kit: kit.make_tape([(day, {})], kind="other"),
        lambda kit: kit.TapeRow(day, {}, as_of="2020-01-03"),
        lambda kit: kit.returns_from_prices(kit.make_tape([(day, {})])),
        lambda kit: kit.returns_from_prices(kit.make_tape([(day, {})], kind="prices")),
        lambda kit: kit.prices_from_returns(kit.make_tape([(day, {})], kind="prices"), base=1.0),
        lambda kit: kit.digest({1: 2}),
        lambda kit: kit.digest(math.inf),
        lambda kit: kit.digest({1, 2}),
    ):
        found = []
        for kit in (_replay_tape, stress):
            with pytest.raises(kit.StressRefused) as caught:
                bad(kit)
            found.append((caught.value.code, str(caught.value)))
        assert found[0] == found[1]


def test_the_package_still_imports_without_its_peers():
    package = str(ROOT / "packages" / "tessera-trading-strategy" / "src")
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); import tessera_trading_strategy as s\n"
        "assert all(hasattr(s, name) for name in s.__all__ if name not in s._DAILY)\n"
        "found = {m.split('.')[0] for m in sys.modules if m.startswith('tessera_')}\n"
        "assert found == {'tessera_trading_strategy'}, found\n"
    )
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    subprocess.run([sys.executable, "-c", code, package], env=env, check=True)
    assert strategy.__all__ == sorted(strategy.__all__)
