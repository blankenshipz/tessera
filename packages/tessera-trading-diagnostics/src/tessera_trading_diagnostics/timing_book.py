"""The book timing metrics and their do-nothing floor. Synthetic only, never a gate number.

The book, its legs and its cost are those of ``tessera_trading_book``. Nothing is re-specified.

**Calendar.** The book decided at session *t* trades at ``open(t+1)`` and is held to
``open(t+2)``. Alpha planted at *t* acts on that window, so it is earned in period *t + 1*.

**Planted alpha** of a name at *t* is the return its signal predicts by construction::

    PLANTED_NAME_VOL * volatility_multiplier[t] * loading_multiplier[t] * ic * signal[t]

The multipliers and ``ic`` are in ``panel.truth``. Planted alpha is always centred on its mean over
the session's universe, so holding the whole universe equally holds none.

**Capture ratio** = net alpha realised through the book / gross alpha planted:

* the numerator sums, over every period, the book's net return less the return of the universe
  (equal weights) on the share of the book that was invested. Net is after the book's own costs,
  including building it;
* the denominator sums, over every decision session but the last, the mean centred planted alpha of
  the session's best names by planted alpha. Their number is the book's own entry cutoff. This is
  a book that is re-picked each session with full knowledge and pays nothing.

The numerator uses realised returns, so the ratio is noisy, can be negative and can exceed 1. The
``held`` alpha is the planted alpha of the weights the book held, with no return noise and no cost.

**Response latency** = sessions from a planted onset to the book's response:

* an onset is the first session of a ``signal_loading`` shift that reverses the planted signal.
  Other shifts do not change which names are best, so a rank book has nothing to respond to. The
  onsets come from ``panel.truth``: they are not in the pre-registration;
* the book's *exposure* on a session is its held planted alpha over the best names' (as above).
  Its baseline is the same ratio of sums over the last :data:`BASELINE_SESSIONS` sessions before
  the onset with the signal's old sign;
* the response is the first session, from the onset until the signal's sign changes again or the
  book ends, whose exposure is at least :data:`RESPONSE_SHARE` of the baseline. A response on the
  onset session has latency 0;
* a book with no response in that window is *censored*, and counts as the window's length. That is
  a lower bound. An onset with a baseline that is not positive is undefined and is left out.

The value is the mean over the defined onsets. Read it with ``censored``.

**Floor.** The do-nothing book over the same periods, at the same cost, bought at the first
session's dollar-volume weights. It has the same capture denominator. Its latency is measured
against the level the book itself had to reach, so that a floor with no exposure to lose does not
seem to respond at once. On a small panel its few large names can still reach that level by chance,
without a trade, so read the latency over many cells and not from one.

**Scope.** Both metrics need planted truth, so each is ``synthetic_only`` unless the
pre-registration declares a proxy for it. With a proxy the scope is ``proxy_declared``. The numbers
here are still synthetic, and the proxy itself is not computed.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from tessera_trading_book import (
    BookLimits,
    PlannerConfig,
    benchmark_weights,
    book_metrics,
    break_even_cost,
    compare_to_floor,
    flat_cost,
    market_periods,
    names_in_top,
    replay_book,
    run_do_nothing,
)
from tessera_trading_panel import Panel, Shift, synthesize
from tessera_trading_panel.synth import LOADING

from .prereg import EVIDENCE, Cell, DiagnosticsRefused, Prereg, Proxy
from .timing_ic import (
    _TAIL_SESSIONS,
    SIGNAL_FIELD,
    DayValues,
    _checked,
    _invalid,
    _tape,
    signal_scores,
)

TIMING_BOOK_FORMAT = "tessera-trading-diagnostics-timing-book-v1"
SYNTHETIC_ONLY = "synthetic_only"
PROXY_DECLARED = "proxy_declared"

# The panel's idiosyncratic volatility per session. Its truth does not state it, so it is fixed
# here, and a test keeps it equal to the generator's.
PLANTED_NAME_VOL = 0.015
BASELINE_SESSIONS = 10
RESPONSE_SHARE = 0.5
DEFAULT_COST_GRID_BPS = (5.0, 10.0, 20.0)


def _numbers(values: Iterable[Any], name: str, count: int) -> tuple[float, ...]:
    found = tuple(values)
    if len(found) != count:
        raise _invalid(f"{name} needs one number for each session")
    if any(
        isinstance(x, bool) or not isinstance(x, int | float) or not math.isfinite(x) for x in found
    ):
        raise _invalid(f"{name} must hold finite numbers")
    return tuple(float(x) for x in found)


@dataclass(frozen=True)
class BookPath:
    """A book by session: the weights held out of it, and the net return of the period. The
    return before cost and the turnover, in the book's ``convention``, are only needed by
    :func:`book_cost_sensitivity`."""

    weights: DayValues
    net_returns: tuple[float, ...]
    gross_returns: tuple[float, ...] | None = None
    turnover: tuple[float, ...] | None = None
    convention: str = "half_sum"


@dataclass(frozen=True)
class BookTimingInputs:
    """What the book metrics read, one entry for each session of the book.

    ``planted`` is the uncentred planted alpha of every name that trades. ``universe_returns[i]``
    is the equal-weight return, in period *i*, of the universe of session *i - 1*; the first is not
    used. ``loading`` is the planted loading multiplier. ``onsets`` are the sessions on which it
    changes sign to be measured. ``top_fraction`` is the book's entry cutoff."""

    evidence: str
    sessions: tuple[str, ...]
    universe: Mapping[str, tuple[str, ...]]
    planted: DayValues
    universe_returns: tuple[float, ...]
    loading: tuple[float, ...]
    onsets: tuple[str, ...]
    top_fraction: float
    book: BookPath
    floor: BookPath

    def __post_init__(self) -> None:
        if self.evidence != EVIDENCE:
            raise DiagnosticsRefused("not_synthetic", f"evidence must be {EVIDENCE}")
        sessions = tuple(self.sessions)
        if len(sessions) < 2 or any(not isinstance(day, str) for day in sessions):
            raise _invalid("sessions must be a list of at least two dates")
        if any(a >= b for a, b in itertools.pairwise(sessions)):
            raise _invalid("sessions must be strictly increasing")
        count = len(sessions)
        position = {day: index for index, day in enumerate(sessions)}
        planted = _checked(self.planted, "planted", position)
        if not isinstance(self.universe, Mapping) or set(self.universe) != set(sessions):
            raise _invalid("universe must list the names of every session")
        universe = {day: tuple(sorted(self.universe[day])) for day in sessions}
        for day, names in universe.items():
            if not names or not set(names) <= set(planted.get(day, {})):
                raise _invalid(f"universe[{day}] needs names, each with a planted alpha")
        share = self.top_fraction
        if isinstance(share, bool) or not isinstance(share, int | float) or not 0 < share <= 1:
            raise _invalid("top_fraction must be in (0, 1]")
        loading = _numbers(self.loading, "loading", count)
        onsets = tuple(self.onsets)
        for day in onsets:
            at = position.get(day)
            if at is None:
                raise DiagnosticsRefused("onset_outside_book", f"{day} is not a session")
            if at == 0 or loading[at - 1] * loading[at] >= 0:
                raise DiagnosticsRefused(
                    "onset_not_a_reversal", f"the planted signal does not change sign on {day}"
                )
        if any(a >= b for a, b in itertools.pairwise(onsets)):
            raise _invalid("onsets must be strictly increasing")
        for name in ("book", "floor"):
            path = getattr(self, name)
            if not isinstance(path, BookPath):
                raise _invalid(f"{name} must be a BookPath")
            weights = _checked(path.weights, f"{name} weights", position)
            if set(weights) != set(sessions):
                raise _invalid(f"{name} needs weights for every session, even if empty")
            if any(
                min(row.values(), default=0.0) < 0 or math.fsum(row.values()) > 1 + 1e-9
                for row in weights.values()
            ):
                raise _invalid(f"{name} must be long-only and at most fully invested")
            net = _numbers(path.net_returns, f"{name} net returns", count)
            optional = {
                part: None if given is None else _numbers(given, f"{name} {part}", count)
                for part, given in (
                    ("gross_returns", path.gross_returns),
                    ("turnover", path.turnover),
                )
            }
            object.__setattr__(
                self, name, BookPath(weights, net, **optional, convention=path.convention)
            )
        returns = _numbers(self.universe_returns, "universe_returns", count)
        for name, value in (
            ("sessions", sessions),
            ("universe", universe),
            ("planted", planted),
            ("universe_returns", returns),
            ("loading", loading),
            ("onsets", onsets),
        ):
            object.__setattr__(self, name, value)


