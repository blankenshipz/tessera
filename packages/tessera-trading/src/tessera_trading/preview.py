"""A dry-run preview of the Trading workflow on named synthetic scenarios.

Each scenario plays one small seeded tape through the book package (rank buffer, limits, envelope
and risk guard), prices its turnover, and says which steps of a paper season the result has and
has not been through. The caller chooses a scenario by name and nothing else. All settings are
illustrative and are nobody's plan.

A preview is never ready for a season: its tape is synthetic, and the locked plan and the replay
ledger a season needs do not exist here. ``ready`` is therefore always false, and a check that was
not made says ``not_run``. No order is made and nothing is written.
"""

from __future__ import annotations

import math
import random
import statistics
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from tessera_trading.inspection import (
    ViewOut,
    _missing,
    _once,
    _Out,
    _page,
    rank_ic,
    synthetic_sessions,
)
from tessera_trading.safety import ExecutionRefused, LiveExecutionOut

SCENARIO_UNKNOWN = "scenario_unknown"
SEED, SESSIONS, NAMES, SECTORS = 17, 40, 20, 4
CAPITAL_USD = 10_000_000.0
IMPACT_COEFFICIENT = 0.1
SHOCKED, SHOCK = "SYN00", -0.35


@dataclass(frozen=True)
class Scenario:
    summary: str
    cost_bps: float = 10.0
    max_position: float = 0.15
    max_sector: float = 0.40
    max_turnover: float = 0.50
    input_age: float = 0.0  # of the last session's inputs, in sessions
    shocked: bool = False  # one held name falls sharply in the last session


SCENARIOS = {
    "baseline": Scenario("Ordinary inputs, limits and cost."),
    "tight_limits": Scenario(
        "Low position, sector and turnover limits.",
        max_position=0.06,
        max_sector=0.22,
        max_turnover=0.05,
    ),
    "high_cost": Scenario("The baseline at five times the cost.", cost_bps=50.0),
    "stale_inputs": Scenario(
        "The last session's inputs are too old, so the envelope holds the book.", input_age=5.0
    ),
    "price_shock": Scenario(
        "One held name falls 35% in the last session, so the risk guard cuts it.", shocked=True
    ),
}
DEFAULT_SCENARIO = "baseline"


# -- schemas -------------------------------------------------------------------------------


class PositionOut(_Out):
    """One name in the last session. ``trade`` is target less drifted weight."""

    symbol: str
    sector: str
    decision: Literal["entry", "retain", "exit", "not_held"]
    previous_weight: float
    target_weight: float
    trade: float
    participation: float


class RiskOut(_Out):
    names_held: int
    gross: float
    cash: float
    largest_position: float
    largest_sector: float
    net_volatility_per_session: float | None
    max_drawdown: float
    guard_interventions: list[str]  # reasons, in the last session


class TurnoverCostOut(_Out):
    """Returns on the book. ``last_*`` is the previewed session; the rest is the whole tape."""

    turnover_convention: str
    cost_bps_per_side: float
    last_turnover: float
    last_cost: float
    last_impact_estimate: float
    impact_coefficient: float
    max_participation: float
    mean_turnover: float
    total_cost: float
    mean_gross_return: float
    mean_net_return: float


class ConstraintOut(_Out):
    limit: Literal["position", "sector", "gross", "participation", "turnover"]
    subject: str
    value: float
    allowed: float
    status: Literal["bound", "mandatory_trim", "relaxed", "unresolved"]


class CheckOut(_Out):
    check: str
    status: Literal["pass", "fail", "not_run", "not_installed"]
    detail: str


class ReadinessOut(_Out):
    ready: Literal[False] = False
    reason: str = "A synthetic preview can never enter a season."
    checks: list[CheckOut]


class PreviewReportOut(_Out):
    scenario: str
    summary: str
    seed: int
    sessions: int
    session: str
    plan_digest: str
    fallback: str | None
    risk: RiskOut
    turnover_cost: TurnoverCostOut
    constraints: list[ConstraintOut]
    readiness: ReadinessOut
    orders_placed: Literal[0] = 0


