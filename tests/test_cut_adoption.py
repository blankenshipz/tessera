"""Adopting segmented cuts. Manifest half: which cuts may be merged, and the merged v2 manifest.
Storage half: what one adoption writes, refuses and leaves alone. Synthetic rows only.

Most storage tests write a cut with ``write_segmented_cut`` into the cut directory of a request they
mark succeeded; the last section proposes, executes, resyncs and adopts one through the routes."""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import os
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from synthetic_module_fixture import install_synthetic
from test_chunked_snapshots import _state
from test_compose_zero_byte_files import _compose, _source
from test_execution import _worker
from test_sealed_window_by_date import lock

from tessera_control import research_cut_adoption, research_data_commands, research_modules
from tessera_control.api import create_app
from tessera_control.approval_trust import AUTOMATION_KEY, DESKTOP_OWNER_LABEL
from tessera_control.availability import snapshot_available_at
from tessera_control.connector_kit import Connector
from tessera_control.dated_rows import (
    CUT_MANIFEST,
    CUT_ROWS,
    CutSource,
    DatedRowLog,
    NewObservation,
)
from tessera_control.dated_rows_segments import (
    segment_path,
    segments_root,
    verify_segmented_cut,
    write_segmented_cut,
)
from tessera_control.license_labels import snapshot_labels
from tessera_control.licensed_inputs import (
    LicensedSnapshotRefused,
    cut_source_labels,
    require_snapshot_allowed,
    snapshot_licensed_labels,
)
from tessera_control.research_cut_adoption import (
    CutAdoptionRefused,
    MemberCut,
    adopt_cuts,
    merge_cut_manifests,
    prepare_adoption,
)
from tessera_control.research_data_api import ProposeCut
from tessera_control.research_data_commands import ResearchDataStore
from tessera_control.research_data_config import CONFIG_FILE, write_private
from tessera_control.segment_store import SegmentStore
from tessera_control.snapshot_composition import SnapshotCompositionStore
from tessera_control.snapshots import SnapshotStore
from tessera_control.store import Conflict, Forbidden, NotFound, _connect

BARS, FILINGS, MACRO = "tests.bars", "tests.filings", "tests.macro"
AS_OF = "2026-02-20T00:00:00Z"
RECORDED = "2026-03-01T00:00:00Z"
SHAPE = {
    "as_of": AS_OF,
    "mode": "vintages",
    "event_floor": "2025-12-01",
    "event_bound": "2026-01-31",
}


def _obs(source, entity, value, event, known, **more):
    return NewObservation(
        **{
            "entity": entity,
            "field": "close",
            "event_time": event if "T" in event else f"{event}T21:00:00Z",
            "known_at": f"{known}T22:00:00Z",
            "source": source,
            "payload_sha256": "a" * 64,
            "value": value,
        }
        | more
    )


ROWS = {
    BARS: (
        _obs(BARS, "a", 1, "2026-01-02", "2026-01-02"),
        _obs(BARS, "a", 2, "2026-01-02", "2026-01-05"),  # a restatement
        _obs(BARS, "b", 3, "2025-12-31", "2026-01-01"),
        _obs(BARS, "b", 4, "2026-01-05", "2026-01-06", field="volume"),
    ),
    FILINGS: (
        _obs(FILINGS, "a", 5, "2025-12-15", "2025-12-16", field="eps"),
        _obs(FILINGS, "b", 6, "2026-01-20", "2026-02-10", field="eps"),
    ),
    MACRO: (
        # The instants of the first and last filing, written differently.
        _obs(MACRO, "us", 7, "2025-12-15T21:00:00.000Z", "2025-12-16", field="cpi"),
        _obs(MACRO, "us", 8, "2026-01-20T21:00:00.000Z", "2026-01-21", field="cpi"),
    ),
}


@pytest.fixture
def store(tmp_path):
    return SegmentStore(tmp_path / "data")


@pytest.fixture
def member(tmp_path, store):
    """Executes one connector's segmented cut and returns it as an adoption's member."""
    numbers = itertools.count()

    def build(connector, request_id=None, *, rows=None, licence="synthetic", **options):
        root = tmp_path / f"member-{next(numbers)}"
        log = DatedRowLog(root / "rows.jsonl")
        log.append(ROWS[connector] if rows is None else rows, recorded_at=RECORDED)
        write_segmented_cut(
            log,
            root / "cut",
            store=store,
            sources=[CutSource(connector, licence, "source")],
            **SHAPE | options,
        )
        content = (root / "cut" / CUT_MANIFEST).read_bytes()
        return MemberCut(request_id or f"dreq_{connector}", content)

    return build


def _manifest(cut):
    return json.loads(cut.manifest_bytes)


def _encoded(manifest):
    return (json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _edited(cut, **changes):
    return MemberCut(cut.request_id, _encoded(_manifest(cut) | changes))


def _refused(code, *members):
    with pytest.raises(CutAdoptionRefused, match=f"^{code}: ") as refused:
        merge_cut_manifests(members)
    assert refused.value.code == code and isinstance(refused.value, Conflict)
    return refused.value.detail


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"mode": "latest", "fields": ["volume", "close"], "recorded_by": RECORDED},
        {"event_floor": None, "event_bound": None, "segment_max_bytes": 1},
        {"entities": ["nobody"]},
    ],
    ids=["bounded", "filtered", "many_parts", "empty"],
)
def test_manifest_of_one_member_is_that_members_bytes(member, store, options):
    one = member(BARS, "dreq_1", **options)
    merged = merge_cut_manifests([one])
    assert merged.manifest_bytes == one.manifest_bytes
    assert merged.request_ids == ("dreq_1",)
    verify_segmented_cut(merged.manifest_bytes, store)


