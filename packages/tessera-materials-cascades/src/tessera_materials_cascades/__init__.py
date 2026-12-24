"""Typed gas-adsorption cascade: spec, stage-adapter contracts and the locked promotion rule.

Pure Python. No simulator is imported and nothing is executed here; simulators stay in the
pinned stage images that a spec names.
"""

from .adapters import JsonStageAdapter, StageAdapter, prepare_stage_input, reference_adapters
from .contracts import (
    AdsorptionResult,
    DftResult,
    RelaxationResult,
    StageFailure,
    StageInput,
    StageOutput,
    StageReport,
    SynthesisResult,
    ValidityResult,
    check_output,
)
from .errors import CascadeRefused
from .gas_adsorption import GasAdsorptionThresholds, gas_adsorption_cascade
from .promotion import (
    DecisionReason,
    HazardEvidence,
    OwnerRelease,
    PromotionDecision,
    evaluate_promotion,
    rank_candidates,
)
from .spec import (
    DFT_CONVERGENCE_SETTINGS,
    FINAL_LEVEL_NUMBER,
    KUPS_NATIVE_POTENTIALS,
    LEVELS,
    CascadeSpec,
    LevelDefinition,
    PinnedStageImage,
    PotentialAdapterPin,
    PotentialFamily,
    PotentialPin,
    PromotionRule,
    RiskRecord,
    StageSpec,
    Threshold,
    load_cascade_spec,
)

__version__ = "0.1.0"

__all__ = [
    "AdsorptionResult",
    "CascadeRefused",
    "CascadeSpec",
    "DFT_CONVERGENCE_SETTINGS",
    "DecisionReason",
    "DftResult",
    "FINAL_LEVEL_NUMBER",
    "GasAdsorptionThresholds",
    "HazardEvidence",
    "JsonStageAdapter",
    "KUPS_NATIVE_POTENTIALS",
    "LEVELS",
    "LevelDefinition",
    "OwnerRelease",
    "PinnedStageImage",
    "PotentialAdapterPin",
    "PotentialFamily",
    "PotentialPin",
    "PromotionDecision",
    "PromotionRule",
    "RelaxationResult",
    "RiskRecord",
    "StageAdapter",
    "StageFailure",
    "StageInput",
    "StageOutput",
    "StageReport",
    "StageSpec",
    "SynthesisResult",
    "Threshold",
    "ValidityResult",
    "check_output",
    "evaluate_promotion",
    "gas_adsorption_cascade",
    "load_cascade_spec",
    "prepare_stage_input",
    "rank_candidates",
    "reference_adapters",
]
