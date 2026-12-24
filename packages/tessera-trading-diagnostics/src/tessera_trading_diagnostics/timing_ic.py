"""The IC timing metrics and their random-ranking floor. Synthetic only, never a gate number.

**Calendar.** Scores and outcomes are filed under the decision session *t*. In
:func:`synthetic_inputs` the outcome of *t* is the panel's label, the beta-residual return of
``open(t+1) -> open(t+2)``. Lead 0 (the "same day" of ``ic_by_lead``) is therefore already a
forecast of the next window, and lead *k* is what the panel's planted truth calls lead *k + 1*.

**IC by lead** is ``tessera_stats.rank_ic.ic_by_lead`` at ``prereg.ic_leads``: the mean over days
of the rank IC of *t*'s scores with the outcomes of *t + k*, over every scored name.

**Stale-score IC** is about held names only. For each *k*:

* a pair is one name on one book session *t* at which it has been held *k* sessions, so it
  entered at ``e = t - k``;
* its score is its rank at *e* among all names scored at *e*, scaled to [0, 1];
* its return is the sum of its outcomes over the holding, ``e .. t`` (*k + 1* windows), after
  each session's outcomes are centred on their mean over all names;
* ``ic[k]`` is the rank IC over all pairs with that *k*, from every book session.

Pairs are pooled over sessions because one session often has a single name of a given age.
The ranks and the centring are what make different sessions comparable. The metric is::

    sum(share[k] * ic[k]) / sum(share[k])        over the k that have an IC

where ``share[k]`` is ``BookState.share_by_holding_sessions()`` averaged over the sessions on
which the book holds anything. ``share_covered`` is that denominator. A pair with an outcome
missing inside its holding is left out and counted in ``unmatched``.

Limits. A name held for *k* sessions also gives a pair at every smaller age, so pairs overlap
and the number of pairs is not a sample size. And only names that entered are scored, so the
range of scores is narrow: compare the value with its own floor, not with the IC by lead. The
value is noisy: on a panel of 24 names and 120 sessions even a strong planted signal can leave it
inside the floor's 5% to 95% range, so read it over many cells and not from one.

**Floor.** The same metric with every session's scores replaced by a seeded random ranking of the
same names. For the stale-score IC the book, its ages and its shares stay as they were.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from tessera_trading_book import (
    BookLimits,
    BookState,
    MarketInputs,
    PlannerConfig,
    ReplayPeriod,
    ReplayResult,
    replay_book,
)
from tessera_trading_forecast.baselines import FeatureRow, random_ranking
from tessera_trading_panel import (
    Panel,
    build_labels,
    build_universes,
    planted_final_returns,
    synthesize,
    total_return,
)
from tessera_trading_panel.returns_view import events_on

from tessera_stats.rank_ic import average_ranks, ic_by_lead, rank_ic

from .prereg import EVIDENCE, Cell, DiagnosticsRefused, Prereg

TIMING_IC_FORMAT = "tessera-trading-diagnostics-timing-ic-v1"
SIGNAL_FIELD = "signal"
MIN_FLOOR_SEEDS = 20  # fewer cannot place a 5% or 95% quantile inside the sample
_TAIL_SESSIONS = 2  # the last sessions of a panel have no complete label window

DayValues = Mapping[str, Mapping[str, float]]


def _invalid(detail: str) -> DiagnosticsRefused:
    return DiagnosticsRefused("timing_input_invalid", detail)


def _checked(values: Any, name: str, known: Mapping[str, int]) -> dict[str, dict[str, float]]:
    if not isinstance(values, Mapping):
        raise _invalid(f"{name} must map a session to its names")
    out: dict[str, dict[str, float]] = {}
    for day, row in values.items():
        if day not in known:
            raise _invalid(f"{name} has {day!r}, which is not a session of the calendar")
        if not isinstance(row, Mapping):
            raise _invalid(f"{name}[{day}] must map a name to a number")
        for entity, value in row.items():
            if not isinstance(entity, str) or not entity:
                raise _invalid(f"{name}[{day}] has a name that is not non-empty text")
            if (
                isinstance(value, bool)
                or not isinstance(value, int | float)
                or not math.isfinite(value)
            ):
                raise _invalid(f"{name}[{day}][{entity}] must be a finite number")
        out[day] = {entity: float(row[entity]) for entity in sorted(row)}
    return {day: out[day] for day in sorted(out)}


@dataclass(frozen=True)
class TimingInputs:
    """What the IC metrics read. ``sessions`` is the whole calendar in order. ``states`` is one
    continuous book after each session's trades, and may start late or be empty."""

    evidence: str
    sessions: tuple[str, ...]
    scores: DayValues
    outcomes: DayValues
    states: tuple[BookState, ...]

    def __post_init__(self) -> None:
        if self.evidence != EVIDENCE:
            raise DiagnosticsRefused("not_synthetic", f"evidence must be {EVIDENCE}")
        sessions, states = tuple(self.sessions), tuple(self.states)
        if not sessions or any(not isinstance(day, str) for day in sessions):
            raise _invalid("sessions must be a non-empty list of dates")
        if any(a >= b for a, b in itertools.pairwise(sessions)):
            raise _invalid("sessions must be strictly increasing")
        position = {day: index for index, day in enumerate(sessions)}
        scores = _checked(self.scores, "scores", position)
        if not scores:
            raise _invalid("scores must be non-empty")
        found = _checked(self.outcomes, "outcomes", position)
        # Every session is present, even an empty one, so that each counts as a step of a lead.
        outcomes = {day: found.get(day, {}) for day in sessions}
        last = -1
        for state in states:
            if not isinstance(state, BookState) or state.period not in position:
                raise _invalid("every book state needs a period in the calendar")
            now = position[state.period]
            if now <= last:
                raise _invalid("book states must be in increasing period order")
            last = now
            for held in state.holdings:
                entry = now - held.holding_sessions
                if entry < 0 or sessions[entry] != held.entry_period:
                    raise DiagnosticsRefused(
                        "holding_age_inconsistent",
                        f"{held.symbol} on {state.period}: entered {held.entry_period}, "
                        f"held {held.holding_sessions} sessions",
                    )
                if held.symbol not in scores.get(held.entry_period, {}):
                    raise DiagnosticsRefused(
                        "entry_score_missing", f"{held.symbol} on {held.entry_period}"
                    )
        for name, value in (
            ("sessions", sessions),
            ("scores", scores),
            ("outcomes", outcomes),
            ("states", states),
        ):
            object.__setattr__(self, name, value)


