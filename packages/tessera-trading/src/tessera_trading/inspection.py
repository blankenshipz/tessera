"""Read-only views of the Trading research packages: diagnostics, stress, parity, shift benchmark,
evaluation and paper tournament.

**Studies are synthetic and fixed.** Each one runs the package's own functions on one small,
seeded input that is written in this module. It takes no setting from the caller, so its answer is
reproducible, needs no licensed data, and is computed once per process and then kept. The settings
are illustrative and are nobody's pre-registration.

**What is not run is said.** The full parity record, the shift benchmark's elimination screen and
the persistence cut rules take too long for a request. Their views show the figures that were
computed and ``verdict: "not_run"``; none of them can be used where a record is required.

**The tournament is the operator's own record.** Seasons are read from ``<data_root>/tournament``
of the instance's research-data config and from nowhere else, over a read-only connection. Nothing
is registered, committed, voided or scored here.

A sibling package that is not installed gives ``state: "not_installed"``.
"""

from __future__ import annotations

import functools
import json
import math
import os
import random
import sqlite3
import statistics
import threading
from collections.abc import Callable, Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from tessera_control.store import Conflict
from tessera_trading._season_readings import season_reading
from tessera_trading.safety import LiveExecutionOut, Mode

DEFAULT_LIMIT, MAX_LIMIT = 50, 100
MAX_SEASONS = 1000  # season directories looked at
SEASON_ID_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}$"

COST_BPS = 10.0
TRAIN_SESSIONS = 50
RIDGE_PENALTY = 0.01
FLOOR_SEEDS = tuple(range(1, 21))
PARITY_SEED, STRESS_SEED = 24, 7
PANEL_SIZE = {"sessions": 80, "names": 14}  # the least the panel generator accepts
STRESS_SESSIONS, STRESS_NAMES = 120, 8
EVALUATION_SEED, EVALUATION_SESSIONS, EVALUATION_NAMES = 11, 80, 40
EVALUATION_IC_WINDOW = 20
EVALUATION_WINDOWS = {  # shortened: the package's defaults need more than a year of sessions
    "momentum_lookback": 10,
    "momentum_skip": 2,
    "reversal_lookback": 3,
    "volatility_lookback": 10,
}

DIAGNOSTICS_PREREG = {
    "format": "tessera-trading-diagnostics-prereg-v1",
    "evidence": "synthetic",
    **PANEL_SIZE,
    "panel_ic": 0.4,
    "half_lives": [5.0],
    "phis": [0.7],
    "seeds": [1],
    "keep_share_of_cells": 0.8,
    "ic_leads": [1, 2, 5],
    "capture_ratio_proxy": None,
    "response_latency_proxy": None,
    "weight_1": 0.5,
    "weight_5": 0.5,
    "change_penalty": None,
    "smoothing_factors": [0.2, 0.5, 1.0],
    "turnover_match_tolerance": 0.05,
}
SHIFTBENCH_PREREG = {
    "format": "tessera-trading-shiftbench-prereg-v1",
    "seed": 7,
    **PANEL_SIZE,
    "panel_ic": 0.1,
    "panel_half_life": 6.0,
    "panel_phi": 0.8,
    "panel_reducible_share": 0.7,
    "panel_log_vol_sd": 0.3,
    "panel_universe_size": 8,
    "shift_grid": [
        {"type": "signal_loading", "onset": 60, "magnitudes": [2.0], "duration": None},
        {"type": "signal_loading", "onset": 15, "magnitudes": [2.0], "duration": 15},
    ],
    "b_minimum_detectable_difference": 0.01,
    "b_no_shift_margin": 0.02,
    "c_crps_margin": 0.03,
    "c_qlike_margin": 0.04,
    "c_tail_threshold": 0.05,
    "c_pit_tail_tolerance": 0.02,
    "d_crps_threshold": 0.06,
    "d_coverage_tolerance": 0.07,
    "d_no_shift_margin": 0.08,
    "d_state_shift_tie_strength": 0.6,
    "d_fallback_day_share": 0.4,
    "d_shift_type_rule": "all_types_must_pass",
    "nominal_coverage": 0.9,
    "d_pair_when_b_cut_no_shift": "replay_if_pair_no_shift_within_margin",
    "rollback_cusum_threshold": 5.0,
    "rollback_cusum_scale": 1.5,
    "rollback_cusum_allowance": 0.25,
    "b_rls_forgetting": 0.99,
    "b_rls_ridge": 1.25,
    "b_daily_move_cap": 0.15,
    "a_frozen_sessions": 40,
    "long_window_sessions": 55,
    "d_recent_window": 10,
}


# -- schemas -------------------------------------------------------------------------------


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PageOut(_Out):
    total: int
    limit: int
    offset: int
    next_offset: int | None


class ViewOut(_Out):
    """What every view carries. ``report`` is null unless ``state`` is ``ok``."""

    mode: Mode
    live_execution: LiveExecutionOut
    package: str
    state: Literal["ok", "not_installed"]
    missing_package: str | None = None  # the package itself, or one it needs
    evidence: Literal["synthetic"] = "synthetic"
    note: str
    page: PageOut


