"""Every planned item gets exactly one of six states."""

from __future__ import annotations

import pytest
from lab_samples import (
    OTHER,
    PROTOCOL,
    TARGET,
    THIRD,
    dump,
    entry,
    item,
    receipt,
    reconciled,
    request,
    xrd,
)
from tessera_materials_lab import (
    RECONCILED_STATES,
    LabProtocol,
    LabRefused,
    PhaseRef,
    open_reconciliation,
    reconcile_batch,
)
from tessera_materials_lab.errors import validated

NAMES = [f"item-{number}" for number in range(1, 7)]


def full_request():
    return request([item(name) for name in NAMES])


def refusal(call, *args):
    with pytest.raises(LabRefused) as caught:
        call(*args)
    return caught.value.code


def refused(*entries, given=None):
    return refusal(reconcile_batch, given or request(), PROTOCOL, entries)


def test_the_six_states():
    assert set(RECONCILED_STATES) == {
        "not_attempted",
        "synthesis_failed",
        "wrong_phase",
        "mixed_phase",
        "target_phase",
        "inconclusive",
    }
    assert len(RECONCILED_STATES) == 6


def test_a_complete_batch_counts_each_state():
    pairs = zip(NAMES, RECONCILED_STATES, strict=True)
    record = reconcile_batch(full_request(), PROTOCOL, [entry(s, name) for name, s in pairs])
    summary = record.summary()
    assert summary.counts == dict.fromkeys(RECONCILED_STATES, 1)
    assert (summary.planned, summary.reconciled, summary.complete) == (6, 6, True)
    assert summary.protocol_digest == PROTOCOL.digest
    assert summary.reconciliation_digest == record.digest


def test_an_open_batch_is_incomplete_until_the_last_item():
    record = open_reconciliation(full_request(), PROTOCOL)
    assert record.summary().missing_item_ids == tuple(NAMES)
    for name in NAMES:
        assert not record.complete
        assert refusal(record.require_complete) == "materials_lab_items_missing"
        record = record.settle(entry("not_attempted", name))
    assert record.require_complete().counts["not_attempted"] == 6


def test_a_missing_item_is_refused():
    entries = [entry("not_attempted", name) for name in NAMES[:-1]]
    assert refused(*entries, given=full_request()) == "materials_lab_items_missing"
    assert refused() == "materials_lab_items_missing"


def test_a_second_state_is_refused():
    repeated = "materials_lab_item_already_reconciled"
    assert refused(entry(), entry()) == repeated
    settled = open_reconciliation(request(), PROTOCOL).settle(entry("inconclusive"))
    assert refusal(settled.settle, entry("target_phase")) == repeated


def test_an_unknown_item_is_refused():
    assert refused(entry(), entry("not_attempted", "item-9")) == "materials_lab_item_unknown"


@pytest.mark.parametrize("state", ["success", "TARGET_PHASE", "", None, 1, ["target_phase"]])
def test_an_invalid_state_is_refused(state):
    assert refused(entry() | {"state": state}) == "materials_lab_state_invalid"


@pytest.mark.parametrize(
    ("state", "phases"),
    [
        ("target_phase", (OTHER,)),
        ("target_phase", (TARGET, OTHER)),
        ("target_phase", ()),
        ("wrong_phase", (TARGET,)),
        ("wrong_phase", (OTHER, TARGET)),
        ("wrong_phase", ()),
        ("mixed_phase", (TARGET,)),
        ("mixed_phase", ()),
        ("inconclusive", (TARGET,)),
        ("synthesis_failed", (OTHER,)),
        ("not_attempted", (TARGET,)),
    ],
)
def test_the_state_must_agree_with_the_phases(state, phases):
    code = refused(entry(state, phases=phases))
    assert code == "materials_lab_state_phases_disagree"


def test_renaming_the_target_does_not_make_it_the_wrong_phase():
    alias = PhaseRef(
        phase_id="alias", chemical_system="O-Zn", structure_digest=TARGET.structure_digest
    )
    code = refused(entry("wrong_phase", phases=(alias,)))
    assert code == "materials_lab_state_phases_disagree"


def test_an_identified_phase_needs_evidence():
    assert refused(entry(xrd=None)) == "materials_lab_phase_evidence_missing"
    assert reconcile_batch(
        request(), PROTOCOL, [entry(xrd=None, evidence_digests=["d" * 64])]
    ).complete


def test_the_xrd_record_must_cover_this_item_and_these_phases():
    disagree = "materials_lab_state_phases_disagree"
    assert refused(entry(xrd=xrd(name="item-2"))) == disagree
    assert refused(entry(xrd=xrd(((OTHER, None),)))) == disagree
    assert refused(entry("mixed_phase", xrd=xrd(((TARGET, 0.5), (THIRD, 0.5))))) == disagree


def test_an_inconclusive_item_keeps_its_xrd_record():
    assert reconcile_batch(request(), PROTOCOL, [entry("inconclusive", xrd=xrd())]).complete


@pytest.mark.parametrize("changes", [{"lab_id": "lab-2"}, {"signed_at": "2026-05-30T00:00:00Z"}])
def test_the_receipt_must_fit_the_batch(changes):
    code = refused(entry(receipt=receipt(**changes)))
    assert code == "materials_lab_receipt_mismatch"


def test_receipt_provenance_is_required():
    for field in ("lab_id", "receipt_digest", "signed_at", "operator_id"):
        value = receipt()
        del value[field]
        assert refused(entry(receipt=value)) == "materials_lab_record_malformed"
    assert refused(entry(receipt=receipt(receipt_digest="0" * 64))).startswith("materials_lab")


def test_the_batch_is_bound_to_its_protocol():
    other = validated(LabProtocol, dump(PROTOCOL) | {"protocol_version": "2"})
    code = refusal(reconcile_batch, request(), other, [entry()])
    assert code == "materials_lab_protocol_mismatch"


def test_an_edited_record_is_refused():
    record = reconciled("wrong_phase")
    forged = record.entries[0].model_copy(update={"state": "target_phase"})
    copy = record.model_copy(update={"entries": (forged,)})
    for call in (copy.summary, copy.require_complete):
        assert refusal(call) == "materials_lab_state_phases_disagree"
