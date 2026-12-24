"""``PolicyPlanner``: the multi-period optimizer behind the book's ``Planner`` protocol.

Steps: envelope, expected returns, risk, solve over 2 or 3 periods, take period 1 only, bands, the
book's limits, legs. The result is the book's own ``ApprovedPlan``, one per period.

* **No partial answers.** If the solver stops early, the risk history is too short, the calibration
  lacks data or a mandatory limit cannot be met, the plan is the fallback: hold the drifted book,
  with only the sales that mandatory limits force.
* **No signal, no trade.** When every expected return in the forecast is 0 the book is held; names
  that may no longer be held are still sold and limits still apply.
* **Names without a full set of inputs.** A held name without a forecast has an expected return of
  0 and may only shrink. A held name without a risk estimate keeps its weight. Neither is opened.
"""

from __future__ import annotations

import dataclasses
import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from tessera_trading.turnover import BPS, TurnoverConvention
from tessera_trading_book import (
    ApprovedPlan,
    BookLimits,
    Decision,
    EnvelopeConfig,
    EnvelopeInputs,
    EnvelopeReport,
    FallbackMode,
    IntraPeriodReplanRefused,
    PlanningState,
    check_envelope,
    check_low_overlap,
    enforce_limits,
    flat_cost,
    leg_values,
    name_failures,
    period_legs,
    pre_trade_weights,
    shape_to_limits,
    wind_down_weights,
)
from tessera_trading_book.envelope import UNTRADABLE_REASONS

from ._canon import CannotPlan, FrozenDict, PolicyError, digest
from .bands import apply_name_bands, band_widths, trim_excess
from .inputs import FUTURE_DATED, INPUT_INVALID, DecisionInputs
from .objective import Problem, SectorCap
from .optimizer import SOLVED, SolverResult, solve
from .returns_map import ReturnMap, map_returns
from .risk_model import RiskModel, estimate_risk
from .scenarios import Rollout, draw_scenarios, rollout
from .spec import PolicySpec

NOT_RUN = "not_run"
NO_SIGNAL = "no_signal"
CONVENTION = TurnoverConvention.HALF_SUM
_BASIS = "drifted_pre_trade"


@dataclass(frozen=True)
class SolverSummary:
    """``status`` is ``solved``, ``no_signal``, ``not_run`` or the solver's reason for failing."""

    status: str
    iterations: int = 0
    primal_residual: float | None = None
    dual_residual: float | None = None
    objective: Any = None


@dataclass(frozen=True)
class PolicyDecision:
    """The approved plan and how it came about. ``planned_path`` has the optimizer's weights for
    every planning period; only the first was used."""

    plan: ApprovedPlan  # its ``as_of`` is the forecast's own time, as in the book's planner
    cutoff: str  # the information cutoff of the inputs, at or after ``plan.as_of``
    solver: SolverSummary
    inputs_digest: str  # of the forecast, history and outcomes alone
    spec_digest: str
    synthetic: bool
    band_widths: FrozenDict
    planned_path: tuple[FrozenDict, ...]
    unmodelled: tuple[str, ...]
    rollout: Rollout | None


@dataclass(frozen=True)
class _Target:
    weights: Mapping[str, float]
    solver: SolverSummary
    returns: ReturnMap | None = None
    risk: RiskModel | None = None
    path: tuple[FrozenDict, ...] = ()


def effective_limits(limits: BookLimits, spec: PolicySpec) -> BookLimits:
    """The limits with participation no looser than the schedule's cap, so every planned trade
    fits its schedule. Unchanged without ``capital_usd``."""
    cap = spec.schedule_max_participation
    if limits.capital_usd is None or (
        limits.max_participation is not None and limits.max_participation <= cap
    ):
        return limits
    return replace(limits, max_participation=cap)


