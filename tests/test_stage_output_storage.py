"""Stage outputs placed on an ``artifact_large`` profile (Cloudflare R2 profile, local stand-in).

State comes from a real initialized state directory; a succeeded attempt with its manifest,
artifacts, index rows and recorded output labels is seeded directly (``_seed``). The backend
is the local S3 stand-in over a loopback socket: real HTTP, an independent SigV4 check."""

# ruff: noqa: F811
from __future__ import annotations

import argparse
import hashlib
import io
import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path

import pytest
from platform_storage_fixture import (
    R2_PLACEHOLDER_HOST,
    R2_PROFILE,
    r2_config,
    r2_profile,
    r2_state,
    standin_registry,
)
from s3_standin import Fault, s3_standin  # noqa: F401
from test_campaign_models_v2 import _spec2, _stage2

from tessera_control import stage_output_storage, storage_cli
from tessera_control.licensed_admission import (
    LicensedAdmissionRefused,
    admission_gate,
    policy_digest,
)
from tessera_control.stage_output_storage import (
    StageOutputRefused,
    fetch_stage_output,
    place_stage_outputs,
    report_failed,
    stage_output_admission,
    stage_output_status,
    stage_scope,
)
from tessera_control.storage_backends import parse_backends_document
from tessera_control.storage_publish import public_only_admission
from tessera_control.storage_refs import StorageRefError
from tessera_control.store import _connect, initialize_state

ORG, PROJECT = "org_local", "proj-a"
NOW = "2026-12-21T00:00:00.000000Z"


def _raw(state: Path) -> sqlite3.Connection:
    """Seeding connection: foreign keys off, as a migration-free fixture needs."""
    connection = sqlite3.connect(state / "tessera.sqlite3", isolation_level=None)
    connection.row_factory = sqlite3.Row
    return connection


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _seed(
    state: Path,
    outputs: dict[str, bytes],
    *,
    campaign: str = "camp-1",
    stage: str = "a",
    labels: list[str] | None = ("unlabelled",),  # type: ignore[assignment]
    org: str = ORG,
    project: str = PROJECT,
    status: str = "succeeded",
    spec_json: str | None = None,
    stored: dict[str, bytes] | None = None,
) -> dict[str, str]:
    """One stage attempt with its outputs indexed; returns ``{name: artifact id}``.
    ``stored`` overrides the bytes kept in ``artifacts.content`` (a corrupt local copy)."""
    connection = _raw(state)
    try:
        # The stage's default input is snapshot ``snapshot_1``. Since the cut-manifest reader
        # (schema 103) a snapshot input with no stored inventory reads as unknown lineage and
        # holds the output local, so store an empty, readable inventory for it.
        if (
            connection.execute("SELECT 1 FROM source_snapshots WHERE id='snapshot_1'").fetchone()
            is None
        ):
            principal = connection.execute("SELECT id FROM principals LIMIT 1").fetchone()[0]
            connection.execute(
                "INSERT INTO source_snapshots (id, project_id, digest, manifest_json, created_at, "
                "actor_principal_id) VALUES ('snapshot_1', ?, ?, ?, ?, ?)",
                (project, "b" * 64, json.dumps({"entries": []}), NOW, principal),
            )
        if connection.execute("SELECT 1 FROM campaigns WHERE id=?", (campaign,)).fetchone() is None:
            connection.execute(
                "INSERT INTO campaigns (id, org_id, project_id, spec_json, spec_digest, status, "
                "budget_cap_cents, revision, submitted_by_principal_id, created_at, updated_at) "
                "VALUES (?,?,?,?,?,'succeeded',10,1,'principal-x',?,?)",
                (
                    campaign,
                    org,
                    project,
                    spec_json or json.dumps(_spec2(_stage2(stage))),
                    "c" * 64,
                    NOW,
                    NOW,
                ),
            )
        connection.execute(
            "INSERT OR IGNORE INTO campaign_stages (campaign_id, stage_key, topo_index, status, "
            "output_data_class, revision, updated_at) "
            "VALUES (?,?,0,'succeeded','private_derived',1,?)",
            (campaign, stage, NOW),
        )
        attempt = "attempt_" + uuid.uuid4().hex
        number = connection.execute(
            "SELECT COUNT(*) FROM campaign_stage_attempts WHERE campaign_id=? AND stage_key=?",
            (campaign, stage),
        ).fetchone()[0]
        connection.execute(
            "INSERT INTO campaign_stage_attempts (id, campaign_id, stage_key, attempt, status, "
            "hold_cents, revision, created_at, updated_at) VALUES (?,?,?,?,?,0,1,?,?)",
            (attempt, campaign, stage, number + 1, status, NOW, NOW),
        )
        lease, manifest = "lease_" + uuid.uuid4().hex, "manifest_" + uuid.uuid4().hex
        entries, ids = [], {}
        for name, content in outputs.items():
            artifact = "artifact_" + uuid.uuid4().hex
            kept = (stored or {}).get(name, content)
            connection.execute(
                "INSERT INTO artifacts (id, project_id, task_id, grant_id, lease_id, "
                "worker_principal_id, epoch, operation_id, relative_path, sha256, size, content, "
                "created_at, status, classification, late) "
                "VALUES (?,?,'task-x','grant-x',?,'worker-x',1,?,?,?,?,?,?,'quarantined',"
                "'unclassified',0)",
                (
                    artifact,
                    project,
                    lease,
                    "0" * 32,
                    f"out/{name}.bin",
                    _sha(content),
                    len(content),
                    kept,
                    NOW,
                ),
            )
            entries.append(
                {
                    "id": artifact,
                    "relative_path": f"out/{name}.bin",
                    "sha256": _sha(content),
                    "size": len(content),
                }
            )
            ids[name] = artifact
        connection.execute(
            "INSERT INTO artifact_manifests (id, project_id, task_id, grant_id, lease_id, "
            "worker_principal_id, epoch, operation_id, plan_digest, artifacts_json, total_bytes, "
            "manifest_digest, created_at, status, classification, late) "
            "VALUES (?,?,'task-x','grant-x',?,'worker-x',1,?,?,?,?,?,?,'quarantined',"
            "'unclassified',0)",
            (
                manifest,
                project,
                lease,
                "0" * 32,
                "d" * 64,
                json.dumps(entries),
                sum(len(c) for c in outputs.values()),
                "e" * 64,
                NOW,
            ),
        )
        for index, (name, content) in enumerate(outputs.items()):
            connection.execute(
                "INSERT INTO campaign_stage_io (id, org_id, project_id, campaign_id, stage_key, "
                "attempt_id, direction, name, kind, sha256, size_bytes, manifest_id, path, "
                "data_class, created_at) "
                "VALUES (?,?,?,?,?,?,'output',?,'other',?,?,?,?,'private_derived',?)",
                (
                    "stageio_" + uuid.uuid4().hex,
                    org,
                    project,
                    campaign,
                    stage,
                    attempt,
                    name,
                    _sha(content),
                    len(content),
                    manifest,
                    f"out/{name}.bin",
                    f"2026-12-21T00:00:{index:02d}.{uuid.uuid4().int % 10**6:06d}Z",
                ),
            )
        if labels is not None:
            current = connection.execute(
                "SELECT labels_json FROM campaign_output_license_labels "
                "WHERE campaign_id=? AND stage_key=?",
                (campaign, stage),
            ).fetchone()
            if current is None:
                connection.execute(
                    "INSERT INTO campaign_output_license_labels VALUES (?,?,?,?,?,?)",
                    (campaign, stage, org, project, json.dumps(sorted(labels)), NOW),
                )
        return ids
    finally:
        connection.close()


