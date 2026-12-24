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
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Literal, Protocol

from tessera_stats.diebold_mariano import diebold_mariano
from tessera_stats.sequential import evaluate_planned_test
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
SCORE_INPUT_INVALID = "score_input_invalid"
SCORE_TURNOVER_CONVENTION_MISMATCH = "score_turnover_convention_mismatch"
SCORE_COST_BUCKETS_INCONSISTENT = "score_cost_buckets_inconsistent"
SCORE_SLICE_NOT_SPENT = "score_slice_not_spent"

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
SPENDING_RULES = ("pocock", "obrien_fleming")

# Turnover charged per unit of traded weight (buys plus sells), by convention. Core keeps its
# own table: it never imports a research module.
TURNOVER_FACTORS = {"half_sum": 0.5, "sum_abs": 1.0}
# Relative tolerance of the per-period leg checks, on ``max(1, buys + sells)``.
LEG_TOLERANCE = 1e-9
BPS_PER_UNIT = 10_000.0
# The bound evidence series ``scoring.capacity`` reads.
PARTICIPATION_SERIES = "max_participation"
StressRequirement = Literal["not_killed", "detects_edge", "report"]
STRESS_REQUIREMENTS = ("not_killed", "detects_edge", "report")

# The rules a ``KillEntry`` names (the net-Sharpe rule and the criteria keep their own shape).
KILL_DSR = "dsr_below_min_probability"
KILL_STRESS_KILLED = "stress_killed"
KILL_STRESS_NO_EDGE = "stress_edge_not_detected"
KILL_CAPACITY = "capacity_breach_fraction_above_max"
KILL_CONCENTRATION_NET = "concentration_net_not_positive"
KILL_CONCENTRATION_SHARE = "concentration_share_above_max"
KILL_CONCENTRATION_GROUPS = "concentration_too_few_positive_groups"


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
class PlannedTestCriterion:
    """A plan-declared group-sequential test that the series ``name`` plus ``margin`` has a mean
    above zero, at the alpha of the error-budget slice ``alpha_slice``."""

    name: str
    alpha_slice: str
    look_sizes: tuple[int, ...]
    spending: str
    margin: float = 0.0
    hac_lags: int | None = None
    statistic: str = "planned_test"

    def __post_init__(self) -> None:
        sizes = self.look_sizes
        if not sizes or any(type(n) is not int or n < 1 for n in sizes):
            raise ValueError("look_sizes must be positive integers")
        if any(later <= earlier for earlier, later in zip(sizes, sizes[1:], strict=False)):
            raise ValueError("look_sizes must be strictly increasing")
        if self.spending not in SPENDING_RULES:
            raise ValueError(f"spending must be one of {SPENDING_RULES}")
        if not math.isfinite(self.margin):
            raise ValueError("margin must be a finite number")
        if self.hac_lags is not None and (type(self.hac_lags) is not int or self.hac_lags < 0):
            raise ValueError("hac_lags must be null or an integer >= 0")

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "statistic": self.statistic,
            "alpha_slice": self.alpha_slice,
            "look_sizes": list(self.look_sizes),
            "spending": self.spending,
            "margin": float(self.margin),
        }
        if self.hac_lags is not None:
            out["hac_lags"] = self.hac_lags
        return out


@dataclass(frozen=True)
class DieboldMarianoCriterion:
    """A plan-declared test that the loss series ``name`` is below the loss series ``loss_b``,
    at the alpha of the error-budget slice ``alpha_slice``."""

    name: str
    loss_b: str
    horizon: int
    alpha_slice: str
    statistic: str = "diebold_mariano"

    def __post_init__(self) -> None:
        if self.loss_b == self.name:
            raise ValueError("loss_b must be a different series from name")
        if type(self.horizon) is not int or self.horizon < 1:
            raise ValueError("horizon must be an integer >= 1")

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "statistic": self.statistic,
            "loss_b": self.loss_b,
            "horizon": self.horizon,
            "alpha_slice": self.alpha_slice,
        }


SliceCriterion = PlannedTestCriterion | DieboldMarianoCriterion
GateCriterion = StatisticCriterion | SliceCriterion


