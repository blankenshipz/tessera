"""Group-disjoint split locks and the deterministic overlap report."""

import hashlib
import itertools
import json
import random
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from tessera_control import group_splits as groups
from tessera_control.dataset_bundle_models import (
    BUNDLE_REFUSAL_CODES,
    SPLIT_LABELS,
    BundleIndexEntry,
    BundleRefused,
    model_bytes,
)
from tessera_control.group_splits import GROUP_REFUSAL_CODES, GroupSplitRefused


def rec(record_id, split, **keys):
    return {"record_id": record_id, "split": split, "group_keys": keys}


DISJOINT = [
    rec("rutile", "train", polymorph_group="TiO2", chemical_system="O-Ti"),
    rec("anatase", "train", polymorph_group="TiO2", chemical_system="O-Ti"),
    rec("quartz", "validation", polymorph_group="SiO2", chemical_system="O-Si"),
    rec("corundum", "test", polymorph_group="Al2O3", chemical_system="Al-O"),
    rec("diamond", "holdout", polymorph_group="C", chemical_system="C"),
    rec("halite", "sealed", polymorph_group="NaCl", chemical_system="Cl-Na"),
]
NAMES = ["polymorph_group", "chemical_system"]
CROSSING = [
    *DISJOINT,
    rec("brookite", "test", polymorph_group="TiO2", chemical_system="O-Ti-x"),
]
CLAIM = {
    "algorithm": "structure-matcher",
    "version": "1.2",
    "threshold": 0.2,
    "namespaces": ["polymorph_group"],
}


SELF_REFERENCE = []
SELF_REFERENCE.append(SELF_REFERENCE)


def refused(code, call, *args, **kwargs):
    assert code in GROUP_REFUSAL_CODES
    with pytest.raises(GroupSplitRefused) as caught:
        call(*args, **kwargs)
    assert caught.value.code == code, caught.value
    return caught.value


def test_disjoint_groups_lock_group_ids_only():
    lock, report = groups.build_group_split_lock(DISJOINT, NAMES)
    raw = model_bytes(lock)
    assert b"rutile" not in raw and b"TiO2" in raw
    assert report.verdict == "disjoint"
    assert report.document()["totals"] == {
        "records": 6,
        "split_records": {"train": 2, "validation": 1, "test": 1, "holdout": 1, "sealed": 1},
        "groups": 10,
        "crossing_groups": 0,
    }
    digest = groups.group_split_lock_digest(lock)
    assert digest == hashlib.sha256(raw).hexdigest()
    for form in (lock, raw, json.loads(raw)):
        again = groups.verify_group_split_lock(form, DISJOINT, expected_lock_digest=digest)
        assert again == report


def test_polymorph_pair_across_train_and_test_is_refused():
    check = groups.check_group_disjoint_split(CROSSING, NAMES)
    assert (check.passed, check.code, check.lock) == (False, "group_overlap", None)
    assert check.check == "group_disjoint_split"
    document = check.report.document()
    assert document["verdict"] == "refused"
    system, polymorph = document["namespaces"]
    assert (system["namespace"], system["crossings"]) == ("chemical_system", [])
    assert polymorph["crossings"] == [
        {
            "group": "TiO2",
            "records": 3,
            "splits": [{"split": "train", "records": 2}, {"split": "test", "records": 1}],
        }
    ]
    assert polymorph["records_in_crossing_groups"] == 3
    assert polymorph["crossings_not_listed"] == 0
    # Only enforced namespaces matter.
    assert groups.check_group_disjoint_split(CROSSING, ["chemical_system"]).passed


@pytest.mark.parametrize(
    ("first", "second"),
    list(itertools.combinations(["train", "validation", "test", "holdout", "sealed"], 2)),
)
def test_every_pair_of_splits_is_enforced(first, second):
    records = [rec("a", first, site="s"), rec("b", second, site="s")]
    error = refused("group_overlap", groups.build_group_split_lock, records, ["site"])
    assert error.report.verdict == "refused"


