"""One approved plan per period, from forecasts, the book and the limits.

``Planner`` is the protocol; ``RankBufferPlanner`` is the only implementation. There is no way to
plan a period twice: a planner refuses a period it already planned or one not after its last, and
a book refuses a period not after its own. A new view waits for the next period; between plans
only the risk guard acts, and it only cuts.

``ApprovedPlan`` is plain data that other packages read by attribute, or as the mapping
``to_dict()`` gives, without importing this one.
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Protocol, runtime_checkable

from tessera_trading.turnover import TurnoverConvention

from ._canon import FrozenDict, digest, number, numbers, plain, session, symbols
from .band import DEFAULT_BAND_WEIGHT, BandResult, apply_band
from .constraints import BookLimits, ConstraintReport, enforce_limits, shape_to_limits
from .cost import flat_cost
from .envelope import (
    UNTRADABLE_REASONS,
    EnvelopeConfig,
    EnvelopeInputs,
    EnvelopeReport,
    LowOverlapResult,
    check_envelope,
    check_low_overlap,
    name_failures,
)
from .guard import FallbackMode, wind_down_weights
from .legs import LegNames, bucket_legs, leg_values, period_legs
from .rank_buffer import BookState, Decision, RankBufferConfig, decide
from .weights import (
    TurnoverBasis,
    check_turnover_basis,
    dollar_volume_weights,
    pre_trade_weights,
)


class IntraPeriodReplanRefused(ValueError):
    """The period already has a plan."""


@dataclass(frozen=True)
class PlannerConfig:
    """``cost_bps_per_side`` is the plan's quoted cost and has no default."""

    cost_bps_per_side: float
    rank_buffer: RankBufferConfig = field(default_factory=RankBufferConfig)
    band_weight: float = DEFAULT_BAND_WEIGHT
    turnover_basis: TurnoverBasis = "drifted_pre_trade"
    convention: TurnoverConvention = TurnoverConvention.HALF_SUM
    leg_names: LegNames = field(default_factory=LegNames)
    bucket_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        cost = number(self.cost_bps_per_side, "cost_bps_per_side", low=0.0)
        object.__setattr__(self, "cost_bps_per_side", cost)
        band = number(self.band_weight, "band_weight", low=0.0, high=1.0)
        object.__setattr__(self, "band_weight", band)
        check_turnover_basis(self.turnover_basis)
        object.__setattr__(self, "convention", TurnoverConvention(self.convention))
        object.__setattr__(self, "bucket_ids", tuple(self.bucket_ids))


@dataclass(frozen=True)
class MarketInputs:
    """What is known when the period is planned. ``returns`` are the held names' realized
    returns since the previous plan. ``delisted`` names have been paid out at their final
    return, so they turn into cash without a trade. ``covered`` defaults to the names with a
    positive dollar volume and a forecast, so a truncated forecast fails the envelope's coverage
    check."""

    dollar_volume: Mapping[str, float]
    returns: Mapping[str, float] = field(default_factory=FrozenDict)
    delisted: Iterable[str] = ()
    halted: Iterable[str] = ()
    open_corporate_actions: Iterable[str] = ()
    adv_usd: Mapping[str, float] = field(default_factory=FrozenDict)
    sectors: Mapping[str, str] | None = None
    buckets: Mapping[str, str] = field(default_factory=FrozenDict)
    universe: Iterable[str] = ()
    covered: Iterable[str] | None = None
    input_age_sessions: float | None = None
    market_volatility: float | None = None

    def __post_init__(self) -> None:
        for name, low in (("dollar_volume", 0.0), ("adv_usd", 0.0), ("returns", -1.0)):
            object.__setattr__(self, name, numbers(getattr(self, name), name, low=low))
        for name in ("delisted", "halted", "open_corporate_actions", "universe"):
            object.__setattr__(self, name, symbols(getattr(self, name), name))
        if self.covered is not None:
            object.__setattr__(self, "covered", symbols(self.covered, "covered"))
        object.__setattr__(self, "buckets", FrozenDict(self.buckets))
        if self.sectors is not None:
            object.__setattr__(self, "sectors", FrozenDict(self.sectors))


@dataclass(frozen=True)
class PlanningState:
    period: str
    book: BookState
    market: MarketInputs


@dataclass(frozen=True)
class CostModel:
    """The plan's quoted cost, in the shape a paper executor reads."""

    bps_per_side: float

    def to_dict(self) -> dict[str, float]:
        return {"bps_per_side": self.bps_per_side}