# -- metrics --------------------------------------------------------------------------------


@dataclass(frozen=True)
class RandomFloor:
    """The metric's value for each random ranking, in seed order, and its spread. Seeds for which
    the metric is undefined are in ``undefined``."""

    seeds: tuple[int, ...]
    values: tuple[float, ...]
    undefined: int
    mean: float | None
    q05: float | None
    q95: float | None


@dataclass(frozen=True)
class LeadMetric:
    """``mean`` is None when no day has an IC; ``skipped`` counts the scored days without one."""

    lead: int
    mean: float | None
    days: int
    skipped: int
    floor: RandomFloor


@dataclass(frozen=True)
class HoldingIc:
    """One holding age. ``share`` is its mean share of the invested book."""

    holding_sessions: int
    share: float
    pairs: int
    unmatched: int
    ic: float | None


@dataclass(frozen=True)
class StaleScoreIc:
    """``value`` is None when no age has an IC."""

    value: float | None
    share_covered: float
    by_holding: tuple[HoldingIc, ...]


@dataclass(frozen=True)
class StaleMetric:
    result: StaleScoreIc
    floor: RandomFloor


@dataclass(frozen=True)
class TimingIcReport:
    """The IC rows of the scorecard. It carries no verdict and picks no lead."""

    prereg_digest: str
    by_lead: tuple[LeadMetric, ...]
    stale_score: StaleMetric

    def to_mapping(self) -> dict[str, Any]:
        """Plain JSON types."""
        return {
            "format": TIMING_IC_FORMAT,
            "evidence": EVIDENCE,
            "diagnostic_only": True,
            **asdict(self),
        }


def _lead_mean(scores: DayValues, outcomes: DayValues, lead: int) -> tuple[float | None, int, int]:
    series = ic_by_lead(scores, outcomes, lead).series
    return (series.mean if series.days else None), len(series.days), len(series.skipped)


@dataclass(frozen=True)
class _Pool:
    """The pairs of one holding age, without their scores."""

    age: int
    share: float
    entries: tuple[tuple[str, str], ...]  # (entry session, name)
    returns: tuple[float, ...]
    unmatched: int


def _pools(inputs: TimingInputs) -> tuple[_Pool, ...]:
    position = {day: index for index, day in enumerate(inputs.sessions)}
    centred = []
    for day in inputs.sessions:
        row = inputs.outcomes[day]
        centre = math.fsum(row.values()) / len(row) if row else 0.0
        centred.append({name: value - centre for name, value in row.items()})
    invested = [state for state in inputs.states if state.holdings]
    shares: dict[int, list[float]] = {}
    pairs: dict[int, list[tuple[tuple[str, str], float]]] = {}
    unmatched: dict[int, int] = {}
    for state in invested:
        for age, share in state.share_by_holding_sessions().items():
            shares.setdefault(age, []).append(share)
        end = position[state.period] + 1
        for held in state.holdings:
            age = held.holding_sessions
            window = centred[end - age - 1 : end]
            if all(held.symbol in row for row in window):
                gained = math.fsum(row[held.symbol] for row in window)
                pairs.setdefault(age, []).append(((held.entry_period, held.symbol), gained))
            else:
                unmatched[age] = unmatched.get(age, 0) + 1
    return tuple(
        _Pool(
            age,
            math.fsum(shares[age]) / len(invested),
            tuple(entry for entry, _ in pairs.get(age, ())),
            tuple(gained for _, gained in pairs.get(age, ())),
            unmatched.get(age, 0),
        )
        for age in sorted(shares)
    )


