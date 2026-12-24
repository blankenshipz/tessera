"""The rebalance runner: one policy book over a tape, its records, and two baselines beside it.

The tape is the book's own ``ReplayPeriod`` sequence with ``DecisionInputs`` as forecasts, and the
book's ``replay_book`` does the accounting. Fills are simulated there and labelled so. Every period
gives one ``DecisionRecord``, linked to the one before it by digest.
"""

from __future__ import annotations

import itertools
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from tessera_trading_book import (
    BookLimits,
    BookMetrics,
    EnvelopeConfig,
    GuardLimits,
    Order,
    PlannerConfig,
    ReplayPeriod,
    ReplayResult,
    benchmark_weights,
    compare_to_floor,
    market_periods,
    replay_book,
    run_do_nothing,
)

from ._canon import FrozenDict, PolicyError, digest, plain
from .inputs import INPUT_INVALID, DecisionInputs
from .planner import CONVENTION, PolicyPlanner, SolverSummary, effective_limits
from .scenarios import Rollout
from .schedule import ExecutionSchedule, build_schedule
from .spec import LIVE_EXECUTION, MODES, PolicySpec, check_mode

RECORD_FORMAT = "tessera-trading-policy-decision-v1"
COMPARISON_FORMAT = "tessera-trading-policy-comparison-v1"
CHAIN_START = "0" * 64
LIMITS_OUTSIDE_GUARD = "limits_outside_guard"


@dataclass(frozen=True)
class DecisionRecord:
    """One period. ``forecast_as_of`` is when the forecast was made and ``cutoff`` the latest time
    anything in the inputs may have been known; a gap between them is a stale forecast. ``weights``
    and ``trades`` are after the risk guard, if there is one. The planning fields are None in a
    period without a forecast, when only the guard may act."""

    period: str
    forecast_as_of: str | None
    cutoff: str | None
    synthetic: bool | None
    inputs_digest: str | None
    spec_digest: str
    solver: SolverSummary | None
    fallback: str | None
    fallback_reason: str | None
    weights: FrozenDict
    trades: tuple[Order, ...]
    schedule: ExecutionSchedule
    band_widths: FrozenDict
    unmodelled: tuple[str, ...]
    rollout: Rollout | None
    guard_interventions: tuple[str, ...]
    plan_digest: str | None
    book_record_digest: str
    mode: str
    live_execution: str = field(default=LIVE_EXECUTION, init=False)
    format: str = field(default=RECORD_FORMAT, init=False)
    previous_digest: str = CHAIN_START
    record_digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return plain(self)

    def computed_digest(self) -> str:
        content = self.to_dict()
        del content["record_digest"]
        return digest(content)


def verify_decisions(
    records: Sequence[DecisionRecord],
    *,
    expected_head: str | None = None,
    expected_length: int | None = None,
) -> bool:
    """Whether every record has this format, matches its digest, follows the one before it and is
    not live.

    A chain cut short at its end, even to nothing, is still a valid chain. To detect that, pass the
    head digest or the length noted when the run was made."""
    if expected_length is not None and len(records) != expected_length:
        return False
    expected = CHAIN_START
    for record in records:
        if record.previous_digest != expected or record.record_digest != record.computed_digest():
            return False
        if record.format != RECORD_FORMAT or record.mode not in MODES:
            return False
        if record.live_execution != LIVE_EXECUTION:
            return False
        expected = record.record_digest
    if expected_head is not None and expected != expected_head:
        return False
    return all(a.period < b.period for a, b in itertools.pairwise(records))


@dataclass(frozen=True)
class PolicyRun:
    records: tuple[DecisionRecord, ...]
    replay: ReplayResult


def _check_inside_guard(limits: BookLimits, guard: GuardLimits) -> None:
    for name in ("max_position_weight", "max_gross"):
        fixed, planned = getattr(guard, name), getattr(limits, name)
        if fixed is not None and (1.0 if planned is None else planned) > fixed:
            raise PolicyError(
                LIMITS_OUTSIDE_GUARD, f"{name}: the plan's limit must be inside the guard's {fixed}"
            )


def book_config(spec: PolicySpec) -> PlannerConfig:
    """The accounting both planned books share, and the rank buffer's own default rules."""
    return PlannerConfig(cost_bps_per_side=spec.cost_bps_per_side, convention=CONVENTION)


