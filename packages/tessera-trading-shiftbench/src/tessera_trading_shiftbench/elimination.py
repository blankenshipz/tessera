"""The elimination rules: which contestants the measures cut.

The only verdicts are ``cut`` and ``survives``. Surviving is not a pass: a survivor still owes the
replay gate. Every verdict carries the checks behind it, and it is ``cut`` if any of them cut.

Where the design leaves the reading open, this module reads it as follows.

**B, largest plausible shift.** Each shift type is read at its largest scored magnitude (at the
worst onset, where a type has several). The *best* type is compared with the threshold: a change of
volatility regime does not change the signal's IC, so B cannot be expected to gain there, and
reading the worst type would cut every B by construction. ``by_type`` in the check shows them all.

**C.** Read on the favourable arm's shifted cells, pooled with equal weight. C never sees the
market state, so the other arm has the same numbers. The PIT condition reads the pooled tail mass
against nominal less ``c_pit_tail_tolerance``.

**D-sim.** Read on the favourable arm only, and there only on cells whose shift recurs: without an
earlier episode D-sim has nothing to find. Each shift type is read on its own, because magnitudes
of different types are in different units: at the type's largest magnitude whose fallback share is
under the limit, pooled with equal weight over the type's onsets at it. "No shift with the same
state process" is read from the same cells. A type fails if no magnitude meets the share or any
condition fails. ``d_shift_type_rule`` says whether one failed type cuts D-sim or all must fail.

**D pair when B was cut on the no-shift rule.** Under ``replay_if_pair_no_shift_within_margin`` the
pair's no-shift loss against A is its ``cost_of_adapting``. That is in rank-IC units, as
``b_no_shift_margin`` is; a CRPS loss could not be compared with it. The worse of D-sim and D-rec
is read, on the favourable arm, because the two go to replay together or not at all. Under
``no_replay`` the pair is cut.

The rollback detector, the long-window arm and C with uniform sampling get no verdict.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import replace
from typing import Any

from tessera_trading_panel.synth import ARMS, SYNTHETIC

from .contestants_c import PIT_TAIL
from .measures import b_advantage
from .prereg import (
    D_PAIR_NO_REPLAY,
    D_PAIR_REPLAY_IF_WITHIN_MARGIN,
    D_TYPE_ALL_MUST_PASS,
    Prereg,
    ShiftBenchRefused,
)

CUT, SURVIVES = "cut", "survives"
VERDICTS = (CUT, SURVIVES)
CONTESTANTS = ("B", "C", "D-sim", "D-rec")

FAVOURABLE, UNINFORMATIVE = ARMS

# The direction in which each threshold cuts more: +1 up, -1 down. ``d_fallback_day_share`` is not
# here. It selects the magnitude that is read, so moving it either way could reinstate D-sim.
CUTS_MORE = {
    "b_minimum_detectable_difference": 1,
    "b_no_shift_margin": -1,
    "c_crps_margin": -1,
    "c_qlike_margin": -1,
    "c_tail_threshold": 1,
    "c_pit_tail_tolerance": -1,
    "d_crps_threshold": 1,
    "d_coverage_tolerance": -1,
    "d_no_shift_margin": -1,
}


def tighten(prereg: Prereg, changes: Mapping[str, float]) -> Prereg:
    """The pre-registration with thresholds that can only cut more. A looser value is refused."""
    unknown = sorted(set(changes) - set(CUTS_MORE))
    if unknown:
        raise ShiftBenchRefused("threshold_fixed", f"cannot be tightened: {', '.join(unknown)}")
    changed = replace(prereg, **changes)
    for name in changes:
        if CUTS_MORE[name] * (getattr(changed, name) - getattr(prereg, name)) < 0:
            raise ShiftBenchRefused("threshold_loosened", f"{name} may only cut more")
    return changed


def _check(name: str, value: float, threshold: float, cut: bool, **detail: Any) -> dict[str, Any]:
    # Every comparison with NaN is false, so a NaN would otherwise read as "survives".
    if not math.isfinite(value):
        raise ShiftBenchRefused("measure_invalid", f"{name} is not a finite number")
    return {"name": name, "value": value, "threshold": threshold, "cut": cut, **detail}


def _at_most(name: str, value: float, limit: float, **detail: Any) -> dict[str, Any]:
    return _check(name, value, limit, value > limit, **detail)


def _more_than(name: str, value: float, threshold: float, **detail: Any) -> dict[str, Any]:
    return _check(name, value, threshold, value <= threshold, **detail)


def _verdict(contestant: str, checks: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "label": SYNTHETIC,
        "contestant": contestant,
        "verdict": CUT if any(check["cut"] for check in checks) else SURVIVES,
        "checks": checks,
    }


def _mean(values: Iterable[float]) -> float:
    found = list(values)
    return math.fsum(found) / len(found)


def _cells(measures: Mapping[str, Any], arm: str) -> list[Mapping[str, Any]]:
    return [cell for cell in measures["cells"] if cell["arm"] == arm]


def _no_shift_cost(measures: Mapping[str, Any], name: str) -> float:
    return measures["no_shift"][FAVOURABLE]["updaters"][name]["cost_of_adapting"]


def _b_checks(prereg: Prereg, measures: Mapping[str, Any]) -> list[dict[str, Any]]:
    by_type = b_advantage(_cells(measures, FAVOURABLE))["by_type"]
    best = max(found["advantage"] for found in by_type.values())
    threshold = prereg.b_minimum_detectable_difference
    return [
        # "Below" the threshold cuts, so equality survives here, unlike the "by more than" rules.
        _check("advantage_at_largest_shift", best, threshold, best < threshold, by_type=by_type),
        _at_most("no_shift_loss", _no_shift_cost(measures, "B"), prereg.b_no_shift_margin),
    ]


def _c_checks(prereg: Prereg, measures: Mapping[str, Any]) -> list[dict[str, Any]]:
    risk = [cell["risk"] for cell in _cells(measures, FAVOURABLE)]

    def loss(name: str) -> float:
        return _mean(part["minus_frozen"]["C"][name] for part in risk)

    tail_mass = _mean(part["heads"]["C"]["pit"]["tail_mass"] for part in risk)
    floor = 2 * PIT_TAIL - prereg.c_pit_tail_tolerance  # as PitShape.overstated_tails
    return [
        _at_most("crps_loss", loss("crps"), prereg.c_crps_margin),
        _at_most("qlike_loss", loss("qlike"), prereg.c_qlike_margin),
        _more_than("tail_score_gain", 0.0 - loss("tail_score"), prereg.c_tail_threshold),
        _check("overstated_tails", tail_mass, floor, tail_mass < floor),
    ]


def _by_magnitude(cells: Iterable[Mapping[str, Any]]) -> dict[float, list[Mapping[str, Any]]]:
    """Largest magnitude first."""
    found: dict[float, list[Mapping[str, Any]]] = {}
    for cell in sorted(cells, key=lambda cell: -cell["magnitude"]):
        found.setdefault(cell["magnitude"], []).append(cell)
    return found


def _pair_mean(cells: Iterable[Mapping[str, Any]], *path: str, part: str = "d_pair") -> float:
    def read(cell: Mapping[str, Any]) -> float:
        value: Any = cell[part]
        for key in path:
            value = value[key]
        return value

    return _mean(read(cell) for cell in cells)


def _d_sim_checks(prereg: Prereg, measures: Mapping[str, Any]) -> list[dict[str, Any]]:
    recurring = [c for c in _cells(measures, FAVOURABLE) if len(c["planted_onsets"]) > 1]
    if not recurring:
        raise ShiftBenchRefused("no_recurring_shift", "no favourable cell has an earlier episode")
    by_type = {}
    for kind in sorted({cell["type"] for cell in recurring}):
        checks = _d_sim_type_checks(prereg, [cell for cell in recurring if cell["type"] == kind])
        by_type[kind] = {"failed": any(check["cut"] for check in checks), "checks": checks}
    failed = sum(found["failed"] for found in by_type.values())
    allowed = 0 if prereg.d_shift_type_rule == D_TYPE_ALL_MUST_PASS else len(by_type) - 1
    rule = prereg.d_shift_type_rule
    return [_at_most("failed_shift_types", failed, allowed, rule=rule, by_type=by_type)]


def _d_sim_type_checks(prereg: Prereg, of_type: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One shift type. A check that cuts here fails the type."""
    groups = _by_magnitude(of_type)
    shares = {size: _pair_mean(cells, "fallback_share") for size, cells in groups.items()}
    limit = prereg.d_fallback_day_share
    read = next((size for size, share in shares.items() if share < limit), None)
    by_magnitude = [{"magnitude": size, "fallback_share": s} for size, s in shares.items()]
    share = min(shares.values()) if read is None else shares[read]
    found = [
        _check(
            "fallback_share", share, limit, read is None, magnitude=read, by_magnitude=by_magnitude
        )
    ]
    if read is None:
        return found
    cells = groups[read]

    def shortfall(name: str) -> float:
        return max(0.0, prereg.nominal_coverage - _pair_mean(cells, name, "high_shift_coverage"))

    for score in ("crps_volatility", "crps_returns"):
        gain = 0.0 - _pair_mean(cells, "sim_minus_rec", score)
        found.append(_more_than(f"{score}_gain", gain, prereg.d_crps_threshold))
    excess = shortfall("D-sim") - shortfall("D-rec")
    found.append(_at_most("high_shift_coverage_shortfall", excess, prereg.d_coverage_tolerance))
    for score in ("crps_volatility", "crps_returns"):
        loss = _pair_mean(cells, "sim_minus_rec", score, part="d_pair_no_shift_same_state")
        found.append(_at_most(f"no_shift_{score}_loss", loss, prereg.d_no_shift_margin))
    return found


