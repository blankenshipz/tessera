"""Season monitors: thin wrappers over ``tessera_stats``.

* :func:`planned_test`: the card's one-sided HAC test on the daily difference.
* :func:`stop_monitor`: an always-valid monitor that may stop a contestant, never promote one.
* :func:`calibrate_rollback` and :class:`RollbackDetector`: the CUSUM rollback detector for the
  adaptive contestant, with :func:`fast_triggers` for faults that need no statistics.
* :func:`display_band`: a band to draw, with no decision attached.

Differences are always ``contestant - comparator``: above zero favours the contestant.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

from tessera_stats import (
    CusumDetector,
    StopMonitor,
    band_at,
    calibrate_cusum_threshold,
    evaluate_planned_test,
)
from tessera_trading_tournament.gate_card import GateCard, require_replay_provenance
from tessera_trading_tournament.records import (
    PROVENANCES,
    TournamentRefused,
    check_number,
    check_text,
    labelled,
)

ROLLBACK_FALSE_ALARM_RATE = 0.05


@dataclass(frozen=True)
class Figure:
    """A power or false-alarm figure and where it came from."""

    name: str
    value: float
    provenance: str

    def __post_init__(self) -> None:
        check_text(self.name, "figure name")
        check_number(self.value, self.name)
        if self.provenance not in PROVENANCES:
            raise TournamentRefused(
                "provenance_invalid", f"{self.name}: provenance is one of {list(PROVENANCES)}"
            )

    def require_pre_registerable(self) -> None:
        require_replay_provenance(self.provenance, self.name)


def _clip_scale(card: GateCard) -> float:
    if card.clip_scale is None:
        raise TournamentRefused("clip_scale_missing", "the card gives no replay clip_scale")
    return card.clip_scale


def planned_test(
    differences: Sequence[float], card: GateCard, *, hac_lags: int | None = None
) -> dict[str, Any]:
    """The card's planned test, evaluated only at the card's look sizes."""
    if not card.promotable:
        raise TournamentRefused(
            "no_primary_comparison", "the card names no primary, so no alpha is spent on a test"
        )
    scale = _clip_scale(card)
    looks: dict[str, Any] = {"looks": [], "decision": "continue"}
    if len(differences) >= card.look_sizes[0]:
        result = evaluate_planned_test(
            differences,
            look_sizes=card.look_sizes,
            alpha=card.alpha_slice,
            spending=card.spending,
            alternative="greater",
            clip_scale=scale,
            clip_multiple=card.clip_level,
            use_hac=True,
            hac_lags=hac_lags,
        )
        looks = {"looks": [asdict(look) for look in result.looks], "decision": result.decision}
    return labelled(
        {
            "monitor": "planned_test",
            "gate_card_digest": card.digest,
            "alternative": "greater",
            "standard_error": "hac",
            "alpha_slice": card.alpha_slice,
            "look_sizes": list(card.look_sizes),
            "observations": len(differences),
            "provenance": card.provenance,
            **looks,
        }
    )


def stop_monitor(
    differences: Sequence[float], card: GateCard, *, false_stop_rate: Figure
) -> dict[str, Any]:
    """Evidence that the contestant is worse than its comparator, valid at every day.

    The answer is ``stop`` or ``continue``. Good performance only ever yields ``continue``."""
    monitor = StopMonitor(
        clip_scale=_clip_scale(card), alpha=false_stop_rate.value, clip_multiple=card.clip_level
    )
    # The monitor tests for a mean above zero, so it is fed the contestant's shortfall.
    state = monitor.update_many([-x for x in differences]) if differences else monitor.state()
    return labelled(
        {
            "monitor": "stop_monitor",
            "decision": state.decision,
            "may_promote": False,
            "evidence": state.evidence,
            "threshold": state.threshold,
            "observations": state.n_obs,
            "false_stop_rate": asdict(false_stop_rate),
        }
    )


@dataclass(frozen=True)
class RollbackCalibration:
    threshold: float
    scale: float
    allowance: float
    seasons: int
    false_alarm_rate: Figure  # as measured on the null seasons


def calibrate_rollback(
    null_seasons: Sequence[Sequence[float]],
    *,
    scale: float,
    provenance: str,
    allowance: float = 0.5,
    target: float = ROLLBACK_FALSE_ALARM_RATE,
) -> RollbackCalibration:
    """Choose the alarm level so that at most ``target`` of the null seasons raise an alarm."""
    seasons = [list(season) for season in null_seasons]
    try:
        found = calibrate_cusum_threshold(
            seasons, target_far=target, allowance=allowance, scale=scale, side="lower"
        )
    except ValueError as problem:  # it may refuse an unattainable target itself
        raise TournamentRefused("calibration_insufficient", str(problem)) from None
    if found.empirical_far > target or found.threshold <= 0.0:
        raise TournamentRefused(
            "calibration_insufficient",
            f"{found.n_seasons} null seasons cannot hold false alarms to {target}",
        )
    return RollbackCalibration(
        threshold=found.threshold,
        scale=found.scale,
        allowance=found.allowance,
        seasons=found.n_seasons,
        false_alarm_rate=Figure("rollback_false_alarm_rate", found.empirical_far, provenance),
    )


class RollbackDetector:
    """Watches the adaptive contestant's daily difference for a drop. An alarm stays on."""

    def __init__(self, calibration: RollbackCalibration) -> None:
        self.calibration = calibration
        self._detector = CusumDetector(
            threshold=calibration.threshold,
            scale=calibration.scale,
            allowance=calibration.allowance,
            side="lower",
        )

    def update(self, difference: float) -> dict[str, Any]:
        self._detector.update(difference)
        return self.result()

    def result(self) -> dict[str, Any]:
        state = self._detector.state()
        return labelled(
            {
                "monitor": "rollback_detector",
                "action": "rollback" if state.alarmed else "continue",
                "may_promote": False,
                "statistic": state.lower,
                "observations": state.n_obs,
                "calibration": asdict(self.calibration),
            }
        )


