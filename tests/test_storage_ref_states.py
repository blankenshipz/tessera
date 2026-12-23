"""Reference states: what may degrade, tombstone and restore a reference, what a HEAD pass
keeps, and the read-only audit of a research-data provider's remote copies."""

# ruff: noqa: F811
from __future__ import annotations

import argparse
import hashlib
import io
import json
from dataclasses import dataclass, replace
from types import SimpleNamespace

import pytest
from platform_storage_fixture import R2_PROFILE, r2_state, standin_registry
from s3_standin import Fault, s3_standin  # noqa: F401
from test_stage_output_storage import _add_label, _raw, _refs, _seed

from tessera_control import (
    platform_artifacts_storage,
    storage_cli,
    storage_providers,
    storage_publish,
)
from tessera_control.dated_data_store import LocalDatedDataStorage
from tessera_control.dated_rows import CUT_MANIFEST
from tessera_control.licensed_admission import LicensedAdmissionRefused, admission_gate
from tessera_control.project_artifacts import ProjectArtifactStorageError
from tessera_control.research_data_config import write_private
from tessera_control.stage_output_storage import place_stage_outputs
from tessera_control.storage_jobs import replica_audit, reverify_degraded
from tessera_control.storage_publish import PublishInProgress, StoragePublisher
from tessera_control.storage_refs import StorageRefError, verify_remote_references
from tessera_control.store import _connect

CONTENT = b"reference bytes " * 8
HASHED_AT = "2026-01-02T03:04:05Z"


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


@pytest.fixture
def world(tmp_path, s3_standin):
    state = r2_state(tmp_path, s3_standin)
    registry = standin_registry(state, s3_standin)
    return state, s3_standin, registry, StoragePublisher(state, registry)


def _publish(publisher, content: bytes = CONTENT):
    return publisher.publish(
        io.BytesIO(content),
        sha256=_sha(content),
        size=len(content),
        project_id="proj-a",
        retention_class="dated_record",
        object_role="raw",
        logical_scope="scope",
        logical_name="name",
        data_class="private_derived",
        profile_id=R2_PROFILE,
    )


def _set(db_path, **values) -> None:
    connection = _raw(db_path)
    try:
        sets = ", ".join(f"{name}=?" for name in values)
        connection.execute(f"UPDATE storage_object_refs SET {sets}", tuple(values.values()))
    finally:
        connection.close()


def _degrade(world):
    state, standin, _registry, publisher = world
    ref = _publish(publisher)
    standin.inject(Fault("GET", strip_meta=True))  # the reply lacks the sha256 metadata
    with pytest.raises(ProjectArtifactStorageError):
        publisher.read_to(ref, io.BytesIO())
    assert publisher.get(ref.ref_id).state == "degraded"
    return ref


def _cli(state, *words, registry=None) -> int:
    parser = argparse.ArgumentParser()
    storage_cli.add_parser(parser.add_subparsers(dest="command"))
    arguments = parser.parse_args(["storage", words[0], "--state-dir", str(state), *words[1:]])
    return storage_cli.run(arguments, registry=registry)


# -- degrade and tombstone ------------------------------------------------------------------------


def test_a_failed_read_through_a_stale_reference_keeps_the_tombstone(world):
    state, standin, _, publisher = world
    stale = _publish(publisher)
    publisher.tombstone(stale.ref_id)
    standin.inject(Fault("GET", strip_meta=True))
    with pytest.raises(ProjectArtifactStorageError):
        publisher.read_to(stale, io.BytesIO())  # still says ``active``
    assert publisher.get(stale.ref_id).state == "tombstoned"
    assert publisher.delete(stale.ref_id) == "deleted" and standin.objects == {}


@pytest.mark.parametrize("state_name", ["tombstoned", "delete_intent", "delete_deferred"])
def test_only_an_active_reference_degrades(world, state_name):
    state, standin, _, publisher = world
    ref = _publish(publisher)
    _set(state, state=state_name)
    standin.corrupt(standin.keys()[0])
    with pytest.raises(ProjectArtifactStorageError):
        publisher.read_to(ref, io.BytesIO())
    assert publisher.get(ref.ref_id).state == state_name


def test_a_degraded_reference_can_be_tombstoned_and_deleted(world):
    _, standin, _, publisher = world
    ref = _degrade(world)
    publisher.tombstone(ref.ref_id)
    assert publisher.delete(ref.ref_id) == "deleted"
    assert publisher.get(ref.ref_id).state == "deleted" and standin.objects == {}


