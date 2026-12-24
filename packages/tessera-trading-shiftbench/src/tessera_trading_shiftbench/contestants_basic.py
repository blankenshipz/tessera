"""The day-by-day benchmark dataset, contestants A and B, and the long-window diagnostic.

Everything here is synthetic. :func:`build_shift_panel` turns one synthetic panel into decision
days. A contestant is a function of that dataset and the pre-registration and returns a
:class:`Track`: its score per name for every session from ``a_frozen_sessions`` on.

**Maturity.** The label of session *t* covers ``open(t+1) -> open(t+2)`` and is known at the close
of *t+2*, so a decision at *t* may learn from sessions up to *t-2*. :meth:`ShiftPanel.matured` is
the only way contestants read labels.

**Target.** The linear layer is fitted to each day's labels as ranks, centred and scaled to unit
variance. That is what rank IC scores, it leaves weights and the daily move cap in units close to
IC, and one planted delisting cannot dominate a fit. ``ShiftDay.labels`` keeps the raw labels.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import cached_property, lru_cache

from tessera_trading_panel import (
    BetaRule,
    Shift,
    SynthSpec,
    build_labels,
    planted_final_returns,
    synthesize,
)
from tessera_trading_panel.synth import ARMS, LOADING, MARKET, SYNTHETIC, VOLATILITY

from tessera_stats.rank_ic import DailyIcSeries, average_ranks, daily_ic_series

from .prereg import Prereg, ShiftBenchRefused

FAVOURABLE, UNINFORMATIVE = ARMS
MATURITY_LAG = 2  # sessions from a decision to the close at which its label is known
FEATURES = ("signal", "risk_cue")  # the frozen features under the last linear layer
STATE_FIELDS = (VOLATILITY, LOADING)  # the order of ShiftDay.state

# Fixed design choices, not pre-registered values. The beta rule restates the panel's default so
# that a changed default cannot move a pinned run.
BETA_RULE = BetaRule(window=60, min_observations=20, lookback=180)
FROZEN_RIDGE = 1.0  # in rows of unit-variance data: enough to make every fit solvable

Weights = tuple[float, ...]
Rows = Sequence[tuple[Weights, float]]


# -- dataset ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class ShiftDay:
    """One decision session. ``features`` and ``state`` are known at its close; ``labels`` and
    ``total_returns`` are outcomes and are known ``MATURITY_LAG`` sessions later."""

    index: int
    session: str
    features: Mapping[str, Weights]  # every universe member, in FEATURES order
    state: tuple[float, float]  # the observed market state, in STATE_FIELDS order
    labels: Mapping[str, float]  # beta-residual returns; a member without one is absent
    total_returns: Mapping[str, float]

    @cached_property
    def targets(self) -> dict[str, float]:
        """The labels as ranks with mean 0 and variance 1; empty when they do not vary."""
        names = sorted(self.labels)
        ranks = average_ranks([self.labels[name] for name in names]) if names else []
        centre = (len(ranks) + 1) / 2
        scale = math.sqrt(math.fsum((r - centre) ** 2 for r in ranks) / max(1, len(ranks)))
        if scale == 0:
            return {}
        return {name: (r - centre) / scale for name, r in zip(names, ranks, strict=True)}

    @property
    def rows(self) -> list[tuple[Weights, float]]:
        """``(features, target)`` of every labelled name."""
        return [(self.features[name], target) for name, target in self.targets.items()]


@dataclass(frozen=True)
class ShiftPanel:
    """``days[i].index == i``. The last ``MATURITY_LAG`` sessions of the synthetic panel have no
    label and are left out. ``shifts`` and ``schedule`` are planted truth: measures may read
    them, a contestant may not."""

    arm: str
    days: tuple[ShiftDay, ...]
    shifts: tuple[Shift, ...]
    schedule: tuple[tuple[float, float], ...]  # planted multipliers, in STATE_FIELDS order
    label: str = SYNTHETIC

    def matured(self, index: int) -> tuple[ShiftDay, ...]:
        """The days whose labels are known at the close of session ``index``."""
        return self.days[: max(0, index - MATURITY_LAG + 1)]


@lru_cache(maxsize=4)
def _outcomes(spec: SynthSpec) -> tuple[tuple[ShiftDay, ...], tuple[tuple[float, float], ...]]:
    """Features and labels. They do not depend on the arm, so both arms share one build; ``state``
    is filled in later."""
    panel = synthesize(spec)
    finals = planted_final_returns(panel)
    stamps = panel.stamps[: len(panel.stamps) - MATURITY_LAG]
    days = []
    for index, view in enumerate(panel.sweep(stamp.session for stamp in stamps)):
        found = build_labels(panel, view.session, beta_rule=BETA_RULE, final_returns=finals)
        known = panel.stamps[index + MATURITY_LAG].decision_time
        if any(label.available_at > known for label in found.labels):
            raise ShiftBenchRefused("label_matures_late", f"a label of {view.session}")
        members = sorted(item.entity for item in (*found.labels, *found.exclusions))
        features = {}
        for name in members:
            values = [view.number(name, field, view.session) for field in FEATURES]
            if None in values:
                raise ShiftBenchRefused("feature_missing", f"{name} on {view.session}")
            features[name] = tuple(values)
        days.append(
            ShiftDay(
                index=index,
                session=view.session,
                features=features,
                state=(0.0, 0.0),
                labels={label.entity: label.value for label in found.labels},
                total_returns={label.entity: label.total_return for label in found.labels},
            )
        )
    schedule = tuple(
        (item["volatility_multiplier"], item["loading_multiplier"])
        for item in panel.truth["state"]["schedule"][: len(days)]
    )
    return tuple(days), schedule


@lru_cache(maxsize=8)
def _observed_state(spec: SynthSpec) -> tuple[tuple[float, float], ...]:
    """The market-state rows per session. Each is known at its own session's close."""
    panel = synthesize(spec)
    found = {
        (row.field, row.event_time[:10]): row.value for row in panel.rows if row.entity == MARKET
    }
    return tuple(
        tuple(found[f"market_state.{kind}", session] for kind in STATE_FIELDS)
        for session in panel.sessions
    )