def _add_label(state: Path, campaign: str, stage: str, label: str) -> None:
    connection = _raw(state)
    try:
        row = connection.execute(
            "SELECT labels_json FROM campaign_output_license_labels "
            "WHERE campaign_id=? AND stage_key=?",
            (campaign, stage),
        ).fetchone()
        merged = sorted(set(json.loads(row[0])) | {label})
        connection.execute(
            "UPDATE campaign_output_license_labels SET labels_json=? "
            "WHERE campaign_id=? AND stage_key=?",
            (json.dumps(merged), campaign, stage),
        )
    finally:
        connection.close()


def _refs(state: Path) -> list[dict]:
    connection = _raw(state)
    try:
        return [dict(r) for r in connection.execute("SELECT * FROM storage_object_refs")]
    finally:
        connection.close()


@pytest.fixture
def world(tmp_path, s3_standin):
    state = r2_state(tmp_path, s3_standin)
    return state, s3_standin, standin_registry(state, s3_standin)


def _place(world, **over):
    state, _standin, registry = world
    return place_stage_outputs(state, registry=registry, **over)


# -- configured or not ------------------------------------------------------------------------


def test_unconfigured_is_local_only_and_makes_no_request(tmp_path, s3_standin):
    bare = tmp_path / "bare"
    initialize_state(bare)
    _seed(bare, {"result": b"bytes"})
    assert place_stage_outputs(bare) == {
        "configured": False,
        "dry_run": False,
        "next_cursor": None,
        "outcomes": [],
    }
    state = r2_state(tmp_path, s3_standin, r2_config(placement={"dated_cut": R2_PROFILE}))
    _seed(state, {"result": b"bytes"})
    secrets = state / "storage-backend-secrets"
    for path in secrets.iterdir():
        path.unlink()  # no secret is read when unconfigured
    report = place_stage_outputs(state, registry=standin_registry(state, s3_standin))
    assert report["configured"] is False and report["outcomes"] == []
    assert s3_standin.requests == []
    assert stage_output_status(state)["outputs"][0]["status"] == "local_only"


