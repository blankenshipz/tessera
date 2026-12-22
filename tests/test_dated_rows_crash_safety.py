"""P0-02: a failed, killed or torn append never bricks the log and never leaves part of a batch."""

from __future__ import annotations

import errno
import json
import os

import pytest

from tessera_control import dated_rows
from tessera_control.connector_kit import (
    INGEST_JOURNAL,
    JOURNAL_UNREADABLE,
    ROLLBACK_FAILED,
    Connector,
    Observation,
    RawCustody,
    RawPayload,
    ingest,
    interrupted_ingests,
    recover_log,
)
from tessera_control.dated_rows import (
    AppendRollbackFailed,
    DatedRowError,
    DatedRowLog,
    LogTampered,
    NewObservation,
)

NOW = "2026-01-05T12:00:00Z"
LATER = "2026-01-06T12:00:00Z"


def _obs(entity, value=1):
    return NewObservation(
        entity=entity,
        field="close",
        event_time="2026-01-02T21:00:00Z",
        known_at="2026-01-02T22:00:00Z",
        source="tests.batch",
        payload_sha256="a" * 64,
        value=value,
    )


class Batch(Connector):
    connector_id = "tests.batch"

    def __init__(self, *entities):
        self.entities = entities

    def fetch(self, request, context):
        yield RawPayload("mem:batch", json.dumps(self.entities).encode(), context.now())

    def normalize(self, payload):
        for entity in json.loads(payload.content):
            yield Observation(entity, "close", "2026-01-02T21:00:00Z", 1)


def _run(path, custody, *entities, clock=NOW):
    return ingest(Batch(*entities), {}, log=DatedRowLog(path), custody=custody, clock=lambda: clock)


def _entities(path):
    return [row.entity for row in DatedRowLog(path).rows()]


def _full_disk(monkeypatch, path, *, keep=60):
    """``os.write`` to ``path`` stores ``keep`` bytes, then the disk is full."""
    real = os.write

    def write(fd, data):
        if not os.path.exists(path) or not os.path.samestat(os.fstat(fd), os.stat(path)):
            return real(fd, data)
        real(fd, bytes(data)[:keep])
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(dated_rows.os, "write", write)


@pytest.fixture
def world(tmp_path):
    return tmp_path / "rows.jsonl", RawCustody(tmp_path / "custody")


def _kill_mid_batch(world, monkeypatch, cut):
    """One good ingest (a), then one of (b, c, d) killed with the file cut by ``cut``."""
    path, custody = world
    assert _run(path, custody, "a").status == "appended"
    before = path.read_bytes()
    real = custody._journal

    def killed(name, entry):
        if name == INGEST_JOURNAL and entry.get("event") == "finished":
            raise KeyboardInterrupt
        real(name, entry)

    with monkeypatch.context() as patch:
        patch.setattr(custody, "_journal", killed)
        with pytest.raises(KeyboardInterrupt):
            _run(path, custody, "b", "c", "d")
    path.write_bytes(before + cut(path.read_bytes()[len(before) :]))
    return before


# -- a failed write --------------------------------------------------------------------------


def test_a_full_disk_mid_write_leaves_the_file_as_it_was(tmp_path, monkeypatch):
    path = tmp_path / "rows.jsonl"
    log = DatedRowLog(path)
    log.append([_obs("a")], recorded_at=NOW)
    before = path.read_bytes()
    with monkeypatch.context() as patch:
        _full_disk(patch, path)
        with pytest.raises(OSError, match="No space left"):
            log.append([_obs("b"), _obs("c")], recorded_at=LATER)
    assert path.read_bytes() == before and len(log) == 1
    log.append([_obs("b"), _obs("c")], recorded_at=LATER)
    assert _entities(path) == ["a", "b", "c"]


def test_a_full_disk_during_an_ingest_is_reported_truthfully_and_retried(world, monkeypatch):
    path, custody = world
    _run(path, custody, "a")
    before = path.read_bytes()
    with monkeypatch.context() as patch:
        _full_disk(patch, path)
        report = _run(path, custody, "b", "c")
    assert report.status == "halted" and "No space left" in report.error
    assert report.incidents == ["halted_no_rows_written"]
    assert path.read_bytes() == before
    assert report.log_head == DatedRowLog(path).head_digest
    assert _run(path, custody, "b", "c").status == "appended"
    assert _entities(path) == ["a", "b", "c"]


