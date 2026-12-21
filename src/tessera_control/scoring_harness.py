"""Honest scoring harness for confirmatory research (ADR 0341).

Domain-neutral: a caller supplies period returns and turnover, a cost model
in basis points per turn, a kill threshold and an evidence class. There is
no default cost: it is a pre-registered quantity, so every call names it
(a gate score through the ledger reads it from the locked plan; see
``score_terms``). This module ships no model and no strategy values.

``net_sharpe`` is annualised: the per-period ratio times
``sqrt(periods_per_year)`` (default 252, daily periods; pass the plan's
value for other frequencies). The deflated Sharpe uses per-period moments.

Results are tagged ``replay`` (an as-of cut of dated rows, and the default),
``revised`` (later-corrected data) or ``live`` (only for a clock-sealed forward
run). Evidence classes are never pooled.
Confidence intervals are moving-block bootstraps of the net-return series.
Planted-signal, random-label and trivial-rule templates show that the
harness recovers a real edge and does not invent one.

Dated-row cuts use a plain mapping interface (``entity``, ``field``,
``event_time``, ``known_at``, optional ``release``, ``retracted``,
``dimension``, ``value``) so a connectors-kit cut can be passed later
without this module importing that branch.
"""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal, Protocol

from tessera_stats.sharpe import (
    DeflatedSharpeResult,
    deflated_sharpe_ratio,
    moments_from_returns,
)

EvidenceClass = Literal["live", "replay", "revised"]
EVIDENCE_CLASSES = ("live", "replay", "revised")

# The generic "no edge" line for the kill rule: net Sharpe not above zero. The kill rule is
# applied to a series already netted at the pre-registered cost.
NO_EDGE_NET_SHARPE = 0.0
DEFAULT_PERIODS_PER_YEAR = 252

MIXED_EVIDENCE = "mixed_evidence_class"
SCORE_SERIES_INCOMPLETE = "score_series_incomplete"

# Which series is scored. ``absolute`` scores the gross return as given (reference fields are
# ignored); ``reference_adjusted`` scores ``gross_return - reference_scale * reference_return``;
# ``reference_unit_scale`` scores ``gross_return - reference_return`` (scale 1).
SeriesKind = Literal["absolute", "reference_adjusted", "reference_unit_scale"]
SERIES_KINDS = ("absolute", "reference_adjusted", "reference_unit_scale")

# A statistic criterion bootstraps a plan-named per-period series (for example a per-period
# rank correlation) with the plan's resamples and seed. ``interval_low_le`` fires when the
# interval's lower bound is at or below the threshold; ``estimate_le`` when the point estimate
# is. A non-finite estimate or bound always fires.
CriterionStatistic = Literal["mean"]
CRITERION_STATISTICS = ("mean",)
KillWhen = Literal["interval_low_le", "estimate_le"]
KILL_WHEN = ("interval_low_le", "estimate_le")


class ScoringRefused(ValueError):  # noqa: N818 - condition name
    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class CostModel:
    """Cost in basis points charged on each unit of turnover (one 'turn').

    Turnover is the caller's own half-sum measure; the scorer does not compute it, and a
    reference leg (``reference_return``) is never costed."""

    bps_per_turn: float

    def __post_init__(self) -> None:
        if not math.isfinite(self.bps_per_turn) or self.bps_per_turn < 0.0:
            raise ValueError("bps_per_turn must be a finite number >= 0")

    def cost(self, turnover: float) -> float:
        return float(turnover) * (self.bps_per_turn / 10_000.0)

    def net_return(self, gross_return: float, turnover: float) -> float:
        return float(gross_return) - self.cost(turnover)


def kill_nonpositive_net_sharpe(
    net_sharpe: float, *, threshold: float = NO_EDGE_NET_SHARPE
) -> bool:
    """True when the kill rule fires (net Sharpe at the pre-registered cost <= threshold)."""
    if not math.isfinite(net_sharpe):
        return True
    return net_sharpe <= threshold