def test_manifest_merges_connectors_and_verifies_from_the_segments(member, store):
    bars = member(BARS, "dreq_2", licence="vendor-internal", fields=["volume", "close"])
    filings, macro = member(FILINGS, "dreq_3"), member(MACRO, "dreq_1")
    parts = {
        BARS: _manifest(bars),
        FILINGS: _manifest(filings),
        MACRO: _manifest(macro),
    }
    merged = merge_cut_manifests([macro, bars, filings])
    assert merged.request_ids == ("dreq_1", "dreq_2", "dreq_3")

    months = ("2025-12", "2026-01")
    segments = [entry for part in parts.values() for entry in part["segments"]]
    assert [s["path"] for s in segments] == [segment_path(c, m, 0) for c in parts for m in months]
    assert _manifest(merged) == {
        "version": "tessera-dated-rows-v2",
        "kind": "as_of_cut",
        "recorded_by": None,
        **SHAPE,
        "partition": "event_month",
        "segment_max_bytes": 64 * 1024 * 1024,
        "row_count": 8,
        "known_through": "2026-02-10T22:00:00Z",
        "log_heads": {name: part["log_heads"][name] for name, part in parts.items()},
        "sources": [
            {"connector_id": BARS, "known_at_basis": "source", "licence_label": "vendor-internal"},
            {"connector_id": FILINGS, "known_at_basis": "source", "licence_label": "synthetic"},
            {"connector_id": MACRO, "known_at_basis": "source", "licence_label": "synthetic"},
        ],
        "fields": {BARS: ["close", "volume"], FILINGS: None, MACRO: None},
        "row_date_coverage": {
            # Equal instants: the first text read is ``first`` and the last ``last``.
            "first": "2025-12-15T21:00:00Z",
            "last": "2026-01-20T21:00:00.000Z",
            "rows": 8,
            "by_source": {
                name: part["row_date_coverage"]["by_source"][name] for name, part in parts.items()
            },
        },
        "segments": segments,
        "segments_root": segments_root(segments),
        "licence_verification": "declared-not-legally-verified",
    }
    verification = verify_segmented_cut(merged.manifest_bytes, store)
    assert verification.row_count == 8
    assert set(verification.chunk_hashes) == {entry["path"] for entry in segments}


def test_manifest_does_not_depend_on_the_members_order(member):
    members = [member(connector) for connector in ROWS]
    merged = {merge_cut_manifests(order) for order in itertools.permutations(members)}
    assert len(merged) == 1


def test_manifest_keeps_an_empty_member_as_a_source_without_coverage(member, store):
    merged = merge_cut_manifests([member(BARS, entities=["nobody"]), member(FILINGS)])
    manifest = _manifest(merged)
    assert [source["connector_id"] for source in manifest["sources"]] == [BARS, FILINGS]
    assert set(manifest["log_heads"]) == set(manifest["fields"]) == {BARS, FILINGS}
    assert set(manifest["row_date_coverage"]["by_source"]) == {FILINGS}
    assert verify_segmented_cut(merged.manifest_bytes, store).row_count == 2


def test_manifest_takes_the_largest_segment_max_bytes(member, store):
    small, large = member(BARS, segment_max_bytes=1), member(FILINGS)
    merged = merge_cut_manifests([small, large])
    assert _manifest(merged)["segment_max_bytes"] == 64 * 1024 * 1024
    assert segment_path(BARS, "2026-01", 1) in {s["path"] for s in _manifest(merged)["segments"]}
    verify_segmented_cut(merged.manifest_bytes, store)


def test_manifest_refuses_a_count_outside_one_to_eight(member, store):
    _refused("cut_bundle_size_invalid")
    connectors = [f"tests.c{number}" for number in range(9)]
    members = [
        member(name, rows=[_obs(name, "a", 1, "2026-01-02", "2026-01-02")]) for name in connectors
    ]
    eight = merge_cut_manifests(members[:8])
    assert verify_segmented_cut(eight.manifest_bytes, store).row_count == 8
    assert "not 9" in _refused("cut_bundle_size_invalid", *members)


def test_manifest_refuses_a_repeated_request(member):
    detail = _refused(
        "cut_bundle_request_repeated", member(BARS, "dreq_1"), member(FILINGS, "dreq_1")
    )
    assert "'dreq_1'" in detail


@pytest.mark.parametrize(
    "options",
    [
        {"mode": "latest"},
        {"as_of": "2026-02-19T00:00:00Z"},
        {"recorded_by": RECORDED},
        {"event_bound": "2026-01-30"},
        {"event_bound": None, "event_floor": None},
        {"event_floor": "2025-12-02"},
        {"event_floor": None},
    ],
    ids=lambda options: "-".join(f"{key}={value}" for key, value in options.items()),
)
def test_manifest_refuses_members_of_another_shape(member, options):
    detail = _refused("cut_bundle_shape_mismatch", member(BARS), member(FILINGS, **options))
    assert all(key in detail for key in options)


def test_manifest_refuses_another_kind(member):
    export = _edited(member(FILINGS), kind="log_export")
    assert "kind" in _refused("cut_bundle_shape_mismatch", member(BARS), export)
    assert "unknown kind" in _refused("cut_member_invalid", export)


def test_manifest_refuses_two_cuts_of_one_connector(member):
    # Even of the same bytes: there is one log head and one field list per connector.
    detail = _refused(
        "cut_bundle_connector_repeated", member(BARS, "dreq_1"), member(BARS, "dreq_2")
    )
    assert "'dreq_1'" in detail and "'dreq_2'" in detail and BARS in detail


def test_manifest_refuses_one_path_with_different_bytes(member):
    other = [_obs(BARS, "a", 99, "2026-01-02", "2026-01-02")]
    detail = _refused(
        "cut_bundle_segment_conflict", member(BARS, "dreq_1"), member(BARS, "dreq_2", rows=other)
    )
    assert segment_path(BARS, "2026-01", 0) in detail


