"""One session clock: a forecast of session t trades at the open of t+1 (tessera-trading)."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from trading_package import trading  # noqa: F401  (puts tessera_trading on the path)

_PACKAGES = Path(__file__).resolve().parents[1] / "packages"
for _name in ("tessera-trading-book", "tessera-trading-strategy"):
    if str(_PACKAGES / _name / "src") not in sys.path:
        sys.path.insert(0, str(_PACKAGES / _name / "src"))

import tessera_trading_book as book  # noqa: E402
from tessera_trading_strategy import (  # noqa: E402
    FORECAST_NOT_BEFORE_FILL,
    NON_SESSION_ROW,
    StrategyError,
)
from tessera_trading_strategy.book_step import (  # noqa: E402
    INVALID_BOOK_INPUTS,
    SessionForecast,
    build_replay_periods,
    check_forecast_before_fill,
    run_book,
    session_open,
)

# A Friday, a weekend, and the change to summer time on Sunday 2022-03-13.
SESSIONS = ("2022-03-10", "2022-03-11", "2022-03-14", "2022-03-15", "2022-03-16", "2022-03-17")
NAMES = ("A", "B")
MARKET = book.MarketInputs(dollar_volume={"A": 1e6, "B": 1e6})
MARKETS = dict.fromkeys(SESSIONS, MARKET)
# One of the two names is held, and it is replaced as soon as it is ranked second.
CONFIG = book.PlannerConfig(
    cost_bps_per_side=10, rank_buffer=book.RankBufferConfig(0.5, 0.5), band_weight=0.0
)
LIMITS = book.BookLimits()
EDGE = 0.05


def _close(session: str) -> str:
    """A decision time after the close: 21:00 UTC is 16:00 or 17:00 in New York."""
    return f"{session}T21:00:00Z"


def _forecast(session: str, favourite: str, as_of: str | None = None) -> SessionForecast:
    scores = {name: float(name == favourite) for name in NAMES}
    return SessionForecast(session, as_of or _close(session), scores)


def _tape(winners: dict[str, str]) -> dict[str, dict[str, float]]:
    """Opens at which ``winners[s]`` gains EDGE from the previous session's open to that of s."""
    level = dict.fromkeys(NAMES, 100.0)
    tape: dict[str, dict[str, float]] = {name: {} for name in NAMES}
    for session in SESSIONS:
        if session in winners:
            level[winners[session]] *= 1 + EDGE
        for name in NAMES:
            tape[name][session] = level[name]
    return tape


FLAT = _tape({})
# A and B gain in turn, so holding the last winner always misses the next one.
WINNERS = {session: NAMES[i % 2] for i, session in enumerate(SESSIONS)}


def _refused(code, call, *args, **kwargs) -> str:
    with pytest.raises(StrategyError) as caught:
        call(*args, **kwargs)
    assert caught.value.code == code
    return caught.value.detail


def test_the_open_is_half_past_nine_in_new_york_on_either_side_of_summer_time():
    assert session_open("2022-03-11") == datetime(2022, 3, 11, 14, 30, tzinfo=UTC)
    assert session_open("2022-03-14") == datetime(2022, 3, 14, 13, 30, tzinfo=UTC)
    _refused(INVALID_BOOK_INPUTS, session_open, "20220314")


@pytest.mark.parametrize(
    "as_of",
    [
        "2022-03-14T13:30:00Z",  # the open itself
        "2022-03-14T14:00:00Z",  # after it, though before the open in winter time
        "2022-03-14T09:30:00-04:00",
        "2022-03-14T21:00:00Z",
        "2022-03-15T00:00:00Z",
    ],
)
def test_a_forecast_dated_on_or_after_its_fill_open_is_refused(as_of):
    late = [_forecast("2022-03-11", "A", as_of)]
    detail = _refused(
        FORECAST_NOT_BEFORE_FILL, run_book, SESSIONS, late, FLAT, MARKETS, CONFIG, LIMITS
    )
    assert "2022-03-14 open" in detail


def test_a_forecast_just_before_the_open_trades_and_keeps_its_as_of():
    early = [_forecast("2022-03-11", "A", "2022-03-14T13:29:59Z")]
    run = run_book(SESSIONS, early, FLAT, MARKETS, CONFIG, LIMITS)
    assert run.result.records[0].plan.as_of == "2022-03-14T13:29:59Z"
    # 23:00 in New York is already the next day in UTC, which is the date the book compares.
    night = check_forecast_before_fill("2022-03-13T23:00:00-04:00", "2022-03-14")
    assert night == datetime(2022, 3, 14, 3, tzinfo=UTC)


@pytest.mark.parametrize("as_of", ["2022-03-11T21:00:00", "2022-03-11", "soon", None, 5])
def test_an_as_of_without_a_zone_is_refused(as_of):
    _refused(INVALID_BOOK_INPUTS, check_forecast_before_fill, as_of, "2022-03-14")


