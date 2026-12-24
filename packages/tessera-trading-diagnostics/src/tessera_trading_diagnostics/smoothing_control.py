"""The smoothed-score control and the cut rules (R4). Synthetic only, never a gate number.

A learned objective (``persistence.BLENDED``, and ``persistence.CHANGE_PENALTY`` if it was named)
has to earn its place against two controls made from the same model fitted with the plain loss:

* the **plain** scores as they are;
* the decisive one, the plain scores **smoothed** as ``s[t] = a * score[t] + (1 - a) * s[t-1]``.

**Smoothing.** It starts at the first scored session: earlier scores would be in-sample. A name
with no smoothed score on the previous session starts again from its own score.

**Turnover match.** Every pre-registered factor is measured. The one whose book turnover is closest
to the learned version's is the control, whatever its IC; a tie goes to the larger factor, which
smooths less. It *matches* if the turnovers differ by at most ``turnover_match_tolerance`` of the
learned version's. If the closest does not match, none does: the match is reported as out of
tolerance and the two are not compared.

**Cut rules.** Write ``margin = ic - break_even_ic``: the IC left once the book has paid its cost.
The learned version is cut for any of these reasons:

* ``control_not_beaten``: its margin is not above the matched control's. A tie is a cut. The margin
  is used, and not the IC alone, so that what is left of the turnover difference is paid for;
* ``ic_loss_exceeds_break_even_gain``: ``plain.ic - learned.ic`` is more than
  ``plain.break_even_ic - learned.break_even_ic``;
* ``no_turnover_match``: no factor matches, so it was never shown to beat the control;
* ``measure_undefined``: an IC or break-even IC that a rule needs is None.

Otherwise it survives. An objective survives the study only if it survives in every cell: any
smaller share would be a threshold that the pre-registration does not state.

**Same book.** Every arm is measured with one ``PlannerConfig`` that takes everything but the quoted
cost from the defaults of ``tessera_trading_book``. A caller cannot pass another book.

**Another fitter.** ``run_fitted_control`` judges learned objectives fitted by a ``fitters.Fitter``.
The controls stay the plain ridge and its smoothed grid, and the match, the book and the cut rules
are the same code. The two then differ in the model as well as in the objective, so the result does
not say which of them made the difference.

``cut`` and ``survives`` are results of this synthetic study. They are not a verdict on a strategy,
and no platform verdict reads them.
"""

from __future__ import annotations

import hashlib
import itertools
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from tessera_trading_book import BookLimits, PlannerConfig

from .fitters import Fitter, fitter_construction
from .persistence import (
    ARM,
    FEATURES,
    LONG_HORIZON,
    PLAIN,
    ModelSetup,
    PersistenceMeasures,
    cell_data,
    fit_objective,
    measure_scores,
    registered_objectives,
    require_fitter_objective,
)
from .prereg import EVIDENCE, Cell, DiagnosticsRefused, Prereg, canonical_bytes, require_digest
from .timing_ic import DayValues

SMOOTHING_FORMAT = "tessera-trading-diagnostics-smoothing-control-v1"
CUT, SURVIVES = "cut", "survives"

CONTROL_NOT_BEATEN = "control_not_beaten"
IC_LOSS = "ic_loss_exceeds_break_even_gain"
NO_MATCH = "no_turnover_match"
UNDEFINED = "measure_undefined"


def card_book(cost_bps_per_side: float) -> PlannerConfig:
    """The card's book: the defaults of ``tessera_trading_book``, at the quoted cost."""
    return PlannerConfig(cost_bps_per_side=cost_bps_per_side)


