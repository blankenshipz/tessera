"""Dataset bundle manifests, member verification and validator binding (synthetic bytes only)."""

import hashlib
import json
import os

import pytest

from tessera_control import dataset_bundle_models as models
from tessera_control import dataset_bundles as bundles
from tessera_control.dataset_bundle_models import (
    BUNDLE_REFUSAL_CODES,
    NDJSON_MEDIA_TYPE,
    ZARR_SHARD_MEDIA_TYPE,
    BundleRefused,
    DatasetBundleManifest,
    ValidatorPin,
)
from tessera_control.group_splits import check_group_disjoint_split

HDF5 = b"\x89HDF\r\n\x1a\n"
PIN = ValidatorPin(kind="image", digest="a" * 64)
OTHER_PIN = ValidatorPin(kind="image", digest="b" * 64)
INDEX = "index/records.ndjson"


def sha(content):
    return hashlib.sha256(content).hexdigest()


def ndjson(records):
    return b"".join(json.dumps(r).encode() + b"\n" for r in records)


def record(number, path, split, **extra):
    return {"record_id": f"r{number}", "members": [{"path": path}], "split": split, **extra}


def declare(files, *, media=None, splits=None, schema_id="materials.structures", **changes):
    """A manifest declaration that truthfully describes ``files``."""
    if splits is None:
        splits = {}
        for line in files[INDEX].splitlines():
            label = json.loads(line)["split"]
            splits[label] = splits.get(label, 0) + 1
    media = media or {}
    return {
        "version": "tessera-dataset-bundle-v1",
        "schema_id": schema_id,
        "schema_version": 1,
        "members": [
            {
                "path": path,
                "sha256": sha(content),
                "size": len(content),
                "media_type": NDJSON_MEDIA_TYPE
                if path == INDEX
                else media.get(path, "application/x-hdf5"),
                "role": "index" if path == INDEX else "data",
            }
            for path, content in files.items()
        ],
        "record_index": {"path": INDEX, "format": "ndjson"},
        "units": [{"quantity": "energy", "unit": "eV"}, {"quantity": "cell", "unit": "angstrom"}],
        "frames": [{"name": "world"}, {"name": "gripper", "parent": "world"}],
        "provenance": {
            "kind": "synthetic",
            "reference": "synthetic-fixture",
            "licence_labels": ["public-domain"],
            "data_class": "private_derived",
        },
        "counts": {
            "records": sum(splits.values()),
            "total_bytes": sum(map(len, files.values())),
            "splits": splits,
        },
        **changes,
    }


@pytest.fixture
def hdf5():
    files = {
        "data/a.h5": HDF5 + os.urandom(3000),
        "data/b.h5": HDF5 + b"\x00\xff not really hdf5",
    }
    files[INDEX] = ndjson(
        [
            record(1, "data/a.h5", "train", group_keys={"polymorph_group": "TiO2"}),
            record(2, "data/a.h5", "validation", group_keys={"polymorph_group": "SiO2"}),
            record(3, "data/b.h5", "test", group_keys={"polymorph_group": "Al2O3"}),
        ]
    )
    return files


def refused(code, call, *args, **kwargs):
    assert code in BUNDLE_REFUSAL_CODES
    with pytest.raises(BundleRefused) as caught:
        call(*args, **kwargs)
    assert caught.value.code == code, caught.value
    assert len(str(caught.value)) < 700
    return caught.value


def write(root, files):
    for path, content in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    return bundles.directory_reader(root)


def report_for(manifest, *, pin=PIN, status="ok", **changes):
    checked = bundles.build_manifest(manifest)
    values = {
        "bundle_digest": bundles.bundle_digest(checked),
        "validator": pin,
        "status": status,
        "members": len(checked.members),
        "records": checked.counts.records,
        **changes,
    }
    return bundles.build_validation_report(**values)


# --- Step 1: member bytes ---