@pytest.mark.parametrize("content", [b'{"version":"tessera-dated-rows-v1"}\n', b"{}", b"[]"])
def test_manifest_refuses_a_member_that_is_not_segmented(member, content):
    _refused("cut_member_not_segmented", MemberCut("dreq_1", content))
    _refused("cut_member_not_segmented", member(BARS), MemberCut("dreq_1", content))


def test_manifest_refuses_a_malformed_member(member):
    one = member(BARS)
    manifest = _manifest(one)
    coverage = manifest["row_date_coverage"]
    first, *rest = manifest["segments"]
    untimed = [first | {"event_first": None}, *rest]
    for changes, reason in (
        ({"extra": 1}, "exactly the v2 fields"),
        ({"segments_root": "0" * 64}, "segments_root"),
        ({"segments": rest}, "segments_root"),
        ({"segments": untimed}, "event_first"),
        ({"segments": [first | {"known_through": 5}, *rest]}, "known_through"),
        ({"row_count": 5}, "row_count does not match"),
        ({"known_through": "2026-01-01T00:00:00Z"}, "known_through does not match"),
        ({"row_date_coverage": {**coverage, "by_source": {}}}, "row_date_coverage does not match"),
    ):
        assert reason in _refused("cut_member_invalid", _edited(one, **changes))
    for content in (
        b"not json",
        b"\xff",
        one.manifest_bytes.rstrip(b"\n"),
        one.manifest_bytes.replace(b"{", b'{"as_of":"2020-01-01T00:00:00Z",', 1),  # a hidden key
    ):
        _refused("cut_member_invalid", MemberCut("dreq_1", content))


def test_manifest_refuses_a_merge_no_reader_would_accept(member, monkeypatch):
    members = [member(BARS), member(FILINGS)]
    size = len(merge_cut_manifests(members).manifest_bytes)
    monkeypatch.setattr(research_cut_adoption, "MAX_CUT_MANIFEST_BYTES", size)
    merge_cut_manifests(members)
    monkeypatch.setattr(research_cut_adoption, "MAX_CUT_MANIFEST_BYTES", size - 1)
    _refused("cut_bundle_manifest_too_large", *members)


# -- storage -----------------------------------------------------------------------------------

WRITTEN = (
    "source_snapshots",
    "snapshot_chunk_uploads",
    "snapshot_chunks",
    "snapshot_files",
    "snapshot_external_files",
    "snapshot_data_classes",
    "research_cut_verifications",
    "events",
    "operator_audit_events",
    "idempotency",
)
PUBLIC = {"data_class": "public", "license": "CC0-1.0", "source": "https://example.org/rows"}


class World:
    """A control state with a data root, whose requests are executed segmented cuts."""

    def __init__(self, tmp_path):
        self.state, owner, self.project = _state(tmp_path)
        self.owner = owner | {AUTOMATION_KEY: DESKTOP_OWNER_LABEL}
        self.root = tmp_path / "data"
        self.root.mkdir()
        write_private(self.state / CONFIG_FILE, json.dumps({"data_root": str(self.root)}))
        self.store = ResearchDataStore(self.state)
        self.segments = SegmentStore(self.root)
        self.keys = itertools.count()

    def cut(self, connector, *, licence="synthetic", status="succeeded", **options):
        """An executed cut's request id."""
        stored = {"connector_id": connector, "kind": "as_of_cut", **SHAPE, **options}
        with _connect(self.state / "tessera.sqlite3") as db:
            request_id = self.store._insert(db, self.owner, "cut", stored)["id"]
        log = DatedRowLog(self.root / "logs" / connector / "rows.jsonl")
        if not len(log):
            log.append(ROWS[connector], recorded_at=RECORDED)
        manifest = write_segmented_cut(
            log,
            self.path(request_id).parent,
            store=self.segments,
            sources=[CutSource(connector, licence, "source")],
            **SHAPE | options,
        )
        self.finish(request_id, manifest, status)
        return request_id

    def finish(self, request_id, manifest, status="succeeded"):
        self.execute(
            "UPDATE research_data_requests SET status=?, result_json=? WHERE id=?",
            (status, json.dumps({"manifest": manifest}), request_id),
        )

    def path(self, request_id):
        return self.root / "cuts" / request_id / CUT_MANIFEST

    def execute(self, sql, values=()):
        with _connect(self.state / "tessera.sqlite3") as db:
            return [tuple(row) for row in db.execute(sql, values)]

    def adopt(self, *request_ids, project_id=None, actor=None, **options):
        project_id = project_id or self.project["id"]

        def command(connection, live):
            found = adopt_cuts(
                connection,
                self.store,
                live,
                request_ids=request_ids,
                project_id=project_id,
                **options,
            )
            return 201, found

        key = f"adopt-{next(self.keys)}"
        return self.store._mutate(
            actor or self.owner, key, "POST", "/data/cuts/adopt", "0" * 64, command
        )[1]

    def prepare(self, *request_ids):
        with _connect(self.state / "tessera.sqlite3") as db:
            return prepare_adoption(db, self.store, request_ids)

    def counts(self):
        return {name: self.execute(f"SELECT count(*) FROM {name}")[0][0] for name in WRITTEN}

    def refused(self, code, *request_ids, error=Conflict, **options):
        """The adoption is refused with ``code`` and nothing of it is stored."""
        before = self.counts()
        with pytest.raises(error, match=code) as refused:
            self.adopt(*request_ids, **options)
        assert self.counts() == before
        return str(refused.value)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


@pytest.fixture
def sealing(world, monkeypatch):
    """Locks a plan that seals a connector's window."""
    install_synthetic(monkeypatch)
    yield lambda connector, *window: lock(
        SimpleNamespace(state=world.state), [connector], window=window
    )
    research_modules._DISCOVERY.clear()


