"""Raw custody and its journals survive a crash part way through a write (P2-07)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import threading

import pytest

from tessera_control import connector_kit
from tessera_control.connector_kit import (
    INGEST_JOURNAL,
    RAW_INDEX,
    RawCustody,
    RawPayload,
    write_durably,
)

AT = "2026-11-25T12:00:00Z"


def _payload(content: bytes = b"payload", reference: str = "https://example.com/a") -> RawPayload:
    return RawPayload(reference, content, AT, "text/plain")


def _blob(custody: RawCustody, digest: str):
    return custody.root / "raw" / digest[:2] / digest


def _partials(root):
    return [p for p in root.rglob("*") if p.name.endswith(".partial")]


class Fsyncs:
    """Records every fsync as ``dir`` or ``file``, and every rename, in order."""

    def __init__(self, monkeypatch):
        self.events: list[str] = []
        real_fsync, real_replace = os.fsync, os.replace

        def fsync(fd):
            self.events.append("dir" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
            real_fsync(fd)

        def replace(source, target):
            self.events.append("replace")
            real_replace(source, target)

        monkeypatch.setattr(os, "fsync", fsync)
        monkeypatch.setattr(os, "replace", replace)


def test_a_blob_is_fsynced_before_its_rename_and_its_directory_after(tmp_path, monkeypatch):
    seen = Fsyncs(monkeypatch)
    write_durably(tmp_path / "blob", b"content")
    assert seen.events == ["file", "replace", "dir"]
    seen.events.clear()
    custody = RawCustody(tmp_path / "custody")
    digest = custody.keep(_payload(), "a.b")
    # the blob is durable, with every directory made for it, before the index names it
    assert seen.events[:2] == ["file", "replace"]
    assert seen.events.count("dir") >= 4 and seen.events[-1] == "file"
    assert custody.read(digest) == b"payload"


def test_every_write_has_its_own_temporary_file(tmp_path, monkeypatch):
    names = []
    real = os.replace
    monkeypatch.setattr(os, "replace", lambda a, b: (names.append(str(a)), real(a, b)))
    for _ in range(3):
        write_durably(tmp_path / "same", b"x")
    assert len(set(names)) == 3
    assert {os.path.dirname(name) for name in names} == {str(tmp_path)}
    assert _partials(tmp_path) == []


@pytest.mark.parametrize(
    ("directory", "expected"), [(0o777, 0o644), (0o775, 0o644), (0o700, 0o600)]
)
def test_a_written_file_is_never_writable_by_others(tmp_path, directory, expected):
    parent = tmp_path / "shared"
    parent.mkdir()
    parent.chmod(directory)
    write_durably(parent / "blob", b"content")
    assert stat.S_IMODE((parent / "blob").stat().st_mode) == expected


@pytest.mark.parametrize("step", ["fsync", "replace"])
def test_a_failed_write_leaves_the_old_file_and_no_temporary(tmp_path, monkeypatch, step):
    target = tmp_path / "blob"
    target.write_bytes(b"old")

    def fail(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(os, step, fail)
    with pytest.raises(OSError, match="disk full"):
        write_durably(target, b"new")
    assert target.read_bytes() == b"old" and os.listdir(tmp_path) == ["blob"]


def test_concurrent_keeps_of_one_payload_leave_one_intact_blob(tmp_path):
    custody, count = RawCustody(tmp_path), 8
    content = b"z" * 200_000
    barrier, failures = threading.Barrier(count), []

    def keep(number):
        barrier.wait()
        try:
            custody.keep(_payload(content, f"https://example.com/{number}"), "a.b")
        except Exception as error:  # noqa: BLE001 - collected for the assertion
            failures.append(error)

    threads = [threading.Thread(target=keep, args=(n,)) for n in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert failures == []
    assert custody.read(hashlib.sha256(content).hexdigest()) == content
    assert len(custody.index()) == count and _partials(tmp_path) == []


@pytest.mark.parametrize("damaged", [b"", b"paylo", b"other bytes entirely"])
def test_a_damaged_blob_is_replaced_from_a_new_download(tmp_path, caplog, damaged):
    custody = RawCustody(tmp_path)
    digest = custody.keep(_payload(), "a.b")
    _blob(custody, digest).write_bytes(damaged)
    with caplog.at_level(logging.WARNING):
        assert custody.keep(_payload(), "a.b") == digest
    assert custody.read(digest) == b"payload"
    assert "damaged blob was replaced" in caplog.text


def test_an_intact_blob_is_not_written_again(tmp_path, monkeypatch):
    custody = RawCustody(tmp_path)
    custody.keep(_payload(), "a.b")
    monkeypatch.setattr(
        connector_kit, "write_durably", lambda *_: pytest.fail("an intact blob was rewritten")
    )
    custody.keep(_payload(), "a.b")
    assert len(custody.index()) == 2


@pytest.mark.parametrize("tail", [b'{"sha256": "ab', b"\x00\x00\x00\x00", b"\xff\xfe", b"[1"])
def test_a_torn_last_journal_line_is_skipped_and_flagged(tmp_path, caplog, tail):
    custody = RawCustody(tmp_path)
    digest = custody.keep(_payload(), "a.b")
    assert custody.damaged_tails() == []
    with (tmp_path / RAW_INDEX).open("ab") as handle:
        handle.write(tail)
    with caplog.at_level(logging.WARNING):
        assert [entry["sha256"] for entry in custody.index()] == [digest]
    assert "damaged last line" in caplog.text
    assert custody.damaged_tails() == [
        {
            "journal": RAW_INDEX,
            "tail_bytes": len(tail),
            "tail_sha256": hashlib.sha256(tail).hexdigest(),
        }
    ]


def test_the_ingest_journal_skips_a_torn_last_line_too(tmp_path):
    (tmp_path / INGEST_JOURNAL).write_bytes(b'{"ingest_id":"one"}\n{"ingest_id":"tw')
    custody = RawCustody(tmp_path)
    assert [entry["ingest_id"] for entry in custody.journal()] == ["one"]
    assert [item["journal"] for item in custody.damaged_tails()] == [INGEST_JOURNAL]


def test_a_complete_last_line_without_a_newline_is_an_entry(tmp_path):
    (tmp_path / INGEST_JOURNAL).write_bytes(b'{"ingest_id":"one"}\n{"ingest_id":"two"}')
    custody = RawCustody(tmp_path)
    assert [entry["ingest_id"] for entry in custody.journal()] == ["one", "two"]
    assert custody.damaged_tails() == []


def test_the_next_append_after_a_torn_line_is_readable(tmp_path):
    custody = RawCustody(tmp_path)
    first = custody.keep(_payload(), "a.b")
    with (tmp_path / RAW_INDEX).open("ab") as handle:
        handle.write(b'{"torn')
    second = custody.keep(_payload(b"second"), "a.b")
    assert [entry["sha256"] for entry in custody.index()] == [first, second]
    assert custody.damaged_tails() == []


@pytest.mark.parametrize("bad", [b"{torn\n", b"\n", b'"text"\n'])
def test_damage_before_the_last_line_still_raises(tmp_path, bad):
    custody = RawCustody(tmp_path)
    custody.keep(_payload(), "a.b")
    index = tmp_path / RAW_INDEX
    index.write_bytes(bad + index.read_bytes())
    with pytest.raises(ValueError, match="line 1 is not a journal entry"):
        custody.index()
    with pytest.raises(ValueError, match="line 1"):
        custody.damaged_tails()


def test_a_terminated_damaged_last_line_is_not_a_crash_and_raises(tmp_path):
    custody = RawCustody(tmp_path)
    custody.keep(_payload(), "a.b")
    with (tmp_path / RAW_INDEX).open("ab") as handle:
        handle.write(b'{"fragment{"sha256":"run on"}\n')
    with pytest.raises(ValueError, match="line 2 is not a journal entry"):
        custody.index()


def test_the_journal_lines_stay_plain_json(tmp_path):
    custody = RawCustody(tmp_path)
    custody.keep(_payload(), "a.b")
    [line] = (tmp_path / RAW_INDEX).read_bytes().splitlines()
    assert json.loads(line)["connector_id"] == "a.b"
