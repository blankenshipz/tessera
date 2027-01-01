"""The latest paper season's ledger and the ``paper-days`` files beside it, read and verified.

Internal to this package and read-only: what the diagnostics of the paper books (``exposure.py``)
and of the paper orders (``order_health.py``) share. The ledger's hash chain is verified first. A
day file must be the canonical JSON that its own digest describes and name its season and
contestant; that the ledger has a committed entry for it is the caller's to check, against
``committed`` of :func:`read_season`. No link is followed, and a file is never read past its limit.

Nearly all of a day file is the output of stages that no diagnostic reads, such as the forecasts. A
record is given without them (``READ_STAGES``), whether its file was just read or not.

Such compact records of day files that passed these checks are kept in memory, within limits. A file
is still opened each time, and its record is used again only while the open file is the one that was
read, by its folder, inode, times and size. Failures are not kept, nor anything that depends on the
caller.

Files without such a record are read and verified one at a time in the whole process
(:func:`read_day`), however many requests there are.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, BinaryIO, TypeVar

MAX_DAY_ENTRIES = 10_000  # names looked at in one contestant's folder
MAX_DAY_BYTES = 16 * 1024 * 1024
MAX_CACHED_DAYS = 4096
MAX_CACHED_BYTES = 32 * 1024 * 1024  # of all records that are kept, as ``_Kept.cost`` counts them
MAX_CACHED_RECORD_BYTES = 1024 * 1024  # a larger one is not kept: it would push out many others
ENTRY_BYTES = 1024  # allowed for what is kept beside a record's text: its key and the objects
# A file system's clock moves in steps, so two changes in one step leave the same times. Only a file
# that had not changed for this long when its read began is kept: any change since then gives it
# another time.
SETTLED_NS = 2_000_000_000

# The layout and format of ``tessera_trading_strategy.daily``, which need not be installed.
DAYS_DIR = "paper-days"
DAY_FORMAT = "tessera-trading-strategy-paper-day-v1"
# The stages whose output a diagnostic reads (``order_health.py``). One that reads another stage
# must add it here: of the others only the name is given, and that there was an output.
READ_STAGES = frozenset({"guard", "paper_fill", "reconcile"})
# A contestant's id is the SHA-256 of its settings. It also names a folder, so nothing else will do.
_CONTESTANT = re.compile(r"[0-9a-f]{64}")
_DAY_FILE = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})(\.pending|\.abandoned)?\.json")
_Used = TypeVar("_Used")
_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class Damaged(Exception):
    """What is read cannot be used. ``problem`` is the code that the answer gives for it."""

    def __init__(self, problem: str) -> None:
        super().__init__(problem)
        self.problem = problem


class _Content(bytes):
    """A day file's bytes, with what identifies the file that they were read from."""

    identity: tuple[Any, ...]


class _Kept:
    """The compact record of a verified day file, as JSON: its size is known, and each parse of it
    is a record of its own. ``len`` is the file's size, as it is of the bytes of a file."""

    __slots__ = ("cost", "size", "text")

    def __init__(self, text: bytes, size: int) -> None:
        self.text, self.size, self.cost = text, size, len(text) + ENTRY_BYTES

    def __len__(self) -> int:
        return self.size