def test_report_and_lock_are_byte_identical_in_any_order():
    expected = groups.overlap_report(CROSSING, NAMES, similarity=CLAIM)
    lock = groups.build_group_split_lock(DISJOINT, NAMES)[0]
    shuffler = random.Random(7)
    for _ in range(20):
        records = shuffler.sample(CROSSING, len(CROSSING))
        records = [
            {**r, "group_keys": dict(reversed(list(r["group_keys"].items())))} for r in records
        ]
        report = groups.overlap_report(records, NAMES[::-1], similarity=CLAIM)
        assert (report.content, report.digest) == (expected.content, expected.digest)
        other = groups.build_group_split_lock(shuffler.sample(DISJOINT, 6), set(NAMES))[0]
        assert model_bytes(other) == model_bytes(lock)
    assert expected.digest == hashlib.sha256(expected.content).hexdigest()


def test_report_names_its_records():
    renamed = [{**DISJOINT[0], "record_id": "other"}, *DISJOINT[1:]]
    first, second = (groups.overlap_report(r, NAMES).document() for r in (DISJOINT, renamed))
    assert first.pop("assignment_digest") != second.pop("assignment_digest")
    assert first == second


def test_similarity_claim_is_recorded_without_claiming_zero_contamination():
    lock, report = groups.build_group_split_lock(DISJOINT, NAMES, similarity=CLAIM)
    assert lock.similarity.model_dump(mode="json") == CLAIM
    document = report.document()
    assert document["similarity"] == CLAIM
    assert "does not claim zero contamination" in document["note"]
    plain, plain_report = groups.build_group_split_lock(DISJOINT, NAMES)
    assert groups.group_split_lock_digest(plain) != groups.group_split_lock_digest(lock)
    assert plain_report.document()["similarity"] is None


@pytest.mark.parametrize(
    "claim",
    [
        3,
        {},
        {**CLAIM, "threshold": float("nan")},
        {**CLAIM, "threshold": -1.0},
        {**CLAIM, "algorithm": ""},
        {**CLAIM, "namespaces": ["site"]},
        {**CLAIM, "namespaces": []},
        {**CLAIM, "extra": 1},
        groups.SimilarityClaim.model_construct(),
        groups.SimilarityClaim.model_construct(algorithm=SELF_REFERENCE),
    ],
)
def test_malformed_similarity_claims_are_refused(claim):
    refused(
        "group_similarity_invalid",
        groups.build_group_split_lock,
        DISJOINT,
        NAMES,
        similarity=claim,
    )


@pytest.mark.parametrize(
    ("code", "bad"),
    [
        ("group_key_missing", rec("x", "train")),
        ("group_key_missing", {"record_id": "x", "split": "train"}),
        ("group_split_unknown", rec("x", "dev", site="s")),
        ("group_split_unknown", rec("x", ["train"], site="s")),
        ("group_split_unknown", rec("x", None, site="s")),
        ("group_key_malformed", rec("x", "train", site="")),
        ("group_key_malformed", rec("x", "train", site=" s")),
        ("group_key_malformed", rec("x", "train", site="s\u200b")),
        ("group_key_malformed", rec("x", "train", site="e\u0301")),  # not NFC
        ("group_key_malformed", rec("x", "train", site="\ud800")),
        ("group_key_malformed", rec("x", "train", site="s", other="s\ufe0f")),  # not enforced
        ("group_key_malformed", rec("x", "train", site="s" * 201)),
        ("group_key_malformed", rec("x", "train", site=float("nan"))),
        ("group_key_malformed", rec("x", "train", site=["s"])),
        ("group_key_malformed", {**rec("x", "train"), "group_keys": None}),
        ("group_key_malformed", {**rec("x", "train"), "group_keys": {1: "s", "site": "s"}}),
        ("group_key_malformed", {**rec("x", "train"), "group_keys": {"site\n": "s"}}),
        ("group_record_malformed", rec(7, "train", site="s")),
        ("group_record_malformed", rec("a\n", "train", site="s")),
        ("group_record_malformed", None),
        ("group_record_duplicate", rec("ok", "train", site="s")),
    ],
)
def test_unreadable_records_fail_closed(code, bad):
    records = [rec("ok", "train", site="s"), bad]
    refused(code, groups.build_group_split_lock, records, ["site"])
    check = groups.check_group_disjoint_split(records, ["site"])
    assert (check.passed, check.code, check.report) == (False, code, None)