class CellOut(_Out):
    half_life: float
    phi: float
    seed: int


class PreregReportOut(_Out):
    format: str
    digest: str
    sessions: int
    names: int
    panel_ic: float
    keep_share_of_cells: float
    ic_leads: list[int]
    weight_1: float
    weight_5: float
    smoothing_factors: list[float]
    turnover_match_tolerance: float


class PreregViewOut(ViewOut):
    report: PreregReportOut | None
    items: list[CellOut]


class FloorOut(_Out):
    """The same metric on seeded random rankings."""

    rankings: int
    undefined: int
    mean: float | None
    q05: float | None
    q95: float | None


class LeadOut(_Out):
    lead: int
    mean: float | None
    days: int
    skipped: int
    floor: FloorOut


class TimingReportOut(_Out):
    prereg_digest: str
    stale_score_ic: float | None
    stale_score_share_covered: float
    stale_score_floor: FloorOut


class TimingViewOut(ViewOut):
    report: TimingReportOut | None
    items: list[LeadOut]


class ObjectiveOut(_Out):
    objective: str
    cell: CellOut
    training_rows: int
    training_sessions: int
    ic: float | None
    ic_days: int
    phi: float | None
    turnover: float
    cost: float
    break_even_ic: float | None


class PersistenceReportOut(_Out):
    prereg_digest: str
    report_digest: str
    train_sessions: int
    ridge_penalty: float
    cost_bps_per_side: float
    verdict: Literal["not_run"] = "not_run"


class PersistenceViewOut(ViewOut):
    report: PersistenceReportOut | None
    items: list[ObjectiveOut]


class StressRunOut(_Out):
    """One replay. A fault ``passed`` when the guard and the kill switch fired on it."""

    name: str
    kind: str
    label: Literal["synthetic", "resampled"]
    outcome: str
    reasons: list[str]
    guard_fired: bool
    guard_reasons: list[str]
    kill_switch_fired: bool
    sessions_to_fire: int | None  # faults only
    net_return: float | None  # simulated, on a synthetic tape; null for a fault
    max_drawdown: float | None
    turnover: float | None


class StressReportOut(_Out):
    engine: Literal["reference"]
    record_digest: str
    seed: int
    sessions: int
    names: int
    failed: int
    fragility_outcome: str
    fragile_settings: list[str]
    gate_verdict: Literal[False]


class StressViewOut(ViewOut):
    report: StressReportOut | None
    items: list[StressRunOut]


class ParityModelOut(_Out):
    model: str
    sessions: int
    pairs_compared: int
    missing_pairs: int
    max_abs_difference: float | None  # null when a pair is missing from one path
    train_serve_equal: bool
    rerun_equal: bool


class ParityReportOut(_Out):
    panel_digest: str
    panel_seed: int
    verdict: Literal["not_run"] = "not_run"


class ParityViewOut(ViewOut):
    report: ParityReportOut | None
    items: list[ParityModelOut]


class ContestantOut(_Out):
    contestant: str
    mean_ic: float
    cost_of_adapting: float


class ShiftbenchReportOut(_Out):
    prereg_digest: str
    panel_digest: str
    case: Literal["no_shift"] = "no_shift"
    arm: str
    scored_sessions: int
    fallback_share: float
    verdict: Literal["not_run"] = "not_run"


class ShiftbenchViewOut(ViewOut):
    report: ShiftbenchReportOut | None
    items: list[ContestantOut]


class EvaluationSeriesOut(_Out):
    """One of the package's three fixed views, in its fixed report order."""

    position: int
    view: str
    weighting: Literal["market_cap", "equal"]
    cost_bps: float
    dates: int
    mean_gross_return: float
    mean_net_return: float
    stdev_net_return: float | None
    cumulative_net_return: float
    mean_traded: float


class CohortsOut(_Out):
    mean_decile_gap: float
    share_of_dates_positive: float
    worst_drawdown: float
    mean_ic: float
    stdev_ic: float | None
    ic_days: int
    rolling_window: int
    rolling_lowest_mean_ic: float | None


class ControlsOut(_Out):
    alpha: float
    alpha_t: float | None
    observations: int
    hac_lag: int
    r_squared: float | None
    controls_complete: bool
    applied: list[str]


class SkillPairOut(_Out):
    a: str
    b: str
    status: Literal["compared", "no_common_support"]
    common_pairs: int
    relative_skill: float | None


class EvaluationReportOut(_Out):
    record_schema: str
    record_digest: str
    seed: int
    sessions: int
    names: int
    sections: list[str]
    sections_absent: list[str]
    point_in_time_checked: bool
    dates_below_top_names: int
    cohorts: CohortsOut
    controls: ControlsOut
    relative_skill: list[SkillPairOut]
    verdict: Literal["not_run"] = "not_run"


class EvaluationViewOut(ViewOut):
    report: EvaluationReportOut | None
    items: list[EvaluationSeriesOut]