def test_hdf5_bundle_verifies_from_directory_and_mapping(tmp_path, hdf5):
    manifest = bundles.build_manifest(declare(hdf5))
    result = bundles.verify_bundle_members(manifest, write(tmp_path, hdf5))
    assert result == bundles.verify_bundle_members(manifest, hdf5)
    assert result.status == "unvalidated"
    assert (result.members_verified, result.records) == (3, 3)
    assert result.splits.model_dump() == {
        "train": 1,
        "validation": 1,
        "test": 1,
        "holdout": 0,
        "sealed": 0,
    }
    assert result.unreferenced_data_members == 0
    assert result.bundle_digest == bundles.bundle_digest(manifest)


def test_trajectory_shards_verify_and_feed_the_group_check(tmp_path):
    files = {f"shards/episode-{n:03}.mp4": bytes([n]) * (1000 + n) for n in range(6)}
    paths = list(files)
    files["shards/state.parquet"] = b"PAR1opaque"
    files[INDEX] = ndjson(
        {
            "record_id": f"episode-{n}",
            "members": [
                {"path": path},
                {"path": "shards/state.parquet", "selector": f"row_group={n}"},
            ],
            "split": "train" if n < 4 else "sealed",
            "group_keys": {"site": f"site-{n // 2}"},
            "quality": "good",
            "outcome": "success",
            "available_at": "2026-01-02T03:04:05Z",
        }
        for n, path in enumerate(paths)
    )
    media = dict.fromkeys(paths, "video/mp4") | {"shards/state.parquet": "application/x-parquet"}
    manifest = declare(files, media=media, schema_id="robotics.trajectories")
    reader = write(tmp_path, files)
    assert bundles.verify_bundle_members(manifest, reader).records == 6
    entries = bundles.read_index_entries(manifest, reader)
    assert check_group_disjoint_split(entries, ["site"]).passed

    video = tmp_path / paths[2]
    video.write_bytes(video.read_bytes()[:-1])
    error = refused("member_size_mismatch", bundles.verify_bundle_members, manifest, reader)
    assert "shorter" in error.detail


def test_changed_longer_and_missing_members_are_refused(hdf5):
    manifest = declare(hdf5)
    path = "data/a.h5"
    verify = bundles.verify_bundle_members
    flipped = hdf5[path][:-1] + bytes([hdf5[path][-1] ^ 1])
    refused("member_digest_mismatch", verify, manifest, {**hdf5, path: flipped})
    refused("member_size_mismatch", verify, manifest, {**hdf5, path: hdf5[path] + b"x"})
    refused("member_missing", verify, manifest, {INDEX: hdf5[INDEX]})
    changed_index = hdf5[INDEX].replace(b"train", b"tests")
    refused("member_digest_mismatch", verify, manifest, {**hdf5, INDEX: changed_index})


def test_reader_is_stopped_soon_after_the_declared_size(hdf5):
    manifest = declare(hdf5)
    pulled = 0

    def endless(path):
        nonlocal pulled
        while True:
            pulled += 1
            yield b"x" * 1024

    refused("member_size_mismatch", bundles.verify_bundle_members, manifest, endless)
    assert pulled < 10


@pytest.mark.parametrize("bad", [None, 7, "text", [b"ok", "text"], [1, 2]])
def test_reader_of_the_wrong_type_is_refused(hdf5, bad):
    refused("member_unreadable", bundles.verify_bundle_members, declare(hdf5), lambda _: bad)


def test_directory_reader_refuses_links_and_special_files(tmp_path, hdf5):
    manifest = declare(hdf5)
    root = tmp_path / "bundle"
    reader = write(root, hdf5)
    target = root / "data/a.h5"

    target.rename(tmp_path / "outside.h5")
    refused("member_missing", bundles.verify_bundle_members, manifest, reader)
    target.symlink_to(tmp_path / "outside.h5")
    refused("member_unreadable", bundles.verify_bundle_members, manifest, reader)
    target.unlink()
    os.mkfifo(target)
    refused("member_unreadable", bundles.verify_bundle_members, manifest, reader)
    target.unlink()
    (tmp_path / "outside.h5").rename(target)
    (root / "data").rename(tmp_path / "moved")
    (root / "data").symlink_to(tmp_path / "moved")
    refused("member_unreadable", bundles.verify_bundle_members, manifest, reader)

    refused("member_path_unsafe", lambda: list(reader("../outside.h5")))
    refused("member_unreadable", bundles.directory_reader, "relative")