def test_a_failed_rollback_never_claims_that_no_rows_were_written(world, monkeypatch):
    path, custody = world
    _run(path, custody, "a")
    before = path.read_bytes()
    with monkeypatch.context() as patch:
        _full_disk(patch, path, keep=len(before) + 40)  # one whole line and a piece

        def refuse(fd, size):
            raise OSError(errno.EIO, "I/O error")

        patch.setattr(dated_rows.os, "ftruncate", refuse)
        report = _run(path, custody, "b", "c")
    assert report.status == "halted" and report.incidents == [ROLLBACK_FAILED]
    assert report.log_head is None and "rollback" in report.error
    assert len(path.read_bytes()) > len(before)
    # The next writer finds the leftover through the journal and removes it.
    again = _run(path, custody, "e")
    assert again.incidents[0] == "torn_tail_repaired"
    assert _entities(path) == ["a", "e"]


def test_a_failed_write_confirms_the_size_before_it_re_raises(tmp_path, monkeypatch):
    path = tmp_path / "rows.jsonl"
    log = DatedRowLog(path)
    with monkeypatch.context() as patch:
        _full_disk(patch, path)
        patch.setattr(dated_rows.os, "ftruncate", lambda fd, size: None)  # claims success
        with pytest.raises(AppendRollbackFailed, match="not the 0"):
            log.append([_obs("a")], recorded_at=NOW)


def test_short_writes_are_continued(tmp_path, monkeypatch):
    real = os.write
    monkeypatch.setattr(dated_rows.os, "write", lambda fd, data: real(fd, bytes(data)[:7]))
    log = DatedRowLog(tmp_path / "rows.jsonl")
    log.append([_obs("a"), _obs("b")], recorded_at=NOW)
    assert _entities(tmp_path / "rows.jsonl") == ["a", "b"]


# -- a torn or unterminated last line --------------------------------------------------------


def test_a_torn_last_line_is_dropped_by_the_next_writer_only(tmp_path):
    path = tmp_path / "rows.jsonl"
    log = DatedRowLog(path)
    log.append([_obs("a")], recorded_at=NOW)
    good = path.read_bytes()
    log.append([_obs("b")], recorded_at=LATER)
    torn = path.read_bytes()[:-40]
    path.write_bytes(torn)
    reader = DatedRowLog(path)
    reader.reload()
    assert [r.entity for r in reader.rows()] == ["a"]
    assert reader.torn_tail_bytes == len(torn) - len(good) and reader.tail_repairs == []
    assert path.read_bytes() == torn  # a reader may be racing a live writer
    with reader.locked():
        assert path.read_bytes() == good
    [repair] = reader.tail_repairs
    assert repair["kind"] == "torn_line_dropped" and repair["log_size"] == len(good)
    assert repair["log_head"] == reader.head_digest and reader.torn_tail_bytes == 0
    reader.append([_obs("b")], recorded_at=LATER)
    assert _entities(path) == ["a", "b"]


def test_a_missing_last_newline_is_added_before_the_next_append(tmp_path):
    path = tmp_path / "rows.jsonl"
    DatedRowLog(path).append([_obs("a")], recorded_at=NOW)
    whole = path.read_bytes()
    path.write_bytes(whole[:-1])
    log = DatedRowLog(path)
    assert len(log) == 1 and path.read_bytes() == whole[:-1]
    log.append([_obs("b")], recorded_at=LATER)
    assert path.read_bytes().startswith(whole) and _entities(path) == ["a", "b"]
    assert [r["kind"] for r in log.tail_repairs] == ["newline_added"]


def test_a_log_whose_only_line_is_torn_starts_over(tmp_path):
    path = tmp_path / "rows.jsonl"
    path.write_bytes(b'{"digest":"ab')
    log = DatedRowLog(path)
    assert len(log) == 0
    log.append([_obs("a")], recorded_at=NOW)
    assert _entities(path) == ["a"]


@pytest.mark.parametrize("damage", ["middle_torn", "terminated_garbage", "edited_unterminated"])
def test_damage_that_is_not_a_torn_tail_stays_tampered(tmp_path, damage):
    path = tmp_path / "rows.jsonl"
    DatedRowLog(path).append([_obs("a"), _obs("b")], recorded_at=NOW)
    first, second = path.read_bytes().splitlines()
    if damage == "middle_torn":
        path.write_bytes(first[:-20] + b"\n" + second + b"\n")
    elif damage == "terminated_garbage":  # was complete once: a committed row was damaged
        path.write_bytes(first + b"\n" + second[:-20] + b"\n")
    else:
        path.write_bytes(first + b"\n" + second.replace(b'"value":1', b'"value":5'))
    content = path.read_bytes()
    with pytest.raises(LogTampered):
        DatedRowLog(path)
    log = DatedRowLog(tmp_path / "none.jsonl")
    log.path = path
    with pytest.raises(LogTampered), log.locked():
        pass
    assert path.read_bytes() == content