@pytest.mark.parametrize(
    ("plain", "variant"),
    [
        *(
            ("home", variant)
            for mark in (
                "\u00ad\u034f\u115f\u1160\u17b4\u180b\u180e\u200d\u2060\u2800\u3164\ufe00\ufe0f"
                "\ufeff\uffa0\U00016fe4\U0001d159\U000e0100"
                # Joiners, the hieroglyph mirror control and the object placeholder.
                "\u2d7f\U0001107f\U00013440\ufffc"
                # Stackers and modifiers with nothing of their own script to act on.
                "\u1039\u17d2\u1a60\u1bab\uaaf6\U00010a3f\U00011133\U000113d0\U0001193e"
                "\U00011a47\U00011a99\U00011d45\U00011d97\U00011f42"
                "\U0001bc9d\U0001da9b\U0001daa1"
            )
            for variant in ("home" + mark, "ho" + mark + "me")
        ),
        ("\u1780", "\u1780\u17d2"),  # a Khmer stacker with nothing to stack
        ("\u1780\u17d2\u1781", "\u1780\u17d2\u17d2\u1781"),
        ("\u1780a", "\u1780\u17d2a"),
        ("a b", "a  b"),
        ("a b", "a\u00a0b"),
        ("a b", "a\u3000b"),
        ("a b", "a\tb"),
        ("TiO2", "TiO\u2082"),
        ("home", "\uff48ome"),
        ("file", "\ufb01le"),
        ("\u03bc", "\u00b5"),
        ("\u00e9", "e\u0301"),
    ],
)
def test_a_disguised_group_cannot_cross_splits(plain, variant):
    records = [rec("a", "train", site=plain), rec("b", "test", site=variant)]
    refused("group_key_malformed", groups.build_group_split_lock, records, ["site"])
    line = {**records[1], "members": [{"path": "a.h5"}]}
    with pytest.raises(ValidationError):
        BundleIndexEntry.model_validate(line)
    # Skipping validation does not help either.
    records[1] = BundleIndexEntry.model_construct(**line)
    refused("group_key_malformed", groups.build_group_split_lock, records, ["site"])


@pytest.mark.parametrize(
    "key",
    [
        "a b",
        "\u00e9cole",
        "\u4e2d\u6587",
        "\ud55c\uae00",
        "P2_1/c",
        "\U0001f916",
        "\u1781\u17d2\u1798\u17c2\u179a",  # Khmer
        "\u1019\u1014\u1039\u1010\u101c\u1031\u1038",  # Mandalay
        "\u1021\u1004\u103a\u1039\u1002\u101c\u102d\u1010\u103a",  # a stacker after a mark
        "\U0001d800\U0001da9b\U0001daa1",
    ],
)
def test_visible_keys_are_kept_as_supplied(key):
    lock, _ = groups.build_group_split_lock([rec("a", "train", site=key)], ["site"])
    assert lock.partitions[0].groups == (key,)


@pytest.mark.parametrize(
    ("code", "fields"),
    [
        ("group_record_malformed", {}),
        ("group_record_malformed", {"record_id": 7, "split": "train"}),
        ("group_split_unknown", {"record_id": "x"}),
        ("group_split_unknown", {"record_id": "x", "split": "dev"}),
        ("group_key_missing", {"record_id": "x", "split": "train"}),
        ("group_key_malformed", {"record_id": "x", "split": "train", "group_keys": None}),
        ("group_key_malformed", {"record_id": "x", "split": "train", "group_keys": {"site": 1}}),
    ],
)
def test_index_entries_that_skipped_validation_are_checked(code, fields):
    entry = BundleIndexEntry.model_construct(**fields)
    for call in (groups.build_group_split_lock, groups.overlap_report):
        refused(code, call, [entry], ["site"])
    assert groups.check_group_disjoint_split([entry], ["site"]).code == code