def test_directory_reader_leaks_no_descriptors(tmp_path, hdf5):
    reader = write(tmp_path, hdf5)
    before = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else 0
    (tmp_path / "data/b.h5").write_bytes(b"x" * 9000)
    for _ in range(20):
        refused("member_size_mismatch", bundles.verify_bundle_members, declare(hdf5), reader)
        refused("member_missing", _missing, reader)
    if before:
        assert len(os.listdir("/proc/self/fd")) == before


def _missing(reader):
    files = {"gone.h5": b"x", INDEX: ndjson([record(1, "gone.h5", "train")])}
    bundles.verify_bundle_members(declare(files), reader)


# --- Manifest identity and shape ---


def test_digest_is_canonical_and_independent_of_declaration_order(hdf5):
    value = declare(hdf5)
    shuffled = {key: value[key] for key in reversed(value)}
    for name in ("members", "units", "frames"):
        shuffled[name] = list(reversed(value[name]))
    raw = bundles.bundle_manifest_bytes(value)
    assert raw == bundles.bundle_manifest_bytes(shuffled)
    assert bundles.bundle_digest(value) == sha(raw)
    assert bundles.parse_manifest(raw) == bundles.build_manifest(value)
    refused("manifest_not_canonical", bundles.parse_manifest, raw + b"\n")


def test_any_manifest_change_is_detected(hdf5):
    value = declare(hdf5)
    digest = bundles.bundle_digest(value)
    changed = {**value, "schema_version": 2}
    refused(
        "bundle_digest_mismatch",
        bundles.verify_bundle_members,
        changed,
        hdf5,
        expected_bundle_digest=digest,
    )
    raw = bundles.bundle_manifest_bytes(changed)
    refused("bundle_digest_mismatch", bundles.parse_manifest, raw, expected_bundle_digest=digest)
    assert bundles.verify_bundle_members(value, hdf5, expected_bundle_digest=digest)


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "../x",
        "a/../b",
        "a/./b",
        "a//b",
        "a/",
        "",
        "a\\b",
        "a\0b",
        "a\nb",
        "C:/x",
        "a/ b",
        "a.",
        "é",
        "x" * 256,
        "a/" * 300 + "a",
    ],
)
def test_unsafe_paths_are_refused(hdf5, path):
    value = declare(hdf5)
    value["members"][0]["path"] = path
    refused("member_path_unsafe", bundles.build_manifest, value)


@pytest.mark.parametrize("path", ["data/b.h5", "DATA/B.h5", "data/b.h5/inner"])
def test_duplicate_aliased_and_nested_paths_are_refused(hdf5, path):
    value = declare(hdf5)
    value["members"][0]["path"] = path
    refused("member_path_duplicate", bundles.build_manifest, value)


@pytest.mark.parametrize(
    ("path", "media_type"),
    [
        ("field.zarr/0/0.0", "application/octet-stream"),
        ("field.ZARR/c/0/0", "application/octet-stream"),
        ("nested/field.zarr/.zarray", "application/json"),
        ("plain/.zgroup", "application/json"),
        ("plain/zarr.json", "application/json"),
        ("field.zarr", "application/octet-stream"),
        ("field.bin", "application/vnd.zarr"),
        ("field.zarr/c/0", ZARR_SHARD_MEDIA_TYPE),  # shards without zarr.json
        ("field.zarr/zarr.json", "application/json"),  # metadata without shards
        ("field.zarr.zip", "application/octet-stream"),
    ],
)
def test_unpacked_zarr_is_refused(path, media_type):
    files = {path: b"chunk", INDEX: ndjson([record(1, path, "train")])}
    refused("zarr_unpacked", bundles.build_manifest, declare(files, media={path: media_type}))