# -- placement and readback ----------------------------------------------------------------------


def test_an_output_is_placed_by_digest_and_read_back_verified(world):
    state, standin, _registry = world
    content = b"stage output bytes" * 50
    ids = _seed(state, {"result": content}, campaign="camp-secret-name", stage="train-step")
    report = _place(world)
    [outcome] = report["outcomes"]
    assert outcome["outcome"] == "verified" and outcome["sha256"] == _sha(content)
    assert report["counts"] == {"verified": 1} and not report_failed(report)
    [ref] = _refs(state)
    assert ref["ref_id"] == outcome["ref_id"]
    assert (ref["state"], ref["verify_level"]) == ("active", "sha256")
    assert ref["retention_class"] == "artifact_large" and ref["object_role"] == "artifact"
    assert ref["artifact_id"] == ids["result"] and ref["data_class"] == "private_derived"
    assert ref["licence_label"] is None and ref["profile_id"] == R2_PROFILE
    assert ref["logical_scope"] == "stage-output:camp-secret-name:train-step"
    assert ref["logical_name"] == _sha(content) and ref["sha256"] == _sha(content)
    [key] = standin.keys()
    assert key.endswith("/" + ref["object_key"]) and key.startswith("garage/v1/")
    assert ref["object_key"] == hashlib.sha256(("artifact:" + ref["ref_id"]).encode()).hexdigest()
    assert standin.objects[key].body == content
    for seen in standin.requests:
        wire = seen.raw_path + "?" + seen.raw_query
        for private in ("camp-secret-name", "train-step", "result", "out/", ids["result"]):
            assert private not in wire
    methods = [seen.method for seen in standin.requests]
    assert methods == ["PUT", "HEAD", "GET"]  # create-only put, confirm, hashed readback
    put = standin.requests[0]
    assert put.headers["if-none-match"] == "*" and put.headers["x-amz-content-sha256"] == (
        _sha(content)
    )
    assert put.headers["x-amz-meta-tessera-sha256"] == _sha(content)
    assert "content-md5" in put.headers


def test_verify_head_skips_the_readback(world):
    state, standin, _ = world
    _seed(state, {"result": b"head only"})
    [outcome] = _place(world, verify="head")["outcomes"]
    assert outcome["outcome"] == "placed"
    assert [seen.method for seen in standin.requests] == ["PUT", "HEAD"]
    assert _refs(state)[0]["verify_level"] == "head"
    [again] = _place(world)["outcomes"]  # a later sha256 run reads the placed copy back only
    assert again["outcome"] == "verified" and again["ref_id"] == outcome["ref_id"]
    assert [seen.method for seen in standin.requests][2:] == ["GET"]


def test_a_second_run_sends_nothing_and_returns_the_same_reference(world):
    state, standin, _ = world
    _seed(state, {"result": b"once"})
    first = _place(world)
    sent = len(standin.requests)
    second = _place(world)
    assert second["outcomes"] == [] and len(standin.requests) == sent
    [status] = stage_output_status(state)["outputs"]
    assert status["status"] == "verified" and status["ref_id"] == first["outcomes"][0]["ref_id"]
    assert len(_refs(state)) == 1


def test_two_outputs_with_equal_bytes_share_one_reference(world):
    state, standin, _ = world
    _seed(state, {"left": b"same bytes", "right": b"same bytes"})
    outcomes = _place(world)["outcomes"]
    assert [o["outcome"] for o in outcomes] == ["verified", "already_placed"]
    assert outcomes[0]["ref_id"] == outcomes[1]["ref_id"]
    assert len(_refs(state)) == 1 and len(standin.keys()) == 1


# -- licensed outputs stay local (G1, G2, G3) ------------------------------------------------------


def test_a_licensed_recorded_label_is_held_local_with_zero_requests(world):
    state, standin, _ = world
    _seed(state, {"result": b"licensed"}, labels=["unlabelled", "vendor-x"])
    report = _place(world)
    [outcome] = report["outcomes"]
    assert outcome["outcome"] == "held_local"
    assert outcome["code"] == "stage_output_licensed_local_only" and outcome["ref_id"] is None
    assert standin.requests == [] and _refs(state) == [] and not report_failed(report)
    assert stage_output_status(state)["outputs"][0]["status"] == "held_local_licensed"