@pytest.mark.parametrize("state_name", ["publishing", "aborted", "tombstoned", "deleted"])
def test_other_states_cannot_be_tombstoned(world, state_name):
    state, _, _, publisher = world
    ref = _publish(publisher)
    _set(state, state=state_name)
    with pytest.raises(StorageRefError, match="storage_ref_not_live"):
        publisher.tombstone(ref.ref_id)
    assert publisher.get(ref.ref_id).state == state_name
    with pytest.raises(StorageRefError, match="storage_ref_unknown"):
        publisher.tombstone("sref_" + "0" * 32)


@pytest.mark.parametrize("code", ["ObjectLocked", "ObjectLockedByBucketPolicy"])
def test_a_lock_defers_the_delete_until_it_ends(world, code):
    _, standin, _, publisher = world
    ref = _publish(publisher)
    publisher.tombstone(ref.ref_id)
    standin.lock_refusal_code = code
    assert publisher.delete(ref.ref_id) == "deferred"
    assert publisher.get(ref.ref_id).state == "delete_deferred" and standin.objects
    standin.lock_refusal_code = None
    assert publisher.delete(ref.ref_id) == "deleted"


# -- back to active --------------------------------------------------------------------------------


def test_reverify_restores_a_good_object(world):
    state, _, _, publisher = world
    ref = _degrade(world)
    assert publisher.reverify(ref.ref_id) == "restored"
    [row] = _refs(state)
    assert (row["state"], row["verify_level"]) == ("active", "sha256") and row["verified_at"]
    sink = io.BytesIO()
    publisher.read_to(publisher.get(ref.ref_id), sink)
    assert sink.getvalue() == CONTENT
    with pytest.raises(StorageRefError, match="storage_ref_not_degraded"):
        publisher.reverify(ref.ref_id)


def test_reverify_leaves_a_bad_object_degraded(world):
    _, standin, _, publisher = world
    ref = _degrade(world)
    [key] = standin.keys()
    good = standin.objects[key]
    standin.inject(Fault("HEAD", status=503))
    assert publisher.reverify(ref.ref_id) == "unavailable"
    standin.objects[key] = replace(good, body=good.body[:-1])
    assert publisher.reverify(ref.ref_id) == "size_mismatch"
    standin.objects[key] = replace(good, body=bytes(len(CONTENT)))  # its metadata still agrees
    assert publisher.reverify(ref.ref_id) == "sha256_mismatch"
    del standin.objects[key]
    assert publisher.reverify(ref.ref_id) == "missing"
    assert publisher.get(ref.ref_id).state == "degraded"


def test_reverify_does_not_undo_a_tombstone_set_meanwhile(world, monkeypatch):
    _, standin, registry, publisher = world
    ref = _degrade(world)
    backend = registry.backend(R2_PROFILE)
    real = backend.verify_ref

    def tombstoned_during_the_read(target):
        publisher.tombstone(target.ref_id)
        return real(target)

    monkeypatch.setattr(backend, "verify_ref", tombstoned_during_the_read)
    with pytest.raises(StorageRefError, match="storage_ref_not_degraded"):
        publisher.reverify(ref.ref_id)
    assert publisher.get(ref.ref_id).state == "tombstoned"


def test_reverify_passes_the_admission_gate_again(world):
    state, _, registry, publisher = world
    ref = _degrade(world)
    _set(
        state,
        retention_class="dated_licensed",
        data_class="licensed",
        licence_label="vendor-x",
        licence_policy_digest="a" * 64,
    )
    with pytest.raises(StorageRefError, match="licence_gate_required"):
        publisher.reverify(ref.ref_id)
    licensed = StoragePublisher(state, registry, admission=admission_gate(state))
    with pytest.raises(LicensedAdmissionRefused):  # no approved policy
        licensed.reverify(ref.ref_id)
    assert publisher.get(ref.ref_id).state == "degraded"


def test_the_command_restores_what_it_can(world, capsys):
    state, standin, registry, _ = world
    for index in (1, 2):
        _seed(state, {"result": b"stage output %d" % index}, campaign=f"camp-{index}")
    standin.inject(Fault("GET", corrupt_body=True, times=2))
    assert place_stage_outputs(state, registry=registry)["counts"] == {"readback_failed": 2}
    _add_label(state, "camp-2", "a", "vendor-x")  # licensed now: its copy must not come back
    assert _cli(state, "reverify-degraded", registry=registry) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["checked"] == 2 and report["ok"] is False
    assert sorted(item["outcome"] for item in report["results"]) == [
        "restored",
        "stage_output_licensed_local_only",
    ]
    assert sorted(ref["state"] for ref in _refs(state)) == ["active", "degraded"]
    assert _cli(state, "reverify-degraded", "--profile", "no-such", registry=registry) == 1
    assert "storage_profile_unknown" in capsys.readouterr().err


