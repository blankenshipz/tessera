"""The derived log index: the same answers as in memory, O(tail) opens, and never ahead."""

from __future__ import annotations

import fcntl
import json
import os
import random
import sqlite3

import pytest

from tessera_control import dated_rows, dated_rows_index
from tessera_control.dated_rows import (
    GENESIS,
    DatedRowError,
    DatedRowLog,
    LogTampered,
    NewObservation,
)
from tessera_control.dated_rows_index import (
    LogIndex,
    from_us,
    index_path,
    rebuild_index,
    utc_us,
    verify_log,
)
from tessera_control.research_read_cursor import files_revision

NOW = "2026-03-01T00:00:00Z"
LATER = "2026-03-02T00:00:00Z"


def _obs(entity, value=1, *, known="2026-01-02T22:00:00Z", event="2026-01-02T21:00:00Z", **more):
    return NewObservation(
        **{
            "entity": entity,
            "field": "close",
            "event_time": event,
            "known_at": known,
            "source": "tests.batch",
            "payload_sha256": "a" * 64,
            "value": value,
        }
        | more
    )


def _random_batches(seed, batches=6, size=40):
    rng = random.Random(seed)
    for number in range(batches):
        yield (
            [
                _obs(
                    f"e{rng.randrange(5)}",
                    rng.choice([None, 1, 2.5, "x", True]),
                    field=rng.choice(["close", "volume"]),
                    event=f"2026-0{rng.randrange(1, 3)}-0{rng.randrange(1, 4)}T21:00:00Z",
                    known=f"2026-02-{rng.randrange(10, 28)}T22:00:0{rng.choice(['0', '0.5'])}Z",
                    source=rng.choice(["tests.batch", "tests.other"]),
                    dimension=rng.choice(["", "d"]),
                )
                for _ in range(size)
            ],
            f"2026-03-0{number + 1}T00:00:00Z",
        )


@pytest.fixture
def path(tmp_path):
    return tmp_path / "rows.jsonl"


@pytest.fixture
def parsed(monkeypatch):
    """The numbers of the log lines parsed from now on."""
    seen = []
    real = dated_rows._parse_line

    def parse(raw, number, prev):
        seen.append(number)
        return real(raw, number, prev)

    monkeypatch.setattr(dated_rows_index, "_parse_line", parse)
    return seen


def _write(path, *entities, use_index=True, at=NOW):
    log = DatedRowLog(path, use_index=use_index)
    log.append([_obs(entity) for entity in entities], recorded_at=at)
    return log


def _entities(log):
    return [row.entity for row in log.rows()]


def _meta(path):
    with sqlite3.connect(index_path(path)) as db:
        return db.execute("SELECT head_digest, entries, file_size FROM meta").fetchone()


# -- times -----------------------------------------------------------------------------------


def test_times_are_integer_microseconds_and_order_fractions(path):
    whole, half = "2026-01-02T22:00:00Z", "2026-01-02T22:00:00.5Z"
    assert half < whole and utc_us(half) - utc_us(whole) == 500_000  # text sorts the wrong way
    assert utc_us("1969-12-31T23:59:59.999999Z") == -1 and utc_us(from_us(-1)) == -1
    log = DatedRowLog(path, use_index=True)
    log.append([_obs("a", 1, known=whole), _obs("a", 2, known=half)], recorded_at=NOW)
    assert log.visible(log.rows().__next__().key).value == 2
    [view] = log.as_of("2026-01-02T22:00:00.4Z")
    assert view.row.value == 1 and view.superseded_at is None
    assert [v.superseded_at for v in log.vintages(NOW)] == [half, None]
    with sqlite3.connect(index_path(path)) as db:
        kinds = "SELECT DISTINCT typeof(event_us), typeof(known_us), typeof(recorded_us) FROM rows"
        assert db.execute(kinds).fetchall() == [("integer",) * 3]
        assert db.execute("PRAGMA user_version").fetchone() == (1,)


# -- parity ----------------------------------------------------------------------------------