@dataclass(frozen=True)
class SliceCriterionResult:
    """The outcome of a criterion that spends an error-budget slice. ``fired`` means the test
    did not reject, so the gate is killed; ``report`` is the test's own numbers."""

    criterion: SliceCriterion
    alpha: float
    fired: bool
    report: Mapping[str, Any]

    @property
    def name(self) -> str:
        return self.criterion.name

    @property
    def statistic(self) -> str:
        return self.criterion.statistic

    def as_dict(self) -> dict[str, Any]:
        return {
            **self.criterion.as_dict(),
            "alpha": self.alpha,
            **self.report,
            "fired": self.fired,
        }


@dataclass(frozen=True)
class CostBucket:
    id: str
    bps_per_side: float


@dataclass(frozen=True)
class CostContract:
    """What the plan's ``bps_per_turn`` means (``scoring.cost``). The scored cost stays
    ``turnover * bps_per_turn``; the buckets and multipliers serve ``scoring.stress`` only."""

    quoted_bps: float
    basis: str
    convention: str
    turnover_basis: str
    buys: str
    sells: str
    buckets: tuple[CostBucket, ...] = ()
    period_multipliers: tuple[tuple[str, float], ...] = ()

    def bucket_legs(self, bucket_id: str) -> tuple[str, str]:
        """The evidence series names of one bucket's buys and sells."""
        return f"{self.buys}__{bucket_id}", f"{self.sells}__{bucket_id}"

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "quoted_bps": self.quoted_bps,
            "basis": self.basis,
            "convention": self.convention,
            "turnover_basis": self.turnover_basis,
            "legs": {"buys": self.buys, "sells": self.sells},
        }
        if self.buckets:
            out["buckets"] = [
                {"id": item.id, "bps_per_side": item.bps_per_side} for item in self.buckets
            ]
        if self.period_multipliers:
            out["period_multipliers"] = dict(self.period_multipliers)
        return out


@dataclass(frozen=True)
class StressTerm:
    """One ``scoring.stress`` entry; an unset multiplier is 1."""

    label: str
    required: StressRequirement
    all_multiplier: float | None = None
    bucket_multiplier: tuple[tuple[str, float], ...] = ()

    def multiplier(self, bucket_id: str | None) -> float:
        every = 1.0 if self.all_multiplier is None else self.all_multiplier
        return every * dict(self.bucket_multiplier).get(bucket_id or "", 1.0)

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"label": self.label, "required": self.required}
        if self.all_multiplier is not None:
            out["all_multiplier"] = self.all_multiplier
        if self.bucket_multiplier:
            out["bucket_multiplier"] = dict(self.bucket_multiplier)
        return out


@dataclass(frozen=True)
class CapacityTerm:
    """``scoring.capacity``: killed when more than ``breach_fraction_max`` of the periods have a
    ``max_participation`` above ``max_participation_rate``."""

    min_capital_usd: float
    max_participation_rate: float
    adv_sessions: int
    breach_fraction_max: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "min_capital_usd": self.min_capital_usd,
            "max_participation_rate": self.max_participation_rate,
            "adv_sessions": self.adv_sessions,
            "breach_fraction_max": self.breach_fraction_max,
        }


@dataclass(frozen=True)
class ConcentrationTerm:
    """``scoring.concentration``: killed when the net comes from too few calendar years."""

    max_share: float
    min_positive_groups: int
    group: str = "calendar_year"

    def as_dict(self) -> dict[str, Any]:
        return {
            "group": self.group,
            "max_share": self.max_share,
            "min_positive_groups": self.min_positive_groups,
        }


