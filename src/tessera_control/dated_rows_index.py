"""The derived index of a dated-row log: ``rows.idx.sqlite`` beside ``rows.jsonl``.

The JSON Lines file stays the only authority. The index holds, per line, its key, its times as
integer microseconds, its place in the file and its digest, so a large log can be opened, planned
against and cut without holding it in memory. It can be deleted or rebuilt at any time.

Times are integers because ``UTC_TIME_PATTERN`` allows optional fractional seconds:
``...00.5Z`` sorts before ``...00Z`` as text.

**Opening parses only the tail.** When the file has the indexed size and its last indexed line
still has the indexed head digest, no other line is read. When the file is longer, only the new
bytes are parsed and chain-verified from the indexed head. Anything else (a shorter file, another
last line, an index that contradicts itself or lacks a row) is ``LogTampered`` until
``rebuild_index``. The index's rows are counted on open, which reads the index and not the log.

**The index finds lines; it does not answer for them.** Every line read through it is re-hashed and
compared with all the columns that selected it, and what was known or recorded by a time is decided
from the lines, so a changed time cannot move a release into or out of a view. An edit in the
middle of the file, or a changed key, event time or source that hides a line, is not seen on open.
``DatedRowLog.verify_log`` finds both: it streams the whole chain and compares every index row.

**Crash safety.** The index changes only under the log's writer lock. An append reaches the file
first and the index second; a rollback reaches the index first and the file second. A crash in
between leaves the index behind the file, which the next open catches up, never ahead of it.
An incomplete last line is never indexed.

**Concurrency.** An object reads the log as it was when it was opened: later rows are filtered by
``seq``, and an index that was rolled back or rebuilt since (another ``generation``) refuses.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from itertools import groupby, islice
from pathlib import Path
from typing import Any, BinaryIO

from .dated_rows import (
    GENESIS,
    DatedRow,
    DatedRowError,
    Key,
    LogTampered,
    _parse_line,
    parse_utc,
)

INDEX_NAME_SUFFIX = ".idx.sqlite"
INDEX_SCHEMA_VERSION = 1  # ``PRAGMA user_version``
INDEX_BATCH_ROWS = 50_000  # lines indexed per transaction
PRIOR_BATCH_KEYS = 50_000  # keys whose releases ``plan`` holds at a time
LOCK_WAIT_SECONDS = 30.0  # how long a reader waits for a writer that is building the index
_BUSY_SECONDS = 30.0
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)
_MAX_US = 2**63 - 1
_ENVIRONMENTAL = {5, 6, 8, 10, 13, 14}  # busy, locked, read-only, I/O, full, cannot open

_SCHEMA = (
    """CREATE TABLE rows (
    seq INTEGER PRIMARY KEY, entity TEXT NOT NULL, field TEXT NOT NULL,
    event_time TEXT NOT NULL, dimension TEXT NOT NULL, event_us INTEGER NOT NULL,
    known_us INTEGER NOT NULL, recorded_us INTEGER NOT NULL, release INTEGER NOT NULL,
    source TEXT NOT NULL, retracted INTEGER NOT NULL, offset INTEGER NOT NULL,
    length INTEGER NOT NULL, digest TEXT NOT NULL)""",
    "CREATE UNIQUE INDEX rows_by_key ON rows(entity, field, event_time, dimension, release)",
    "CREATE INDEX rows_by_digest ON rows(digest)",
    "CREATE INDEX rows_by_event ON rows(event_us, known_us, recorded_us)",
    """CREATE TABLE meta (
    id INTEGER PRIMARY KEY CHECK (id = 1), head_digest TEXT NOT NULL, entries INTEGER NOT NULL,
    file_size INTEGER NOT NULL, max_known_us INTEGER, max_recorded_us INTEGER,
    complete INTEGER NOT NULL, generation TEXT NOT NULL)""",
)
_ROW_COLUMNS = (
    "entity, field, event_time, dimension, event_us, known_us, recorded_us, release, source, "
    "retracted"
)
_PLACE = f"seq, offset, length, digest, {_ROW_COLUMNS}"  # what ``LogIndex._row_at`` takes
_META = "head_digest, entries, file_size, max_known_us, max_recorded_us, complete, generation"


def utc_us(value: str | datetime) -> int:
    """Integer microseconds since 1970-01-01T00:00:00Z of a ``...Z`` text or aware datetime."""
    instant = parse_utc(value) if isinstance(value, str) else value
    return (instant - _EPOCH) // _MICROSECOND


def from_us(value: int) -> datetime:
    return _EPOCH + timedelta(microseconds=value)


def _columns(row: DatedRow) -> tuple[Any, ...]:
    """What the index holds of a row besides its place, in ``_ROW_COLUMNS`` order."""
    return (
        *row.key,
        utc_us(row.event_time),
        utc_us(row.known_at),
        utc_us(row.recorded_at),
        row.release,
        row.source,
        int(row.retracted),
    )


def index_path(log_path: str | os.PathLike[str]) -> Path:
    """``rows.jsonl`` -> ``rows.idx.sqlite``."""
    return Path(log_path).with_suffix(INDEX_NAME_SUFFIX)


def _month_after(us: int) -> int:
    """The first microsecond of the UTC month after the one holding ``us``."""
    at = from_us(us)
    if (at.year, at.month) == (9999, 12):
        return _MAX_US
    year, month = (at.year + 1, 1) if at.month == 12 else (at.year, at.month + 1)
    return utc_us(datetime(year, month, 1, tzinfo=UTC))


@dataclass
class Tail:
    """What follows the last complete line: nothing, or an incomplete last line."""

    kind: str | None = None  # torn_line_dropped, or newline_added for a whole line without one
    start: int = 0
    raw: bytes = b""


@dataclass(frozen=True)
class _Line:
    seq: int
    offset: int
    length: int
    row: DatedRow
    digest: str


def _lines(handle: BinaryIO, tail: Tail, *, seq: int, prev: str, offset: int) -> Iterator[_Line]:
    """Chain-verified complete lines from ``offset`` on; ``tail`` gets the incomplete one."""
    handle.seek(offset)
    for raw in handle:
        seq += 1
        parsed = _parse_line(raw, seq, prev)
        if not raw.endswith(b"\n"):
            kind = "torn_line_dropped" if parsed is None else "newline_added"
            tail.kind, tail.start, tail.raw = kind, offset, raw
            return
        row, prev = parsed
        yield _Line(seq, offset, len(raw), row, prev)
        offset += len(raw)


@dataclass(frozen=True)
class LogVerification:
    """A full pass over the hash chain."""

    log_head: str
    log_entries: int
    file_size: int  # of the complete lines
    torn_tail_bytes: int


def verify_log(
    path: str | os.PathLike[str],
    *,
    expect: Iterable[tuple[int, str]] = (),
    index: LogIndex | None = None,
) -> LogVerification:
    """Verify every complete line's place, digest and row contract in constant memory.

    ``expect`` lists ``(entries, head)`` states the chain must pass through. ``index`` is the
    log's open index, whose every row must then be what its line says. Release numbers need every
    key at once, so they are checked where lines are indexed or loaded, not here."""
    head, entries, size, tail = GENESIS, 0, 0, Tail()
    unmet = set(expect) - {(0, GENESIS)}
    with contextlib.ExitStack() as stack:
        check = None if index is None else stack.enter_context(index.comparing())
        with contextlib.suppress(FileNotFoundError), Path(path).open("rb") as handle:
            for line in _lines(handle, tail, seq=0, prev=GENESIS, offset=0):
                head, entries, size = line.digest, line.seq, line.offset + line.length
                unmet.discard((entries, head))
                if check is not None:
                    check(line)
    if unmet:
        raise LogTampered("the log no longer holds a state it was opened at or cut from")
    return LogVerification(head, entries, size, len(tail.raw))


@contextlib.contextmanager
def _writer_lock(log_path: Path, *, wait: float | None) -> Iterator[bool]:
    """The log's writer lock (``DatedRowLog.lock_path``). ``wait`` None blocks; otherwise try
    for that many seconds and yield whether it is held."""
    with log_path.with_name(log_path.name + ".lock").open("a") as handle:
        held = False
        deadline = time.monotonic() + (wait or 0)
        while not held:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait is None else fcntl.LOCK_NB))
                held = True
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
        try:
            yield held
        finally:
            if held:
                fcntl.flock(handle, fcntl.LOCK_UN)


@contextlib.contextmanager
def _database_errors() -> Iterator[None]:
    """SQLite's errors as this module's: damage is ``LogTampered``, the rest is not."""
    try:
        yield
    except sqlite3.Error as error:
        code = (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF
        if code in _ENVIRONMENTAL:
            raise DatedRowError(f"the log index is unavailable: {error}") from error
        raise LogTampered(f"the log index is damaged ({error}); rebuild it") from error
    except UnicodeEncodeError as error:
        raise DatedRowError("a key holds text that is not valid Unicode") from error


class LogIndex:
    """One log's index. ``open`` first; methods that change it need the log's writer lock."""

    def __init__(self, log_path: str | os.PathLike[str]):
        self.log_path = Path(log_path)
        self.path = index_path(log_path)
        self.head, self.entries, self.file_size = GENESIS, 0, 0
        self.max_known_us: int | None = None
        self.max_recorded_us: int | None = None
        self.complete = False
        self.generation = ""
        self._db: sqlite3.Connection | None = None
        self._mutex = threading.Lock()  # one read at a time on the shared connection

    # -- opening and changing ----------------------------------------------------------------

    def open(self, *, locked: bool) -> Tail:
        """Apply the module's open rule. ``locked``: the caller holds the writer lock.

        Without it the lock is tried. While a writer holds it, the index as committed is used:
        the writer's unfinished batch may still be rolled back and must not be indexed."""
        with _database_errors():
            if locked:
                return self._synced()
            with _writer_lock(self.log_path, wait=0) as held:
                if held:
                    return self._synced()
            if self._attached():
                return Tail()
            with _writer_lock(self.log_path, wait=LOCK_WAIT_SECONDS) as held:
                if held:
                    return self._synced()
            raise DatedRowError("the log is being written and has no index yet; retry later")

    def close(self) -> None:
        if self._db is not None:
            self._db.close()
            self._db = None

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(
            self.path, timeout=_BUSY_SECONDS, isolation_level=None, check_same_thread=False
        )
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
        except BaseException:
            db.close()
            raise
        return db

    @contextlib.contextmanager
    def _writing(self) -> Iterator[sqlite3.Connection]:
        with self._mutex:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    def _create(self) -> None:
        """Empty tables, replacing whatever this file held."""
        with self._writing() as db:
            db.execute("DROP TABLE IF EXISTS rows")
            db.execute("DROP TABLE IF EXISTS meta")
            for statement in _SCHEMA:
                db.execute(statement)
            db.execute(
                "INSERT INTO meta VALUES (1, ?, 0, 0, NULL, NULL, 0, ?)",
                (GENESIS, uuid.uuid4().hex),
            )
            db.execute(f"PRAGMA user_version={INDEX_SCHEMA_VERSION}")

    def _read_meta(self) -> None:
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version != INDEX_SCHEMA_VERSION:
            raise LogTampered(f"the log index has version {version}; rebuild it")
        row = self._db.execute(f"SELECT {_META} FROM meta").fetchone()
        if row is None:
            raise LogTampered("the log index has no head; rebuild it")
        (
            self.head,
            self.entries,
            self.file_size,
            self.max_known_us,
            self.max_recorded_us,
            complete,
            self.generation,
        ) = row
        self.complete = bool(complete)

    def _attached(self) -> bool:
        """Use a complete index as it is, for a reader beside a live writer."""
        if not self.path.exists():
            return False
        self.close()
        self._db = self._connect()
        for attempt in range(3):
            if self._is_new():
                return False
            self._read_meta()
            if not self.complete:
                return False
            try:
                self._check_anchor()
                return True
            except LogTampered:
                # A rollback shortens the index, then the file: look again before believing it.
                if attempt == 2:
                    raise
                time.sleep(0.05)
        return False

    def _is_new(self) -> bool:
        tables = self._db.execute("SELECT count(*) FROM sqlite_schema").fetchone()[0]
        return tables == 0

    def _synced(self) -> Tail:
        self.close()
        self._db = self._connect()
        if self._is_new():
            self._create()
        self._read_meta()
        self._check_anchor()
        return self.catch_up()

    def _check_anchor(self) -> None:
        """The file still holds the last indexed line where the index says it is."""
        try:
            size = self.log_path.stat().st_size
        except FileNotFoundError:
            size = 0
        if size < self.file_size:
            raise LogTampered(
                f"the log has {size} bytes, fewer than the {self.file_size} indexed: "
                "it was cut, or the index is not its own (rebuild it)"
            )
        last = self._db.execute(
            f"SELECT (SELECT count(*) FROM rows), (SELECT min(seq) FROM rows), {_PLACE} "
            "FROM rows ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        if last is None:
            sound = (self.head, self.entries, self.file_size) == (GENESIS, 0, 0)
        else:
            count, first, seq, offset, length, digest = last[:6]
            # Lines are numbered from 1 without gaps, so a deleted row shows in the count.
            sound = (count, first, seq) == (self.entries, 1, self.entries) and (
                offset + length,
                digest,
            ) == (self.file_size, self.head)
        if not sound:
            raise LogTampered("the log index contradicts itself; rebuild it")
        if last is not None:
            with self.log_path.open("rb") as handle:
                self._row_at(handle.fileno(), *last[2:])

    def catch_up(self) -> Tail:
        """Index the complete lines after the indexed ones. Needs the writer lock."""
        tail = Tail()
        try:
            size = self.log_path.stat().st_size
        except FileNotFoundError:
            size = 0
        with _database_errors():
            if size == self.file_size:
                if not self.complete:
                    self._store([], final=True)
                return tail
            with self.log_path.open("rb") as handle:
                lines = _lines(
                    handle, tail, seq=self.entries, prev=self.head, offset=self.file_size
                )
                batch = list(islice(lines, INDEX_BATCH_ROWS))
                while True:
                    following = list(islice(lines, INDEX_BATCH_ROWS))
                    self._store(batch, final=not following)
                    if not following:
                        return tail
                    batch = following

    def _store(self, batch: list[_Line], *, final: bool) -> None:
        with self._writing() as db:
            counts = self._counts(db, dict.fromkeys(line.row.key for line in batch))
            records = []
            known, recorded = self.max_known_us, self.max_recorded_us
            for line in batch:
                row = line.row
                expected = counts[row.key] = counts[row.key] + 1
                if row.release != expected:
                    raise LogTampered(f"line {line.seq} has release {row.release}, not {expected}")
                columns = _columns(row)
                known_us, recorded_us = columns[5:7]
                known = known_us if known is None else max(known, known_us)
                recorded = recorded_us if recorded is None else max(recorded, recorded_us)
                records.append((line.seq, *columns, line.offset, line.length, line.digest))
            db.executemany(f"INSERT INTO rows VALUES ({','.join('?' * 14)})", records)
            head, entries, size = self.head, self.entries, self.file_size
            if batch:
                last = batch[-1]
                head, entries, size = last.digest, last.seq, last.offset + last.length
            db.execute(
                "UPDATE meta SET head_digest=?, entries=?, file_size=?, max_known_us=?, "
                "max_recorded_us=?, complete=?",
                (head, entries, size, known, recorded, int(final)),
            )
        self.head, self.entries, self.file_size = head, entries, size
        self.max_known_us, self.max_recorded_us, self.complete = known, recorded, final

    def size_at(self, entries: int) -> int:
        """The file size after ``entries`` lines."""
        if entries == 0:
            return 0
        with self._reading() as db:
            place = db.execute(f"SELECT {_PLACE} FROM rows WHERE seq=?", (entries,)).fetchone()
        if place is None:
            raise DatedRowError("the log index does not hold that many lines")
        with self.log_path.open("rb") as handle:
            self._row_at(handle.fileno(), *place)  # the file is cut here: never at a wrong place
        return place[1] + place[2]

    def truncate(self, entries: int) -> None:
        """Forget every line after ``entries``. Call it before the file itself is cut."""
        size = self.size_at(entries)
        with _database_errors():
            with self._writing() as db:
                db.execute("DELETE FROM rows WHERE seq > ?", (entries,))
                head = db.execute("SELECT digest FROM rows WHERE seq=?", (entries,)).fetchone()
                latest = db.execute("SELECT max(known_us), max(recorded_us) FROM rows").fetchone()
                db.execute(
                    "UPDATE meta SET head_digest=?, entries=?, file_size=?, max_known_us=?, "
                    "max_recorded_us=?, generation=?",
                    (
                        GENESIS if head is None else head[0],
                        entries,
                        size,
                        *latest,
                        uuid.uuid4().hex,
                    ),
                )
            self._read_meta()

    def rebuild(self) -> Tail:
        """Verify the whole log and index it again. Needs the writer lock."""
        self.close()
        try:
            self._db = self._connect()
            self._create()
        except sqlite3.DatabaseError as error:
            if (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF in _ENVIRONMENTAL:
                raise DatedRowError(f"the log index is unavailable: {error}") from error
            # Not a usable database: nothing in it can be reset in place.
            self.close()
            for suffix in ("", "-wal", "-shm", "-journal"):
                Path(f"{self.path}{suffix}").unlink(missing_ok=True)
        with _database_errors():
            return self._synced()

    # -- reading -----------------------------------------------------------------------------

    def _check_generation(self, db: sqlite3.Connection) -> None:
        row = db.execute("SELECT generation, entries FROM meta").fetchone()
        if row is None or row[0] != self.generation or row[1] < self.entries:
            raise DatedRowError("the log was rolled back or reindexed since it was opened; reload")

    @contextlib.contextmanager
    def _reading(self) -> Iterator[sqlite3.Connection]:
        """A short read on the shared connection; its temporary tables end with it."""
        with _database_errors(), self._mutex:
            self._db.execute("BEGIN")
            try:
                self._check_generation(self._db)
                yield self._db
            finally:
                self._db.execute("ROLLBACK")

    @contextlib.contextmanager
    def _streaming(self) -> Iterator[tuple[sqlite3.Connection, int]]:
        """One snapshot on its own connection, for a read as long as its consumer takes, and
        a descriptor of the log."""
        with _database_errors(), contextlib.closing(self._connect()) as db:
            db.execute("BEGIN")
            self._check_generation(db)
            with self.log_path.open("rb") as handle:
                yield db, handle.fileno()

    @staticmethod
    def _row_at(
        fd: int, seq: int, offset: int, length: int, digest: str, *columns: Any
    ) -> DatedRow:
        """One line by its place, re-hashed and compared with the index row that selected it
        (``_PLACE``): neither an edited line nor an edited index row answers a read."""
        raw = os.pread(fd, length, offset)
        try:
            prev = json.loads(raw)["prev"]
            parsed = _parse_line(raw, seq, prev)
        except (ValueError, TypeError, KeyError) as error:
            raise LogTampered(f"line {seq} was changed after it was indexed") from error
        if parsed is None or not raw.endswith(b"\n") or parsed[1] != digest:
            raise LogTampered(f"line {seq} was changed after it was indexed")
        if _columns(parsed[0]) != columns:
            raise LogTampered(f"the log index does not match line {seq}; rebuild it")
        return parsed[0]

    @contextlib.contextmanager
    def comparing(self) -> Iterator[Callable[[_Line], None]]:
        """For ``verify_log``: a check to call with every line in order. It raises ``LogTampered``
        when the index row of a line this index was opened at differs, and on leaving when the
        index's latest times are not those of its rows."""
        with self._streaming() as (db, _fd):
            rows = db.execute(
                f"SELECT {_PLACE} FROM rows WHERE seq<=? ORDER BY seq", (self.entries,)
            )
            latest: list[int | None] = [None, None]

            def check(line: _Line) -> None:
                if line.seq > self.entries:
                    return  # appended since this index was opened
                columns = _columns(line.row)
                if rows.fetchone() != (line.seq, line.offset, line.length, line.digest, *columns):
                    raise LogTampered(f"the log index does not match line {line.seq}; rebuild it")
                for place, us in enumerate(columns[5:7]):
                    latest[place] = us if latest[place] is None else max(latest[place], us)

            yield check
            if rows.fetchone() is not None or latest != [self.max_known_us, self.max_recorded_us]:
                raise LogTampered("the log index does not match the log; rebuild it")

    @staticmethod
    def _want(db: sqlite3.Connection, keys: Iterable[Key]) -> None:
        db.execute("CREATE TEMP TABLE want (n INTEGER PRIMARY KEY, a, b, c, d)")
        db.executemany("INSERT INTO want (a, b, c, d) VALUES (?, ?, ?, ?)", keys)

    def _counts(self, db: sqlite3.Connection, keys: Iterable[Key]) -> dict[Key, int]:
        """The releases each key has, within the caller's transaction."""
        keys = list(keys)
        counts = dict.fromkeys(keys, 0)
        if not keys:
            return counts
        self._want(db, keys)
        for *key, count in db.execute(
            "SELECT a, b, c, d, (SELECT count(*) FROM rows INDEXED BY rows_by_key WHERE entity=a "
            "AND field=b AND event_time=c AND dimension=d AND seq<=?) FROM want",
            (self.entries,),
        ):
            counts[tuple(key)] = count
        db.execute("DROP TABLE want")
        return counts

    def release_counts(self, keys: Iterable[Key]) -> dict[Key, int]:
        with self._reading() as db:
            return self._counts(db, dict.fromkeys(keys))

    def releases(self, keys: Sequence[Key]) -> dict[Key, tuple[DatedRow, ...]]:
        """Every release of each key, oldest first; an unknown key has none."""
        found: dict[Key, list[DatedRow]] = {key: [] for key in keys}
        with self._reading() as db:
            self._want(db, found)
            places = db.execute(
                f"SELECT {_PLACE} FROM want CROSS JOIN rows INDEXED BY "
                "rows_by_key ON entity=a AND field=b AND event_time=c AND dimension=d "
                "WHERE seq<=? ORDER BY n, release",
                (self.entries,),
            ).fetchall()
        if places:
            with self.log_path.open("rb") as handle:
                for place in places:
                    row = self._row_at(handle.fileno(), *place)
                    found[row.key].append(row)
        for rows in found.values():
            _check_releases(rows)
        return {key: tuple(rows) for key, rows in found.items()}

    def priors(self, keys: Iterable[Key]) -> Callable[[Key], tuple[DatedRow, ...]]:
        """``releases`` for a caller that asks for ``keys`` in their order, holding
        ``PRIOR_BATCH_KEYS`` keys at a time."""
        waiting = iter(dict.fromkeys(keys))
        batch: dict[Key, tuple[DatedRow, ...]] = {}

        def prior(key: Key) -> tuple[DatedRow, ...]:
            nonlocal batch
            while key not in batch:
                following = list(islice(waiting, PRIOR_BATCH_KEYS))
                if not following:
                    raise DatedRowError("prior releases were not asked for in order")
                batch = self.releases(following)
            return batch[key]

        return prior

    def seq_of(self, digest: Any) -> int | None:
        """The line whose digest this is (0 for the empty log's head), or None."""
        if digest == GENESIS:
            return 0
        if not isinstance(digest, str):
            return None
        with self._reading() as db:
            row = db.execute(
                "SELECT seq FROM rows WHERE digest=? AND seq<=?", (digest, self.entries)
            ).fetchone()
        return None if row is None else row[0]

    def digests(self) -> Iterator[str]:
        with self._streaming() as (db, _fd):
            for (digest,) in db.execute(
                "SELECT digest FROM rows WHERE seq<=? ORDER BY seq", (self.entries,)
            ):
                yield digest

    def rows_after(self, seq: int) -> Iterator[DatedRow]:
        """Rows in recording order after line ``seq``."""
        with self._streaming() as (db, fd):
            for place in db.execute(
                f"SELECT {_PLACE} FROM rows WHERE seq>? AND seq<=? ORDER BY seq",
                (seq, self.entries),
            ):
                yield self._row_at(fd, *place)

    def keys(self, source: str | None = None) -> set[Key]:
        with self._reading() as db:
            return set(
                db.execute(
                    "SELECT DISTINCT entity, field, event_time, dimension FROM rows "
                    "WHERE seq<=:entries AND (:source IS NULL OR source=:source)",
                    {"entries": self.entries, "source": source},
                )
            )

    def groups(
        self,
        *,
        by_month: bool = False,
        fields: Iterable[str] | None = None,
        entities: Iterable[str] | None = None,
        source: str | None = None,
        first_us: int | None = None,
        last_us: int | None = None,
    ) -> Iterator[list[DatedRow]]:
        """The matching releases of one key at a time, each ordered by ``(known, release)``.

        Keys come in key order, or by event month and then key with ``by_month``. Every release
        of a key is read, also those a caller's cutoff leaves out: the lines decide what was
        known by then, never the index's copy of their times."""
        first = -_MAX_US if first_us is None else first_us
        last = _MAX_US if last_us is None else last_us
        where = ["seq <= :entries", "event_us BETWEEN :first AND :last"]
        values: dict[str, Any] = {"entries": self.entries, "first": first, "last": last}
        for column, wanted in (("field", fields), ("entity", entities)):
            if wanted is not None:
                where.append(f"{column} IN (SELECT value FROM json_each(:{column}))")
                values[column] = json.dumps(sorted(set(wanted)))
        if source is not None:
            where.append("source = :source")
            values["source"] = source
        # INDEXED BY: a month must never be found by walking every key, nor keys by sorting all.
        query = (
            f"SELECT {_PLACE} FROM rows "
            f"INDEXED BY {'rows_by_event' if by_month else 'rows_by_key'} "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY entity, field, event_time, dimension, known_us, release"
        )
        with self._streaming() as (db, fd):
            while True:
                if by_month:
                    following = db.execute(
                        "SELECT min(event_us) FROM rows WHERE event_us BETWEEN ? AND ?",
                        (first, last),
                    ).fetchone()[0]
                    if following is None:
                        return
                    first = _month_after(following)
                    values |= {"first": following, "last": min(last, first - 1)}
                for _key, places in groupby(db.execute(query, values), key=lambda r: r[4:8]):
                    rows = [self._row_at(fd, *place) for place in places]
                    if source is None:
                        _check_releases(rows)
                    yield rows
                if not by_month or first > last:
                    return


def _check_releases(rows: Iterable[DatedRow]) -> None:
    """The releases read for one key must be 1, 2, ...: a gap is a row the index hid."""
    if any(have != want for want, have in enumerate(sorted(row.release for row in rows), 1)):
        raise LogTampered("the log index lacks a release of a key; rebuild it")


class ChainHeads(AbstractSet):
    """Every line digest of an indexed log, looked up instead of listed."""

    def __init__(self, index: LogIndex):
        self._index = index

    def __contains__(self, digest: object) -> bool:
        return digest != GENESIS and self._index.seq_of(digest) is not None

    def __iter__(self) -> Iterator[str]:
        return self._index.digests()

    def __len__(self) -> int:
        return self._index.entries


def rebuild_index(log_path: str | os.PathLike[str]) -> LogVerification:
    """Verify a log from its first line and replace its index, under the writer lock. The way
    out of ``LogTampered`` when the index, and not the log, is what is wrong."""
    index = LogIndex(log_path)
    with _writer_lock(index.log_path, wait=None):
        try:
            tail = index.rebuild()
            return LogVerification(index.head, index.entries, index.file_size, len(tail.raw))
        finally:
            index.close()


__all__ = [
    "INDEX_BATCH_ROWS",
    "INDEX_SCHEMA_VERSION",
    "PRIOR_BATCH_KEYS",
    "ChainHeads",
    "LogIndex",
    "LogVerification",
    "Tail",
    "from_us",
    "index_path",
    "rebuild_index",
    "utc_us",
    "verify_log",
]
