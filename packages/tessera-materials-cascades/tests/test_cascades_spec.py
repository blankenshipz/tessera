"""The reference spec, its digest, and what a spec must pin."""

from __future__ import annotations

import hashlib
import json

import pytest
from cascade_samples import ADAPTER, SPEC, cascade, dft_method, image, potential
from tessera_materials_cascades import (
    LEVELS,
    CascadeRefused,
    CascadeSpec,
    load_cascade_spec,
)


def refused(value):
    with pytest.raises(CascadeRefused) as caught:
        load_cascade_spec(value)
    return caught.value.code


def edited(level, **changes):
    value = json.loads(SPEC.canonical_bytes())
    value["stages"][level] |= changes
    return value


def test_reference_cascade_has_the_five_levels_in_order():
    assert [stage.evaluator for stage in SPEC.stages] == [
        "validity_screen",
        "mlip_relaxation",
        "adsorption_sampling",
        "dft_check",
        "synthesis_characterization",
    ]
    assert [stage.executor for stage in SPEC.stages] == ["stage_image"] * 4 + ["external_lab"]
    assert SPEC.stages[4].images == () and SPEC.stages[4].promotion is None
    assert all(stage.images for stage in SPEC.stages[:4])


def test_digest_is_deterministic_and_covers_the_stored_bytes():
    assert cascade().digest == SPEC.digest
    assert hashlib.sha256(SPEC.canonical_bytes()).hexdigest() == SPEC.digest
    assert load_cascade_spec(SPEC.canonical_bytes()).digest == SPEC.digest
    reference = SPEC.plan_reference()
    assert (reference.cascade_id, reference.spec_digest) == (SPEC.cascade_id, SPEC.digest)


@pytest.mark.parametrize(
    "changes",
    [
        {"thresholds": {"min_selectivity": 49.0}},
        {"dft_image": image("dftcode", fill="9")},
        {"dft_method": dft_method(scf_tolerance_ev=1e-5)},
        {"cascade_version": "2"},
    ],
)
def test_any_change_is_another_digest(changes):
    assert cascade(**changes).digest != SPEC.digest


@pytest.mark.parametrize(
    "changes",
    [
        {"image_digest": "a" * 64},
        {"image_digest": "sha256:abc"},
        {"image_digest": "sha256:" + "0" * 64},
        {"image_digest": "sha256:" + "a" * 64 + "\n"},
        {"image_ref": "registry.example.test/x@sha256:" + "a" * 64},
        {"tool_version": "latest"},
    ],
)
def test_an_unpinned_image_is_refused(changes):
    row = SPEC.stages[0].images[0].model_dump(mode="json") | changes
    assert refused(edited(0, images=[row])) == "materials_cascade_image_unpinned"


def test_placeholder_settings_digest_is_refused():
    row = SPEC.stages[0].images[0].model_dump(mode="json") | {"settings_digest": "0" * 64}
    assert refused(edited(0, images=[row])) == "materials_cascade_spec_malformed"


def test_pinned_image_form():
    assert image("kups").pinned_image == "registry.example.test/kups@sha256:" + "a" * 64


def test_a_computed_level_needs_an_image_and_the_lab_level_takes_none():
    assert refused(edited(1, images=[])) == "materials_cascade_image_unpinned"
    row = image("robot").model_dump(mode="json")
    assert refused(edited(4, images=[row])) == "materials_cascade_spec_malformed"


@pytest.mark.parametrize("level", range(5))
def test_every_level_records_its_main_risk(level):
    assert [risk.risk_id for risk in SPEC.stages[level].risks] == [LEVELS[level].risk_id]
    other = [{"risk_id": "something-else", "statement": "Other."}]
    for risks in ([], other):
        assert refused(edited(level, risks=risks)) == "materials_cascade_risk_missing"


@pytest.mark.parametrize("family", ["orb", "mattersim"])
def test_kups_needs_an_adapter_for_orb_and_mattersim(family):
    with pytest.raises(CascadeRefused) as caught:
        cascade(sampling_potential=potential(family))
    assert caught.value.code == "materials_cascade_potential_adapter_required"
    spec = cascade(sampling_potential=potential(family), sampling_adapter=ADAPTER)
    assert spec.stages[2].potential_adapter == ADAPTER


@pytest.mark.parametrize("family", ["mace", "uma"])
def test_kups_supports_mace_and_uma_itself(family):
    assert cascade(sampling_potential=potential(family)).stages[2].potential_adapter is None
    with pytest.raises(CascadeRefused):
        cascade(sampling_potential=potential(family), sampling_adapter=ADAPTER)


def test_the_adapter_digest_is_part_of_the_spec_digest():
    specs = [
        cascade(
            sampling_potential=potential("orb"),
            sampling_adapter=ADAPTER.model_copy(update={"adapter_digest": fill * 64}),
        )
        for fill in "12"
    ]
    assert specs[0].digest != specs[1].digest


@pytest.mark.parametrize("value", [0, -1.0, True, "520"])
def test_dft_needs_positive_convergence_settings(value):
    with pytest.raises(CascadeRefused) as caught:
        cascade(dft_method=dft_method(energy_cutoff_ev=value))
    assert caught.value.code == "materials_cascade_dft_settings_incomplete"


def test_the_energy_method_must_name_a_pinned_tool():
    with pytest.raises(CascadeRefused):
        cascade(dft_image=image("othercode"))


def test_levels_cannot_be_dropped_reordered_or_renamed():
    value = json.loads(SPEC.canonical_bytes())
    for stages in (value["stages"][:4], value["stages"][::-1], value["stages"] * 2):
        assert refused(value | {"stages": stages}) == "materials_cascade_spec_malformed"
    assert refused(edited(1, evaluator="dft_check")) == "materials_cascade_spec_malformed"


@pytest.mark.parametrize(
    "change",
    [
        {"to_level": 3},
        {"thresholds": []},
        {"metric": "materials.adsorption_uptake"},
        {"comparison": "ge"},
        {"unit": "kJ/mol"},
    ],
)
def test_a_rule_bounds_what_its_level_measures(change):
    rule = SPEC.stages[1].promotion.model_dump(mode="json")
    if set(change) <= set(rule):
        rule |= change
    else:
        rule["thresholds"][0] |= change
    assert refused(edited(1, promotion=rule)).startswith("materials_cascade_")


def test_level_zero_cannot_drop_the_hazard_check():
    rule = SPEC.stages[0].promotion.model_dump(mode="json")
    rule["thresholds"] = rule["thresholds"][:1]
    assert refused(edited(0, promotion=rule)) == "materials_cascade_rule_malformed"


@pytest.mark.parametrize("value", [None, b"{", "[]", [], {}, {"extra": 1}])
def test_unreadable_specs_are_refused(value):
    assert refused(value) == "materials_cascade_spec_malformed"


def test_a_copy_with_unchecked_changes_is_refused():
    assert isinstance(SPEC, CascadeSpec)
    assert refused(SPEC.model_copy(update={"stages": SPEC.stages[:2]})).startswith("materials_")