def test_storage_keeps_one_admitted_snapshot_without_segment_bytes(world):
    filings = world.cut(FILINGS, licence="vendor-x")
    bars = world.cut(BARS, fields=["volume", "close"])
    adopted = world.adopt(filings, bars)
    ident, members = adopted["id"], sorted([filings, bars])
    merged = merge_cut_manifests([MemberCut(i, world.path(i).read_bytes()) for i in members])
    content, manifest = merged.manifest_bytes, _manifest(merged)
    digest = hashlib.sha256(content).hexdigest()
    segments = {s["path"]: (s["size"], s["sha256"]) for s in manifest["segments"]}

    assert adopted["created"] is True and adopted["request_ids"] == members
    assert (adopted["available_at"], adopted["row_count"]) == (AS_OF, 6)
    assert manifest["fields"] == {BARS: ["close", "volume"], FILINGS: None}
    [(inventory,)] = world.execute("SELECT manifest_json FROM source_snapshots WHERE id=?", [ident])
    assert {
        e["relative_path"]: (e["size"], e["sha256"]) for e in json.loads(inventory)["entries"]
    } == segments | {CUT_MANIFEST: (len(content), digest)}
    assert world.execute("SELECT count(*) FROM snapshot_files WHERE snapshot_id=?", [ident]) == [
        (0,)
    ]

    stored = dict(
        world.execute(
            "SELECT relative_path, content FROM snapshot_chunks WHERE owner_id=?", [ident]
        )
    )
    assert stored == dict.fromkeys(segments, b"") | {CUT_MANIFEST: content}
    external = world.execute(
        "SELECT relative_path, size, file_sha256 FROM snapshot_external_files WHERE owner_id=?",
        [ident],
    )
    assert {path: (size, sha256) for path, size, sha256 in external} == segments
    assert world.execute(
        "SELECT snapshot_id, request_ids_json, manifest_sha256, segments_root, row_count, "
        "available_at FROM research_cut_verifications"
    ) == [
        (
            ident,
            json.dumps(members, separators=(",", ":")),
            digest,
            manifest["segments_root"],
            6,
            AS_OF,
        )
    ]

    with _connect(world.state / "tessera.sqlite3") as db:
        assert snapshot_available_at(db, ident) == AS_OF
        assert cut_source_labels(db, ident) == {"synthetic", "vendor-x"}
    snapshots = SnapshotStore(world.state)
    assert snapshots.get_snapshot(world.owner, ident)["digest"] == adopted["digest"]
    # A full re-hash reads the segments' bytes through the external rows.
    assert snapshots.verify_snapshot(world.owner, ident)["integrity"] == "verified"

    [(event,)] = world.execute(
        "SELECT payload_json FROM events WHERE event_type='workspace.snapshot_adopted'"
    )
    assert json.loads(event)["request_ids"] == members
    [(audit,)] = world.execute(
        "SELECT payload_json FROM operator_audit_events "
        "WHERE event_type='research_data.cuts_adopted'"
    )
    assert json.loads(audit)["snapshot_id"] == ident


def test_storage_of_the_same_cuts_again_returns_the_same_snapshot(world):
    bars, filings = world.cut(BARS), world.cut(FILINGS)
    first = world.adopt(bars, filings)
    before = world.counts()
    again = world.adopt(filings, bars)
    assert again == first | {"created": False}
    # Only the command's own idempotency record is new.
    assert world.counts() == before | {"idempotency": before["idempotency"] + 1}
    assert world.adopt(bars)["id"] != first["id"]  # other members, another snapshot
    world.refused("cut_bundle_already_adopted", bars, filings, data_class=PUBLIC)


def test_storage_records_the_declared_data_class(world):
    bars, filings = world.cut(BARS), world.cut(FILINGS)
    assert world.adopt(bars)["data_class"]["data_class"] == "private_derived"
    public = world.adopt(filings, data_class=PUBLIC)["data_class"]
    assert (public["data_class"], public["license"]) == ("public", "CC0-1.0")
    assert world.adopt(filings, data_class=PUBLIC)["created"] is False


def test_storage_refuses_a_sealed_connector(world, sealing):
    bars, filings = world.cut(BARS), world.cut(FILINGS)
    prepared = world.prepare(bars, filings)
    sealing(BARS, "2026-02-01", "2026-02-28")  # after the cuts' event_bound: they clear it
    assert world.adopt(filings, bars)["created"] is True
    sealing(BARS, "2026-01-02", "2026-01-31")
    # Whichever member is sealed, alone or not, already adopted or verified before the lock.
    for members in ([bars], [filings, bars]):
        assert BARS in world.refused("sealed_window_refused", *members)
    world.refused("sealed_window_refused", bars, filings, prepared=prepared)
    with pytest.raises(Conflict, match="sealed_window_refused"):
        world.prepare(bars)
    assert world.adopt(filings)["created"] is True


def test_storage_refuses_when_the_seals_cannot_be_read(world, monkeypatch):
    bars = world.cut(BARS)

    def broken(connection):
        raise RuntimeError("no plan")

    monkeypatch.setattr(research_cut_adoption.sealed_windows, "plan_sealed_windows", broken)
    world.refused("plan_seal_unreadable", bars)


def test_storage_refuses_cuts_that_do_not_belong_together(world):
    bars = world.cut(BARS)
    world.refused("cut_bundle_shape_mismatch", bars, world.cut(FILINGS, mode="latest"))
    world.refused("cut_bundle_request_repeated", bars, bars)
    world.refused("cut_bundle_size_invalid")
    world.refused("cut_bundle_size_invalid", *[bars] * 9)


def test_storage_refuses_a_request_that_is_not_an_executed_segmented_cut(world):
    world.refused("cut_not_ready", world.cut(BARS, status="proposed"))
    world.refused("cut_not_ready", world.cut(BARS, status="failed"))
    world.refused("not found", "dreq_" + "0" * 32, error=NotFound)
    inline = world.cut(BARS)
    v1 = {"version": "tessera-dated-rows-v1"}
    world.path(inline).write_bytes(_encoded(v1))
    world.finish(inline, v1)
    world.refused("cut_member_not_segmented", inline)


