"""How one evaluation report is shown, shared by both views."""

from __future__ import annotations

from typing import Any

from tessera_worldsim import VISUAL_ONLY_METRICS, WORLDSIM_METRICS
from tessera_worldsim_eval import TrackOutcome, WorldSimEvaluationReport

NOTICE = (
    "Visual quality is not physical truth. Visual results, physical accuracy and downstream "
    "value are separate outcomes, and none of them implies another."
)
TRACKS = ("visual_only", "physical_accuracy", "downstream_value")


def _metric(report: WorldSimEvaluationReport, name: str) -> dict[str, Any]:
    definition = WORLDSIM_METRICS[name]
    return {
        "metric": name,
        "display_name": definition.display_name,
        "unit": definition.unit,
        "better": definition.direction,
        "threshold": report.thresholds.get(name),
        **report.metrics[name].model_dump(mode="json"),
    }


def _track(report: WorldSimEvaluationReport, outcome: TrackOutcome) -> dict[str, Any]:
    names = sorted({*outcome.met, *outcome.missed, *outcome.without_threshold})
    shown = outcome.model_dump(mode="json", exclude={"track"})
    if outcome.track != "visual_only":
        return shown | {"metrics": [_metric(report, name) for name in names]}
    # Image quality supports no claim at all, so it is kept apart from the consistency metrics.
    return shown | {
        "metrics": [_metric(report, name) for name in names if name not in VISUAL_ONLY_METRICS],
        "image_quality": [_metric(report, name) for name in names if name in VISUAL_ONLY_METRICS],
    }


def tracks(report: WorldSimEvaluationReport) -> dict[str, Any]:
    """The three outcomes. There is no overall outcome to show."""
    return {name: _track(report, getattr(report, name)) for name in TRACKS}


def drift(report: WorldSimEvaluationReport) -> dict[str, Any] | None:
    """The drift curve and failure horizon, or None when stability was not evaluated."""
    result = report.results.long_horizon
    if result is None:
        return None
    return {"no_failure_observed": result.stable, **result.model_dump(mode="json")}


def references(report: WorldSimEvaluationReport) -> dict[str, Any]:
    """The real data the report was judged against; None where there was none."""
    physical, downstream = report.results.physical_accuracy, report.results.downstream_value
    return {
        "physical_accuracy": physical
        and {
            "reference_origin": physical.reference_origin,
            "reference_data_digest": physical.reference_data_digest,
            "source_capture_id": physical.source_capture_id,
        },
        "downstream_value": downstream
        and {
            "task_data_digest": downstream.task_data_digest,
            "sealed_protocol_digest": downstream.sealed_protocol_digest,
            "sealed_claim_id": downstream.sealed_claim_id,
        },
    }
