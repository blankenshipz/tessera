"""Honest scoring harness for confirmatory research (ADR 0201).

Domain-neutral: a caller supplies period returns and turnover, a cost model
in basis points per turn, and an evidence class. Trading's published
convention is 10 bps one-way and a kill rule of net Sharpe at that cost
<= 0 (the LightGBM baseline rule). This module does not ship a LightGBM
model or any strategy values.

Results are tagged ``live``, ``replay`` (an as-of cut of dated rows) or
``revised`` (later-corrected data). Evidence classes are never pooled.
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
from typing import Any, Literal, Protocol

from tessera_stats.sharpe import (
    DeflatedSharpeResult,
    deflated_sharpe_ratio,
    moments_from_returns,
)

EvidenceClass = Literal["live", "replay", "revised"]
EVIDENCE_CLASSES = ("live", "replay", "revised")

# Trading vocabulary (textbook defaults; fine to publish). The kill rule is
# applied to a series already netted at this cost, typically the LightGBM
# baseline walk-forward.
TRADING_TURN_COST_BPS = 10.0
TRADING_KILL_NET_SHARPE = 0.0

MIXED_EVIDENCE = "mixed_evidence_class"


class ScoringRefused(ValueError):  # noqa: N818 - condition name
    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True)
class CostModel:
    """Cost in basis points charged on each unit of turnover (one 'turn')."""

    bps_per_turn: float

    def __post_init__(self) -> None:
        if not math.isfinite(self.bps_per_turn) or self.bps_per_turn < 0.0:
            raise ValueError("bps_per_turn must be a finite number >= 0")

    def cost(self, turnover: float) -> float:
        return float(turnover) * (self.bps_per_turn / 10_000.0)

    def net_return(self, gross_return: float, turnover: float) -> float:
        return float(gross_return) - self.cost(turnover)


TRADING_BASELINE_COST = CostModel(bps_per_turn=TRADING_TURN_COST_BPS)


def kill_nonpositive_net_sharpe(
    net_sharpe: float, *, threshold: float = TRADING_KILL_NET_SHARPE
) -> bool:
    """True when the kill rule fires (net Sharpe at the pre-registered cost <= threshold)."""
    if not math.isfinite(net_sharpe):
        return True
    return net_sharpe <= threshold


@dataclass(frozen=True)
class PeriodReturn:
    """One period's gross return and the fraction of the book that turned."""

    period: str
    gross_return: float
    turnover: float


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

    @property
    def ci_excludes_zero(self) -> bool:
        return self.interval.low > 0.0 or self.interval.high < 0.0

    @property
    def detects_edge(self) -> bool:
        """A gate-style claim: net Sharpe above the kill threshold and the CI above 0."""
        return (not self.kill.fired) and self.interval.low > 0.0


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
        if current is None or row.release > current.release or (
            row.release == current.release and row.known_at > current.known_at
        ):
            best[row.key] = row
    kept = [row for row in best.values() if not row.retracted]
    kept.sort(key=lambda row: (row.event_time, row.entity, row.field, row.dimension))
    return kept


def cut_as_of(
    rows: Sequence[PlainDatedRow | Mapping[str, Any]], as_of: str
) -> list[PlainDatedRow]:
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
    def from_rows(
        cls, rows: Sequence[PlainDatedRow | Mapping[str, Any]]
    ) -> MemoryDatedRows:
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


def score_period_returns(
    periods: Sequence[PeriodReturn | Mapping[str, Any]],
    *,
    cost_model: CostModel = TRADING_BASELINE_COST,
    evidence_class: EvidenceClass = "live",
    n_trials: int | None = None,
    role: Literal["gate", "diagnostic"] = "gate",
    level: float = 0.95,
    n_resamples: int = 1000,
    block_size: int | None = None,
    seed: int = 0,
    kill_threshold: float = TRADING_KILL_NET_SHARPE,
) -> ScoreResult:
    """Score a series of period gross returns under an explicit turn-cost model."""
    if evidence_class not in EVIDENCE_CLASSES:
        raise ValueError(f"evidence_class must be one of {EVIDENCE_CLASSES}")
    parsed: list[PeriodReturn] = []
    for item in periods:
        if isinstance(item, PeriodReturn):
            parsed.append(item)
        else:
            parsed.append(
                PeriodReturn(
                    period=str(item["period"]),
                    gross_return=float(item["gross_return"]),
                    turnover=float(item["turnover"]),
                )
            )
    if len(parsed) < 2:
        raise ValueError("scoring needs at least two periods")
    gross = tuple(item.gross_return for item in parsed)
    turns = tuple(item.turnover for item in parsed)
    net = tuple(cost_model.net_return(item.gross_return, item.turnover) for item in parsed)
    net_sharpe = _sharpe(net)
    gross_sharpe = _sharpe(gross)
    interval = moving_block_bootstrap_interval(
        net,
        statistic=_sharpe,
        level=level,
        n_resamples=n_resamples,
        block_size=block_size,
        seed=seed,
    )
    fired = kill_nonpositive_net_sharpe(net_sharpe, threshold=kill_threshold)
    deflated = None
    if n_trials is not None:
        deflated = deflated_sharpe_ratio(net, n_trials=n_trials)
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
    cost_model: CostModel = TRADING_BASELINE_COST,
    evidence_class: EvidenceClass = "live",
    selector=long_top_half,
    n_trials: int | None = None,
    role: Literal["gate", "diagnostic"] = "gate",
    seed: int = 0,
    n_resamples: int = 1000,
) -> ScoreResult:
    """Score a sequence of name-level panels with a selector and the cost model."""
    periods: list[PeriodReturn] = []
    previous: dict[str, float] | None = None
    for period, observations in panels:
        positions = selector(observations)
        item, previous = period_from_positions(
            period, observations, previous, positions=positions
        )
        periods.append(item)
    return score_period_returns(
        periods,
        cost_model=cost_model,
        evidence_class=evidence_class,
        n_trials=n_trials,
        role=role,
        seed=seed,
        n_resamples=n_resamples,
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
    cost_model: CostModel = TRADING_BASELINE_COST,
    n_periods: int = 252,
    n_names: int = 40,
    seed: int = 11,
    n_resamples: int = 400,
) -> dict[str, ScoreResult]:
    """Run planted-signal, random-label and trivial-rule checks under the same cost model."""
    planted = score_from_panels(
        planted_signal_panel(n_periods=n_periods, n_names=n_names, seed=seed),
        cost_model=cost_model,
        evidence_class="live",
        role="diagnostic",
        seed=seed,
        n_resamples=n_resamples,
    )
    null = score_from_panels(
        random_label_panel(n_periods=n_periods, n_names=n_names, seed=seed + 1),
        cost_model=cost_model,
        evidence_class="live",
        role="diagnostic",
        seed=seed + 1,
        n_resamples=n_resamples,
    )
    trivial = score_from_panels(
        random_label_panel(n_periods=n_periods, n_names=n_names, seed=seed + 2),
        cost_model=cost_model,
        evidence_class="live",
        selector=trivial_rule_selector,
        role="diagnostic",
        seed=seed + 2,
        n_resamples=n_resamples,
    )
    return {"planted": planted, "random_label": null, "trivial_rule": trivial}
