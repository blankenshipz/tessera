"""Synthetic pins, candidates and stage reports. No value here is a measurement."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from tessera_materials import HazardScreenPolicy, HazardSubject, evaluate_hazard_screen
from tessera_materials.objectives import AdsorptionConditions
from tessera_materials.plan import HazardScreenPin
from tessera_materials_cascades import (
    GasAdsorptionThresholds,
    HazardEvidence,
    JsonStageAdapter,
    OwnerRelease,
    PinnedStageImage,
    PotentialAdapterPin,
    PotentialPin,
    evaluate_promotion,
    gas_adsorption_cascade,
    prepare_stage_input,
)
from tessera_materials_structures import (
    EnergyMethod,
    Lattice,
    Origin,
    ReferencePhase,
    Site,
    Structure,
    structure_digest,
    symmetry_record,
)

NOW = datetime(2026, 6, 1, tzinfo=UTC)
CANDIDATE = "cand-1"
CONDITIONS = {
    "adsorbate": "CO2",
    "competing_adsorbate": "N2",
    "adsorbate_mole_fraction": 0.15,
    "adsorption_temperature_k": 298.0,
    "adsorption_pressure_bar": 1.0,
    "desorption_temperature_k": 363.0,
    "desorption_pressure_bar": 0.1,
}
POLICY = HazardScreenPolicy.model_validate(
    {
        "policy_id": "synthetic-policy",
        "policy_version": "1",
        "source": "Invented for tests.",
        "issued_at": "2026-01-01T00:00:00Z",
        "expires_at": "2027-01-01T00:00:00Z",
        "screen_valid_days": 30,
        "rules": [
            {
                "rule_id": "review-pair",
                "match": "elements",
                "elements": ["He", "Ne"],
                "effect": "review",
                "reason": "Synthetic combination that needs review.",
            }
        ],
    }
)
SUBJECT = HazardSubject(candidate_id=CANDIDATE, elements=["O", "Zn"], identifiers=["synthetic"])
SCREEN = evaluate_hazard_screen(SUBJECT, POLICY, now=NOW)


def image(tool, version="1.0", fill="a", **changes):
    value = {
        "image_ref": f"registry.example.test/{tool}",
        "image_digest": "sha256:" + fill * 64,
        "tool_name": tool,
        "tool_version": version,
        "settings_digest": "b" * 64,
    }
    return PinnedStageImage(**value | changes)


def potential(family="mace"):
    return PotentialPin(family=family, model_name=f"{family}-x", checkpoint_digest="c" * 64)


def dft_method(**settings):
    base = {
        "energy_cutoff_ev": 520.0,
        "kpoint_spacing_per_angstrom": 0.2,
        "scf_tolerance_ev": 1e-6,
    }
    return EnergyMethod(
        code="dftcode", code_version="1.0", functional="PBE", settings=base | settings
    )


MLIP_METHOD = EnergyMethod(
    code="mace", code_version="1.0", functional="PBE", settings={"force_tolerance": 0.01}
)
ADAPTER = PotentialAdapterPin(name="orb-adapter", version="1", adapter_digest="d" * 64)
THRESHOLDS = {
    "relaxation_max_force_ev_per_angstrom": 0.05,
    "relaxation_max_volume_change_fraction": 0.2,
    "relaxation_max_energy_above_hull_ev_per_atom": 0.1,
    "min_uptake_mol_per_kg": 2.0,
    "min_selectivity": 50.0,
    "min_working_capacity_mol_per_kg": 1.0,
    "dft_max_energy_above_hull_ev_per_atom": 0.05,
}


def cascade(thresholds=None, **changes):
    value = {
        "validity_image": image("checks"),
        "relaxation_image": image("mace"),
        "relaxation_potential": potential(),
        "relaxation_method": MLIP_METHOD,
        "sampling_images": [image("kups"), image("widom", fill="e")],
        "sampling_potential": potential(),
        "conditions": AdsorptionConditions(**CONDITIONS),
        "dft_image": image("dftcode"),
        "dft_method": dft_method(),
        "hazard_screen": HazardScreenPin(
            policy_id=POLICY.policy_id,
            policy_version=POLICY.policy_version,
            policy_digest=POLICY.digest,
        ),
        "thresholds": GasAdsorptionThresholds(**THRESHOLDS | (thresholds or {})),
    }
    return gas_adsorption_cascade(**value | changes)


SPEC = cascade()


def structure(a=4.0, occupancy=1.0, **changes):
    cell = Lattice(
        a=a, b=a, c=a, alpha=90, beta=90, gamma=90, length_unit="angstrom", angle_unit="degree"
    )
    value = {
        "structure_id": "s1",
        "lattice": cell,
        "sites": [
            Site(
                label=symbol,
                fractional_coordinates=(xyz, xyz, xyz),
                species=[{"symbol": symbol, "occupancy": share}],
            )
            for symbol, xyz, share in (("Zn", 0.0, 1.0), ("O", 0.5, occupancy))
        ],
        "periodicity": (True, True, True),
        "charge": 0.0,
        "spin_multiplicity": 1,
        "symmetry": symmetry_record(cell),
        "origin": Origin(source="synthetic", created_at=NOW),
    }
    return Structure(**value | changes)


RELAXED = structure(a=4.1)


def hull(method, energy=0.02, candidate=CANDIDATE):
    reference = ReferencePhase(
        phase_id="ref", formula="OZn", energy_ev_per_atom=-3.0, method=method
    )
    return {
        "candidate_id": candidate,
        "energy_above_hull_ev_per_atom": energy,
        "uncertainty_ev_per_atom": 0.01,
        "method": method.model_dump(mode="json"),
        "reference_phases": [reference.model_dump(mode="json")],
        "reference_set_version": "synthetic-1",
        "corrections": [],
    }


def result(level, **changes):
    base = [
        {
            "evaluator": "validity_screen",
            "well_formed": True,
            "duplicate_of": None,
            "chemical_system": "O-Zn",
            "disordered": False,
            "disorder_supported": True,
            "hazard_screen": SCREEN.model_dump(mode="json"),
        },
        {
            "evaluator": "mlip_relaxation",
            "converged": True,
            "diverged": False,
            "max_force_ev_per_angstrom": 0.01,
            "volume_change_fraction": 0.08,
            "relaxed_structure_digest": structure_digest(RELAXED),
            "training_domain": "inside",
            "hull": hull(MLIP_METHOD),
        },
        {
            "evaluator": "adsorption_sampling",
            "converged": True,
            "framework": "rigid",
            "conditions": CONDITIONS,
            "uptake_mol_per_kg": 4.0,
            "uptake_uncertainty_mol_per_kg": 0.1,
            "selectivity": 120.0,
            "selectivity_uncertainty": 5.0,
            "working_capacity_mol_per_kg": 2.5,
        },
        {"evaluator": "dft_check", "converged": True, "hull": hull(dft_method())},
        {
            "evaluator": "synthesis_characterization",
            "reconciled_state": "target_phase",
            "phase_match_fraction": 1.0,
            "receipt_digest": "f" * 64,
        },
    ][level]
    return base | changes


def report(stage_input, spec=SPEC, body=None, **changes):
    level = stage_input.level
    value = {
        "input_digest": stage_input.digest,
        "images": [item.model_dump(mode="json") for item in spec.stages[level].images],
        "result": result(level) if body is None else body,
    }
    return json.dumps(value | changes).encode()


def decide(outputs, level, spec=SPEC, **changes):
    value = {
        "from_level": level,
        "to_level": level + 1,
        "locked_spec_digest": spec.digest,
        "rule_digest": spec.stages[min(level, 3)].promotion.digest,
        "now": NOW,
    }
    return evaluate_promotion(spec, outputs, **value | changes)


def release(output, spec=SPEC, **changes):
    value = {
        "release_id": "release-1",
        "role": "owner",
        "released_by": "instance-owner",
        "candidate_id": output.candidate_id,
        "spec_digest": spec.digest,
        "output_digest": output.digest,
        "released_at": "2026-05-31T00:00:00Z",
        "expires_at": "2026-06-30T00:00:00Z",
    }
    return OwnerRelease(**value | changes)


def clearance(output):
    return {
        "hazard": HazardEvidence(screen=SCREEN, subject=SUBJECT, policy=POLICY),
        "owner_release": release(output),
    }


def run(last, bodies=None, spec=SPEC, candidate=CANDIDATE):
    """Outputs for levels 0 to ``last``, promoting by the locked rule between levels."""
    outputs, decision = [], None
    for level in range(last + 1):
        given = prepare_stage_input(
            spec,
            level=level,
            candidate_id=candidate,
            structure=structure() if level < 2 else RELAXED,
            promotion=decision,
        )
        raw = report(given, spec, (bodies or {}).get(level))
        outputs.append(JsonStageAdapter(level).read_output(spec, given, raw))
        if level < last:
            extra = clearance(outputs[-1]) if level == 3 else {}
            decision = decide(outputs, level, spec, **extra)
    return outputs