def test_a_refused_licensed_reference_does_not_stop_the_others(world, capsys):
    state, _, registry, publisher = world
    refs = sorted(_publish(publisher, b"object %d" % n).ref_id for n in range(3))
    _set(state, state="degraded")
    connection = _raw(state)
    try:  # the first one checked is licensed, and its licence has no approved policy
        connection.execute(
            "UPDATE storage_object_refs SET retention_class='dated_licensed', "
            "data_class='licensed', licence_label='vendor-x', licence_policy_digest=? "
            "WHERE ref_id=?",
            ("a" * 64, refs[0]),
        )
    finally:
        connection.close()
    assert _cli(state, "reverify-degraded", registry=registry) == 1
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out) == {
        "checked": 3,
        "ok": False,
        "results": [
            {"outcome": "licence_policy_missing", "ref_id": refs[0]},
            {"outcome": "restored", "ref_id": refs[1]},
            {"outcome": "restored", "ref_id": refs[2]},
        ],
    }
    assert [publisher.get(ref_id).state for ref_id in refs] == ["degraded", "active", "active"]
    again = reverify_degraded(state, registry)
    assert again["results"] == [{"outcome": "licence_policy_missing", "ref_id": refs[0]}]


def test_nothing_degraded_is_ok(world):
    state, standin, registry, _ = world
    assert reverify_degraded(state, registry) == {"checked": 0, "ok": True, "results": []}
    assert standin.requests == []


# -- two senders, and publishes in the way ---------------------------------------------------------


def test_an_abort_between_the_check_and_the_commit_is_not_activated(world, monkeypatch):
    state, standin, registry, publisher = world
    backend = registry.backend(R2_PROFILE)
    real = backend.head_ref

    def aborted_after_the_head(ref):
        head = real(ref)
        [upload] = publisher.uploads("open")
        assert publisher._abort(ref, upload["upload_id"], backend, head) is True
        return head

    monkeypatch.setattr(backend, "head_ref", aborted_after_the_head)
    with pytest.raises(StorageRefError, match="storage_upload_closed"):
        _publish(publisher)
    assert [ref["state"] for ref in _refs(state)] == ["aborted"] and standin.objects == {}
    monkeypatch.undo()
    assert _publish(publisher).state == "active"


def test_a_completed_publish_is_never_aborted(world):
    state, standin, registry, publisher = world
    ref = _publish(publisher)
    [upload] = publisher.uploads("completed")
    backend = registry.backend(R2_PROFILE)
    assert publisher._abort(ref, upload["upload_id"], backend, storage_publish._UNKNOWN) is None
    assert publisher.get(ref.ref_id).state == "active" and len(standin.objects) == 1
    assert publisher.uploads("completed") == [upload]


def test_a_publish_in_the_way_without_an_upload_row_has_an_age(world):
    state, _, _, publisher = world
    _publish(publisher)
    _set(state, state="publishing", created_at=HASHED_AT)
    connection = _raw(state)
    try:
        connection.execute("DELETE FROM storage_uploads")
    finally:
        connection.close()
    with pytest.raises(PublishInProgress) as refused:
        _publish(publisher)
    assert refused.value.reserved_at == HASHED_AT


def test_a_publish_that_never_settles_has_an_age(world, monkeypatch):
    state, _, _, publisher = world
    _publish(publisher)
    _set(state, state="publishing")
    connection = _raw(state)
    try:
        connection.execute(
            "UPDATE storage_uploads SET state='open', created_at=?, updated_at=?",
            (HASHED_AT, HASHED_AT),
        )
    finally:
        connection.close()
    monkeypatch.setattr(publisher, "_settle", lambda *args, **kwargs: "closed")
    with pytest.raises(PublishInProgress) as refused:
        _publish(publisher)
    assert refused.value.reserved_at == HASHED_AT


# -- a HEAD pass ----------------------------------------------------------------------------------


def _verify(state, registry, level):
    connection = _connect(state / "tessera.sqlite3")
    try:
        return verify_remote_references(connection, registry, level=level)
    finally:
        connection.close()


def test_a_head_pass_keeps_the_hashed_level_and_its_time(world):
    state, _, registry, publisher = world
    _publish(publisher)
    _set(state, verify_level="sha256", verified_at=HASHED_AT)
    report = _verify(state, registry, "head")
    assert report.ok and report.verified == 1
    [row] = _refs(state)
    assert (row["verify_level"], row["verified_at"]) == ("sha256", HASHED_AT)
    _verify(state, registry, "sha256")
    assert _refs(state)[0]["verified_at"] > HASHED_AT