class PolicyPlanner:
    """One instance plans one continuous book. ``decisions`` has a ``PolicyDecision`` for each
    period planned so far."""

    def __init__(self, spec: PolicySpec, envelope: EnvelopeConfig | None = None) -> None:
        self.spec = spec
        self.envelope = envelope
        self.decisions: dict[str, PolicyDecision] = {}
        self._last_period: str | None = None

    def plan(self, forecast_records: Any, state: PlanningState, limits: BookLimits) -> ApprovedPlan:
        """``forecast_records`` must be :class:`~.inputs.DecisionInputs`: rows alone carry no
        return history, and a risk estimate cannot be guessed."""
        if not isinstance(forecast_records, DecisionInputs):
            raise PolicyError(INPUT_INVALID, "the policy planner needs DecisionInputs")
        period = state.period
        for last in (self._last_period, state.book.period):
            if last is not None and period <= last:
                raise IntraPeriodReplanRefused(
                    f"intra_period_replan_refused: {last} is already planned; "
                    f"{period} is not after it"
                )
        if forecast_records.as_of[:10] > period:
            raise PolicyError(
                FUTURE_DATED, f"inputs as of {forecast_records.as_of} for period {period}"
            )
        decision = self._decide(forecast_records, state, effective_limits(limits, self.spec))
        self.decisions[period] = decision
        self._last_period = period
        return decision.plan

    def _decide(
        self, inputs: DecisionInputs, state: PlanningState, limits: BookLimits
    ) -> PolicyDecision:
        spec, market, book = self.spec, state.market, state.book
        previous = pre_trade_weights(book.weights, market.returns, _BASIS, settled=market.delisted)
        settled = frozenset(book.weights) - frozenset(previous)
        report = self._check_envelope(inputs, state, previous)
        failures = name_failures(
            {*inputs.names, *previous},
            market.dollar_volume,
            halted=market.halted,
            open_corporate_actions=market.open_corporate_actions,
            min_dollar_volume=self.envelope.min_dollar_volume if self.envelope else None,
        )
        frozen = {s for s, reasons in failures.items() if UNTRADABLE_REASONS & set(reasons)}
        barred = {*failures, *settled, *market.delisted} - frozen
        terms = {"sectors": market.sectors, "adv_usd": market.adv_usd, "frozen": frozen}

        fallback, reason = None, None
        if report is not None and report.fallback is not None:
            fallback = report.fallback
            failed = [check.check for check in report.system_checks if check.status == "fail"]
            reason = "envelope:" + "+".join(failed)

        found = _Target(previous, SolverSummary(NOT_RUN))
        if fallback is None:
            try:
                found = self._target(inputs, state, limits, previous, frozen, barred)
            except CannotPlan as problem:
                fallback, reason = FallbackMode.HOLD, f"inputs:{problem.reason}"
            else:
                if found.solver.status not in (SOLVED, NO_SIGNAL):
                    fallback, reason = FallbackMode.HOLD, f"solver:{found.solver.status}"

        wanted_names = {s for s, w in found.weights.items() if w > 0.0}
        overlap = check_low_overlap(
            previous, wanted_names, self.envelope.low_overlap if self.envelope else None
        )
        if fallback is None and overlap.action == "hold":
            fallback, reason = FallbackMode.HOLD, "low_overlap"

        widths, banded = FrozenDict(), None
        if fallback is None:
            shaped, bound = shape_to_limits(
                found.weights, limits, sectors=market.sectors, frozen=frozen
            )
            doubt = found.returns.uncertainty if found.returns else {}
            widths = band_widths(
                tuple({*shaped, *previous}), {s: path[0] for s, path in doubt.items()}, spec
            )
            banded = apply_name_bands(shaped, previous, widths)
            target, constraints = enforce_limits(banded.weights, previous, limits, **terms)
            constraints = replace(constraints, findings=bound + constraints.findings)
            if unmet := sorted({f.limit for f in constraints.with_status("unresolved")}):
                fallback, reason, banded = FallbackMode.HOLD, "infeasible:" + "+".join(unmet), None

        step, start_gross = 0, None
        if fallback is None:
            decisions = {
                s: Decision.EXIT
                if s not in shaped
                else (Decision.RETAIN if s in previous else Decision.ENTRY)
                for s in {*shaped, *previous}
            }
        else:
            hold = previous
            if fallback is FallbackMode.WIND_DOWN:
                step, start_gross = book.fallback_step, book.fallback_start_gross
                if start_gross is None:
                    start_gross = math.fsum(previous.values())
                fraction = self.envelope.wind_down.fraction_at(step)
                hold = wind_down_weights(previous, start_gross, fraction, untradable=frozen)
                step += 1
            target, constraints = enforce_limits(hold, previous, limits.mandatory_only(), **terms)
            decisions = {s: Decision.RETAIN if s in target else Decision.EXIT for s in previous}
        decisions |= dict.fromkeys(settled, Decision.EXIT)

        legs = period_legs(previous, target, CONVENTION)
        plan = ApprovedPlan(
            period=state.period,
            as_of=inputs.forecast_as_of,
            target_weights=target,
            previous_weights=previous,
            turnover_reference=previous,
            decisions=FrozenDict(sorted(decisions.items())),
            legs=leg_values(legs),
            turnover=legs.turnover,
            turnover_basis=_BASIS,
            convention=CONVENTION,
            cost_bps_per_side=spec.cost_bps_per_side,
            expected_cost=flat_cost(legs.turnover, CONVENTION, spec.cost_bps_per_side),
            excluded=failures,
            fallback=fallback,
            fallback_reason=reason,
            envelope_report=report,
            low_overlap=overlap,
            constraint_report=constraints,
            band=banded,
            inputs_digest=digest(
                {
                    "inputs": inputs.inputs_digest,
                    "state": state,
                    "limits": limits,
                    "spec": spec.spec_digest,
                    "envelope": self.envelope,
                }
            ),
            next_state=book.advance(
                state.period, target, fallback_step=step, fallback_start_gross=start_gross
            ),
        )
        plan = dataclasses.replace(plan, plan_digest=plan.computed_digest())
        return PolicyDecision(
            plan=plan,
            cutoff=inputs.as_of,
            solver=found.solver,
            inputs_digest=inputs.inputs_digest,
            spec_digest=spec.spec_digest,
            synthetic=inputs.synthetic,
            band_widths=widths,
            planned_path=found.path,
            unmodelled=found.risk.unmodelled if found.risk else (),
            rollout=self._rollout(found, previous, target),
        )

    def _target(
        self,
        inputs: DecisionInputs,
        state: PlanningState,
        limits: BookLimits,
        previous: Mapping[str, float],
        frozen: set[str],
        barred: set[str],
    ) -> _Target:
        """The first planning period's weights before bands and limits, and how they were found."""
        spec = self.spec
        returns = map_returns(inputs, spec)
        kept = {s: w for s, w in previous.items() if s not in barred}
        if returns.is_zero:
            return _Target(kept, SolverSummary(NO_SIGNAL), returns)
        candidates = {*previous, *(set(inputs.names) - barred - frozen)}
        risk = estimate_risk(inputs.history, candidates, spec)
        names = tuple(sorted(risk.beta))
        # What has no risk estimate stays out of the problem and keeps its weight.
        apart = {s: w for s, w in kept.items() if s not in risk.beta}
        problem = _build_problem(
            names, apart, state, limits, previous, frozen, barred, returns, risk, spec
        )
        result = solve(
            problem, max_iterations=spec.solver_max_iterations, tolerance=spec.solver_tolerance
        )
        summary = _summary(result)
        if result.path is None:
            return _Target(previous, summary, returns, risk)
        path = tuple(
            FrozenDict({s: w for s, w in zip(names, row, strict=True) if w > 0.0})
            for row in result.path
        )
        room = max(math.fsum(previous.values()), problem.gross[0] + math.fsum(apart.values()))
        weights = trim_excess(dict(path[0]) | apart, min(1.0, room), previous)
        return _Target({s: w for s, w in weights.items() if w > 0.0}, summary, returns, risk, path)

    def _rollout(
        self, found: _Target, previous: Mapping[str, float], target: Mapping[str, float]
    ) -> Rollout | None:
        if not found.path or found.returns is None or found.risk is None:
            return None
        spec = self.spec
        scenarios = draw_scenarios(
            found.returns,
            found.risk,
            tuple(found.risk.beta),
            count=spec.scenario_count,
            seed=spec.scenario_seed,
        )
        periods = spec.planning_periods
        candidates = {
            "hold": (previous,) * periods,
            "optimizer_path": found.path,
            "approved_then_held": (target,) * periods,
        }
        return rollout(scenarios, candidates, previous, spec.cost_bps_per_side / BPS)

    def _check_envelope(
        self, inputs: DecisionInputs, state: PlanningState, held: Mapping[str, float]
    ) -> EnvelopeReport | None:
        if self.envelope is None:
            return None
        market = state.market
        covered = market.covered
        if covered is None:
            covered = {s for s in inputs.names if market.dollar_volume.get(s, 0.0) > 0.0}
        return check_envelope(
            self.envelope,
            EnvelopeInputs(
                universe=market.universe,
                covered=covered,
                dollar_volume=market.dollar_volume,
                input_age_sessions=market.input_age_sessions,
                market_volatility=market.market_volatility,
                halted=market.halted,
                open_corporate_actions=market.open_corporate_actions,
            ),
            state.period,
            held=held,
        )


