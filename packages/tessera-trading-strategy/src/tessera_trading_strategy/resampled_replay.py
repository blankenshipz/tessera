"""Real versus resampled replay of the book: does a policy need the exact history it was run on?

The book is replayed once on the real adjusted open tape, then on ``n_resamples`` rearrangements
of it. Each is made by ``resample_blocks`` of ``tessera-trading-stress``: runs of consecutive
sessions, drawn with replacement, every name moving together. What persists within a block
survives; which date came when does not. A policy that memorized the dates of the real tape wins
there and nowhere else.

**Forecasts are rebuilt.** ``forecaster`` is called once per tape, on that tape, and the book
trades only what that call returned. Recorded forecasts were not made for a rearranged tape, which
is why :mod:`.stress_adapter` refuses one. The forecaster is not told which tape is the real one.

**One clock.** Every tape has the real calendar and decision times. A resampled session takes its
returns and its ``MarketInputs`` from the same source session, so volumes and halts move with the
prices they belong to. The first session has no return to draw: it is the base the first drawn
returns are earned on, and its market is that of the session before the first block.

**Names that come and go.** A block can start where a held name is not listed, which cannot happen
on the real tape. A resampled book is then paid in cash at the name's last price, and at its final
price in the session that pays it. Left in the book, the name would be frozen without a price, and
its weight would earn nothing in the resampled books only. A gap inside a name's listed life is a
halt, and freezes the holding on every tape. So does the end of a name without a final price, but
in a resampled book only until a block starts where the name is not listed. A name may be listed
again in a later block. Its prices go on from its last open, and the payout is not shown in them.

**Flags.** ``fragile`` when the real result is in the upper tail of the resampled ones, or when
the typical resampled result keeps too little of it. ``overfit`` when both hold. See
:class:`OverfitThresholds`.

**What it cannot see.** A forecaster that reads ahead on the tape it is given wins on every tape,
and so does one that memorized which names did well over the whole history, because names keep
their own returns. Neither is flagged. A real signal that needs more sessions than a block is cut
at the joins and can be flagged. The result describes one policy on one history. It is labelled
``resampled`` and is never a gate verdict.

``tessera-trading-stress`` is optional. It is imported only for its own ``resample_blocks``, the
default. With the caller's, the tapes come from :mod:`._replay_tape`, and equal draws give equal
bytes.
"""

# The package exports these names, and importing it must not need the peer packages. They are
# imported where they are used.

from __future__ import annotations

import hashlib
import itertools
import math
import statistics
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass, replace
from datetime import datetime
from enum import Enum
from functools import partial
from types import MappingProxyType, ModuleType
from typing import TYPE_CHECKING, Any

from . import _replay_tape
from ._replay_tape import PRICES, RESAMPLED, RETURNS, digest, make_record
from .errors import NON_SESSION_ROW, StrategyError

if TYPE_CHECKING:
    from tessera_trading_book import (
        BookLimits,
        EnvelopeConfig,
        GuardLimits,
        MarketInputs,
        Planner,
        PlannerConfig,
    )
    from tessera_trading_panel import Panel
    from tessera_trading_stress import Resample, Tape

    from .book_step import BookRun, SessionForecast

INVALID_RESAMPLED_REPLAY = "invalid_resampled_replay"
RESAMPLE_REFUSED = "resample_refused"
REPLAY_FORECAST_INVALID = "replay_forecast_invalid"
REPLAY_BOOK_REFUSED = "replay_book_refused"
REPLAY_NOT_COMPARABLE = "replay_not_comparable"

RECORD_KIND = "resampled_replay"
NOTE = (
    "Resampled history, simulated fills. A check for reliance on the exact real history; "
    "not a gate verdict."
)
DEFAULT_RESAMPLES = 100
MAX_RESAMPLES = 10_000
#: The history must hold this many blocks. With fewer, most draws are mostly the real order.
MIN_BLOCKS = 4

FLAG_NONE = "none"
FLAG_FRAGILE = "fragile"
FLAG_OVERFIT = "overfit"
UPPER_TAIL = "real_in_upper_tail"
COLLAPSED = "resampled_performance_collapsed"