def test_zipped_and_sharded_zarr_are_accepted(monkeypatch):
    index = ndjson([record(1, "a.zarr.zip", "train")])
    files = {"a.zarr.zip": b"PK", INDEX: index}
    assert bundles.build_manifest(declare(files, media={"a.zarr.zip": "application/zip"}))
    sharded = {
        "a.zarr/zarr.json": b"{}",
        "a.zarr/c/0": b"0",
        "a.zarr/c/1": b"1",
        INDEX: ndjson([record(1, "a.zarr/c/0", "train")]),
    }
    media = {
        "a.zarr/zarr.json": "application/json",
        "a.zarr/c/0": ZARR_SHARD_MEDIA_TYPE,
        "a.zarr/c/1": ZARR_SHARD_MEDIA_TYPE,
    }
    value = declare(sharded, media=media)
    assert bundles.verify_bundle_members(value, sharded).unreferenced_data_members == 2
    monkeypatch.setattr(models, "MAX_ZARR_SHARDS", 1)
    refused("zarr_unpacked", bundles.build_manifest, value)


JSON_TYPE = "application/json"


@pytest.mark.parametrize(
    "members",
    [
        {"a.zarr/x/zarr.json": JSON_TYPE},  # metadata below the root only
        {"a.zarr/x/zarr.json": JSON_TYPE, "b.zarr/zarr.json": JSON_TYPE},
        {"a.zarr/zarr.json": "application/octet-stream"},
        {"a.zarr/zarr.json": ZARR_SHARD_MEDIA_TYPE},
        {"a.zarr/ZARR.json": JSON_TYPE},
        {"A.zarr/zarr.json": JSON_TYPE},  # another directory on a case-sensitive file system
        {"a.zarr/zarr.json": JSON_TYPE, "a.zarr/x/zarr.json": "text/plain"},
        {"a.zarr/zarr.json": JSON_TYPE, "a.zarr/x/.zarray": ZARR_SHARD_MEDIA_TYPE},
    ],
)
def test_sharded_zarr_needs_json_metadata_at_its_root(members):
    media = {"a.zarr/x/c/0": ZARR_SHARD_MEDIA_TYPE, **members}
    files = dict.fromkeys(media, b"{}") | {INDEX: ndjson([record(1, "a.zarr/x/c/0", "train")])}
    refused("zarr_unpacked", bundles.build_manifest, declare(files, media=media))


@pytest.mark.parametrize("json_type", [JSON_TYPE, "application/vnd.zarr+json"])
def test_sharded_zarr_may_hold_nested_nodes(json_type):
    media = {
        "d/a.zarr/zarr.json": json_type,
        "d/a.zarr/x/zarr.json": json_type,
        "d/a.zarr/x/c/0": ZARR_SHARD_MEDIA_TYPE,
    }
    files = dict.fromkeys(media, b"{}") | {INDEX: ndjson([record(1, "d/a.zarr/x/c/0", "train")])}
    assert bundles.build_manifest(declare(files, media=media))


def test_zero_byte_members_are_refused(hdf5):
    refused("manifest_malformed", bundles.build_manifest, declare({**hdf5, "data/empty.h5": b""}))


def test_index_reference_must_name_the_one_ndjson_member(hdf5):
    value = declare(hdf5)
    missing = {**value, "record_index": {"path": "none.ndjson", "format": "ndjson"}}
    refused("index_member_missing", bundles.build_manifest, missing)
    data = {**value, "record_index": {"path": "data/a.h5", "format": "ndjson"}}
    refused("index_member_invalid", bundles.build_manifest, data)
    value["members"][0]["role"] = "index"
    refused("index_member_invalid", bundles.build_manifest, value)


def test_declared_counts_must_agree(hdf5):
    value = declare(hdf5)
    for change in ({"records": 4}, {"total_bytes": 1}, {"splits": {"train": 1}}):
        counts = {**value["counts"], **change}
        refused("count_mismatch", bundles.build_manifest, {**value, "counts": counts})