# -- metrics --------------------------------------------------------------------------------


@dataclass(frozen=True)
class MetricScope:
    """What a metric's number may be used for. ``proxy`` is the pre-declared one, or None."""

    evidence: str
    scope: str
    proxy: Proxy | None


@dataclass(frozen=True)
class CaptureRatio:
    """Alphas are sums over the book's life. ``value`` is None when no alpha was planted."""

    value: float | None
    net_alpha: float
    held_alpha: float
    planted_alpha: float


@dataclass(frozen=True)
class CaptureMetric:
    """The excess fields are the book's net returns against the floor's, compounded in
    ``cumulative_excess``."""

    scope: MetricScope
    result: CaptureRatio
    floor: CaptureRatio
    mean_excess: float
    cumulative_excess: float


@dataclass(frozen=True)
class OnsetResponse:
    """``latency`` is None without a response (``censored``) or without a baseline to regain
    (``undefined``). ``window`` is the number of sessions that were searched."""

    onset: str
    status: str  # responded, censored or undefined
    latency: int | None
    window: int
    level: float | None


@dataclass(frozen=True)
class ResponseLatency:
    """``value`` is None when no onset is defined, which includes a panel that plants none."""

    value: float | None
    responded: int
    censored: int
    undefined: int
    by_onset: tuple[OnsetResponse, ...]