# -- a batch cut at a line boundary ----------------------------------------------------------


@pytest.mark.parametrize(
    ("cut", "events"),
    [
        (lambda b: b[: b.index(b"\n") + 1], ["partial_batch_rolled_back"]),
        (lambda b: b[:-30], ["torn_tail_repaired", "partial_batch_rolled_back"]),
        (lambda b: b[: b.index(b"\n")], ["torn_tail_repaired", "partial_batch_rolled_back"]),
        (lambda b: b[:30], ["torn_tail_repaired"]),
        (lambda b: b"", []),
    ],
)
def test_part_of_a_killed_batch_is_rolled_back(world, monkeypatch, cut, events):
    path, custody = world
    before = _kill_mid_batch(world, monkeypatch, cut)
    report = _run(path, custody, "z", clock=LATER)
    assert report.status == "appended" and report.incidents == events
    assert [e["event"] for e in custody.repairs()] == events
    assert path.read_bytes().startswith(before) and _entities(path) == ["a", "z"]
    # Repairs are not ingest reports, and the killed ingest is still shown as interrupted.
    assert [e["status"] for e in custody.ingests()] == ["appended", "appended"]
    [lost] = interrupted_ingests(custody, DatedRowLog(path))
    assert lost["rows"] == 3 and lost["rows_written"] is False


@pytest.mark.parametrize("cut", [lambda b: b, lambda b: b[:-1]])
def test_a_complete_killed_batch_is_kept(world, monkeypatch, cut):
    path, custody = world
    _kill_mid_batch(world, monkeypatch, cut)
    _run(path, custody, "z", clock=LATER)
    assert _entities(path) == ["a", "b", "c", "d", "z"]
    assert "partial_batch_rolled_back" not in [e["event"] for e in custody.repairs()]


def test_rows_of_another_writer_are_never_rolled_back(world, monkeypatch):
    path, custody = world
    _kill_mid_batch(world, monkeypatch, lambda b: b"")  # nothing of the batch landed
    DatedRowLog(path).append([_obs("direct")], recorded_at=LATER)
    assert recover_log(DatedRowLog(path), custody) == []
    assert _entities(path) == ["a", "direct"]
    _run(path, custody, "z", clock=LATER)
    assert _entities(path) == ["a", "direct", "z"]


def test_a_started_entry_without_recorded_at_still_recovers(world, monkeypatch):
    # Journals written before this change do not name the batch's recorded_at.
    path, custody = world
    _kill_mid_batch(world, monkeypatch, lambda b: b[: b.index(b"\n") + 1])
    journal = custody.root / INGEST_JOURNAL
    entries = [json.loads(line) for line in journal.read_text().splitlines()]
    for entry in entries:
        entry.pop("recorded_at", None)
    journal.write_text("".join(json.dumps(e) + "\n" for e in entries))
    [repair] = recover_log(DatedRowLog(path), custody)
    assert repair["rows_removed"] == 1 and repair["rows_expected"] == 3
    assert _entities(path) == ["a"]
    assert recover_log(DatedRowLog(path), custody) == []


def test_a_rollback_needs_the_writer_lock(tmp_path):
    log = DatedRowLog(tmp_path / "rows.jsonl")
    log.append([_obs("a")], recorded_at=NOW)
    with pytest.raises(DatedRowError, match="writer lock"):
        log.roll_back_to(dated_rows.GENESIS)


# -- the journal the recovery reads ----------------------------------------------------------


def test_a_torn_journal_line_is_skipped_and_then_replaced(world):
    path, custody = world
    _run(path, custody, "a")
    journal = custody.root / INGEST_JOURNAL
    whole = journal.read_bytes()
    journal.write_bytes(whole + b'{"event":"star')
    assert len(custody.journal()) == 2
    _run(path, custody, "b", clock=LATER)
    assert len(custody.journal()) == 4 and journal.read_bytes().startswith(whole)
    journal.write_bytes(journal.read_bytes()[:-1])  # complete, only its newline is missing
    _run(path, custody, "b", clock=LATER)
    assert len(custody.journal()) == 5


def test_a_disk_too_full_for_the_journal_still_returns_the_report(world, monkeypatch):
    path, custody = world
    _run(path, custody, "a")
    before, journal = path.read_bytes(), custody.journal()
    with monkeypatch.context() as patch:
        _full_disk(patch, custody.root / INGEST_JOURNAL)
        report = _run(path, custody, "b")
    assert report.incidents == ["halted_no_rows_written", "journal_write_failed"]
    assert path.read_bytes() == before and custody.journal() == journal