@pytest.mark.parametrize(
    "case", ["no_label_row", "unknown_lineage_label", "empty_label_row", "unreadable_spec"]
)
def test_unknown_lineage_and_a_missing_label_row_are_held_local(world, case):
    state, standin, _ = world
    options = {
        "no_label_row": {"labels": None},
        "unknown_lineage_label": {"labels": ["unknown-lineage"]},
        "empty_label_row": {"labels": []},
        "unreadable_spec": {"spec_json": '{"version": 2, "not": "a spec"}'},
    }[case]
    _seed(state, {"result": b"unclear lineage"}, **options)
    assert [o["outcome"] for o in _place(world)["outcomes"]] == ["held_local"]
    assert standin.requests == [] and _refs(state) == []


def test_a_licensed_input_through_lineage_is_held_local(world, monkeypatch):
    state, standin, _ = world
    _seed(state, {"result": b"derived from licensed input"})
    monkeypatch.setattr(
        "tessera_control.licensed_inputs.stage_licensed_labels",
        lambda *args, **kwargs: ["vendor-x"],
    )
    assert [o["outcome"] for o in _place(world)["outcomes"]] == ["held_local"]
    assert standin.requests == []


def test_a_label_added_between_classify_and_reserve_is_refused_by_the_gate(world, monkeypatch):
    state, standin, _ = world
    _seed(state, {"result": b"labelled late"})
    real = stage_output_storage.classify
    calls = []

    def first_clean_then_real(connection, **kwargs):
        calls.append(kwargs["stage_key"])
        if len(calls) == 1:
            result = real(connection, **kwargs)
            _add_label(state, "camp-1", "a", "vendor-x")  # an owner adds a label meanwhile
            return result
        return real(connection, **kwargs)

    monkeypatch.setattr(stage_output_storage, "classify", first_clean_then_real)
    [outcome] = _place(world)["outcomes"]
    assert len(calls) == 2  # G1, then G2 inside the reservation transaction
    assert outcome["outcome"] == "refused"
    assert outcome["code"] == "stage_output_licensed_local_only"
    assert _refs(state) == [] and standin.requests == []


def _request(**over) -> dict:
    request = {
        "data_class": "private_derived",
        "licence_label": None,
        "lock_mode": "none",
        "logical_name": "f" * 64,
        "logical_scope": "stage-output:camp-1:a",
        "profile_id": R2_PROFILE,
        "project_id": PROJECT,
        "retention_class": "artifact_large",
        "sha256": "f" * 64,
        "size": 1,
        "tenant_id": ORG,
    }
    request.update(over)
    return request


def test_the_gate_refuses_artifact_large_marked_licensed_or_labelled(world):
    state, _, _ = world
    gate = stage_output_admission(state)
    connection = _connect(state / "tessera.sqlite3")
    try:
        for over in (
            {"data_class": "licensed", "licence_label": "vendor-x"},
            {"data_class": "licensed"},
            {"licence_label": "vendor-x"},
        ):
            with pytest.raises(StageOutputRefused, match="stage_output_licensed_local_only"):
                gate(_request(**over), connection)
        with pytest.raises(StageOutputRefused, match="stage_output_scope_invalid"):
            gate(_request(logical_scope="dated:other"), connection)
        with pytest.raises(StageOutputRefused, match="stage_output_lineage_unknown"):
            gate(_request(), connection)  # no recorded output has this digest
    finally:
        connection.close()


def test_the_gate_refuses_a_shared_profile(world):
    state, _, _ = world
    config = parse_backends_document(
        json.dumps(
            r2_config(
                placement={"dated_cut": "r2-shared"},
                **{
                    R2_PROFILE: r2_profile(),
                    "r2-shared": r2_profile(bucket="shared-bucket", audience="shared"),
                },
            )
        )
    )
    gate = stage_output_admission(state, config)
    connection = _connect(state / "tessera.sqlite3")
    try:
        with pytest.raises(StageOutputRefused, match="stage_output_profile_not_private"):
            gate(_request(profile_id="r2-shared"), connection)
        with pytest.raises(StageOutputRefused, match="stage_output_profile_not_private"):
            gate(_request(profile_id="no-such-profile"), connection)
    finally:
        connection.close()