class TournamentViewOut(_Out):
    mode: Mode
    live_execution: LiveExecutionOut
    package: str
    state: Literal[
        "ok", "not_installed", "not_configured", "config_invalid", "season_not_found", "refused"
    ]
    missing_package: str | None = None
    problem: str | None = None  # the ledger's own refusal code, or ledger_unreadable
    evidence: Literal["live_paper_descriptive"] = "live_paper_descriptive"
    note: str
    page: PageOut


class SeasonOut(_Out):
    season_id: str
    state: Literal["ok", "refused"]
    problem: str | None
    started: bool | None
    promotable: bool | None
    contestants: int | None
    scored_days: int | None
    void_days: int | None


class SeasonsViewOut(TournamentViewOut):
    truncated: bool
    items: list[SeasonOut]


class RankingOut(_Out):
    """``rank`` orders the mean daily score, ties sharing a rank. It is null without a score."""

    rank: int | None
    contestant_id: str
    label: str
    mean_score: float | None
    scored_days: int
    eligible: bool
    covered_share: float
    non_void_days: int


class SeasonReportOut(_Out):
    season_id: str
    started: bool
    promotable: bool
    gate_card_digest: str
    universe_count: int
    chain_verified: Literal[True]
    ledger_rows: int
    head_seq: int
    head_entry_hash: str
    scheduled_days: int
    scored_days: int
    void_days: int
    scorers: list[str]


class RankingsViewOut(TournamentViewOut):
    report: SeasonReportOut | None
    items: list[RankingOut]


# -- shared --------------------------------------------------------------------------------


def _page(rows: Sequence[Any], limit: int, offset: int) -> tuple[list[Any], PageOut]:
    if not (1 <= limit <= MAX_LIMIT and offset >= 0):
        raise Conflict(f"page_invalid: limit is 1 to {MAX_LIMIT} and offset is at least 0")
    end = offset + limit
    following = end if end < len(rows) else None
    page = PageOut(total=len(rows), limit=limit, offset=offset, next_offset=following)
    return list(rows[offset:end]), page


def _missing(error: ModuleNotFoundError) -> str:
    """The absent Trading distribution. Any other failed import is a defect and is raised."""
    name = (error.name or "").partition(".")[0]
    if not name.startswith("tessera_trading_"):
        raise error
    return name.replace("_", "-")


_COMPUTE = threading.Lock()  # one study at a time, whoever asks


def _once(study: Callable[[], tuple[Any, tuple]]) -> Callable[[], tuple[Any, tuple]]:
    """A study has no input, so its first answer is kept. A failure is not."""
    kept = functools.lru_cache(maxsize=1)(study)

    @functools.wraps(study)
    def call() -> tuple[Any, tuple]:
        with _COMPUTE:
            return kept()

    return call


def _view(
    model: type[ViewOut],
    package: str,
    note: str,
    study: Callable[[], tuple[Any, tuple]],
    mode: Mode,
    limit: int,
    offset: int,
) -> Any:
    _page((), limit, offset)  # refuse a bad page before any work
    state, missing = "ok", None
    try:
        report, rows = study()
    except ModuleNotFoundError as error:
        state, missing, report, rows = "not_installed", _missing(error), None, ()
    items, page = _page(rows, limit, offset)
    return model(
        mode=mode,
        live_execution=LiveExecutionOut(),
        package=package,
        state=state,
        missing_package=missing,
        note=note,
        page=page,
        report=report,
        items=items,
    )


# -- diagnostics ---------------------------------------------------------------------------


def _diagnostics_prereg() -> Any:
    from tessera_trading_diagnostics import Prereg

    return Prereg.from_mapping(DIAGNOSTICS_PREREG)


def _cell(cell: Any) -> CellOut:
    return CellOut(half_life=cell.half_life, phi=cell.phi, seed=cell.seed)


@_once
def _prereg_study() -> tuple[Any, tuple]:
    prereg = _diagnostics_prereg()
    body = prereg.to_mapping()
    fields = set(PreregReportOut.model_fields) - {"digest"}
    report = PreregReportOut(digest=prereg.digest, **{name: body[name] for name in fields})
    return report, tuple(_cell(cell) for cell in prereg.cells)


def _floor(floor: Any) -> FloorOut:
    return FloorOut(
        rankings=len(floor.seeds),
        undefined=floor.undefined,
        mean=floor.mean,
        q05=floor.q05,
        q95=floor.q95,
    )


