"""The persistence-aware objective (R4) and its plain control. Synthetic only, never a gate number.

One ridge (``tessera_trading_forecast.baselines``) is fitted under up to three objectives. The rows,
features and penalty are the same for each, and each has **one direct output**: a single score per
name and session.

* ``plain``: the 1-session target. This is the control;
* ``blended``: ``weight_1 * (1-session) + weight_5 * (5-session)``, the default candidate;
* ``change_penalty``: the 1-session target, and a penalty on the day-to-day change of the score. It
  runs only if the pre-registration names it, and is refused otherwise.

**Targets.** The 1-session outcome of *t* is the panel's label, ``open(t+1) -> open(t+2)``. The
5-session outcome is the sum of the labels of ``t .. t+4``. A name whose final return falls inside
that window contributes nothing after it. A name with any other gap has no 5-session outcome, and is
left out of every objective. Each outcome is centred and scaled to unit variance over the session's
names before blending, so a weight is a share of the target and not of its volatility.

**No lookahead.** The model is fitted once, at the decision time of session ``train_sessions``
(counted from 0), on rows whose *5-session* outcome was known by then. The plain control uses those
same rows, so that only the objective differs. Every score is from that session or later.

**Change penalty.** The fit minimizes ``mean((y - s)²) + penalty |w|² + strength * mean(ds²)``,
where ``ds`` is the change of a name's score between consecutive training sessions.

**Measures**, all from the scored sessions:

* ``ic``: mean daily rank IC with the 1-session outcome;
* ``phi``: mean rank correlation of a session's scores with the next session's, over shared names;
* ``turnover`` and ``cost``: means per session of the ``tessera_trading_book`` book, in its own
  convention. The session that builds the book from cash is left out;
* ``break_even_ic``: the IC at which the book's gross alpha pays its cost. A name's alpha is
  taken as ``ic * sigma * z``, with ``sigma`` the session's measured dispersion of outcomes
  and ``z`` the standardized rank of its score, so::

      break_even_ic = mean(cost) / mean(sigma * sum(weight * z))

  It uses no realized book return, and is None when the book has no exposure to its own scores.

No return ratio is computed or reported. Nothing here is a verdict: the cut rules are elsewhere.

**Fitters.** ``fit_objective`` and ``run_persistence`` take an optional ``fitter``, defined in
``fitters``. Without one, the ridge above is fitted.

**Limit.** The panel's signal follows a single AR(1) driver, so the best forecast of 1 session and
of 5 rank the names the same way. A blend can differ from the plain target here only through
estimation noise, and says nothing about signals whose horizons truly differ.
"""

from __future__ import annotations

import hashlib
import itertools
import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from tessera_trading_book import BookLimits, PlannerConfig, replay_book
from tessera_trading_forecast.baselines import (
    FeatureRow,
    RidgeModel,
    by_as_of,
    design_matrix,
    fit_ridge,
    rank_normalize,
    training_rows,
)
from tessera_trading_panel import (
    Panel,
    SynthSpec,
    build_labels,
    build_universes,
    planted_final_returns,
    synthesize,
)
from tessera_trading_panel.synth import ARMS

from tessera_stats.rank_ic import average_ranks, daily_ic_series, ic_by_lead

from .prereg import (
    EVIDENCE,
    Cell,
    ChangePenalty,
    DiagnosticsRefused,
    Prereg,
    canonical_bytes,
    require_digest,
)
from .timing_ic import _TAIL_SESSIONS, SIGNAL_FIELD, DayValues, _checked, _tape

if TYPE_CHECKING:  # ``fitters`` imports this module
    from .fitters import FittedModel, Fitter

PERSISTENCE_FORMAT = "tessera-trading-diagnostics-persistence-v1"
PLAIN, BLENDED, CHANGE_PENALTY = "plain", "blended", "change_penalty"
OBJECTIVES = (PLAIN, BLENDED, CHANGE_PENALTY)
LONG_HORIZON = 5  # sessions; the pre-registration's weight_5