def test_the_default_and_licensed_gates_also_refuse_a_licensed_artifact_large(world):
    state, _, _ = world
    licensed = _request(data_class="licensed", licence_label="vendor-x")
    connection = _connect(state / "tessera.sqlite3")
    try:
        # the default gate refuses the class outright (F-14), before any licence check
        with pytest.raises(StorageRefError, match="stage_output_gate_required"):
            public_only_admission(licensed, connection)
        with pytest.raises(StorageRefError, match="stage_output_gate_required"):
            public_only_admission(_request(), connection)  # unlicensed-looking too
        with pytest.raises(LicensedAdmissionRefused):
            admission_gate(state)(licensed, connection)
        policy = {
            "licence_label": "vendor-x",
            "allowed_providers": ["cloudflare-r2"],
            "allowed_regions": ["auto"],
            "max_cloud_copies": 3,
            "on_cancel": "delete",
            "max_lock_days": 365,
        }
        owner = connection.execute("SELECT id FROM principals LIMIT 1").fetchone()[0]
        connection.execute(
            "INSERT INTO storage_licence_policies (policy_id, licence_label, version, "
            "policy_json, policy_digest, status, org_id, created_at, created_by) VALUES "
            "(?,?,1,?,?,'approved',?,?,?)",
            (
                "lpol_" + "1" * 32,
                "vendor-x",
                json.dumps(policy, sort_keys=True, separators=(",", ":")),
                policy_digest(policy),
                ORG,
                NOW,
                owner,
            ),
        )
        with pytest.raises(LicensedAdmissionRefused, match="data_class_not_allowed"):
            admission_gate(state)(licensed, connection)
    finally:
        connection.close()


# -- local bytes, backend failures, concurrency --------------------------------------------------


def test_local_bytes_that_do_not_match_the_index_are_not_uploaded(world):
    state, standin, _ = world
    _seed(state, {"result": b"indexed bytes"}, stored={"result": b"tampered bytes"})
    _seed(state, {"other": b"short"}, campaign="camp-2", stored={"other": b"shorter!"})
    report = _place(world)
    assert [o["outcome"] for o in report["outcomes"]] == ["local_corrupt", "local_corrupt"]
    assert report_failed(report) and standin.requests == [] and _refs(state) == []
    connection = _raw(state)
    connection.execute("DELETE FROM artifacts")
    connection.close()
    assert {o["outcome"] for o in _place(world)["outcomes"]} == {"local_missing"}


def test_a_corrupted_readback_marks_the_reference_degraded_and_reports_failure(world):
    state, standin, _ = world
    _seed(state, {"result": b"will read back corrupt"})
    standin.inject(Fault("GET", corrupt_body=True))
    report = _place(world)
    [outcome] = report["outcomes"]
    assert outcome["outcome"] == "readback_failed" and outcome["error_kind"] == "integrity"
    assert report_failed(report)
    [ref] = _refs(state)
    assert ref["state"] == "degraded" and ref["ref_id"] == outcome["ref_id"]
    assert stage_output_status(state)["outputs"][0]["status"] == "degraded"


def test_a_403_aborts_cleanly_and_the_next_run_places_it(world):
    state, standin, _ = world
    _seed(state, {"result": b"forbidden first"})
    standin.inject(Fault("PUT", status=403, code="AccessDenied"))
    report = _place(world)
    [outcome] = report["outcomes"]
    assert outcome["outcome"] == "failed" and outcome["error_kind"] == "client"
    assert outcome["s3_code"] == "AccessDenied" and report["stopped"] is None
    [aborted] = _refs(state)
    assert aborted["state"] == "aborted" and standin.keys() == []
    [again] = _place(world)["outcomes"]
    assert again["outcome"] == "verified" and again["ref_id"] != aborted["ref_id"]
    assert sorted(r["state"] for r in _refs(state)) == ["aborted", "active"]


def test_a_500_stops_the_run_for_the_profile(world):
    state, standin, _ = world
    _seed(state, {"one": b"first output", "two": b"second output"})
    standin.inject(Fault("PUT", status=500, code="InternalError"))
    report = _place(world)
    assert [o["outcome"] for o in report["outcomes"]] == ["failed"]
    assert report["stopped"] == {"profile_id": R2_PROFILE, "error_kind": "server"}
    assert report["not_attempted"] == 1 and report_failed(report)
    assert [seen.method for seen in standin.requests] == ["PUT", "HEAD"]  # one C7 check
    retry = _place(world, cursor=report["next_cursor"])
    assert [o["outcome"] for o in retry["outcomes"]] == ["verified", "verified"]


def test_a_concurrent_publish_reports_in_progress(world):
    state, standin, _ = world
    _seed(state, {"result": b"slow upload"})
    standin.inject(Fault("PUT", delay=1.5))
    results = {}
    first = threading.Thread(target=lambda: results.setdefault("first", _place(world)))
    first.start()
    deadline = time.monotonic() + 10
    while not any(seen.method == "PUT" for seen in standin.requests):
        assert time.monotonic() < deadline
        time.sleep(0.01)
    second = _place(world)
    first.join(timeout=20)
    assert [o["outcome"] for o in second["outcomes"]] == ["in_progress"]
    assert [o["outcome"] for o in results["first"]["outcomes"]] == ["verified"]
    assert len(_refs(state)) == 1


# -- tenancy and read back ---------------------------------------------------------------------