@_once
def _timing_study() -> tuple[Any, tuple]:
    from tessera_trading_book import BookLimits
    from tessera_trading_diagnostics.smoothing_control import card_book
    from tessera_trading_diagnostics.timing_ic import synthetic_inputs, timing_ic
    from tessera_trading_panel.synth import ARMS

    prereg = _diagnostics_prereg()
    inputs = synthetic_inputs(
        prereg, prereg.cells[0], ARMS[0], config=card_book(COST_BPS), limits=BookLimits()
    )
    found = timing_ic(prereg, inputs, floor_seeds=FLOOR_SEEDS)
    stale = found.stale_score
    report = TimingReportOut(
        prereg_digest=found.prereg_digest,
        stale_score_ic=stale.result.value,
        stale_score_share_covered=stale.result.share_covered,
        stale_score_floor=_floor(stale.floor),
    )
    return report, tuple(
        LeadOut(
            lead=row.lead,
            mean=row.mean,
            days=row.days,
            skipped=row.skipped,
            floor=_floor(row.floor),
        )
        for row in found.by_lead
    )


@_once
def _persistence_study() -> tuple[Any, tuple]:
    from tessera_trading_book import BookLimits
    from tessera_trading_diagnostics.persistence import ModelSetup, run_persistence
    from tessera_trading_diagnostics.smoothing_control import card_book

    prereg = _diagnostics_prereg()
    found = run_persistence(
        prereg,
        expected_digest=prereg.digest,
        setup=ModelSetup(TRAIN_SESSIONS, RIDGE_PENALTY),
        config=card_book(COST_BPS),
        limits=BookLimits(),
    )
    report = PersistenceReportOut(
        prereg_digest=found.prereg_digest,
        report_digest=found.digest,
        train_sessions=TRAIN_SESSIONS,
        ridge_penalty=RIDGE_PENALTY,
        cost_bps_per_side=COST_BPS,
    )
    return report, tuple(
        ObjectiveOut(
            objective=item.objective,
            cell=_cell(row.cell),
            training_rows=item.training_rows,
            training_sessions=item.training_sessions,
            ic=item.measures.ic,
            ic_days=item.measures.ic_days,
            phi=item.measures.phi,
            turnover=item.measures.turnover,
            cost=item.measures.cost,
            break_even_ic=item.measures.break_even_ic,
        )
        for row in found.cells
        for item in row.objectives
    )


_DIAGNOSTICS = "tessera-trading-diagnostics"
_FIXED = "Fixed, seeded synthetic input with illustrative settings."


def prereg_view(mode: Mode, limit: int, offset: int) -> PreregViewOut:
    note = f"{_FIXED} The pre-registration the timing and persistence views use, and its cells."
    return _view(PreregViewOut, _DIAGNOSTICS, note, _prereg_study, mode, limit, offset)


def timing_view(mode: Mode, limit: int, offset: int) -> TimingViewOut:
    note = f"{_FIXED} Rank IC by lead beside random rankings. A diagnostic, never a gate number."
    return _view(TimingViewOut, _DIAGNOSTICS, note, _timing_study, mode, limit, offset)


def persistence_view(mode: Mode, limit: int, offset: int) -> PersistenceViewOut:
    note = (
        f"{_FIXED} Measures by objective. The smoothing control and its cut rules were not run; "
        "`tessera trading diagnostics persistence` runs them."
    )
    return _view(PersistenceViewOut, _DIAGNOSTICS, note, _persistence_study, mode, limit, offset)


# -- stress --------------------------------------------------------------------------------


def _stress_bundle() -> dict[str, Any]:
    rng, day, rows = random.Random(STRESS_SEED), date(2021, 1, 4), []
    while len(rows) < STRESS_SESSIONS:
        if day.weekday() < 5:
            values = {f"SYN{index:02d}": rng.gauss(0.0, 0.01) for index in range(STRESS_NAMES)}
            rows.append({"session": day.isoformat(), "values": values})
        day += timedelta(days=1)
    return {
        "format": "tessera-trading-stress-run-v1",
        "seed": STRESS_SEED,
        "tape": {"kind": "returns", "rows": rows},
        "resample": {"paths": 3},
        "faults": [{"kind": kind} for kind in ("stale_data", "missing_prices", "runaway_trading")],
        "fragility": True,
    }


def _stress_run(result: dict[str, Any]) -> StressRunOut:
    detail, metrics = result["detail"], result["metrics"] or {}
    if "guard" in detail:  # an injected fault
        guard, switch = detail["guard"] or {}, detail["kill_switch"] or {}
        fired, reasons = bool(guard.get("fired")), guard.get("reasons", [])
        killed, wait = bool(switch.get("fired")), guard.get("sessions_to_fire")
    else:
        steps = detail["guard_fired"]
        fired, killed, wait = bool(steps), bool(detail["kill_switch_on"]), None
        reasons = sorted({code for step in steps for code in step["reasons"]})
    return StressRunOut(
        name=result["name"],
        kind=result["kind"],
        label=result["label"],
        outcome=result["outcome"],
        reasons=result["reasons"],
        guard_fired=fired,
        guard_reasons=reasons,
        kill_switch_fired=killed,
        sessions_to_fire=wait,
        net_return=metrics.get("net_return"),
        max_drawdown=metrics.get("max_drawdown"),
        turnover=metrics.get("turnover"),
    )