BASE_LEVEL = 1.0  # as every name starts on the open tape
#: What is compared, and whether more of it is better. None has no better side.
_COMPARED: dict[str, bool | None] = {
    "cumulative_net_return": True,
    "return_ratio": True,
    "max_drawdown": False,
    "mean_turnover": None,
    "total_cost": None,
}
_DECIDING = ("cumulative_net_return", "return_ratio")
_QUANTILES = {
    "min": 0.0,
    "q05": 0.05,
    "q25": 0.25,
    "q50": 0.5,
    "q75": 0.75,
    "q95": 0.95,
    "max": 1.0,
}


def _invalid(detail: str) -> StrategyError:
    return StrategyError(INVALID_RESAMPLED_REPLAY, detail)


def _whole(value: Any, name: str, low: int, high: int | None = None) -> int:
    if type(value) is not int or value < low or (high is not None and value > high):
        limit = f"at least {low}" if high is None else f"from {low} to {high}"
        raise _invalid(f"{name} must be a whole number {limit}")
    return value


def _number(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise _invalid(f"{name} is not a finite number")
    return float(value)


# -- inputs --------------------------------------------------------------------------------


@dataclass(frozen=True)
class ReplayTape:
    """What a forecaster is given, and all it is given. Real and resampled tapes look the same.

    ``sessions`` is the calendar, in order and without gaps. ``opens`` is entity -> session ->
    adjusted open, as in ``price_tape.OpenTape``; only ratios within one entity mean anything.
    ``decision_times`` gives each session's decision time, the ``as_of`` of a forecast made for it.
    It is stored as UTC text. The mappings are read-only copies.

    The whole tape is here, so a forecaster must itself use only opens up to the session it
    forecasts for."""

    sessions: tuple[str, ...]
    opens: Mapping[str, Mapping[str, float]]
    decision_times: Mapping[str, str | datetime]

    def __post_init__(self) -> None:
        from .book_step import _instant, session_open

        sessions = tuple(self.sessions)
        for session in sessions:
            session_open(session)
        if any(a >= b for a, b in itertools.pairwise(sessions)):
            raise _invalid("sessions must be in increasing order without repeats")
        if not isinstance(self.opens, Mapping) or not self.opens:
            raise _invalid("a tape needs the opens of at least one name")
        known = set(sessions)
        opens = {}
        for name, found in sorted(self.opens.items()):
            if unknown := sorted(set(found) - known):
                raise StrategyError(
                    NON_SESSION_ROW, f"{name!r} has an open on {unknown[0]!r}, not a session"
                )
            levels = {day: _number(found[day], f"{name!r} on {day}") for day in sorted(found)}
            if any(level <= 0.0 for level in levels.values()):
                raise _invalid(f"{name!r} has an open that is not above 0")
            opens[name] = MappingProxyType(levels)
        if missing := sorted(known - set(self.decision_times)):
            raise _invalid(f"{missing[0]} has no decision time")
        times = {
            session: _instant(self.decision_times[session]).isoformat().replace("+00:00", "Z")
            for session in sessions
        }
        object.__setattr__(self, "sessions", sessions)
        object.__setattr__(self, "opens", MappingProxyType(opens))
        object.__setattr__(self, "decision_times", MappingProxyType(times))

    @property
    def digest(self) -> str:
        """SHA-256 of the canonical JSON."""
        return digest(_plain(self))


def replay_tape_from_panel(
    panel: Panel, *, first: str | None = None, last: str | None = None
) -> ReplayTape:
    """The real tape of ``panel``: its adjusted opens (``build_open_tape``) and decision times,
    from session ``first`` to ``last``, both included.

    Start where trailing dollar volume is known. A resampled replay needs market inputs for every
    session of the tape, and any of them can be drawn into the traded part."""
    from .price_tape import build_open_tape

    start = 0 if first is None else panel.index(first)
    end = len(panel.stamps) if last is None else panel.index(last) + 1
    times = {stamp.session: stamp.decision_time for stamp in panel.stamps[start:end]}
    opens = {
        name: {day: price for day, price in found.items() if day in times}
        for name, found in build_open_tape(panel).opens.items()
    }
    return ReplayTape(tuple(times), {name: found for name, found in opens.items() if found}, times)


@dataclass(frozen=True)
class ReplayBook:
    """The book every tape is replayed with: the settings of ``run_book``.

    ``planner_label`` is your name for what ``make_planner`` makes, with its version and settings.
    It is recorded in ``settings_digest``. A planner is code and cannot be digested: without a
    label the digest says only that there was a custom one, so two different planners give the same
    digest. With one, telling them apart is up to the label."""

    config: PlannerConfig
    limits: BookLimits
    envelope: EnvelopeConfig | None = None
    guard_limits: GuardLimits | None = None
    make_planner: Callable[[], Planner] | None = None
    planner_label: str | None = None

    def __post_init__(self) -> None:
        label = self.planner_label
        if label is None:
            return
        if not isinstance(label, str) or not label.strip():
            raise _invalid("planner_label must be text that is not blank")
        if self.make_planner is None:
            raise _invalid("planner_label names a custom planner, and there is no make_planner")


@dataclass(frozen=True)
class OverfitThresholds:
    """When a result is flagged. The defaults are conventions, not calibrated values.

    ``metric`` is the one that decides: ``cumulative_net_return`` or ``return_ratio``. The others
    are reported only.
    ``max_p_value``: the real result is in the upper tail when its p-value is at most this.
    ``min_retention``: resampled performance has collapsed when the real result is above 0 and the
    median resampled one is less than this share of it."""

    metric: str = "cumulative_net_return"
    max_p_value: float = 0.05
    min_retention: float = 0.5

    def __post_init__(self) -> None:
        if self.metric not in _DECIDING:
            raise _invalid(f"metric must be one of {', '.join(_DECIDING)}")
        for name in ("max_p_value", "min_retention"):
            value = _number(getattr(self, name), name)
            if not 0.0 < value < 1.0:
                raise _invalid(f"{name} must be above 0 and below 1")
            object.__setattr__(self, name, value)


# -- results -------------------------------------------------------------------------------


@dataclass(frozen=True)
class ReplayOutcome:
    """One replay. ``metrics`` are the book's ``BookMetrics`` by name. The digests are of the tape
    the forecaster was given and of the forecasts it returned for it."""

    metrics: Mapping[str, Any]
    tape_digest: str
    forecast_digest: str


@dataclass(frozen=True)
class ReplayDraw:
    """One resampled replay. ``block_starts`` are the first source sessions of its blocks."""

    index: int
    seed: int
    block_starts: tuple[str, ...]
    outcome: ReplayOutcome


@dataclass(frozen=True)
class MetricComparison:
    """The real value of one metric within the resampled ones.

    ``gap`` is real minus the resampled median. ``percentile`` is the share of draws below the real
    value, a tie counting half. ``p_value`` is (1 + draws at least as good) / (1 + draws), and None
    for a metric with no better side. ``retention`` is the median as a share of the real value; it
    is None unless more is better and the real value is above 0. When the metric is undefined on
    any tape, everything but ``real`` and ``undefined_draws`` is None."""

    metric: str
    real: float | None
    undefined_draws: int
    gap: float | None = None
    percentile: float | None = None
    p_value: float | None = None
    retention: float | None = None
    quantiles: Mapping[str, float] | None = None


@dataclass(frozen=True)
class ResampledReplayReport:
    """``flag`` is ``none``, ``fragile`` or ``overfit``, and ``reasons`` says what raised it.

    ``settings_digest`` covers the book, the market inputs and the final prices. Of a custom
    planner it holds only ``ReplayBook.planner_label``, and of the forecaster nothing."""

    seed: int
    block_sessions: int
    thresholds: OverfitThresholds
    settings_digest: str
    real: ReplayOutcome
    draws: tuple[ReplayDraw, ...]
    comparisons: tuple[MetricComparison, ...]
    reasons: tuple[str, ...]

    @property
    def fragile(self) -> bool:
        return bool(self.reasons)

    @property
    def overfit(self) -> bool:
        return set(self.reasons) == {UPPER_TAIL, COLLAPSED}

    @property
    def flag(self) -> str:
        return FLAG_OVERFIT if self.overfit else FLAG_FRAGILE if self.fragile else FLAG_NONE

    def comparison(self, metric: str) -> MetricComparison:
        return next(found for found in self.comparisons if found.metric == metric)

    def as_dict(self) -> dict[str, Any]:
        """The stress package's record: labelled ``resampled``, ``gate_verdict`` false, with a
        digest that its ``verify_record`` checks."""
        payload = {
            "note": NOTE,
            "seed": self.seed,
            "n_resamples": len(self.draws),
            "block_sessions": self.block_sessions,
            "thresholds": self.thresholds,
            "settings_digest": self.settings_digest,
            "real": self.real,
            "draws": self.draws,
            "comparisons": {found.metric: found for found in self.comparisons},
            "flag": self.flag,
            "fragile": self.fragile,
            "overfit": self.overfit,
            "reasons": self.reasons,
        }
        return make_record(RECORD_KIND, _plain(payload))

    def canonical_bytes(self) -> bytes:
        """:meth:`as_dict` as canonical JSON. Equal inputs and seeds give equal bytes."""
        return _replay_tape.canonical_bytes(self.as_dict())


# -- the replay ----------------------------------------------------------------------------


def run_resampled_replay(
    tape: ReplayTape,
    forecaster: Callable[[ReplayTape], Iterable[SessionForecast]],
    markets: Mapping[str, MarketInputs],
    book: ReplayBook,
    *,
    seed: int,
    n_resamples: int = DEFAULT_RESAMPLES,
    block_sessions: int | None = None,
    thresholds: OverfitThresholds | None = None,
    final_prices: Mapping[str, float] | None = None,
    resample_blocks: Callable[..., Resample] | None = None,
    book_step: Callable[..., BookRun] | None = None,
) -> ResampledReplayReport:
    """Replay ``book`` on ``tape`` and on ``n_resamples`` rearrangements of it, and compare.

    ``forecaster`` must depend on nothing but the tape, or equal seeds will not give equal bytes.
    Its first forecast must fall on the same session of every tape, so that every replay covers
    the same periods. ``markets`` is ``run_book``'s, but with an entry for every session of the
    tape. ``block_sessions`` is 15 by default. The stress package's resampler takes 10 to 65.

    ``final_prices`` is ``run_book``'s, for the real tape. In a resampled one the payout is made
    in every session drawn from the one that pays it, and the name may trade again in a later
    block. A final price of 0 is refused, because the resampler takes no price of 0.

    ``resample_blocks`` and ``book_step`` replace the stress package's function and ``run_book``,
    with the same arguments. ``book_step`` is given ``settlements`` only for a resampled tape on
    which a name is paid out.

    Your own ``resample_blocks`` does not need the stress package. It is called with a return tape
    and the keywords ``seed`` and ``block_sessions``, and returns an object with ``tape``, ``seed``
    and ``block_starts``. Make its tape with ``dataclasses.replace``: the given tape with
    ``origin="resampled"`` and, for each of its sessions, a row that keeps the ``source_session`` it
    was drawn from. The given tape has the fields of the stress package's ``Tape`` but is not an
    instance of it. A ``ValueError`` with a text ``code`` is reported as ``resample_refused``."""
    from .book_step import run_book

    stress = _stress() if resample_blocks is None else _replay_tape
    _whole(seed, "seed", 0)
    _whole(n_resamples, "n_resamples", 1, MAX_RESAMPLES)
    limits = OverfitThresholds() if thresholds is None else thresholds
    if 1 / (n_resamples + 1) > limits.max_p_value:
        raise _invalid(
            f"{n_resamples} draws cannot give a p-value of {limits.max_p_value:g} or less; "
            f"use at least {math.ceil(1 / limits.max_p_value) - 1}"
        )
    size = stress.DEFAULT_BLOCK_SESSIONS if block_sessions is None else block_sessions
    _whole(size, "block_sessions", 1)
    if len(tape.sessions) - 1 < MIN_BLOCKS * size:
        raise _invalid(
            f"{len(tape.sessions)} sessions are too few: {MIN_BLOCKS} blocks of {size} and the "
            "session before them are needed"
        )
    if missing := sorted(set(tape.sessions) - set(markets)):
        raise _invalid(f"no market inputs for {missing[0]}; every session can be drawn")
    if unknown := sorted(set(markets) - set(tape.sessions)):
        raise StrategyError(NON_SESSION_ROW, f"market inputs for {unknown[0]!r}, not a session")
    finals = {} if final_prices is None else dict(final_prices)
    draw_blocks = stress.resample_blocks if resample_blocks is None else resample_blocks
    step = run_book if book_step is None else book_step
    returns = _returns(stress, tape, finals)

    # One at a time, since a drawn tape is as large as the history. The first comes before any
    # replay, so that settings the stress package refuses cost none.
    drawn = (
        _draw(draw_blocks, returns, _draw_seed(seed, index), size) for index in range(n_resamples)
    )
    drawn = itertools.chain((next(drawn),), drawn)
    replay = partial(_replay, step, forecaster, book)
    real = replay("the real tape", tape, markets, final_prices=finals or None)
    listings = _listings(tape, finals)
    draws = []
    for index, found in enumerate(drawn):
        where = f"draw {index}"
        played, inputs, settlements = _played(stress, tape, markets, found.tape, listings)
        paid = {"settlements": settlements} if settlements else {}
        outcome = replay(where, played, inputs, **paid)
        if outcome.metrics["periods"] != real.metrics["periods"]:
            raise StrategyError(
                REPLAY_NOT_COMPARABLE,
                f"{where} covers {outcome.metrics['periods']} periods and the real tape "
                f"{real.metrics['periods']}: the first forecasts are for different sessions",
            )
        draws.append(ReplayDraw(index, found.seed, tuple(found.block_starts), outcome))

    comparisons = tuple(
        _compare(name, better, real.metrics[name], [d.outcome.metrics[name] for d in draws])
        for name, better in _COMPARED.items()
    )
    settings = {
        "config": book.config,
        "limits": book.limits,
        "envelope": book.envelope,
        "guard_limits": book.guard_limits,
        "custom_planner": book.make_planner is not None,
        "planner_label": book.planner_label,
        "markets": markets,
        "final_prices": finals,
    }
    return ResampledReplayReport(
        seed=seed,
        block_sessions=size,
        thresholds=limits,
        settings_digest=digest(_plain(settings)),
        real=real,
        draws=tuple(draws),
        comparisons=comparisons,
        reasons=_reasons(comparisons, limits),
    )


def _stress() -> ModuleType:
    from .stress_adapter import _stress as load

    return load()


def _draw_seed(seed: int, index: int) -> int:
    """Hashed, so that neighbouring run seeds do not share draws, as ``seed + index`` would."""
    return int.from_bytes(hashlib.sha256(f"{RECORD_KIND}:{seed}:{index}".encode()).digest()[:8])


def _returns(stress: ModuleType, tape: ReplayTape, finals: Mapping[str, float]) -> Tape:
    """The real tape as returns. A payout is the price of the session after the last open."""
    following = dict(itertools.pairwise(tape.sessions))
    marks = {name: dict(found) for name, found in tape.opens.items()}
    for name, value in sorted(finals.items()):
        price = _number(value, f"the final price of {name!r}")
        if price <= 0.0:
            raise _invalid(f"{name!r} is paid {price:g}, which a price tape cannot hold")
        paid = following.get(max(marks[name])) if marks.get(name) else None
        if paid is not None:
            marks[name][paid] = price
    days = ((day, {name: marks[name].get(day) for name in marks}) for day in tape.sessions)
    try:
        return stress.returns_from_prices(stress.make_tape(days, kind=PRICES))
    except stress.StressRefused as error:
        raise StrategyError(RESAMPLE_REFUSED, str(error)) from error


def _draw(draw_blocks: Callable[..., Resample], returns: Tape, seed: int, size: int) -> Resample:
    try:
        found = draw_blocks(returns, seed=seed, block_sessions=size)
    except ValueError as error:
        # A refusal has a code. The caller's function may raise the stress package's or its own.
        if not isinstance(getattr(error, "code", None), str):
            raise
        raise StrategyError(RESAMPLE_REFUSED, str(error)) from error
    if not _is_resample(found, returns):
        raise StrategyError(
            RESAMPLE_REFUSED,
            "resample_blocks must return an object with tape, seed and block_starts, whose tape "
            "holds resampled returns of the same names and sessions",
        )
    return found


def _is_resample(found: Any, returns: Tape) -> bool:
    """Whether a resampler returned what the replay reads. A caller's own may return anything."""
    try:
        drawn, _seed, _starts = found.tape, found.seed, tuple(found.block_starts)
        return (
            drawn.origin == RESAMPLED
            and drawn.kind == RETURNS
            and drawn.sessions == returns.sessions
            and {row.source_session for row in drawn.rows} <= set(returns.sessions)
            and {name for row in drawn.rows for name in row.values} <= set(returns.rows[0].values)
        )
    except (AttributeError, TypeError):
        return False


@dataclass(frozen=True)
class _Listing:
    """A name's first and last open on the real tape, and the session it is paid out in."""

    first: str
    last: str
    paid: str | None

    def earns_on(self, session: str) -> bool:
        """Whether a holder could have come into ``session`` with the name still listed. Not on
        its first session: nobody held it before."""
        return self.first < session <= self.last


def _listings(tape: ReplayTape, finals: Mapping[str, float]) -> dict[str, _Listing]:
    following = dict(itertools.pairwise(tape.sessions))
    return {
        name: _Listing(
            min(found), max(found), following.get(max(found)) if name in finals else None
        )
        for name, found in tape.opens.items()
        if found
    }


def _played(
    stress: ModuleType,
    real: ReplayTape,
    markets: Mapping[str, MarketInputs],
    drawn: Tape,
    listings: Mapping[str, _Listing],
) -> tuple[ReplayTape, dict[str, MarketInputs], dict[str, dict[str, float]]]:
    """A drawn return tape as the tape, the market inputs and the settlements the book trades on.

    A payout is taken out of the tape, as the forecaster is not shown it on the real one."""
    before = dict(zip(real.sessions[1:], real.sessions, strict=False))
    payouts: dict[str, dict[str, float]] = {}  # session -> name -> its return
    rows = []
    for row in drawn.rows:
        values = dict(row.values)
        for name, listing in listings.items():
            if listing.paid == row.source_session and values.get(name) is not None:
                payouts.setdefault(row.session, {})[name] = values[name]
                values[name] = None
        rows.append(replace(row, values=values))
    drawn = replace(drawn, rows=tuple(rows))
    start = real.sessions[0]
    opens: dict[str, dict[str, float]] = {
        name: {start: BASE_LEVEL} for name, move in drawn.rows[0].values.items() if move is not None
    }
    try:
        prices = stress.prices_from_returns(drawn, base=BASE_LEVEL)
    except stress.StressRefused as error:
        raise StrategyError(RESAMPLE_REFUSED, str(error)) from error
    inputs = {start: markets[before[drawn.rows[0].source_session]]}
    settlements: dict[str, dict[str, float]] = {}
    # The last price of each name that can be held: priced, and not paid out since.
    marks = {name: found[start] for name, found in opens.items()}
    previous = before[drawn.rows[0].source_session]
    for row in prices.rows:
        source = row.source_session
        inputs[row.session] = markets[source]
        paid = {
            name: marks[name] * (1.0 + move)
            for name, move in payouts.get(row.session, {}).items()
            if name in marks
        }
        if before[source] != previous:  # a join
            paid |= {
                name: mark
                for name, mark in marks.items()
                if name not in paid and not listings[name].earns_on(source)
            }
        if paid:
            settlements[row.session] = dict(sorted(paid.items()))
            for name in paid:
                del marks[name]
        for name, price in row.values.items():
            if price is not None:
                opens.setdefault(name, {})[row.session] = marks[name] = price
        previous = source
    return ReplayTape(real.sessions, opens, real.decision_times), inputs, settlements


def _replay(
    step: Callable[..., BookRun],
    forecaster: Callable[[ReplayTape], Iterable[SessionForecast]],
    book: ReplayBook,
    where: str,
    tape: ReplayTape,
    markets: Mapping[str, MarketInputs],
    **payouts: Any,
) -> ReplayOutcome:
    from .book_step import SessionForecast

    made = forecaster(tape)
    forecasts = tuple(made) if isinstance(made, Iterable) else ()
    if not forecasts or not all(isinstance(item, SessionForecast) for item in forecasts):
        raise StrategyError(
            REPLAY_FORECAST_INVALID,
            f"{where}: the forecaster must return one or more SessionForecast",
        )
    decided = {item.session: item for item in forecasts}
    try:
        run = step(
            tape.sessions,
            forecasts,
            tape.opens,
            markets,
            book.config,
            book.limits,
            **payouts,
            envelope=book.envelope,
            guard_limits=book.guard_limits,
            make_planner=book.make_planner,
        )
        metrics = _plain(run.result.metrics)
        forecast_digest = digest(
            [[day, str(decided[day].as_of), _plain(decided[day].scores)] for day in sorted(decided)]
        )
    except ValueError as error:
        raise StrategyError(REPLAY_BOOK_REFUSED, f"{where}: {error}") from error
    return ReplayOutcome(MappingProxyType(metrics), tape.digest, forecast_digest)


# -- the comparison ------------------------------------------------------------------------


def _quantile(ordered: Sequence[float], share: float) -> float:
    """Linear between the two nearest order statistics."""
    place = share * (len(ordered) - 1)
    low = math.floor(place)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (place - low)


def _compare(
    metric: str, more_is_better: bool | None, real: float | None, drawn: Sequence[float | None]
) -> MetricComparison:
    values = sorted(value for value in drawn if value is not None)
    undefined = len(drawn) - len(values)
    if real is None or undefined:
        return MetricComparison(metric, real, undefined)
    count = len(values)
    below = sum(value < real for value in values)
    ties = sum(value == real for value in values)
    median = statistics.median(values)
    p_value = retention = None
    if more_is_better is not None:
        better = count - below - ties if more_is_better else below
        p_value = (1 + better + ties) / (1 + count)
    if more_is_better and real > 0.0 and math.isfinite(median / real):
        retention = median / real
    return MetricComparison(
        metric=metric,
        real=real,
        undefined_draws=0,
        gap=real - median,
        percentile=(below + ties / 2) / count,
        p_value=p_value,
        retention=retention,
        quantiles=MappingProxyType(
            {name: _quantile(values, share) for name, share in _QUANTILES.items()}
        ),
    )


def _reasons(comparisons: Iterable[MetricComparison], limits: OverfitThresholds) -> tuple[str, ...]:
    deciding = next(found for found in comparisons if found.metric == limits.metric)
    if deciding.p_value is None:
        raise StrategyError(
            REPLAY_NOT_COMPARABLE,
            f"{limits.metric} is undefined on the real tape or on "
            f"{deciding.undefined_draws} draws, so it cannot decide",
        )
    reasons = []
    if deciding.p_value <= limits.max_p_value:
        reasons.append(UPPER_TAIL)
    if deciding.retention is not None and deciding.retention < limits.min_retention:
        reasons.append(COLLAPSED)
    return tuple(reasons)


def _plain(value: Any) -> Any:
    """Dataclasses as objects of their fields, enums as values and sets in order."""
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: _plain(getattr(value, field.name)) for field in fields(value)}
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, set | frozenset):
        return sorted(value)
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    return value