def test_storage_refuses_a_manifest_that_is_not_the_recorded_one(world):
    bars, filings = world.cut(BARS), world.cut(FILINGS)
    recorded = world.path(bars).read_bytes()
    world.path(bars).write_bytes(_encoded(json.loads(recorded) | {"as_of": "2026-02-21T00:00:00Z"}))
    world.refused("cut_files_changed", bars)
    # Another connector's cut, even one the request also records, is not this request's.
    world.path(bars).write_bytes(world.path(filings).read_bytes())
    world.finish(bars, json.loads(world.path(filings).read_bytes()))
    world.refused("cut_files_changed", bars)
    world.path(bars).unlink()
    world.refused("cut_files_missing", bars)


def test_storage_refuses_segments_that_are_not_the_cuts(world):
    bars = world.cut(BARS)
    prepared = world.prepare(bars)
    entry = json.loads(world.path(bars).read_bytes())["segments"][0]
    path = world.segments.path(entry["sha256"])
    path.chmod(0o600)
    data = path.read_bytes()
    path.write_bytes(data.replace(b'"value":3', b'"value":4'))
    assert path.read_bytes() != data
    assert entry["path"] in world.refused("dated_rows_invalid", bars)
    os.unlink(path)
    world.refused("dated_rows_invalid", bars)
    world.refused("dated_rows_invalid", bars, prepared=prepared)


def test_storage_accepts_a_verification_only_of_the_same_cuts(world, monkeypatch):
    bars, filings = world.cut(BARS), world.cut(FILINGS)
    prepared, other = world.prepare(bars), world.prepare(filings)
    world.refused("cut_files_changed", bars, prepared=other)
    first, *rest = prepared.verification.chunk_hashes
    chunks = prepared.verification.chunk_hashes

    def altered(**changes):
        verification = dataclasses.replace(prepared.verification, **changes)
        return dataclasses.replace(prepared, verification=verification)

    for wrong in (
        dataclasses.replace(prepared, verification=other.verification),
        altered(manifest_sha256="0" * 64),
        altered(chunk_hashes={path: chunks[path] for path in rest}),
    ):
        world.refused("cut_verification_mismatch", bars, prepared=wrong)
    short = [chunks[first][0] | {"size": 1}]
    world.refused(
        "integrity check failed", bars, prepared=altered(chunk_hashes=chunks | {first: short})
    )
    world.refused("dated_rows_invalid", bars, prepared=altered(row_count=1))

    # With a verification in hand the segments are not read a second time.
    monkeypatch.setattr(research_cut_adoption, "verify_segmented_cut", None)
    assert world.adopt(bars, prepared=prepared)["created"] is True


@pytest.mark.parametrize("step", ["record_verification", "_record_events"])
def test_storage_that_fails_part_way_leaves_nothing(world, monkeypatch, step):
    bars = world.cut(BARS)
    with monkeypatch.context() as patch:

        def fail(connection, *args, **kwargs):
            # The snapshot is already written in this transaction.
            assert connection.execute("SELECT count(*) FROM snapshot_external_files").fetchone()[0]
            raise RuntimeError("stopped part way")

        patch.setattr(research_cut_adoption, step, fail)
        world.refused("stopped part way", bars, error=RuntimeError)
    assert world.adopt(bars)["created"] is True


def test_storage_is_the_owners_in_a_known_project_and_a_transaction(world):
    bars = world.cut(BARS)
    world.refused("not found", bars, project_id="project_unknown", error=NotFound)
    unlabelled = {key: value for key, value in world.owner.items() if key != AUTOMATION_KEY}
    before = world.counts()
    with pytest.raises(Forbidden, match="root owner credential"):
        world.adopt(bars, actor=unlabelled)
    # The store records the denial itself; nothing else is written.
    denied = {"operator_audit_events": before["operator_audit_events"] + 1}
    assert world.counts() == before | denied
    with (
        _connect(world.state / "tessera.sqlite3") as db,
        pytest.raises(RuntimeError, match="transaction"),
    ):
        adopt_cuts(db, world.store, world.owner, request_ids=[bars], project_id=world.project["id"])


# -- the route ---------------------------------------------------------------------------------


@pytest.fixture
def route(world):
    """``POST /data/cuts/adopt`` as the owner's desktop, or with other ``headers``."""
    client = TestClient(create_app(world.state), raise_server_exceptions=False)
    name, value = (world.state / "owner.header").read_text().strip().split(": ", 1)
    owner = {name: value, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}

    def post(*request_ids, key="adopt", headers=owner, **body):
        payload = {
            "request_ids": list(request_ids),
            "project_id": world.project["id"],
            "data_class": "private_derived",
        } | body
        return client.post(
            "/data/cuts/adopt", headers=headers | {"Idempotency-Key": key}, json=payload
        )

    post.owner = owner
    return post


def _labels(world, snapshot_id):
    with _connect(world.state / "tessera.sqlite3") as db:
        return set(snapshot_labels(db, snapshot_id))


def _label_events(world):
    return [
        json.loads(payload)
        for (payload,) in world.execute(
            "SELECT payload_json FROM events WHERE event_type='snapshot.license_labels_added'"
        )
    ]


def test_route_adopts_and_answers_a_replay_from_its_record(world, route):
    bars, filings = world.cut(BARS), world.cut(FILINGS)
    first = route(bars, filings)
    assert first.status_code == 201, first.text
    adopted = first.json()
    assert adopted["created"] is True and adopted["request_ids"] == sorted([bars, filings])
    assert adopted["data_class"]["data_class"] == "private_derived"
    assert (
        SnapshotStore(world.state).get_snapshot(world.owner, adopted["id"])["digest"]
        == (adopted["digest"])
    )
    again = route(filings, bars, key="other")
    assert (again.status_code, again.json()) == (200, adopted | {"created": False})

    before = world.counts()
    world.path(bars).unlink()  # a replay reads no cut
    replay = route(bars, filings)
    assert (replay.status_code, replay.json()) == (201, adopted)
    assert route(bars).status_code == 409  # the key names another request
    assert world.counts() == before