class PreviewOut(ViewOut):
    scenarios: list[str]
    report: PreviewReportOut | None
    items: list[PositionOut]


# -- computation ---------------------------------------------------------------------------


def _tape(scenario: Scenario) -> tuple[list[Any], list[dict], dict[str, str], dict[str, float]]:
    """The replay periods, the scored rows, each name's sector and its volatility."""
    from tessera_trading_book import MarketInputs, ReplayPeriod

    rng = random.Random(SEED)
    names = [f"SYN{index:02d}" for index in range(NAMES)]
    sectors = {name: f"sector_{index % SECTORS}" for index, name in enumerate(names)}
    volatility = {name: rng.uniform(0.008, 0.02) for name in names}
    volume = {name: rng.uniform(2e7, 9e7) for name in names}
    price = dict.fromkeys(names, 100.0)
    score = {name: rng.gauss(0.0, 1.0) for name in names}
    periods, rows, days = [], [], synthetic_sessions(SESSIONS)
    for number, day in enumerate(days):
        last, market = number == SESSIONS - 1, rng.gauss(0.0003, 0.007)
        for name in names:
            move = market + 0.003 * score[name] + rng.gauss(0.0, volatility[name])
            if last and scenario.shocked and name == SHOCKED:
                move = SHOCK
            price[name] *= 1 + move
            if number:
                rows[(number - 1) * NAMES + names.index(name)] |= {
                    "forward_return": move,
                    "return_date": day,
                }
        score = {name: 0.9 * score[name] + 0.43 * rng.gauss(0.0, 1.0) for name in names}
        if scenario.shocked:
            score[SHOCKED] = 3.0  # held, whatever the draw
        periods.append(
            ReplayPeriod(
                period=day,
                prices=dict(price),
                market=MarketInputs(
                    dollar_volume=volume,
                    adv_usd=volume,
                    sectors=sectors,
                    universe=names,
                    input_age_sessions=scenario.input_age if last else 0.0,
                ),
                forecasts=dict(score),
            )
        )
        if not last:
            rows += [
                {
                    "date": day,
                    "instrument": name,
                    "score": score[name],
                    "market_cap": 200 * volume[name],
                    "dollar_volume": volume[name],
                    "synthetic": True,
                }
                for name in names
            ]
    return periods, rows, sectors, volatility


def _evaluation_check(rows: list[dict]) -> CheckOut:
    name = "evaluation_record"
    try:
        import tessera_trading_evaluation as evaluation
    except ModuleNotFoundError as error:
        return CheckOut(check=name, status="not_installed", detail=_missing(error))
    days: dict[str, list[dict]] = {}
    for row in rows:
        days.setdefault(row["date"], []).append(row)
    ics = [
        {
            "date": day,
            "value": rank_ic([r["score"] for r in found], [r["forward_return"] for r in found]),
        }
        for day, found in days.items()
    ]
    sections = {
        "views": evaluation.evaluation_views(rows),
        "cohorts": {
            "decile_gap": evaluation.decile_gap(rows),
            "ic_stability": evaluation.ic_stability(ics, window=20),
        },
    }
    record = evaluation.build_record(sections, evidence_class="replay", synthetic=True)
    absent = ", ".join(record["sections_absent"])
    return CheckOut(
        check=name,
        status="not_run" if absent else "pass",
        detail=f"views and cohorts were built; not built: {absent}" if absent else "complete",
    )