def _day_ranks(scores: DayValues) -> dict[str, dict[str, float]]:
    """Each session's scores as ranks in [0, 1]; a single name is in the middle."""
    out = {}
    for day, row in scores.items():
        if not row:
            continue  # nothing scored, so nothing entered
        ranks = average_ranks(list(row.values()))
        span = len(ranks) - 1
        out[day] = {
            name: (rank - 1.0) / span if span else 0.5
            for name, rank in zip(row, ranks, strict=True)
        }
    return out


def _stale(pools: Sequence[_Pool], scores: DayValues) -> StaleScoreIc:
    ranks = _day_ranks(scores)
    rows = []
    for pool in pools:
        entry_scores = [ranks[day][name] for day, name in pool.entries]
        defined = len(set(entry_scores)) > 1 and len(set(pool.returns)) > 1
        ic = rank_ic(entry_scores, pool.returns) if defined else None
        rows.append(HoldingIc(pool.age, pool.share, len(pool.entries), pool.unmatched, ic))
    measured = [(row.share, row.ic) for row in rows if row.ic is not None]
    covered = math.fsum(share for share, _ in measured)
    value = math.fsum(share * ic for share, ic in measured) / covered if measured else None
    return StaleScoreIc(value, covered, tuple(rows))


def stale_score_ic(inputs: TimingInputs) -> StaleScoreIc:
    """The stale-score IC of the module docstring, with its row per holding age."""
    return _stale(_pools(inputs), inputs.scores)


# -- floor ----------------------------------------------------------------------------------


def random_scores(scores: DayValues, seed: int) -> dict[str, dict[str, float]]:
    """A random ranking of the same names on the same sessions."""
    return {
        day: random_ranking([FeatureRow(f"{day}T00:00:00Z", name, {}) for name in row], seed)
        if row
        else {}
        for day, row in scores.items()
    }


def _quantile(ordered: Sequence[float], level: float) -> float:
    place = level * (len(ordered) - 1)
    below = int(place)
    above = min(below + 1, len(ordered) - 1)
    return ordered[below] + (place - below) * (ordered[above] - ordered[below])


def _floor(
    rankings: Mapping[int, DayValues], metric: Callable[[DayValues], float | None]
) -> RandomFloor:
    found = [metric(scores) for scores in rankings.values()]
    values = tuple(value for value in found if value is not None)
    ordered = sorted(values)
    return RandomFloor(
        seeds=tuple(rankings),
        values=values,
        undefined=len(found) - len(values),
        mean=math.fsum(values) / len(values) if values else None,
        q05=_quantile(ordered, 0.05) if values else None,
        q95=_quantile(ordered, 0.95) if values else None,
    )


def timing_ic(
    prereg: Prereg, inputs: TimingInputs, *, floor_seeds: Sequence[int]
) -> TimingIcReport:
    """Both IC metrics, each beside its floor. ``floor_seeds`` has no default: state the random
    rankings before the run. At least :data:`MIN_FLOOR_SEEDS`, all different."""
    seeds = tuple(floor_seeds)
    if any(isinstance(seed, bool) or not isinstance(seed, int) for seed in seeds):
        raise DiagnosticsRefused("floor_seeds_invalid", "every seed must be a whole number")
    if len(seeds) < MIN_FLOOR_SEEDS or len(set(seeds)) != len(seeds):
        raise DiagnosticsRefused(
            "floor_seeds_invalid", f"needs at least {MIN_FLOOR_SEEDS} different seeds"
        )
    if prereg.ic_leads[-1] >= len(inputs.sessions):
        raise _invalid("the calendar is shorter than the longest pre-registered lead")
    rankings = {seed: random_scores(inputs.scores, seed) for seed in seeds}
    by_lead = []
    for lead in prereg.ic_leads:
        mean, days, skipped = _lead_mean(inputs.scores, inputs.outcomes, lead)
        floor = _floor(rankings, lambda s, k=lead: _lead_mean(s, inputs.outcomes, k)[0])
        by_lead.append(LeadMetric(lead, mean, days, skipped, floor))
    pools = _pools(inputs)
    stale = StaleMetric(
        _stale(pools, inputs.scores), _floor(rankings, lambda s: _stale(pools, s).value)
    )
    return TimingIcReport(prereg.digest, tuple(by_lead), stale)