def test_discovery_and_fetch_are_scoped_to_the_organization_and_project(world):
    state, standin, registry = world
    mine, theirs = b"my project output", b"another tenant output"
    _seed(state, {"result": mine})
    _seed(state, {"result": theirs}, campaign="camp-other", org="org-other", project="proj-z")
    _seed(state, {"result": b"sibling project"}, campaign="camp-sib", project="proj-b")
    report = _place(world, project_id=PROJECT)
    assert [(o["campaign_id"], o["outcome"]) for o in report["outcomes"]] == [
        ("camp-1", "verified")
    ]
    assert [o["campaign_id"] for o in _place(world)["outcomes"]] == ["camp-sib"]
    other = _place(world, org_id="org-other")
    assert [(o["campaign_id"], o["project_id"]) for o in other["outcomes"]] == [
        ("camp-other", "proj-z")
    ]
    sink = io.BytesIO()
    assert fetch_stage_output(
        state, org_id=ORG, project_id=PROJECT, sha256=_sha(mine), sink=sink, registry=registry
    )["size"] == len(mine)
    assert sink.getvalue() == mine
    for org, project, digest in (
        ("org-other", PROJECT, _sha(mine)),
        (ORG, "proj-b", _sha(mine)),
        (ORG, PROJECT, _sha(theirs)),
    ):
        with pytest.raises(StorageRefError, match="stage_output_not_placed"):
            fetch_stage_output(
                state,
                org_id=org,
                project_id=project,
                sha256=digest,
                sink=io.BytesIO(),
                registry=registry,
            )


def test_fetch_by_digest_verifies_and_refuses_a_corrupt_object(world):
    state, standin, registry = world
    content = b"fetch me back" * 10
    _seed(state, {"result": content})
    _place(world)
    sink = io.BytesIO()
    fetched = fetch_stage_output(
        state, org_id=ORG, project_id=PROJECT, sha256=_sha(content), sink=sink, registry=registry
    )
    assert sink.getvalue() == content and fetched["verify_level"] == "sha256"
    [key] = standin.keys()
    standin.corrupt(key)
    with pytest.raises(Exception) as failed:
        fetch_stage_output(
            state,
            org_id=ORG,
            project_id=PROJECT,
            sha256=_sha(content),
            sink=io.BytesIO(),
            registry=registry,
        )
    assert getattr(failed.value, "kind", None) == "integrity"
    assert _refs(state)[0]["state"] == "degraded"


def test_long_scopes_are_hashed_into_the_column_limit():
    scope = stage_scope("c" * 200, "s" * 200)
    assert scope.startswith("stage-output:sha256:") and len(scope) <= 300
    assert stage_scope("camp", "stage") == "stage-output:camp:stage"


# -- CLI ------------------------------------------------------------------------------------------


def _cli(state: Path, *words: str, registry=None) -> int:
    parser = argparse.ArgumentParser()
    subcommands = parser.add_subparsers(dest="command")
    storage_cli.add_parser(subcommands)
    arguments = parser.parse_args(["storage", words[0], "--state-dir", str(state), *words[1:]])
    return storage_cli.run(arguments, registry=registry)


def test_cli_place_and_status_reports_and_exit_codes(tmp_path, s3_standin, capsys):
    from tessera_control.cli import main

    bare = tmp_path / "bare"
    initialize_state(bare)
    assert main(["storage", "place-stage-outputs", "--state-dir", str(bare)]) == 0
    assert json.loads(capsys.readouterr().out)["configured"] is False

    state = r2_state(tmp_path, s3_standin)
    registry = standin_registry(state, s3_standin)
    _seed(state, {"result": b"cli bytes"})
    assert _cli(state, "place-stage-outputs", "--dry-run", registry=registry) == 0
    dry = json.loads(capsys.readouterr().out)
    assert [o["outcome"] for o in dry["outcomes"]] == ["pending"] and s3_standin.requests == []
    assert _cli(state, "place-stage-outputs", registry=registry) == 0
    placed = json.loads(capsys.readouterr().out)
    assert placed["counts"] == {"verified": 1}
    assert _cli(state, "stage-outputs") == 0
    assert json.loads(capsys.readouterr().out)["outputs"][0]["status"] == "verified"
    _seed(state, {"bad": b"indexed"}, campaign="camp-bad", stored={"bad": b"changed"})
    assert _cli(state, "place-stage-outputs", registry=registry) == 1
    assert json.loads(capsys.readouterr().out)["counts"] == {"local_corrupt": 1}
    assert _cli(state, "place-stage-outputs", "--limit", "0", registry=registry) == 2