def test_unenforced_namespaces_are_reported_without_changing_the_verdict():
    records = [
        rec("a", "train", site="s1", home="h1", robot="r1"),
        rec("b", "test", site="s2", home="h1", robot="r2"),
        rec("c", "sealed", site="s3", home="h2"),
    ]
    expected = [
        {"namespace": "home", "records": 3, "groups": 2, "crossing_groups": 1},
        {"namespace": "robot", "records": 2, "groups": 2, "crossing_groups": 0},
    ]
    for ordered in itertools.permutations(records):
        check = groups.check_group_disjoint_split(ordered, ["site"])
        assert check.passed and "enforced" in check.detail
        document = check.report.document()
        assert document["verdict"] == "disjoint"
        assert document["unenforced_namespaces"] == expected
        assert document["totals"]["groups"] == 3
        assert check.report == groups.overlap_report(records, ["site"])
    enforced = groups.overlap_report(records, ["site", "home"]).document()
    assert enforced["verdict"] == "refused"
    assert [item["namespace"] for item in enforced["unenforced_namespaces"]] == ["robot"]
    changed = [*records[:2], rec("c", "sealed", site="s3", home="h3")]
    digests = {
        groups.overlap_report(r, ["site"]).document()["assignment_digest"]
        for r in (records, changed)
    }
    assert len(digests) == 2


def test_unenforced_counts_are_bounded(monkeypatch):
    monkeypatch.setattr(groups, "MAX_GROUP_MEMBERS", 3)
    records = [rec(str(n), "train", site="s", scan=str(n)) for n in range(4)]
    for ordered in itertools.permutations(records):
        (section,) = groups.overlap_report(ordered, ["site"]).document()["unenforced_namespaces"]
        assert section == {
            "namespace": "scan",
            "records": 4,
            "groups": None,
            "crossing_groups": None,
        }
    (section,) = groups.overlap_report(records[1:], ["site"]).document()["unenforced_namespaces"]
    assert (section["groups"], section["crossing_groups"]) == (3, 0)

    limit = groups.MAX_UNENFORCED_NAMESPACES
    wide = [rec(str(n), "train", site="s", **{f"n{n}": "x"}) for n in range(limit + 1)]
    listed = groups.overlap_report(wide[:-1], ["site"]).document()["unenforced_namespaces"]
    assert len(listed) == limit == 32
    refused("group_limit_exceeded", groups.overlap_report, wide, ["site"])


def test_listed_crossings_are_capped_with_full_counts():
    limit = groups.MAX_LISTED_CROSSINGS
    records = [
        rec(f"{split}-{n}", split, site=f"g{n:04}")
        for n in range(limit + 5)
        for split in ("train", "test")
    ]
    report = groups.overlap_report(records, ["site"])
    (section,) = report.document()["namespaces"]
    assert [item["group"] for item in section["crossings"]] == [f"g{n:04}" for n in range(limit)]
    assert section["crossings_not_listed"] == 5
    assert section["crossing_groups"] == limit + 5
    assert section["records_in_crossing_groups"] == 2 * (limit + 5)
    assert groups.overlap_report(records[::-1], ["site"]) == report


def test_the_largest_report_fits_its_byte_limit(monkeypatch):
    names = [f"{n:02}".join(("n", "x" * 61)) for n in range(groups.MAX_NAMESPACES)]
    # An astral character is 12 bytes of ASCII JSON, the most a key character can take.
    records = [
        rec(f"{split}-{n}", split, **dict.fromkeys(names, "\U0001f916" * 197 + f"{n:03}"))
        for n in range(groups.MAX_LISTED_CROSSINGS)
        for split in SPLIT_LABELS
    ]
    report = groups.overlap_report(records, names)
    assert 3_000_000 < len(report.content) < groups.MAX_OVERLAP_REPORT_BYTES * 3 // 4
    monkeypatch.setattr(groups, "MAX_OVERLAP_REPORT_BYTES", len(report.content) - 1)
    refused("group_report_too_large", groups.overlap_report, records, names)