@dataclass(frozen=True)
class PeriodReturn:
    """One period's gross return and the fraction of the book that turned.

    ``reference_return`` and ``reference_scale`` are optional: a reference-adjusted score
    subtracts ``reference_scale * reference_return`` from the book's gross return."""

    period: str
    gross_return: float
    turnover: float
    reference_return: float | None = None
    reference_scale: float | None = None


@dataclass(frozen=True)
class BootstrapInterval:
    estimate: float
    low: float
    high: float
    level: float
    n_resamples: int
    block_size: int
    method: str = "moving_block"


@dataclass(frozen=True)
class KillDecision:
    fired: bool
    rule: str
    net_sharpe: float
    threshold: float
    cost_bps: float


@dataclass(frozen=True)
class StatisticCriterion:
    """A plan-declared criterion on a named per-period series (not the returns)."""

    name: str
    statistic: CriterionStatistic
    level: float
    block_size: int | None
    kill_when: KillWhen
    threshold: float

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name:
            raise ValueError("a criterion needs a name")
        if self.statistic not in CRITERION_STATISTICS:
            raise ValueError(f"statistic must be one of {CRITERION_STATISTICS}")
        if self.kill_when not in KILL_WHEN:
            raise ValueError(f"kill_when must be one of {KILL_WHEN}")
        if (
            isinstance(self.level, bool)
            or not isinstance(self.level, int | float)
            or not 0.5 < float(self.level) < 1.0
        ):
            raise ValueError("level must be in (0.5, 1)")
        if self.block_size is not None and (
            isinstance(self.block_size, bool)
            or not isinstance(self.block_size, int)
            or self.block_size < 1
        ):
            raise ValueError("block_size must be null or an integer >= 1")
        if (
            isinstance(self.threshold, bool)
            or not isinstance(self.threshold, int | float)
            or not math.isfinite(self.threshold)
        ):
            raise ValueError("threshold must be a finite number")


@dataclass(frozen=True)
class CriterionResult:
    name: str
    statistic: CriterionStatistic
    estimate: float
    interval: BootstrapInterval
    kill_when: KillWhen
    threshold: float
    fired: bool


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values)


_CRITERION_STATISTIC = {"mean": _mean}


def evaluate_criterion(
    values: Sequence[float],
    criterion: StatisticCriterion,
    *,
    n_resamples: int,
    seed: int,
) -> CriterionResult:
    """Bootstrap the criterion's statistic over ``values`` and decide whether it fires.

    Fails closed: a value that is not a finite number is refused; a non-finite estimate or
    bound fires."""
    series: list[float] = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError(f"criterion {criterion.name!r} has a non-numeric value")
        if not math.isfinite(value):
            raise ValueError(f"criterion {criterion.name!r} has a non-finite value")
        series.append(float(value))
    interval = moving_block_bootstrap_interval(
        series,
        statistic=_CRITERION_STATISTIC[criterion.statistic],
        level=float(criterion.level),
        n_resamples=n_resamples,
        block_size=criterion.block_size,
        seed=seed,
    )
    estimate = interval.estimate
    threshold = float(criterion.threshold)
    observed = interval.low if criterion.kill_when == "interval_low_le" else estimate
    finite = all(math.isfinite(x) for x in (estimate, interval.low, interval.high))
    fired = (not finite) or (not math.isfinite(observed)) or observed <= threshold
    return CriterionResult(
        name=criterion.name,
        statistic=criterion.statistic,
        estimate=estimate,
        interval=interval,
        kill_when=criterion.kill_when,
        threshold=threshold,
        fired=bool(fired),
    )