def test_reports_and_cli_output_carry_no_private_details(tmp_path, s3_standin, capsys):
    state = r2_state(tmp_path, s3_standin)
    registry = standin_registry(state, s3_standin)
    _seed(state, {"result": b"private details"})
    _seed(state, {"lic": b"licensed"}, campaign="camp-lic", labels=["vendor-x"])
    s3_standin.inject(Fault("GET", status=403, code="SignatureDoesNotMatch"))
    assert _cli(state, "place-stage-outputs", registry=registry) == 1
    _cli(state, "stage-outputs")
    output = capsys.readouterr()
    text = output.out + output.err
    [ref] = _refs(state)
    for private in (
        s3_standin.endpoint,
        s3_standin.bucket,
        s3_standin.access_key_id,
        s3_standin.secret,
        R2_PLACEHOLDER_HOST,
        ref["object_key"],
        ref["tenant_namespace"],
        "garage",
        *s3_standin.signatures_seen(),
    ):
        assert private not in text
    assert "SignatureDoesNotMatch" in text  # the closed-vocabulary code is reported


# -- fix pass 2 regressions (Fable F-03, F-06, F-09, F-14, F-16) ---------------------------------


def test_held_rows_ahead_of_placeable_ones_do_not_starve_them(world):
    state, standin, _ = world
    _seed(
        state,
        {f"held{i}": f"licensed {i}".encode() for i in range(3)},
        campaign="camp-lic",
        labels=["unlabelled", "vendor-x"],
    )
    _seed(state, {f"open{i}": f"open {i}".encode() for i in range(3)}, campaign="camp-open")
    connection = _raw(state)
    try:  # every held row is older than every placeable row (test-only reorder)
        triggers = connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='trigger' "
            "AND tbl_name='campaign_stage_io'"
        ).fetchall()
        for name, _sql in triggers:
            connection.execute(f'DROP TRIGGER "{name}"')
        connection.execute(
            "UPDATE campaign_stage_io SET created_at=replace(created_at, '2026-12-21', "
            "'2026-12-20') WHERE campaign_id='camp-lic'"
        )
        for _name, sql in triggers:
            connection.execute(sql)
    finally:
        connection.close()
    placed = 0
    for _run in range(3):
        report = _place(world, limit=1)  # no cursor: a timer job
        assert report["counts"].get("verified") == 1, report["counts"]
        assert report["held_local"] == 3 and report["scanned"] >= 4
        placed += 1
    assert placed == 3 and len(_refs(state)) == 3
    final = _place(world, limit=1)
    assert final["counts"] == {"held_local": 3} and final["next_cursor"] is None
    statuses = sorted(o["status"] for o in stage_output_status(state)["outputs"])
    assert statuses == ["held_local_licensed"] * 3 + ["verified"] * 3


def test_the_scan_is_capped_and_returns_a_cursor(world, monkeypatch):
    state, _, _ = world
    monkeypatch.setattr(stage_output_storage, "SCAN_FACTOR", 2)
    _seed(
        state,
        {f"held{i}": f"licensed {i}".encode() for i in range(3)},
        campaign="camp-lic",
        labels=["unlabelled", "vendor-x"],
    )
    report = _place(world, limit=1)
    assert report["scanned"] == 2 and report["next_cursor"] is not None
    rest = _place(world, limit=1, cursor=report["next_cursor"])
    assert rest["scanned"] == 1 and rest["next_cursor"] is None


def test_an_output_licensed_after_placement_is_flagged_not_verified_or_deleted(world):
    state, standin, registry = world
    _seed(state, {"result": b"later licensed"})
    first = _place(world)
    assert first["counts"] == {"verified": 1}
    [ref] = _refs(state)
    _add_label(state, "camp-1", "a", "vendor-x")
    [status] = stage_output_status(state)["outputs"]
    assert status["status"] == "placed_licensed_violation" and status["ref_id"] == ref["ref_id"]
    requests = len(standin.requests)
    again = _place(world)
    assert len(standin.requests) == requests  # the listing only reads the database
    assert "violations_truncated" not in again
    [violation] = [o for o in again["outcomes"] if o["outcome"] == "placed_licensed_violation"]
    assert violation["ref_id"] == ref["ref_id"]
    assert violation["code"] == "stage_output_licensed_local_only"
    assert report_failed(again)
    # reported, never deleted automatically: the reference and the object stay
    assert [r["state"] for r in _refs(state)] == ["active"] and standin.objects
    with pytest.raises(StorageRefError, match="stage_output_licensed_local_only"):
        fetch_stage_output(
            state,
            org_id=ORG,
            project_id=PROJECT,
            sha256=_sha(b"later licensed"),
            sink=io.BytesIO(),
            registry=registry,
        )


def _violations(report: dict) -> list[dict]:
    return [o for o in report["outcomes"] if o["outcome"] == "placed_licensed_violation"]