@pytest.mark.parametrize("late_arrival", ["restamp", "keep_source"])
@pytest.mark.parametrize("seed", range(3))
def test_indexed_and_in_memory_logs_are_the_same_log(tmp_path, monkeypatch, seed, late_arrival):
    monkeypatch.setattr(dated_rows_index, "PRIOR_BATCH_KEYS", 7)  # plans cross batches
    monkeypatch.setattr(dated_rows_index, "INDEX_BATCH_ROWS", 9)
    plain = DatedRowLog(tmp_path / "plain.jsonl", use_index=False)
    indexed = DatedRowLog(tmp_path / "indexed.jsonl", use_index=True)
    for batch, at in _random_batches(seed):
        results = [
            log.append(batch, recorded_at=at, late_arrival=late_arrival) for log in (plain, indexed)
        ]
        assert results[0] == results[1]
    assert plain.path.read_bytes() == indexed.path.read_bytes()
    rebuild_index(indexed.path)
    for log in (indexed, DatedRowLog(indexed.path, use_index=True)):
        log.reload()
        assert len(log) == len(plain) and log.head_digest == plain.head_digest
        assert list(log.rows()) == list(plain.rows())
        assert log.keys() == plain.keys()
        assert log.keys("tests.other") == plain.keys("tests.other")
        assert log.knowable_through() == plain.knowable_through()
        assert set(log.chain_heads()) == plain.chain_heads()
        for head in (GENESIS, *list(plain.chain_heads())[:4], "f" * 64):
            assert log.rows_after(head) == plain.rows_after(head)
        for key in plain.keys():
            assert log.releases(key) == plain.releases(key)
        for at in ("2026-02-15T22:00:00Z", "2026-02-20T22:00:00.5Z", NOW):
            for more in ({}, {"recorded_by": LATER}, {"fields": ["close"], "entities": ["e1"]}):
                assert log.as_of(at, **more) == plain.as_of(at, **more)
                assert log.vintages(at, **more) == plain.vintages(at, **more)
                wanted = {"source": "tests.other", "event_us": (utc_us(NOW) - 10**13, None)}
                assert list(log.iter_partitions(at, **more, **wanted)) == list(
                    plain.iter_partitions(at, **more, **wanted)
                )
    assert indexed.vintages() == plain.vintages()


def test_the_threshold_picks_the_mode_and_small_logs_have_no_index(path, monkeypatch):
    _write(path, "a", use_index=None)
    assert DatedRowLog(path)._store is None and not index_path(path).exists()
    monkeypatch.setattr(dated_rows, "INDEX_THRESHOLD_BYTES", path.stat().st_size)
    log = DatedRowLog(path)
    assert log._store is not None and index_path(path).name == "rows.idx.sqlite"
    assert _entities(log) == ["a"]


# -- opening ---------------------------------------------------------------------------------


def test_a_forced_index_starts_with_the_first_writer_not_with_a_reader(tmp_path):
    path = tmp_path / "logs" / "rows.jsonl"
    log = DatedRowLog(path, use_index=True)
    assert len(log) == 0 and list(log.rows()) == [] and not path.parent.exists()
    log.append([_obs("a")], recorded_at=NOW)
    assert log._store is not None and _meta(path) == (log.head_digest, 1, path.stat().st_size)


def test_an_unchanged_log_reads_one_line_and_a_longer_one_only_its_tail(path, parsed):
    _write(path, "a", "b", "c")
    parsed.clear()
    log = DatedRowLog(path, use_index=True)
    assert parsed == [3] and len(log) == 3
    _write(path, "d", "e", use_index=False, at=LATER)  # brings the index along, in memory mode
    index_state = _meta(path)
    assert index_state == (verify_log(path).log_head, 5, path.stat().st_size)
    index = LogIndex(path)  # a writer that knows no index leaves it behind the file
    index.open(locked=True)
    index.truncate(3)
    index.close()
    parsed.clear()
    log = DatedRowLog(path, use_index=True)
    assert parsed == [3, 4, 5] and _entities(log) == ["a", "b", "c", "d", "e"]
    assert _meta(path) == index_state


def _shorten(path):
    path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:2]))


def _edit_last(path):
    path.write_bytes(path.read_bytes()[:-300] + path.read_bytes()[-300:].replace(b":1", b":7"))


def _edit_tail(path):
    whole = path.read_bytes()
    _write(path, "z", use_index=False, at=LATER)
    index = LogIndex(path)
    index.open(locked=True)
    index.truncate(3)
    index.close()
    path.write_bytes(whole + path.read_bytes()[len(whole) :].replace(b'"value":1', b'"value":7'))


