"""World Simulation secondary research module: vocabulary, plan format and claim types.

This package runs no model, renderer or physics engine and contacts no provider. Installing it
only makes the module discoverable; it is active on an instance only after an approved enable
proposal (ADR 0192). Vocabulary is declared as manifest data; there is no ``register()`` hook.
"""

from __future__ import annotations

from tessera_control.research_models import StrictResearchRequest
from tessera_control.research_modules import MetricVocabularyEntry, ResearchModuleManifest

from ._base import refusal, refusal_codes
from .claims import (
    PHYSICAL_CLAIMS,
    REQUIRED_PHYSICS_CHECKS,
    ClaimType,
    MetricEvidence,
    PhysicsCheckEvidence,
    PhysicsCheckOutcome,
    ReferenceUse,
    WorldSimClaim,
    check_claim,
    permitted_robotics_use,
)
from .digests import canonical_digest, canonical_json
from .metrics import VISUAL_ONLY_METRICS, WORLDSIM_METRICS, MetricDefinition
from .plan import (
    PLAN_FORMAT,
    BatterySelection,
    PlannedMetric,
    ReferencePin,
    WorldSimPlan,
    check_claim_against_plan,
    plan_digest,
    plan_sealed_inputs,
)
from .worlds import (
    DEFAULT_ROBOTICS_USE,
    PRIMARY_BATTERY,
    ExplicitWorld,
    LearnedRenderer,
    WorldAction,
    actions_digest,
    replay_anchor,
    replay_digest,
    replay_mismatches,
)

__all__ = [
    "CONTRACT_VERSION",
    "DEFAULT_ROBOTICS_USE",
    "MODULE_ID",
    "PHYSICAL_CLAIMS",
    "PLAN_FORMAT",
    "PRIMARY_BATTERY",
    "REQUIRED_PHYSICS_CHECKS",
    "VISUAL_ONLY_METRICS",
    "WORLDSIM_METRICS",
    "BatterySelection",
    "ClaimType",
    "ExplicitWorld",
    "LearnedRenderer",
    "MetricDefinition",
    "MetricEvidence",
    "PhysicsCheckEvidence",
    "PhysicsCheckOutcome",
    "PlannedMetric",
    "ReferencePin",
    "ReferenceUse",
    "WorldAction",
    "WorldSimClaim",
    "WorldSimModuleConfig",
    "WorldSimPlan",
    "actions_digest",
    "canonical_digest",
    "canonical_json",
    "check_claim",
    "check_claim_against_plan",
    "config_model",
    "experiment_extension_model",
    "manifest",
    "permitted_robotics_use",
    "plan_digest",
    "plan_sealed_inputs",
    "refusal",
    "refusal_codes",
    "replay_anchor",
    "replay_digest",
    "replay_mismatches",
]

MODULE_ID = "tessera.worldsim"
CONTRACT_VERSION = "1"


class WorldSimModuleConfig(StrictResearchRequest):
    """The module has no instance settings; any key is refused."""


def config_model() -> type[WorldSimModuleConfig]:
    return WorldSimModuleConfig


def experiment_extension_model() -> type[WorldSimPlan]:
    """The ``worldsim`` extension of a governed plan experiment is a ``WorldSimPlan``."""
    return WorldSimPlan


def manifest() -> ResearchModuleManifest:
    return ResearchModuleManifest(
        module_id=MODULE_ID,
        module_version="0.1.0",
        contract_version=CONTRACT_VERSION,
        display_name="World Simulation",
        domain="worldsim",
        interfaces=["MetricVocabulary"],
        metric_vocabulary=[
            MetricVocabularyEntry(name=item.name, display_name=item.display_name, unit=item.unit)
            for item in WORLDSIM_METRICS.values()
        ],
    )
