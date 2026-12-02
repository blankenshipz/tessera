"""Platform storage job skeletons and the reconcile dry run (nothing scheduled)."""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3

import pytest
from fake_r2 import FakeS3
from platform_storage_fixture import platform_state, registry

from tessera_control import storage_jobs
from tessera_control.licensed_admission import LicensedAdmissionRefused, policy_digest
from tessera_control.storage_publish import StoragePublisher


def _publish(publisher, content: bytes, name: str, **over):
    options = {
        "sha256": hashlib.sha256(content).hexdigest(),
        "size": len(content),
        "project_id": "dated-data",
        "retention_class": "dated_record",
        "object_role": "raw",
        "logical_scope": "dated:test.source",
        "logical_name": name,
        "data_class": "public",
    }
    options.update(over)
    return publisher.publish(io.BytesIO(content), **options)


def test_reconcile_dry_run_lists_missing_size_mismatch_and_orphans(tmp_path):
    fake = FakeS3()
    state = platform_state(tmp_path)
    publisher = StoragePublisher(state, registry(state, fake))
    keep = _publish(publisher, b"kept object", "raw/a")
    gone = _publish(publisher, b"vanished object", "raw/b")
    short = _publish(publisher, b"resized object", "raw/c")
    backend = publisher.registry.for_ref(gone)
    key = lambda ref: backend.remote_key(  # noqa: E731
        ref.tenant_namespace, ref.project_namespace, ref.object_key
    )
    del fake.objects[key(gone)]
    content, meta = fake.objects[key(short)]
    fake.objects[key(short)] = (content[:3], meta)
    stray = backend.remote_key("a" * 64, "b" * 64, "c" * 64)
    fake.objects[stray] = (b"stray", {})
    fake.objects["garage/v1/not-ours.txt"] = (b"x", {})
    before = len(fake.requests)
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        report = storage_jobs.reconcile_dry_run(connection, publisher.registry, keep.profile_id)
    assert report.references == 3 and report.objects == 4
    assert report.missing == [gone.ref_id] and report.size_mismatch == [short.ref_id]
    assert sorted(report.orphans) == sorted(["c" * 64, "garage/v1/not-ours.txt"])
    assert {r.method for r in fake.requests[before:]} == {"GET"}  # listing only
    assert len(fake.objects) == 4 and publisher.get(gone.ref_id).state == "active"
    assert json.loads(json.dumps(report.to_json()))["dry_run"] is True


def test_reconcile_via_cli_exits_nonzero_when_not_clean(tmp_path, capsys):
    from tessera_control.cli import parser
    from tessera_control.storage_cli import run

    fake = FakeS3()
    state = platform_state(tmp_path)
    publisher = StoragePublisher(state, registry(state, fake))
    _publish(publisher, b"one", "raw/a")
    arguments = parser().parse_args(
        ["storage", "reconcile", "--state-dir", str(state), "--profile", "b2-private-primary"]
    )
    assert run(arguments, registry=registry(state, fake)) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    fake.objects.clear()
    assert run(arguments, registry=registry(state, fake)) == 1


def test_jobs_are_interfaces_and_nothing_is_scheduled():
    assert {"ScrubJob", "ReconcileJob"} <= set(vars(storage_jobs))
    source = storage_jobs.__file__
    text = open(source, encoding="utf-8").read()
    for word in ("sched", "Timer(", "asyncio.create_task", "threading", "cron"):
        assert word not in text.split('"""', 2)[2], word


def test_licence_cancel_plan_is_a_dry_run(tmp_path):
    state = platform_state(tmp_path)
    with sqlite3.connect(state / "tessera.sqlite3") as connection:
        with pytest.raises(LicensedAdmissionRefused, match="licence_policy_missing"):
            storage_jobs.licence_cancel_plan(connection, "vendor-x", "2026-11-27T00:00:00Z")
        policy = {"on_cancel": "delete", "licence_label": "vendor-x"}
        owner = connection.execute("SELECT id FROM principals LIMIT 1").fetchone()[0]
        connection.execute(
            "INSERT INTO storage_licence_policies (policy_id, licence_label, version, "
            "policy_json, policy_digest, status, org_id, created_at, created_by) VALUES "
            "(?,?,?,?,?,'approved','org_local','2026-11-27T00:00:00Z',?)",
            ("lpol_" + "0" * 32, "vendor-x", 1, json.dumps(policy), policy_digest(policy), owner),
        )
        plan = storage_jobs.licence_cancel_plan(connection, "vendor-x", "2026-11-27T00:00:00Z")
    assert plan["dry_run"] and plan["tombstone"] == [] and plan["on_cancel"] == "delete"
