"""The grid runner and the measures. Numbers only: no verdict is given here.

:func:`run_measures` returns one JSON-ready dict. ``cells`` has one entry per arm, grid entry and
magnitude, each on the recurring panel of ``contestants_d.d_panel``. ``no_shift`` has one entry per
arm. Only the D pair reads the market state, so everything else is the same in both arms.

**Episode.** The rank measures of a cell read the sessions from the entry's onset to the end of
its episode (or of the panel). A grid entry that starts before the first scored session only
primes later ones: nobody is scored at its onset, so it has no cell and is listed under
``unscored_entries``. The D pair and the risk heads are scored on every scored session of the
panel, fallback days included ("unweighted over the full sample", page 29).

**Oracle.** One fixed linear layer fitted with hindsight to the episode's own labels. It is an
in-sample benchmark that no contestant can match in practice, not a forecast.

**Signs.** Regret and cost are positive when the contestant is worse. ``advantage_over_frozen`` is
positive when it is better than A. A ``*_minus_*`` score difference is negative when the first is
better, because CRPS and QLIKE are losses.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from statistics import median
from typing import Any

from tessera_trading_panel import Shift
from tessera_trading_panel.synth import ARMS, SYNTHETIC

from .contestants_basic import (
    FROZEN_RIDGE,
    MATURITY_LAG,
    ShiftPanel,
    Track,
    build_shift_panel,
    dot,
    ridge_fit,
    run_frozen,
    run_long_window_frozen,
    run_rls,
    session_ics,
)
from .contestants_c import (
    RiskScore,
    RollbackResult,
    detect_rollback,
    pit_shape,
    run_frozen_risk,
    run_prioritised_risk,
    run_uniform_risk,
    score_risk,
    tail_days,
)
from .contestants_d import DRun, d_panel, recurring_shifts, run_d_pair
from .prereg import PlantedShift, Prereg, ShiftBenchRefused

# Fixed definitions of the detection delay, not thresholds of any verdict.
RECOVERY_WINDOW = 10  # sessions in the rolling mean, all of them after the onset
RECOVERY_SHARE = 0.5  # the share of A's loss to the oracle that must be made good

RECOVERED, CENSORED, NO_LOSS = "recovered", "censored", "no_loss"

Series = Mapping[int, float]  # keyed by session index


def _mean(values: Iterable[float]) -> float:
    found = list(values)
    if not found:
        raise ShiftBenchRefused("no_scored_sessions", "a measure has no session to read")
    return math.fsum(found) / len(found)


def _minus(left: Series, right: Series) -> dict[int, float]:
    """The difference on the sessions that both have."""
    return {index: left[index] - right[index] for index in sorted(left) if index in right}


def ic_by_session(panel: ShiftPanel, track: Track) -> dict[int, float]:
    found = {item.day: item.ic for item in session_ics(panel, track).days}
    return {
        index: found[panel.days[index].session]
        for index in track.predictions
        if panel.days[index].session in found
    }


# -- rank measures ---------------------------------------------------------------------------


def episode_sessions(panel: ShiftPanel, entry: PlantedShift) -> range:
    end = len(panel.days)
    return range(
        entry.onset, end if entry.duration is None else min(end, entry.onset + entry.duration)
    )


def oracle_track(panel: ShiftPanel, episode: range) -> Track:
    """The best fixed linear layer for the episode, fitted to the episode's own labels."""
    days = [panel.days[index] for index in episode]
    rows = [row for day in days for row in day.rows]
    if not rows:
        raise ShiftBenchRefused("no_scored_sessions", "the episode has no labels")
    fixed = ridge_fit(rows, FROZEN_RIDGE)
    return Track(
        contestant="oracle",
        predictions={d.index: {n: dot(fixed, x) for n, x in d.features.items()} for d in days},
        weights={day.index: fixed for day in days},
        moves={day.index: 0.0 for day in days},
        diagnostic=True,
    )