def _append_as_v0_152_1(custody, *entries, torn=None):
    """The old plain append: whatever comes after a torn entry runs on from it."""
    with (custody.root / INGEST_JOURNAL).open("ab") as handle:
        if torn is not None:
            handle.write(json.dumps(torn, sort_keys=True).encode()[:-25])
        for entry in entries:
            handle.write(json.dumps(entry, sort_keys=True).encode() + b"\n")


def test_a_legacy_journal_with_a_garbage_middle_line_does_not_stop_ingests(world):
    path, custody = world
    _run(path, custody, "a")
    started, finished = custody.journal()
    _append_as_v0_152_1(custody, finished, torn=finished)
    damaged = (custody.root / INGEST_JOURNAL).read_bytes()
    with pytest.raises(ValueError):
        custody.journal()  # the listing still refuses a damaged journal
    for entity in ("b", "c"):
        report = _run(path, custody, entity, clock=LATER)
        assert (report.status, report.incidents) == ("appended", [JOURNAL_UNREADABLE])
    assert _entities(path) == ["a", "b", "c"]
    assert (custody.root / INGEST_JOURNAL).read_bytes().startswith(damaged)


def test_a_partial_batch_after_an_unreadable_line_is_still_rolled_back(world, monkeypatch):
    path, custody = world
    custody.root.mkdir()
    junk = b'\xff\xfe not utf-8\n[1,2]\n{"event":"sta{"event":"finished"}\n'
    (custody.root / INGEST_JOURNAL).write_bytes(junk)
    _kill_mid_batch(world, monkeypatch, lambda b: b[: b.index(b"\n") + 1])
    # The killed run's report was torn as well; it is the last line and hides no batch.
    _append_as_v0_152_1(custody, torn={"event": "finished", "status": "halted", "error": "x" * 40})
    found = recover_log(DatedRowLog(path), custody)
    assert [e["event"] for e in found] == [JOURNAL_UNREADABLE, "partial_batch_rolled_back"]
    assert found[0]["lines"] == 3 and found[1]["rows_removed"] == 1
    assert _entities(path) == ["a"]


@pytest.mark.parametrize(
    "damage",
    [
        {"rows": None},
        {"rows": "3"},
        {"connector": None},
        {"connector": {}},
        {"started_at": None},
        {"started_at": "yesterday"},
        {"log_head_before": None},
        {"log_head_after": ["x"]},
        {"ingest_id": None},
    ],
)
@pytest.mark.parametrize("missing", [True, False])
def test_a_malformed_started_entry_rolls_nothing_back(world, monkeypatch, damage, missing):
    path, custody = world
    _kill_mid_batch(world, monkeypatch, lambda b: b[: b.index(b"\n") + 1])
    journal = custody.root / INGEST_JOURNAL
    *entries, started = custody.journal()
    assert started["event"] == "started"
    started.update(damage)
    if missing:
        for name in damage:
            del started[name]
    journal.write_text("".join(json.dumps(e) + "\n" for e in [*entries, started]))
    assert recover_log(DatedRowLog(path), custody) == []
    report = _run(path, custody, "z", clock=LATER)
    assert (report.status, report.incidents) == ("appended", [])
    assert _entities(path) == ["a", "b", "z"]


def test_an_unreadable_line_after_the_newest_started_entry_blocks_a_rollback(world, monkeypatch):
    # An old journal: a batch of three that never landed, then a complete batch of one whose
    # own ``started`` entry ran on from a torn line. Only that line says the row is complete.
    path, custody = world
    _kill_mid_batch(world, monkeypatch, lambda b: b"")
    journal = custody.root / INGEST_JOURNAL
    entries = custody.journal()
    for entry in entries:
        entry.pop("recorded_at", None)
    DatedRowLog(path).append([_obs("newer")], recorded_at=NOW)
    newer = {
        **entries[-1],
        "ingest_id": "f" * 32,
        "log_head_after": DatedRowLog(path).head_digest,
        "rows": 1,
    }
    journal.write_bytes(b"")
    _append_as_v0_152_1(custody, *entries)
    readable = journal.read_bytes()
    _append_as_v0_152_1(custody, newer, torn={"event": "finished", "error": "x" * 40})
    before = path.read_bytes()
    found = recover_log(DatedRowLog(path), custody)
    assert found == [{"event": JOURNAL_UNREADABLE, "lines": 1}]
    assert path.read_bytes() == before
    report = _run(path, custody, "z", clock=LATER)
    assert report.status == "appended" and _entities(path) == ["a", "newer", "z"]
    # Without that line the older entry would claim the row: the rule is what protects it.
    path.write_bytes(before)
    journal.write_bytes(readable)
    [repair] = recover_log(DatedRowLog(path), custody)
    assert repair["event"] == "partial_batch_rolled_back" and _entities(path) == ["a"]