def _wrong_meta(path):
    with sqlite3.connect(index_path(path)) as db:
        db.execute("UPDATE meta SET entries=2")


def _newer_index(path):
    with sqlite3.connect(index_path(path)) as db:
        db.execute("PRAGMA user_version=99")


def _garbage_index(path):
    for suffix in ("-wal", "-shm"):
        index_path(path).with_name(index_path(path).name + suffix).unlink(missing_ok=True)
    index_path(path).write_bytes(b"not a database" * 200)


@pytest.mark.parametrize(
    ("damage", "log_is_sound"),
    [
        (_shorten, True),
        (_edit_last, False),
        (_edit_tail, False),
        (_wrong_meta, True),
        (_newer_index, True),
        (_garbage_index, True),
    ],
)
def test_anything_else_is_tampered_until_the_index_is_rebuilt(path, damage, log_is_sound):
    _write(path, "a", "b", "c").close()
    damage(path)
    content = path.read_bytes()
    with pytest.raises(LogTampered):
        DatedRowLog(path, use_index=True)
    if log_is_sound:
        rebuilt = rebuild_index(path)
        assert (rebuilt.log_head, rebuilt.log_entries, rebuilt.file_size) == _meta(path)
        log = DatedRowLog(path, use_index=True)
        assert list(log.rows()) == list(DatedRowLog(path, use_index=False).rows())
    else:
        with pytest.raises(LogTampered):
            rebuild_index(path)
    assert path.read_bytes() == content


def test_an_edit_in_the_middle_is_found_when_read_and_by_verify_log(path):
    log = _write(path, "a", "b", "c")
    whole = log.verify_log()
    assert (whole.log_head, whole.log_entries) == (log.head_digest, 3)
    lines = path.read_bytes().splitlines(keepends=True)
    lines[1] = lines[1].replace(b'"value":1', b'"value":7')
    path.write_bytes(b"".join(lines))
    log = DatedRowLog(path, use_index=True)  # only the last line is looked at
    key = ("b", "close", "2026-01-02T21:00:00Z", "")
    for read in (lambda: log.releases(key), lambda: log.as_of(NOW), log.verify_log):
        with pytest.raises(LogTampered, match="2"):
            read()
    with pytest.raises(LogTampered, match="line 2"):
        verify_log(path)


def _tamper(path, statement, *values):
    """Change the closed index the way someone with write access to the data root could."""
    with sqlite3.connect(index_path(path)) as db:
        assert db.execute(statement, values).rowcount == 1


@pytest.mark.parametrize("seq", [1, 2, 3])
def test_a_deleted_index_row_is_tampering_on_open(path, seq):
    _write(path, "a", "b", "c").close()
    opened = DatedRowLog(path, use_index=True)  # before the change
    _tamper(path, "DELETE FROM rows WHERE seq=?", seq)
    with pytest.raises(LogTampered):
        DatedRowLog(path, use_index=True)
    with pytest.raises(LogTampered, match="index"):
        opened.verify_log()
    assert rebuild_index(path).log_entries == 3
    assert _entities(DatedRowLog(path, use_index=True)) == ["a", "b", "c"]


def test_a_row_moved_below_the_first_line_does_not_make_up_the_count(path):
    _write(path, "a", "b", "c").close()
    _tamper(path, "UPDATE rows SET seq=0 WHERE seq=2")
    with pytest.raises(LogTampered):
        DatedRowLog(path, use_index=True)


