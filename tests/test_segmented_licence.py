# ruff: noqa: E402, F811 - the R2 package path; imported fixtures are test arguments
"""A segmented (v2) cut keeps its licence: off Salad once adopted, and off R2.

``adopt`` records a real segmented cut as an executed request and stores it through
``ResearchDataStore.adopt_cuts``, whose own rules ``test_cut_adoption`` tests. Fakes only: no
provider and no network.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

R2_SRC = Path(__file__).resolve().parents[1] / "packages" / "tessera-storage-cloudflare-r2" / "src"
if str(R2_SRC) not in sys.path:
    sys.path.insert(0, str(R2_SRC))

from fake_r2 import FakeR2
from fastapi.testclient import TestClient
from provider_trust_fixture import DERIVED, install_trust
from salad_campaign_fixture import SaladWorld, salad_provider_reset, salad_stage  # noqa: F401
from tessera_storage_cloudflare_r2 import R2DatedDataStorage, R2StorageError
from tessera_storage_cloudflare_r2 import storage as r2_storage
from test_chunked_snapshots import _state
from test_compose_zero_byte_files import _compose, _source
from test_execution import _grant_payload, _task, _worker
from test_provider_inputs import _issue, _operation
from test_provider_inputs_trust import _bind_route, _ticket_events
from test_segmented_cut import AS_OF, RECORDED, ROWS
from test_storage_cloudflare_r2 import _client, labels  # noqa: F401

from tessera_control import license_labels, licensed_inputs
from tessera_control.api import create_app
from tessera_control.approval_trust import AUTOMATION_KEY, DESKTOP_OWNER_LABEL
from tessera_control.availability import snapshot_available_at
from tessera_control.dated_rows import CUT_MANIFEST, CutSource, DatedRowLog
from tessera_control.dated_rows_segments import write_segmented_cut
from tessera_control.execution import ExecutionStore
from tessera_control.licensed_inputs import LICENSED_INPUT_REFUSED, LicensedInputRefused
from tessera_control.research_data_commands import ResearchDataStore
from tessera_control.research_data_config import CONFIG_FILE, write_private
from tessera_control.segment_store import SegmentStore
from tessera_control.snapshot_composition import SnapshotCompositionStore
from tessera_control.snapshot_releases import SnapshotReleaseStore
from tessera_control.store import LOCAL_ORG_ID, Conflict, _connect, canonical_digest

CONNECTOR = "tests.batch"
LICENCE = "vendor-x"
CUT_ID = "dreq_" + "3" * 32


def write_cut(root, label):
    """A segmented cut of ``CONNECTOR`` in a data root: its manifest and its files' bytes."""
    log = DatedRowLog(root / "logs" / CONNECTOR / "rows.jsonl")
    log.append(ROWS, recorded_at=RECORDED)
    directory = root / "cuts" / CUT_ID
    store = SegmentStore(root)
    manifest = write_segmented_cut(
        log,
        directory,
        store=store,
        as_of=AS_OF,
        sources=[CutSource(CONNECTOR, label, "source")],
        mode="vintages",
    )
    files = {CUT_MANIFEST: (directory / CUT_MANIFEST).read_bytes()}
    for entry in manifest["segments"]:
        files[entry["path"]] = store.path(entry["sha256"]).read_bytes()
    assert len(files) > 2
    return manifest, files


# -- adopted, composed, and offered to Salad ---------------------------------------------------