@dataclass(frozen=True)
class GateTerms:
    """The plan's optional gate terms beside the criteria. All unset means none applies."""

    cost: CostContract | None = None
    stress: tuple[StressTerm, ...] = ()
    capacity: CapacityTerm | None = None
    min_dsr_probability: float | None = None
    concentration: ConcentrationTerm | None = None

    @property
    def can_kill(self) -> bool:
        """Whether a term here may add a ``KillEntry`` (the cost contract alone does not)."""
        return bool(
            self.stress
            or self.capacity is not None
            or self.min_dsr_probability is not None
            or self.concentration is not None
        )

    def series_names(self) -> tuple[str, ...]:
        """The evidence series these terms read, in order. The per-bucket legs are needed only
        when a stress scenario prices the buckets."""
        names: list[str] = []
        if self.cost is not None:
            names += [self.cost.buys, self.cost.sells]
            if self.stress:
                for bucket in self.cost.buckets:
                    names += self.cost.bucket_legs(bucket.id)
        if self.capacity is not None:
            names.append(PARTICIPATION_SERIES)
        return tuple(names)

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.cost is not None:
            out["cost"] = self.cost.as_dict()
        if self.stress:
            out["stress"] = [item.as_dict() for item in self.stress]
        if self.capacity is not None:
            out["capacity"] = self.capacity.as_dict()
        if self.min_dsr_probability is not None:
            out["min_dsr_probability"] = self.min_dsr_probability
        if self.concentration is not None:
            out["concentration"] = self.concentration.as_dict()
        return out


NO_GATE_TERMS = GateTerms()


@dataclass(frozen=True)
class KillEntry:
    """A plan gate term that fired. ``label`` names the stress scenario, when it is one."""

    rule: str
    observed: float
    threshold: float
    label: str | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "rule": self.rule,
            "observed": self.observed,
            "threshold": self.threshold,
        }
        if self.label is not None:
            out["label"] = self.label
        return out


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


def _invalid_input(detail: str) -> ScoringRefused:
    return ScoringRefused(SCORE_INPUT_INVALID, detail)


def _is_constant(values: Sequence[float], scale: float) -> bool:
    """Whether ``values`` vary by no more than rounding error on numbers of size ``scale``. The
    exact variance of such a series can be a tiny non-zero number, which would turn "no
    information" into an enormous test statistic."""
    return max(values) - min(values) <= 1e-12 * scale


def evaluate_slice_criterion(
    values: Sequence[float],
    criterion: SliceCriterion,
    *,
    alpha: float,
    loss_b: Sequence[float] | None = None,
) -> SliceCriterionResult:
    """Run a criterion that spends an error-budget slice at ``alpha``.

    A planned test kills unless its decision is ``reject``: a test whose looks are not all in
    (``continue``) has shown nothing yet. A Diebold-Mariano test kills when its p-value is
    above ``alpha``. Input the statistic is not defined on is ``score_input_invalid``."""
    try:
        if isinstance(criterion, PlannedTestCriterion):
            fired, report = _planned_test(values, criterion, alpha)
        else:
            fired, report = _loss_test(values, criterion, alpha, loss_b)
    except ScoringRefused:
        raise
    except (ValueError, ArithmeticError, RuntimeError) as error:
        raise _invalid_input(f"criterion {criterion.name!r}: {error}") from None
    return SliceCriterionResult(criterion=criterion, alpha=float(alpha), fired=fired, report=report)


def _planned_test(
    values: Sequence[float], criterion: PlannedTestCriterion, alpha: float
) -> tuple[bool, dict[str, Any]]:
    first = values[: criterion.look_sizes[0]]
    if _is_constant(first, max(abs(criterion.margin), *(abs(x) for x in first))):
        raise _invalid_input(f"criterion {criterion.name!r}: the series is constant")
    tested = evaluate_planned_test(
        [x + criterion.margin for x in values],
        look_sizes=criterion.look_sizes,
        alpha=alpha,
        spending=criterion.spending,
        alternative="greater",
        hac_lags=criterion.hac_lags,
    )
    looks = [
        {
            "look": item.look,
            "n": item.n,
            "mean": item.mean,
            "standard_error": item.standard_error,
            "z": item.z,
            "bound": item.bound,
            "crossed": item.crossed,
        }
        for item in tested.looks
    ]
    return tested.decision != "reject", {"decision": tested.decision, "looks": looks}