def test_route_is_the_owners(world, route):
    bars = world.cut(BARS)
    _worker(world.state, world.owner, world.project["id"], "worker-token")
    tables = [name for name in WRITTEN if name != "operator_audit_events"]
    before = world.counts()
    unlabelled = {k: v for k, v in route.owner.items() if k != "X-Tessera-Automation"}
    for headers, status in (
        (unlabelled, 403),
        ({"Authorization": "Bearer worker-token"}, 403),
        ({}, 401),
    ):
        assert route(bars, headers=headers).status_code == status
    after = world.counts()
    assert {name: after[name] for name in tables} == {name: before[name] for name in tables}


def test_route_refusals_carry_codes_and_write_nothing(world, route):
    bars, latest = world.cut(BARS), world.cut(FILINGS, mode="latest")
    proposed = world.cut(MACRO, status="proposed")
    before = world.counts()

    def refused(*request_ids, **body):
        response = route(*request_ids, **body)
        return response.status_code, response.json()["code"]

    assert refused(bars, latest) == (409, "cut_bundle_shape_mismatch")
    assert refused(proposed) == (409, "cut_not_ready")
    assert refused(bars, bars) == (409, "cut_bundle_request_repeated")
    assert refused("dreq_" + "0" * 32) == (404, "not_found")
    assert refused(bars, project_id="project_unknown") == (404, "not_found")
    assert refused() == refused(*[bars] * 9) == (422, "invalid_request")
    assert refused(bars, data_class="public") == (422, "invalid_request")
    assert world.counts() == before


def test_route_refuses_a_sealed_connector(world, route, sealing):
    bars, filings = world.cut(BARS), world.cut(FILINGS)
    sealing(BARS, "2026-01-02", "2026-01-31")
    before = world.counts()
    response = route(filings, bars)
    assert (response.status_code, response.json()["code"]) == (409, "sealed_window_refused")
    assert world.counts() == before
    assert route(filings, key="unsealed").status_code == 201


def test_route_documents_every_adoption_code():
    from tessera_control.research_data_api import DATA_CONFLICT_CODES, router

    [found] = [r for r in router.routes if r.path == "/data/cuts/adopt"]
    codes = {
        value
        for name, value in vars(research_cut_adoption).items()
        if name.startswith("CUT_") and name not in ("CUT_MANIFEST", "CUT_VERSION_V2")
    }
    assert len(codes) == 13 and codes <= set(DATA_CONFLICT_CODES)
    assert all(f"`{code}`" in found.responses[409]["description"] for code in codes)


@pytest.mark.parametrize(
    ("licences", "stored"),
    [
        (("synthetic", "vendor-x"), {"vendor-x"}),
        (("synthetic", "unknown-lineage"), {"unknown-lineage"}),
        (("vendor-x", "unknown-lineage"), {"vendor-x", "unknown-lineage"}),
    ],
)
def test_route_labels_the_snapshot_so_a_composition_stays_licensed(world, route, licences, stored):
    bars, filings = world.cut(BARS, licence=licences[0]), world.cut(FILINGS, licence=licences[1])
    adopted = route(bars, filings).json()
    # The public label is not stored; the event is in the adoption's transaction.
    assert _labels(world, adopted["id"]) == stored
    [event] = _label_events(world)
    assert (event["snapshot_id"], set(event["added"])) == (adopted["id"], stored)
    assert route(bars, filings, key="again").status_code == 200
    assert len(_label_events(world)) == 1

    merged = merge_cut_manifests(
        [MemberCut(i, world.path(i).read_bytes()) for i in (bars, filings)]
    )
    files = {CUT_MANIFEST: merged.manifest_bytes}
    for entry in _manifest(merged)["segments"]:
        files[entry["path"]] = world.segments.path(entry["sha256"]).read_bytes()
    composed = _compose(
        SnapshotCompositionStore(world.state),
        world.owner,
        world.project["id"],
        "panel",
        [_source("cut", adopted)],
        [("cut", files)],
    )[1]
    with _connect(world.state / "tessera.sqlite3") as db:
        assert set(snapshot_licensed_labels(db, composed["id"])) == stored
        with pytest.raises(LicensedSnapshotRefused, match="licensed_input_refused"):
            require_snapshot_allowed(db, "salad", composed["id"])


def test_route_adds_no_label_to_public_cuts(world, route):
    adopted = route(world.cut(BARS), world.cut(FILINGS, licence="cc0")).json()
    assert _labels(world, adopted["id"]) == {"unlabelled"} and _label_events(world) == []


def test_route_that_cannot_label_leaves_nothing(world, route, monkeypatch):
    from tessera_control import license_labels

    def fail(*_args):
        raise RuntimeError("stopped part way")

    bars = world.cut(BARS, licence="vendor-x")
    before = world.counts()
    monkeypatch.setattr(license_labels, "add_snapshot_labels", fail)
    assert route(bars).status_code == 500
    assert world.counts() == before


# -- availability and export of a segmented cut ------------------------------------------------


def _unavailable(world, request_id, code):
    with pytest.raises(Conflict, match=f"^{code}: ") as refused:
        world.store.cut_availability(world.owner, request_id)
    return str(refused.value)