def smooth_scores(
    scores: DayValues, sessions: Sequence[str], factor: float
) -> dict[str, dict[str, float]]:
    """The recursion of the module docstring. ``sessions`` are the scored ones, in order, and
    ``scores`` needs each of them."""
    if isinstance(factor, bool) or not isinstance(factor, int | float) or not 0 < factor <= 1:
        raise DiagnosticsRefused("smoothing_factor_invalid", "a smoothing factor is in (0, 1]")
    if any(a >= b for a, b in itertools.pairwise(sessions)) or set(sessions) != set(scores):
        raise DiagnosticsRefused("scores_incomplete", "needs scores on every session, in order")
    out: dict[str, dict[str, float]] = {}
    before: Mapping[str, float] = {}
    for day in sessions:
        before = {
            name: factor * score + (1.0 - factor) * before[name] if name in before else float(score)
            for name, score in scores[day].items()
        }
        out[day] = dict(before)
    return out


# -- the turnover match ---------------------------------------------------------------------


@dataclass(frozen=True)
class SmoothedArm:
    """The plain model's scores smoothed with one factor of the grid."""

    smoothing_factor: float
    measures: PersistenceMeasures


@dataclass(frozen=True)
class TurnoverMatch:
    """The closest factor of the grid. It is a control only if ``within_tolerance``."""

    smoothing_factor: float
    learned_turnover: float
    control_turnover: float
    allowed_difference: float
    within_tolerance: bool


def match_turnover(
    learned_turnover: float, grid: Sequence[SmoothedArm], tolerance: float
) -> TurnoverMatch:
    """Choose from the grid by turnover only."""
    if not grid:
        raise DiagnosticsRefused("smoothing_grid_empty", "needs at least one smoothing factor")

    def difference(arm: SmoothedArm) -> float:
        return abs(arm.measures.turnover - learned_turnover)

    closest = min(grid, key=lambda arm: (difference(arm), -arm.smoothing_factor))
    allowed = tolerance * learned_turnover
    return TurnoverMatch(
        closest.smoothing_factor,
        learned_turnover,
        closest.measures.turnover,
        allowed,
        difference(closest) <= allowed,
    )


# -- the cut rules --------------------------------------------------------------------------


@dataclass(frozen=True)
class Judgement:
    """One learned version against both controls in one cell. None was not compared."""

    study_result: str
    reasons: tuple[str, ...]
    match: TurnoverMatch
    learned_margin: float | None
    control_margin: float | None  # None too when no factor matches
    ic_lost: float | None
    break_even_gain: float | None


def net_margin(measures: PersistenceMeasures) -> float | None:
    """The IC above break-even."""
    if measures.ic is None or measures.break_even_ic is None:
        return None
    return measures.ic - measures.break_even_ic


def judge(
    learned: PersistenceMeasures,
    plain: PersistenceMeasures,
    grid: Sequence[SmoothedArm],
    tolerance: float,
) -> Judgement:
    """Apply the cut rules of the module docstring."""
    match = match_turnover(learned.turnover, grid, tolerance)
    reasons = []
    learned_margin, control_margin = net_margin(learned), None
    undefined = learned_margin is None
    if match.within_tolerance:
        control = next(a for a in grid if a.smoothing_factor == match.smoothing_factor)
        control_margin = net_margin(control.measures)
        if control_margin is None:
            undefined = True
        elif learned_margin is not None and learned_margin <= control_margin:
            reasons.append(CONTROL_NOT_BEATEN)
    else:
        reasons.append(NO_MATCH)

    lost = gain = None
    if learned.ic is not None and plain.ic is not None:
        lost = plain.ic - learned.ic
    if learned.break_even_ic is not None and plain.break_even_ic is not None:
        gain = plain.break_even_ic - learned.break_even_ic
    if lost is None or gain is None:
        undefined = True
    elif lost > gain:
        reasons.append(IC_LOSS)
    if undefined:
        reasons.append(UNDEFINED)
    return Judgement(
        CUT if reasons else SURVIVES,
        tuple(reasons),
        match,
        learned_margin,
        control_margin,
        lost,
        gain,
    )


# -- the study ------------------------------------------------------------------------------


@dataclass(frozen=True)
class LearnedResult:
    objective: str
    measures: PersistenceMeasures
    judgement: Judgement


@dataclass(frozen=True)
class ControlCell:
    cell: Cell
    plain: PersistenceMeasures
    smoothed: tuple[SmoothedArm, ...]  # the whole grid, so that the choice can be checked
    learned: tuple[LearnedResult, ...]