@dataclass(frozen=True)
class ApprovedPlan:
    """``previous_weights`` are the drifted weights actually held before trading.
    ``turnover_reference`` are the weights ``legs`` and ``turnover`` are measured from on
    ``turnover_basis``. ``next_state`` is the book once the plan is traded in full.
    ``fallback_reason`` says why the ranks were not used, and is None for a normal plan.

    ``plan_id``, ``decision_date`` and ``cost_model`` are other names for ``plan_digest``,
    ``period`` and ``cost_bps_per_side``, for readers outside this package."""

    period: str
    as_of: str
    target_weights: FrozenDict
    previous_weights: FrozenDict
    turnover_reference: FrozenDict
    decisions: FrozenDict
    legs: FrozenDict
    turnover: float
    turnover_basis: str
    convention: TurnoverConvention
    cost_bps_per_side: float
    expected_cost: float
    excluded: FrozenDict
    fallback: FallbackMode | None
    fallback_reason: str | None
    envelope_report: EnvelopeReport | None
    low_overlap: LowOverlapResult
    constraint_report: ConstraintReport
    band: BandResult | None
    inputs_digest: str
    next_state: BookState
    plan_digest: str = ""

    @property
    def plan_id(self) -> str:
        return self.plan_digest

    @property
    def decision_date(self) -> str:
        return self.period

    @property
    def cost_model(self) -> CostModel:
        return CostModel(self.cost_bps_per_side)

    def to_dict(self) -> dict[str, Any]:
        return {
            **plain(self),
            "plan_id": self.plan_id,
            "decision_date": self.decision_date,
            "cost_model": self.cost_model.to_dict(),
        }

    def computed_digest(self) -> str:
        """SHA-256 of the canonical JSON of every other field. The three derived names in
        :meth:`to_dict` are not part of it: ``plan_id`` is the digest itself."""
        content = plain(self)
        del content["plan_digest"]
        return digest(content)


@runtime_checkable
class Planner(Protocol):
    def plan(self, forecast_records: Any, state: Any, limits: BookLimits) -> ApprovedPlan: ...


def rank_scores(forecast_records: Any, period: str) -> tuple[str, FrozenDict]:
    """``(as_of, {symbol: score})`` from forecast records or a plain symbol-to-score mapping.

    Records are mappings or objects with ``instrument`` and ``value``, and optionally ``as_of``,
    ``output_type``, ``target`` and ``horizon``. One plan reads one forecast: mixed as-of times,
    targets or horizons, anything but rank scores, a repeated name, or a forecast dated after the
    period is refused."""
    if isinstance(forecast_records, Mapping):
        return period, numbers(forecast_records, "scores")
    scores: dict[str, float] = {}
    seen: dict[str, set[Any]] = {"as_of": set(), "target": set(), "horizon": set()}
    for record in forecast_records:
        get = record.get if isinstance(record, Mapping) else lambda k, r=record: getattr(r, k, None)
        if get("output_type") not in (None, "rank_score"):
            raise ValueError("the rank-buffer book reads rank_score records only")
        name = get("instrument")
        if name in scores:
            raise ValueError(f"two forecasts for {name!r}")
        scores[name] = get("value")
        for key, values in seen.items():
            values.add(get(key))
    for key, values in seen.items():
        if len(values) > 1:
            raise ValueError(f"forecast records mix more than one {key}")
    as_of = next(iter(seen["as_of"]), None)
    if as_of is None:
        as_of = period
    if not isinstance(as_of, str) or session(as_of[:10], "as_of") > period:
        raise ValueError(f"the forecast is dated {as_of}, after period {period}")
    return as_of, numbers(scores, "scores")