def build_shift_panel(
    prereg: Prereg,
    arm: str,
    shifts: tuple[Shift, ...],
    *,
    state_shifts: tuple[Shift, ...] | None = None,
) -> ShiftPanel:
    """The dataset for one arm and one set of planted shifts; ``()`` is the no-shift case.

    ``d_state_shift_tie_strength`` sets the favourable arm's observed state, per session::

        state = tie * favourable + (1 - tie) * uninformative

    so 1 is the panel generator's favourable arm and 0 its uninformative one. Both carry the same
    observation noise, so the mixture's noise does not change with the tie. The uninformative arm
    never uses the tie.

    ``state_shifts`` makes the observed state follow other shifts than the planted ones. With
    ``shifts=()`` it gives the design's "no shift, with the same state process": the state moves
    as in the shifted panel and returns do not."""
    if arm not in ARMS:
        raise ShiftBenchRefused("arm_unknown", f"arm is one of {', '.join(ARMS)}")
    days, schedule = _outcomes(prereg.synth_spec(FAVOURABLE, shifts))
    shown = shifts if state_shifts is None else state_shifts
    state = _observed_state(prereg.synth_spec(UNINFORMATIVE, shown))
    if arm == FAVOURABLE:
        tie = prereg.d_state_shift_tie_strength
        tied = _observed_state(prereg.synth_spec(FAVOURABLE, shown))
        state = tuple(
            tuple(tie * a + (1 - tie) * b for a, b in zip(ours, theirs, strict=True))
            for ours, theirs in zip(tied, state, strict=True)
        )
    return ShiftPanel(
        arm=arm,
        days=tuple(
            ShiftDay(d.index, d.session, d.features, seen, d.labels, d.total_returns)
            for d, seen in zip(days, state, strict=False)  # the state also covers the last two
        ),
        shifts=tuple(shifts),
        schedule=schedule,
    )