@dataclass(frozen=True)
class LatencyMetric:
    scope: MetricScope
    result: ResponseLatency
    floor: ResponseLatency


@dataclass(frozen=True)
class TimingBookReport:
    """The book rows of the scorecard. It carries no verdict and picks nothing."""

    prereg_digest: str
    capture_ratio: CaptureMetric
    response_latency: LatencyMetric

    def to_mapping(self) -> dict[str, Any]:
        """Plain JSON types."""
        return {
            "format": TIMING_BOOK_FORMAT,
            "evidence": EVIDENCE,
            "diagnostic_only": True,
            **asdict(self),
        }


def _alphas(inputs: BookTimingInputs, path: BookPath) -> tuple[list[float], list[float]]:
    """By session: the centred planted alpha the path holds, and that of the best names."""
    held, best = [], []
    for day in inputs.sessions:
        planted, names = inputs.planted[day], inputs.universe[day]
        ranked = sorted((planted[name] for name in names), reverse=True)
        centre = math.fsum(ranked) / len(ranked)
        # A held name that does not trade has no planted alpha to act on.
        held.append(
            math.fsum(
                weight * (planted[name] - centre)
                for name, weight in path.weights[day].items()
                if name in planted
            )
        )
        top = ranked[: max(1, names_in_top(len(ranked), inputs.top_fraction))]
        best.append(math.fsum(top) / len(top) - centre)
    return held, best


def capture_ratio(inputs: BookTimingInputs, path: BookPath) -> CaptureRatio:
    """The capture ratio of the module docstring for ``inputs.book`` or ``inputs.floor``."""
    held, best = _alphas(inputs, path)
    invested = [math.fsum(path.weights[day].values()) for day in inputs.sessions]
    net = math.fsum(path.net_returns) - math.fsum(
        share * gained
        for share, gained in zip(invested[:-1], inputs.universe_returns[1:], strict=True)
    )
    planted = math.fsum(best[:-1])
    return CaptureRatio(net / planted if planted > 0 else None, net, math.fsum(held[:-1]), planted)


def _window(loading: Sequence[float], at: int) -> tuple[int, int]:
    """The baseline's first session and the end of the search, for the onset at ``at``."""
    start = at
    while start > max(0, at - BASELINE_SESSIONS) and loading[start - 1] * loading[at - 1] > 0:
        start -= 1
    end = at
    while end < len(loading) and loading[end] * loading[at] > 0:
        end += 1
    return start, end


