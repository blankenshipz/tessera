"""P2-08: a cut's files are written whole or not at all, with their v1 bytes unchanged."""

from __future__ import annotations

import hashlib
import json
import os

import pytest

from tessera_control import dated_rows
from tessera_control.dated_rows import (
    CUT_MANIFEST,
    CUT_ROWS,
    CutSource,
    DatedRowError,
    DatedRowLog,
    NewObservation,
    cut_available_at,
    cut_rows_bytes,
    write_cut,
    write_log_export,
)

AS_OF = "2026-01-06T00:00:00Z"
PARTIALS = {CUT_ROWS + ".partial", CUT_MANIFEST + ".partial"}
# sha256 of both files of ``_cut`` as written by the code before staging
GOLDEN_ROWS = "85ce3ace9338282dd2f6d5c492e982a018d28d80395d67124f084d9b5d01f831"
GOLDEN_MANIFEST = "27a1a367cd74cbcb99dee62c86c70f047b6c8d1904a5489b3383f653490b5613"


@pytest.fixture
def log(tmp_path):
    log = DatedRowLog(tmp_path / "rows.jsonl")
    for day, value in ((2, 1.0), (5, 2.5)):
        at = f"2026-01-0{day}T22:00:00Z"
        observation = NewObservation(
            entity="e1",
            field="close",
            event_time="2026-01-02T21:00:00Z",
            known_at=at,
            source="local.files",
            payload_sha256="b" * 64,
            value=value,
        )
        log.append([observation], recorded_at=at)
    return log


def _cut(log, directory):
    source = CutSource("local.files", "synthetic", "retrieved")
    return write_cut(
        log, directory, as_of=AS_OF, mode="vintages", sources=[source], event_bound="2026-01-31"
    )


def _names(directory):
    return {path.name for path in directory.iterdir()}


def test_the_v1_bytes_are_unchanged(log, tmp_path):
    manifest = _cut(log, tmp_path / "cut")
    rows, stated = ((tmp_path / "cut" / n).read_bytes() for n in (CUT_ROWS, CUT_MANIFEST))
    assert _names(tmp_path / "cut") == {CUT_ROWS, CUT_MANIFEST}
    assert hashlib.sha256(rows).hexdigest() == GOLDEN_ROWS
    assert hashlib.sha256(stated).hexdigest() == GOLDEN_MANIFEST
    assert rows == cut_rows_bytes(log.vintages(AS_OF)) and json.loads(stated) == manifest
    assert cut_available_at(stated, rows) == AS_OF
    write_log_export(log, tmp_path / "export")
    assert _names(tmp_path / "export") == {CUT_ROWS, CUT_MANIFEST}


def test_files_are_staged_synced_and_renamed_with_the_manifest_last(log, tmp_path, monkeypatch):
    events = []
    replace, fsync = os.replace, os.fsync

    def recording_replace(source, target):
        assert _names(tmp_path / "cut") >= {source.name}
        events.append((source.name, target.name))
        replace(source, target)

    monkeypatch.setattr(dated_rows.os, "replace", recording_replace)
    monkeypatch.setattr(dated_rows.os, "fsync", lambda fd: events.append("fsync") or fsync(fd))
    _cut(log, tmp_path / "cut")
    renames = [(CUT_ROWS + ".partial", CUT_ROWS), (CUT_MANIFEST + ".partial", CUT_MANIFEST)]
    # the new directory's parent; both files and the directory; the renames; the directory
    assert events == ["fsync"] * 4 + renames + ["fsync"]


@pytest.mark.parametrize(("function", "failing_call"), [("fsync", n) for n in range(2, 6)])
def test_a_failed_sync_leaves_nothing_behind(log, tmp_path, monkeypatch, function, failing_call):
    _fails_on(monkeypatch, function, failing_call)
    with pytest.raises(OSError, match="synthetic"):
        _cut(log, tmp_path / "cut")
    monkeypatch.undo()
    assert _names(tmp_path / "cut") == set()
    _cut(log, tmp_path / "cut")


@pytest.mark.parametrize("failing_call", [1, 2])
def test_a_failed_rename_leaves_nothing_behind(log, tmp_path, monkeypatch, failing_call):
    _fails_on(monkeypatch, "replace", failing_call)
    with pytest.raises(OSError, match="synthetic"):
        _cut(log, tmp_path / "cut")
    assert _names(tmp_path / "cut") == set()


def _fails_on(monkeypatch, function, failing_call):
    real, calls = getattr(os, function), []

    def fail(*args):
        calls.append(1)
        if len(calls) == failing_call:
            raise OSError("synthetic")
        return real(*args)

    monkeypatch.setattr(dated_rows.os, function, fail)


@pytest.mark.parametrize(
    "left",
    [
        {CUT_ROWS + ".partial"},
        PARTIALS,
        {CUT_ROWS, CUT_MANIFEST + ".partial"},  # killed between the two renames
    ],
)
def test_a_retry_clears_what_a_killed_writer_left(log, tmp_path, left):
    cut = tmp_path / "cut"
    cut.mkdir()
    for name in left:
        (cut / name).write_bytes(b"half a li")
    _cut(log, cut)
    assert _names(cut) == {CUT_ROWS, CUT_MANIFEST}
    assert hashlib.sha256((cut / CUT_ROWS).read_bytes()).hexdigest() == GOLDEN_ROWS


@pytest.mark.parametrize(
    "held",
    [
        {CUT_ROWS},
        {CUT_ROWS, CUT_MANIFEST},
        {CUT_MANIFEST, CUT_ROWS + ".partial"},
        {CUT_ROWS + ".partial", "notes.txt"},
    ],
)
def test_a_directory_that_holds_anything_else_is_refused_untouched(log, tmp_path, held):
    cut = tmp_path / "cut"
    cut.mkdir()
    for name in held:
        (cut / name).write_bytes(b"kept")
    with pytest.raises(DatedRowError, match="new or empty"):
        _cut(log, cut)
    assert _names(cut) == held and all((cut / n).read_bytes() == b"kept" for n in held)


def test_a_partial_that_is_a_link_is_never_written_through(log, tmp_path):
    outside, cut = tmp_path / "outside", tmp_path / "cut"
    outside.write_bytes(b"kept")
    cut.mkdir()
    (cut / (CUT_ROWS + ".partial")).symlink_to(outside)
    _cut(log, cut)
    assert outside.read_bytes() == b"kept" and not (cut / CUT_ROWS).is_symlink()