def _gate_card_check(differences: list[float]) -> CheckOut:
    name = "gate_card_calibration"
    try:
        from tessera_trading_replay.calibrate import CalibrationSettings, calibrate_series
    except ModuleNotFoundError as error:
        return CheckOut(check=name, status="not_installed", detail=_missing(error))
    settings = CalibrationSettings(
        test="one_sided_hac_obrien_fleming",
        look_sizes=(20, 40),
        alpha_slice=0.05,
        target_power=0.8,
        power_at_edge=0.3,
        clip_level=3.0,
        hac_lags=2,
        season_length=10,
        resampled_seasons=50,
        resample_seed=SEED,
        target_false_alarm_rate=0.5,
        cusum_allowance=0.25,
    )
    figures = calibrate_series(differences, settings)
    edge = figures["power"]["minimum_detectable_edge"]
    return CheckOut(
        check=name,
        status="not_run",
        detail="A gate card needs a calibration of two runs of a replay ledger. The arithmetic "
        f"works on this tape: illustrative minimum detectable edge {edge:.3f} clip scales.",
    )


def _compute(name: str) -> tuple[Any, tuple]:
    from tessera_trading_book import (
        BookLimits,
        EnvelopeConfig,
        GuardLimits,
        PlannerConfig,
        benchmark_weights,
        impact_cost,
        market_periods,
        participation,
        replay_book,
        run_do_nothing,
        verify_chain,
        weight_changes,
    )

    scenario = SCENARIOS[name]
    periods, rows, sectors, volatility = _tape(scenario)
    result = replay_book(
        periods,
        PlannerConfig(cost_bps_per_side=scenario.cost_bps),
        BookLimits(
            max_position_weight=scenario.max_position,
            max_gross=1.0,
            max_sector_weight=scenario.max_sector,
            max_turnover=scenario.max_turnover,
            max_participation=0.05,
            capital_usd=CAPITAL_USD,
            mandatory=frozenset({"gross"}),
        ),
        envelope=EnvelopeConfig(
            version="preview-1", effective_date=periods[0].period, max_input_age_sessions=1.0
        ),
        guard_limits=GuardLimits(
            max_gross=1.0, max_drawdown=0.25, max_price_shock=0.20, shock_max_weight=0.01
        ),
    )
    floor = run_do_nothing(
        benchmark_weights(periods[0].market.dollar_volume),
        market_periods(periods),
        cost_bps_per_side=scenario.cost_bps,
    )
    record, last = result.records[-1], periods[-1]
    plan, held, target = record.plan, record.plan.previous_weights, result.weights[-1]
    volume = last.market.adv_usd
    changes = weight_changes(held, target)
    rates = participation(changes, CAPITAL_USD, volume)
    by_sector: dict[str, float] = {}
    for symbol, weight in target.items():
        by_sector[sectors[symbol]] = by_sector.get(sectors[symbol], 0.0) + weight
    interventions = [item.reason for item in record.guard_output.interventions]
    findings = plan.constraint_report.findings
    exceeded = sorted({f.limit for f in findings if f.status in {"relaxed", "unresolved"}})
    system = {c.check: c.status for c in plan.envelope_report.system_checks}
    failed = sorted(check for check, status in system.items() if status == "fail")
    unconfigured = sorted(check for check, status in system.items() if status == "not_configured")
    skipped = f"; not configured: {', '.join(unconfigured)}" if unconfigured else ""

    def check(name: str, good: bool, passed: str, problem: str) -> CheckOut:
        return CheckOut(
            check=name, status="pass" if good else "fail", detail=passed if good else problem
        )

    checks = [
        check(
            "limits",
            not exceeded,
            "the planned book is inside every limit applied to it",
            f"exceeded by the planned book: {', '.join(exceeded)}",
        ),
        check(
            "operating_envelope",
            not failed,
            f"every configured system check passed{skipped}",
            f"failed: {', '.join(failed)}{skipped}",
        ),
        check(
            "risk_guard",
            not interventions,
            "the guard did not act in the last session",
            f"the guard acted: {', '.join(interventions)}",
        ),
        check(
            "plan_chain",
            verify_chain(result.records),
            "the plan-against-actual records form one intact chain",
            "the chain of plan-against-actual records is broken",
        ),
        check(
            "beats_do_nothing",
            result.metrics.mean_net_return > floor.metrics.mean_net_return,
            "mean net return is above the do-nothing book's on this tape",
            "mean net return is not above the do-nothing book's on this tape",
        ),
        _evaluation_check(rows),
        _gate_card_check(
            [a - b for a, b in zip(result.net_returns[1:], floor.net_returns[1:], strict=True)]
        ),
        CheckOut(check="locked_plan", status="not_run", detail="a preview has no locked plan"),
        CheckOut(
            check="season_registration",
            status="not_run",
            detail="nothing was registered; a season refuses synthetic figures",
        ),
    ]
    metrics = result.metrics
    report = PreviewReportOut(
        scenario=name,
        summary=scenario.summary,
        seed=SEED,
        sessions=SESSIONS,
        session=last.period,
        plan_digest=plan.plan_digest,
        fallback=None if plan.fallback is None else str(plan.fallback),
        risk=RiskOut(
            names_held=len(target),
            gross=math.fsum(target.values()),
            cash=max(0.0, 1.0 - math.fsum(target.values())),
            largest_position=max(target.values(), default=0.0),
            largest_sector=max(by_sector.values(), default=0.0),
            net_volatility_per_session=metrics.net_volatility,
            max_drawdown=metrics.max_drawdown,
            guard_interventions=interventions,
        ),
        turnover_cost=TurnoverCostOut(
            turnover_convention=str(plan.convention),
            cost_bps_per_side=scenario.cost_bps,
            last_turnover=result.turnover[-1],
            last_cost=result.costs[-1],
            last_impact_estimate=impact_cost(
                changes, CAPITAL_USD, volume, volatility, IMPACT_COEFFICIENT
            ),
            impact_coefficient=IMPACT_COEFFICIENT,
            max_participation=max(result.max_participation),
            mean_turnover=metrics.mean_turnover,
            total_cost=metrics.total_cost,
            mean_gross_return=statistics.fmean(result.gross_returns),
            mean_net_return=metrics.mean_net_return,
        ),
        constraints=[
            ConstraintOut(
                limit=f.limit, subject=f.subject, value=f.value, allowed=f.allowed, status=f.status
            )
            for f in findings
        ],
        readiness=ReadinessOut(checks=checks),
    )
    items = tuple(
        PositionOut(
            symbol=symbol,
            sector=sectors[symbol],
            decision=str(plan.decisions.get(symbol, "not_held")),
            previous_weight=held.get(symbol, 0.0),
            target_weight=target.get(symbol, 0.0),
            trade=target.get(symbol, 0.0) - held.get(symbol, 0.0),
            participation=rates.get(symbol, 0.0),
        )
        for symbol in sorted(sectors)
    )
    return report, items