def adopt(state, owner, project_id, label):
    root = state.parent / "data"
    root.mkdir()
    write_private(state / CONFIG_FILE, json.dumps({"data_root": str(root)}))
    manifest, files = write_cut(root, label)
    request = {"connector_id": CONNECTOR, "kind": "as_of_cut", "as_of": AS_OF, "mode": "vintages"}
    with _connect(state / "tessera.sqlite3") as db:
        db.execute(
            """INSERT INTO research_data_requests (id, kind, connector_id, request_json,
                request_digest, status, org_id, created_at, created_by, result_json)
               VALUES (?,'cut',?,?,?,'succeeded',?,?,?,?)""",
            (
                CUT_ID,
                CONNECTOR,
                json.dumps(request),
                canonical_digest(request),
                LOCAL_ORG_ID,
                RECORDED,
                owner["id"],
                json.dumps({"manifest": manifest}),
            ),
        )
    # Only the desktop or the owner CLI may adopt with the root owner credential.
    status, adopted = ResearchDataStore(state).adopt_cuts(
        owner | {AUTOMATION_KEY: DESKTOP_OWNER_LABEL},
        "adopt-cut",
        {"request_ids": [CUT_ID], "project_id": project_id, "data_class": "private_derived"},
    )
    assert status == 201
    with _connect(state / "tessera.sqlite3") as db:
        assert snapshot_available_at(db, adopted["id"]) == AS_OF
    return {"id": adopted["id"], "digest": adopted["digest"]}, files


def panel(state, owner, project_id, label, form):
    """The adopted cut, or a snapshot composed from it."""
    adopted, files = adopt(state, owner, project_id, label)
    if form == "adopted":
        return adopted
    store = SnapshotCompositionStore(state)
    source = [_source("cut", adopted)]
    return _compose(store, owner, project_id, "panel", source, [("cut", files)])[1]


FORMS = ["adopted", "composed"]


@pytest.fixture(params=FORMS)
def form(request):
    return request.param


def salad_world(tmp_path, form, label):
    """A Salad campaign over the panel. Salad is trusted for derived data, so only the licence
    can refuse it."""

    def stages(env):
        found = panel(env.state, env.owner, env.project["id"], label, form)
        source = {
            "kind": "snapshot",
            "name": "panel",
            "snapshot_id": found["id"],
            "digest": found["digest"],
            "data_class": "private_derived",
        }
        stage = salad_stage(env, inputs=[source])
        # Private inputs go only to a workload that fetches nothing itself.
        stage["salad"]["workload"]["egress"]["fetches"] = []
        return [stage]

    world = SaladWorld(tmp_path, stages=stages)
    install_trust({"salad": (DERIVED, [world.worker["id"]])})
    return world


@pytest.fixture
def ungated(monkeypatch):
    """Run earlier steps as if the licence gate had missed the cut, to reach a later one."""

    def run(step):
        with monkeypatch.context() as patched:
            patched.setattr(
                licensed_inputs, "provider_may_receive_licensed", lambda *_a, **_k: True
            )
            patched.setattr(license_labels, "license_refusal", lambda *_a, **_k: None)
            return step()

    return run


def test_a_licensed_panel_is_refused_on_salad_at_submit(tmp_path, form):
    world = salad_world(tmp_path, form, LICENCE)
    with pytest.raises(LicensedInputRefused, match=LICENSED_INPUT_REFUSED) as refused:
        world.env.submit(spec=world.spec)
    assert refused.value.labels == [LICENCE]
    assert not world.env.query("SELECT * FROM campaigns")


def test_a_licensed_panel_is_refused_on_salad_at_approve(tmp_path, form, ungated):
    world = salad_world(tmp_path, form, LICENCE)
    submitted = ungated(lambda: world.env.submit(spec=world.spec))
    with pytest.raises(Conflict, match=LICENSED_INPUT_REFUSED):
        world.env.approve(submitted)
    assert not world.env.query("SELECT * FROM campaign_approvals")


def _to_reserve(world):
    sourced = "SELECT source_id FROM campaign_salad_stages WHERE source_id IS NOT NULL"
    world.tick_until(lambda: world.row(sourced) is not None)
    world.assess_source()


def test_a_licensed_panel_is_refused_on_salad_at_reserve(tmp_path, form, ungated):
    world = salad_world(tmp_path, form, LICENCE)
    ungated(world.start)
    _to_reserve(world)
    refused = "campaign.stage_license_refused"
    world.tick_until(lambda: bool(world.events(refused)))
    (event,) = world.events(refused)
    assert event["provider"] == "salad" and event["labels"] == [LICENCE]
    assert event["reason"].startswith(LICENSED_INPUT_REFUSED)
    assert not world.env.query("SELECT * FROM campaign_salad_attempts")
    assert not world.env.query("SELECT * FROM execution_grants WHERE status='active'")