def test_a_head_pass_raises_an_unverified_reference_to_head(world):
    state, _, registry, publisher = world
    _publish(publisher)
    _set(state, verify_level="unverified", verified_at=None)
    assert _verify(state, registry, "head").ok
    [row] = _refs(state)
    assert row["verify_level"] == "head" and row["verified_at"]


def test_a_head_without_a_digest_cannot_vouch_for_the_content(world):
    state, standin, registry, publisher = world
    _publish(publisher)
    for before in (
        {"verify_level": "sha256", "verified_at": HASHED_AT},
        {"verify_level": "unverified", "verified_at": None},
    ):
        _set(state, **before)
        standin.inject(Fault("HEAD", strip_meta=True))
        assert _verify(state, registry, "head").ok
        [row] = _refs(state)
        assert row["verify_level"] == "head" and row["verified_at"] > HASHED_AT


def test_a_head_with_another_digest_is_a_finding_and_changes_nothing(world):
    state, _, registry, publisher = world
    _publish(publisher)
    _set(state, sha256="0" * 64, verify_level="sha256", verified_at=HASHED_AT)
    report = _verify(state, registry, "head")
    assert [item["finding"] for item in report.findings] == ["sha256_mismatch"]
    [row] = _refs(state)
    assert (row["verify_level"], row["verified_at"]) == ("sha256", HASHED_AT)


# -- replica audit ---------------------------------------------------------------------------------

LABELS = {"open.feed": "unlabelled", "vendor.feed": "vendor-x"}


@dataclass
class _Info:
    size: int
    sha256: str | None


class _Remote:
    """A provider client with the ``list``/``head``/``delete`` primitives, recording calls."""

    def __init__(self, objects: dict[str, bytes]):
        self.objects, self.calls = objects, []

    def list(self, prefix: str):
        self.calls.append(("list", prefix))
        return [
            SimpleNamespace(key=key, size=len(body))
            for key, body in sorted(self.objects.items())
            if key.startswith(prefix)
        ]

    def head(self, key: str):
        self.calls.append(("head", key))
        body = self.objects.get(key)
        return None if body is None else _Info(len(body), _sha(body))

    def delete(self, key: str):
        raise AssertionError("the audit never deletes")

    def get(self, key: str):
        raise AssertionError("the audit never downloads")


class _Storage(LocalDatedDataStorage):
    prefix = "garage"

    def __init__(self, root, client):
        super().__init__(root)
        self.client = client


@pytest.fixture
def replica(tmp_path, monkeypatch):
    def label(connector_id):
        if connector_id not in LABELS:
            raise LookupError(connector_id)
        return LABELS[connector_id]

    monkeypatch.setattr(platform_artifacts_storage, "declared_licence_label", label)
    root, blob = tmp_path / "data", b"raw payload"
    cut = json.dumps(
        {"sources": [{"connector_id": "open.feed", "licence_label": "unlabelled"}]}
    ).encode()
    files = {
        "logs/open.feed/rows.jsonl": b'{"row": 1}\n{"row": 2}\n',
        "custody/open.feed/raw-index.jsonl": b"{}\n",
        f"custody/open.feed/raw/{_sha(blob)[:2]}/{_sha(blob)}": blob,
        f"cuts/dreq_1/{CUT_MANIFEST}": cut,
    }
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    remote = _Remote({"garage/v1/" + name: content for name, content in files.items()})
    return root, remote, _Storage(root, remote)


def _findings(report) -> dict[str, tuple[str, int]]:
    return {item["finding"]: (item["owner"], item["objects"]) for item in report["findings"]}


def test_a_clean_replica_is_listed_once_and_headed_per_object(replica):
    root, remote, storage = replica
    remote.objects["garage/v1/logs/open.feed/rows.jsonl"] = b'{"row": 1}\n'  # behind: a prefix
    remote.objects["garage/v1/cuts/dreq_1/_index.json"] = b"{}"  # has no local file
    report = replica_audit(storage, root)
    assert report["ok"] is True and report["findings"] == []
    assert report["objects"] == report["heads"] == 5 and report["delete_supported"] is True
    assert remote.calls[0] == ("list", "garage/v1/")
    assert {name for name, _ in remote.calls[1:]} == {"head"}


