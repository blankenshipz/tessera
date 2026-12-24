"""Two or more evaluation reports side by side.

The two model classes are listed apart, and so are the three outcomes. Differences are given for
physical accuracy and downstream value only, against the first report, and only where both
reports were scored alike. Physical accuracy needs the same real reference and source capture.
Trajectory error also needs the same bodies, sample times and recorded positions, rest-state error
the same bodies and recorded rest states, and contact agreement the same recorded events and time
tolerance. Downstream value needs the same sealed tasks and
protocol, the same trials of each task, the same policy without scenes and the same use of the
scenes. There is no ranking and no overall winner.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from tessera_worldsim import DEFAULT_ROBOTICS_USE, WORLDSIM_METRICS
from tessera_worldsim_eval import WorldSimEvaluationReport

from ._errors import ViewRefused, load
from ._report import NOTICE, drift, references, tracks

COMPARISON_FORMAT = "tessera-worldsim-comparison-view-v1"
# Physical metric -> its score in the results, and the fields that must agree for a difference in
# the metric to come from the worlds and not from how they were scored, each with the reason given
# when it does not.
_SCORED_WITH = {
    "worldsim.trajectory_error": (
        "trajectory",
        {
            "body_ids": "body_ids_differs",
            "sample_times_digest": "sample_times_differs",
            "recorded_values_digest": "recorded_values_differs",
        },
    ),
    "worldsim.contact_agreement": (
        "contact",
        {
            "time_tolerance_seconds": "time_tolerance_seconds_differs",
            "recorded_events_digest": "recorded_events_differs",
        },
    ),
    "worldsim.rest_state_error": (
        "rest_state",
        {"body_ids": "body_ids_differs", "recorded_values_digest": "recorded_values_differs"},
    ),
}
# Recorded values are kept with their body and time, and sample times with their body. So one of
# these reasons always brings the later ones with it, and is enough alone.
_ENOUGH_ALONE = ("body_ids_differs", "sample_times_differs")
# Differences up to this size, by unit, favour neither report. A distance between two positions
# carries their rounding error, so equal errors can give different floats. Ten nanometres is above
# that for coordinates up to the size of the Earth, and far below what a recording resolves. The
# other metrics are one division of whole counts, where equal values always give equal floats.
_ROUNDING = {"metre": 1e-8}


def _incomparable(
    track: str, base: WorldSimEvaluationReport, other: WorldSimEvaluationReport
) -> list[str]:
    """Why a difference between two reports on a track would mean nothing."""
    left, right = getattr(base.results, track), getattr(other.results, track)
    if left is None or right is None:
        return ["not_evaluated_in_both"]
    fields = {
        "physical_accuracy": ("reference_data_digest", "source_capture_id"),
        # Not policy_digest_with_scenes: that policy is what the world's scenes changed.
        "downstream_value": (
            "task_data_digest",
            "sealed_protocol_digest",
            "task_trials_digest",
            "policy_digest_without_scenes",
            "scene_use",
        ),
    }[track]
    return [f"{name}_differs" for name in fields if getattr(left, name) != getattr(right, name)]


def _scored_differently(
    metric: str, base: WorldSimEvaluationReport, other: WorldSimEvaluationReport
) -> list[str]:
    """Why two values of one metric differ in more than the world."""
    results = (base.results.physical_accuracy, other.results.physical_accuracy)
    if metric not in _SCORED_WITH or None in results:
        return []
    score, fields = _SCORED_WITH[metric]
    left, right = (getattr(item, score) for item in results)
    if left is None or right is None:
        return []
    reasons = [why for name, why in fields.items() if getattr(left, name) != getattr(right, name)]
    return next(([why] for why in _ENOUGH_ALONE if why in reasons), reasons)


def _deltas(
    track: str, names: dict[str, WorldSimEvaluationReport], baseline: str
) -> list[dict[str, Any]]:
    base = names[baseline]
    rows = []
    for label, report in names.items():
        if label == baseline:
            continue
        reasons = _incomparable(track, base, report)
        measured = sorted(
            name
            for name in {*base.metrics, *report.metrics}
            if WORLDSIM_METRICS[name].battery == track
        )
        for name in measured:
            left, right = base.metrics.get(name), report.metrics.get(name)
            why = reasons + _scored_differently(name, base, report)
            why = why or ([] if left and right else ["not_measured_in_both"])
            row: dict[str, Any] = {
                "metric": name,
                "unit": WORLDSIM_METRICS[name].unit,
                "better": WORLDSIM_METRICS[name].direction,
                "baseline": baseline,
                "report": label,
                "same_model_class": base.world.model_class == report.world.model_class,
                "baseline_value": left and left.value,
                "report_value": right and right.value,
                "baseline_samples": left and left.samples,
                "report_samples": right and right.samples,
                "comparable": not why,
                "not_comparable_because": why,
                "delta": None,
                "favours": None,
            }
            if not why:
                delta = right.value - left.value
                improved = delta < 0 if row["better"] == "lower" else delta > 0
                row["delta"] = delta
                tied = abs(delta) <= _ROUNDING.get(row["unit"], 0)
                row["favours"] = "neither" if tied else label if improved else baseline
            rows.append(row)
    return rows


def _drift(names: dict[str, WorldSimEvaluationReport]) -> dict[str, Any]:
    curves = {label: drift(report) for label, report in names.items()}
    limits = [curve["thresholds"] for curve in curves.values() if curve is not None]
    return {
        # Horizons found with different limits answer different questions.
        "same_thresholds": len(limits) > 1 and all(item == limits[0] for item in limits),
        "reports": curves,
    }


def build_comparison_view(
    reports: Sequence[WorldSimEvaluationReport | Mapping[str, Any]],
) -> dict[str, Any]:
    """Compare reports; the first is the baseline. The result is JSON-serializable.

    Every report is revalidated, its digest included. Raises ``ViewRefused``.
    """
    if len(reports) < 2:
        raise ViewRefused("comparison_needs_two_reports", "give at least two reports")
    loaded = [
        load(WorldSimEvaluationReport, item, f"report {number}")
        for number, item in enumerate(reports, 1)
    ]
    if len({item.report_digest for item in loaded}) != len(loaded):
        raise ViewRefused("comparison_duplicate_report", "each report may be given once")
    names = {f"report-{number}": item for number, item in enumerate(loaded, 1)}
    classes: dict[str, list[dict[str, Any]]] = {"explicit_world": [], "learned_renderer": []}
    for label, report in names.items():
        model_class = report.world.model_class
        classes[model_class].append(
            {
                "report": label,
                "model_class": model_class,
                "report_digest": report.report_digest,
                "inputs_digest": report.inputs_digest,
                "world_replay_digest": report.world_replay_digest,
                "robotics_use_by_default": DEFAULT_ROBOTICS_USE[model_class],
                "references": references(report),
                "outcomes": tracks(report),
            }
        )
    return {
        "format": COMPARISON_FORMAT,
        "read_only": True,
        "notice": NOTICE,
        "baseline": "report-1",
        "mixes_model_classes": all(classes.values()),
        "model_classes": classes,
        "drift": _drift(names),
        "deltas": {
            track: _deltas(track, names, "report-1")
            for track in ("physical_accuracy", "downstream_value")
        },
    }
