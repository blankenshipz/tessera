from __future__ import annotations

import pytest
from tessera_materials import SplitRefused, verify_split


def record(name, partition, system, polymorph=None, framework=None):
    return {
        "candidate_id": name,
        "partition": partition,
        "chemical_system": system,
        "polymorph_group": polymorph or f"poly-{name}",
        "parent_framework": framework or f"frame-{name}",
    }


def clean():
    return [
        record("a", "train", "C-O-Zn", "p1", "f1"),
        record("b", "train", "C-O-Zn", "p1", "f1"),
        record("c", "validation", "Mg-O"),
        record("d", "sealed_holdout", "Al-O"),
    ]


def refused(records) -> SplitRefused:
    with pytest.raises(SplitRefused) as caught:
        verify_split(records)
    return caught.value


def test_a_disjoint_split_is_accepted():
    assert verify_split(clean()) == {"train": 2, "validation": 1, "sealed_holdout": 1}


@pytest.mark.parametrize("partition", ["validation", "sealed_holdout"])
@pytest.mark.parametrize(
    ("key", "value"),
    [("chemical_system", "C-O-Zn"), ("polymorph_group", "p1"), ("parent_framework", "f1")],
)
def test_a_group_shared_with_train_is_leakage(partition, key, value):
    records = clean()
    records.append(record("leak", partition, "Ca-O") | {key: value})
    error = refused(records)
    assert error.code == "materials_split_leakage"
    assert key in error.detail
    assert refused(records[::-1]).code == "materials_split_leakage"


def test_validation_and_holdout_must_differ_too():
    records = [*clean(), record("leak", "sealed_holdout", "Mg-O")]
    assert refused(records).code == "materials_split_leakage"


def test_spelling_does_not_hide_leakage():
    records = [*clean(), record("leak", "sealed_holdout", "Ca-O", framework=" F1 ")]
    assert refused(records).code == "materials_split_leakage"


@pytest.mark.parametrize("key", ["chemical_system", "polymorph_group", "parent_framework"])
@pytest.mark.parametrize("value", [None, "", "  "])
def test_a_missing_group_key_is_refused(key, value):
    records = clean()
    records[0][key] = value
    assert refused(records).code == "materials_split_group_key_missing"
    del records[0][key]
    assert refused(records).code == "materials_split_group_key_missing"


def test_other_refusals():
    def changed(**changes):
        return [clean()[0] | changes, *clean()[1:]]

    for changes, code in (
        ({"chemical_system": "Zn-O-C"}, "materials_split_group_key_invalid"),
        ({"polymorph_group": 7}, "materials_split_group_key_invalid"),
        ({"partition": "test"}, "materials_split_partition_unknown"),
        ({"partition": None}, "materials_split_partition_unknown"),
        ({"candidate_id": ""}, "materials_split_record_invalid"),
        ({"candidate_id": "b"}, "materials_split_candidate_repeated"),
    ):
        assert refused(changed(**changes)).code == code
    assert refused(["text"]).code == "materials_split_record_invalid"
    assert refused(clean()[:-1]).code == "materials_split_partition_empty"
    assert refused([]).code == "materials_split_partition_empty"