def test_empty_and_wrongly_typed_inputs_fail_closed():
    refused("group_records_empty", groups.build_group_split_lock, [], ["site"])
    for bad in (None, 3, "text", {"record_id": "x"}):
        refused("group_record_malformed", groups.build_group_split_lock, bad, ["site"])
    for names in (
        None,
        [],
        "site",
        ["site", "site"],
        ["Bad Name"],
        [1],
        [f"n{i}" for i in range(17)],
    ):
        refused("group_namespaces_invalid", groups.build_group_split_lock, DISJOINT, names)


def test_bundle_index_entries_are_accepted_and_index_refusals_fail_the_check():
    entries = [
        BundleIndexEntry.model_validate({**r, "members": [{"path": "a.h5"}]}) for r in DISJOINT
    ]
    assert groups.check_group_disjoint_split(entries, NAMES).passed

    def broken():
        yield entries[0]
        raise BundleRefused("index_malformed", "line 2")

    check = groups.check_group_disjoint_split(broken(), NAMES)
    assert (check.passed, check.code) == (False, "index_malformed")


def test_group_bound_is_on_groups_not_records():
    records = [rec(str(n), "train", site=str(n)) for n in range(groups.MAX_GROUP_MEMBERS)]
    lock, _ = groups.build_group_split_lock(records, ["site"])
    assert groups.MAX_GROUP_MEMBERS == 200_000 == len(lock.partitions[0].groups)
    shared = [*records, rec("shared", "train", site="0")]
    assert groups.verify_group_split_lock(model_bytes(lock), shared).verdict == "disjoint"
    over = [*records, rec("over", "test", site="over")]
    refused("group_limit_exceeded", groups.build_group_split_lock, over, ["site"])


def test_record_bound(monkeypatch):
    monkeypatch.setattr(groups, "MAX_INDEX_RECORDS", 5)
    refused("group_records_too_many", groups.build_group_split_lock, DISJOINT, NAMES)


def test_verify_detects_changed_records():
    lock, _ = groups.build_group_split_lock(DISJOINT, NAMES)
    verify = groups.verify_group_split_lock
    moved = [{**DISJOINT[-1], "split": "train"}, *DISJOINT[:-1]]
    refused("group_lock_mismatch", verify, lock, moved)
    refused("group_lock_mismatch", verify, lock, DISJOINT[:-1])
    refused("group_overlap", verify, lock, CROSSING)
    refused("group_lock_digest_mismatch", verify, lock, DISJOINT, expected_lock_digest="0" * 64)


SITES = [
    rec("a", "train", site="s1", home="h1"),
    rec("b", "train", site="s1", home="h2"),
    rec("c", "test", site="s2", home="h3"),
]


def test_a_weakened_lock_needs_the_digest_or_the_required_namespaces():
    lock, _ = groups.build_group_split_lock(SITES, ["site", "home"])
    recorded = groups.group_split_lock_digest(lock)
    weakened = json.loads(model_bytes(lock))
    weakened["namespaces"] = ["site"]
    weakened["partitions"] = [p for p in weakened["partitions"] if p["namespace"] == "site"]
    moved = [*SITES, rec("d", "test", site="s2", home="h1")]
    verify = groups.verify_group_split_lock
    refused("group_overlap", verify, lock, moved)
    # The documented limit: on its own, the lock decides which namespaces are enforced.
    assert verify(weakened, moved).verdict == "disjoint"
    refused("group_lock_digest_mismatch", verify, weakened, moved, expected_lock_digest=recorded)
    error = refused(
        "group_lock_namespace_missing",
        verify,
        weakened,
        moved,
        required_namespaces=["site", "home"],
    )
    assert "home" in error.detail and "site" not in error.detail