# -- synthetic inputs -----------------------------------------------------------------------


def book_states(result: ReplayResult) -> tuple[BookState, ...]:
    """The book after every period of a replay. A ``ReplayResult`` keeps only the last state, so
    the others are rebuilt with ``BookState.advance`` and the last one is checked against it."""
    states = []
    state = BookState()
    for record, weights in zip(result.records, result.weights, strict=True):
        state = state.advance(record.period, weights)
        states.append(state)
    if not states or states[-1].holdings != result.book.holdings:
        raise DiagnosticsRefused("replay_inconsistent", "the weights do not give the final book")
    return tuple(states)


def _tape(panel: Panel, sessions: Sequence[str], scores: DayValues) -> list[ReplayPeriod]:
    """The panel as a replay tape. A decision at *t* trades at ``open(t+1)``, so that is the
    price of period *t*, as a total-return index. A name with no next open is halted, or paid
    out at its planted final return if it was delisted."""
    view = panel.view(panel.sessions[-1])
    finals = {item.entity: item for item in planted_final_returns(panel)}
    prices: list[dict[str, float]] = [{} for _ in sessions]
    delisted: list[dict[str, float]] = [{} for _ in sessions]
    for name in sorted({row.entity for row in panel.rows if row.field == "open"}):
        level, before = 1.0, None
        for index, day in enumerate(panel.sessions[: len(sessions) + 1]):
            opened = view.number(name, "open", day)
            if opened is None:
                continue
            if before is not None:
                level *= 1.0 + total_return(before, opened, events_on(view, name, day))
            before = opened
            if index:
                prices[index - 1][name] = level
            if name in finals and day == finals[name].last_session and index < len(sessions):
                closed = view.number(name, "close", day)
                paid = (1.0 + total_return(opened, closed)) * (1.0 + finals[name].value)
                delisted[index][name] = level * paid
    universes = build_universes(panel, sessions)
    return [
        ReplayPeriod(
            day,
            prices[index],
            MarketInputs(dollar_volume={m.entity: m.dollar_volume for m in universes[day].members}),
            scores.get(day) or None,  # no scores: no plan, and the book drifts
            delisted[index],
        )
        for index, day in enumerate(sessions)
    ]


def panel_outcomes(panel: Panel) -> dict[str, dict[str, float]]:
    """The panel's labels by decision session, for every session with a complete window."""
    finals = planted_final_returns(panel)
    return {
        day: {
            label.entity: label.value
            for label in build_labels(panel, day, final_returns=finals).labels
        }
        for day in panel.sessions[:-_TAIL_SESSIONS]
    }


def signal_scores(panel: Panel) -> dict[str, dict[str, float]]:
    """The planted signal of each session's universe, as known at its decision time."""
    if panel.label != EVIDENCE:
        raise DiagnosticsRefused("not_synthetic", "only a synthetic panel has a planted signal")
    sessions = panel.sessions[:-_TAIL_SESSIONS]
    universes = build_universes(panel, sessions)
    out = {}
    for view in panel.sweep(sessions):
        found = {
            name: view.number(name, SIGNAL_FIELD, view.session)
            for name in universes[view.session].names
        }
        out[view.session] = {name: value for name, value in found.items() if value is not None}
    return out


def inputs_from_panel(
    panel: Panel,
    scores: DayValues,
    outcomes: DayValues,
    *,
    config: PlannerConfig,
    limits: BookLimits,
) -> TimingInputs:
    """The inputs for any scores on a synthetic panel, with the book ``tessera_trading_book``
    makes of them. Several score sets can share one ``panel_outcomes``."""
    if panel.label != EVIDENCE:
        raise DiagnosticsRefused("not_synthetic", "the timing metrics take a synthetic panel")
    sessions = panel.sessions[:-_TAIL_SESSIONS]
    known = {day: index for index, day in enumerate(sessions)}
    checked = _checked(scores, "scores", known)
    result = replay_book(_tape(panel, sessions, checked), config, limits)
    return TimingInputs(EVIDENCE, sessions, checked, outcomes, book_states(result))


def synthetic_inputs(
    prereg: Prereg, cell: Cell, arm: str, *, config: PlannerConfig, limits: BookLimits
) -> TimingInputs:
    """One pre-registered cell with no planted shift, scored by its planted signal."""
    if cell not in prereg.cells:
        raise DiagnosticsRefused("cell_not_registered", f"{cell} is not in the pre-registration")
    panel = synthesize(prereg.synth_spec(cell, arm, ()))
    return inputs_from_panel(
        panel, signal_scores(panel), panel_outcomes(panel), config=config, limits=limits
    )
