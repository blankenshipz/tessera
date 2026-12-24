"""The seal journal refuses any symlink at its path and vouches for a stored transfer receipt
only while the sealed content and manifest still check out."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from test_large_output_worker import FakeControl, _journal, _seal, _workspace

from tessera_control import artifact_limits as limits
from tessera_worker.sealed_outputs import OutputSealError, SealedOutputJournal

NAME = "sealed-outputs.sqlite3"


@pytest.fixture(autouse=True)
def tiny_thresholds(monkeypatch: pytest.MonkeyPatch) -> None:
    """The limits the imported helpers assume; their module's autouse fixture stays there."""
    monkeypatch.setattr(limits, "LEGACY_INLINE_BYTES", 1024)
    monkeypatch.setattr(limits, "CHUNK_BYTES", 256)


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "journal"
    root.mkdir(mode=0o700)
    return root


def _transferred(tmp_path: Path) -> tuple[SealedOutputJournal, str, dict]:
    workspace = _workspace(tmp_path, {"a.txt": b"alpha", "b.txt": b"beta"})
    journal = _journal(tmp_path)
    seal_id = _seal(journal, workspace, ["a.txt", "b.txt"])
    return journal, seal_id, journal.resume(FakeControl(), seal_id)


def _execute(journal: SealedOutputJournal, statement: str, *values: object) -> None:
    connection = sqlite3.connect(journal.path)
    try:
        connection.execute(statement, values)
        connection.commit()
    finally:
        connection.close()


def test_a_dangling_symlink_is_refused_and_its_target_is_not_created(tmp_path: Path) -> None:
    root, target = _root(tmp_path), tmp_path / "elsewhere.sqlite3"
    (root / NAME).symlink_to(target)
    with pytest.raises(OutputSealError, match="regular file"):
        SealedOutputJournal(root)
    assert not target.exists()


def test_a_symlink_to_a_real_journal_and_a_directory_are_refused(tmp_path: Path) -> None:
    root, target = _root(tmp_path), tmp_path / "elsewhere.sqlite3"
    target.touch()
    (root / NAME).symlink_to(target)
    with pytest.raises(OutputSealError, match="regular file"):
        SealedOutputJournal(root)
    assert target.read_bytes() == b""
    (root / NAME).unlink()
    (root / NAME).mkdir()
    with pytest.raises(OutputSealError, match="regular file"):
        SealedOutputJournal(root)


def test_a_missing_journal_is_created_and_reopened(tmp_path: Path) -> None:
    root = _root(tmp_path)
    assert SealedOutputJournal(root).path.is_file()
    assert SealedOutputJournal(root).path.stat().st_mode & 0o777 == 0o600


def test_an_intact_seal_returns_its_stored_receipt_without_a_transfer(tmp_path: Path) -> None:
    journal, seal_id, receipt = _transferred(tmp_path)
    control = FakeControl()
    assert journal.resume(control, seal_id) == receipt
    assert SealedOutputJournal(journal.root).resume(control, seal_id) == receipt
    assert control.calls == []


@pytest.mark.parametrize(
    ("statement", "values"),
    [
        ("UPDATE sealed_outputs SET content=? WHERE relative_path='a.txt'", (b"ALPHA",)),
        ("UPDATE sealed_outputs SET size=? WHERE relative_path='a.txt'", (4,)),
        ("UPDATE sealed_outputs SET relative_path=? WHERE relative_path='a.txt'", ("c.txt",)),
        ("UPDATE sealed_outputs SET relative_path=? WHERE relative_path='a.txt'", (b"a.txt",)),
        ("DELETE FROM sealed_outputs WHERE relative_path=?", ("b.txt",)),
        ("UPDATE seals SET manifest_json=?", ("{}",)),
        ("UPDATE seals SET manifest_digest=?", ("0" * 64,)),
        ("UPDATE seals SET epoch=?", (99,)),
        ("UPDATE seals SET transfer_receipt_json=?", ("{",)),
        ("UPDATE seals SET transfer_receipt_json=?", ("[]",)),
    ],
    ids=[
        "content",
        "size",
        "path",
        "path-type",
        "output-removed",
        "manifest",
        "digest",
        "epoch",
        "receipt-json",
        "receipt-type",
    ],
)
def test_a_corrupted_journal_never_returns_its_stored_receipt(
    tmp_path: Path, statement: str, values: tuple
) -> None:
    journal, seal_id, _ = _transferred(tmp_path)
    _execute(journal, statement, *values)
    control = FakeControl()
    with pytest.raises(OutputSealError):
        journal.resume(control, seal_id)
    assert control.calls == []


def test_a_damaged_database_file_is_an_integrity_failure(tmp_path: Path) -> None:
    journal, seal_id, _ = _transferred(tmp_path)
    journal.path.write_bytes(b"not a database " * 1000)
    with pytest.raises(OutputSealError, match="integrity check failed"):
        journal.resume(FakeControl(), seal_id)


def test_a_locked_journal_is_not_reported_as_corrupt(tmp_path: Path, monkeypatch) -> None:
    journal, seal_id, receipt = _transferred(tmp_path)
    holder = sqlite3.connect(journal.path, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")

    def impatient() -> sqlite3.Connection:
        connection = sqlite3.connect(journal.path, timeout=0)
        connection.row_factory = sqlite3.Row
        return connection

    try:
        with monkeypatch.context() as patch:
            patch.setattr(journal, "_connect", impatient)
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                journal.resume(FakeControl(), seal_id)
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert journal.resume(FakeControl(), seal_id) == receipt
