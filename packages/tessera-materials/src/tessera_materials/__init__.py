"""Materials secondary research module: vocabulary, plan format, holdouts, objectives, hazard gate.

This package imports no simulator and runs no calculation. Installing it only makes the module
discoverable; it is active on an instance only after an approved enable proposal (ADR 0192).
Vocabulary is declared as manifest data; there is no ``register()`` hook.

The package ships the plan experiment *format* and an EXAMPLE with illustrative values. A real
plan belongs to its instance: the config names a locked plan experiment (``experiment_ref``,
ADR 0194) whose ``materials`` extension is the experiment. There is no default plan.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Any

from pydantic import StringConstraints

from tessera_control.research_models import StrictResearchRequest
from tessera_control.research_modules import (
    InstanceConfigRefused,
    MetricVocabularyEntry,
    ResearchModuleManifest,
)

from .hazard import (
    HazardRule,
    HazardScreenPolicy,
    HazardScreenRefused,
    HazardScreenResult,
    HazardSubject,
    evaluate_hazard_screen,
    require_passing_hazard_screen,
)
from .objectives import TEMPLATES, ObjectiveTemplate, PlannedObjective
from .plan import (
    REQUIRED_CHECKS,
    HazardScreenPin,
    MaterialsExperiment,
    ReferenceSetPin,
    example_experiment,
    experiment_json_schema,
    validate_experiment,
)
from .splits import SplitPolicy, SplitRefused, verify_split
from .types import MaterialsRefused
from .vocabulary import METRICS, MODULE_ID, NAMESPACE, MetricDefinition

__version__ = "0.1.0"
EXPERIMENT_EXTENSION_NAMESPACE = NAMESPACE

# ADR 0194: ``rexp_<32 hex>@<content sha256>`` names a locked experiment version.
ExperimentRef = Annotated[str, StringConstraints(pattern=r"^rexp_[0-9a-f]{32}@[0-9a-f]{64}$")]
ExperimentResolver = Callable[[str, str, str], dict[str, Any]]


class MaterialsModuleConfig(StrictResearchRequest):
    """Instance settings: the locked plan, and the pins that plan must agree with.

    The hazard policy, reference set and split policy are stated here as well as in the plan,
    so changing any of them takes a config approval and not only a new plan.
    """

    experiment_ref: ExperimentRef
    hazard_screen_policy: HazardScreenPin
    reference_set: ReferenceSetPin
    split_policy: SplitPolicy = SplitPolicy()


def config_model() -> type[MaterialsModuleConfig]:
    return MaterialsModuleConfig


def experiment_extension_model() -> type[MaterialsExperiment]:
    """ADR 0194: the ``materials`` extension of a governed experiment is this format."""
    return MaterialsExperiment


def manifest() -> ResearchModuleManifest:
    # No "SplitPolicy" interface: core accepts only its purged walk-forward kind there, and a
    # group-disjoint holdout is not one. ``verify_split`` checks it in this package instead.
    return ResearchModuleManifest(
        module_id=MODULE_ID,
        module_version=__version__,
        contract_version="1",
        display_name="Materials",
        domain="materials",
        interfaces=["MetricVocabulary"],
        required_checks=list(REQUIRED_CHECKS),
        metric_vocabulary=[
            MetricVocabularyEntry(name=item.name, display_name=item.display_name, unit=item.unit)
            for item in METRICS.values()
        ],
    )


def load_experiment(
    config: MaterialsModuleConfig | dict[str, Any] | None,
    *,
    resolve: ExperimentResolver | None = None,
) -> dict[str, Any]:
    """The ``materials`` extension of the locked plan the config names.

    Refuses a missing config or resolver, a plan that is not LOCKED, and a plan whose pins
    differ from the config's.
    """
    if config is None:
        raise ValueError("Materials needs a locked plan experiment (experiment_ref); none is set")
    if not isinstance(config, MaterialsModuleConfig):
        config = MaterialsModuleConfig.model_validate(config)
    if resolve is None:
        raise ValueError("experiment_ref needs an experiment resolver")
    experiment_id, digest = config.experiment_ref.split("@", 1)
    plan = MaterialsExperiment.model_validate(
        resolve(experiment_id, digest, EXPERIMENT_EXTENSION_NAMESPACE)
    )
    if plan.status != "LOCKED":
        code = "plan_status_example" if plan.status == "EXAMPLE" else "plan_status_not_locked"
        raise InstanceConfigRefused(code, "a configured plan experiment must have status LOCKED")
    for name, planned, configured in (
        ("hazard_screen", plan.hazard_screen, config.hazard_screen_policy),
        ("reference_set", plan.reference_set, config.reference_set),
        ("split_policy", plan.split_policy, config.split_policy),
    ):
        if planned != configured:
            raise InstanceConfigRefused(
                f"plan_{name}_mismatch", f"the locked plan and the config name another {name}"
            )
    return plan.model_dump(mode="json")


def validate_instance_config(config: dict[str, Any], *, resolve: ExperimentResolver) -> None:
    """Instance-config hook (ADR 0192): run on propose, approve and every activation."""
    load_experiment(config, resolve=resolve)


def plan_sealed_inputs(extension: dict[str, Any]) -> list[dict[str, str]]:
    """Core plan-seal hook (ADR 0068 section 8): the snapshot a plan seals, or ``[]``.

    Only the sealed holdout belongs here. Core refuses a digest returned by this hook as an
    input to every ordinary stage, for good, so returning the reference set, hazard policy or
    sibling packages would make them unusable. ``gate_pinned_inputs`` carries those.

    Pure over the extension. An extension that is not a valid plan raises, so core fails closed.
    """
    snapshot = MaterialsExperiment.model_validate(extension).sealed_holdout.snapshot
    if snapshot is None:
        return []
    return [
        {"name": "sealed_holdout", "snapshot_id": snapshot.snapshot_id, "digest": snapshot.digest}
    ]


def gate_pinned_inputs(
    config: MaterialsModuleConfig | dict[str, Any] | None = None,
    *,
    resolve: ExperimentResolver | None = None,
) -> dict[str, str]:
    """Core gate-score hook: the files every gate stage must have received, by sha256.

    The cascade spec, hazard policy, reference set and each declared sibling package. Core
    refuses a gate score when one was not delivered; that does not prove it was used.
    """
    plan = MaterialsExperiment.model_validate(load_experiment(config, resolve=resolve))
    return plan.pinned_digests()


__all__ = [
    "EXPERIMENT_EXTENSION_NAMESPACE",
    "METRICS",
    "MODULE_ID",
    "REQUIRED_CHECKS",
    "TEMPLATES",
    "HazardRule",
    "HazardScreenPolicy",
    "HazardScreenRefused",
    "HazardScreenResult",
    "HazardSubject",
    "MaterialsExperiment",
    "MaterialsModuleConfig",
    "MaterialsRefused",
    "MetricDefinition",
    "ObjectiveTemplate",
    "PlannedObjective",
    "SplitPolicy",
    "SplitRefused",
    "config_model",
    "evaluate_hazard_screen",
    "example_experiment",
    "experiment_extension_model",
    "experiment_json_schema",
    "gate_pinned_inputs",
    "load_experiment",
    "manifest",
    "plan_sealed_inputs",
    "require_passing_hazard_screen",
    "validate_experiment",
    "validate_instance_config",
    "verify_split",
]
