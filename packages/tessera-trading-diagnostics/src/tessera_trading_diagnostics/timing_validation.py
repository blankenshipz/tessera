"""Which timing metrics rank a known-better book higher. Synthetic only, never a gate number.

**Books of known quality.** Every cell of the pre-registration has one panel, with one planted
reversal of the signal, and two books on it:

* the *better* book's score is the planted signal with the planted sign of its loading, so it
  turns round on the session the signal does;
* the *worse* book's score is the better one's, :data:`LAG_SESSIONS` sessions late.

The worse score is known to be worse by construction, without looking at a result: the planted
correlation falls with lead at every half-life, and after a reversal the late score has the wrong
sign. Both books score the same names on the same sessions, with the same planner, limits and
cost. The scores differ only in timing, so a kept metric has been shown to see lateness and
nothing else (not noise, say).

**Rule.** In each cell a metric is *correct* if it is strictly better for the better book: higher,
or lower for the response latency. A tie, the reverse order, and a value undefined for either book
are not correct, and they stay in the denominator. A metric is kept if its share of correct cells
is at least ``prereg.keep_share_of_cells``. Otherwise it is dropped, and stays in the report with
its counts.

**Comparison.** The per-date rank IC (the mean over days of the rank IC of a session's scores with
that session's outcomes, lead 0) goes through the same cells. Each metric reports its share less
the reference's, and the cells only one of the two got right. This informs the reader and does not
decide: the pre-registered rule is the share alone. If lead 0 is pre-registered, ``ic_lead_0`` is
the reference itself and is judged like any other metric.

**What is pinned.** The digest covers the grid, the share, the leads and the proxies. The books'
construction (the constants below) and the planner's settings are not fields of the
pre-registration: they are written in the report as ``construction``, and the export carries the
report's digest.

**Export.** The survivors' names, for a plan's author to use as labels under
``scoring.diagnostics``. An entry there also needs a cost, which this module does not choose. A
survivor can still be ``synthetic_only``: its scope travels with its name.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from tessera_trading_book import BookLimits, BookState, PlannerConfig
from tessera_trading_panel import Panel, Shift, synthesize
from tessera_trading_panel.synth import ARMS, LOADING

from .prereg import EVIDENCE, Cell, DiagnosticsRefused, Prereg, canonical_bytes, require_digest
from .timing_book import (
    MetricScope,
    _scope,
    book_cost_sensitivity,
    book_inputs_from_panel,
    capture_ratio,
    response_latency,
    timing_book,
)
from .timing_ic import (
    TimingInputs,
    _lead_mean,
    inputs_from_panel,
    panel_outcomes,
    signal_scores,
    stale_score_ic,
    timing_ic,
)

TIMING_VALIDATION_FORMAT = "tessera-trading-diagnostics-timing-validation-v1"
SURVIVORS_FORMAT = "tessera-trading-diagnostics-timing-survivors-v1"

REFERENCE = "per_date_rank_ic"
STALE_SCORE_IC = "stale_score_ic"
CAPTURE_RATIO = "capture_ratio"
RESPONSE_LATENCY = "response_latency"
LOWER_IS_BETTER = frozenset({RESPONSE_LATENCY})

LAG_SESSIONS = 5
REVERSAL_MAGNITUDE = 2.0  # the loading is multiplied by 1 - 2
ARM = ARMS[0]  # the arms differ only in the market-state rows, which no metric reads

KEPT, DROPPED = "kept", "dropped"
Values = Mapping[str, float | None]


def metric_names(prereg: Prereg) -> tuple[str, ...]:
    """The metrics under validation, in report order. The reference is not one of them."""
    leads = tuple(f"ic_lead_{lead}" for lead in prereg.ic_leads)
    return (*leads, STALE_SCORE_IC, CAPTURE_RATIO, RESPONSE_LATENCY)


# -- the books ------------------------------------------------------------------------------


def reversal(prereg: Prereg) -> Shift:
    """The planted reversal: from the middle of the panel, for a quarter of it."""
    return Shift(LOADING, prereg.sessions // 2, REVERSAL_MAGNITUDE, prereg.sessions // 4)


def paired_scores(
    panel: Panel,
) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, float]]]:
    """The better and the worse book's scores, on the same names and sessions."""
    signal = signal_scores(panel)
    sign = {
        item["session"]: 1.0 if item["loading_multiplier"] > 0 else -1.0
        for item in panel.truth["state"]["schedule"]
    }
    known = {day: {n: sign[day] * v for n, v in row.items()} for day, row in signal.items()}
    days = list(known)
    better, worse = {}, {}
    for source, day in zip(days, days[LAG_SESSIONS:], strict=False):
        now, late = known[day], known[source]
        names = [name for name in now if name in late]
        if names:
            better[day] = {name: now[name] for name in names}
            worse[day] = {name: late[name] for name in names}
    return better, worse