class _DayCache:
    """The compact records of verified day files, by what identifies the file. The least recently
    used go first. The lock is never held while a file is read or parsed."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._kept: OrderedDict[tuple[Any, ...], _Kept] = OrderedDict()
        self._bytes = 0

    def find(self, identity: tuple[Any, ...]) -> _Kept | None:
        with self._lock:
            if identity not in self._kept:
                return None
            self._kept.move_to_end(identity)
            return self._kept[identity]

    def keep(self, identity: tuple[Any, ...], day: _Kept) -> None:
        with self._lock:
            if (before := self._kept.pop(identity, None)) is not None:
                self._bytes -= before.cost
            if day.cost > min(MAX_CACHED_RECORD_BYTES, MAX_CACHED_BYTES):
                return
            self._kept[identity] = day
            self._bytes += day.cost
            while len(self._kept) > MAX_CACHED_DAYS or self._bytes > MAX_CACHED_BYTES:
                _identity, oldest = self._kept.popitem(last=False)
                self._bytes -= oldest.cost

    def size(self) -> tuple[int, int]:
        with self._lock:
            return len(self._kept), self._bytes

    def clear(self) -> None:
        with self._lock:
            self._kept.clear()
            self._bytes = 0


_day_cache = _DayCache()
# Held while a file without a kept record is read, verified and used. Its holder waits for no other
# lock than the cache's own, which is never held during a wait.
_turn = threading.Lock()


def clear_day_cache() -> None:
    _day_cache.clear()


def day_cache_size() -> tuple[int, int]:
    """``(files, bytes)`` that are kept. The bytes are those of the compact records, not of the
    files, with ``ENTRY_BYTES`` for each."""
    return _day_cache.size()


def read_season(ledger: Any) -> dict[str, Any]:
    ledger.verify_chain()
    entries = ledger.rows("commitments", status="committed")
    return {
        "folder": ledger.path.parent,
        "season_id": ledger.season_id,
        "contestants": ledger.rows("contestants"),
        "committed": {(row["contestant_id"], row["trading_date"]) for row in entries},
    }


def open_day_folder(season: Path, contestant_id: str) -> int | None:
    """The contestant's folder, or None when there is none. No link is followed."""
    if not _CONTESTANT.fullmatch(contestant_id):  # it could lead out of the season's folder
        raise Damaged("day_folder_unreadable")
    try:
        handle = os.open(season, _FOLDER)
        for part in (DAYS_DIR, contestant_id):
            try:
                following = os.open(part, _FOLDER, dir_fd=handle)
            finally:
                os.close(handle)
            handle = following
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise Damaged("day_folder_unreadable") from None
    return handle


def day_names(folder: int) -> dict[str | None, set[str]]:
    """The sessions that have a file, by its suffix: None (completed), ``.pending`` or
    ``.abandoned``. Only the names are looked at."""
    days: dict[str | None, set[str]] = {None: set(), ".pending": set(), ".abandoned": set()}
    try:
        with os.scandir(folder) as entries:
            for count, entry in enumerate(entries):
                if count == MAX_DAY_ENTRIES:  # the newest may be among the rest
                    raise Damaged("day_folder_too_large")
                if named := _DAY_FILE.fullmatch(entry.name):
                    days[named[2]].add(named[1])
    except OSError:
        raise Damaged("day_folder_unreadable") from None
    return days


def newest_and_unfinished(days: Mapping[str | None, set[str]]) -> tuple[str | None, str | None]:
    """``(newest completed day, a later day that is not finished)``, by the files' names."""
    newest = max(days[None], default=None)
    started = days[".pending"] - days[".abandoned"]
    return newest, max((day for day in started if day > (newest or "")), default=None)


def _identity(folder: os.stat_result, name: str, file: os.stat_result) -> tuple[Any, ...]:
    """A writer can set a file's ``mtime`` back, but not its ``ctime``."""
    times = (file.st_mtime_ns, file.st_ctime_ns)
    return (folder.st_dev, folder.st_ino, name, file.st_dev, file.st_ino, *times, file.st_size)


def _read_bytes(file: BinaryIO, limit: int) -> bytes:
    return file.read(limit)


def read_day(
    folder: int,
    name: str,
    session: str,
    holder: Mapping[str, str],
    use: Callable[[dict[str, Any]], _Used],
    *,
    size: int | None = None,
    kind: str = DAY_FORMAT,
    status: str = "completed",
) -> _Used:
    """``use(record)`` of one day file, read by :func:`read_day_file` and :func:`read_day_record`.

    A parsed file can take many times its size in memory, and its verification is work for one
    processor. So a file without a kept record waits for its turn: one is read, verified and used at
    a time, whatever the number of requests. A request that waited looks at the file and the cache
    anew, so that of requests for the same files only one does the work. It holds no file open while
    it waits. A kept record never waits.

    Nothing is shared but the cache: each caller opens and identifies the file, checks the record
    against its own ``session`` and ``holder``, and uses a record of its own. ``use`` must be brief
    and must not read a day itself, as its turn would never come."""

    def used(content: bytes | _Kept) -> _Used:
        return use(read_day_record(content, session, holder, kind, status))

    kept = _day_file(folder, name, size, kept_only=True)
    if kept is not None:
        return used(kept)
    with _turn:
        return used(read_day_file(folder, name, size))