def detection_delay(regret: Series, frozen_regret: Series, onset: int) -> tuple[int | None, str]:
    """Sessions from the onset to recovery, and a status. Both inputs are IC given up to the
    oracle per session of the episode, by the contestant and by A.

    A contestant has recovered at the first session where its mean regret over the last
    ``RECOVERY_WINDOW`` sessions is at most ``1 - RECOVERY_SHARE`` of A's mean regret over the
    episode, and stays so to the episode's end. Without "stays so", one stretch in which the
    signal happens to work as before counts as recovery, even for A. The window never reaches
    back before the onset, where a contestant still looks good, so the least possible delay is
    ``RECOVERY_WINDOW - 1``.

    The delay is None with ``CENSORED`` when that never happens within the episode, and with
    ``NO_LOSS`` when A lost nothing to the oracle, so there was nothing to recover. Where A's loss
    is small the delay is mostly noise. A's own delay shows this: A never adapts, so a "recovery"
    of A is luck."""
    loss = _mean(frozen_regret.values())
    if loss <= 0:
        return None, NO_LOSS
    read = sorted(regret)
    delay = None
    for end in range(len(read), RECOVERY_WINDOW - 1, -1):
        window = read[end - RECOVERY_WINDOW : end]
        if _mean(regret[index] for index in window) > (1 - RECOVERY_SHARE) * loss:
            break
        delay = window[-1] - onset
    return delay, CENSORED if delay is None else RECOVERED


def shift_measures(ics: Series, frozen: Series, oracle: Series, onset: int) -> dict[str, Any]:
    """One contestant's rank measures. ``oracle`` has the episode's sessions only, which limits
    every number here to the episode."""
    regret = _minus(oracle, ics)
    against_frozen = {i: v for i, v in _minus(frozen, ics).items() if i in oracle}
    delay, status = detection_delay(regret, _minus(oracle, frozen), onset)
    return {
        "mean_ic": _mean(ics[index] for index in regret),
        "detection_delay": delay,
        "detection_status": status,
        "regret_against_oracle": math.fsum(regret.values()),
        "regret_against_frozen": math.fsum(against_frozen.values()),
        "advantage_over_frozen": 0.0 - _mean(against_frozen.values()),
    }


def no_shift_measures(ics: Series, frozen: Series) -> dict[str, float]:
    """``cost_of_adapting`` is the mean of A's IC minus the contestant's over scored sessions."""
    return {
        "mean_ic": _mean(ics.values()),
        "cost_of_adapting": _mean(_minus(frozen, ics).values()),
    }


# -- D pair ----------------------------------------------------------------------------------


def high_shift_sessions(ess_drop: Series) -> tuple[int, ...]:
    """The third of sessions with the largest drop in effective sample size, ties to the earlier
    one. The same rule as ``tessera_trading_replay.rules.high_shift_days``."""
    count = len(ess_drop) // 3
    if count < 1:
        raise ShiftBenchRefused("too_few_days", "high-shift days need at least three sessions")
    return tuple(sorted(sorted(ess_drop, key=lambda i: (-ess_drop[i], i))[:count]))


def d_pair_measures(sim: DRun, rec: DRun) -> dict[str, Any]:
    """D-sim beside D-rec. Coverage is averaged over names, then over sessions."""
    high = high_shift_sessions({index: sim.ess_drop[index] for index in sim.covered})

    def scores(run: DRun) -> dict[str, float]:
        daily = {index: _mean(hits.values()) for index, hits in run.covered.items()}
        return {
            "crps_volatility": _mean(run.crps_volatility.values()),
            "crps_returns": _mean(run.crps_returns.values()),
            "coverage": _mean(daily.values()),
            "high_shift_coverage": _mean(daily[index] for index in high),
        }

    ours, theirs = scores(sim), scores(rec)
    return {
        "D-sim": ours,
        "D-rec": theirs,
        "sim_minus_rec": {name: ours[name] - theirs[name] for name in ours},
        "scored_sessions": len(sim.covered),
        "high_shift_sessions": list(high),
        "fallback_share": _mean(float(flag) for flag in sim.fallback.values()),
        "high_shift_fallback_share": _mean(float(sim.fallback[index]) for index in high),
    }