def test_a_synthetic_panel_is_admitted_on_salad(tmp_path, form):
    world = salad_world(tmp_path, form, "synthetic")
    world.start()  # submitted and approved
    _to_reserve(world)
    world.tick_until(lambda: world.salad() is not None)
    assert not world.events("campaign.stage_license_refused")


def _ticket(tmp_path, form, label):
    """Ask for a Salad input ticket for a leased grant of the panel."""
    state, owner, project = _state(tmp_path)
    worker = _worker(state, owner, project["id"], "worker-token")
    found = panel(state, owner, project["id"], label, form)
    release = {
        "expected_digest": found["digest"],
        "worker_principal_id": worker["id"],
        "classification": "private_derived",
        "permits_worker_transfer": True,
        "rationale": "Synthetic panel release.",
        "expires_at": (datetime.now(UTC) + timedelta(minutes=30)).isoformat(),
    }
    SnapshotReleaseStore(state).release_snapshot(
        owner, found["id"], "release", canonical_digest(release), release
    )
    task = _task(state, owner, project["id"], found["digest"], "First")
    execution = ExecutionStore(state)
    limits = {
        "expected_revision": 0,
        "currency": "USD",
        "monetary_limit_cents": 100,
        "max_concurrency": 1,
    }
    execution.configure_project_execution(
        owner, project["id"], "limits", canonical_digest(limits), limits
    )
    install_trust({"salad": (DERIVED, [worker["id"]])})
    payload = _grant_payload(task, worker, found)
    _, grant = execution.issue_execution_grant(
        owner, project["id"], "grant", canonical_digest(payload), payload
    )
    _, lease = execution.acquire_execution_lease(worker, grant["id"], "lease", "lease")
    operation = _operation(state, worker, lease)
    _bind_route(state, operation, "salad_container")
    return state, _issue(TestClient(create_app(state)), operation, lease)


def test_a_licensed_panel_is_refused_a_salad_ticket(tmp_path, form):
    state, response = _ticket(tmp_path, form, LICENCE)
    assert response.status_code == 403 and LICENSED_INPUT_REFUSED in response.json()["detail"]
    assert _ticket_events(state) == []


def test_a_synthetic_panel_gets_a_salad_ticket(tmp_path, form):
    _state_dir, response = _ticket(tmp_path, form, "synthetic")
    assert response.status_code == 201


# -- R2 ----------------------------------------------------------------------------------------


@pytest.fixture
def cut(tmp_path, labels):
    labels[CONNECTOR] = "synthetic"
    return _published(tmp_path, "synthetic")


def _published(tmp_path, label):
    manifest, files = write_cut(tmp_path, label)
    server = FakeR2()
    storage = R2DatedDataStorage(tmp_path, _client(server), "p")
    segments = {entry["sha256"]: files[entry["path"]] for entry in manifest["segments"]}
    return SimpleNamespace(
        manifest=manifest,
        files=files,
        server=server,
        storage=storage,
        segments=segments,
        path=tmp_path / "cuts" / CUT_ID / CUT_MANIFEST,
        store=SegmentStore(tmp_path),
    )


def test_segments_are_published_once_by_sha256_and_listed_in_the_index(cut):
    first = cut.storage.publish_cut(CUT_ID)
    keys = {f"p/v1/segments/{sha[:2]}/{sha}": data for sha, data in cut.segments.items()}
    stored = {key: content for key, (content, _meta) in cut.server.objects.items()}
    index = json.loads(stored.pop(f"p/v1/cuts/{CUT_ID}/_index.json"))
    assert stored == {f"p/v1/cuts/{CUT_ID}/{CUT_MANIFEST}": cut.files[CUT_MANIFEST], **keys}
    assert [item["name"] for item in index["files"]] == [CUT_MANIFEST]
    assert index["segments"] == [
        {"sha256": entry["sha256"], "size": entry["size"]} for entry in cut.manifest["segments"]
    ]
    assert first["objects_written"] == len(keys) + 2
    again = cut.storage.publish_cut(CUT_ID)
    assert again["objects_written"] == 0 and again["index_sha256"] == first["index_sha256"]


