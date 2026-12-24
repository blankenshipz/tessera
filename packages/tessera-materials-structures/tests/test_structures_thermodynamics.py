from __future__ import annotations

import pytest
from tessera_materials_structures import (
    EnergyMethod,
    HullClaim,
    NoveltyClaim,
    StabilityClaim,
    ThermodynamicClaimError,
    validate_claim,
)

PBE = {
    "code": "example-dft",
    "code_version": "1.0",
    "functional": "PBE",
    "settings": {"cutoff_ev": 520, "spin": True},
}
R2SCAN = PBE | {"functional": "r2SCAN"}


def method_id(method) -> str:
    return EnergyMethod(**method).method_id


def phase(name="ref-1", method=PBE):
    return {"phase_id": name, "formula": "ZnO", "energy_ev_per_atom": -4.5, "method": method}


def hull(**changes):
    return {
        "candidate_id": "cand-1",
        "energy_above_hull_ev_per_atom": 0.01,
        "uncertainty_ev_per_atom": 0.03,
        "method": PBE,
        "reference_phases": [phase()],
        "reference_set_version": "example-2026.01",
        "corrections": [],
    } | changes


def stability(**changes):
    return {"label": "stable", "threshold_ev_per_atom": 0.025, "hull": hull()} | changes


def refused(model, value) -> str:
    with pytest.raises(ThermodynamicClaimError) as caught:
        validate_claim(model, value)
    return caught.value.code


def test_a_complete_claim_is_accepted():
    claim = validate_claim(StabilityClaim, stability())
    assert claim.threshold_within_uncertainty
    assert StabilityClaim.model_validate_json(claim.model_dump_json()) == claim


@pytest.mark.parametrize("bare", ["stable", {"label": "stable"}, {"label": "stable", "hull": None}])
def test_a_bare_stable_label_is_refused(bare):
    assert refused(StabilityClaim, bare) == "stability_label_bare"


@pytest.mark.parametrize("field", sorted(set(hull()) - {"candidate_id"}))
def test_every_part_of_a_hull_claim_is_required(field):
    value = hull()
    del value[field]
    assert refused(HullClaim, value) == "missing"
    assert refused(StabilityClaim, stability(hull=value)) == "missing"


def test_other_incomplete_claims():
    assert refused(HullClaim, hull(uncertainty_ev_per_atom=0.0)) == "greater_than"
    assert refused(HullClaim, hull(uncertainty_ev_per_atom=None)) == "float_type"
    assert refused(HullClaim, hull(reference_phases=[])) == "too_short"
    assert refused(HullClaim, hull(method=PBE | {"settings": {}})) == "too_short"
    assert refused(HullClaim, hull(stable=True)) == "extra_forbidden"
    assert refused(HullClaim, hull(reference_phases=[phase(), phase()])) == (
        "reference_phase_repeated"
    )


def test_the_label_must_agree_with_its_own_numbers():
    high = hull(energy_above_hull_ev_per_atom=0.2)
    assert refused(StabilityClaim, stability(hull=high)) == "stability_label_inconsistent"
    assert refused(StabilityClaim, stability(label="unstable")) == "stability_label_inconsistent"
    validate_claim(StabilityClaim, stability(label="metastable", hull=high))


def test_mixed_methods_need_a_declared_correction():
    phases = [phase(), phase("ref-2", R2SCAN)]
    assert refused(HullClaim, hull(reference_phases=phases)) == "hull_methods_mixed"
    correction = {
        "scheme": "example-mixing",
        "version": "1",
        "from_method_id": method_id(R2SCAN),
        "to_method_id": method_id(PBE),
    }
    claim = validate_claim(HullClaim, hull(reference_phases=phases, corrections=[correction]))
    assert claim.corrections[0].scheme == "example-mixing"
    backwards = correction | {
        "from_method_id": method_id(PBE),
        "to_method_id": method_id(R2SCAN),
    }
    assert refused(HullClaim, hull(reference_phases=phases, corrections=[backwards])) == (
        "hull_methods_mixed"
    )


def test_a_settings_change_is_another_method():
    other = PBE | {"settings": {"cutoff_ev": 400, "spin": True}}
    assert refused(HullClaim, hull(reference_phases=[phase(method=other)])) == "hull_methods_mixed"


NOVELTY = {
    "candidate_id": "cand-1",
    "found_in_reference_set": False,
    "reference_set_id": "example-set",
    "reference_set_version": "2026.01",
    "reference_set_date": "2026-01-15",
    "matching_method": "fingerprint match",
}


def test_novelty_is_relative_to_a_dated_reference_set():
    claim = validate_claim(NoveltyClaim, NOVELTY)
    assert claim.statement == (
        "cand-1 was not found in example-set 2026.01 (dated 2026-01-15) using fingerprint match"
    )
    assert refused(NoveltyClaim, "new to science") == "novelty_reference_missing"
    for field in ("reference_set_version", "reference_set_date"):
        value = {k: v for k, v in NOVELTY.items() if k != field}
        assert refused(NoveltyClaim, value) == "novelty_reference_missing"
    assert refused(NoveltyClaim, NOVELTY | {"new_to_science": True}) == "extra_forbidden"