@_once
def _stress_study() -> tuple[Any, tuple]:
    from tessera_trading_stress.cli import stress_bundle

    record = stress_bundle(_stress_bundle())
    payload = record["payload"]
    report = StressReportOut(
        engine=payload["engine"],
        record_digest=record["record_digest"],
        seed=payload["seed"],
        sessions=STRESS_SESSIONS,
        names=STRESS_NAMES,
        failed=payload["failed"],
        fragility_outcome=payload["fragility"]["outcome"],
        fragile_settings=payload["fragility"]["fragile"],
        gate_verdict=record["gate_verdict"],
    )
    return report, tuple(_stress_run(result) for result in payload["results"])


def stress_view(mode: Mode, limit: int, offset: int) -> StressViewOut:
    note = (
        f"{_FIXED} It stresses the package's small reference engine, so it is evidence about the "
        "harness and about no other guard or strategy. No named crisis was replayed."
    )
    return _view(StressViewOut, "tessera-trading-stress", note, _stress_study, mode, limit, offset)


# -- parity --------------------------------------------------------------------------------


@_once
def _parity_study() -> tuple[Any, tuple]:
    from tessera_trading_panel import SynthSpec, synthesize
    from tessera_trading_parity.harness import (
        compare_rerun,
        max_abs_difference,
        missing_pairs,
        rerun_paths,
        run_paths,
    )
    from tessera_trading_parity.reference_model import failing_reference_model, reference_model

    panel = synthesize(SynthSpec(seed=PARITY_SEED, **PANEL_SIZE))
    rows = []
    for name, factory in (("reference", reference_model), ("failing", failing_reference_model)):
        outputs = run_paths(factory(), panel)
        difference = max_abs_difference(outputs.train, outputs.serve)
        missing = len(missing_pairs(outputs.train, outputs.serve))
        paired = sum(len(set(train) & set(serve)) for _day, train, serve in outputs.aligned())
        rows.append(
            ParityModelOut(
                model=name,
                sessions=len(outputs.sessions),
                pairs_compared=paired,
                missing_pairs=missing,
                max_abs_difference=difference if math.isfinite(difference) else None,
                train_serve_equal=outputs.train == outputs.serve,
                rerun_equal=compare_rerun(
                    outputs, rerun_paths(outputs, factory, panel)
                ).bitwise_equal,
            )
        )
    return ParityReportOut(panel_digest=panel.digest, panel_seed=PARITY_SEED), tuple(rows)


def parity_view(mode: Mode, limit: int, offset: int) -> ParityViewOut:
    note = (
        f"{_FIXED} Training against day-by-day serving forecasts for the two built-in models; "
        "`failing` differs on purpose. Decision flips, perturbations and the tabular control were "
        "not run, so this is not a parity record; `tessera trading parity run` makes one."
    )
    return _view(ParityViewOut, "tessera-trading-parity", note, _parity_study, mode, limit, offset)


# -- shift benchmark -----------------------------------------------------------------------


@_once
def _shiftbench_study() -> tuple[Any, tuple]:
    from tessera_trading_panel.synth import ARMS
    from tessera_trading_shiftbench import Prereg
    from tessera_trading_shiftbench.measures import measure_no_shift
    from tessera_trading_shiftbench.result import panel_digest

    prereg = Prereg.from_mapping(SHIFTBENCH_PREREG)
    found = measure_no_shift(prereg, ARMS[0])
    report = ShiftbenchReportOut(
        prereg_digest=prereg.digest,
        panel_digest=panel_digest(prereg),
        arm=found["arm"],
        scored_sessions=found["d_pair"]["scored_sessions"],
        fallback_share=found["d_pair"]["fallback_share"],
    )
    return report, tuple(
        ContestantOut(
            contestant=name,
            mean_ic=row["mean_ic"],
            cost_of_adapting=row["cost_of_adapting"],
        )
        for name, row in found["updaters"].items()
    )


def shiftbench_view(mode: Mode, limit: int, offset: int) -> ShiftbenchViewOut:
    note = (
        f"{_FIXED} What each contestant loses against the frozen one when no shift is planted. "
        "The planted shifts and the elimination rules were not run, so nothing is cut or survives "
        "here; `tessera trading shiftbench run` runs the screen."
    )
    return _view(
        ShiftbenchViewOut,
        "tessera-trading-shiftbench",
        note,
        _shiftbench_study,
        mode,
        limit,
        offset,
    )


# -- evaluation ----------------------------------------------------------------------------


def synthetic_sessions(count: int, first: date = date(2021, 1, 4)) -> list[str]:
    """``count`` weekdays, as ISO dates."""
    days = (first + timedelta(days=offset) for offset in range(2 * count + 7))
    return [day.isoformat() for day in days if day.weekday() < 5][:count]


def rank_ic(scores: Sequence[float], returns: Sequence[float]) -> float:
    """Spearman's correlation of two untied lists."""

    def ranks(values: Sequence[float]) -> list[float]:
        order = sorted(range(len(values)), key=values.__getitem__)
        out = [0.0] * len(values)
        for rank, index in enumerate(order):
            out[index] = float(rank)
        return out

    return statistics.correlation(ranks(scores), ranks(returns))