@dataclass(frozen=True)
class ScoreResult:
    evidence_class: EvidenceClass
    cost_model: CostModel
    periods: tuple[str, ...]
    gross_returns: tuple[float, ...]
    net_returns: tuple[float, ...]
    turnovers: tuple[float, ...]
    net_sharpe: float
    gross_sharpe: float
    mean_net: float
    interval: BootstrapInterval
    kill: KillDecision
    deflated: DeflatedSharpeResult | None
    role: Literal["gate", "diagnostic"] = "gate"
    periods_per_year: int = DEFAULT_PERIODS_PER_YEAR
    # ``gross_returns`` is the scored series' gross. For a reference series the components are
    # kept: the book's own gross return, the reference return and the scale actually applied.
    series: SeriesKind = "absolute"
    book_gross_returns: tuple[float, ...] = ()
    reference_returns: tuple[float, ...] = ()
    reference_scales: tuple[float, ...] = ()
    # One result per plan-declared statistic criterion; empty when the plan declares none.
    criteria: tuple[CriterionResult, ...] = ()

    @property
    def ci_excludes_zero(self) -> bool:
        return self.interval.low > 0.0 or self.interval.high < 0.0

    @property
    def killed(self) -> bool:
        """The combined verdict: the net-Sharpe kill rule fired or any criterion fired."""
        return self.kill.fired or any(item.fired for item in self.criteria)

    @property
    def detects_edge(self) -> bool:
        """A gate-style claim: nothing killed it (neither the net-Sharpe rule nor a criterion)
        and the CI is above 0."""
        return (not self.killed) and self.interval.low > 0.0


# -- dated-row cuts (plain interface; no dependency on the connectors kit) -------------------


@dataclass(frozen=True)
class PlainDatedRow:
    """A dated observation the harness can cut as-of or as revised data."""

    entity: str
    field: str
    event_time: str
    known_at: str
    value: Any = None
    release: int = 1
    retracted: bool = False
    dimension: str = ""

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.entity, self.field, self.event_time, self.dimension)

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any] | PlainDatedRow) -> PlainDatedRow:
        if isinstance(payload, PlainDatedRow):
            return payload
        return cls(
            entity=str(payload["entity"]),
            field=str(payload["field"]),
            event_time=str(payload["event_time"]),
            known_at=str(payload["known_at"]),
            value=payload.get("value"),
            release=int(payload.get("release", 1)),
            retracted=bool(payload.get("retracted", False)),
            dimension=str(payload.get("dimension", "")),
        )


class DatedRowsCut(Protocol):
    """Anything that can produce an as-of cut of dated rows."""

    def cut(self, as_of: str) -> Sequence[PlainDatedRow | Mapping[str, Any]]:
        """Rows knowable at ``as_of`` (typically ``known_at <= as_of``)."""


def _as_rows(rows: Sequence[PlainDatedRow | Mapping[str, Any]]) -> list[PlainDatedRow]:
    return [PlainDatedRow.from_mapping(row) for row in rows]


def _latest(rows: Sequence[PlainDatedRow]) -> list[PlainDatedRow]:
    best: dict[tuple[str, str, str, str], PlainDatedRow] = {}
    for row in rows:
        current = best.get(row.key)
        if (
            current is None
            or row.release > current.release
            or (row.release == current.release and row.known_at > current.known_at)
        ):
            best[row.key] = row
    kept = [row for row in best.values() if not row.retracted]
    kept.sort(key=lambda row: (row.event_time, row.entity, row.field, row.dimension))
    return kept


def cut_as_of(rows: Sequence[PlainDatedRow | Mapping[str, Any]], as_of: str) -> list[PlainDatedRow]:
    """Replay view: the latest release of each key with ``known_at <= as_of``."""
    visible = [row for row in _as_rows(rows) if row.known_at <= as_of]
    return _latest(visible)


def revised_view(rows: Sequence[PlainDatedRow | Mapping[str, Any]]) -> list[PlainDatedRow]:
    """Revised-data view: the latest release of each key, including later corrections."""
    return _latest(_as_rows(rows))


@dataclass(frozen=True)
class MemoryDatedRows:
    """An in-memory cut source that satisfies :class:`DatedRowsCut`."""

    rows: tuple[PlainDatedRow, ...]

    @classmethod
    def from_rows(cls, rows: Sequence[PlainDatedRow | Mapping[str, Any]]) -> MemoryDatedRows:
        return cls(tuple(_as_rows(rows)))

    def cut(self, as_of: str) -> list[PlainDatedRow]:
        return cut_as_of(self.rows, as_of)

    def revised(self) -> list[PlainDatedRow]:
        return revised_view(self.rows)


# -- scoring ----------------------------------------------------------------------------------