def read_day_file(folder: int, name: str, size: int | None = None) -> bytes | _Kept:
    """What :func:`read_day_record` takes; its ``len`` is the file's size. ``size`` is what a
    caller has allowed for: no more is read of a file that differs from it.

    The file is always opened. A record that is kept stands in for the read only if it is that of
    the open file as it is now, and only if a read of that many bytes would be accepted."""
    content = _day_file(folder, name, size)
    assert content is not None
    return content


def _day_file(
    folder: int, name: str, size: int | None, *, kept_only: bool = False
) -> bytes | _Kept | None:
    """As :func:`read_day_file`, or None when only a kept record is wanted and there is none."""
    try:
        with os.fdopen(os.open(name, _FILE, dir_fd=folder), "rb") as file:
            looked = time.time_ns()  # before the file is looked at: a slow read does not settle it
            found = os.fstat(file.fileno())
            if not stat.S_ISREG(found.st_mode):
                raise Damaged("day_file_unreadable")
            identity = _identity(os.fstat(folder), name, found)
            if found.st_size <= MAX_DAY_BYTES and size in (None, found.st_size):
                kept = _day_cache.find(identity)
                if kept is not None:
                    return kept
            if kept_only:
                return None
            content = _read_bytes(file, (MAX_DAY_BYTES if size is None else size) + 1)
            settled = looked - max(found.st_mtime_ns, found.st_ctime_ns) >= SETTLED_NS
            same = _identity(os.fstat(folder), name, os.fstat(file.fileno())) == identity
    except OSError:
        raise Damaged("day_file_unreadable") from None
    if size is not None and len(content) != size:
        raise Damaged("day_file_unreadable")
    if len(content) > MAX_DAY_BYTES:
        raise Damaged("day_file_too_large")
    if settled and same and len(content) == found.st_size:  # it may be kept once it is verified
        content = _Content(content)
        content.identity = identity
    return content


def _canonical(value: Any) -> bytes:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return text.encode("ascii")


def _is_sealed(content: bytes, record: Any) -> bool:
    """Whether the bytes are the canonical JSON of the record, with the digest of its body."""
    body = {name: value for name, value in record.items() if name != "record_digest"}
    digest = hashlib.sha256(_canonical(body)).hexdigest()
    return content == _canonical({**body, "record_digest": digest}) + b"\n"


def _compact(record: dict[str, Any]) -> dict[str, Any]:
    """The record without the outputs that no diagnostic reads. What is not as a day is written
    stays as it is, so that a reader finds the same faults."""
    stages = record.get("stages")
    if not isinstance(stages, list):
        return record
    return {**record, "stages": [_compact_stage(stage) for stage in stages]}


def _compact_stage(stage: Any) -> Any:
    if not isinstance(stage, dict) or not isinstance(stage.get("output"), dict):
        return stage
    name = stage.get("stage")
    if not isinstance(name, str) or name in READ_STAGES:
        return stage
    return {**stage, "output": {}}


def read_day_record(
    content: bytes | _Kept,
    session: str,
    holder: Mapping[str, str],
    kind: str = DAY_FORMAT,
    status: str = "completed",
) -> dict[str, Any]:
    """The day's record, by the rules of ``daily._read_day``, without the outputs of stages that are
    not in ``READ_STAGES``. Each call parses anew, so the record is the caller's own. That a kept
    record's file was canonical and had its digest is not checked again; what the caller asks for
    is."""
    try:
        if isinstance(content, _Kept):
            record, sound = json.loads(content.text), True
        else:
            record = json.loads(content)
            sound = _is_sealed(content, record)
        sound = sound and (record["format"], record["session"]) == (kind, session)
        sound = sound and (record["mode"], record["status"]) == ("paper", status)
        foreign = any(record[name] != value for name, value in holder.items())
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise Damaged("day_record_damaged") from None
    if not sound:
        raise Damaged("day_record_damaged")
    if foreign:
        raise Damaged("day_record_foreign")
    if isinstance(content, _Kept):
        return record
    record = _compact(record)
    if isinstance(content, _Content):
        _day_cache.keep(content.identity, _Kept(_canonical(record), len(content)))
    return record


def stored_text(value: Any) -> str:
    """A stored text that is not empty and that the answer can carry: JSON may hold half of a
    surrogate pair, which UTF-8 cannot."""
    try:
        if isinstance(value, str) and value.encode():
            return value
    except UnicodeEncodeError:
        pass
    raise Damaged("book_invalid")
