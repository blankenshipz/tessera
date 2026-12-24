"""Synthetic protocols, batches and results. No value here is a measurement."""

from __future__ import annotations

from datetime import UTC, datetime

from tessera_materials import HazardScreenPolicy, HazardSubject, evaluate_hazard_screen
from tessera_materials.plan import HazardScreenPin
from tessera_materials_lab import (
    CharacterizationStep,
    LabProtocol,
    PhaseRef,
    ProtocolStep,
    reconcile_batch,
)

NOW = datetime(2026, 6, 1, tzinfo=UTC)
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
                "rule_id": f"{effect}-{element}",
                "match": "elements",
                "elements": [element],
                "effect": effect,
                "reason": "Synthetic rule.",
            }
            for element, effect in (("He", "review"), ("Ne", "restricted"))
        ],
    }
)
TARGET = PhaseRef(phase_id="target", chemical_system="O-Zn", structure_digest="1" * 64)
OTHER = PhaseRef(phase_id="other", chemical_system="O-Zn", structure_digest="2" * 64)
THIRD = PhaseRef(phase_id="third", chemical_system="Zn")
PROTOCOL = LabProtocol(
    protocol_id="protocol-1",
    protocol_version="1",
    lab_id="lab-1",
    hazard_screen=HazardScreenPin(
        policy_id=POLICY.policy_id,
        policy_version=POLICY.policy_version,
        policy_digest=POLICY.digest,
    ),
    synthesis=[ProtocolStep(step_id="s1", kind="heat", instruction="Synthetic step.")],
    characterization=[
        CharacterizationStep(step_id="c1", method="powder_xrd", instruction="Synthetic step.")
    ],
)


def dump(record):
    return record.model_dump(mode="json")


def item(name="item-1", elements=("O", "Zn"), screened_at=NOW, **changes):
    subject = HazardSubject(candidate_id=name, elements=list(elements))
    value = {
        "item_id": name,
        "candidate_id": name,
        "target_phase": dump(TARGET),
        "hazard_subject": dump(subject),
        "hazard_screen": dump(evaluate_hazard_screen(subject, POLICY, now=screened_at)),
    }
    return value | changes


def batch(items=None, **changes):
    value = {
        "batch_id": "batch-1",
        "lab_id": "lab-1",
        "protocol_digest": PROTOCOL.digest,
        "items": items or [item()],
    }
    return value | changes


def release(content, **changes):
    from tessera_materials_lab import SynthesisBatch

    value = {
        "release_id": "release-1",
        "role": "owner",
        "decision": "released",
        "released_by": "instance-owner",
        "batch_digest": SynthesisBatch.model_validate(content).digest,
        "released_at": "2026-05-31T00:00:00Z",
        "expires_at": "2026-06-30T00:00:00Z",
    }
    return value | changes


def request(items=None, **changes):
    content = batch(items)
    return {"batch": content, "owner_release": release(content, **changes)}


def receipt(**changes):
    value = {
        "lab_id": "lab-1",
        "receipt_digest": "a" * 64,
        "signed_at": "2026-06-10T00:00:00Z",
        "operator_id": "operator-1",
        "notes": "Synthetic.",
    }
    return value | changes


def xrd(phases=((TARGET, 0.9),), name="item-1", **changes):
    value = {
        "interpretation_id": "xrd-1",
        "item_id": name,
        "pattern_digest": "b" * 64,
        "pattern_uri": "s3://example-bucket/pattern.xy",
        "instrument_settings": {
            "radiation_source": "Cu K-alpha",
            "wavelength_angstrom": 1.5406,
            "two_theta_min_deg": 5.0,
            "two_theta_max_deg": 90.0,
            "step_size_deg": 0.02,
            "temperature_k": 298.0,
        },
        "fit": {
            "r_wp": 8.0,
            "r_exp": 5.0,
            "gof": 1.6,
            "identified_phases": [
                {"phase": dump(phase), "weight_fraction": share} for phase, share in phases
            ],
        },
        "interpreter": "synthetic-refiner",
        "interpreter_version": "1.0",
        "disagreement_flag": False,
    }
    return value | changes


PHASES = {
    "not_attempted": (),
    "synthesis_failed": (),
    "wrong_phase": (OTHER,),
    "mixed_phase": (TARGET, OTHER),
    "target_phase": (TARGET,),
    "inconclusive": (),
}


def entry(state="target_phase", name="item-1", phases=None, **changes):
    phases = PHASES[state] if phases is None else phases
    value = {
        "item_id": name,
        "state": state,
        "identified_phases": [dump(phase) for phase in phases],
        "xrd": xrd([(phase, None) for phase in phases], name) if phases else None,
        "receipt": receipt(),
    }
    return value | changes


def reconciled(state, phases=None):
    return reconcile_batch(request(), PROTOCOL, [entry(state, phases=phases)])


def assay(record, phase="target", **changes):
    value = {
        "assay_id": "assay-1",
        "batch_digest": record.batch_digest,
        "item_id": "item-1",
        "property_name": "materials.adsorption_uptake",
        "value": 3.0,
        "uncertainty": 0.1,
        "unit": "mol/kg",
        "conditions": "CO2 at 298 K and 1 bar.",
        "attributed_phase_id": phase,
        "data_digest": "c" * 64,
        "receipt": receipt(),
    }
    return value | changes