class RankBufferPlanner:
    """Envelope, rank buffer, dollar-volume weights, limits, band, limits again, legs.

    One instance plans one continuous book. It keeps only the last period it planned."""

    def __init__(self, config: PlannerConfig, envelope: EnvelopeConfig | None = None) -> None:
        self.config = config
        self.envelope = envelope
        self._last_period: str | None = None

    def plan(self, forecast_records: Any, state: PlanningState, limits: BookLimits) -> ApprovedPlan:
        period = session(state.period)
        for last in (self._last_period, state.book.period):
            if last is not None and period <= last:
                raise IntraPeriodReplanRefused(
                    f"intra_period_replan_refused: {last} is already planned; "
                    f"{period} is not after it"
                )
        plan = self._build(forecast_records, state, limits)
        self._last_period = period
        return plan

    def _build(
        self, forecast_records: Any, state: PlanningState, limits: BookLimits
    ) -> ApprovedPlan:
        config, market, book = self.config, state.market, state.book
        as_of, scores = rank_scores(forecast_records, state.period)
        # Everything acts on the drifted book; the basis only picks what turnover is measured from.
        previous = pre_trade_weights(
            book.weights, market.returns, "drifted_pre_trade", settled=market.delisted
        )
        reference = pre_trade_weights(
            book.weights, market.returns, config.turnover_basis, settled=market.delisted
        )
        settled = frozenset(book.weights) - frozenset(previous)
        report = self._check_envelope(state, previous, scores)
        failures = name_failures(
            {*scores, *previous},
            market.dollar_volume,
            halted=market.halted,
            open_corporate_actions=market.open_corporate_actions,
            min_dollar_volume=self.envelope.min_dollar_volume if self.envelope else None,
        )
        frozen = {s for s, reasons in failures.items() if UNTRADABLE_REASONS & set(reasons)}
        decisions = decide(
            scores,
            previous,
            config.rank_buffer,
            barred={*failures, *settled, *market.delisted} - frozen,
            frozen=frozen,
        )
        members = {s for s, choice in decisions.items() if choice is not Decision.EXIT}
        overlap = check_low_overlap(
            previous, members, self.envelope.low_overlap if self.envelope else None
        )

        fallback, reason = None, None
        if report is not None and report.fallback is not None:
            fallback = report.fallback
            failed = [check.check for check in report.system_checks if check.status == "fail"]
            reason = "envelope:" + "+".join(failed)
        elif overlap.action == "hold":
            fallback, reason = FallbackMode.HOLD, "low_overlap"

        step, start_gross, banded = 0, None, None
        market_terms = {"sectors": market.sectors, "adv_usd": market.adv_usd, "frozen": frozen}
        if fallback is None:
            # Limits shape the target first, so the band compares the book with a target it could
            # reach; they are enforced again on what the band leaves.
            stuck = {s: w for s, w in previous.items() if s in frozen}
            budget = max(0.0, 1.0 - math.fsum(stuck.values()))
            ideal = dollar_volume_weights(members - frozen, market.dollar_volume, budget=budget)
            shaped, bound = shape_to_limits(
                ideal | stuck, limits, sectors=market.sectors, frozen=frozen
            )
            banded = apply_band(shaped, previous, config.band_weight)
            target, constraints = enforce_limits(banded.weights, previous, limits, **market_terms)
            constraints = replace(constraints, findings=bound + constraints.findings)
        else:
            wanted = previous
            if fallback is FallbackMode.WIND_DOWN:
                schedule = self.envelope.wind_down
                step, start_gross = book.fallback_step, book.fallback_start_gross
                if start_gross is None:
                    start_gross = math.fsum(previous.values())
                wanted = wind_down_weights(
                    previous, start_gross, schedule.fraction_at(step), untradable=frozen
                )
                step += 1
            # The fallback replaces the plan, so only the mandatory limits still apply to it.
            target, constraints = enforce_limits(
                wanted, previous, limits.mandatory_only(), **market_terms
            )
            decisions = FrozenDict(
                {s: Decision.RETAIN if s in target else Decision.EXIT for s in previous}
            )
        decisions = FrozenDict(
            sorted({**decisions, **dict.fromkeys(settled, Decision.EXIT)}.items())
        )

        legs = period_legs(reference, target, config.convention)
        series = leg_values(legs, config.leg_names)
        if config.bucket_ids:
            series = FrozenDict(
                series
                | bucket_legs(
                    reference, target, market.buckets, config.bucket_ids, config.leg_names
                )
            )
        plan = ApprovedPlan(
            period=state.period,
            as_of=as_of,
            target_weights=target,
            previous_weights=previous,
            turnover_reference=reference,
            decisions=decisions,
            legs=series,
            turnover=legs.turnover,
            turnover_basis=config.turnover_basis,
            convention=config.convention,
            cost_bps_per_side=config.cost_bps_per_side,
            expected_cost=flat_cost(legs.turnover, config.convention, config.cost_bps_per_side),
            excluded=failures,
            fallback=fallback,
            fallback_reason=reason,
            envelope_report=report,
            low_overlap=overlap,
            constraint_report=constraints,
            band=banded,
            inputs_digest=digest(
                {
                    "as_of": as_of,
                    "scores": scores,
                    "state": state,
                    "limits": limits,
                    "config": config,
                    "envelope": self.envelope,
                }
            ),
            next_state=book.advance(
                state.period, target, fallback_step=step, fallback_start_gross=start_gross
            ),
        )
        return dataclasses.replace(plan, plan_digest=plan.computed_digest())

    def _check_envelope(
        self, state: PlanningState, held: Mapping[str, float], scores: Mapping[str, float]
    ) -> EnvelopeReport | None:
        if self.envelope is None:
            return None
        market = state.market
        covered = market.covered
        if covered is None:
            covered = {s for s in scores if market.dollar_volume.get(s, 0.0) > 0.0}
        inputs = EnvelopeInputs(
            universe=market.universe,
            covered=covered,
            dollar_volume=market.dollar_volume,
            input_age_sessions=market.input_age_sessions,
            market_volatility=market.market_volatility,
            halted=market.halted,
            open_corporate_actions=market.open_corporate_actions,
        )
        return check_envelope(self.envelope, inputs, state.period, held=held)