@pytest.mark.parametrize(
    "change",
    [
        {"extra": 1},
        {"version": "tessera-dataset-bundle-v2"},
        {"schema_id": "structures"},
        {"schema_id": "materials.structures\n"},
        {"schema_id": "a." * 100_000 + "a"},
        {"schema_version": True},
        {"schema_version": "1"},
        {"schema_version": float("nan")},
        {"members": {}},
        {"members": [None, 3]},
        {"members": []},
        {"counts": None},
        {"units": [{"quantity": "energy", "unit": "eV"}] * 2},
        {"units": [{"quantity": "energy", "unit": "e\u200bV"}]},
        {"units": [{"quantity": "energy", "unit": "eV\ufe0f"}]},
        {"clock_source": "\u2800"},
        {"frames": [{"name": "a", "parent": "missing"}]},
        {"frames": [{"name": "a", "parent": "b"}, {"name": "b", "parent": "a"}]},
        {"k" * 100_000: 1},
    ],
)
def test_malformed_manifests_are_refused(hdf5, change):
    refused("manifest_malformed", bundles.build_manifest, {**declare(hdf5), **change})


@pytest.mark.parametrize("value", [None, 3, "x", [], b"{}"])
def test_manifest_of_the_wrong_type_is_refused(value):
    refused("manifest_malformed", bundles.build_manifest, value)