def test_copies_of_a_connector_that_is_licensed_now_are_found(replica, monkeypatch):
    root, remote, storage = replica
    monkeypatch.setitem(LABELS, "open.feed", "vendor-y")
    remote.objects["garage/v1/logs/unknown.feed/rows.jsonl"] = b""
    report = replica_audit(storage, root)
    found = {(i["scope"], i["owner"]): i["objects"] for i in report["findings"]}
    assert {item["finding"] for item in report["findings"]} == {"licensed_replica"}
    assert found == {
        ("custody", "open.feed"): 2,
        ("cuts", "dreq_1"): 1,
        ("logs", "open.feed"): 1,
        ("logs", "unknown.feed"): 1,  # cannot be classified: fail closed
    }
    assert report["ok"] is False and report["heads"] == 0


def test_objects_that_differ_or_cannot_be_judged_are_found(replica):
    root, remote, storage = replica
    remote.objects.update(
        {
            "garage/v1/logs/open.feed/rows.jsonl": b'{"row": 9}\n',
            "garage/v1/cuts/dreq_2/dated-rows.jsonl": b"rows",  # no local manifest
            "garage/v1/custody/open.feed/../../../etc/passwd": b"x",
            "garage/v1/notes.txt": b"x",
        }
    )
    assert _findings(replica_audit(storage, root)) == {
        "content_mismatch": ("open.feed", 1),
        "cut_unclassified": ("dreq_2", 1),
        "unknown_key": ("", 2),
    }


def test_missing_and_undigested_objects_are_found(replica, monkeypatch):
    root, remote, storage = replica
    answers = {"rows.jsonl": None, "raw-index.jsonl": _Info(3, None)}
    real = remote.head
    monkeypatch.setattr(remote, "head", lambda key: answers.get(key.rsplit("/", 1)[-1], real(key)))
    found = _findings(replica_audit(storage, root))
    assert found == {"missing": ("open.feed", 1), "sha256_unrecorded": ("open.feed", 1)}


def test_a_truncated_audit_is_not_ok_but_still_classifies_everything(replica):
    root, remote, storage = replica
    remote.objects["garage/v1/logs/vendor.feed/rows.jsonl"] = b""
    report = replica_audit(storage, root, max_heads=1)
    assert report["heads"] == 1 and report["heads_truncated"] is True and not report["ok"]
    assert _findings(report) == {"licensed_replica": ("vendor.feed", 1)}


def test_a_provider_without_list_is_refused_before_any_request(replica):
    root, remote, _ = replica
    without = SimpleNamespace(head=remote.head, delete=remote.delete)
    for storage in (LocalDatedDataStorage(root), _Storage(root, without)):
        with pytest.raises(StorageRefError, match="replica_audit_unsupported"):
            replica_audit(storage, root)
    assert remote.calls == []


def test_a_provider_without_delete_can_still_be_audited(replica):
    root, remote, _ = replica
    client = SimpleNamespace(head=remote.head, list=remote.list)
    report = replica_audit(_Storage(root, client), root)
    assert report["ok"] is True and report["delete_supported"] is False


def test_the_replica_audit_command(replica, tmp_path, monkeypatch, capsys):
    root, remote, storage = replica
    state = tmp_path / "control"
    state.mkdir(mode=0o700)
    assert _cli(state, "replica-audit") == 0  # no research data configured
    assert json.loads(capsys.readouterr().out) == {"configured": False, "ok": True}

    def configure(**storage_block) -> None:
        document = {"data_root": str(root), **storage_block}
        write_private(state / "research-data.json", json.dumps(document))

    configure()
    assert _cli(state, "replica-audit") == 1  # local files only: nothing to list
    captured = capsys.readouterr()
    assert captured.out == "" and "replica_audit_unsupported" in captured.err

    class Provider:
        manifest = storage_providers.StorageProviderManifest("test.replica", "1", "a test")

        @classmethod
        def open(cls, *, data_root, settings, secrets):
            return storage

    monkeypatch.setitem(storage_providers.BUILTIN_STORAGE_PROVIDERS, "test.replica", Provider)
    configure(storage={"provider": "test.replica"})
    assert _cli(state, "replica-audit") == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    monkeypatch.setitem(LABELS, "open.feed", "vendor-y")
    assert _cli(state, "replica-audit") == 1
    assert _cli(state, "replica-audit", "--max-heads", "0") == 2
    capsys.readouterr()

    def fails(prefix):
        raise storage_providers.StorageUnavailable("https://bucket.example/leak")

    monkeypatch.setattr(remote, "list", fails)
    assert _cli(state, "replica-audit") == 1
    error = capsys.readouterr().err
    assert "StorageUnavailable" in error and "leak" not in error