# -- C and the rollback detector -------------------------------------------------------------


def risk_measures(
    scores: Mapping[str, Mapping[int, RiskScore]], pit_tolerance: float
) -> dict[str, Any]:
    """Per risk head; ``scores`` must include A's, which choose the tail days for all."""
    tail = tail_days(scores["A"])
    found: dict[str, Any] = {}
    for name, days in scores.items():
        shape = pit_shape(days, tolerance=pit_tolerance)
        found[name] = {
            "crps": _mean(score.crps for score in days.values()),
            "qlike": _mean(score.qlike for score in days.values()),
            "tail_score": _mean(days[index].tail_crps for index in tail),
            "pit": {
                "histogram": list(shape.histogram),
                "tail_mass": shape.tail_mass,
                "overstated_tails": shape.overstated_tails,
                "understated_tails": shape.understated_tails,
            },
        }
    losses = ("crps", "qlike", "tail_score")
    return {
        "heads": found,
        "minus_frozen": {
            name: {loss: head[loss] - found["A"][loss] for loss in losses}
            for name, head in found.items()
            if name != "A"
        },
        "tail_sessions": list(tail),
    }


def rollback_measures(result: RollbackResult) -> dict[str, Any]:
    """``delay`` is from the cell's own onset, which is the panel's last one."""
    return {
        "alarm_session": result.alarm_session,
        "delay": result.delays[-1] if result.delays else None,
        "false_alarm": result.false_alarm,
    }


# -- grid ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Common:
    """What does not read the market state, and is therefore the same in both arms."""

    ics: Mapping[str, Series]
    risk: Mapping[str, Mapping[int, RiskScore]]
    rollback: RollbackResult


@lru_cache(maxsize=2)
def _common(prereg: Prereg, shifts: tuple[Shift, ...]) -> _Common:
    panel = build_shift_panel(prereg, ARMS[0], shifts)
    frozen, updated = run_frozen(panel, prereg), run_rls(panel, prereg)
    tracks = (frozen, updated, run_long_window_frozen(panel, prereg))
    heads = (run_frozen_risk, run_prioritised_risk, run_uniform_risk)
    risk = [run(panel, prereg) for run in heads]
    return _Common(
        ics={track.contestant: ic_by_session(panel, track) for track in tracks},
        risk={track.contestant: score_risk(panel, prereg, track) for track in risk},
        rollback=detect_rollback(panel, prereg, updated, frozen),
    )


def _with_pair(panel: ShiftPanel, common: _Common, pair: tuple[DRun, DRun]) -> dict[str, Series]:
    return {
        **common.ics,
        **{run.track.contestant: ic_by_session(panel, run.track) for run in pair},
    }


def is_scored(prereg: Prereg, entry: PlantedShift) -> bool:
    """Whether the onset falls on a session that is both predicted and labelled."""
    return prereg.a_frozen_sessions <= entry.onset < prereg.sessions - MATURITY_LAG


def measure_no_shift(prereg: Prereg, arm: str) -> dict[str, Any]:
    panel = build_shift_panel(prereg, arm, ())
    common, pair = _common(prereg, ()), run_d_pair(panel, prereg)
    ics = _with_pair(panel, common, pair)
    return {
        "arm": arm,
        "updaters": {name: no_shift_measures(found, ics["A"]) for name, found in ics.items()},
        "d_pair": d_pair_measures(*pair),
        "risk": risk_measures(common.risk, prereg.c_pit_tail_tolerance),
        "rollback": rollback_measures(common.rollback),
    }