def response_latency(inputs: BookTimingInputs, path: BookPath) -> ResponseLatency:
    """The response latency of the module docstring for ``inputs.book`` or ``inputs.floor``. The
    level to reach is always the one of ``inputs.book``."""
    own, best = _alphas(inputs, inputs.book)
    held, _ = _alphas(inputs, path)
    rows = []
    for day in inputs.onsets:
        at = inputs.sessions.index(day)
        start, end = _window(inputs.loading, at)
        available = math.fsum(best[start:at])
        baseline = math.fsum(own[start:at]) / available if available > 0 else 0.0
        if baseline <= 0:
            rows.append(OnsetResponse(day, "undefined", None, end - at, None))
            continue
        level = RESPONSE_SHARE * baseline
        found = next(
            (i - at for i in range(at, end) if best[i] > 0 and held[i] / best[i] >= level), None
        )
        status = "censored" if found is None else "responded"
        rows.append(OnsetResponse(day, status, found, end - at, level))
    counted = [
        row.window if row.latency is None else row.latency
        for row in rows
        if row.status != "undefined"
    ]
    statuses = [row.status for row in rows]
    return ResponseLatency(
        sum(counted) / len(counted) if counted else None,
        statuses.count("responded"),
        statuses.count("censored"),
        statuses.count("undefined"),
        tuple(rows),
    )


def _scope(proxy: Proxy | None) -> MetricScope:
    return MetricScope(EVIDENCE, SYNTHETIC_ONLY if proxy is None else PROXY_DECLARED, proxy)


def timing_book(prereg: Prereg, inputs: BookTimingInputs) -> TimingBookReport:
    """Both book metrics, each beside the do-nothing book's."""
    excess = compare_to_floor(inputs.book.net_returns, inputs.floor.net_returns)
    return TimingBookReport(
        prereg.digest,
        CaptureMetric(
            _scope(prereg.capture_ratio_proxy),
            capture_ratio(inputs, inputs.book),
            capture_ratio(inputs, inputs.floor),
            excess.mean_excess,
            excess.cumulative_excess,
        ),
        LatencyMetric(
            _scope(prereg.response_latency_proxy),
            response_latency(inputs, inputs.book),
            response_latency(inputs, inputs.floor),
        ),
    )


def book_cost_sensitivity(
    inputs: BookTimingInputs, bps_grid: Sequence[float] = DEFAULT_COST_GRID_BPS
) -> dict[str, Any]:
    """The book's net return above the do-nothing book at several costs, in bps per side, and the
    cost at which it is zero. Every ratio is per period, not annualized.

    The do-nothing book is the benchmark and pays nothing here, so the excess is understated by
    its one purchase. The trades are those made at the book's own cost: nothing is replanned."""
    book, floor = inputs.book, inputs.floor.gross_returns
    if book.gross_returns is None or book.turnover is None or floor is None:
        raise _invalid("cost sensitivity needs gross returns and turnover")
    grid = tuple(bps_grid)
    if (
        not grid
        or any(
            isinstance(x, bool) or not isinstance(x, int | float) or not 0 <= x <= 10_000
            for x in grid
        )
        or any(a >= b for a, b in itertools.pairwise(grid))
    ):
        raise DiagnosticsRefused("cost_invalid", "the costs must increase, from 0 to 10000 bps")
    active = [a - b for a, b in zip(book.gross_returns, floor, strict=True)]
    points = []
    for bps in grid:
        costs = [flat_cost(turned, book.convention, bps) for turned in book.turnover]
        net = [gross - cost for gross, cost in zip(book.gross_returns, costs, strict=True)]
        excess = compare_to_floor(net, floor)
        points.append(
            {
                "bps_per_side": float(bps),
                "mean_excess": excess.mean_excess,
                "cumulative_excess": excess.cumulative_excess,
                "return_ratio": book_metrics(active, book.turnover, costs).return_ratio,
                "positive_edge": excess.mean_excess > 0,
            }
        )
    return {
        "evidence": EVIDENCE,
        "scope": SYNTHETIC_ONLY,
        "break_even": asdict(break_even_cost(active, book.turnover, book.convention)),
        "points": points,
    }


# -- synthetic inputs -----------------------------------------------------------------------


def _truth(panel: Panel) -> Mapping[str, Any]:
    if panel.label != EVIDENCE or panel.truth is None:
        raise DiagnosticsRefused("not_synthetic", "only a synthetic panel carries planted truth")
    return panel.truth