def _study(name: str) -> Callable[[], tuple[Any, tuple]]:
    @_once
    def study() -> tuple[Any, tuple]:
        return _compute(name)

    return study


STUDIES = {name: _study(name) for name in SCENARIOS}  # each is computed once and kept


def check_scenario(name: Any) -> str:
    """A scenario's name. The caller's value is never echoed."""
    if not isinstance(name, str) or name not in SCENARIOS:
        raise ExecutionRefused(
            SCENARIO_UNKNOWN, f"scenario must be one of {', '.join(sorted(SCENARIOS))}"
        )
    return name


def preview(scenario: str, limit: int, offset: int) -> PreviewOut:
    """One scenario's preview. ``mode`` is always ``dry_run``."""
    name = check_scenario(scenario)
    _page((), limit, offset)  # refuse a bad page before any work
    state, missing = "ok", None
    try:
        report, rows = STUDIES[name]()
    except ModuleNotFoundError as error:
        state, missing, report, rows = "not_installed", _missing(error), None, ()
    items, page = _page(rows, limit, offset)
    return PreviewOut(
        mode="dry_run",
        live_execution=LiveExecutionOut(),
        package="tessera-trading-book",
        state=state,
        missing_package=missing,
        note="Dry run on a fixed, seeded synthetic tape with illustrative settings. `items` are "
        "the names in the last session. No order was made and nothing was stored.",
        page=page,
        scenarios=list(SCENARIOS),
        report=report,
        items=items,
    )