@dataclass(frozen=True)
class CellValues:
    """Every metric and the reference, for both books of one cell. None is undefined."""

    cell: Cell
    better: Values
    worse: Values


def measure_cell(
    prereg: Prereg, cell: Cell, *, config: PlannerConfig, limits: BookLimits
) -> CellValues:
    """Build one pre-registered cell's panel and books, and take every metric of both."""
    if cell not in prereg.cells:
        raise DiagnosticsRefused("cell_not_registered", f"{cell} is not in the pre-registration")
    panel = synthesize(prereg.synth_spec(cell, ARM, (reversal(prereg),)))
    outcomes = panel_outcomes(panel)
    sessions = tuple(outcomes)

    def measure(scores: Mapping[str, Mapping[str, float]]) -> dict[str, float | None]:
        book = book_inputs_from_panel(panel, scores, config=config, limits=limits)
        # The IC metrics read the same replay, so the book is not replayed again for them.
        states, state = [], BookState()
        for day, weights in book.book.weights.items():
            state = state.advance(day, weights)
            states.append(state)
        ic = TimingInputs(EVIDENCE, sessions, scores, outcomes, tuple(states))
        found = {
            f"ic_lead_{lead}": _lead_mean(ic.scores, ic.outcomes, lead)[0]
            for lead in prereg.ic_leads
        }
        return {
            REFERENCE: _lead_mean(ic.scores, ic.outcomes, 0)[0],
            **found,
            STALE_SCORE_IC: stale_score_ic(ic).value,
            CAPTURE_RATIO: capture_ratio(book, book.book).value,
            RESPONSE_LATENCY: response_latency(book, book.book).value,
        }

    better, worse = paired_scores(panel)
    return CellValues(cell, measure(better), measure(worse))


# -- the rule -------------------------------------------------------------------------------


@dataclass(frozen=True)
class RankingCounts:
    """Cells by how a metric ordered the two books. ``share`` is ``correct`` over all cells."""

    correct: int
    tied: int
    reversed: int
    undefined: int
    share: float


@dataclass(frozen=True)
class MetricValidation:
    """``scope`` is None for the IC metrics, which do not need planted truth. ``only_metric`` and
    ``only_reference`` count the cells that one of the two got right and the other did not."""

    name: str
    status: str  # kept or dropped
    scope: MetricScope | None
    counts: RankingCounts
    share_less_reference: float
    only_metric: int
    only_reference: int


@dataclass(frozen=True)
class TimingValidationReport:
    """Every metric, kept or dropped. ``construction`` is what the pre-registration does not pin."""

    prereg_digest: str
    keep_share_of_cells: float
    construction: Mapping[str, Any]
    reference: RankingCounts
    metrics: tuple[MetricValidation, ...]
    cells: tuple[CellValues, ...]

    @property
    def survivors(self) -> tuple[str, ...]:
        return tuple(row.name for row in self.metrics if row.status == KEPT)

    @property
    def dropped(self) -> tuple[str, ...]:
        return tuple(row.name for row in self.metrics if row.status == DROPPED)

    def to_mapping(self) -> dict[str, Any]:
        """Plain JSON types."""
        return {
            "format": TIMING_VALIDATION_FORMAT,
            "evidence": EVIDENCE,
            "diagnostic_only": True,
            **asdict(self),
        }

    @property
    def digest(self) -> str:
        return hashlib.sha256(canonical_bytes(self.to_mapping())).hexdigest()


def _order(name: str, row: CellValues) -> str:
    better, worse = row.better[name], row.worse[name]
    if better is None or worse is None:
        return "undefined"
    if better == worse:
        return "tied"
    return "correct" if (better < worse) == (name in LOWER_IS_BETTER) else "reversed"


def _counts(orders: Sequence[str]) -> RankingCounts:
    correct = orders.count("correct")
    return RankingCounts(
        correct,
        orders.count("tied"),
        orders.count("reversed"),
        orders.count("undefined"),
        correct / len(orders),
    )