@pytest.mark.parametrize(
    "raw",
    [b"", b"\xff", b"[]", b"[" * 100_000, b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":1e999}', "{}"],
)
def test_manifest_bytes_must_be_strict_json(raw):
    refused("manifest_malformed", bundles.parse_manifest, raw)


def test_manifest_and_member_bounds(hdf5, monkeypatch):
    refused("manifest_too_large", bundles.parse_manifest, b" " * (2 * 1024 * 1024 + 1))
    value = declare(hdf5)
    many = {**value, "members": value["members"] * 2000}
    refused("manifest_malformed", bundles.build_manifest, many)
    monkeypatch.setattr(bundles, "MAX_BUNDLE_MANIFEST_BYTES", 100)
    refused("manifest_too_large", bundles.build_manifest, value)
    monkeypatch.setattr(models, "MAX_INDEX_BYTES", 10)
    refused("index_too_large", bundles.build_manifest, value)


def test_an_attempts_output_is_never_declared_public(hdf5):
    value = declare(hdf5)
    value["provenance"].update(data_class="public", producing_attempt="attempt-1")
    refused("manifest_malformed", bundles.build_manifest, value)


def test_instances_that_skipped_validation_are_checked_again(hdf5):
    manifest = bundles.build_manifest(declare(hdf5))
    forged = manifest.model_copy(update={"schema_id": "no namespace"})
    refused("manifest_malformed", bundles.verify_bundle_members, forged, hdf5)
    empty = DatasetBundleManifest.model_construct()
    refused("manifest_malformed", bundles.bundle_digest, empty)


def test_nested_instances_that_skipped_validation_are_refused(hdf5):
    good = declare(hdf5)
    manifest = bundles.build_manifest(good)
    first, *rest = manifest.members
    unsafe = first.model_copy(update={"path": "../../etc/x"})
    unset = models.BundleMember.model_construct(path="data/a.h5")
    splits = models.SplitCounts.model_construct(train=-1)
    for code, change in (
        ("member_path_unsafe", {"members": [unsafe, *rest]}),
        ("manifest_malformed", {"members": [first.model_copy(update={"sha256": "zz"}), *rest]}),
        ("manifest_malformed", {"members": [unset, *rest]}),
        ("manifest_malformed", {"members": [models.BundleMember.__new__(models.BundleMember)]}),
        ("manifest_malformed", {"provenance": models.BundleProvenance.model_construct()}),
        ("manifest_malformed", {"record_index": models.RecordIndexRef.model_construct()}),
        ("manifest_malformed", {"units": [models.UnitDeclaration.model_construct(unit=" ")]}),
        ("manifest_malformed", {"frames": [models.FrameDeclaration.model_construct()]}),
        ("manifest_malformed", {"counts": models.DeclaredCounts.model_construct()}),
        ("manifest_malformed", {"counts": {**good["counts"], "splits": splits}}),
    ):
        for call in (bundles.build_manifest, bundles.bundle_digest):
            refused(code, call, {**good, **change})
            refused(code, call, manifest.model_copy(update=change))
    # Valid nested instances are still accepted, with the same digest.
    nested = {name: getattr(manifest, name) for name in DatasetBundleManifest.model_fields}
    assert bundles.bundle_digest(nested) == bundles.bundle_digest(manifest)


def test_nested_instances_in_evidence_are_refused(hdf5):
    manifest = bundles.build_manifest(declare(hdf5))
    report = bundles.build_validation_report(
        bundle_digest=bundles.bundle_digest(manifest),
        validator=PIN,
        status="ok",
        members=len(manifest.members),
        records=manifest.counts.records,
    )
    binding = bundles.bind_validation(manifest, report, pinned_validator=PIN)
    no_pin = ValidatorPin.model_construct()
    no_counts = models.ValidationCounts.model_construct()
    for change in ({"validator": no_pin}, {"counts": no_counts}):
        bad = {**report.model_dump(), **change}
        refused("report_malformed", bundles.parse_validation_report, bad)
        refused("report_malformed", bundles.validation_report_digest, bad)
    refused(
        "report_malformed",
        bundles.build_validation_report,
        bundle_digest="a" * 64,
        validator=no_pin,
        status="ok",
        members=2,
        records=1,
    )
    bad = {**binding.model_dump(), "validator": no_pin}
    refused(
        "binding_malformed",
        bundles.require_validated_bundle,
        manifest,
        bad,
        report,
        hdf5,
        pinned_validator=PIN,
    )


# --- Record index ---


def index_refusal(code, raw, *, splits=None, files=None):
    """Declare ``raw`` truthfully as bytes, so only its contents can be refused."""
    files = {**(files or {"data/a.h5": HDF5}), INDEX: raw}
    value = declare(files, splits=splits or {"train": 1})
    return refused(code, bundles.verify_bundle_members, value, files)


GOOD = record(1, "data/a.h5", "train")


@pytest.mark.parametrize(
    "raw",
    [
        b"\n",
        b"not json\n",
        b"[]\n",
        b"3\n",
        b"\xff\xfe\n",
        b"\xef\xbb\xbf" + ndjson([GOOD]),
        ndjson([GOOD]) + b"\n",
        b'{"record_id":"a","record_id":"b"}\n',
        b"[" * 60_000 + b"\n",
        b" " * 70_000 + ndjson([GOOD]),
        ndjson([{**GOOD, "record_id": 1}]),
        ndjson([{**GOOD, "record_id": "has space"}]),
        ndjson([{**GOOD, "record_id": "x" * 201}]),
        ndjson([{**GOOD, "extra": 1}]),
        ndjson([{**GOOD, "members": []}]),
        ndjson([{**GOOD, "members": "data/a.h5"}]),
        ndjson([{**GOOD, "group_keys": {"Bad Name": "x"}}]),
        ndjson([{**GOOD, "group_keys": {"site": ""}}]),
        ndjson([{**GOOD, "group_keys": {"site": "\ud800"}}]),
        ndjson([{**GOOD, "group_keys": {"site": None}}]),
        ndjson([{**GOOD, "group_keys": {"site": "home\ufe0f"}}]),
        ndjson([{**GOOD, "group_keys": {"site": "a  b"}}]),
        ndjson([{**GOOD, "group_keys": {"site": "TiO\u2082"}}]),
        ndjson([{**GOOD, "group_keys": {f"k{n}": "x" for n in range(33)}}]),
        ndjson([{**GOOD, "available_at": "2026-02-30T00:00:00Z"}]),
        ndjson([{k: v for k, v in GOOD.items() if k != "split"}]),
    ],
)
def test_malformed_index_is_refused(raw):
    index_refusal("index_malformed", raw)


@pytest.mark.parametrize("split", ["Train", "dev", "", None, 1, ["train"], {}])
def test_unknown_split_labels_are_refused(split):
    index_refusal("index_split_unknown", ndjson([{**GOOD, "split": split}]))


def test_duplicate_records_and_unknown_locators_are_refused():
    index_refusal("index_record_duplicate", ndjson([GOOD, GOOD]), splits={"train": 2})
    index_refusal("index_member_unknown", ndjson([record(1, "data/none.h5", "train")]))
    index_refusal("index_member_unknown", ndjson([record(1, INDEX, "train")]))
    index_refusal("member_path_unsafe", ndjson([record(1, "../a.h5", "train")]))


def test_index_counts_must_match_the_declared_counts():
    index_refusal("count_mismatch", ndjson([GOOD]), splits={"train": 2})
    index_refusal("count_mismatch", ndjson([GOOD]), splits={"test": 1})


def test_index_record_bound(monkeypatch):
    monkeypatch.setattr(bundles, "MAX_INDEX_RECORDS", 1)
    raw = ndjson([GOOD, record(2, "data/a.h5", "train")])
    index_refusal("index_too_large", raw, splits={"train": 2})


# --- Step 2: validator binding ---


def gate(manifest, binding, report, reader, pin=PIN, **expected):
    return bundles.require_validated_bundle(
        manifest, binding, report, reader, pinned_validator=pin, **expected
    )


def status(manifest, binding, report, pin=PIN, **expected):
    return bundles.bundle_status(manifest, binding, report, pinned_validator=pin, **expected)


def test_bound_bundle_is_admitted(hdf5):
    manifest = bundles.build_manifest(declare(hdf5))
    report = report_for(manifest, warnings=["one structure has partial occupancy"])
    binding = bundles.bind_validation(manifest, report, pinned_validator=PIN)
    assert binding.report_digest == report.report_digest
    assert status(manifest, binding, report) == "validated"
    raw = models.model_bytes(report)
    assert gate(manifest, binding, raw, hdf5).records == 3
    # The records survive a round trip through JSON.
    stored = json.loads(models.model_bytes(binding))
    assert gate(manifest, stored, json.loads(raw), hdf5).records == 3


def test_unvalidated_bundle_is_refused(hdf5):
    manifest = declare(hdf5)
    report = report_for(manifest)
    binding = bundles.bind_validation(manifest, report, pinned_validator=PIN)
    refused("bundle_unvalidated", gate, manifest, None, None, hdf5)
    refused("bundle_unvalidated", gate, manifest, binding, None, hdf5)
    refused("bundle_unvalidated", gate, manifest, None, report, hdf5)
    refused("binding_malformed", gate, manifest, {"status": "validated"}, report, hdf5)


def test_report_for_another_bundle_is_refused(hdf5):
    manifest = declare(hdf5)
    other = {**manifest, "schema_version": 2}
    report, other_report = report_for(manifest), report_for(other)
    bind = bundles.bind_validation
    refused("report_bundle_mismatch", bind, manifest, other_report, pinned_validator=PIN)
    binding = bind(manifest, report, pinned_validator=PIN)
    refused("report_bundle_mismatch", gate, manifest, binding, other_report, hdf5)
    refused("binding_bundle_mismatch", gate, other, binding, report, hdf5)
    assert status(other, binding, report) == "unvalidated"


def test_report_from_another_validator_is_refused(hdf5):
    manifest = declare(hdf5)
    bind = bundles.bind_validation
    report = report_for(manifest)
    script = ValidatorPin(kind="script", digest=PIN.digest)
    for pin in (OTHER_PIN, script, None, {"kind": "image"}):
        refused("validator_digest_mismatch", bind, manifest, report, pinned_validator=pin)
    binding = bind(manifest, report, pinned_validator=PIN)
    refused("validator_digest_mismatch", gate, manifest, binding, report, hdf5, OTHER_PIN)


def test_failed_or_miscounted_reports_are_refused(hdf5):
    manifest = declare(hdf5)
    bind = bundles.bind_validation
    failed = report_for(manifest, status="failed")
    refused("validation_failed", bind, manifest, failed, pinned_validator=PIN)
    for change in ({"records": 2}, {"members": 1}):
        report = report_for(manifest, **change)
        refused("report_count_mismatch", bind, manifest, report, pinned_validator=PIN)


def test_forged_binding_over_a_failed_report_is_refused(hdf5):
    manifest = declare(hdf5)
    good = bundles.bind_validation(manifest, report_for(manifest), pinned_validator=PIN)
    failed = report_for(manifest, status="failed")
    forged = good.model_copy(update={"report_digest": failed.report_digest})
    refused("validation_failed", gate, manifest, forged, failed, hdf5)


def test_edited_or_swapped_report_is_refused(hdf5):
    manifest = declare(hdf5)
    bind = bundles.bind_validation
    failed = json.loads(models.model_bytes(report_for(manifest, status="failed")))
    edited = {**failed, "status": "ok"}
    refused("report_digest_mismatch", bind, manifest, edited, pinned_validator=PIN)

    # An editor who also recomputes the digest is caught by the pinned report digest.
    report = report_for(manifest, warnings=["suspicious"])
    resealed = report_for(manifest)
    refused(
        "report_digest_mismatch",
        bind,
        manifest,
        resealed,
        pinned_validator=PIN,
        expected_report_digest=report.report_digest,
    )
    binding = bind(manifest, report, pinned_validator=PIN)
    refused("binding_report_mismatch", gate, manifest, binding, resealed, hdf5)


def test_gate_can_pin_the_custody_report_digest(hdf5):
    manifest = declare(hdf5)
    genuine = report_for(manifest, warnings=["suspicious"])
    forged = report_for(manifest)
    binding = bundles.bind_validation(manifest, forged, pinned_validator=PIN)
    # A report and binding forged together agree; only the digest held in custody tells.
    assert gate(manifest, binding, forged, hdf5).records == 3
    custody = {"expected_report_digest": genuine.report_digest}
    refused("report_digest_mismatch", gate, manifest, binding, forged, hdf5, **custody)
    assert status(manifest, binding, forged, **custody) == "unvalidated"
    binding = bundles.bind_validation(manifest, genuine, pinned_validator=PIN)
    assert gate(manifest, binding, genuine, hdf5, **custody).records == 3
    assert status(manifest, binding, genuine, **custody) == "validated"


def test_status_does_not_believe_a_binding(hdf5):
    manifest = declare(hdf5)
    report = report_for(manifest)
    binding = bundles.bind_validation(manifest, report, pinned_validator=PIN)
    handwritten = {**json.loads(models.model_bytes(binding)), "report_digest": "0" * 64}
    failed = report_for(manifest, status="failed")
    for held, seen, pin in (
        (None, None, PIN),
        (None, report, PIN),
        (binding, None, PIN),
        (handwritten, report, PIN),
        ({"status": "validated"}, report, PIN),
        (binding, failed, PIN),
        (binding, b"nope", PIN),
        (binding, report, OTHER_PIN),
        (binding, report, None),
    ):
        assert status(manifest, held, seen, pin) == "unvalidated"


def test_member_bytes_changed_after_binding_are_refused(hdf5):
    manifest = declare(hdf5)
    report = report_for(manifest)
    binding = bundles.bind_validation(manifest, report, pinned_validator=PIN)
    changed = {**hdf5, "data/b.h5": hdf5["data/b.h5"][::-1]}
    refused("member_digest_mismatch", gate, manifest, binding, report, changed)


def test_malformed_reports_are_refused(hdf5):
    manifest = declare(hdf5)
    good = json.loads(models.model_bytes(report_for(manifest)))
    parse = bundles.parse_validation_report
    for bad in (
        None,
        3,
        b"",
        b"nope",
        b"[" * 60_000,
        {},
        {**good, "extra": 1},
        {**good, "status": "OK"},
        {**good, "warnings": ["x"] * 65},
        {**good, "warnings": ["x" * 501]},
        {**good, "warnings": ["\x1b[31mred"]},
        {**good, "counts": {"members": 3, "records": 3.0}},
        {key: value for key, value in good.items() if key != "warnings"},
    ):
        refused("report_malformed", parse, bad)
    refused("report_too_large", parse, b" " * (64 * 1024 + 1))