@dataclass(frozen=True)
class SmoothingReport:
    """Every learned objective against its controls in every cell."""

    prereg_digest: str
    construction: Mapping[str, Any]
    cells: tuple[ControlCell, ...]

    @property
    def study_results(self) -> dict[str, str]:
        """Each learned objective's result: it survives only if it does in every cell."""
        found: dict[str, str] = {}
        for cell in self.cells:
            for item in cell.learned:
                if found.get(item.objective) != CUT:
                    found[item.objective] = item.judgement.study_result
        return found

    def to_mapping(self) -> dict[str, Any]:
        """Plain JSON types."""
        return {
            "format": SMOOTHING_FORMAT,
            "evidence": EVIDENCE,
            "diagnostic_only": True,
            **asdict(self),
            "study_results": self.study_results,
        }

    @property
    def digest(self) -> str:
        return hashlib.sha256(canonical_bytes(self.to_mapping())).hexdigest()


def run_smoothing_control(
    prereg: Prereg,
    *,
    expected_digest: str,
    setup: ModelSetup,
    cost_bps_per_side: float,
    limits: BookLimits,
) -> SmoothingReport:
    """Judge every registered learned objective in every cell. ``expected_digest`` is the one
    recorded before the run."""
    return _run(prereg, expected_digest, setup, cost_bps_per_side, limits, None)


def run_fitted_control(
    prereg: Prereg,
    *,
    fitter: Fitter,
    expected_digest: str,
    setup: ModelSetup,
    cost_bps_per_side: float,
    limits: BookLimits,
) -> SmoothingReport:
    """``run_smoothing_control`` with the learned objectives fitted by ``fitter``. The controls are
    always the ridge. The report records the fitter's name and settings under ``construction``,
    except for ``RidgeFitter`` itself, whose report is that of ``run_smoothing_control``.

    A fitter that cannot fit a registered objective is refused, not run without it."""
    return _run(prereg, expected_digest, setup, cost_bps_per_side, limits, fitter)


def _run(
    prereg: Prereg,
    expected_digest: str,
    setup: ModelSetup,
    cost_bps_per_side: float,
    limits: BookLimits,
    fitter: Fitter | None,
) -> SmoothingReport:
    require_digest(prereg, expected_digest)
    learned_objectives = [name for name in registered_objectives(prereg) if name != PLAIN]
    if fitter is not None:
        for objective in learned_objectives:
            require_fitter_objective(fitter, objective)
    config = card_book(cost_bps_per_side)
    construction = {
        "setup": asdict(setup),
        "features": list(FEATURES),
        "long_horizon": LONG_HORIZON,
        "arm": ARM,
        "planner": asdict(config),
        "limits": {**asdict(limits), "mandatory": sorted(limits.mandatory)},  # a set has no order
        "smoothing_factors": list(prereg.smoothing_factors),
        "turnover_match_tolerance": prereg.turnover_match_tolerance,
        **fitter_construction(fitter),
    }
    canonical_bytes(construction)  # refuse before the run, not after it
    cells = []
    for cell in prereg.cells:
        data = cell_data(prereg, cell)
        days = data.scored_sessions(setup)

        def measured(scores: DayValues, data=data) -> PersistenceMeasures:
            return measure_scores(data, setup, scores, config=config, limits=limits)

        plain_scores = fit_objective(prereg, data, setup, PLAIN).scores
        plain = measured(plain_scores)
        grid = tuple(
            SmoothedArm(factor, measured(smooth_scores(plain_scores, days, factor)))
            for factor in prereg.smoothing_factors
        )
        learned = []
        for objective in learned_objectives:
            fitted = fit_objective(prereg, data, setup, objective, fitter=fitter)
            found = measured(fitted.scores)
            judgement = judge(found, plain, grid, prereg.turnover_match_tolerance)
            learned.append(LearnedResult(objective, found, judgement))
        cells.append(ControlCell(cell, plain, grid, tuple(learned)))
    return SmoothingReport(prereg.digest, construction, tuple(cells))
