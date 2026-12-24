"""The evidence behind one rollout, bound together and shown read-only.

The parts must belong to the same world: a scene, validation result or report of another world is
refused. When the scene is given, its checks are run again here, so a stated result that does not
follow from the scene is refused too. When only the result is given it is shown as ``declared``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from tessera_worldsim import (
    DEFAULT_ROBOTICS_USE,
    ExplicitWorld,
    LearnedRenderer,
    permitted_robotics_use,
    replay_anchor,
    replay_digest,
)
from tessera_worldsim_eval import WorldSimEvaluationReport, metric_evidence
from tessera_worldsim_scenes import (
    PhysicsParameters,
    SceneSpec,
    SceneValidationResult,
    SourceCaptureLineage,
    physics_check_evidence,
    validate_scene,
)

from ._errors import ViewRefused, load
from ._report import NOTICE, drift, references, tracks

ROLLOUT_FORMAT = "tessera-worldsim-rollout-evidence-view-v1"
PROVENANCES = ("measured", "assumed", "randomized")


class RolloutEvidence(BaseModel):
    """The input bundle.

    ``scene`` is the raw payload, because a scene that does not fit the schema is still evidence.
    ``lineage`` is for a learned renderer, which has no scene to carry it.
    """

    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    world: Annotated[ExplicitWorld | LearnedRenderer, Field(discriminator="model_class")]
    scene: dict[str, Any] | None = None
    scene_validation: SceneValidationResult | None = None
    lineage: SourceCaptureLineage | None = None
    report: WorldSimEvaluationReport | None = None


def _replay(world: ExplicitWorld | LearnedRenderer) -> dict[str, Any]:
    shown = {**replay_anchor(world), "replay_digest": replay_digest(world)}
    if isinstance(world, ExplicitWorld):
        return shown | {"kind": "scene", "scene_format": world.scene_format}
    return shown | {"kind": "seed_frames_actions_model"}


def _validated(
    evidence: RolloutEvidence,
) -> tuple[SceneValidationResult | None, Literal["recomputed", "declared"]]:
    stated = evidence.scene_validation
    if evidence.scene is None:
        return stated, "declared"
    result = validate_scene(evidence.scene)
    if stated is not None and stated != result:
        raise ViewRefused(
            "rollout_validation_mismatch", "the stated validation does not follow from the scene"
        )
    return result, "recomputed"


def _check_same_world(evidence: RolloutEvidence, result: SceneValidationResult | None) -> None:
    world = evidence.world
    if isinstance(world, ExplicitWorld):
        if evidence.lineage is not None:
            raise ViewRefused(
                "rollout_lineage_unexpected", "an explicit world's lineage is read from its scene"
            )
        if result and result.scene_digest and result.scene_digest != world.scene_digest:
            raise ViewRefused("rollout_scene_mismatch", "the scene is not the rollout's scene")
    elif result is not None:
        raise ViewRefused("rollout_scene_unexpected", "a learned renderer has no scene to check")
    if evidence.report and evidence.report.world_replay_digest != replay_digest(world):
        raise ViewRefused("rollout_report_mismatch", "the report is about another world")


def _validation(
    world: ExplicitWorld | LearnedRenderer,
    result: SceneValidationResult | None,
    basis: Literal["recomputed", "declared"],
) -> dict[str, Any]:
    # Stated even without a result: no scene outcome is ever a policy failure.
    shown: dict[str, Any] = {"counts_as_policy_failure": False}
    if result is None:
        explicit = isinstance(world, ExplicitWorld)
        return shown | {"status": "not_provided" if explicit else "not_applicable"}
    return shown | {
        **result.model_dump(mode="json"),
        "basis": basis,
        # False when the scene is too malformed to have a digest.
        "bound_to_world": result.scene_digest is not None,
    }


def _number(value: float | None) -> float | str | None:
    """A rejected scene may hold NaN or infinity, which JSON cannot carry as numbers."""
    return value if value is None or math.isfinite(value) else str(value)


def _provenance(scene: SceneSpec | None, undeclared: tuple[str, ...]) -> dict[str, Any] | None:
    if scene is None:
        return None
    fields: dict[str, list[dict[str, Any]]] = {name: [] for name in PROVENANCES}
    for asset in scene.assets:
        for name in PhysicsParameters.model_fields:
            item = getattr(asset.physics, name, None)
            if item is not None:
                fields[item.provenance].append(
                    {
                        "field": f"assets.{asset.asset_id}.physics.{name}",
                        "value": _number(item.value),
                        "unit": item.unit,
                        "low": _number(item.low),
                        "high": _number(item.high),
                        "source": item.source,
                    }
                )
    return {
        "counts": {name: len(rows) for name, rows in fields.items()},
        "fields": fields,
        "undeclared": list(undeclared),
    }


def _lineage(lineage: SourceCaptureLineage | None) -> dict[str, Any] | None:
    if lineage is None:
        return None
    return {**lineage.model_dump(mode="json"), "group_key_inherited_from": "source_capture"}


def _evaluation(report: WorldSimEvaluationReport | None) -> dict[str, Any] | None:
    if report is None:
        return None
    return {
        "report_digest": report.report_digest,
        "inputs_digest": report.inputs_digest,
        "references": references(report),
        "outcomes": tracks(report),
        "drift": drift(report),
    }


def _robotics_use(
    world: ExplicitWorld | LearnedRenderer,
    result: SceneValidationResult | None,
    report: WorldSimEvaluationReport | None,
) -> dict[str, Any]:
    if result is not None and not result.is_valid:
        permitted = "none_scene_discarded"
    else:
        evidence = [physics_check_evidence(result)] if result else []
        permitted = permitted_robotics_use(
            world, [*evidence, *(metric_evidence(report) if report else [])]
        )
    return {
        "by_default": DEFAULT_ROBOTICS_USE[world.model_class],
        "with_this_evidence": permitted,
    }


def build_rollout_evidence_view(
    evidence: RolloutEvidence | Mapping[str, Any],
) -> dict[str, Any]:
    """The audit bundle of one rollout, JSON-serializable. Raises ``ViewRefused``.

    A missing part is ``None`` or ``not_provided``, never filled in.
    """
    evidence = load(RolloutEvidence, evidence, "the rollout evidence")
    world = evidence.world
    result, basis = _validated(evidence)
    _check_same_world(evidence, result)
    scene = None
    # A payload that fails the schema has a ``schema`` issue and no readable parameters.
    if evidence.scene is not None and not any(item.check == "schema" for item in result.issues):
        scene = SceneSpec.model_validate(evidence.scene)
    return {
        "format": ROLLOUT_FORMAT,
        "read_only": True,
        "notice": NOTICE,
        "model_class": world.model_class,
        "replay": _replay(world),
        "robotics_use": _robotics_use(world, result, evidence.report),
        "scene_validation": _validation(world, result, basis),
        "physical_parameters": _provenance(scene, result.undeclared_parameters if result else ()),
        "source_capture": _lineage(scene.lineage if scene else evidence.lineage),
        "evaluation": _evaluation(evidence.report),
    }