def planted_onsets(panel: Panel) -> tuple[str, ...]:
    """The onset sessions of the planted shifts that reverse the signal."""
    state = _truth(panel)["state"]
    loading = [item["loading_multiplier"] for item in state["schedule"]]
    found = {
        shift["onset_session"]
        for shift in state["shifts"]
        if shift["type"] == LOADING
        and (at := shift["onset_index"]) > 0
        and loading[at - 1] * loading[at] < 0
    }
    return tuple(sorted(found))


def planted_alpha(panel: Panel, sessions: Sequence[str]) -> dict[str, dict[str, float]]:
    """The uncentred planted alpha of every name that trades on each session."""
    truth = _truth(panel)
    schedule = {item["session"]: item for item in truth["state"]["schedule"]}
    names = sorted({row.entity for row in panel.rows if row.field == SIGNAL_FIELD})
    out = {}
    for view in panel.sweep(sessions):
        item = schedule[view.session]
        scale = PLANTED_NAME_VOL * truth["signal"]["ic"]
        scale *= item["volatility_multiplier"] * item["loading_multiplier"]
        found = {name: view.number(name, SIGNAL_FIELD, view.session) for name in names}
        out[view.session] = {n: scale * value for n, value in found.items() if value is not None}
    return out


def book_inputs_from_panel(
    panel: Panel, scores: DayValues, *, config: PlannerConfig, limits: BookLimits
) -> BookTimingInputs:
    """The inputs for any scores on a synthetic panel. Both books start on the first session that
    has a universe. A session without scores has no plan, and the book drifts through it."""
    truth = _truth(panel)
    sessions = panel.sessions[:-_TAIL_SESSIONS]
    checked = _checked(scores, "scores", {day: index for index, day in enumerate(sessions)})
    tape = _tape(panel, sessions, checked)
    start = next((i for i, step in enumerate(tape) if step.market.dollar_volume), None)
    if start is None:
        raise _invalid("the panel has no session with a universe")
    if early := [day for day in sessions[:start] if checked.get(day)]:
        raise _invalid(f"scores on {early[0]}, before the first universe")
    if not any(checked.values()):
        raise _invalid("scores must be non-empty")
    tape, sessions = tape[start:], sessions[start:]
    universe = {step.period: tuple(step.market.dollar_volume) for step in tape}
    market = market_periods(tape)
    universe_returns = [0.0]
    for before, step in itertools.pairwise(market):
        moves = [step.returns[n] for n in universe[before.period] if n in step.returns]
        universe_returns.append(math.fsum(moves) / len(moves) if moves else 0.0)

    book = replay_book(tape, config, limits)
    floor = run_do_nothing(
        benchmark_weights(tape[0].market.dollar_volume),
        market,
        cost_bps_per_side=config.cost_bps_per_side,
        convention=config.convention,
    )
    loading = {i["session"]: i["loading_multiplier"] for i in truth["state"]["schedule"]}
    return BookTimingInputs(
        evidence=EVIDENCE,
        sessions=sessions,
        universe=universe,
        planted=planted_alpha(panel, sessions),
        universe_returns=tuple(universe_returns),
        loading=tuple(loading[day] for day in sessions),
        onsets=planted_onsets(panel),
        top_fraction=config.rank_buffer.enter_top_fraction,
        book=_path(sessions, book, config),
        floor=_path(sessions, floor, config),
    )


def _path(sessions: Sequence[str], result: Any, config: PlannerConfig) -> BookPath:
    return BookPath(
        dict(zip(sessions, result.weights, strict=True)),
        result.net_returns,
        result.gross_returns,
        result.turnover,
        str(config.convention),
    )


def synthetic_book_inputs(
    prereg: Prereg,
    cell: Cell,
    arm: str,
    shifts: Iterable[Shift],
    *,
    config: PlannerConfig,
    limits: BookLimits,
) -> BookTimingInputs:
    """One pre-registered cell with the given shifts, scored by its planted signal. These scores
    never turn round at a reversal; use :func:`book_inputs_from_panel` for a model that does."""
    if cell not in prereg.cells:
        raise DiagnosticsRefused("cell_not_registered", f"{cell} is not in the pre-registration")
    panel = synthesize(prereg.synth_spec(cell, arm, shifts))
    return book_inputs_from_panel(panel, signal_scores(panel), config=config, limits=limits)