def _loss_test(
    loss_a: Sequence[float],
    criterion: DieboldMarianoCriterion,
    alpha: float,
    loss_b: Sequence[float] | None,
) -> tuple[bool, dict[str, Any]]:
    if loss_b is None or len(loss_b) != len(loss_a):
        raise _invalid_input(
            f"criterion {criterion.name!r} needs one {criterion.loss_b!r} value per period"
        )
    differences = [a - b for a, b in zip(loss_a, loss_b, strict=True)]
    if _is_constant(differences, max(abs(x) for x in (*loss_a, *loss_b))):
        raise _invalid_input(f"criterion {criterion.name!r}: the loss difference is constant")
    tested = diebold_mariano(loss_a, loss_b, horizon=criterion.horizon, alternative="less")
    return not tested.p_value <= alpha, {
        "n": tested.n,
        "mean_differential": tested.mean_differential,
        "standard_error": tested.standard_error,
        "statistic_value": tested.statistic,
        "p_value": tested.p_value,
    }


# A period key's calendar year: YYYY, YYYYMM or YYYYMMDD, alone or before a separator. A bare
# five-digit counter is not a year, and neither is a counter such as 100001: the year must be in
# ``_YEAR_RANGE``.
_PERIOD_YEAR = re.compile(r"([0-9]{4})(?:[0-9]{2}){0,2}(?![0-9])")
_YEAR_RANGE = (1800, 2199)


def period_year(period: str) -> str:
    """The calendar year a period key starts with, else ``score_input_invalid``."""
    found = _PERIOD_YEAR.match(period)
    if found is None or not _YEAR_RANGE[0] <= int(found.group(1)) <= _YEAR_RANGE[1]:
        raise _invalid_input(
            f"period {period!r} does not start with a four-digit year from {_YEAR_RANGE[0]} to "
            f"{_YEAR_RANGE[1]}"
        )
    return found.group(1)


def _non_negative(evidence: Mapping[str, Sequence[float]], name: str, n: int) -> list[float]:
    """The bound series ``name``: one finite, non-negative value per period."""
    values = evidence.get(name)
    if values is None or len(values) != n:
        raise _invalid_input(f"evidence series {name!r} does not have one value per period")
    for value in values:
        if (
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or not math.isfinite(value)
            or value < 0.0
        ):
            raise _invalid_input(f"evidence series {name!r} has a negative or non-finite value")
    return [float(value) for value in values]


def check_cost_legs(
    periods: Sequence[str],
    turnovers: Sequence[float],
    cost: CostContract,
    evidence: Mapping[str, Sequence[float]],
) -> tuple[list[float], list[float]]:
    """The buys and sells of each period, after checking that the scored turnover is the plan's
    convention of them (``score_turnover_convention_mismatch`` otherwise). Without this a
    half-sum cost charged on another turnover would be off by a factor of two unnoticed."""
    buys = _non_negative(evidence, cost.buys, len(periods))
    sells = _non_negative(evidence, cost.sells, len(periods))
    factor = TURNOVER_FACTORS[cost.convention]
    for period, turnover, bought, sold in zip(periods, turnovers, buys, sells, strict=True):
        traded = bought + sold
        # ``not <=`` so a NaN turnover is refused too.
        if not abs(turnover - factor * traded) <= LEG_TOLERANCE * max(1.0, traded):
            raise ScoringRefused(
                SCORE_TURNOVER_CONVENTION_MISMATCH,
                f"period {period!r} has turnover {turnover!r}, but {cost.convention} of its "
                f"buys and sells is {factor * traded!r}",
            )
    return buys, sells