def run_policy(
    periods: Sequence[ReplayPeriod],
    spec: PolicySpec,
    limits: BookLimits,
    *,
    envelope: EnvelopeConfig | None = None,
    guard_limits: GuardLimits | None = None,
) -> PolicyRun:
    """Run the policy book from empty. Equal arguments give equal records."""
    check_mode(spec.mode)
    if guard_limits is not None:
        _check_inside_guard(limits, guard_limits)
    planner = PolicyPlanner(spec, envelope)
    replay = replay_book(
        periods,
        book_config(spec),
        limits,
        guard_limits=guard_limits,
        make_planner=lambda: planner,
    )
    records: list[DecisionRecord] = []
    for step, done, weights in zip(periods, replay.records, replay.weights, strict=True):
        decision = planner.decisions.get(step.period)
        plan = decision.plan if decision else None
        guarded = done.guard_output.interventions if done.guard_output else ()
        record = DecisionRecord(
            period=step.period,
            forecast_as_of=plan.as_of if plan else None,
            cutoff=decision.cutoff if decision else None,
            synthetic=decision.synthetic if decision else None,
            inputs_digest=decision.inputs_digest if decision else None,
            spec_digest=spec.spec_digest,
            solver=decision.solver if decision else None,
            fallback=plan.fallback.value if plan and plan.fallback else None,
            fallback_reason=plan.fallback_reason if plan else None,
            weights=weights,
            trades=done.orders,
            schedule=build_schedule(
                done.orders,
                spec,
                capital_usd=effective_limits(limits, spec).capital_usd,
                adv_usd=step.market.adv_usd,
            ),
            band_widths=decision.band_widths if decision else FrozenDict(),
            unmodelled=decision.unmodelled if decision else (),
            rollout=decision.rollout if decision else None,
            guard_interventions=tuple(i.reason for i in guarded),
            plan_digest=plan.plan_digest if plan else None,
            book_record_digest=done.record_digest,
            mode=spec.mode,
            previous_digest=records[-1].record_digest if records else CHAIN_START,
        )
        records.append(replace(record, record_digest=record.computed_digest()))
    return PolicyRun(tuple(records), replay)


def rank_records(inputs: DecisionInputs) -> list[dict[str, Any]]:
    """The 1-session ranking as the rank-buffer book reads it: rank scores, else medians."""
    scores = inputs.scores(1) or {name: q[1] for name, q in inputs.quantiles(1).items()}
    return [
        {"instrument": name, "value": scores[name], "as_of": inputs.forecast_as_of}
        for name in sorted(scores)
    ]


def _inputs_label(records: Sequence[DecisionRecord]) -> str:
    """Where the forecasts came from. A period without one says nothing about that."""
    kinds = {r.synthetic for r in records if r.synthetic is not None}
    if not kinds:
        return "none"
    if len(kinds) > 1:
        return "mixed"
    return "synthetic" if kinds == {True} else "supplied"


@dataclass(frozen=True)
class BookSummary:
    metrics: BookMetrics
    net_returns: tuple[float, ...]
    turnover: tuple[float, ...]


@dataclass(frozen=True)
class Comparison:
    """Three books on one tape, at one cost, under the same limits. The do-nothing book buys
    dollar-volume weights once and has no limits to apply. Descriptive: it is not a test."""

    policy_run: PolicyRun
    books: FrozenDict  # "policy", "rank_buffer", "do_nothing" -> BookSummary
    policy_minus_rank_buffer: float  # mean net return a period
    policy_minus_do_nothing: float

    def summary(self) -> dict[str, Any]:
        records = self.policy_run.records
        statuses = [r.solver.status for r in records if r.solver]
        return plain(
            {
                "format": COMPARISON_FORMAT,
                "mode": records[0].mode,
                "live_execution": LIVE_EXECUTION,
                "fills": "simulated",
                "inputs": _inputs_label(records),
                "spec_digest": records[0].spec_digest,
                "books": self.books,
                "policy_minus_rank_buffer": self.policy_minus_rank_buffer,
                "policy_minus_do_nothing": self.policy_minus_do_nothing,
                "solver_status": {s: statuses.count(s) for s in sorted(set(statuses))},
                "fallbacks": {r.period: r.fallback_reason for r in records if r.fallback_reason},
                "chain": {
                    "head": records[-1].record_digest,
                    "length": len(records),
                    "verified": verify_decisions(records),
                },
            }
        )


def compare_books(
    periods: Sequence[ReplayPeriod],
    spec: PolicySpec,
    limits: BookLimits,
    *,
    envelope: EnvelopeConfig | None = None,
    guard_limits: GuardLimits | None = None,
) -> Comparison:
    """The policy book, the rank-buffer book and the do-nothing book on the same tape."""
    if not periods:
        raise PolicyError(INPUT_INVALID, "a comparison needs at least one period")
    run = run_policy(periods, spec, limits, envelope=envelope, guard_limits=guard_limits)
    ranked = [
        step if step.forecasts is None else replace(step, forecasts=rank_records(step.forecasts))
        for step in periods
    ]
    buffer = replay_book(
        ranked,
        book_config(spec),
        effective_limits(limits, spec),
        envelope=envelope,
        guard_limits=guard_limits,
    )
    first = periods[0]
    priced = {
        s: v
        for s, v in first.market.dollar_volume.items()
        if s in first.prices and s not in first.market.halted
    }
    floor = run_do_nothing(
        benchmark_weights(priced),
        market_periods(periods),
        cost_bps_per_side=spec.cost_bps_per_side,
        convention=CONVENTION,
    )
    results = {"policy": run.replay, "rank_buffer": buffer, "do_nothing": floor}
    net = run.replay.net_returns
    return Comparison(
        policy_run=run,
        books=FrozenDict(
            {
                name: BookSummary(result.metrics, result.net_returns, result.turnover)
                for name, result in results.items()
            }
        ),
        policy_minus_rank_buffer=compare_to_floor(net, buffer.net_returns).mean_excess,
        policy_minus_do_nothing=compare_to_floor(net, floor.net_returns).mean_excess,
    )