def test_periods_are_keyed_by_fill_session():
    forecasts = [_forecast("2022-03-11", "A"), _forecast("2022-03-15", "B")]
    run = run_book(SESSIONS, forecasts, FLAT, MARKETS, CONFIG, LIMITS)
    assert [(p.period, p.forecast_session, p.forecast_as_of) for p in run.periods] == [
        ("2022-03-14", "2022-03-11", "2022-03-11T21:00:00Z"),
        ("2022-03-15", None, None),
        ("2022-03-16", "2022-03-15", "2022-03-15T21:00:00Z"),
        ("2022-03-17", None, None),
    ]
    assert [r.period for r in run.result.records] == [p.period for p in run.periods]
    assert [p.turnover for p in run.periods] == list(run.result.turnover)
    assert run.periods[0].turnover > 0 and run.periods[1].turnover == 0


def test_a_planted_next_open_edge_is_earned():
    # The forecast of t names the winner of open(t+1) -> open(t+2), the label's window.
    forecasts = [
        _forecast(t, WINNERS[exit_]) for t, exit_ in zip(SESSIONS, SESSIONS[2:], strict=False)
    ]
    run = run_book(SESSIONS, forecasts, _tape(WINNERS), MARKETS, CONFIG, LIMITS)
    gross = [p.gross_return for p in run.periods]
    assert gross[0] == 0.0  # nothing was held into the first fill
    assert gross[1:] == pytest.approx([EDGE] * 4)
    assert run.result.metrics is not None


def _same_close_scores() -> dict[str, str]:
    """For each session t, the winner of the move that ends at the next open."""
    return {t: WINNERS[after] for t, after in zip(SESSIONS, SESSIONS[1:], strict=False)}


def test_a_same_close_edge_is_not_earned():
    # The whole move happens between the close the forecast saw and the open it fills at.
    forecasts = [_forecast(t, name) for t, name in _same_close_scores().items()]
    run = run_book(SESSIONS, forecasts, _tape(WINNERS), MARKETS, CONFIG, LIMITS)
    assert [p.gross_return for p in run.periods] == pytest.approx([0.0] * 5)


def test_filling_at_the_close_the_forecast_saw_is_refused():
    # Nothing moves between open and close here, so these prices are also the closes.
    closes = _tape(WINNERS)
    # The book's own check compares dates only, so filling at the close of t earns every gap.
    steps = [
        book.ReplayPeriod(
            t,
            {name: closes[name][t] for name in NAMES},
            MARKET,
            [{"instrument": n, "value": float(n == winner), "as_of": _close(t)} for n in NAMES],
        )
        for t, winner in _same_close_scores().items()
    ]
    assert book.replay_book(steps, CONFIG, LIMITS).gross_returns[1:] == pytest.approx([EDGE] * 4)

    # Here a fill on t needs a forecast of the session before it, and that one saw t's close.
    shifted = [
        _forecast(before, _same_close_scores()[t], _close(t))
        for before, t in zip(SESSIONS, SESSIONS[1:-1], strict=False)
    ]
    for forecast in shifted:
        _refused(
            FORECAST_NOT_BEFORE_FILL,
            run_book,
            SESSIONS,
            [forecast],
            closes,
            MARKETS,
            CONFIG,
            LIMITS,
        )


def test_a_delisted_name_is_paid_its_final_price_after_its_last_open():
    tape = {"A": {s: 100.0 for s in SESSIONS[:3]}, "B": dict.fromkeys(SESSIONS, 100.0)}
    # B is still priced on the last session, so its final price is not used in this run.
    final = {"A": 40.0, "B": 1.0, "never on the tape": 1.0}
    run = run_book(
        SESSIONS, [_forecast(SESSIONS[0], "A")], tape, MARKETS, CONFIG, LIMITS, final_prices=final
    )
    assert [p.gross_return for p in run.periods] == pytest.approx([0.0, 0.0, -0.6, 0.0, 0.0])
    assert run.result.weights[1] == {"A": 1.0} and run.result.weights[2] == {}


def test_unusable_inputs_are_refused():
    forecasts = [_forecast("2022-03-11", "A")]

    def build(sessions=SESSIONS, made=forecasts, tape=FLAT, markets=MARKETS):
        return build_replay_periods(sessions, made, tape, markets)

    assert len(build()) == 4
    settled = book.MarketInputs(dollar_volume={"A": 1.0}, delisted={"A"})
    moved = book.MarketInputs(dollar_volume={"A": 1.0}, returns={"A": 0.1})
    for change in (
        {"made": []},
        {"made": forecasts * 2},
        {"made": [_forecast(SESSIONS[-1], "A")]},  # nothing to fill at
        {"made": [_forecast("2022-03-12", "A")]},  # a Saturday
        {"made": [SessionForecast("2022-03-11", _close("2022-03-11"), {})]},
        {"sessions": SESSIONS[::-1]},
        {"markets": {}},
        {"markets": MARKETS | {"2022-03-11": settled}},
        {"markets": MARKETS | {"2022-03-11": moved}},
        {"tape": {"A": {"2022-03-14": 0.0}}},
    ):
        _refused(INVALID_BOOK_INPUTS, build, **change)
    _refused(NON_SESSION_ROW, build, tape={"A": {"2022-03-12": 1.0}})
    _refused(NON_SESSION_ROW, build, markets=MARKETS | {"2022-03-12": MARKET})