def _evaluation_panel() -> tuple[list[dict], list[dict], dict[str, list[dict]], list[dict]]:
    """Scored rows, factor rows, each contestant's losses and the daily IC."""
    rng, names = random.Random(EVALUATION_SEED), range(EVALUATION_NAMES)
    days = synthetic_sessions(EVALUATION_SESSIONS + 1)
    caps = [1e9 * (1 + index) for index in names]
    scored, factor_rows, ics = [], [], []
    losses: dict[str, list[dict]] = {"signal": [], "noise": [], "zero": []}
    signal = [0.0 for _ in names]  # what was known the day before
    for number, day in enumerate(days):
        market = rng.gauss(0.0003, 0.008)
        earned = [market + 0.004 * signal[i] + rng.gauss(0.0, 0.012) for i in names]
        for i in names:
            caps[i] *= 1 + earned[i]
            factor_rows.append(
                {
                    "date": day,
                    "instrument": f"SYN{i:02d}",
                    "return": earned[i],
                    "market_cap": caps[i],
                    "known_at": f"{day}T21:00:00Z",
                    "sector": f"sector_{i % 2}",
                    "synthetic": True,
                }
            )
        if number:
            before = days[number - 1]
            for i, row in enumerate(scored[-EVALUATION_NAMES:]):
                row["forward_return"], row["return_date"] = earned[i], day
                guesses = {"signal": 0.004 * signal[i], "noise": rng.gauss(0.0, 0.004), "zero": 0.0}
                key = {"date": before, "instrument": row["instrument"], "synthetic": True}
                for name, guess in guesses.items():
                    losses[name].append({**key, "loss": (earned[i] - guess) ** 2})
            ics.append({"date": before, "value": rank_ic(signal, earned), "synthetic": True})
        if number == EVALUATION_SESSIONS:
            break
        signal = [rng.gauss(0.0, 1.0) for _ in names]
        for i in names:
            scored.append(
                {
                    "date": day,
                    "instrument": f"SYN{i:02d}",
                    "score": signal[i],
                    "market_cap": caps[i],
                    "dollar_volume": caps[i] * rng.uniform(0.002, 0.01),
                    "known_at": f"{day}T21:00:00Z",
                    "decision_time": f"{day}T21:30:00Z",
                    "synthetic": True,
                }
            )
    return scored, factor_rows, losses, ics


@_once
def _evaluation_study() -> tuple[Any, tuple]:
    import tessera_trading_evaluation as evaluation

    scored, factor_rows, losses, ics = _evaluation_panel()
    section = evaluation.evaluation_views(scored)
    strategy = evaluation.strategy_from_view(section)
    factors = evaluation.factor_returns(
        factor_rows,
        decision_time=factor_rows[-1]["known_at"],
        windows=evaluation.FactorWindows(**EVALUATION_WINDOWS),
    )
    controls = evaluation.control_regression(strategy, factors)
    cohorts = {
        "decile_gap": evaluation.decile_gap(scored),
        "worst_drawdown": evaluation.worst_drawdown(strategy),
        "ic_stability": evaluation.ic_stability(ics, window=EVALUATION_IC_WINDOW),
    }
    skill = evaluation.relative_skill_table(losses)
    sections = {
        "views": section,
        "controls": controls,
        "cohorts": cohorts,
        "relative_skill": skill,
    }
    # "replay" is the package's class for reconstructed inputs; the record is labelled synthetic.
    sealed = evaluation.seal(
        evaluation.build_record(sections, evidence_class="replay", synthetic=True)
    )
    record, gap, stability = sealed["record"], cohorts["decile_gap"], cohorts["ic_stability"]
    report = EvaluationReportOut(
        record_schema=record["schema"],
        record_digest=sealed["sha256"],
        seed=EVALUATION_SEED,
        sessions=EVALUATION_SESSIONS,
        names=EVALUATION_NAMES,
        sections=list(sections),
        sections_absent=record["sections_absent"],
        point_in_time_checked=section["point_in_time_checked"],
        dates_below_top_names=section["dates_below_top_names"],
        cohorts=CohortsOut(
            mean_decile_gap=gap["mean_gap"],
            share_of_dates_positive=gap["share_of_dates_positive"],
            worst_drawdown=cohorts["worst_drawdown"]["worst_drawdown"],
            mean_ic=stability["mean_ic"],
            stdev_ic=stability["stdev_ic"],
            ic_days=stability["days"],
            rolling_window=stability["rolling"]["window"],
            rolling_lowest_mean_ic=stability["rolling"].get("lowest_mean"),
        ),
        controls=ControlsOut(
            alpha=controls["alpha"]["estimate"],
            alpha_t=controls["alpha"]["t_stat"],
            observations=controls["observations"],
            hac_lag=controls["standard_errors"]["lag"],
            r_squared=controls["r_squared"],
            controls_complete=controls["controls_complete"],
            applied=[k for k, v in controls["controls"].items() if v["status"] == "applied"],
        ),
        relative_skill=[
            SkillPairOut(
                a=pair["a"],
                b=pair["b"],
                status=pair["status"],
                common_pairs=pair["support"]["common"]["pairs"],
                relative_skill=pair.get("relative_skill"),
            )
            for pair in skill["pairs"]
        ],
    )
    fields = EvaluationSeriesOut.model_fields
    return report, tuple(
        EvaluationSeriesOut(**{name: view[name] for name in fields}) for view in section["views"]
    )