def _open_case_checks(
    prereg: Prereg, measures: Mapping[str, Any], b_cut_on_no_shift: bool
) -> list[dict[str, Any]]:
    if not b_cut_on_no_shift:
        return []
    if prereg.d_pair_when_b_cut_no_shift == D_PAIR_NO_REPLAY:
        return [
            {
                "name": "pair_blocked_after_b_no_shift_cut",
                "value": D_PAIR_NO_REPLAY,
                "threshold": D_PAIR_NO_REPLAY,
                "cut": True,
            }
        ]
    if prereg.d_pair_when_b_cut_no_shift != D_PAIR_REPLAY_IF_WITHIN_MARGIN:
        return []
    costs = {name: _no_shift_cost(measures, name) for name in ("D-sim", "D-rec")}
    for name, cost in costs.items():
        if not math.isfinite(cost):  # max() can hide a NaN
            raise ShiftBenchRefused("measure_invalid", f"{name} has no finite no-shift cost")
    worst = max(costs.values())
    return [_at_most("pair_no_shift_loss", worst, prereg.b_no_shift_margin, by_contestant=costs)]


def _descriptive(measures: Mapping[str, Any]) -> dict[str, Any]:
    """Recorded beside the verdicts. Nothing here cuts anything."""
    cells = _cells(measures, FAVOURABLE)

    def where(cell: Mapping[str, Any]) -> dict[str, Any]:
        return {name: cell[name] for name in ("type", "onset", "magnitude")}

    return {
        "uninformative_arm": [
            {
                **where(cell),
                "sim_minus_rec": cell["d_pair"]["sim_minus_rec"],
                "fallback_share": cell["d_pair"]["fallback_share"],
            }
            for cell in _cells(measures, UNINFORMATIVE)
        ],
        "rollback": measures["rollback"],
        "long_window": [
            {
                **where(cell),
                "advantage_over_frozen": cell["updaters"]["A-long-window"]["advantage_over_frozen"],
            }
            for cell in cells
        ],
        "uniform_sampling": [
            {**where(cell), "minus_frozen": cell["risk"]["minus_frozen"]["C-uniform"]}
            for cell in cells
        ],
    }


