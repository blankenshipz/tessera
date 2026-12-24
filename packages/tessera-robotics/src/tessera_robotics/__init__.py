"""Robotics secondary research module: vocabulary, split policy, and the experiment format.

This package holds declarations and checks only. It imports no robot SDK, sends no motion or
actuator command, and connects to nothing. Installing it only makes the module discoverable; it
is active on an instance only after an approved enable proposal (ADR 0192).

The shipped experiment is an EXAMPLE with illustrative values. An instance's own plan is named by
``experiment_ref`` and must be LOCKED; the module never falls back to the EXAMPLE. The other
instance config, ``{"mode": "data_only"}``, reads no plan, and every hook that needs one refuses.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import StringConstraints, model_validator

from tessera_control.research_modules import (
    InstanceConfigRefused,
    MetricVocabularyEntry,
    ResearchModuleManifest,
)
from tessera_robotics.models import (
    PLACEHOLDER_DIGEST,
    ROBOTICS_METRIC_CATEGORIES,
    EvaluationStage,
    GroupDisjointSplitPolicy,
    ProgressMilestone,
    RoboticsExperiment,
    SafetyEnvelopeDefinition,
    SealedProtocolHoldout,
    StrictModel,
    TaskSuccessDefinition,
    TimestampSyncPolicy,
    WorkspaceBounds,
)
from tessera_robotics.split import (
    GroupKeys,
    GroupOverlap,
    SplitOverlapReport,
    check_group_disjointness,
)

MODULE_ID = "tessera.robotics"
MODULE_VERSION = "0.1.0"
# Checks this package family makes, and what each covers. Core knows none of these ids and verifies
# none of them, so they are never declared as the manifest's ``required_checks``. Campaign admission
# does not run them.
PACKAGE_CHECKS: dict[str, str] = {
    "group_disjoint_split": "A plan must declare a group-disjoint split over capture sessions."
    " check_group_disjointness checks the declared group keys of a dataset.",
    "timestamp_sync": "A plan must declare its sync limits. check_episode_sync checks the declared"
    " timestamps of an episode.",
    "safety_envelope_declared": "A plan must declare a safety envelope. This is a declaration only:"
    " nothing here shows that a robot cell enforces it.",
    "intervention_accounting": "A plan stage that measures an outcome must also measure"
    " interventions and safety stops. An episode with either is never an autonomous success.",
    "sealed_protocol_holdout": "A configured plan must pin its holdout protocol by a real digest or"
    " state a waiver.",
}
EXPERIMENT_EXTENSION_NAMESPACE = "robotics"
EXAMPLE_EXPERIMENT_FILE = "example_experiment.json"
EXPERIMENT_SCHEMA_FILE = "experiment.schema.json"
MAX_EXPERIMENT_BYTES = 1_000_000

# ADR 0194: ``rexp_<32 hex>@<content sha256>`` names a locked experiment version.
ExperimentRef = Annotated[str, StringConstraints(pattern=r"^rexp_[0-9a-f]{32}@[0-9a-f]{64}$")]
# ``resolve(experiment_id, content_digest, namespace)`` returns a locked plan's extension.
ExperimentResolver = Callable[[str, str, str], dict[str, Any]]


class RoboticsModuleConfig(StrictModel):
    """Instance settings: the locked plan the module reads, or ``data_only`` for no plan."""

    mode: Literal["plan", "data_only"] = "plan"
    experiment_ref: ExperimentRef | None = None

    @model_validator(mode="after")
    def _ref_matches_mode(self) -> RoboticsModuleConfig:
        if self.mode == "data_only" and self.experiment_ref is not None:
            raise ValueError("mode data_only excludes experiment_ref: it reads no plan")
        if self.mode == "plan" and self.experiment_ref is None:
            raise ValueError("experiment_ref is required unless mode is data_only")
        return self


def config_model() -> type[RoboticsModuleConfig]:
    return RoboticsModuleConfig


def experiment_extension_model() -> type[RoboticsExperiment]:
    """ADR 0194: the ``robotics`` extension of a governed experiment is this format."""
    return RoboticsExperiment


def manifest() -> ResearchModuleManifest:
    """The declared manifest. It claims only what core can act on.

    It lists no ``required_checks`` (see ``PACKAGE_CHECKS``) and no ``SplitPolicy`` interface,
    which core defines as parameters of its own purged walk-forward split (see
    ``group_split_policy``).
    """
    return ResearchModuleManifest(
        module_id=MODULE_ID,
        module_version=MODULE_VERSION,
        contract_version="1",
        display_name="Robotics",
        domain="robotics",
        interfaces=["MetricVocabulary"],
        metric_vocabulary=[
            MetricVocabularyEntry(name=name, display_name=label, unit=unit)
            for name, (label, unit) in ROBOTICS_METRIC_CATEGORIES.items()
        ],
    )


def validate_experiment(data: Any) -> dict[str, Any]:
    """Validate an experiment against the format; returns the canonical JSON form."""
    return RoboticsExperiment.model_validate(data).model_dump(mode="json")


def example_experiment() -> dict[str, Any]:
    """The EXAMPLE experiment shipped with the package (illustrative values only)."""
    text = files("tessera_robotics").joinpath(EXAMPLE_EXPERIMENT_FILE).read_text(encoding="utf-8")
    return validate_experiment(json.loads(text))


def read_experiment_file(path: str | Path, expected_sha256: str | None = None) -> dict[str, Any]:
    """Read and validate a private experiment file, to propose it as a plan's ``robotics``
    extension. A file is never a module config on its own, and the EXAMPLE is refused."""
    try:
        raw = Path(path).read_bytes()
    except OSError as error:
        raise ValueError(f"plan experiment is unreadable: {error.strerror}") from None
    if len(raw) > MAX_EXPERIMENT_BYTES:
        raise ValueError("plan experiment is too large")
    if expected_sha256 is not None and hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError("plan experiment does not match the expected sha256")
    experiment = validate_experiment(json.loads(raw))
    if experiment["status"] == "EXAMPLE":
        raise ValueError("a configured plan experiment must not be the EXAMPLE")
    return experiment


def load_experiment(
    config: RoboticsModuleConfig | dict[str, Any], *, resolve: ExperimentResolver | None = None
) -> RoboticsExperiment:
    """The locked plan the config names. Refuses ``data_only``, EXAMPLE and DRAFT plans."""
    if not isinstance(config, RoboticsModuleConfig):
        config = RoboticsModuleConfig.model_validate(config)
    if config.experiment_ref is None:
        raise InstanceConfigRefused(
            "plan_not_configured_data_only",
            "the module is enabled data_only and reads no plan; configure an experiment_ref first",
        )
    if resolve is None:
        raise ValueError("experiment_ref needs an experiment resolver")
    experiment_id, digest = config.experiment_ref.split("@", 1)
    experiment = RoboticsExperiment.model_validate(
        resolve(experiment_id, digest, EXPERIMENT_EXTENSION_NAMESPACE)
    )
    if experiment.status == "EXAMPLE":
        raise InstanceConfigRefused(
            "plan_status_example", "a configured plan experiment must not be the EXAMPLE"
        )
    if experiment.status != "LOCKED":
        raise InstanceConfigRefused(
            "plan_status_not_locked", "a configured plan experiment must have status LOCKED"
        )
    return experiment


def validate_instance_config(
    config: RoboticsModuleConfig | dict[str, Any], *, resolve: ExperimentResolver | None = None
) -> None:
    """Instance-config hook (ADR 0192), run on propose, approve and every activation.

    Passes for ``data_only``, or for a LOCKED plan whose holdout protocol is pinned by a real
    digest or explicitly waived by ``sealed_holdout.seal_waiver``.
    """
    if not isinstance(config, RoboticsModuleConfig):
        config = RoboticsModuleConfig.model_validate(config)
    if config.mode == "data_only":
        return
    holdout = load_experiment(config, resolve=resolve).sealed_holdout
    if holdout.protocol_sha256 is None and holdout.seal_waiver is None:
        raise InstanceConfigRefused(
            "plan_holdout_not_sealed",
            "a locked plan must pin the holdout protocol or set sealed_holdout.seal_waiver",
        )
    if PLACEHOLDER_DIGEST in (holdout.protocol_sha256, holdout.scoring_rubric_sha256):
        raise InstanceConfigRefused(
            "plan_holdout_placeholder_digest",
            "a locked plan must pin real holdout digests, not the all-zero placeholder",
        )


def group_split_policy(
    config: RoboticsModuleConfig | dict[str, Any], *, resolve: ExperimentResolver | None = None
) -> dict[str, Any]:
    """The locked plan's group-disjoint split parameters, for callers of this package.

    Not core's ``split_policy`` hook, and deliberately not named like it. Core reads that hook by
    name as a purged walk-forward policy, with test years and an embargo. A group-disjoint split
    has neither, so answering there would misdescribe the plan.
    """
    experiment = load_experiment(config, resolve=resolve)
    policy, holdout = experiment.split_policy, experiment.sealed_holdout
    return {
        "kind": "group_disjoint",
        "disjoint_axes": list(policy.disjoint_axes),
        "min_holdout_groups": policy.min_holdout_groups,
        "allow_generated_scene_in_source_holdout": policy.allow_generated_scene_in_source_holdout,
        "holdout": {
            "protocol_artifact_id": holdout.protocol_artifact_id,
            "protocol_sha256": holdout.protocol_sha256,
            "tasks": list(holdout.tasks),
        },
    }


def plan_sealed_inputs(extension: dict[str, Any]) -> list[dict[str, str]]:
    """Core plan-seal hook: the holdout protocol artifact one plan extension pins.

    Pure over the extension; core decides which plan versions count. The keys are core's
    (``snapshot_id`` carries the artifact id). Returns ``[]`` when nothing is pinned, and raises
    on an invalid plan so core fails closed.
    """
    holdout = RoboticsExperiment.model_validate(extension).sealed_holdout
    if holdout.protocol_artifact_id is None or holdout.protocol_sha256 is None:
        return []
    return [
        {
            "name": "sealed_protocol_holdout",
            "snapshot_id": holdout.protocol_artifact_id,
            "digest": holdout.protocol_sha256,
        }
    ]


__all__ = [
    "MODULE_ID",
    "PACKAGE_CHECKS",
    "PLACEHOLDER_DIGEST",
    "ROBOTICS_METRIC_CATEGORIES",
    "EvaluationStage",
    "GroupDisjointSplitPolicy",
    "GroupKeys",
    "GroupOverlap",
    "InstanceConfigRefused",
    "MetricVocabularyEntry",
    "ProgressMilestone",
    "ResearchModuleManifest",
    "RoboticsExperiment",
    "RoboticsModuleConfig",
    "SafetyEnvelopeDefinition",
    "SealedProtocolHoldout",
    "SplitOverlapReport",
    "TaskSuccessDefinition",
    "TimestampSyncPolicy",
    "WorkspaceBounds",
    "check_group_disjointness",
    "config_model",
    "example_experiment",
    "experiment_extension_model",
    "group_split_policy",
    "load_experiment",
    "manifest",
    "plan_sealed_inputs",
    "read_experiment_file",
    "validate_experiment",
    "validate_instance_config",
]
