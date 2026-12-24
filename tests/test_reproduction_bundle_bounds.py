"""A bundle export refuses an oversized bundle before reading a byte, reads without the control
write lock, and decides custody again before it records anything."""

from __future__ import annotations

import base64
import sqlite3
from pathlib import Path

import pytest
from test_artifact_custody import _released_manifest

from tessera_control.artifact_custody import _base64_size, _compact_size
from tessera_control.project_artifacts import ProjectArtifactStorageError
from tessera_control.store import Conflict, Forbidden, canonical_digest

ROOMY = 1024 * 1024


class Export:
    """One released two-output manifest and a backend that records each read."""

    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        (
            self.state,
            self.owner,
            self.worker,
            self.manifest,
            self.first,
            self.second,
            self.custody,
        ) = _released_manifest(tmp_path)
        self.reads: list[str] = []
        self.on_read = lambda: None
        real = self.custody.backend.read

        def read(tenant_id, project_id, artifact_id, placement):
            self.reads.append(artifact_id)
            content = real(tenant_id, project_id, artifact_id, placement)
            self.on_read()
            return content

        monkeypatch.setattr(self.custody.backend, "read", read)

    def __call__(self, key: str, max_bytes: int = ROOMY, actor=None):
        request = {"max_bytes": max_bytes}
        return self.custody.export_bundle(
            actor or self.owner, self.manifest["id"], key, canonical_digest(request), request
        )

    def execute(self, statement: str, *values: object) -> list[tuple]:
        connection = sqlite3.connect(self.state / "tessera.sqlite3", timeout=0)
        try:
            rows = connection.execute(statement, values).fetchall()
            connection.commit()
            return rows
        finally:
            connection.close()

    def recorded(self) -> tuple[int, int]:
        """Stored bundles and export events."""
        return (
            self.execute("SELECT count(*) FROM reproduction_bundles")[0][0],
            self.execute(
                "SELECT count(*) FROM events WHERE event_type='human.reproduction_bundle_exported'"
            )[0][0],
        )


@pytest.fixture
def export(tmp_path: Path, monkeypatch) -> Export:
    return Export(tmp_path, monkeypatch)


def test_base64_size_is_exact_for_every_padding() -> None:
    for size in range(10):
        assert _base64_size(size) == len(base64.b64encode(b"x" * size))


def test_the_cap_is_exact_and_an_oversized_bundle_reads_nothing(export: Export) -> None:
    status, exported = export("first")
    assert status == 201
    size = _compact_size(exported["bundle"])
    export.reads.clear()

    with pytest.raises(Conflict, match="exceeds the requested byte cap"):
        export("one-byte-short", size - 1)
    assert export.reads == []
    # A bundle of exactly the cap is never refused by the early check.
    assert export("exact", size) == (200, exported)
    assert export.reads == [export.first["id"], export.second["id"]]


def test_declared_output_sizes_alone_can_refuse_the_bundle(export: Export) -> None:
    """Metadata within the cap, outputs beyond it: refused from the recorded sizes."""
    _, exported = export("first")
    outputs = exported["bundle"]["outputs"]
    encoded = sum(len(item["content_base64"]) for item in outputs)
    metadata = _compact_size(exported["bundle"]) - encoded
    export.reads.clear()
    with pytest.raises(Conflict, match="byte cap"):
        export("metadata-only", metadata)
    assert export.reads == []


def test_outputs_are_read_without_the_write_lock(export: Export) -> None:
    locks = []

    def take_write_lock() -> None:
        connection = sqlite3.connect(
            export.state / "tessera.sqlite3", timeout=0, isolation_level=None
        )
        try:
            connection.execute("BEGIN IMMEDIATE")  # raises "locked" if the export holds it
            connection.execute("ROLLBACK")
            locks.append(True)
        finally:
            connection.close()

    export.on_read = take_write_lock
    status, exported = export("export")
    assert status == 201 and locks == [True, True]
    assert [base64.b64decode(item["content_base64"]) for item in exported["bundle"]["outputs"]] == [
        b"direct",
        b"chunked",
    ]
    assert export.recorded() == (1, 1)
    assert export.custody.get_bundle(export.owner, exported["id"]) == exported


def test_custody_revoked_during_the_reads_records_nothing(export: Export) -> None:
    revoke = {
        "expected_manifest_digest": export.manifest["manifest_digest"],
        "expected_revision": 1,
        "action": "revoke",
        "rationale": "end access while an export is reading",
    }

    def revoke_once() -> None:
        export.on_read = lambda: None
        export.custody.record_release(
            export.owner, export.manifest["id"], "revoke", canonical_digest(revoke), revoke
        )

    export.on_read = revoke_once
    with pytest.raises(Forbidden, match="not been released"):
        export("export")
    assert export.reads and export.recorded() == (0, 0)


@pytest.mark.parametrize(
    ("statement", "message"),
    [
        (
            "UPDATE project_artifact_retention SET state='tombstoned' WHERE artifact_id=?",
            "no active, matching project custody",
        ),
        (
            "UPDATE project_artifact_placements SET object_key='moved' WHERE artifact_id=?",
            "custody changed during export",
        ),
    ],
    ids=["retention", "placement"],
)
def test_an_output_changed_during_the_reads_records_nothing(
    export: Export, statement: str, message: str
) -> None:
    export.on_read = lambda: export.execute(statement, export.first["id"])
    with pytest.raises(Conflict, match=message):
        # The first output was already read when its custody changes.
        export("export")
    assert export.recorded() == (0, 0)


def test_a_failed_read_records_nothing_and_the_same_key_can_retry(
    export: Export, monkeypatch
) -> None:
    def corrupt(*args):
        raise ProjectArtifactStorageError("corrupt")

    with monkeypatch.context() as patch:
        patch.setattr(export.custody.backend, "read", corrupt)
        with pytest.raises(Conflict, match="integrity check failed"):
            export("export")
    assert export.recorded() == (0, 0)
    assert export("export")[0] == 201


def test_a_replay_and_a_reused_key_read_nothing(export: Export) -> None:
    first = export("export")
    export.reads.clear()
    assert export("export") == first
    with pytest.raises(Conflict, match="different request"):
        export("export", ROOMY - 1)
    assert export.reads == [] and export.recorded() == (1, 1)


def test_an_unauthorized_actor_causes_no_read(export: Export) -> None:
    with pytest.raises(Forbidden):
        export("export", actor=export.worker)
    assert export.reads == []