def _traded_by_bucket(
    periods: Sequence[str],
    cost: CostContract,
    evidence: Mapping[str, Sequence[float]],
    buys: Sequence[float],
    sells: Sequence[float],
) -> list[tuple[str | None, float, list[float]]]:
    """``(bucket id, bps per side, traded weight per period)`` for each bucket, after checking
    that the bucket legs add up to the totals (``score_cost_buckets_inconsistent``). A contract
    without buckets is one unnamed bucket at the quoted cost per side."""
    if not cost.buckets:
        per_side = cost.quoted_bps / (2.0 if cost.basis == "round_trip" else 1.0)
        return [(None, per_side, [b + s for b, s in zip(buys, sells, strict=True)])]
    legs = [
        tuple(_non_negative(evidence, name, len(periods)) for name in cost.bucket_legs(item.id))
        for item in cost.buckets
    ]
    for side, (what, totals) in enumerate((("buys", buys), ("sells", sells))):
        for index, (period, total) in enumerate(zip(periods, totals, strict=True)):
            summed = math.fsum(leg[side][index] for leg in legs)
            if abs(summed - total) > LEG_TOLERANCE * max(1.0, total):
                raise ScoringRefused(
                    SCORE_COST_BUCKETS_INCONSISTENT,
                    f"period {period!r}: the bucket {what} add up to {summed!r}, not {total!r}",
                )
    return [
        (item.id, item.bps_per_side, [b + s for b, s in zip(*leg, strict=True)])
        for item, leg in zip(cost.buckets, legs, strict=True)
    ]


@dataclass(frozen=True)
class StressResult:
    """A stress scenario's own net score. ``killed`` is the net-Sharpe rule at the plan's kill
    threshold and ``detects_edge`` also needs the interval above zero, both on the stressed
    series alone; ``fired`` means the scenario misses what the plan requires of it."""

    term: StressTerm
    net_sharpe: float
    mean_net: float
    interval: BootstrapInterval
    killed: bool

    @property
    def detects_edge(self) -> bool:
        return not self.killed and self.interval.low > 0.0

    @property
    def fired(self) -> bool:
        if self.term.required == "not_killed":
            return self.killed
        return self.term.required == "detects_edge" and not self.detects_edge

    def as_dict(self) -> dict[str, Any]:
        return {
            **self.term.as_dict(),
            "net_sharpe": self.net_sharpe,
            "mean_net": self.mean_net,
            "interval": {
                "estimate": self.interval.estimate,
                "low": self.interval.low,
                "high": self.interval.high,
                "level": self.interval.level,
                "n_resamples": self.interval.n_resamples,
                "block_size": self.interval.block_size,
                "method": self.interval.method,
            },
            "killed": self.killed,
            "detects_edge": self.detects_edge,
            "fired": self.fired,
        }


def stressed_net_returns(
    periods: Sequence[str],
    gross: Sequence[float],
    traded: Sequence[tuple[str | None, float, Sequence[float]]],
    cost: CostContract,
    term: StressTerm,
) -> list[float]:
    """Each period's gross less its traded weight priced per bucket at ``bps_per_side`` times
    the year's multiplier times the scenario's."""
    by_year = dict(cost.period_multipliers)
    years = [by_year.get(period_year(p), 1.0) if by_year else 1.0 for p in periods]
    rates = [
        (bps * term.multiplier(bucket) / BPS_PER_UNIT, weights) for bucket, bps, weights in traded
    ]
    return [
        value - year * math.fsum(rate * weights[index] for rate, weights in rates)
        for index, (value, year) in enumerate(zip(gross, years, strict=True))
    ]


@dataclass(frozen=True)
class CapacityResult:
    term: CapacityTerm
    n_periods: int
    breached_periods: int
    highest_participation: float

    @property
    def breach_fraction(self) -> float:
        return self.breached_periods / self.n_periods

    @property
    def fired(self) -> bool:
        return self.breach_fraction > self.term.breach_fraction_max

    def as_dict(self) -> dict[str, Any]:
        return {
            **self.term.as_dict(),
            "breached_periods": self.breached_periods,
            "breach_fraction": self.breach_fraction,
            "highest_participation": self.highest_participation,
            "fired": self.fired,
        }


def evaluate_capacity(participation: Sequence[float], term: CapacityTerm) -> CapacityResult:
    """How many periods traded above the plan's participation rate."""
    return CapacityResult(
        term=term,
        n_periods=len(participation),
        breached_periods=sum(1 for x in participation if x > term.max_participation_rate),
        highest_participation=max(participation),
    )