def test_a_v1_cut_is_published_as_before(tmp_path, labels):
    labels[CONNECTOR] = "synthetic"
    server = FakeR2()
    storage = R2DatedDataStorage(tmp_path, _client(server), "p")
    directory = tmp_path / "cuts" / CUT_ID
    directory.mkdir(parents=True)
    source = {"connector_id": CONNECTOR, "licence_label": "synthetic"}
    (directory / CUT_MANIFEST).write_text(json.dumps({"sources": [source]}))
    (directory / "dated-rows.jsonl").write_bytes(b"{}\n")
    storage.publish_cut(CUT_ID)
    names = [CUT_MANIFEST, "dated-rows.jsonl", "_index.json"]
    assert sorted(server.objects) == sorted(f"p/v1/cuts/{CUT_ID}/{name}" for name in names)
    index = json.loads(server.objects[f"p/v1/cuts/{CUT_ID}/_index.json"][0])
    assert set(index) == {"cut_id", "files"}


@pytest.mark.parametrize(
    ("label", "declared"),
    [(LICENCE, "synthetic"), ("synthetic", LICENCE), ("synthetic", None)],
    ids=["cut", "connector", "unknown_connector"],
)
def test_a_licensed_cut_and_its_segments_stay_local(tmp_path, labels, label, declared):
    if declared is not None:
        labels[CONNECTOR] = declared
    cut = _published(tmp_path, label)
    assert cut.storage.publish_cut(CUT_ID) == {"skipped": "licensed_local_only"}
    assert cut.server.requests == []


def _missing(cut, path):
    path.unlink()


def _tampered(cut, path):
    data = path.read_bytes()
    path.chmod(0o600)
    path.write_bytes(b"[" + data[1:])


def _longer(cut, path):
    path.chmod(0o600)
    path.write_bytes(path.read_bytes() + b"\n")


def _linked(cut, path):
    path.rename(path.with_name("moved"))
    path.symlink_to("moved")


@pytest.mark.parametrize("damage", [_missing, _tampered, _longer, _linked])
def test_a_damaged_segment_publishes_nothing(cut, damage):
    damage(cut, cut.store.path(cut.manifest["segments"][-1]["sha256"]))
    with pytest.raises(R2StorageError, match="local segment"):
        cut.storage.publish_cut(CUT_ID)
    assert cut.server.requests == []


def test_an_oversized_segment_publishes_nothing(cut, monkeypatch):
    assert r2_storage.MAX_SEGMENT_BYTES == 64 * 1024 * 1024
    largest = max(entry["size"] for entry in cut.manifest["segments"])
    monkeypatch.setattr(r2_storage, "MAX_SEGMENT_BYTES", largest - 1)
    with pytest.raises(R2StorageError, match="larger than 64 MiB"):
        cut.storage.publish_cut(CUT_ID)
    assert cut.server.requests == []


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"sha256": "../../secret"}, "a segment sha256"),
        ({"size": True}, "a segment size"),
        ({"path": "segments/vendor.feed/2026-01/part-0000.jsonl"}, "a segment path"),
        ({"path": None}, "a segment path"),
    ],
)
def test_a_malformed_segment_entry_publishes_nothing(cut, change, why):
    cut.manifest["segments"][0] |= change
    cut.path.unlink()
    cut.path.write_text(json.dumps(cut.manifest))
    with pytest.raises(R2StorageError, match=why):
        cut.storage.publish_cut(CUT_ID)
    assert cut.server.requests == []
