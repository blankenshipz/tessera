"""Typed structure records for materials research: schema, CIF import, grouping, claim checks.

Pure Python. Nothing here runs a simulation or decides that a structure is stable.
"""

from .cif import CifError, ImportedCif, import_cif, parse_cif_number
from .errors import StructuresError
from .grouping import (
    MatchTolerances,
    StructuralFingerprint,
    chemical_system,
    composition,
    composition_key,
    fingerprints_match,
    group_polymorphs,
    is_duplicate,
    polymorph_group,
    reduced_formula,
    structural_fingerprint,
)
from .schema import (
    Lattice,
    Origin,
    Site,
    SpeciesOccupancy,
    Structure,
    SymmetryRecord,
    Vacancy,
    check_derivation,
    require_evaluator_inputs,
    structure_digest,
)
from .symmetry import TOOL_VERSION, lattice_system, symmetry_record
from .thermodynamics import (
    CorrectionRecord,
    EnergyMethod,
    HullClaim,
    NoveltyClaim,
    ReferencePhase,
    StabilityClaim,
    ThermodynamicClaimError,
    validate_claim,
)

__version__ = "0.1.0"

__all__ = [
    "TOOL_VERSION",
    "CifError",
    "CorrectionRecord",
    "EnergyMethod",
    "HullClaim",
    "ImportedCif",
    "Lattice",
    "MatchTolerances",
    "NoveltyClaim",
    "Origin",
    "ReferencePhase",
    "Site",
    "SpeciesOccupancy",
    "StabilityClaim",
    "StructuralFingerprint",
    "Structure",
    "StructuresError",
    "SymmetryRecord",
    "ThermodynamicClaimError",
    "Vacancy",
    "check_derivation",
    "chemical_system",
    "composition",
    "composition_key",
    "fingerprints_match",
    "group_polymorphs",
    "import_cif",
    "is_duplicate",
    "lattice_system",
    "parse_cif_number",
    "polymorph_group",
    "reduced_formula",
    "require_evaluator_inputs",
    "structural_fingerprint",
    "structure_digest",
    "symmetry_record",
    "validate_claim",
]