@dataclass(frozen=True)
class ConcentrationResult:
    """The net return by calendar year. ``largest_share`` is the biggest year over the total,
    or ``None`` when the total is not positive (a share of a loss means nothing)."""

    term: ConcentrationTerm
    total_net: float
    groups: tuple[tuple[str, float], ...]
    largest_group: str
    largest_share: float | None
    positive_groups: int
    kills: tuple[KillEntry, ...]

    @property
    def fired(self) -> bool:
        return bool(self.kills)

    def as_dict(self) -> dict[str, Any]:
        return {
            **self.term.as_dict(),
            "total_net": self.total_net,
            "groups": [{"group": group, "net": net} for group, net in self.groups],
            "largest_group": self.largest_group,
            "largest_share": self.largest_share,
            "positive_groups": self.positive_groups,
            "fired": self.fired,
        }


def evaluate_concentration(
    periods: Sequence[str], net_returns: Sequence[float], term: ConcentrationTerm
) -> ConcentrationResult:
    """Kills when the total net is not positive, when one year supplies more than ``max_share``
    of it, or when fewer than ``min_positive_groups`` years are positive."""
    by_year: dict[str, list[float]] = {}
    for period, value in zip(periods, net_returns, strict=True):
        by_year.setdefault(period_year(period), []).append(value)
    groups = tuple((year, math.fsum(values)) for year, values in sorted(by_year.items()))
    total = math.fsum(net_returns)
    largest_group, largest = max(groups, key=lambda item: item[1])
    share = largest / total if total > 0.0 else None
    positive = sum(1 for _, value in groups if value > 0.0)
    kills: list[KillEntry] = []
    if share is None:
        kills.append(KillEntry(KILL_CONCENTRATION_NET, total, 0.0))
    elif share > term.max_share:
        kills.append(KillEntry(KILL_CONCENTRATION_SHARE, share, term.max_share))
    if positive < term.min_positive_groups:
        kills.append(
            KillEntry(KILL_CONCENTRATION_GROUPS, float(positive), float(term.min_positive_groups))
        )
    return ConcentrationResult(
        term=term,
        total_net=total,
        groups=groups,
        largest_group=largest_group,
        largest_share=share,
        positive_groups=positive,
        kills=tuple(kills),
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
    criteria: tuple[CriterionResult | SliceCriterionResult, ...] = ()
    # The plan's optional gate terms and what each found; all unset when the plan has none.
    terms: GateTerms = NO_GATE_TERMS
    stress: tuple[StressResult, ...] = ()
    capacity: CapacityResult | None = None
    concentration: ConcentrationResult | None = None
    kills: tuple[KillEntry, ...] = ()

    @property
    def ci_excludes_zero(self) -> bool:
        return self.interval.low > 0.0 or self.interval.high < 0.0

    @property
    def killed(self) -> bool:
        """The combined verdict: the net-Sharpe kill rule, any criterion or any gate term of
        the plan fired."""
        return self.kill.fired or any(item.fired for item in self.criteria) or bool(self.kills)

    @property
    def detects_edge(self) -> bool:
        """A gate-style claim: nothing killed it (not the net-Sharpe rule, a criterion or a
        gate term) and the CI is above 0."""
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
    criteria: Sequence[tuple[GateCriterion, Sequence[float]]] = (),
    terms: GateTerms = NO_GATE_TERMS,
    evidence: Mapping[str, Sequence[float]] | None = None,
    slice_alphas: Mapping[str, float] | None = None,
) -> ScoreResult:
    """Score a series of period gross returns under an explicit turn-cost model.

    ``net_sharpe``, ``gross_sharpe``, the interval and the kill rule are on the annualised scale
    (``sqrt(periods_per_year)`` times the per-period ratio).

    ``series`` picks the scored gross: ``absolute`` (the gross return; reference fields are
    ignored), ``reference_adjusted`` (``gross_return - reference_scale * reference_return``) or
    ``reference_unit_scale`` (scale 1). Cost is charged on turnover only, never on the
    reference leg.

    ``criteria`` pairs each statistic criterion with its per-period values (one per period, in
    the periods' order). A ``mean`` criterion is bootstrapped with this call's ``n_resamples``
    and ``seed``; a slice criterion is tested at ``slice_alphas[alpha_slice]``, the alpha its
    error-budget slice was spent at (``score_slice_not_spent`` without one). Names must be
    unique.

    ``terms`` are the plan's optional gate terms and ``evidence`` the per-period values of the
    series they name (``GateTerms.series_names``) and of each ``loss_b``. They never change the
    net returns: a term adds a ``KillEntry`` or refuses inconsistent input."""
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
    evidence = {} if evidence is None else evidence
    slice_alphas = {} if slice_alphas is None else slice_alphas
    criterion_results: list[CriterionResult | SliceCriterionResult] = []
    seen: set[str] = set()
    for pair in criteria:
        criterion, values = pair
        if not isinstance(criterion, GateCriterion):
            raise ValueError("each criterion must be a StatisticCriterion or a slice criterion")
        if criterion.name in seen:
            raise ValueError(f"criterion {criterion.name!r} is given twice")
        seen.add(criterion.name)
        values = list(values)
        if len(values) != len(parsed):
            raise ValueError(
                f"criterion {criterion.name!r} has {len(values)} values for {len(parsed)} periods"
            )
        if isinstance(criterion, StatisticCriterion):
            criterion_results.append(
                evaluate_criterion(values, criterion, n_resamples=n_resamples, seed=seed)
            )
            continue
        alpha = slice_alphas.get(criterion.alpha_slice)
        if alpha is None:
            raise ScoringRefused(
                SCORE_SLICE_NOT_SPENT,
                f"criterion {criterion.name!r} tests at slice {criterion.alpha_slice!r}, which "
                "was not spent for this run",
            )
        loss_b = (
            evidence.get(criterion.loss_b)
            if isinstance(criterion, DieboldMarianoCriterion)
            else None
        )
        criterion_results.append(
            evaluate_slice_criterion(values, criterion, alpha=alpha, loss_b=loss_b)
        )
    keys = tuple(item.period for item in parsed)
    kills: list[KillEntry] = []
    if terms.min_dsr_probability is not None:
        if deflated is None:
            raise ValueError("min_dsr_probability needs n_trials")
        # ``not >=`` so a NaN probability kills.
        if not deflated.dsr >= terms.min_dsr_probability:
            kills.append(KillEntry(KILL_DSR, deflated.dsr, terms.min_dsr_probability))
    stress: list[StressResult] = []
    if terms.stress and terms.cost is None:
        raise ValueError("a cost stress needs the cost contract")
    if terms.cost is not None:
        buys, sells = check_cost_legs(keys, turns, terms.cost, evidence)
        if terms.stress:
            traded = _traded_by_bucket(keys, terms.cost, evidence, buys, sells)
        for term in terms.stress:
            stressed = stressed_net_returns(keys, gross, traded, terms.cost, term)
            stressed_interval = moving_block_bootstrap_interval(
                stressed,
                statistic=annualised,
                level=level,
                n_resamples=n_resamples,
                block_size=block_size,
                seed=seed,
            )
            stressed_sharpe = stressed_interval.estimate
            outcome = StressResult(
                term=term,
                net_sharpe=stressed_sharpe,
                mean_net=math.fsum(stressed) / len(stressed),
                interval=stressed_interval,
                killed=kill_nonpositive_net_sharpe(stressed_sharpe, threshold=kill_threshold),
            )
            stress.append(outcome)
            if outcome.fired and outcome.killed:
                kills.append(
                    KillEntry(KILL_STRESS_KILLED, stressed_sharpe, kill_threshold, term.label)
                )
            elif outcome.fired:
                kills.append(KillEntry(KILL_STRESS_NO_EDGE, stressed_interval.low, 0.0, term.label))
    capacity = None
    if terms.capacity is not None:
        participation = _non_negative(evidence, PARTICIPATION_SERIES, len(keys))
        capacity = evaluate_capacity(participation, terms.capacity)
        if capacity.fired:
            kills.append(
                KillEntry(
                    KILL_CAPACITY, capacity.breach_fraction, terms.capacity.breach_fraction_max
                )
            )
    concentration = None
    if terms.concentration is not None:
        concentration = evaluate_concentration(keys, net, terms.concentration)
        kills.extend(concentration.kills)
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
        terms=terms,
        stress=tuple(stress),
        capacity=capacity,
        concentration=concentration,
        kills=tuple(kills),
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