# -- linear layer ----------------------------------------------------------------------------


def dot(left: Weights, right: Weights) -> float:
    return math.fsum(a * b for a, b in zip(left, right, strict=True))


def ridge_fit(
    rows: Rows,
    ridge: float,
    *,
    centre: Weights | None = None,
    row_weights: Sequence[float] | None = None,
    size: int = len(FEATURES),
) -> Weights:
    """The ``w`` that minimises ``sum(c * (y - w.x)**2) + ridge * |w - centre|**2``. There is no
    intercept: it would not change a day's ranking. ``centre`` defaults to zero and the row
    weights ``c`` to one."""
    centre = centre or (0.0,) * size
    scale = [1.0] * len(rows) if row_weights is None else list(row_weights)
    if ridge <= 0 or len(scale) != len(rows):
        raise ShiftBenchRefused("fit_invalid", "needs a positive ridge and one weight per row")
    residual = [y - dot(centre, x) for x, y in rows]
    system = [
        [
            math.fsum(c * x[i] * x[j] for c, (x, _) in zip(scale, rows, strict=True))
            + (ridge if i == j else 0.0)
            for j in range(size)
        ]
        + [math.fsum(c * x[i] * r for c, (x, _), r in zip(scale, rows, residual, strict=True))]
        for i in range(size)
    ]
    # Gauss-Jordan. The ridge makes the matrix positive definite, so no pivoting is needed.
    for i in range(size):
        pivot = system[i][i]
        system[i] = [value / pivot for value in system[i]]
        for j in range(size):
            if j != i:
                factor = system[j][i]
                system[j] = [a - factor * b for a, b in zip(system[j], system[i], strict=True)]
    return tuple(c + row[size] for c, row in zip(centre, system, strict=True))


def capped_step(old: Weights, target: Weights, cap: float) -> Weights:
    """From ``old`` towards ``target``, moving at most ``cap`` in Euclidean length."""
    length = math.dist(old, target)
    if length <= cap:
        return target
    return tuple(a + (b - a) * cap / length for a, b in zip(old, target, strict=True))


class RecursiveLeastSquares:
    """Least squares with exponential forgetting per day, without any cap.

    It starts at ``start`` with covariance ``I / ridge``. After absorbing days ``1..n`` it equals
    :func:`ridge_fit` centred on ``start`` with row weights ``forgetting ** (n - day)`` and ridge
    ``ridge * forgetting ** n``."""

    def __init__(self, start: Weights, forgetting: float, ridge: float) -> None:
        self.weights = start
        self.forgetting = forgetting
        size = len(start)
        self._covariance = [
            [1.0 / ridge if i == j else 0.0 for j in range(size)] for i in range(size)
        ]

    def absorb(self, rows: Rows) -> Weights:
        """One day's rows. A day without any changes nothing, so nothing is forgotten either."""
        if rows:
            self._covariance = [
                [value / self.forgetting for value in line] for line in self._covariance
            ]
        for x, y in rows:
            spread = [dot(tuple(line), x) for line in self._covariance]
            gain = [value / (1.0 + dot(tuple(spread), x)) for value in spread]
            error = y - dot(self.weights, x)
            self.weights = tuple(w + g * error for w, g in zip(self.weights, gain, strict=True))
            self._covariance = [
                [value - g * s for value, s in zip(line, spread, strict=True)]
                for line, g in zip(self._covariance, gain, strict=True)
            ]
        return self.weights


# -- contestants -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Track:
    """What one contestant did. Every mapping is keyed by session index and starts at
    ``a_frozen_sessions``; ``weights[t]`` are the ones that scored session *t*."""

    contestant: str
    predictions: Mapping[int, Mapping[str, float]]
    weights: Mapping[int, Weights]
    moves: Mapping[int, float]  # the length of the weight change made at that session
    diagnostic: bool = False  # True: reported only, and never given a verdict