def test_availability_is_answered_from_the_manifest_and_the_adoptions_record(world, monkeypatch):
    bars, filings = world.cut(BARS), world.cut(FILINGS)
    adopted = world.adopt(bars, filings)

    def unread(*_args, **_kwargs):
        raise AssertionError("no row is read")

    monkeypatch.setattr(ResearchDataStore, "cut_files", unread)
    monkeypatch.setattr(SegmentStore, "open", unread)
    monkeypatch.setattr("tessera_control.research_data_commands.MAX_EXPORT_BYTES", 1)
    manifest = json.loads(world.path(bars).read_bytes())
    head = manifest["log_heads"][BARS]
    answer = world.store.cut_availability(world.owner, bars)
    assert answer == {
        "request_id": bars,
        "available_at": AS_OF,
        "kind": "as_of_cut",
        "as_of": AS_OF,
        "known_through": manifest["known_through"],
        "row_count": 4,  # this cut's rows, not the adopted snapshot's 6
        "log_head": head["log_head"],
        "log_head_in_current_log": True,
        "log_heads": [{"connector_id": BARS, **head, "in_current_log": True}],
        "availability": "declared-by-files-not-proven-by-control-plane",
    }
    assert adopted["row_count"] == 6 and adopted["id"] not in json.dumps(answer)
    assert world.store.cut_availability(world.owner, filings)["row_count"] == 2


def test_availability_reports_a_head_that_left_the_log(world):
    bars = world.cut(BARS)
    world.adopt(bars)
    log = world.root / "logs" / BARS
    more = [_obs(BARS, "c", 9, "2026-01-07", "2026-01-08")]
    DatedRowLog(log / "rows.jsonl").append(more, recorded_at=RECORDED)
    assert world.store.cut_availability(world.owner, bars)["log_head_in_current_log"] is True
    for path in log.iterdir():
        path.unlink()
    DatedRowLog(log / "rows.jsonl").append(more, recorded_at=RECORDED)
    answer = ResearchDataStore(world.state).cut_availability(world.owner, bars)
    assert answer["log_head_in_current_log"] is False
    assert answer["log_heads"][0]["in_current_log"] is False


def test_availability_of_a_cut_no_adoption_verified_is_refused(world):
    bars, filings = world.cut(BARS), world.cut(FILINGS)
    world.adopt(filings)
    assert "no verification record" in _unavailable(world, bars, "dated_rows_invalid")
    # A record that names the request but holds another cut proves nothing about this one.
    world.execute("DROP TRIGGER research_cut_verifications_no_update")
    world.execute("UPDATE research_cut_verifications SET request_ids_json=?", [json.dumps([bars])])
    assert "no verification record" in _unavailable(world, bars, "dated_rows_invalid")
    world.adopt(bars)
    assert world.store.cut_availability(world.owner, bars)["available_at"] == AS_OF
    world.execute("UPDATE research_cut_verifications SET verifier_version='older'")
    _unavailable(world, bars, "dated_rows_invalid")


def test_availability_refuses_a_changed_missing_or_oversized_manifest(world, monkeypatch):
    bars = world.cut(BARS)
    world.adopt(bars)
    content = world.path(bars).read_bytes()
    world.path(bars).write_bytes(_encoded(json.loads(content) | {"row_count": 5}))
    assert "not the recorded one" in _unavailable(world, bars, "dated_rows_invalid")
    world.path(bars).write_bytes(content)
    with monkeypatch.context() as patch:
        patch.setattr(research_cut_adoption, "MAX_CUT_MANIFEST_BYTES", len(content) - 1)
        assert "over 4 MiB" in _unavailable(world, bars, "dated_rows_invalid")
    world.path(bars).unlink()
    assert "cannot be read" in _unavailable(world, bars, "dated_rows_invalid")


def test_availability_refuses_a_sealed_connector_and_a_cut_that_did_not_run(world, sealing):
    bars = world.cut(BARS)
    world.adopt(bars)
    _unavailable(world, world.cut(FILINGS, status="failed"), "cut_not_ready")
    sealing(BARS, "2026-01-02", "2026-01-31")
    _unavailable(world, bars, "sealed_window_refused")


def test_availability_and_export_routes_answer_for_a_segmented_cut(world, route):
    bars = world.cut(BARS)
    client = TestClient(create_app(world.state), raise_server_exceptions=False)

    def get(path):
        response = client.get(f"/data/cuts/{bars}/{path}", headers=route.owner)
        return response.status_code, response.json()

    status, body = get("availability")
    assert (status, body["code"]) == (409, "dated_rows_invalid")
    assert route(bars).status_code == 201
    status, body = get("availability")
    assert (status, body["available_at"], body["row_count"]) == (200, AS_OF, 4)
    assert [head["connector_id"] for head in body["log_heads"]] == [BARS]
    status, body = get("export")
    assert (status, body["code"]) == (409, "cut_too_large")
    assert "segmented" in body["detail"]


# -- through the product -----------------------------------------------------------------------


class BarsConnector(Connector):
    connector_id = BARS
    connector_version = "1"
    licence_label = "synthetic"
    known_at_basis = "source"


@pytest.fixture
def product(world, route, monkeypatch):
    """Posts as the owner's desktop; ``tests.bars`` is a connector whose log has rows."""
    monkeypatch.setitem(research_data_commands.BUILTIN_CONNECTORS, BARS, BarsConnector)
    monkeypatch.setattr(research_data_commands, "discover_connectors", lambda: ())
    log = DatedRowLog(world.root / "logs" / BARS / "rows.jsonl")
    log.append(ROWS[BARS], recorded_at=RECORDED)
    client = TestClient(create_app(world.state), raise_server_exceptions=False)

    def post(path, body):
        headers = route.owner | {"Idempotency-Key": f"product-{next(world.keys)}"}
        return client.post(path, headers=headers, json=body)

    def execute(**body):
        proposed = post("/data/cuts", {"connector_id": BARS, **SHAPE, **body})
        assert proposed.status_code == 201, proposed.text
        row = proposed.json()
        decided = {"expected_request_digest": row["request_digest"]}
        done = post(f"/data/cuts/{row['id']}/execute", decided)
        assert done.status_code == 200, done.text
        return done.json()

    return SimpleNamespace(client=client, post=post, execute=execute, owner=route.owner)