def eliminate(
    prereg: Prereg, measures: Mapping[str, Any], later: Mapping[str, float] | None = None
) -> dict[str, Any]:
    """The verdicts for one ``run_measures`` result.

    ``prereg`` must be the pre-registration that the measures were made with. ``later`` holds
    thresholds set after the run, such as a larger detectable difference from the gate card. They
    go through :func:`tighten`, so they can cut a survivor and never reinstate a contestant."""
    if measures["prereg_digest"] != prereg.digest:
        raise ShiftBenchRefused("prereg_mismatch", "the measures are from another pre-registration")
    if not _cells(measures, FAVOURABLE):
        raise ShiftBenchRefused("no_scored_shift", "the favourable arm has no cell to read")
    later = dict(later or {})
    rules = tighten(prereg, later)

    b_checks = _b_checks(rules, measures)
    b_cut_on_no_shift = any(c["cut"] for c in b_checks if c["name"] == "no_shift_loss")
    sim = _verdict(
        "D-sim",
        [*_d_sim_checks(rules, measures), *_open_case_checks(rules, measures, b_cut_on_no_shift)],
    )
    # D-rec is a control. It has no rule of its own and leaves only with D-sim.
    follows = {
        "name": "d_sim_verdict",
        "value": sim["verdict"],
        "threshold": CUT,
        "cut": sim["verdict"] == CUT,
    }
    verdicts = [
        _verdict("B", b_checks),
        _verdict("C", _c_checks(rules, measures)),
        sim,
        _verdict("D-rec", [follows]),
    ]
    return {
        "label": SYNTHETIC,
        "prereg_digest": prereg.digest,
        "later_thresholds": {name: getattr(rules, name) for name in sorted(later)},
        "b_cut_on_no_shift": b_cut_on_no_shift,
        "d_pair_when_b_cut_no_shift": prereg.d_pair_when_b_cut_no_shift,
        "verdicts": {found["contestant"]: found for found in verdicts},
        "descriptive": _descriptive(measures),
    }