def session_ics(panel: ShiftPanel, track: Track) -> DailyIcSeries:
    """The rank IC of each predicted session against its labels, keyed by session date. Sessions
    without one are listed in ``skipped``."""
    days = [panel.days[index] for index in track.predictions]
    return daily_ic_series(
        {day.session: track.predictions[day.index] for day in days},
        {day.session: day.labels for day in days},
    )


def scored_days(panel: ShiftPanel, prereg: Prereg) -> tuple[ShiftDay, ...]:
    return panel.days[prereg.a_frozen_sessions :]


def _frozen_fit(rows: Rows, size: int) -> Weights:
    if not rows:
        raise ShiftBenchRefused("frozen_fit_empty", "no label matured in a_frozen_sessions")
    return ridge_fit(rows, FROZEN_RIDGE, size=size)


def frozen_weights(panel: ShiftPanel, prereg: Prereg) -> Weights:
    """A's only fit: the labels that matured by the first scored session, all of which lie in the
    first ``a_frozen_sessions`` sessions."""
    days = panel.matured(prereg.a_frozen_sessions)
    return _frozen_fit([row for day in days for row in day.rows], len(FEATURES))


def run_frozen(panel: ShiftPanel, prereg: Prereg) -> Track:
    """Contestant A."""
    fixed = frozen_weights(panel, prereg)
    return run_updater("A", panel, prereg, lambda index: fixed)


def run_updater(
    contestant: str, panel: ShiftPanel, prereg: Prereg, target: Callable[[int], Weights]
) -> Track:
    """Start from A's weights and move them each session towards ``target(index)``, by at most
    ``b_daily_move_cap``. ``target`` is called once per session after the first, in order, and
    may read labels only through ``panel.matured(index)``."""
    weights = frozen_weights(panel, prereg)
    predictions, used, moves = {}, {}, {}
    for day in scored_days(panel, prereg):
        before = weights
        if day.index > prereg.a_frozen_sessions:
            weights = capped_step(before, target(day.index), prereg.b_daily_move_cap)
        used[day.index] = weights
        moves[day.index] = math.dist(before, weights)
        predictions[day.index] = {name: dot(weights, x) for name, x in day.features.items()}
    return Track(contestant, predictions, used, moves)


def run_rls(panel: ShiftPanel, prereg: Prereg) -> Track:
    """Contestant B: each session absorbs the one day that just matured.

    The recursion itself is not capped; the weights in use follow it under the cap. A capped day
    is therefore caught up later rather than lost."""
    solver = RecursiveLeastSquares(
        frozen_weights(panel, prereg), prereg.b_rls_forgetting, prereg.b_rls_ridge
    )
    return run_updater(
        "B", panel, prereg, lambda index: solver.absorb(panel.matured(index)[-1].rows)
    )


def run_long_window_frozen(panel: ShiftPanel, prereg: Prereg) -> Track:
    """Frozen A with a long input window: a diagnostic, never a contestant.

    It has one more feature: the signal times the slope of matured targets on the signal over the
    last ``long_window_sessions`` sessions (over what exists, until there are that many). The
    weights are fitted once, on A's own sessions; only the input can react to a shift."""

    def features(day: ShiftDay) -> dict[str, Weights]:
        first = day.index - prereg.long_window_sessions
        rows = [r for past in panel.matured(day.index) if past.index >= first for r in past.rows]
        slope = ridge_fit([((x[0],), y) for x, y in rows], FROZEN_RIDGE, size=1)[0]
        return {name: (*x, slope * x[0]) for name, x in day.features.items()}

    rows = []
    for day in panel.matured(prereg.a_frozen_sessions):
        seen = features(day)
        rows += [(seen[name], target) for name, target in day.targets.items()]
    fixed = _frozen_fit(rows, len(FEATURES) + 1)
    days = scored_days(panel, prereg)
    return Track(
        contestant="A-long-window",
        predictions={
            day.index: {name: dot(fixed, x) for name, x in features(day).items()} for day in days
        },
        weights={day.index: fixed for day in days},
        moves={day.index: 0.0 for day in days},
        diagnostic=True,
    )