def _sharpe(values: Sequence[float]) -> float:
    if len(values) < 2:
        raise ValueError("Sharpe ratio needs at least two periods")
    return moments_from_returns(values).sharpe


def _block_size(n: int, block_size: int | None) -> int:
    if n < 2:
        raise ValueError("block bootstrap needs at least two periods")
    if block_size is None:
        size = max(2, min(n, int(math.sqrt(n))))
    else:
        size = int(block_size)
    if size < 1 or size > n:
        raise ValueError("block_size must be between 1 and the series length")
    return size


def moving_block_bootstrap_interval(
    values: Sequence[float],
    *,
    statistic=_sharpe,
    level: float = 0.95,
    n_resamples: int = 1000,
    block_size: int | None = None,
    seed: int = 0,
) -> BootstrapInterval:
    """Percentile confidence interval from a moving-block bootstrap (Künsch 1989)."""
    series = [float(v) for v in values]
    n = len(series)
    if not 0.0 < level < 1.0:
        raise ValueError("level must be in (0, 1)")
    if n_resamples < 1:
        raise ValueError("n_resamples must be at least 1")
    size = _block_size(n, block_size)
    estimate = float(statistic(series))
    starts = range(0, n - size + 1)
    if not starts:
        raise ValueError("block_size is larger than the series")
    rng = random.Random(seed)
    samples: list[float] = []
    needed = math.ceil(n / size)
    for _ in range(n_resamples):
        drawn: list[float] = []
        for _block in range(needed):
            start = rng.choice(starts)
            drawn.extend(series[start : start + size])
        samples.append(float(statistic(drawn[:n])))
    samples.sort()
    tail = (1.0 - level) / 2.0
    lo_index = min(n_resamples - 1, max(0, int(math.floor(tail * n_resamples))))
    hi_index = min(n_resamples - 1, max(0, int(math.ceil((1.0 - tail) * n_resamples) - 1)))
    return BootstrapInterval(
        estimate=estimate,
        low=samples[lo_index],
        high=samples[hi_index],
        level=level,
        n_resamples=n_resamples,
        block_size=size,
    )


def _optional_float(value: Any) -> float | None:
    return None if value is None else float(value)


def _parse_period(item: PeriodReturn | Mapping[str, Any]) -> PeriodReturn:
    if isinstance(item, PeriodReturn):
        return item
    return PeriodReturn(
        period=str(item["period"]),
        gross_return=float(item["gross_return"]),
        turnover=float(item["turnover"]),
        reference_return=_optional_float(item.get("reference_return")),
        reference_scale=_optional_float(item.get("reference_scale")),
    )


def _reference_legs(
    parsed: Sequence[PeriodReturn], series: SeriesKind
) -> tuple[tuple[float, ...], tuple[float, ...]]:
    """The reference returns and the scales applied; refused when a needed field is missing,
    not finite, or the reference leg or the scale is identically zero."""
    references: list[float] = []
    scales: list[float] = []
    for item in parsed:
        reference = item.reference_return
        if reference is None or not math.isfinite(reference):
            raise ScoringRefused(
                SCORE_SERIES_INCOMPLETE,
                f"period {item.period!r} has no finite reference_return",
            )
        if series == "reference_unit_scale":
            scale = 1.0
        else:
            scale = item.reference_scale
            if scale is None or not math.isfinite(scale):
                raise ScoringRefused(
                    SCORE_SERIES_INCOMPLETE,
                    f"period {item.period!r} has no finite reference_scale",
                )
        references.append(float(reference))
        scales.append(float(scale))
    if all(value == 0.0 for value in references):
        raise ScoringRefused(SCORE_SERIES_INCOMPLETE, "the reference leg is empty (all zero)")
    if all(value == 0.0 for value in scales):
        # An all-zero scale would make the reference-adjusted score the absolute score.
        raise ScoringRefused(SCORE_SERIES_INCOMPLETE, "the reference scale is empty (all zero)")
    return tuple(references), tuple(scales)