def measure_cell(prereg: Prereg, arm: str, entry: PlantedShift, magnitude: float) -> dict[str, Any]:
    """Every measure for one planted shift. ``d_pair_no_shift_same_state`` is the D pair where
    the state moves as in this cell and returns do not."""
    if not is_scored(prereg, entry):
        raise ShiftBenchRefused("onset_unscored", f"no contestant is scored at {entry.onset}")
    panel = d_panel(prereg, arm, entry, magnitude)
    common, pair = _common(prereg, panel.shifts), run_d_pair(panel, prereg)
    ics = _with_pair(panel, common, pair)
    episode = episode_sessions(panel, entry)
    oracle = ic_by_session(panel, oracle_track(panel, episode))
    still = build_shift_panel(
        prereg, arm, (), state_shifts=recurring_shifts(prereg, entry, magnitude)
    )
    return {
        "arm": arm,
        "type": entry.type,
        "onset": entry.onset,
        "duration": entry.duration,
        "magnitude": magnitude,
        "planted_onsets": [shift.onset for shift in panel.shifts],
        "episode_sessions": len(episode),
        "oracle_mean_ic": _mean(oracle.values()),
        "updaters": {
            name: shift_measures(found, ics["A"], oracle, entry.onset)
            for name, found in ics.items()
        },
        "d_pair": d_pair_measures(*pair),
        "d_pair_no_shift_same_state": d_pair_measures(*run_d_pair(still, prereg)),
        "risk": risk_measures(common.risk, prereg.c_pit_tail_tolerance),
        "rollback": rollback_measures(common.rollback),
    }


def b_advantage(cells: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """B's advantage over A at each shift type's largest scored magnitude, and the least of them.
    Where a type has that magnitude at several onsets, the least advantage is taken."""
    by_type: dict[str, dict[str, Any]] = {}
    for cell in cells:
        found = {
            "magnitude": cell["magnitude"],
            "onset": cell["onset"],
            "advantage": cell["updaters"]["B"]["advantage_over_frozen"],
        }
        best = by_type.get(cell["type"])
        if best is None or (-found["magnitude"], found["advantage"]) < (
            -best["magnitude"],
            best["advantage"],
        ):
            by_type[cell["type"]] = found
    if not by_type:
        raise ShiftBenchRefused("no_scored_shift", "no cell to read")
    return {
        "by_type": by_type,
        "minimum": min(found["advantage"] for found in by_type.values()),
    }


def rollback_summary(
    no_shift: Mapping[str, Any], cells: Iterable[Mapping[str, Any]]
) -> dict[str, Any]:
    """Across the no-shift run and every shifted run of one arm. The runs share one seed, so
    before their onsets they are the same series: the false-alarm rate is a share of these runs,
    not an estimate from independent ones."""
    shifted = [cell["rollback"] for cell in cells]
    runs = [no_shift["rollback"], *shifted]
    delays = [run["delay"] for run in shifted if run["delay"] is not None]
    return {
        "runs": len(runs),
        "false_alarms": sum(run["false_alarm"] for run in runs),
        "false_alarm_rate": _mean(float(run["false_alarm"]) for run in runs),
        "shifted_runs": len(shifted),
        "alarms_after_onset": len(delays),
        "median_delay": float(median(delays)) if delays else None,
    }


def run_measures(prereg: Prereg) -> dict[str, Any]:
    """The whole pre-registered grid, as plain JSON types."""
    scored = [entry for entry in prereg.shift_grid if is_scored(prereg, entry)]
    if not scored:
        raise ShiftBenchRefused("no_scored_shift", "no shift starts on a scored session")
    no_shift = {arm: measure_no_shift(prereg, arm) for arm in ARMS}
    cells = [
        measure_cell(prereg, arm, entry, magnitude)
        for entry in scored
        for magnitude in entry.magnitudes
        for arm in ARMS
    ]
    one_arm = [cell for cell in cells if cell["arm"] == ARMS[0]]
    return {
        "label": SYNTHETIC,
        "prereg_digest": prereg.digest,
        "no_shift": no_shift,
        "cells": cells,
        "unscored_entries": [
            {"type": entry.type, "onset": entry.onset}
            for entry in prereg.shift_grid
            if entry not in scored
        ],
        "b_advantage_at_largest_shift": b_advantage(one_arm),
        "rollback": rollback_summary(no_shift[ARMS[0]], one_arm),
    }