def judge(
    prereg: Prereg, cells: Sequence[CellValues], *, construction: Mapping[str, Any]
) -> TimingValidationReport:
    """Apply the pre-registered share. The whole grid is needed, in its order: a cell left out
    would change the share."""
    rows = tuple(cells)
    if tuple(row.cell for row in rows) != prereg.cells:
        raise DiagnosticsRefused("cells_incomplete", "needs every pre-registered cell, in order")
    names = metric_names(prereg)
    if any(set(side) != {REFERENCE, *names} for row in rows for side in (row.better, row.worse)):
        raise DiagnosticsRefused("metrics_incomplete", "every cell needs every metric, both books")
    scopes = {
        CAPTURE_RATIO: _scope(prereg.capture_ratio_proxy),
        RESPONSE_LATENCY: _scope(prereg.response_latency_proxy),
    }
    base = [_order(REFERENCE, row) for row in rows]
    reference = _counts(base)
    metrics = []
    for name in names:
        orders = [_order(name, row) for row in rows]
        counts = _counts(orders)
        pairs = [(a == "correct", b == "correct") for a, b in zip(orders, base, strict=True)]
        metrics.append(
            MetricValidation(
                name=name,
                status=KEPT if counts.share >= prereg.keep_share_of_cells else DROPPED,
                scope=scopes.get(name),
                counts=counts,
                share_less_reference=counts.share - reference.share,
                only_metric=pairs.count((True, False)),
                only_reference=pairs.count((False, True)),
            )
        )
    return TimingValidationReport(
        prereg.digest,
        prereg.keep_share_of_cells,
        dict(construction),
        reference,
        tuple(metrics),
        rows,
    )


def validate_timing(
    prereg: Prereg, *, expected_digest: str, config: PlannerConfig, limits: BookLimits
) -> TimingValidationReport:
    """Run the whole grid. ``expected_digest`` is the one recorded before the run."""
    require_digest(prereg, expected_digest)
    construction = {
        "better": "planted signal with the planted sign of its loading",
        "worse": "the better score, late by lag_sessions",
        "lag_sessions": LAG_SESSIONS,
        "reversal": asdict(reversal(prereg)),
        "arm": ARM,
        "planner": asdict(config),
        "limits": {**asdict(limits), "mandatory": sorted(limits.mandatory)},  # a set has no order
    }
    canonical_bytes(construction)  # refuse before the run, not after it
    cells = [measure_cell(prereg, cell, config=config, limits=limits) for cell in prereg.cells]
    return judge(prereg, cells, construction=construction)


def export_survivors(report: TimingValidationReport) -> dict[str, Any]:
    """The names a locked plan can use under ``scoring.diagnostics``, in report order, with the
    dropped ones beside them. It names diagnostics and nothing else."""
    return {
        "format": SURVIVORS_FORMAT,
        "evidence": EVIDENCE,
        "diagnostic_only": True,
        "prereg_digest": report.prereg_digest,
        "validation_digest": report.digest,
        "diagnostics": list(report.survivors),
        "scopes": {
            row.name: None if row.scope is None else asdict(row.scope)
            for row in report.metrics
            if row.status == KEPT
        },
        "dropped": {row.name: row.counts.share for row in report.metrics if row.status == DROPPED},
    }


# -- the floors -----------------------------------------------------------------------------


def floor_scorecard(
    prereg: Prereg,
    cell: Cell,
    *,
    config: PlannerConfig,
    limits: BookLimits,
    floor_seeds: Sequence[int],
    cost_grid_bps: Sequence[float] | None = None,
) -> dict[str, Any]:
    """Every metric of one cell's *better* book beside the floor of its own kind: random rankings
    for the IC metrics, the do-nothing book for the book metrics. The rule does not read this.

    ``cost_grid_bps`` adds the book's ``cost_sensitivity`` at those costs, in bps per side."""
    if cell not in prereg.cells:
        raise DiagnosticsRefused("cell_not_registered", f"{cell} is not in the pre-registration")
    panel = synthesize(prereg.synth_spec(cell, ARM, (reversal(prereg),)))
    scores, _ = paired_scores(panel)
    options = {"config": config, "limits": limits}
    ic = inputs_from_panel(panel, scores, panel_outcomes(panel), **options)
    book = book_inputs_from_panel(panel, scores, **options)
    costs = {}
    if cost_grid_bps is not None:
        costs["cost_sensitivity"] = book_cost_sensitivity(book, cost_grid_bps)
    return {
        "cell": asdict(cell),
        "ic": timing_ic(prereg, ic, floor_seeds=floor_seeds).to_mapping(),
        "book": timing_book(prereg, book).to_mapping(),
        **costs,
    }