def score_period_returns(
    periods: Sequence[PeriodReturn | Mapping[str, Any]],
    *,
    cost_model: CostModel,
    evidence_class: EvidenceClass = "replay",
    n_trials: int | None = None,
    role: Literal["gate", "diagnostic"] = "gate",
    level: float = 0.95,
    n_resamples: int = 1000,
    block_size: int | None = None,
    seed: int = 0,
    kill_threshold: float = NO_EDGE_NET_SHARPE,
    periods_per_year: int = DEFAULT_PERIODS_PER_YEAR,
    series: SeriesKind = "absolute",
    criteria: Sequence[tuple[StatisticCriterion, Sequence[float]]] = (),
) -> ScoreResult:
    """Score a series of period gross returns under an explicit turn-cost model.

    ``net_sharpe``, ``gross_sharpe``, the interval and the kill rule are on the annualised scale
    (``sqrt(periods_per_year)`` times the per-period ratio).

    ``series`` picks the scored gross: ``absolute`` (the gross return; reference fields are
    ignored), ``reference_adjusted`` (``gross_return - reference_scale * reference_return``) or
    ``reference_unit_scale`` (scale 1). Cost is charged on turnover only, never on the
    reference leg.

    ``criteria`` pairs each statistic criterion with its per-period values (one per period, in
    the periods' order). Each is bootstrapped with this call's ``n_resamples`` and ``seed``;
    names must be unique."""
    if series not in SERIES_KINDS:
        raise ValueError(f"series must be one of {SERIES_KINDS}")
    if evidence_class not in EVIDENCE_CLASSES:
        raise ValueError(f"evidence_class must be one of {EVIDENCE_CLASSES}")
    if not isinstance(periods_per_year, int) or isinstance(periods_per_year, bool):
        raise ValueError("periods_per_year must be an integer")
    if periods_per_year < 1:
        raise ValueError("periods_per_year must be at least 1")
    scale = math.sqrt(periods_per_year)

    def annualised(values: Sequence[float]) -> float:
        return _sharpe(values) * scale

    parsed = [_parse_period(item) for item in periods]
    if len(parsed) < 2:
        raise ValueError("scoring needs at least two periods")
    book = tuple(item.gross_return for item in parsed)
    references: tuple[float, ...] = ()
    scales: tuple[float, ...] = ()
    if series == "absolute":
        gross = book
    else:
        references, scales = _reference_legs(parsed, series)
        gross = tuple(
            value - scale * reference
            for value, scale, reference in zip(book, scales, references, strict=True)
        )
    turns = tuple(item.turnover for item in parsed)
    net = tuple(
        cost_model.net_return(value, item.turnover)
        for value, item in zip(gross, parsed, strict=True)
    )
    net_sharpe = annualised(net)
    gross_sharpe = annualised(gross)
    interval = moving_block_bootstrap_interval(
        net,
        statistic=annualised,
        level=level,
        n_resamples=n_resamples,
        block_size=block_size,
        seed=seed,
    )
    fired = kill_nonpositive_net_sharpe(net_sharpe, threshold=kill_threshold)
    deflated = None
    if n_trials is not None:
        deflated = deflated_sharpe_ratio(net, n_trials=n_trials)
    criterion_results: list[CriterionResult] = []
    seen: set[str] = set()
    for pair in criteria:
        criterion, values = pair
        if not isinstance(criterion, StatisticCriterion):
            raise ValueError("each criterion must be a StatisticCriterion")
        if criterion.name in seen:
            raise ValueError(f"criterion {criterion.name!r} is given twice")
        seen.add(criterion.name)
        values = list(values)
        if len(values) != len(parsed):
            raise ValueError(
                f"criterion {criterion.name!r} has {len(values)} values for {len(parsed)} periods"
            )
        criterion_results.append(
            evaluate_criterion(values, criterion, n_resamples=n_resamples, seed=seed)
        )
    return ScoreResult(
        evidence_class=evidence_class,
        cost_model=cost_model,
        periods=tuple(item.period for item in parsed),
        gross_returns=gross,
        net_returns=net,
        turnovers=turns,
        net_sharpe=net_sharpe,
        gross_sharpe=gross_sharpe,
        mean_net=sum(net) / len(net),
        interval=interval,
        kill=KillDecision(
            fired=fired,
            rule="net_sharpe_at_cost_le_threshold",
            net_sharpe=net_sharpe,
            threshold=kill_threshold,
            cost_bps=cost_model.bps_per_turn,
        ),
        deflated=deflated,
        role=role,
        periods_per_year=periods_per_year,
        series=series,
        book_gross_returns=() if series == "absolute" else book,
        reference_returns=references,
        reference_scales=scales,
        criteria=tuple(criterion_results),
    )