def test_required_namespaces_are_a_minimum_and_are_checked():
    lock, report = groups.build_group_split_lock(SITES, ["site", "home"])
    digest = groups.group_split_lock_digest(lock)
    verify = groups.verify_group_split_lock
    for names in (["site"], ["site", "home"], {"home"}):
        assert verify(lock, SITES, required_namespaces=names) == report
        assert verify(lock, SITES, expected_lock_digest=digest, required_namespaces=names) == report
    for names in ([], "site", ["site", "site"], ["Bad Name"], [1], 3):
        refused("group_namespaces_invalid", verify, lock, SITES, required_namespaces=names)
    # The digest is still needed: a lock rebuilt over moved records enforces every namespace.
    moved = [*SITES[:2], rec("c", "holdout", site="s2", home="h3")]
    rebuilt, _ = groups.build_group_split_lock(moved, ["site", "home"])
    names = ["site", "home"]
    assert verify(rebuilt, moved, required_namespaces=names).verdict == "disjoint"
    refused(
        "group_lock_digest_mismatch",
        verify,
        rebuilt,
        moved,
        expected_lock_digest=digest,
        required_namespaces=names,
    )


def test_nested_instances_that_skipped_validation_are_refused():
    lock, _ = groups.build_group_split_lock(DISJOINT, NAMES, similarity=CLAIM)
    good = json.loads(model_bytes(lock))
    first, *rest = lock.partitions
    for change in (
        {"partitions": [groups.LockedGroups.model_construct(), *rest]},
        {"partitions": [first.model_copy(update={"groups": ("home\ufe0f",)}), *rest]},
        {"partitions": [first.model_copy(update={"split": "dev"}), *rest]},
        {"similarity": groups.SimilarityClaim.model_construct()},
        {"similarity": lock.similarity.model_copy(update={"threshold": float("nan")})},
    ):
        for bad in ({**good, **change}, lock.model_copy(update=change)):
            refused("group_lock_malformed", groups.verify_group_split_lock, bad, DISJOINT)
            refused("group_lock_malformed", groups.group_split_lock_digest, bad)
        with pytest.raises(ValidationError):
            groups.GroupSplitLock.model_validate({**good, **change})
    # Valid nested instances are still accepted.
    nested = {**good, "partitions": list(lock.partitions), "similarity": lock.similarity}
    assert groups.group_split_lock_digest(nested) == groups.group_split_lock_digest(lock)


def test_every_refusal_code_is_documented_and_exists():
    path = Path(__file__).parents[1] / "docs" / "scientific-dataset-bundles.md"
    table = path.read_text(encoding="utf-8").split("## Refusal codes", 1)[1]
    rows = [line.split("|")[1] for line in table.splitlines() if line.startswith("| `")]
    documented = re.findall(r"`([a-z_]+)`", "".join(rows))
    assert len(documented) == len(set(documented))
    assert set(documented) == BUNDLE_REFUSAL_CODES | GROUP_REFUSAL_CODES


def test_malformed_locks_are_refused():
    lock, _ = groups.build_group_split_lock(DISJOINT, NAMES, similarity=CLAIM)
    good = json.loads(model_bytes(lock))
    parts = good["partitions"]
    overlapping = [*parts[:-1], {**parts[-1], "groups": parts[-2]["groups"]}]
    unsorted = [{**parts[0], "groups": ["b", "a"]}, *parts[1:]]
    for bad in (
        None,
        [],
        b"nope",
        b"[" * 100_000,
        {},
        {**good, "extra": 1},
        {**good, "partitions": parts[::-1]},
        {**good, "partitions": overlapping},
        {**good, "partitions": unsorted},
        {**good, "namespaces": ["polymorph_group"]},
        {**good, "namespaces": good["namespaces"][::-1]},
        lock.model_copy(update={"partitions": ()}),
        groups.GroupSplitLock.model_construct(),
        groups.GroupSplitLock.model_construct(namespaces=SELF_REFERENCE),
        {**good, "partitions": [{**parts[0], "groups": ["home\ufe0f"]}, *parts[1:]]},
    ):
        refused("group_lock_malformed", groups.verify_group_split_lock, bad, DISJOINT)


def test_lock_byte_bound(monkeypatch):
    lock, _ = groups.build_group_split_lock(DISJOINT, NAMES)
    monkeypatch.setattr(groups, "MAX_LOCK_BYTES", 100)
    refused("group_lock_too_large", groups.build_group_split_lock, DISJOINT, NAMES)
    refused("group_lock_too_large", groups.verify_group_split_lock, model_bytes(lock), DISJOINT)
