"""Platform storage hardening: licensed classification from the declared label (F1), the
atomic gate and reservation (F2), idempotent publish and stale uploads (F7), one error
classifier (F8), releasing ``held`` after a verified restore (F9), revoking a licence policy
(F10) and import order (F11). Fakes only: FakeS3 behind httpx.MockTransport, no network."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
from fake_r2 import S3_REGION, FakeS3
from platform_storage_fixture import backends_config, platform_state, profile, registry

from tessera_control import recovery, research_data_commands
from tessera_control.connector_kit import RawPayload
from tessera_control.dated_rows import NewObservation
from tessera_control.licensed_admission import (
    LicensedAdmissionRefused,
    admission_gate,
    policy_digest,
)
from tessera_control.platform_artifacts_storage import (
    PlatformArtifactsSettings,
    PlatformArtifactsStorageProvider,
)
from tessera_control.s3_compatible import S3BackendError, classify_backend_error
from tessera_control.storage_jobs import licence_cancel_plan
from tessera_control.storage_providers import StorageUnavailable
from tessera_control.storage_publish import StoragePublisher
from tessera_control.storage_refs import StorageRefError, verify_remote_references
from tessera_control.store import _connect

ROOT = Path(__file__).resolve().parents[1]
CID = "local.files"
MIB = 1024 * 1024
POLICY = {
    "licence_label": "vendor-x",
    "allowed_providers": ["backblaze-b2"],
    "allowed_regions": [S3_REGION],
    "max_cloud_copies": 1,
    "on_cancel": "delete",
    "max_lock_days": 365,
}


def _db(state):
    return _connect(state / "tessera.sqlite3")


def _approve_policy(state, policy=POLICY, version=1, status="approved"):
    connection = _db(state)
    try:
        owner = connection.execute("SELECT id FROM principals LIMIT 1").fetchone()[0]
        connection.execute(
            "INSERT INTO storage_licence_policies (policy_id, licence_label, version, "
            "policy_json, policy_digest, status, org_id, created_at, created_by) VALUES "
            "(?,?,?,?,?,?,'org_local','2026-11-27T00:00:00Z',?)",
            (
                "lpol_" + f"{version:032x}",
                policy["licence_label"],
                version,
                json.dumps(policy, sort_keys=True, separators=(",", ":")),
                policy_digest(policy),
                status,
                owner,
            ),
        )
    finally:
        connection.close()


def _refs(state):
    connection = _db(state)
    try:
        return [dict(r) for r in connection.execute("SELECT * FROM storage_object_refs")]
    finally:
        connection.close()


def _storage(tmp_path, fake, *, declared="unlabelled", config=None, admission=None, **settings):
    state = platform_state(tmp_path, config)
    options = {} if admission is None else {"admission": admission}
    storage = PlatformArtifactsStorageProvider.open(
        data_root=tmp_path / "data",
        settings=PlatformArtifactsSettings(**settings),
        secrets={},
        state_dir=state,
        registry=registry(state, fake),
        licence_label_of=lambda cid: declared,
        **options,
    )
    return state, storage


def _ingest(storage, values):
    log = storage.log(CID)
    for value in values:
        known = f"2026-01-{int(value) + 2:02d}T00:00:00Z"
        log.append(
            [
                NewObservation(
                    entity="e1",
                    field="close",
                    event_time="2026-01-02T21:00:00Z",
                    known_at=known,
                    source=CID,
                    payload_sha256="a" * 64,
                    value=value,
                )
            ],
            recorded_at=known,
        )
    custody = storage.custody(CID)
    for value in values:
        custody.keep(
            RawPayload(f"file:{value}", f"raw {value}".encode(), "2026-01-03T00:00:00Z"), CID
        )


# -- F1: classification comes from the connector's declared licence label ----------------------


def test_a_licensed_connectors_journals_and_log_are_placed_licensed_through_the_gate(tmp_path):
    fake = FakeS3()
    seen = []
    state = platform_state(tmp_path)
    _approve_policy(state)
    real_gate = admission_gate(state)

    def gate(request, connection):
        seen.append(request)
        return real_gate(request, connection)

    storage = PlatformArtifactsStorageProvider.open(
        data_root=tmp_path / "data",
        settings=PlatformArtifactsSettings(licensed_connectors={CID: "vendor-x"}),
        secrets={},
        state_dir=state,
        registry=registry(state, fake),
        admission=gate,
        licence_label_of=lambda cid: "vendor-x",
    )
    _ingest(storage, [1.0, 2.0])
    assert storage.sync_connector(CID)["objects_written"] == 4
    rows = _refs(state)
    assert {r["object_role"] for r in rows} == {"raw", "journal_segment", "log_segment"}
    assert {(r["retention_class"], r["data_class"], r["licence_label"]) for r in rows} == {
        ("dated_licensed", "licensed", "vendor-x")
    }
    assert all(r["licence_policy_digest"] == policy_digest(POLICY) for r in rows)
    assert len(seen) == 4 and all(s["licence_label"] == "vendor-x" for s in seen)
    assert not any(r["data_class"] == "public" for r in rows)


def test_a_declared_licence_that_is_not_configured_is_refused_before_any_byte(tmp_path):
    fake = FakeS3()
    state, storage = _storage(tmp_path, fake, declared="fred-terms-per-series")
    _ingest(storage, [1.0])
    with pytest.raises(StorageUnavailable, match="licensed_connector_not_configured"):
        storage.sync_connector(CID)
    assert fake.keys() == [] and _refs(state) == [] and fake.requests == []


def test_a_configured_label_must_match_the_declared_one(tmp_path):
    fake = FakeS3()
    state, storage = _storage(
        tmp_path, fake, declared="vendor-y", licensed_connectors={CID: "vendor-x"}
    )
    _ingest(storage, [1.0])
    with pytest.raises(StorageUnavailable, match="licence_label_mismatch"):
        storage.sync_connector(CID)
    assert fake.keys() == [] and _refs(state) == []


def test_an_unknown_connector_cannot_be_classified_and_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(research_data_commands, "BUILTIN_CONNECTORS", {})
    monkeypatch.setattr(research_data_commands, "discover_connectors", lambda: [])
    fake = FakeS3()
    state = platform_state(tmp_path)
    storage = PlatformArtifactsStorageProvider.open(
        data_root=tmp_path / "data",
        settings=None,
        secrets={},
        state_dir=state,
        registry=registry(state, fake),
    )
    _ingest(storage, [1.0])
    with pytest.raises(StorageUnavailable, match="licensed_connector_unknown"):
        storage.sync_connector(CID)
    assert fake.keys() == []


def test_the_gate_runs_for_unlicensed_placements_too(tmp_path):
    fake = FakeS3()
    seen = []

    def gate(request, connection):
        seen.append((request["retention_class"], request["data_class"]))
        assert connection.in_transaction  # inside the reservation transaction
        return {"licence_policy_digest": None}

    _state, storage = _storage(tmp_path, fake, admission=gate)
    _ingest(storage, [1.0])
    assert storage.sync_connector(CID)["objects_written"] == 3
    assert seen == [("dated_record", "public")] * 3


def test_a_cut_drawing_on_an_unconfigured_licensed_source_is_refused(tmp_path):
    fake = FakeS3()
    state, storage = _storage(tmp_path, fake)
    cut_id = "dreq_" + "2" * 32
    directory = storage.cut_directory(cut_id)
    directory.mkdir(parents=True)
    (directory / "dated-rows.jsonl").write_bytes(b'{"row": 1}\n')
    sources = [{"connector_id": "vendor.feed", "licence_label": "vendor-x"}]
    (directory / "dated-rows.json").write_text(json.dumps({"sources": sources}))
    with pytest.raises(StorageUnavailable, match="licensed_connector_not_configured"):
        storage.publish_cut(cut_id)
    assert fake.keys() == [] and _refs(state) == []


# -- F2: the policy and copy-count check and the reservation are one transaction ---------------


def test_two_concurrent_publishes_cannot_both_pass_max_cloud_copies(tmp_path):
    fake = FakeS3()
    config = backends_config(
        **{"b2-a": profile(), "b2-b": profile(prefix="replica")},
    )
    state = platform_state(tmp_path, config)
    _approve_policy(state)
    real_gate = admission_gate(state)
    inside, release = threading.Event(), threading.Event()
    order: list[str] = []

    def gate(request, connection):
        order.append("enter " + request["profile_id"])
        if request["profile_id"] == "b2-a":
            inside.set()
            release.wait(5)
        try:
            return real_gate(request, connection)
        finally:
            order.append("leave " + request["profile_id"])

    content = b"licensed bytes, one copy only"
    outcomes: dict[str, object] = {}

    def publish(profile_id):
        publisher = StoragePublisher(state, registry(state, fake), admission=gate)
        try:
            outcomes[profile_id] = publisher.publish(
                io.BytesIO(content),
                sha256=hashlib.sha256(content).hexdigest(),
                size=len(content),
                project_id="dated-data",
                retention_class="dated_licensed",
                object_role="raw",
                logical_scope="dated:vendor.x",
                logical_name="raw/one",
                data_class="licensed",
                licence_label="vendor-x",
                profile_id=profile_id,
            )
        except Exception as error:  # noqa: BLE001 - recorded for the assertion
            outcomes[profile_id] = error

    first = threading.Thread(target=publish, args=("b2-a",))
    first.start()
    assert inside.wait(5)
    second = threading.Thread(target=publish, args=("b2-b",))
    second.start()
    time.sleep(0.3)  # the second publish is now waiting on the write lock, not in the gate
    assert order == ["enter b2-a"]
    release.set()
    first.join(10)
    second.join(10)
    assert order == ["enter b2-a", "leave b2-a", "enter b2-b", "leave b2-b"]
    assert outcomes["b2-a"].state == "active"
    assert isinstance(outcomes["b2-b"], LicensedAdmissionRefused)
    assert outcomes["b2-b"].code == "cloud_copies_exceeded"
    assert len([r for r in _refs(state) if r["licence_label"] == "vendor-x"]) == 1


# -- F7: idempotent publish; uncertain uploads time out -------------------------------------------


def _publish(publisher, content, **over):
    options = {
        "sha256": hashlib.sha256(content).hexdigest(),
        "size": len(content),
        "project_id": "dated-data",
        "retention_class": "dated_record",
        "object_role": "raw",
        "logical_scope": "dated:test.source",
        "logical_name": "raw/one",
        "data_class": "public",
    }
    options.update(over)
    return publisher.publish(io.BytesIO(content), **options)


def test_publishing_the_same_object_twice_returns_the_first_reference(tmp_path):
    fake = FakeS3()
    state = platform_state(tmp_path)
    publisher = StoragePublisher(state, registry(state, fake))
    first = _publish(publisher, b"same object")
    sent = len(fake.requests)
    again = _publish(publisher, b"same object")
    assert again.ref_id == first.ref_id and len(fake.requests) == sent
    assert len(_refs(state)) == 1


def test_an_open_upload_refuses_a_duplicate_until_stale_then_is_settled(tmp_path):
    fake = FakeS3(fail_with=503, fail_on="POST?uploadId")  # the complete call drops
    state = platform_state(tmp_path)
    publisher = StoragePublisher(state, registry(state, fake))
    content = os.urandom(6 * MIB)
    with pytest.raises(S3BackendError, match="HTTP 503"):
        _publish(publisher, content)
    [open_upload] = publisher.uploads("open")
    with pytest.raises(StorageRefError, match="storage_publish_in_progress"):
        _publish(publisher, content)
    fake.fail_with = None
    impatient = StoragePublisher(state, registry(state, fake), stale_upload_seconds=0)
    ref = _publish(impatient, content)  # settles the stale upload, then publishes afresh
    assert ref.state == "active" and ref.ref_id != open_upload["ref_id"]
    [expired] = impatient.uploads("expired")
    assert expired["upload_id"] == open_upload["upload_id"]
    assert impatient.get(open_upload["ref_id"]).state == "aborted" and fake.uploads == {}


def test_settle_activates_an_upload_whose_object_did_complete(tmp_path):
    fake = FakeS3()
    state = platform_state(tmp_path)
    reg = registry(state, fake)
    publisher = StoragePublisher(state, reg, stale_upload_seconds=0)
    content = b"completed but unrecorded"
    real_finish = publisher._finish
    calls = []

    def lost_finish(ref_id, upload_id, *, ok, upload_state=None):
        calls.append(ok)
        if len(calls) == 1:
            raise RuntimeError("process died before the commit")
        return real_finish(ref_id, upload_id, ok=ok, upload_state=upload_state)

    publisher._finish = lost_finish
    with pytest.raises(RuntimeError):
        _publish(publisher, content)
    publisher._finish = real_finish
    # the object is on the backend, the rows still say publishing/open: an uncertain state
    [upload] = publisher.uploads("open")
    assert publisher.settle_stale_uploads() == [
        {"upload_id": upload["upload_id"], "outcome": "completed"}
    ]
    assert publisher.get(upload["ref_id"]).state == "active"


# -- F8: one classifier; a 4xx is never resumable --------------------------------------------------


@pytest.mark.parametrize(
    ("why", "status", "kind", "retryable"),
    [
        ("HTTP 503", 503, "server", True),
        ("HTTP 500", 500, "server", True),
        ("HTTP 429", 429, "server", True),
        ("HTTP 403", 403, "client", False),
        ("HTTP 403 (SignatureDoesNotMatch)", 403, "client", False),
        ("HTTP 503 (SlowDown)", 503, "server", True),
        ("HTTP 400", 400, "client", False),
        ("HTTP 404", 404, "not_found", False),
        ("transport error (ConnectError)", None, "transport", True),
        ("sha256 mismatch", None, "integrity", False),
        ("size mismatch", None, "integrity", False),
        ("object lock still holds", None, "lock", False),
    ],
)
def test_backend_errors_are_classified_in_one_place(why, status, kind, retryable):
    assert classify_backend_error(why, status) == kind
    error = S3BackendError("p", "op", "k" * 64, why, status=status)
    assert error.kind == kind and error.retryable is retryable


def test_a_client_error_aborts_the_upload_instead_of_leaving_it_open(tmp_path):
    fake = FakeS3(fail_with=403, fail_on="POST?uploadId")
    state = platform_state(tmp_path)
    publisher = StoragePublisher(state, registry(state, fake))
    with pytest.raises(S3BackendError, match="HTTP 403"):
        _publish(publisher, os.urandom(6 * MIB))
    assert publisher.uploads("open") == [] and len(publisher.uploads("aborted")) == 1
    assert fake.uploads == {}


# -- C7: a publish is confirmed by size *and* the recorded sha256 (F-C) ---------------------------


def test_a_head_with_the_right_size_and_wrong_sha256_does_not_confirm_a_publish(tmp_path):
    from tessera_control.storage_refs import ObjectHead

    fake = FakeS3()
    state = platform_state(tmp_path)
    reg = registry(state, fake)
    backend = reg.backend("b2-private-primary")
    real_head = backend.head_ref
    lied: list[str] = []

    def wrong_digest(ref):
        head = real_head(ref)
        lied.append(ref.ref_id)
        return ObjectHead(head.size, "0" * 64, head.lock_mode, head.retain_until)

    backend.head_ref = wrong_digest
    publisher = StoragePublisher(state, reg)
    with pytest.raises(StorageRefError, match="storage_publish_unconfirmed"):
        _publish(publisher, b"size matches, digest does not")
    [ref] = _refs(state)
    assert lied == [ref["ref_id"]] and ref["state"] == "aborted"
    assert publisher.uploads("aborted") and publisher.uploads("completed") == []


def test_settle_needs_the_recorded_sha256_to_activate(tmp_path):
    fake = FakeS3()
    state = platform_state(tmp_path)
    publisher = StoragePublisher(state, registry(state, fake), stale_upload_seconds=0)
    content = b"completed but its digest metadata is wrong"
    real_finish = publisher._finish

    def lost_finish(ref_id, upload_id, *, ok, upload_state=None):
        if ok:
            raise RuntimeError("process died before the commit")
        return real_finish(ref_id, upload_id, ok=ok, upload_state=upload_state)

    publisher._finish = lost_finish
    with pytest.raises(RuntimeError):
        _publish(publisher, content)
    publisher._finish = real_finish
    [upload] = publisher.uploads("open")
    [key] = fake.keys()
    body, meta = fake.objects[key]
    fake.objects[key] = (body, {**meta, "x-amz-meta-tessera-sha256": "0" * 64})
    assert publisher.settle_stale_uploads() == [
        {"upload_id": upload["upload_id"], "outcome": "expired"}
    ]
    assert publisher.get(upload["ref_id"]).state == "aborted"


def test_a_lost_put_response_is_finished_not_orphaned(tmp_path):
    from platform_storage_fixture import R2_PROFILE, r2_state, standin_registry
    from s3_standin import Fault, S3StandIn

    with S3StandIn() as standin:
        state = r2_state(tmp_path, standin)
        publisher = StoragePublisher(state, standin_registry(state, standin))
        content = b"written, but the reply never came back"
        standin.inject(Fault("PUT", lose_response=True))
        ref = _publish(publisher, content, profile_id=R2_PROFILE)
        assert ref.state == "active" and ref.verify_level == "head"
        assert publisher.uploads("completed") and publisher.uploads("aborted") == []
        assert [obj.body for obj in standin.objects.values()] == [content]
        # A dropped request (nothing written) is still aborted, never activated.
        standin.inject(Fault("PUT", drop_connection=True))
        with pytest.raises(S3BackendError) as dropped:
            _publish(publisher, b"never written", profile_id=R2_PROFILE)
        assert dropped.value.kind == "transport"
        assert len(publisher.uploads("aborted")) == 1 and len(standin.objects) == 1


# -- F9: held references are released after a verified restore -----------------------------------


def test_held_references_are_released_only_when_every_one_verified(tmp_path):
    fake = FakeS3()
    state = platform_state(tmp_path)
    publisher = StoragePublisher(state, registry(state, fake))
    first = _publish(publisher, b"first object")
    second = _publish(publisher, b"second object", logical_name="raw/two")
    recovery.backup_state(state, tmp_path / "backup")
    restored = tmp_path / "restored"
    recovery.restore_state(tmp_path / "backup", restored)
    assert {r["held"] for r in _refs(restored)} == {1}
    key = f"garage/v1/{second.tenant_namespace}/{second.project_namespace}/{second.object_key}"
    good = fake.objects[key]
    fake.corrupt(key, b"tampered byte")
    connection = _db(restored)
    try:
        report = verify_remote_references(connection, registry(state, fake), release_held=True)
        assert not report.ok and report.released == 0
        assert {r["held"] for r in _refs(restored)} == {1}
        fake.objects[key] = good
        report = verify_remote_references(connection, registry(state, fake), release_held=True)
        assert report.ok and report.released == 2
        with pytest.raises(ValueError, match="sha256"):
            verify_remote_references(
                connection, registry(state, fake), level="head", release_held=True
            )
    finally:
        connection.close()
    assert {r["held"] for r in _refs(restored)} == {0}
    assert first.ref_id in report.passed


def test_verify_refs_cli_releases_held(tmp_path, capsys):
    from tessera_control.cli import parser
    from tessera_control.storage_cli import run

    fake = FakeS3()
    state = platform_state(tmp_path)
    _publish(StoragePublisher(state, registry(state, fake)), b"cli object")
    connection = _db(state)
    connection.execute("UPDATE storage_object_refs SET held=1")
    connection.close()
    arguments = parser().parse_args(
        ["storage", "verify-refs", "--state-dir", str(state), "--release-held"]
    )
    assert run(arguments, registry=registry(state, fake)) == 0
    assert json.loads(capsys.readouterr().out)["released"] == 1
    assert {r["held"] for r in _refs(state)} == {0}


# -- F10: the owner revokes an approved policy (route, MCP tool, CLI) -----------------------------


def test_only_the_owner_revokes_and_licensed_placements_stop(tmp_path):
    from test_licensed_admission import POLICY as API_POLICY
    from test_licensed_admission import _agent, _decide, _post, _world

    env, client, owner = _world(tmp_path)
    proposer = _agent(env, ["data:read", "data:propose"], "proposer")
    row = _post(client, "/data/licence-policies", API_POLICY, proposer, "p1").json()
    assert _decide(client, row, "revoke", owner, "r0").json()["code"] == (
        "licence_policy_not_active"
    )
    _decide(client, row, "approve", owner, "a1")
    assert _decide(client, row, "revoke", proposer, "r1").status_code == 403
    revoked = _decide(client, row, "revoke", owner, "r2")
    assert revoked.status_code == 200, revoked.text
    body = revoked.json()
    assert body["status"] == "revoked" and body["on_cancel"] == "delete" and body["revoked_by"]
    connection = _db(env.state)
    try:
        request = {
            "retention_class": "dated_licensed",
            "data_class": "licensed",
            "licence_label": "vendor-x",
            "profile_id": "b2-private-primary",
            "sha256": "a" * 64,
        }
        from platform_storage_fixture import write_backends

        write_backends(env.state)
        with pytest.raises(LicensedAdmissionRefused, match="licence_policy_revoked"):
            admission_gate(env.state)(request, connection)
        plan = licence_cancel_plan(connection, "vendor-x", "2026-11-27T00:00:00Z")
        assert plan["policy_status"] == "revoked" and plan["on_cancel"] == "delete"
    finally:
        connection.close()


def test_the_revoke_mcp_tool_exists_only_on_an_owner_operator_server(tmp_path):
    from test_licensed_admission import _world

    from tessera_control.api import create_app
    from tessera_mcp.client import ControlClient
    from tessera_mcp.config import Config
    from tessera_mcp.data_tools import DATA_TOOL_SCOPES, OWNER_DATA_TOOLS
    from tessera_mcp.server import create_server

    env, _client, _owner = _world(tmp_path)
    reference = tmp_path / "owner.token"
    reference.write_text("synthetic-mcp-token-" + "x" * 30)
    reference.chmod(0o600)
    control = ControlClient(
        Config("http://127.0.0.1:8765", reference, env.project["id"], "planner.local"),
        httpx.ASGITransport(app=create_app(env.state)),
    )
    agent = create_server(control, data_actions=frozenset(DATA_TOOL_SCOPES.values()))
    assert "tessera_revoke_licence_policy" not in {t.name for t in asyncio.run(agent.list_tools())}
    assert not set(OWNER_DATA_TOOLS) & set(DATA_TOOL_SCOPES)
    operator = create_server(control, licence_policy_revoke_tool=True)
    names = {t.name for t in asyncio.run(operator.list_tools())}
    assert "tessera_revoke_licence_policy" in names


def test_the_owner_cli_builds_the_revoke_call():
    from tessera_control.cli import parser
    from tessera_control.research_owner_cli import _call

    policy_id = "lpol_" + "1" * 32
    arguments = parser().parse_args(
        [
            "data",
            "revoke-licence-policy",
            policy_id,
            "--expected-policy-digest",
            "b" * 64,
            "--owner-header",
            "/tmp/owner.header",
            "--rationale",
            "licence ended",
        ]
    )
    method, path, body, decision = _call(arguments)
    assert (method, path, decision) == ("POST", f"/data/licence-policies/{policy_id}/revoke", True)
    assert body == {"expected_policy_digest": "b" * 64, "rationale": "licence ended"}


# -- F11: importing the provider module first works ------------------------------------------


@pytest.mark.parametrize(
    "module",
    [
        "tessera_control.platform_artifacts_storage",
        "tessera_control.storage_providers",
        "tessera_control.storage_publish",
        "tessera_control.licensed_admission",
        "tessera_control.s3_errors",
        "tessera_control.stage_output_storage",
        "tessera_control.storage_preflight",
    ],
)
def test_platform_storage_modules_import_first_in_a_fresh_interpreter(module):
    code = (
        f"import {module}\n"
        "from tessera_control.storage_providers import discover_storage_providers\n"
        "print(sorted(p.provider_id for p in discover_storage_providers()))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "platform.artifacts" in result.stdout