@pytest.mark.parametrize("known", ["2026-01-01T00:00:00Z", "2026-02-27T00:00:00Z"])
def test_a_shifted_known_time_in_the_index_never_answers_a_view(path, known):
    """Earlier would show a release too soon; later would hide one that was known."""
    log = DatedRowLog(path, use_index=True)
    at = "2026-01-15T00:00:00Z"
    log.append([_obs("a"), _obs("b", known="2026-02-01T00:00:00Z"), _obs("c")], recorded_at=NOW)
    assert [view.row.entity for view in log.as_of(at)] == ["a", "c"]
    log.close()
    _tamper(path, "UPDATE rows SET known_us=? WHERE seq=2", utc_us(known))
    log = DatedRowLog(path, use_index=True)  # the count and the last line are as they were
    key = ("b", "close", "2026-01-02T21:00:00Z", "")
    for read in (
        lambda: log.as_of(at),
        lambda: log.vintages(at),
        lambda: list(log.iter_partitions(at)),
        lambda: log.releases(key),
        lambda: list(log.rows()),
        log.verify_log,
    ):
        with pytest.raises(LogTampered, match="line 2"):
            read()
    verify_log(path)  # the log itself is sound


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("entity", "z"),
        ("field", "open"),
        ("event_time", "2026-01-03T21:00:00Z"),
        ("dimension", "d"),
        ("event_us", 0),
        ("recorded_us", 0),
        ("release", 2),
        ("source", "tests.other"),
        ("retracted", 1),
        ("offset", 1),
        ("length", 1),
        ("digest", "f" * 64),
    ],
)
def test_every_index_column_is_checked_against_the_line(path, column, value):
    _write(path, "a", "b", "c").close()
    _tamper(path, f"UPDATE rows SET {column}=? WHERE seq=2", value)
    log = DatedRowLog(path, use_index=True)
    for read in (lambda: log.as_of(NOW), log.verify_log):
        with pytest.raises(LogTampered):
            read()


@pytest.mark.parametrize("column", ["max_known_us", "max_recorded_us"])
def test_verify_log_checks_the_index_totals(path, column):
    _write(path, "a", "b").close()
    _tamper(path, f"UPDATE meta SET {column}=0")
    with pytest.raises(LogTampered, match="index"):
        DatedRowLog(path, use_index=True).verify_log()


def test_a_release_the_index_moved_to_another_key_is_missed(path):
    log = _write(path, "a", "b")
    log.append([_obs("a", 2, known="2026-01-03T00:00:00Z")], recorded_at=LATER)
    log.append([_obs("c")], recorded_at=LATER)
    log.close()
    _tamper(path, "UPDATE rows SET entity='z' WHERE seq=1")
    log = DatedRowLog(path, use_index=True)
    with pytest.raises(LogTampered, match="lacks a release"):
        log.releases(("a", "close", "2026-01-02T21:00:00Z", ""))


def test_an_empty_indexed_log_opens_and_verifies(path):
    path.write_bytes(b"")
    log = DatedRowLog(path, use_index=True)
    assert _meta(path) == (GENESIS, 0, 0)
    assert log.as_of(NOW) == [] and log.verify_log().log_entries == 0
    log.close()
    assert len(DatedRowLog(path, use_index=True)) == 0
    with sqlite3.connect(index_path(path)) as db:
        values = (0, "a", "f", "t", "", 0, 0, 0, 1, "s", 0, 0, 0, "x")
        db.execute(f"INSERT INTO rows VALUES ({','.join('?' * 14)})", values)
    with pytest.raises(LogTampered):
        DatedRowLog(path, use_index=True)


def test_verify_log_ignores_lines_appended_since_the_log_was_opened(path):
    log = _write(path, "a", "b")
    _write(path, "c", at=LATER).close()
    assert (len(log), log.verify_log().log_entries) == (2, 3)


def test_verify_log_streams_and_reports_a_torn_tail(path):
    log = _write(path, "a", "b", use_index=False)
    path.write_bytes(path.read_bytes() + b'{"torn')
    found = log.verify_log()
    assert (found.log_entries, found.torn_tail_bytes) == (2, 6)
    assert verify_log(path.with_name("none.jsonl")).log_head == GENESIS
    other = _write(path.with_name("other.jsonl"), "x", "y", use_index=False)
    path.write_bytes(other.path.read_bytes())
    with pytest.raises(LogTampered, match="opened at"):  # a sound chain, but not this one
        log.verify_log()


# -- planning --------------------------------------------------------------------------------


def test_plan_reads_priors_in_batches(path, monkeypatch):
    monkeypatch.setattr(dated_rows_index, "PRIOR_BATCH_KEYS", 2)
    log = _write(path, *"abcde")
    asked = []
    real = LogIndex.releases
    monkeypatch.setattr(
        LogIndex, "releases", lambda self, keys: asked.append(len(keys)) or real(self, keys)
    )
    again = [_obs(e, 2, known="2026-01-03T00:00:00Z") for e in "edcba"] + [_obs("a")]
    result = log.plan(again, recorded_at=LATER)
    assert asked == [2, 2, 1]
    assert [row.release for row in result.appended] == [2] * 5 and result.unchanged == 1


