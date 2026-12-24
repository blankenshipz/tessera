"""A made-up tape with a planted edge, for exercising the engine.

Returns are a shared factor plus a specific part. Each name has a hidden signal that fades slowly;
``edge`` is how much one unit of it adds to the next session's return, and 0 plants nothing. The
forecaster sees the signal with noise and shrinks it accordingly, so its 1- and 5-session quantiles
are honest. Everything is labelled synthetic and says nothing about a market.

Timing: the forecast for a period is made at the close of the session before it, from returns known
then; the book trades at the period's price and earns the return to the next period's price.
"""

from __future__ import annotations

import math
import random
from datetime import date, timedelta
from statistics import NormalDist

from tessera_trading_book import BookLimits, MarketInputs, ReplayPeriod

from ._canon import PolicyError, finite
from .inputs import INPUT_INVALID, DecisionInputs, InputRow, ReturnHistory
from .spec import PolicySpec

TARGET = "residual_return"
WARM_UP = 80  # sessions of history before the first decision
_LEVELS = ("0.050", "0.100", "0.250", "0.500", "0.750", "0.900", "0.950")
_FADE = 0.95  # the signal's autocorrelation from one session to the next
_NOISE = 0.5  # standard deviation of the forecaster's view around the signal, which has 1


def benchmark_spec(**changes) -> PolicySpec:
    """The settings of the synthetic comparison. They were chosen by hand and not tuned."""
    settings = {
        "risk_aversion": 3.0,
        "uncertainty_aversion": 0.02,
        "cost_bps_per_side": 10.0,
        "turnover_penalty_bps": 2.0,
        "return_source": "quantile_median",
    }
    return PolicySpec(**{**settings, **changes})


def benchmark_limits() -> BookLimits:
    return BookLimits(
        max_position_weight=0.20,
        max_gross=0.98,
        max_turnover=0.30,
        max_participation=0.05,
        capital_usd=1_000_000.0,
    )


def _sessions(count: int) -> list[str]:
    day, out = date(2015, 1, 5), []
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day += timedelta(days=1)
    return out


def synthetic_tape(
    *, seed: int = 0, names: int = 12, periods: int = 20, edge: float = 0.002
) -> tuple[ReplayPeriod, ...]:
    """``periods`` weekday periods. The same arguments always give the same tape."""
    for value, name, low, high in (
        (seed, "seed", 0, 2**63 - 1),
        (names, "names", 2, 500),
        (periods, "periods", 1, 2_000),
    ):
        if type(value) is not int or not low <= value <= high:
            raise PolicyError(INPUT_INVALID, f"{name} must be a whole number from {low} to {high}")
    edge = finite(edge, "edge", INPUT_INVALID, low=0.0, high=0.05)
    source = random.Random(seed)
    symbols = tuple(f"SYN{i:03d}" for i in range(names))
    beta = {s: source.uniform(0.7, 1.3) for s in symbols}
    vol = {s: source.uniform(0.010, 0.025) for s in symbols}
    volume = {s: 2e7 * math.exp(source.gauss(0.0, 0.6)) for s in symbols}
    signal = {s: source.gauss(0.0, 1.0) for s in symbols}
    price = dict.fromkeys(symbols, 100.0)
    days = _sessions(WARM_UP + periods + 1)
    trust = 1.0 / (1.0 + _NOISE**2)
    reach = math.fsum(_FADE**j for j in range(5))
    normal = {level: NormalDist().inv_cdf(float(level)) for level in _LEVELS}

    seen: dict[str, list[float]] = {s: [] for s in symbols}
    known: list[str] = []
    steps = []
    # Each pass stands at the close of ``before`` and moves on to ``today``'s price.
    for index in range(1, len(days)):
        before, today = days[index - 1], days[index]
        as_of = f"{before}T21:00:00Z"
        if index > WARM_UP:
            rows = []
            for s in symbols:
                view = trust * (signal[s] + source.gauss(0.0, _NOISE))
                rows.append(InputRow(as_of, s, TARGET, 1, "rank_score", "score", view))
                for horizon, mean, spread in (
                    (1, edge * view, vol[s]),
                    (5, edge * view * reach, vol[s] * math.sqrt(5.0)),
                ):
                    rows += [
                        InputRow(as_of, s, TARGET, horizon, "quantile", q, mean + spread * z)
                        for q, z in normal.items()
                    ]
            history = ReturnHistory(tuple(known), {s: tuple(seen[s]) for s in symbols})
            steps.append(
                ReplayPeriod(
                    today,
                    dict(price),
                    MarketInputs(dollar_volume=volume, adv_usd=volume, universe=symbols),
                    DecisionInputs(as_of, tuple(rows), history, synthetic=True),
                )
            )
        # The return from today's price to the next one, known at today's close.
        shared = source.gauss(0.0003, 0.008)
        for s in symbols:
            moved = beta[s] * shared + edge * signal[s] + source.gauss(0.0, vol[s])
            moved = max(moved, -0.5)
            seen[s].append(moved)
            price[s] *= 1.0 + moved
            signal[s] = _FADE * signal[s] + source.gauss(0.0, math.sqrt(1.0 - _FADE**2))
        known.append(f"{today}T21:00:00Z")
    return tuple(steps)