def fast_triggers(
    *,
    equity: Sequence[float],
    max_drawdown: float,
    forecasts: Sequence[float],
    covered_share: float,
    min_covered_share: float,
) -> dict[str, Any]:
    """Faults that roll the adaptive contestant back at once, without a statistical test.

    ``observations`` is how many equity values were given. With fewer than two, a ``drawdown`` of
    zero says nothing about the contestant."""
    limit = check_number(max_drawdown, "max_drawdown", positive=True)
    floor = check_number(min_covered_share, "min_covered_share")
    fired = []
    if any(not math.isfinite(x) for x in forecasts):
        fired.append("non_finite_forecast")
    if not forecasts or not covered_share >= floor:  # also true when the share is NaN
        fired.append("coverage_collapse")
    drawdown = None
    if any(not math.isfinite(x) or x <= 0 for x in equity):
        fired.append("invalid_equity")
    else:
        peak = drawdown = 0.0
        for value in equity:
            peak = max(peak, value)
            drawdown = max(drawdown, 1.0 - value / peak)
        if drawdown >= limit:
            fired.append("max_drawdown")
    body = {
        "monitor": "fast_triggers",
        "action": "rollback" if fired else "continue",
        "may_promote": False,
        "fired": fired,
        "observations": len(equity),
        "max_drawdown": limit,
        "min_covered_share": floor,
    }
    if drawdown is not None:
        body["drawdown"] = drawdown
    return labelled(body)


def display_band(
    differences: Sequence[float], card: GateCard, *, error_rate: Figure
) -> dict[str, Any]:
    """The latest always-valid band on the mean difference. For drawing only."""
    point = band_at(
        differences,
        scale=_clip_scale(card),
        alpha=error_rate.value,
        clip_multiple=card.clip_level,
    )
    return labelled(
        {
            "monitor": "display_band",
            "display_only": True,
            **asdict(point),
            "error_rate": asdict(error_rate),
        }
    )
