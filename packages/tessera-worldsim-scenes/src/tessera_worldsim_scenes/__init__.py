"""Scene schema, scene checks and holdout lineage for the World Simulation module.

Pure Python and pydantic: no renderer, no physics engine, no file or network access. A missing
mass, friction, unit or gravity is reported, never filled in.
"""

from __future__ import annotations

from .lineage import (
    LeakageProblem,
    SourceCapture,
    holdout_leakage_problems,
    inherit_lineage,
    require_no_holdout_leakage,
)
from .models import (
    SCENE_FORMAT,
    AssetSpec,
    BoundingBox3D,
    BoxCollider,
    CameraSpec,
    PhysicalParameter,
    PhysicsParameters,
    Provenance,
    SceneSpec,
    SceneUnits,
    SourceCaptureLineage,
    SpawnPose,
    SphereCollider,
    Transform3D,
    scene_digest,
)
from .units import SI_UNITS, convert_scene_to_si
from .validation import (
    CheckOutcome,
    Disposition,
    SceneIssue,
    SceneValidationResult,
    physics_check_evidence,
    validate_scene,
)

__all__ = [
    "SCENE_FORMAT",
    "SI_UNITS",
    "AssetSpec",
    "BoundingBox3D",
    "BoxCollider",
    "CameraSpec",
    "CheckOutcome",
    "Disposition",
    "LeakageProblem",
    "PhysicalParameter",
    "PhysicsParameters",
    "Provenance",
    "SceneIssue",
    "SceneSpec",
    "SceneUnits",
    "SceneValidationResult",
    "SourceCapture",
    "SourceCaptureLineage",
    "SpawnPose",
    "SphereCollider",
    "Transform3D",
    "convert_scene_to_si",
    "holdout_leakage_problems",
    "inherit_lineage",
    "physics_check_evidence",
    "require_no_holdout_leakage",
    "scene_digest",
    "validate_scene",
]