def _summary(result: SolverResult) -> SolverSummary:
    return SolverSummary(
        result.status,
        result.iterations,
        result.primal_residual,
        result.dual_residual,
        result.objective,
    )


def _build_problem(
    names: tuple[str, ...],
    apart: Mapping[str, float],
    state: PlanningState,
    limits: BookLimits,
    previous: Mapping[str, float],
    frozen: set[str],
    barred: set[str],
    returns: ReturnMap,
    risk: RiskModel,
    spec: PolicySpec,
) -> Problem:
    """Bounds are widened where the current book already breaks a limit and may not trade back
    inside it at once, so holding on the way to the limit is always feasible."""
    market, periods = state.market, spec.planning_periods
    nothing = (0.0,) * periods
    ceiling = 1.0 if limits.max_position_weight is None else limits.max_position_weight
    lower, upper = [], []
    for k in range(1, periods + 1):
        low_row, high_row = [], []
        for name in names:
            now = previous.get(name, 0.0)
            low, high = 0.0, ceiling
            if name in barred:
                high = 0.0
            elif name not in returns.expected:
                high = min(high, now)
            if limits.max_participation is not None and limits.capital_usd is not None:
                adv = market.adv_usd.get(name, 0.0)
                move = k * limits.max_participation * adv / limits.capital_usd
                low = max(0.0, now - move)
                high = max(low, min(high, now + move))
            if name in frozen:
                low = high = now
            low_row.append(low)
            high_row.append(high)
        lower.append(tuple(low_row))
        upper.append(tuple(high_row))

    cap = 1.0 if limits.max_gross is None else limits.max_gross
    outside = math.fsum(apart.values())
    gross = tuple(max(cap - outside, math.fsum(row)) for row in lower)
    sectors = []
    if limits.max_sector_weight is not None and market.sectors is not None:
        groups: dict[str, list[int]] = {}
        for i, name in enumerate(names):
            if name in market.sectors:
                groups.setdefault(market.sectors[name], []).append(i)
        for sector, members in sorted(groups.items()):
            used = math.fsum(w for s, w in apart.items() if market.sectors.get(s) == sector)
            caps = tuple(
                max(limits.max_sector_weight - used, math.fsum(row[i] for i in members))
                for row in lower
            )
            sectors.append(SectorCap(tuple(members), caps))
    return Problem(
        names=names,
        start=tuple(previous.get(name, 0.0) for name in names),
        expected=tuple(
            tuple(
                returns.expected.get(name, nothing)[k] + spec.market_premium * risk.beta[name]
                for name in names
            )
            for k in range(periods)
        ),
        uncertainty=tuple(
            tuple(returns.uncertainty.get(name, nothing)[k] for name in names)
            for k in range(periods)
        ),
        beta=tuple(risk.beta[name] for name in names),
        factor_variance=risk.factor_variance,
        specific_variance=tuple(risk.specific_variance[name] for name in names),
        risk_aversion=spec.risk_aversion,
        uncertainty_aversion=spec.uncertainty_aversion,
        cost_rate=spec.cost_bps_per_side / BPS,
        penalty_rate=spec.turnover_penalty_bps / BPS,
        lower=tuple(lower),
        upper=tuple(upper),
        gross=gross,
        sectors=tuple(sectors),
    )