def evaluation_view(mode: Mode, limit: int, offset: int) -> EvaluationViewOut:
    note = (
        f"{_FIXED} The three fixed views in report order, with factor controls, cohorts and "
        "relative skill. The panel is far smaller than the 500 names the first view is meant "
        "for, and the factor windows are shortened to fit it. Descriptive: no gate was run."
    )
    return _view(
        EvaluationViewOut,
        "tessera-trading-evaluation",
        note,
        _evaluation_study,
        mode,
        limit,
        offset,
    )


# -- tournament ----------------------------------------------------------------------------

_TOURNAMENT_NOTE = (
    "Descriptive paper record: it decides nothing. Read from the instance's configured data root; "
    "nothing is registered, committed or scored here."
)


class _Refused(Exception):
    """A tournament state other than ``ok``."""

    def __init__(self, state: str, problem: str | None = None) -> None:
        super().__init__(state)
        self.state, self.problem = state, problem


def _seasons_root(store: Any) -> Path:
    try:
        root = Path(store.data_config().data_root)
    except Conflict as error:
        missing = str(error).startswith("data_not_configured")
        raise _Refused("not_configured" if missing else "config_invalid") from None
    if not root.is_absolute():
        raise _Refused("config_invalid")
    return root


def _read_ledger(root: Path, season_id: str, read: Callable[[Any], Any]) -> Any:
    """``read(ledger)`` over one read-only snapshot. A linked season is not followed."""
    from tessera_trading_tournament.records import TournamentRefused
    from tessera_trading_tournament.season_ledger import SeasonLedger, ledger_path

    class ReadOnlyLedger(SeasonLedger):
        def __init__(self, path: Path, clock: Any = None) -> None:
            super().__init__(Path(":memory:"), clock)
            self._connection.close()
            self.path = path
            self._connection = sqlite3.connect(
                path.as_uri() + "?mode=ro", uri=True, isolation_level=None, timeout=5
            )
            self._connection.row_factory = sqlite3.Row
            self._connection.execute("BEGIN")

    try:
        path = ledger_path(root, season_id)
        if path.is_symlink() or path.parent.is_symlink() or path.parent.parent.is_symlink():
            raise _Refused("season_not_found")
        with ReadOnlyLedger.open(root, season_id) as ledger:
            return read(ledger)
    except TournamentRefused as error:
        if error.code in {"season_not_found", "season_id_invalid"}:
            raise _Refused("season_not_found") from None
        raise _Refused("refused", error.code) from None
    except (sqlite3.Error, OSError, ValueError, LookupError, TypeError):
        raise _Refused("refused", "ledger_unreadable") from None


def _read_kept_ledger(root: Path, season_id: str, read: Callable[[Any], Any]) -> Any:
    """As :func:`_read_ledger`, but the ledger is not opened while it is as it was when the same
    ``read`` was last made of it (``_season_readings.py``, which says what ``read`` may be)."""
    from tessera_trading_tournament.records import TournamentRefused
    from tessera_trading_tournament.season_ledger import ledger_path

    def load(wrapped: Callable[[Any], Any]) -> Any:
        return _read_ledger(root, season_id, wrapped)

    try:
        path = ledger_path(root, season_id)
    except TournamentRefused:
        return load(read)  # which says what is wrong
    return season_reading(path, read, load)


def _season_ids(root: Path) -> tuple[list[str], bool]:
    found: list[str] = []
    try:
        with os.scandir(root / "tournament") as entries:
            for entry in entries:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                if len(found) == MAX_SEASONS:
                    return sorted(found), True
                found.append(entry.name)
    except FileNotFoundError:
        pass
    except OSError:
        raise _Refused("refused", "ledger_unreadable") from None
    return sorted(found), False


def _season_row(root: Path, season_id: str) -> SeasonOut:
    def read(ledger: Any) -> SeasonOut:
        return SeasonOut(
            season_id=season_id,
            state="ok",
            problem=None,
            started=ledger.started,
            promotable=ledger.gate_card.promotable,
            contestants=len(ledger.rows("contestants")),
            scored_days=len({row["trading_date"] for row in ledger.rows("daily_scores")}),
            void_days=len(ledger.rows("void_days")),
        )

    try:
        return _read_ledger(root, season_id, read)
    except _Refused as refused:
        return SeasonOut(
            season_id=season_id,
            state="refused",
            problem=refused.problem or refused.state,
            started=None,
            promotable=None,
            contestants=None,
            scored_days=None,
            void_days=None,
        )