def test_a_key_the_index_cannot_hold_is_refused_before_anything_is_written(path):
    log = _write(path, "a")
    before = path.read_bytes()
    with pytest.raises(DatedRowError, match="Unicode"):
        log.append([_obs("\ud800")], recorded_at=LATER)
    assert path.read_bytes() == before and len(log) == 1


def test_chain_heads_are_looked_up(path):
    log = _write(path, "a", "b")
    first = log.head_digest
    log.append([_obs("c")], recorded_at=LATER)
    heads = log.chain_heads()
    assert first in heads and log.head_digest in heads and len(heads) == 3
    assert GENESIS not in heads and "0" not in heads and None not in heads


# -- crash safety ----------------------------------------------------------------------------


def test_a_failed_append_leaves_file_and_index_as_they_were(path, monkeypatch):
    log = _write(path, "a")
    before, meta = path.read_bytes(), _meta(path)
    real = os.write

    def full(fd, data):
        if not os.path.samestat(os.fstat(fd), os.stat(path)):
            return real(fd, data)
        real(fd, bytes(data)[:60])
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(dated_rows.os, "write", full)
        with pytest.raises(OSError, match="disk full"):
            log.append([_obs("b")], recorded_at=LATER)
    assert path.read_bytes() == before and _meta(path) == meta
    log.append([_obs("b")], recorded_at=LATER)
    assert _entities(DatedRowLog(path, use_index=True)) == ["a", "b"]


def test_an_index_failure_after_the_fsync_does_not_fail_the_append(path, monkeypatch):
    log = _write(path, "a")
    with monkeypatch.context() as patch:

        def fail(self):
            raise DatedRowError("synthetic index failure")

        patch.setattr(LogIndex, "catch_up", fail)
        with pytest.raises(DatedRowError):  # opening needs the index ...
            DatedRowLog(path, use_index=True)
    with log.locked():  # ... but an append that already reached the disk does not
        result = log.plan([_obs("b")], recorded_at=LATER)
        with monkeypatch.context() as patch:
            patch.setattr(LogIndex, "catch_up", fail)
            log.write(result)
        assert _meta(path)[1] == 1
        assert log.head_digest == verify_log(path).log_head
        assert len(log) == 2 and _entities(log) == ["a", "b"]  # caught up on the next read
    assert _meta(path)[1] == 2


@pytest.mark.parametrize("use_index", [True, False])
@pytest.mark.parametrize(("cut", "kept"), [(40, ["a"]), (1, ["a", "b"])])
def test_the_next_writer_repairs_the_tail_and_the_index(path, use_index, cut, kept):
    _write(path, "a").close()
    behind = _meta(path)
    index_free = path.with_name("copy.jsonl")
    index_free.write_bytes(path.read_bytes())
    _write(index_free, "b", use_index=False, at=LATER)
    torn = index_free.read_bytes()[:-cut]
    path.write_bytes(torn)  # what a writer killed during its append leaves
    reader = DatedRowLog(path, use_index=True)
    assert _entities(reader) == ["a"] and reader.torn_tail_bytes > 0
    assert path.read_bytes() == torn and _meta(path) == behind
    log = DatedRowLog(path, use_index=use_index)
    with log.locked():
        [repair] = log.tail_repairs
        assert _entities(log) == kept and repair["log_head"] == log.head_digest
        assert repair["log_size"] == path.stat().st_size
    assert _meta(path) == (log.head_digest, len(kept), path.stat().st_size)


