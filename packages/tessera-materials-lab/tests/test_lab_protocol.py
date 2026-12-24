"""Protocols and batch requests: the hazard screen and owner release cannot be left out."""

from __future__ import annotations

from datetime import timedelta

import pytest
from lab_samples import NOW, POLICY, PROTOCOL, THIRD, batch, dump, item, release, request
from tessera_materials import HazardScreenPolicy, MaterialsRefused
from tessera_materials_lab import LabProtocol, SynthesisBatchRequest, require_released_batch
from tessera_materials_lab.errors import validated


def check(value, at=NOW, protocol=PROTOCOL, policy=POLICY):
    return require_released_batch(value, protocol=protocol, policy=policy, now=at)


def refusal(value, **kwargs):
    with pytest.raises(MaterialsRefused) as caught:
        check(value, **kwargs)
    return caught.value.code


def test_a_screened_and_released_batch_is_accepted():
    accepted = check(request([item("item-1"), item("item-2")]))
    assert [row.item_id for row in accepted.batch.items] == ["item-1", "item-2"]
    assert check(accepted) == accepted
    assert accepted.digest == check(request([item("item-1"), item("item-2")])).digest


@pytest.mark.parametrize("missing", ["absent", "null"])
def test_every_item_needs_a_screen(missing):
    row = item("item-2")
    row["hazard_screen"] = None
    if missing == "absent":
        del row["hazard_screen"]
    value = request()
    value["batch"]["items"].append(row)
    assert refusal(value) == "materials_hazard_screen_missing"


@pytest.mark.parametrize(
    ("element", "code"),
    [("He", "materials_hazard_screen_failed"), ("Ne", "materials_hazard_restricted_substance")],
)
def test_a_screen_that_did_not_pass_is_refused(element, code):
    value = request()
    value["batch"]["items"] = [item(elements=("O", "Zn", element))]
    assert refusal(value) == code


def test_a_screen_edited_to_pass_is_refused():
    row = item(elements=("O", "Zn", "He"))
    row["hazard_screen"] |= {"outcome": "passed", "findings": []}
    assert refusal(request([row])) == "materials_hazard_screen_not_reproduced"


def test_an_expired_or_future_screen_is_refused():
    late = request(expires_at="2026-12-01T00:00:00Z")
    assert refusal(late, at=NOW + timedelta(days=30)) == "materials_hazard_screen_expired"
    early = request([item(screened_at=NOW + timedelta(days=1))])
    assert refusal(early) == "materials_hazard_screen_not_yet_valid"


def test_the_policy_must_be_the_one_the_protocol_pins():
    rules = [rule.model_dump() for rule in POLICY.rules[:1]]
    other = HazardScreenPolicy.model_validate(POLICY.model_dump() | {"rules": rules})
    assert refusal(request(), policy=other) == "materials_hazard_screen_policy_mismatch"
    newer = HazardScreenPolicy.model_validate(POLICY.model_dump() | {"policy_version": "2"})
    assert refusal(request(), policy=newer) == "materials_lab_protocol_mismatch"


def test_the_subject_must_cover_the_target():
    value = request()
    value["batch"]["items"] = [item(elements=("O",))]
    assert refusal(value) == "materials_lab_hazard_subject_incomplete"
    value["batch"]["items"] = [item() | {"candidate_id": "cand-9"}]
    assert refusal(value) == "materials_lab_hazard_subject_incomplete"


def test_the_owner_release_is_required():
    required = "materials_lab_owner_release_required"
    assert refusal({"batch": batch()}) == required
    assert refusal({"batch": batch(), "owner_release": None}) == required


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"batch_digest": "9" * 64}, "materials_lab_owner_release_mismatch"),
        ({"expires_at": "2026-06-01T00:00:00Z"}, "materials_lab_owner_release_expired"),
        ({"released_at": "2026-06-02T00:00:00Z"}, "materials_lab_owner_release_not_yet_valid"),
        ({"expires_at": "2026-05-31T00:00:00Z"}, "materials_lab_owner_release_mismatch"),
        ({"role": "agent"}, "materials_lab_record_malformed"),
        ({"decision": "pending"}, "materials_lab_record_malformed"),
    ],
)
def test_the_release_must_be_the_owners_and_current(changes, code):
    assert refusal(request(**changes)) == code


def test_a_release_does_not_cover_a_changed_batch():
    signed = release(batch())
    value = {"batch": batch([item("item-1"), item("item-2")]), "owner_release": signed}
    assert refusal(value) == "materials_lab_owner_release_mismatch"
    accepted = check(request())
    changed = accepted.batch.model_copy(update={"batch_id": "batch-2"})
    copy = accepted.model_copy(update={"batch": changed})
    assert refusal(copy) == "materials_lab_owner_release_mismatch"


def test_the_batch_runs_under_one_protocol():
    other = validated(LabProtocol, dump(PROTOCOL) | {"protocol_version": "2"})
    assert other.digest != PROTOCOL.digest
    assert refusal(request(), protocol=other) == "materials_lab_protocol_mismatch"


def test_planned_item_ids_are_unique():
    value = request()
    value["batch"]["items"] *= 2
    assert refusal(value) == "materials_lab_item_repeated"


@pytest.mark.parametrize(
    "field", ["command", "instrument_commands", "robotMotion", "Actuator-1", "gcode", "setpoint_k"]
)
def test_command_fields_are_refused_by_name(field):
    code = "materials_lab_instrument_command_refused"
    assert refusal(request() | {field: "go"}) == code
    value = request()
    value["batch"]["items"][0][field] = "go"
    assert refusal(value) == code
    steps = dump(PROTOCOL)
    steps["synthesis"][0][field] = "go"
    with pytest.raises(MaterialsRefused) as caught:
        validated(LabProtocol, steps)
    assert caught.value.code == code


def test_other_unknown_fields_are_refused_too():
    assert refusal(request() | {"priority": 1}) == "materials_lab_record_malformed"


def test_a_protocol_needs_xrd_and_unique_steps():
    value = dump(PROTOCOL)
    value["characterization"][0]["method"] = "gas_sorption"
    with pytest.raises(MaterialsRefused):
        validated(LabProtocol, value)
    value = dump(PROTOCOL)
    value["synthesis"] *= 2
    with pytest.raises(MaterialsRefused) as caught:
        validated(LabProtocol, value)
    assert caught.value.code == "materials_lab_item_repeated"


def test_the_schema_alone_enforces_screen_and_release():
    assert SynthesisBatchRequest.model_validate(request())
    with pytest.raises(ValueError):
        SynthesisBatchRequest.model_validate({"batch": batch()})
    assert THIRD.structure_digest is None