def test_product_makes_and_adopts_a_segmented_cut(world, route, product):
    done = product.execute(format="segmented")
    assert done["status"] == "succeeded", done["result"]
    ident, result = done["id"], done["result"]
    manifest = result["manifest"]
    assert done["request"]["format"] == "segmented"
    assert manifest == json.loads(world.path(ident).read_bytes())
    assert manifest["version"] == "tessera-dated-rows-v2" and manifest["row_count"] == 4
    assert not (world.path(ident).parent / CUT_ROWS).exists()
    assert all(world.segments.has(s["sha256"], s["size"]) for s in manifest["segments"])
    assert result == {
        "manifest": manifest,
        "available_at": AS_OF,
        "event_bound": SHAPE["event_bound"],
        "event_floor": SHAPE["event_floor"],
        "row_date_coverage": manifest["row_date_coverage"],
    }

    adopted = route(ident)
    assert adopted.status_code == 201, adopted.text
    with _connect(world.state / "tessera.sqlite3") as db:
        assert snapshot_available_at(db, adopted.json()["id"]) == AS_OF
    answer = product.client.get(f"/data/cuts/{ident}/availability", headers=product.owner)
    assert answer.status_code == 200, answer.text
    assert (answer.json()["available_at"], answer.json()["row_count"]) == (AS_OF, 4)
    assert answer.json()["log_head_in_current_log"] is True


def test_product_resyncs_only_an_intact_segmented_cut(world, product):
    done = product.execute(format="segmented")
    ident, segment = done["id"], done["result"]["manifest"]["segments"][0]
    stored, content = world.segments.path(segment["sha256"]), world.path(ident).read_bytes()
    rows = stored.read_bytes()

    def resync():
        response = product.post(f"/data/connectors/{BARS}/resync", {"cut_id": ident})
        return response.status_code, response.json()

    def damage(path, data):
        path.unlink()
        path.write_bytes(data)

    status, body = resync()
    assert (status, body["storage_sync"]) == (200, {"ok": True, "skipped": "local_storage"})
    for data in (b"x" * len(rows), rows[:-1], rows + b"x"):
        damage(stored, data)
        status, body = resync()
        assert (status, body["code"]) == (409, "cut_files_changed")
    stored.unlink()
    status, body = resync()
    assert (status, body["code"]) == (409, "cut_files_missing")
    stored.write_bytes(rows)
    assert resync()[0] == 200
    damage(world.path(ident), _encoded(json.loads(content) | {"row_count": 5}))
    status, body = resync()
    assert (status, body["code"]) == (409, "cut_files_changed")
    world.path(ident).unlink()
    status, body = resync()
    assert (status, body["code"]) == (409, "cut_files_missing")


def test_product_publishes_a_segmented_cut_and_records_the_state(world, product, monkeypatch):
    outcome = {"ok": True, "uploaded": 3}
    monkeypatch.setattr(ResearchDataStore, "_replicate", lambda *_args: outcome)
    done = product.execute(format="segmented")
    assert done["result"]["storage_sync"] == done["result"]["storage_publish"] == outcome
    outcome = {"ok": True, "uploaded": 0}
    answer = product.post(f"/data/connectors/{BARS}/resync", {"cut_id": done["id"]})
    assert answer.json()["storage_sync"] == outcome
    row = world.store.get_request(world.owner, done["id"])
    assert row["result"]["storage_publish"] == outcome


def test_product_dates_last_key_fields_from_the_segments(world, product):
    log = world.store.storage().log(BARS)
    request = {"as_of": AS_OF, "fold_cut": {"last_key_fields": ["close"]}}
    source = [CutSource(BARS, "synthetic", "source")]
    write = research_data_commands._write_segmented
    result = write(log, world.root / "dated", world.segments, request, source)
    assert result["field_last_dates"] == {"close": "2026-01-02", "volume": "2026-01-05"}
    request["fold_cut"] = {}
    result = write(log, world.root / "undated", world.segments, request, source)
    assert set(result) == {"manifest", "available_at", "row_date_coverage"}


def test_product_keeps_inline_cuts_as_they_were(world, product):
    plain, named = product.execute(), product.execute(format="inline")
    assert (
        plain["request"]
        == named["request"]
        == {
            "connector_id": BARS,
            "kind": "as_of_cut",
            **SHAPE,
        }
    )
    assert plain["result"] == named["result"]
    assert plain["result"]["manifest"]["version"] == "tessera-dated-rows-v1"
    folders = [world.path(row["id"]).parent for row in (plain, named)]
    for name in (CUT_MANIFEST, CUT_ROWS):
        assert (folders[0] / name).read_bytes() == (folders[1] / name).read_bytes()
    resync = f"/data/connectors/{BARS}/resync"
    assert product.post(resync, {"cut_id": plain["id"]}).status_code == 200
    (folders[0] / CUT_ROWS).write_bytes(b"{}\n")
    assert product.post(resync, {"cut_id": plain["id"]}).json()["code"] == "cut_files_changed"
    (folders[0] / CUT_ROWS).unlink()
    assert product.post(resync, {"cut_id": plain["id"]}).json()["code"] == "cut_files_missing"


def test_product_format_is_omitted_when_unset_and_refused_on_a_log_export(product):
    body = {"connector_id": BARS, "kind": "as_of_cut", "as_of": AS_OF}
    # The request digest is taken over this dump, so an unset format cannot move it.
    assert ProposeCut(**body).model_dump(mode="json", exclude_none=True) == body
    export = {"connector_id": BARS, "kind": "log_export"}
    for value in ("inline", "segmented"):
        refused = product.post("/data/cuts", export | {"format": value})
        assert (refused.status_code, refused.json()["code"]) == (422, "invalid_request")
    assert product.post("/data/cuts", body | {"format": "zip"}).status_code == 422
    assert product.post("/data/cuts", export).status_code == 201