@pytest.mark.parametrize("use_index", [True, False])
def test_a_rollback_truncates_the_index_before_the_file(path, use_index, monkeypatch):
    _write(path, "a").close()
    head, size = verify_log(path).log_head, path.stat().st_size
    _write(path, "b", "c", at=LATER).close()
    seen = []
    real = LogIndex.truncate

    def truncate(self, entries):
        seen.append((entries, path.stat().st_size > size))
        real(self, entries)

    monkeypatch.setattr(LogIndex, "truncate", truncate)
    reader = DatedRowLog(path, use_index=True)
    log = DatedRowLog(path, use_index=use_index)
    with log.locked():
        assert log.roll_back_to(head) == 2 and _entities(log) == ["a"]
        assert log.roll_back_to(head) == 0
        with pytest.raises(DatedRowError, match="does not hold"):
            log.roll_back_to("f" * 64)
    assert seen == [(1, True)] and _meta(path) == (head, 1, size)
    with pytest.raises(DatedRowError, match="reload"):  # never half of the old state
        reader.rows_after(GENESIS)
    log.append([_obs("d")], recorded_at=LATER)
    assert _entities(DatedRowLog(path, use_index=True)) == ["a", "d"]


def test_an_interrupted_build_is_finished_by_the_next_open(path, monkeypatch, parsed):
    _write(path, *"abcdef", use_index=False)
    monkeypatch.setattr(dated_rows_index, "INDEX_BATCH_ROWS", 2)
    real = LogIndex._store

    def killed(self, batch, *, final):
        if batch[0].seq > 2:
            raise KeyboardInterrupt
        real(self, batch, final=final)

    with monkeypatch.context() as patch:
        patch.setattr(LogIndex, "_store", killed)
        with pytest.raises(KeyboardInterrupt):
            DatedRowLog(path, use_index=True)
    assert _meta(path)[1] == 2
    monkeypatch.setattr(dated_rows_index, "LOCK_WAIT_SECONDS", 0)
    with path.with_name("rows.jsonl.lock").open("a") as handle:  # part of an index is no index
        fcntl.flock(handle, fcntl.LOCK_EX)
        with pytest.raises(DatedRowError, match="retry"):
            DatedRowLog(path, use_index=True)
    parsed.clear()
    log = DatedRowLog(path, use_index=True)
    assert parsed == [2, 3, 4, 5, 6] and len(log) == 6


def test_a_reader_beside_a_live_writer_sees_the_state_before_the_batch(path):
    _write(path, "a").close()
    before = _meta(path)
    ahead = path.with_name("ahead.jsonl")
    ahead.write_bytes(path.read_bytes())
    _write(ahead, "b", use_index=False, at=LATER)
    writer = DatedRowLog(path, use_index=True)
    with writer.locked():
        path.write_bytes(ahead.read_bytes())  # written, not yet known to stay
        assert _entities(DatedRowLog(path, use_index=True)) == ["a"]
        assert _meta(path) == before
    assert _entities(DatedRowLog(path, use_index=True)) == ["a", "b"]


def test_an_open_log_is_a_snapshot(path):
    log = _write(path, "a")
    _write(path, "b", at=LATER)
    assert _entities(log) == ["a"] and len(log) == 1 and len(log.chain_heads()) == 1
    log.reload()
    assert _entities(log) == ["a", "b"]


# -- read cursors ----------------------------------------------------------------------------


def test_index_and_segment_files_do_not_move_a_pinned_cursor(tmp_path):
    folder = tmp_path / "logs" / "tests.batch"
    folder.mkdir(parents=True)
    path = folder / "rows.jsonl"
    _write(path, "a", use_index=False)
    cut = tmp_path / "cuts" / "x" / "segments"
    cut.mkdir(parents=True)
    pinned = files_revision(tmp_path)
    log = DatedRowLog(path, use_index=True)
    assert index_path(path).exists() and files_revision(tmp_path) == pinned
    log.close()
    for file in folder.glob("rows.idx.sqlite*"):
        file.unlink()
    rebuild_index(path)
    for suffix in ("-wal", "-shm", "-journal"):
        (tmp_path / f"rows.idx.sqlite{suffix}").write_bytes(b"x")
    (tmp_path / "segments" / "ab").mkdir(parents=True)
    (tmp_path / "segments" / "ab" / ("ab" * 32)).write_bytes(b"x")
    assert files_revision(tmp_path) == pinned
    (cut / "listed").write_bytes(b"x")  # only the store at the root is left out
    moved = files_revision(tmp_path)
    assert moved != pinned
    log.append([_obs("b")], recorded_at=LATER)
    assert files_revision(tmp_path) != moved
    assert json.loads(path.read_bytes().splitlines()[-1])["row"]["entity"] == "b"
