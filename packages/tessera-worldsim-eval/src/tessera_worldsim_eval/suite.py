"""The suite: one report, three outcomes that are never combined.

``visual_only`` covers how the world looks and holds together, including its response to
commands. ``physical_accuracy`` covers agreement with real recordings. ``downstream_value``
covers a policy's change on real sealed tasks. There is no overall score or overall pass, because
a good result in one says nothing about the others.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field, model_validator
from tessera_worldsim import (
    VISUAL_ONLY_METRICS,
    WORLDSIM_METRICS,
    ExplicitWorld,
    LearnedRenderer,
    MetricEvidence,
    ReferenceUse,
    canonical_digest,
    refusal,
    replay_digest,
)

from ._base import Digest, EvalModel, Finite, require_unique
from .actions import ActionResponseInputs, ActionResponseResult, evaluate_action_response
from .consistency import MultiViewInputs, MultiViewResult, evaluate_multiview_consistency
from .downstream import DownstreamInputs, DownstreamResult, evaluate_downstream_value
from .physical import PhysicalAccuracyInputs, PhysicalAccuracyResult, evaluate_physical_accuracy
from .stability import LongHorizonInputs, LongHorizonResult, evaluate_long_horizon_stability

# v2 records what each physical score covers (bodies, sample times, recorded positions and
# velocities, recorded contacts and the contact tolerance) and which tasks a downstream result
# covers, with the trials of each. A v1 report lacks them, so it cannot be compared safely and is
# refused; run the suite again on the same inputs.
REPORT_FORMAT = "tessera-worldsim-evaluation-v2"

Track = Literal["visual_only", "physical_accuracy", "downstream_value"]
TrackStatus = Literal[
    "not_evaluated", "measured", "incomplete", "thresholds_missed", "thresholds_met"
]
# Scene validity is not here: tessera-worldsim-scenes checks it.
TRACK_OF_BATTERY: dict[str, Track] = {
    "multi_view_consistency": "visual_only",
    "long_horizon_stability": "visual_only",
    "action_response": "visual_only",
    "visual_quality": "visual_only",
    "physical_accuracy": "physical_accuracy",
    "downstream_value": "downstream_value",
}
World = Annotated[ExplicitWorld | LearnedRenderer, Field(discriminator="model_class")]
Samples = Annotated[int, Field(ge=1, strict=True)]


class VisualQualityScore(EvalModel):
    """An image-quality score measured elsewhere, such as PSNR. It supports no claim."""

    metric: str
    value: Finite
    samples: Samples

    @model_validator(mode="after")
    def _visual_and_in_range(self) -> VisualQualityScore:
        if self.metric not in VISUAL_ONLY_METRICS:
            raise refusal("metric_not_visual", f"{self.metric!r} is not a visual-quality metric")
        if not WORLDSIM_METRICS[self.metric].in_range(self.value):
            raise refusal("metric_out_of_range", f"{self.metric} is out of range")
        return self


def _check_thresholds(thresholds: dict[str, float]) -> None:
    for name, limit in thresholds.items():
        definition = WORLDSIM_METRICS.get(name)
        if definition is None:
            raise refusal("metric_unknown", f"{name!r} is not a worldsim metric")
        if definition.battery not in TRACK_OF_BATTERY:
            raise refusal("metric_not_evaluated_here", f"{name} is not measured by this suite")
        if not definition.in_range(limit):
            raise refusal("metric_out_of_range", f"{name} threshold is out of range")


class WorldSimSuiteInputs(EvalModel):
    """One world and the evaluations run on it. A battery that did not run is left out."""

    world: World
    multi_view: MultiViewInputs | None = None
    long_horizon: LongHorizonInputs | None = None
    action_response: ActionResponseInputs | None = None
    visual_quality: tuple[VisualQualityScore, ...] = ()
    physical_accuracy: PhysicalAccuracyInputs | None = None
    downstream_value: DownstreamInputs | None = None
    # Metric name to threshold, normally the ones the plan locked.
    thresholds: dict[str, Finite] = {}

    @model_validator(mode="after")
    def _evaluable(self) -> WorldSimSuiteInputs:
        if not (
            self.multi_view
            or self.long_horizon
            or self.action_response
            or self.visual_quality
            or self.physical_accuracy
            or self.downstream_value
        ):
            raise refusal("suite_empty", "the suite needs at least one evaluation")
        require_unique((item.metric for item in self.visual_quality), "visual-quality metrics")
        _check_thresholds(self.thresholds)
        self._check_references_are_independent()
        return self

    def _check_references_are_independent(self) -> None:
        if isinstance(self.world, ExplicitWorld):
            parts = {self.world.scene_digest}
        else:
            parts = {self.world.model_digest, *self.world.input_frames}
        references = {
            self.physical_accuracy and self.physical_accuracy.reference_data_digest,
            self.downstream_value and self.downstream_value.task_data_digest,
        }
        if parts & references:
            raise refusal("reference_not_independent", "a reference is part of the world it judges")


class MetricValue(EvalModel):
    """``bound`` is ``lower`` when the true value is at least this one.

    That is the case for the failure horizon of a world that did not fail: the value is the
    horizon that was covered.
    """

    value: Finite
    samples: Samples
    bound: Literal["exact", "lower"] = "exact"
    reference_digest: Digest | None = None


class TrackOutcome(EvalModel):
    """What one track shows. ``thresholds_met`` covers only the metrics that had a threshold."""

    track: Track
    status: TrackStatus
    # True only for the track that compares with a real recording.
    is_physical_evidence: bool
    met: tuple[str, ...]
    missed: tuple[str, ...]
    # Has a threshold but was not measured. The track is incomplete, not passed.
    unmeasured: tuple[str, ...]
    without_threshold: tuple[str, ...]


class SuiteResults(EvalModel):
    multi_view: MultiViewResult | None
    long_horizon: LongHorizonResult | None
    action_response: ActionResponseResult | None
    visual_quality: tuple[VisualQualityScore, ...]
    physical_accuracy: PhysicalAccuracyResult | None
    downstream_value: DownstreamResult | None


def _metrics(results: SuiteResults) -> dict[str, MetricValue]:
    found: dict[str, MetricValue] = {}

    def add(name: str, value: float | None, samples: int, **extra: Any) -> None:
        if value is not None:
            found[f"worldsim.{name}"] = MetricValue(value=value, samples=samples, **extra)

    if (views := results.multi_view) is not None:
        if views.reprojection:
            add("reprojection_error", views.reprojection.mean_px, views.reprojection.samples)
        if views.depth:
            add("depth_agreement", views.depth.inlier_rate, views.depth.samples)
        if views.permanence:
            add("object_permanence", views.permanence.permanence_rate, views.permanence.samples)
    if (drift := results.long_horizon) is not None:
        count = len(drift.curve)
        if drift.stable:
            add("failure_horizon", drift.horizon_seconds, count, bound="lower")
        else:
            add("failure_horizon", drift.failure_horizon_seconds, count)
        add("persistence_drift", drift.permanence_loss_per_second, count)
    if (actions := results.action_response) is not None:
        add("action_response_error", actions.mean_relative_error, actions.samples)
        add("action_response_rate", actions.compliance_rate, actions.samples)
    for item in results.visual_quality:
        found[item.metric] = MetricValue(value=item.value, samples=item.samples)
    if (physical := results.physical_accuracy) is not None:
        pin = {"reference_digest": physical.reference_data_digest}
        if physical.trajectory:
            add(
                "trajectory_error",
                physical.trajectory.mean_error_m,
                physical.trajectory.samples,
                **pin,
            )
        if (contact := physical.contact) is not None:
            events = contact.matched + contact.unmatched_predicted + contact.unmatched_recorded
            add("contact_agreement", contact.f1, events, **pin)
        if (rest := physical.rest_state) is not None:
            add("rest_state_error", rest.mean_position_error_m, rest.samples, **pin)
    if (value := results.downstream_value) is not None:
        add(
            "downstream_success_delta",
            value.success_delta,
            value.trials_without_scenes + value.trials_with_scenes,
            reference_digest=value.task_data_digest,
        )
    return dict(sorted(found.items()))


def _outcome(
    track: Track, metrics: dict[str, MetricValue], thresholds: dict[str, float]
) -> TrackOutcome:
    def mine(names: Any) -> list[str]:
        return sorted(
            name for name in names if TRACK_OF_BATTERY.get(WORLDSIM_METRICS[name].battery) == track
        )

    measured, limited = mine(metrics), mine(thresholds)
    judged = [name for name in limited if name in metrics]
    met = [
        name
        for name in judged
        if WORLDSIM_METRICS[name].meets(metrics[name].value, thresholds[name])
    ]
    missed = [name for name in judged if name not in met]
    unmeasured = [name for name in limited if name not in metrics]
    status: TrackStatus
    if missed:
        status = "thresholds_missed"
    elif not measured:
        status = "not_evaluated"
    elif unmeasured:
        status = "incomplete"
    else:
        status = "thresholds_met" if met else "measured"
    return TrackOutcome(
        track=track,
        status=status,
        is_physical_evidence=track == "physical_accuracy",
        met=tuple(met),
        missed=tuple(missed),
        unmeasured=tuple(unmeasured),
        without_threshold=tuple(name for name in measured if name not in thresholds),
    )


def _derived(results: SuiteResults, thresholds: dict[str, float]) -> dict[str, Any]:
    metrics = _metrics(results)
    return {
        "metrics": metrics,
        "visual_only": _outcome("visual_only", metrics, thresholds),
        "physical_accuracy": _outcome("physical_accuracy", metrics, thresholds),
        "downstream_value": _outcome("downstream_value", metrics, thresholds),
    }


class WorldSimEvaluationReport(EvalModel):
    """The canonical report. Loading one checks its digest and that its outcomes follow."""

    format: Literal["tessera-worldsim-evaluation-v2"]
    world: World
    world_replay_digest: Digest
    # Digest of everything the suite was given, tolerances and thresholds included.
    inputs_digest: Digest
    thresholds: dict[str, Finite]
    results: SuiteResults
    metrics: dict[str, MetricValue]
    visual_only: TrackOutcome
    physical_accuracy: TrackOutcome
    downstream_value: TrackOutcome
    # Digest of every other field.
    report_digest: Digest

    @model_validator(mode="after")
    def _follows_from_results(self) -> WorldSimEvaluationReport:
        _check_thresholds(self.thresholds)
        if self.world_replay_digest != replay_digest(self.world):
            raise refusal("report_inconsistent", "world_replay_digest is of another world")
        for name, expected in _derived(self.results, self.thresholds).items():
            if getattr(self, name) != expected:
                raise refusal("report_inconsistent", f"{name} does not follow from the results")
        if self.report_digest != _digest_of(self.model_dump(mode="json")):
            raise refusal("report_digest_mismatch", "the report was changed after it was made")
        return self


def _digest_of(payload: dict[str, Any]) -> str:
    return canonical_digest({key: item for key, item in payload.items() if key != "report_digest"})


def evaluate_worldsim_suite(
    inputs: WorldSimSuiteInputs | dict[str, Any],
) -> WorldSimEvaluationReport:
    """Run every evaluation that has inputs and report the three tracks side by side."""
    inputs = WorldSimSuiteInputs.model_validate(inputs)

    def run(evaluate: Any, item: Any) -> Any:
        return None if item is None else evaluate(item)

    results = SuiteResults(
        multi_view=run(evaluate_multiview_consistency, inputs.multi_view),
        long_horizon=run(evaluate_long_horizon_stability, inputs.long_horizon),
        action_response=run(evaluate_action_response, inputs.action_response),
        visual_quality=tuple(sorted(inputs.visual_quality, key=lambda item: item.metric)),
        physical_accuracy=run(evaluate_physical_accuracy, inputs.physical_accuracy),
        downstream_value=run(evaluate_downstream_value, inputs.downstream_value),
    )
    derived = _derived(results, inputs.thresholds)
    body = {
        "format": REPORT_FORMAT,
        "world": inputs.world.model_dump(mode="json"),
        "world_replay_digest": replay_digest(inputs.world),
        "inputs_digest": canonical_digest(inputs),
        "thresholds": dict(inputs.thresholds),
        "results": results.model_dump(mode="json"),
        "metrics": {
            name: item.model_dump(mode="json") for name, item in derived.pop("metrics").items()
        },
        **{name: item.model_dump(mode="json") for name, item in derived.items()},
    }
    return WorldSimEvaluationReport.model_validate(body | {"report_digest": _digest_of(body)})


def metric_evidence(report: WorldSimEvaluationReport) -> list[MetricEvidence]:
    """Claim evidence for every measured metric that had a threshold, whether or not it was met.

    ``WorldSimClaim`` decides what the evidence supports.
    """
    evidence = []
    for name, threshold in sorted(report.thresholds.items()):
        measured = report.metrics.get(name)
        if measured is None:
            continue
        reference = None
        if measured.reference_digest is not None:
            reference = ReferenceUse(
                kind=WORLDSIM_METRICS[name].reference_kind, digest=measured.reference_digest
            )
        evidence.append(
            MetricEvidence(
                kind="metric",
                metric=name,
                value=measured.value,
                threshold=threshold,
                samples=measured.samples,
                report_digest=report.report_digest,
                reference=reference,
            )
        )
    return evidence