def test_every_placed_stage_is_classified_beyond_the_violation_cap(world, monkeypatch, capsys):
    state, standin, registry = world
    monkeypatch.setattr(stage_output_storage, "MAX_VIOLATIONS", 2)
    _seed(state, {f"old{i}": f"open {i}".encode() for i in range(3)}, campaign="camp-1")
    # the later index timestamps put stage b's row after the three unlicensed ones
    _seed(
        state,
        {**{f"pad{i}": f"pad {i}".encode() for i in range(3)}, "late": b"late"},
        campaign="camp-2",
        stage="b",
        stored={f"pad{i}": b"corrupt" for i in range(3)},
    )
    _place(world)
    assert len(_refs(state)) == 4
    clean = _place(world)
    assert _violations(clean) == [] and "violations_truncated" not in clean
    _add_label(state, "camp-2", "b", "vendor-x")
    before, requests = _refs(state), len(standin.requests)
    report = _place(world)
    [violation] = _violations(report)
    assert (violation["stage_key"], violation["sha256"]) == ("b", _sha(b"late"))
    assert report_failed(report) and "violations_truncated" not in report
    assert _cli(state, "place-stage-outputs", registry=registry) == 1
    assert json.loads(capsys.readouterr().out)["counts"]["placed_licensed_violation"] == 1
    # read only: no request, no reference changed, and the copy is still refused
    assert len(standin.requests) == requests and _refs(state) == before


def test_nothing_licensed_reports_no_violation_and_exits_zero(world, monkeypatch, capsys):
    state, _, registry = world
    monkeypatch.setattr(stage_output_storage, "MAX_VIOLATIONS", 2)
    _seed(state, {f"open{i}": f"open {i}".encode() for i in range(3)})
    assert _cli(state, "place-stage-outputs", registry=registry) == 0
    capsys.readouterr()
    assert _cli(state, "place-stage-outputs", registry=registry) == 0
    report = json.loads(capsys.readouterr().out)
    assert _violations(report) == [] and "violations_truncated" not in report


@pytest.mark.parametrize("stages", [1, 2])
def test_reported_violations_are_capped_and_marked_truncated(world, monkeypatch, stages):
    """One licensed stage with three outputs, or two where the first alone fills the cap."""
    state, _, _ = world
    monkeypatch.setattr(stage_output_storage, "MAX_VIOLATIONS", 2)
    outputs = {f"o{i}": f"later licensed {i}".encode() for i in range(3)}
    if stages == 1:
        _seed(state, outputs)
    else:
        _seed(state, {n: outputs[n] for n in ("o0", "o1")})
        _seed(state, {"o2": outputs["o2"]}, campaign="camp-2")
    _place(world)
    for index in range(stages):
        _add_label(state, f"camp-{index + 1}", "a", "vendor-x")
    report = _place(world)
    assert len(_violations(report)) == 2 and report["violations_truncated"] is True
    assert report_failed(report)


def test_status_on_a_fresh_state_dir_reports_nothing_and_creates_nothing(tmp_path, capsys):
    fresh = tmp_path / "fresh"
    fresh.mkdir(mode=0o700)
    assert stage_output_status(fresh) == {"outputs": [], "truncated": False}
    with pytest.raises(StorageRefError, match="stage_output_not_placed"):
        fetch_stage_output(
            fresh, org_id=ORG, project_id=PROJECT, sha256="a" * 64, sink=io.BytesIO()
        )
    assert _cli(fresh, "stage-outputs") == 0
    assert json.loads(capsys.readouterr().out) == {"outputs": [], "truncated": False}
    assert list(fresh.iterdir()) == []


def test_the_publisher_refuses_artifact_large_without_the_stage_output_gate(world):
    from tessera_control.storage_publish import StoragePublisher

    state, standin, registry = world
    content = b"not through the gate"
    publisher = StoragePublisher(state, registry)  # default admission
    with pytest.raises(StorageRefError, match="stage_output_gate_required"):
        publisher.publish(
            io.BytesIO(content),
            sha256=_sha(content),
            size=len(content),
            project_id=PROJECT,
            retention_class="artifact_large",
            object_role="artifact",
            logical_scope="stage-output:camp-1:a",
            logical_name=_sha(content),
            data_class="private_derived",
            profile_id=R2_PROFILE,
        )
    assert standin.requests == [] and _refs(state) == []


def test_a_busy_database_stops_the_run_with_a_report(world, monkeypatch):
    state, standin, _ = world
    _seed(state, {"result": b"busy"})

    def busy(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(stage_output_storage, "classify", busy)
    report = _place(world)
    assert report["stopped"] == {"profile_id": R2_PROFILE, "error_kind": "busy"}
    assert standin.requests == []