SIGNAL_LAGS = 5  # today's signal and the four before it
CUE_FIELD = "risk_cue"  # new every session and says nothing about direction
FEATURES = (*(f"signal_lag_{lag}" for lag in range(SIGNAL_LAGS)), CUE_FIELD)
ARM = ARMS[0]  # the arms differ only in the market-state rows, which no feature reads


def _refused(code: str, detail: str) -> DiagnosticsRefused:
    return DiagnosticsRefused(code, detail)


def _utc(moment: datetime) -> str:
    """The only time form ``FeatureRow`` takes."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class ModelSetup:
    """What the pre-registration does not pin. No defaults: state both before the run."""

    train_sessions: int
    ridge_penalty: float

    def __post_init__(self) -> None:
        count, penalty = self.train_sessions, self.ridge_penalty
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise _refused("setup_invalid", "train_sessions must be a whole number of at least 1")
        if (
            isinstance(penalty, bool)
            or not isinstance(penalty, int | float)
            or not math.isfinite(penalty)
            or penalty <= 0
        ):
            raise _refused("setup_invalid", "ridge_penalty must be a finite number above 0")
        object.__setattr__(self, "ridge_penalty", float(penalty))


# -- targets --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    """A 1-session outcome. ``final`` marks a name that was paid out inside the window."""

    value: float
    known_at: str
    final: bool = False


Outcomes = Mapping[str, Mapping[str, Outcome]]


def panel_label_outcomes(panel: Panel) -> dict[str, dict[str, Outcome]]:
    """The panel's labels by decision session, with the time each became known."""
    finals = planted_final_returns(panel)
    return {
        day: {
            label.entity: Outcome(
                label.value, _utc(label.available_at), label.final_return is not None
            )
            for label in build_labels(panel, day, final_returns=finals).labels
        }
        for day in panel.sessions[:-_TAIL_SESSIONS]
    }


def long_outcomes(outcomes: Outcomes, sessions: Sequence[str]) -> dict[str, dict[str, Outcome]]:
    """The 5-session outcomes, known when the last window they use is."""
    out: dict[str, dict[str, Outcome]] = {}
    for start, day in enumerate(sessions[: max(0, len(sessions) - LONG_HORIZON + 1)]):
        found = {}
        for name in outcomes.get(day, {}):
            parts: list[Outcome] = []
            for later in sessions[start : start + LONG_HORIZON]:
                part = outcomes.get(later, {}).get(name)
                if part is None:
                    break
                parts.append(part)
                if part.final:
                    break
            if len(parts) == LONG_HORIZON or (parts and parts[-1].final):
                found[name] = Outcome(
                    math.fsum(part.value for part in parts),
                    max(part.known_at for part in parts),
                    parts[-1].final,
                )
        out[day] = found
    return out


def _standardized(values: Mapping[str, float]) -> dict[str, float] | None:
    """Mean 0 and variance 1 over the names; None if they do not vary."""
    if len(values) < 2 or len(set(values.values())) < 2:
        return None
    centre = math.fsum(values.values()) / len(values)
    scale = math.sqrt(math.fsum((x - centre) ** 2 for x in values.values()) / len(values))
    return {name: (x - centre) / scale for name, x in values.items()} if scale > 0 else None


def blend(
    short: Mapping[str, float], long: Mapping[str, float], weight_1: float, weight_5: float
) -> dict[str, float]:
    """One session's target, over the names with both outcomes. Empty if either does not vary."""
    names = sorted(set(short) & set(long))
    one = _standardized({name: short[name] for name in names})
    five = _standardized({name: long[name] for name in names})
    if one is None or five is None:
        return {}
    return {name: weight_1 * one[name] + weight_5 * five[name] for name in names}


# -- data -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Origin:
    """The panel spec that ``cell_data`` synthesized, and the digest of what it derived from it."""

    spec: SynthSpec
    content_digest: str