def _tournament(model: type[TournamentViewOut], mode: Mode, state: str, **fields: Any) -> Any:
    return model(
        mode=mode,
        live_execution=LiveExecutionOut(),
        package="tessera-trading-tournament",
        state=state,
        note=_TOURNAMENT_NOTE,
        **fields,
    )


def seasons_view(store: Any, mode: Mode, limit: int, offset: int) -> SeasonsViewOut:
    """The seasons under the configured data root. Only the page's ledgers are opened."""
    _, page = _page((), limit, offset)
    empty = {"page": page, "truncated": False, "items": []}
    try:
        import tessera_trading_tournament.season_ledger  # noqa: F401 - is it installed

        root = _seasons_root(store)
        names, truncated = _season_ids(root)
        chosen, page = _page(names, limit, offset)
        items = [_season_row(root, name) for name in chosen]
    except ModuleNotFoundError as error:
        return _tournament(
            SeasonsViewOut, mode, "not_installed", missing_package=_missing(error), **empty
        )
    except _Refused as refused:
        return _tournament(SeasonsViewOut, mode, refused.state, problem=refused.problem, **empty)
    return _tournament(SeasonsViewOut, mode, "ok", page=page, truncated=truncated, items=items)


def _rankings(ledger: Any) -> tuple[SeasonReportOut, list[RankingOut]]:
    from tessera_trading_tournament.eligibility import assess_eligibility

    chain, summary = ledger.verify_chain(), ledger.summary()
    scores = ledger.rows("daily_scores")
    values: dict[str, list[float]] = {}
    for row in scores:
        values.setdefault(row["contestant_id"], []).append(row["value"])
    means = {ident: statistics.fmean(found) for ident, found in values.items()}
    rows = []
    for contestant in ledger.rows("contestants"):
        ident = contestant["contestant_id"]
        eligibility, mean = assess_eligibility(ledger, ident), means.get(ident)
        rows.append(
            RankingOut(
                rank=None if mean is None else 1 + sum(m > mean for m in means.values()),
                contestant_id=ident,
                label=contestant["label"],
                mean_score=mean,
                scored_days=len(values.get(ident, [])),
                eligible=eligibility["eligible"],
                covered_share=eligibility["covered_share"],
                non_void_days=eligibility["non_void_days"],
            )
        )
    rows.sort(key=lambda r: (r.rank is None, r.rank or 0, r.contestant_id))
    report = SeasonReportOut(
        season_id=summary["season_id"],
        started=summary["started"],
        promotable=summary["promotable"],
        gate_card_digest=summary["gate_card_digest"],
        universe_count=summary["universe_count"],
        chain_verified=chain["verified"],
        ledger_rows=chain["rows"],
        head_seq=chain["head"]["seq"],
        head_entry_hash=chain["head"]["entry_hash"],
        scheduled_days=len(ledger.schedule),
        scored_days=len({row["trading_date"] for row in scores}),
        void_days=len(ledger.rows("void_days")),
        scorers=sorted({row["scorer"] for row in scores}),
    )
    return report, rows


def rankings_view(
    store: Any, season_id: str, mode: Mode, limit: int, offset: int
) -> RankingsViewOut:
    """One season: its verified chain, and its contestants by mean daily score."""
    _, page = _page((), limit, offset)
    empty = {"page": page, "report": None, "items": []}
    try:
        import tessera_trading_tournament.season_ledger  # noqa: F401 - is it installed

        report, rows = _read_ledger(_seasons_root(store), season_id, _rankings)
    except ModuleNotFoundError as error:
        return _tournament(
            RankingsViewOut, mode, "not_installed", missing_package=_missing(error), **empty
        )
    except _Refused as refused:
        return _tournament(RankingsViewOut, mode, refused.state, problem=refused.problem, **empty)
    items, page = _page(rows, limit, offset)
    return _tournament(RankingsViewOut, mode, "ok", page=page, report=report, items=items)


# -- text ----------------------------------------------------------------------------------


def render_text(view: BaseModel) -> str:
    """Any view as text: the state, the report's fields, then one line an item."""
    body = view.model_dump(mode="json")

    def text(value: Any) -> str:
        return value if isinstance(value, str) else json.dumps(value)

    page = body["page"]
    lines = [
        f"{body['package']}: {body['state']} (mode: {body['mode']}, evidence: {body['evidence']})",
        f"live execution: {body['live_execution']['status']}",
        body["note"],
    ]
    for name in ("missing_package", "problem"):
        if body.get(name):
            lines.append(f"{name}: {body[name]}")
    if body.get("report"):
        lines += [f"{name}: {text(value)}" for name, value in body["report"].items()]
    lines.append(f"items {len(body['items'])} of {page['total']} from {page['offset']}:")
    for item in body["items"]:
        lines.append("  " + ", ".join(f"{name}={text(value)}" for name, value in item.items()))
    if page["next_offset"] is not None:
        lines.append(f"more: --offset {page['next_offset']}")
    return "\n".join(lines)