def pool_results(results: Sequence[ScoreResult]) -> tuple[ScoreResult, ...]:
    """Accept a homogeneous evidence class only; mixing live/replay/revised is refused."""
    if not results:
        raise ValueError("no results to pool")
    classes = {item.evidence_class for item in results}
    if len(classes) != 1:
        raise ScoringRefused(
            MIXED_EVIDENCE,
            "results tagged live, replay or revised cannot be pooled with each other",
        )
    return tuple(results)


# -- portfolio helper and honesty templates ---------------------------------------------------


@dataclass(frozen=True)
class NameObservation:
    """One name in one period, with a score, a realized gross return, and a weight."""

    name: str
    score: float
    realized_return: float
    weight: float = 1.0


def long_top_half(observations: Sequence[NameObservation]) -> dict[str, float]:
    """Equal-weight the names with a score at or above the median (a generic long book)."""
    if not observations:
        return {}
    ordered = sorted(observations, key=lambda item: item.score, reverse=True)
    cut = max(1, (len(ordered) + 1) // 2)
    chosen = ordered[:cut]
    share = 1.0 / len(chosen)
    return {item.name: share for item in chosen}


def period_from_positions(
    period: str,
    observations: Sequence[NameObservation],
    previous: Mapping[str, float] | None,
    *,
    positions: Mapping[str, float] | None = None,
) -> tuple[PeriodReturn, dict[str, float]]:
    """Gross return of a book and one-way turnover against the previous book."""
    book = dict(positions) if positions is not None else long_top_half(observations)
    realized = {item.name: item.realized_return for item in observations}
    gross = sum(book.get(name, 0.0) * realized.get(name, 0.0) for name in book)
    previous_book = {} if previous is None else dict(previous)
    names = set(book) | set(previous_book)
    turnover = 0.5 * sum(abs(book.get(name, 0.0) - previous_book.get(name, 0.0)) for name in names)
    return PeriodReturn(period=period, gross_return=gross, turnover=turnover), book


def score_from_panels(
    panels: Sequence[tuple[str, Sequence[NameObservation]]],
    *,
    cost_model: CostModel,
    evidence_class: EvidenceClass = "replay",
    selector=long_top_half,
    n_trials: int | None = None,
    role: Literal["gate", "diagnostic"] = "gate",
    seed: int = 0,
    n_resamples: int = 1000,
    kill_threshold: float = NO_EDGE_NET_SHARPE,
    periods_per_year: int = DEFAULT_PERIODS_PER_YEAR,
) -> ScoreResult:
    """Score a sequence of name-level panels with a selector and the cost model."""
    periods: list[PeriodReturn] = []
    previous: dict[str, float] | None = None
    for period, observations in panels:
        positions = selector(observations)
        item, previous = period_from_positions(period, observations, previous, positions=positions)
        periods.append(item)
    return score_period_returns(
        periods,
        cost_model=cost_model,
        evidence_class=evidence_class,
        n_trials=n_trials,
        role=role,
        seed=seed,
        n_resamples=n_resamples,
        kill_threshold=kill_threshold,
        periods_per_year=periods_per_year,
    )


def _day(index: int) -> str:
    # A synthetic calendar that only needs unique, sortable period keys.
    year = 2020 + (index // 252)
    day = index % 252
    month = day // 21 + 1
    dom = day % 21 + 1
    return f"{year:04d}-{month:02d}-{dom:02d}"


def planted_signal_panel(
    *,
    n_periods: int = 252,
    n_names: int = 40,
    noise: float = 0.01,
    seed: int = 1,
) -> list[tuple[str, list[NameObservation]]]:
    """A feature that is a noisy copy of the next-period return (a real edge)."""
    rng = random.Random(seed)
    panels: list[tuple[str, list[NameObservation]]] = []
    for index in range(n_periods):
        rows: list[NameObservation] = []
        for name_i in range(n_names):
            realized = rng.gauss(0.0, 0.01)
            score = realized + rng.gauss(0.0, noise)
            rows.append(
                NameObservation(
                    name=f"N{name_i:03d}",
                    score=score,
                    realized_return=realized,
                )
            )
        panels.append((_day(index), rows))
    return panels


def random_label_panel(
    *,
    n_periods: int = 252,
    n_names: int = 40,
    seed: int = 2,
) -> list[tuple[str, list[NameObservation]]]:
    """Scores independent of realized returns (a null; no edge to find)."""
    rng = random.Random(seed)
    panels: list[tuple[str, list[NameObservation]]] = []
    for index in range(n_periods):
        rows: list[NameObservation] = []
        for name_i in range(n_names):
            rows.append(
                NameObservation(
                    name=f"N{name_i:03d}",
                    score=rng.gauss(0.0, 1.0),
                    realized_return=rng.gauss(0.0, 0.01),
                )
            )
        panels.append((_day(index), rows))
    return panels


def trivial_rule_selector(_observations: Sequence[NameObservation]) -> dict[str, float]:
    """Equal-weight every name (a no-skill rule)."""
    if not _observations:
        return {}
    share = 1.0 / len(_observations)
    return {item.name: share for item in _observations}


def honesty_battery(
    *,
    cost_model: CostModel,
    n_periods: int = 252,
    n_names: int = 40,
    seed: int = 11,
    n_resamples: int = 400,
    kill_threshold: float = NO_EDGE_NET_SHARPE,
    periods_per_year: int = DEFAULT_PERIODS_PER_YEAR,
) -> dict[str, ScoreResult]:
    """Run planted-signal, random-label and trivial-rule checks under the same cost model,
    kill threshold and annualisation as a real score. The panels are synthetic, so every result
    is tagged ``replay``, never ``live``."""
    common = {
        "cost_model": cost_model,
        "evidence_class": "replay",
        "role": "diagnostic",
        "n_resamples": n_resamples,
        "kill_threshold": kill_threshold,
        "periods_per_year": periods_per_year,
    }
    planted = score_from_panels(
        planted_signal_panel(n_periods=n_periods, n_names=n_names, seed=seed),
        seed=seed,
        **common,
    )
    null = score_from_panels(
        random_label_panel(n_periods=n_periods, n_names=n_names, seed=seed + 1),
        seed=seed + 1,
        **common,
    )
    trivial = score_from_panels(
        random_label_panel(n_periods=n_periods, n_names=n_names, seed=seed + 2),
        selector=trivial_rule_selector,
        seed=seed + 2,
        **common,
    )
    return {"planted": planted, "random_label": null, "trivial_rule": trivial}


HONESTY_FAILED = "honesty_battery_failed"


def honesty_problems(battery: Mapping[str, ScoreResult]) -> list[str]:
    """What a battery shows wrong: the planted edge not recovered, or an edge claimed on a null."""
    problems: list[str] = []
    if not battery["planted"].detects_edge:
        problems.append("the planted signal was not recovered under these terms")
    if battery["random_label"].detects_edge:
        problems.append("an edge was claimed on random labels")
    if battery["trivial_rule"].detects_edge:
        problems.append("an edge was claimed for a no-skill rule")
    return problems


@lru_cache(maxsize=64)
def honesty_check(
    bps_per_turn: float, kill_threshold: float, periods_per_year: int
) -> tuple[str, ...]:
    """Run the battery under a plan's scoring terms (deterministic, cached); the problems found,
    empty when the harness recovers the planted signal and invents nothing on the nulls."""
    battery = honesty_battery(
        cost_model=CostModel(bps_per_turn=bps_per_turn),
        kill_threshold=kill_threshold,
        periods_per_year=periods_per_year,
    )
    return tuple(honesty_problems(battery))