@dataclass(frozen=True)
class PersistenceData:
    """One synthetic panel. ``features`` are as known at each session's decision time.

    Only ``cell_data`` sets ``origin``. Data built or changed in any other way has None, also after
    ``dataclasses.replace``."""

    panel: Panel
    sessions: tuple[str, ...]
    decision_times: Mapping[str, str]
    features: Mapping[str, Mapping[str, Mapping[str, float]]]
    outcomes: Outcomes
    origin: Origin | None = field(default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.panel.label != EVIDENCE:
            raise _refused("not_synthetic", "the persistence study takes a synthetic panel")

    @property
    def content_digest(self) -> str:
        """The digest of everything a model is fitted on, scored with or measured on. The panel is
        part of it: the book's prices, and so turnover and cost, are read from it."""
        outcomes = {
            day: {name: [item.value, item.known_at, item.final] for name, item in row.items()}
            for day, row in self.outcomes.items()
        }
        content = [
            self.panel.digest,
            list(self.sessions),
            dict(self.decision_times),
            self.features,
            outcomes,
        ]
        return hashlib.sha256(canonical_bytes(content)).hexdigest()

    @property
    def short_values(self) -> dict[str, dict[str, float]]:
        return {
            day: {name: item.value for name, item in self.outcomes.get(day, {}).items()}
            for day in self.sessions
        }

    def cutoff(self, setup: ModelSetup) -> str:
        """The first scored session. The model is fitted at its decision time."""
        if setup.train_sessions > len(self.sessions) - 3:
            raise _refused("setup_invalid", "train_sessions leaves fewer than 3 sessions to score")
        return self.sessions[setup.train_sessions]

    def scored_sessions(self, setup: ModelSetup) -> tuple[str, ...]:
        self.cutoff(setup)
        return self.sessions[setup.train_sessions :]


def persistence_data(panel: Panel) -> PersistenceData:
    """Features and outcomes for every session with a complete label window."""
    if panel.label != EVIDENCE:
        raise _refused("not_synthetic", "the persistence study takes a synthetic panel")
    sessions = panel.sessions[:-_TAIL_SESSIONS]
    universes = build_universes(panel, sessions)
    features: dict[str, dict[str, dict[str, float]]] = {}
    for index, view in enumerate(panel.sweep(sessions)):
        rows = {}
        for name in universes[view.session].names:
            found = {CUE_FIELD: view.number(name, CUE_FIELD, view.session)}
            for lag in range(min(SIGNAL_LAGS, index + 1)):
                day = sessions[index - lag]
                found[f"signal_lag_{lag}"] = view.number(name, SIGNAL_FIELD, day)
            if found["signal_lag_0"] is not None:
                rows[name] = {key: value for key, value in found.items() if value is not None}
        features[view.session] = rows
    return PersistenceData(
        panel,
        sessions,
        {day: _utc(panel.decision_time(day)) for day in sessions},
        features,
        panel_label_outcomes(panel),
    )


# -- fitting --------------------------------------------------------------------------------


def objective_weights(prereg: Prereg, objective: str) -> tuple[float, float]:
    """The objective's weights on the 1- and the 5-session target."""
    if objective not in OBJECTIVES:
        raise _refused("objective_unknown", f"{objective!r} is not one of {', '.join(OBJECTIVES)}")
    return (prereg.weight_1, prereg.weight_5) if objective == BLENDED else (1.0, 0.0)


def require_change_penalty(prereg: Prereg) -> ChangePenalty:
    if prereg.change_penalty is None:
        raise _refused(
            "change_penalty_not_named", "the pre-registration does not name a change penalty"
        )
    return prereg.change_penalty


def fit_rows(
    prereg: Prereg, data: PersistenceData, setup: ModelSetup, objective: str
) -> list[FeatureRow]:
    """The objective's training rows: those whose 5-session outcome was known at the cutoff."""
    weights = objective_weights(prereg, objective)
    long = long_outcomes(data.outcomes, data.sessions)
    short = data.short_values
    rows = []
    for day, found in long.items():
        names = data.features[day].keys() & found.keys()
        if not names:
            continue
        target = blend(
            {name: short[day][name] for name in names},
            {name: found[name].value for name in names},
            *weights,
        )
        # Scaling reads every name of the session, so no row is known before the last of them.
        known_at = max(found[name].known_at for name in names)
        rows += [
            FeatureRow(data.decision_times[day], name, data.features[day][name], value, known_at)
            for name, value in target.items()
        ]
    kept = training_rows(rows, data.decision_times[data.cutoff(setup)])
    if len({row.as_of for row in kept}) < 2:
        raise _refused("training_rows_missing", "needs at least 2 training sessions before the cut")
    return kept


@dataclass(frozen=True)
class TrainingSet:
    """What a fitter is given. It names the data and derives the rows from it, so there is no way to
    pass rows or matrices of another source."""

    prereg: Prereg
    data: PersistenceData
    setup: ModelSetup
    objective: str

    def rows(self) -> list[FeatureRow]:
        return fit_rows(self.prereg, self.data, self.setup, self.objective)

    def matrix(self) -> tuple[list[list[float]], list[float]]:
        """The rank-normalized features and the labels, in the order of ``FEATURES``."""
        return design_matrix(self.rows(), FEATURES)


def feature_changes(rows: Sequence[FeatureRow], decision_times: Sequence[str]) -> list[list[float]]:
    """The change of each name's normalized features between consecutive sessions."""
    vectors = {
        as_of: dict(
            zip((r.instrument for r in members), rank_normalize(members, FEATURES), strict=True)
        )
        for as_of, members in by_as_of(rows).items()
    }
    changes = []
    for before, after in itertools.pairwise(decision_times):
        old, new = vectors.get(before, {}), vectors.get(after, {})
        for name in sorted(old.keys() & new.keys()):
            changes.append([b - a for a, b in zip(old[name], new[name], strict=True)])
    return changes


def fit_change_penalized(
    features: Sequence[Sequence[float]],
    labels: Sequence[float],
    changes: Sequence[Sequence[float]],
    *,
    penalty: float,
    strength: float,
) -> RidgeModel:
    """The penalized fit of the module docstring, as a ridge on extra rows with label 0.

    ``features`` and ``labels`` must have mean 0, as rank-normalized features and standardized
    targets do. Each change is added with both signs, which keeps those means at 0."""
    if not changes:
        raise _refused("training_rows_missing", "no name has two consecutive training sessions")
    count, extra = len(features), 2 * len(changes)
    size = math.sqrt(strength * count / extra)
    rows = [list(row) for row in features]
    rows += [[sign * size * x for x in change] for change in changes for sign in (1.0, -1.0)]
    fitted = fit_ridge(rows, [*labels, *([0.0] * extra)], penalty * count / (count + extra))
    return RidgeModel(fitted.coefficients, fitted.intercept, penalty)


def fit_ridge_objective(training: TrainingSet) -> RidgeModel:
    """The package's own fit of every objective."""
    prereg, data, setup = training.prereg, training.data, training.setup
    named = require_change_penalty(prereg) if training.objective == CHANGE_PENALTY else None
    rows = training.rows()
    features, labels = design_matrix(rows, FEATURES)
    if named is None:
        return fit_ridge(features, labels, setup.ridge_penalty)
    times = [data.decision_times[day] for day in data.sessions]
    return fit_change_penalized(
        features,
        labels,
        feature_changes(rows, times),
        penalty=setup.ridge_penalty,
        strength=named.strength,
    )


def require_fitter_objective(fitter: Fitter, objective: str) -> None:
    """Refuse an objective the fitter does not implement. The change penalty is a ridge on extra
    rows, which another model would not minimize."""
    if objective not in fitter.objectives:
        raise _refused("fitter_objective_unsupported", f"{fitter.name} cannot fit {objective!r}")


@dataclass(frozen=True)
class FittedObjective:
    """One model with one output, and its score for every scored session."""

    objective: str
    model: FittedModel  # a RidgeModel unless another fitter was given
    training_rows: int
    training_sessions: int
    last_label_known_at: str
    scores: DayValues


def fit_objective(
    prereg: Prereg,
    data: PersistenceData,
    setup: ModelSetup,
    objective: str,
    *,
    fitter: Fitter | None = None,
) -> FittedObjective:
    """Fit once at the cutoff and score every session from it on."""
    objective_weights(prereg, objective)  # refuses an unknown name first
    if fitter is not None:
        require_fitter_objective(fitter, objective)
    training = TrainingSet(prereg, data, setup, objective)
    model = fit_ridge_objective(training) if fitter is None else fitter.fit(training)
    rows = training.rows()
    scores = {}
    for day in data.scored_sessions(setup):
        members = [
            FeatureRow(data.decision_times[day], name, found)
            for name, found in sorted(data.features[day].items())
        ]
        predicted = model.predict(rank_normalize(members, FEATURES))
        scores[day] = {row.instrument: x for row, x in zip(members, predicted, strict=True)}
    return FittedObjective(
        objective,
        model,
        len(rows),
        len({row.as_of for row in rows}),
        max(row.label_known_at for row in rows),
        scores,
    )


# -- measures -------------------------------------------------------------------------------


@dataclass(frozen=True)
class PersistenceMeasures:
    """The measures of the module docstring. None is undefined, which is not 0."""

    ic: float | None
    ic_days: int
    phi: float | None
    turnover: float
    cost: float
    break_even_ic: float | None


def score_phi(scores: DayValues) -> float | None:
    """Mean rank correlation of consecutive sessions' scores. ``scores`` needs every session."""
    series = ic_by_lead(scores, scores, 1).series
    return series.mean if series.days else None


def _exposure(
    weights: Mapping[str, float], scores: Mapping[str, float], outcomes: Mapping[str, float]
) -> float:
    """What the book earns on a session per unit of IC."""
    shared = [outcomes[name] for name in scores if name in outcomes]
    ranks = _standardized(dict(zip(scores, average_ranks(list(scores.values())), strict=True)))
    if ranks is None or len(shared) < 2:
        return 0.0
    centre = math.fsum(shared) / len(shared)
    sigma = math.sqrt(math.fsum((x - centre) ** 2 for x in shared) / len(shared))
    # A held name without a score has no forecast to earn on.
    return sigma * math.fsum(weight * ranks.get(name, 0.0) for name, weight in weights.items())


def measure_scores(
    data: PersistenceData,
    setup: ModelSetup,
    scores: DayValues,
    *,
    config: PlannerConfig,
    limits: BookLimits,
) -> PersistenceMeasures:
    """The measures of any scores, such as a smoothed control's, on the scored sessions. Every one
    of those sessions needs scores, so that each arm is measured on the same days."""
    days = data.scored_sessions(setup)
    checked = _checked(scores, "scores", {day: i for i, day in enumerate(data.sessions)})
    if tuple(checked) != days or not all(checked.values()):
        raise _refused("scores_incomplete", "needs scores on every scored session and no other")
    outcomes = data.short_values
    daily = daily_ic_series(checked, outcomes)
    replay = replay_book(_tape(data.panel, data.sessions, checked), config, limits)
    start = setup.train_sessions + 1  # the session before it builds the book from cash
    count = len(data.sessions) - start
    cost = math.fsum(replay.costs[start:]) / count
    earned = math.fsum(
        _exposure(replay.weights[index], checked[day], outcomes[day])
        for index, day in enumerate(data.sessions[start:], start)
    )
    return PersistenceMeasures(
        ic=daily.mean if daily.days else None,
        ic_days=len(daily.days),
        phi=score_phi(checked),
        turnover=math.fsum(replay.turnover[start:]) / count,
        cost=cost,
        break_even_ic=cost / (earned / count) if earned > 0 else None,
    )


# -- the study ------------------------------------------------------------------------------


@dataclass(frozen=True)
class ObjectiveResult:
    objective: str
    coefficients: Mapping[str, float]
    training_rows: int
    training_sessions: int
    last_label_known_at: str
    measures: PersistenceMeasures


@dataclass(frozen=True)
class CellResult:
    cell: Cell
    objectives: tuple[ObjectiveResult, ...]


@dataclass(frozen=True)
class PersistenceReport:
    """Every objective in every cell. It carries no verdict."""

    prereg_digest: str
    construction: Mapping[str, Any]
    cells: tuple[CellResult, ...]

    def to_mapping(self) -> dict[str, Any]:
        """Plain JSON types."""
        return {
            "format": PERSISTENCE_FORMAT,
            "evidence": EVIDENCE,
            "diagnostic_only": True,
            **asdict(self),
        }

    @property
    def digest(self) -> str:
        return hashlib.sha256(canonical_bytes(self.to_mapping())).hexdigest()


def registered_objectives(prereg: Prereg) -> tuple[str, ...]:
    """What a run includes: the change penalty only if it was named."""
    return (PLAIN, BLENDED) if prereg.change_penalty is None else OBJECTIVES


def cell_data(prereg: Prereg, cell: Cell) -> PersistenceData:
    """One pre-registered cell's panel, with no planted shift. It records its ``origin``."""
    if cell not in prereg.cells:
        raise _refused("cell_not_registered", f"{cell} is not in the pre-registration")
    spec = prereg.synth_spec(cell, ARM, ())
    data = persistence_data(synthesize(spec))
    object.__setattr__(data, "origin", Origin(spec, data.content_digest))
    return data


def run_persistence(
    prereg: Prereg,
    *,
    expected_digest: str,
    setup: ModelSetup,
    config: PlannerConfig,
    limits: BookLimits,
    objectives: Sequence[str] | None = None,
    fitter: Fitter | None = None,
) -> PersistenceReport:
    """Run the whole grid. ``expected_digest`` is the one recorded before the run. ``objectives``
    defaults to all the registered ones; asking for an unnamed change penalty is refused.

    The report lists each model's coefficients, so a ``fitter`` has to return a ``RidgeModel``. One
    that declares it does not is refused before the run. ``smoothing_control.run_fitted_control``
    takes any fitter. The report records every fitter but ``RidgeFitter`` under ``construction``."""
    from .fitters import fitter_construction  # it imports this module

    require_digest(prereg, expected_digest)
    chosen = registered_objectives(prereg) if objectives is None else tuple(objectives)
    for objective in chosen:
        objective_weights(prereg, objective)
        if objective == CHANGE_PENALTY:
            require_change_penalty(prereg)
        if fitter is not None:
            require_fitter_objective(fitter, objective)
    if not chosen or len(set(chosen)) != len(chosen):
        raise _refused("objective_unknown", "needs at least one objective, each once")
    not_linear = _refused("fitter_not_linear", "this report needs a model with coefficients")
    if fitter is not None and not getattr(fitter, "linear", True):
        raise not_linear
    construction = {
        "setup": asdict(setup),
        "features": list(FEATURES),
        "long_horizon": LONG_HORIZON,
        "arm": ARM,
        "planner": asdict(config),
        "limits": {**asdict(limits), "mandatory": sorted(limits.mandatory)},  # a set has no order
        **fitter_construction(fitter),
    }
    canonical_bytes(construction)  # refuse before the run, not after it
    cells = []
    for cell in prereg.cells:
        data = cell_data(prereg, cell)
        results = []
        for objective in chosen:
            fitted = fit_objective(prereg, data, setup, objective, fitter=fitter)
            if not isinstance(fitted.model, RidgeModel):  # whatever the fitter declared
                raise not_linear
            results.append(
                ObjectiveResult(
                    objective,
                    dict(zip(FEATURES, fitted.model.coefficients, strict=True)),
                    fitted.training_rows,
                    fitted.training_sessions,
                    fitted.last_label_known_at,
                    measure_scores(data, setup, fitted.scores, config=config, limits=limits),
                )
            )
        cells.append(CellResult(cell, tuple(results)))
    return PersistenceReport(prereg.digest, construction, tuple(cells))
