"""An assay belongs to the phase that was identified, and to nothing else."""

from __future__ import annotations

import pytest
from lab_samples import OTHER, PROTOCOL, TARGET, THIRD, assay, receipt, reconciled, request
from tessera_materials_lab import LabRefused, bind_assay, open_reconciliation

MIXED = {"mixed_phase_attribution": True, "phase_mixture": ["target", "other"]}


def refused(record, *args, **kwargs):
    with pytest.raises(LabRefused) as caught:
        bind_assay(assay(record, *args, **kwargs), record)
    return caught.value.code.removeprefix("materials_lab_")


def test_a_target_phase_assay_binds_with_its_evidence():
    record = reconciled("target_phase")
    bound = bind_assay(assay(record), record)
    assert (bound.phase, bound.mixture, bound.measures_pure_target) == (TARGET, (), True)
    assert bound.phase_evidence_digests == (record.entries[0].xrd.digest,)
    assert bound.reconciliation_digest == record.digest


def test_a_target_phase_assay_cannot_name_another_phase_or_a_mixture():
    record = reconciled("target_phase")
    assert refused(record, "other") == "assay_phase_mismatch"
    assert refused(record, **MIXED) == "assay_phase_mismatch"


@pytest.mark.parametrize("state", ["not_attempted", "synthesis_failed", "inconclusive"])
@pytest.mark.parametrize("phase", ["target", "other"])
def test_no_assay_binds_without_an_identified_phase(state, phase):
    assert refused(reconciled(state), phase) == "assay_phase_unidentified"


def test_a_wrong_phase_assay_binds_to_what_was_made():
    record = reconciled("wrong_phase")
    assert refused(record, "target") == "assay_target_attribution_refused"
    assert refused(record, "target", **MIXED) == "assay_target_attribution_refused"
    assert refused(record, "third") == "assay_phase_mismatch"
    bound = bind_assay(assay(record, "other"), record)
    assert bound.phase == OTHER and bound.planned_target == TARGET
    assert not bound.measures_pure_target


def test_several_wrong_phases_are_declared_as_a_mixture():
    record = reconciled("wrong_phase", (OTHER, THIRD))
    assert refused(record, "other") == "assay_mixture_undeclared"
    declared = {"mixed_phase_attribution": True, "phase_mixture": ["other", "third"]}
    assert bind_assay(assay(record, "other", **declared), record).mixture == (OTHER, THIRD)


def test_a_mixed_phase_assay_must_declare_the_whole_mixture():
    record = reconciled("mixed_phase")
    undeclared = "assay_mixture_undeclared"
    assert refused(record, "target") == undeclared
    for mixture in (["target"], ["target", "third"], ["target", "other", "third"]):
        given = MIXED | {"phase_mixture": mixture}
        assert refused(record, "target", **given) == undeclared
    assert refused(record, "target", phase_mixture=["target", "other"]) == undeclared
    assert refused(record, "target", mixed_phase_attribution=True) == undeclared
    assert refused(record, "third", **MIXED) == "assay_phase_mismatch"
    for primary in ("target", "other"):
        bound = bind_assay(assay(record, primary, **MIXED), record)
        assert bound.state == "mixed_phase" and set(bound.mixture) == {TARGET, OTHER}
        assert not bound.measures_pure_target


def test_an_assay_needs_a_reconciled_item_of_the_same_batch():
    record = reconciled("target_phase")
    assert refused(record, batch_digest="9" * 64) == "assay_batch_mismatch"
    assert refused(record, receipt=receipt(lab_id="lab-2")) == "assay_batch_mismatch"
    assert refused(record, item_id="item-9") == "item_unknown"
    assert refused(open_reconciliation(request(), PROTOCOL)) == "assay_item_unreconciled"


def test_vocabulary_metrics_keep_their_unit_and_range():
    record = reconciled("target_phase")
    assert refused(record, unit="cm3/g") == "assay_unit_mismatch"
    assert refused(record, value=-1.0) == "record_malformed"
    assert refused(record, value=float("inf")) == "record_malformed"
    other = assay(record, property_name="bet_surface_area", unit="m2/g", value=900.0)
    assert bind_assay(other, record).assay.unit == "m2/g"


def test_an_edited_state_does_not_get_through():
    record = reconciled("wrong_phase")
    forged = record.entries[0].model_copy(update={"state": "target_phase"})
    copy = record.model_copy(update={"entries": (forged,)})
    assert refused(copy, "target") == "state_phases_disagree"
