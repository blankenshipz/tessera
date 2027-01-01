"""What a diagnostic made of a season's day files, kept in memory while none of them changes.

Internal to this package and read-only. A diagnostic opens and parses hundreds of day files, and
several threads that do so at once mostly wait for each other. So what it made of them is kept, and
a request uses it again after one look at the folders, without opening a day file.

**What a rollup is used for.** Only the same diagnostic, for the same kind of caller (owner or not)
and the same limit on what may be read, with the same settings of the diagnostic (the limits on days,
files and reasons that it reads when it works), the same facts from the ledger, while the folders look
as they did. That look has, for the season's folder, its ``paper-days`` and each contestant's
folder, the device, inode, mode, size and times, or that there is none; and the same for everything
in a contestant's folder, by its name. No link is followed. Any write, replacement, rename, addition
or removal changes one of these: a writer can set a file's ``mtime`` back, but not its ``ctime``.

**What is kept.** A rollup is kept only if nothing in that look had changed for ``SETTLED_NS`` when
the look before the work began, and if a look after the work was the same. A file or folder that
could not be read is not kept either, as the cause may be the process (too many open files) and not
the file. Nor is anything kept when the folders themselves cannot be looked at. The diagnostic then
reads the files, as if there were no cache.

What the control database says, such as who may see what, is no part of a rollup, and neither is the
ledger's reading: every request has them first, and looks at the folders after that.

**Requests at once.** One look serves every request that came before it began, and never one that
came later: that one could have seen a change which the look missed. Of requests for the same new
rollup one does the work and the others wait for it. No lock of the cache is held meanwhile.
"""

from __future__ import annotations

import hashlib
import os
import pickle
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple, TypeVar

from tessera_trading._paper_seasons import _CONTESTANT, DAYS_DIR, MAX_DAY_ENTRIES, SETTLED_NS

# Four diagnostics for two kinds of caller, and as many again for a season that has just changed.
MAX_ROLLUPS = 16
MAX_ROLLUP_BYTES = 4 * 1024 * 1024  # of all rollups together, with ``ENTRY_BYTES`` for each
ENTRY_BYTES = 1024  # allowed for what is kept beside a rollup: its key, digests and objects
# Problems that can come from the process and not from the file, so that an unchanged file may well
# be read the next time.
TRANSIENT = frozenset({"day_folder_unreadable", "day_file_unreadable"})

_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_Row = TypeVar("_Row")
_Key = tuple[str, bool, int, bytes, tuple[Any, ...]]  # diagnostic, owner, limit, facts, settings


class _Look(NamedTuple):
    """The digest of all that was seen, and when the newest change to any of it was."""

    digest: bytes
    changed: int


class _Kept(NamedTuple):
    """A rollup as bytes: its size is known, and each load of it is a copy of its own."""

    digest: bytes
    content: bytes

    def cost(self) -> int:
        return len(self.content) + ENTRY_BYTES


@dataclass(eq=False)
class _Shared:
    """A look that has not begun. ``found`` is there once it is ``done``."""

    done: threading.Event = field(default_factory=threading.Event)
    found: _Look | None = None


@dataclass(eq=False)
class _Turns:
    """The looks at one season's folders, which are taken one after another."""

    turn: threading.Lock = field(default_factory=threading.Lock)
    following: _Shared | None = None
    users: int = 0


_lock = threading.Lock()  # never held while a file is looked at, read or copied, nor in a wait
_kept: OrderedDict[_Key, _Kept] = OrderedDict()
_kept_bytes = 0
_running: dict[tuple[_Key, bytes], threading.Event] = {}
_looks: dict[tuple[str, tuple[str, ...]], _Turns] = {}


def clear_day_rollups() -> None:
    global _kept_bytes
    with _lock:
        _kept.clear()
        _kept_bytes = 0


def day_rollups_size() -> tuple[int, int]:
    """``(rollups, bytes)`` that are kept, with ``ENTRY_BYTES`` for each."""
    with _lock:
        return len(_kept), _kept_bytes


def _find(key: _Key, digest: bytes) -> Any | None:
    with _lock:
        found = _kept.get(key)
        if found is None or found.digest != digest:
            return None
        _kept.move_to_end(key)
    return pickle.loads(found.content)


def _keep(key: _Key, rollup: _Kept) -> None:
    global _kept_bytes
    with _lock:
        if (before := _kept.pop(key, None)) is not None:
            _kept_bytes -= before.cost()
        if rollup.cost() > MAX_ROLLUP_BYTES:
            return
        _kept[key] = rollup
        _kept_bytes += rollup.cost()
        while len(_kept) > MAX_ROLLUPS or _kept_bytes > MAX_ROLLUP_BYTES:
            _key, oldest = _kept.popitem(last=False)
            _kept_bytes -= oldest.cost()


# -- the look at the folders ---------------------------------------------------------------


def _identity(found: os.stat_result) -> tuple[int, ...]:
    places = (found.st_dev, found.st_ino, found.st_mode, found.st_size)
    return (*places, found.st_mtime_ns, found.st_ctime_ns)


def _look(season: Path, idents: Sequence[str]) -> _Look | None:
    """None when there is something that cannot be looked at: the read says what is wrong."""
    seen: list[Any] = []
    times: list[int] = []

    def see(found: os.stat_result) -> tuple[int, ...]:
        times.append(max(found.st_mtime_ns, found.st_ctime_ns))
        return _identity(found)

    handles: list[int] = []
    try:
        handles.append(os.open(season, _FOLDER))
        seen.append(see(os.fstat(handles[0])))
        try:
            handles.append(os.open(DAYS_DIR, _FOLDER, dir_fd=handles[0]))
        except FileNotFoundError:
            seen.append(None)
        else:
            seen.append(see(os.fstat(handles[1])))
            for ident in idents:
                seen.append((ident, _look_at_contestant(handles[1], ident, see)))
    except (OSError, ValueError):
        return None
    finally:
        for handle in handles:
            os.close(handle)
    return _Look(hashlib.sha256(repr(seen).encode()).digest(), max(times))


def _look_at_contestant(
    days: int, ident: str, see: Callable[[os.stat_result], tuple[int, ...]]
) -> tuple[Any, ...] | None:
    if not _CONTESTANT.fullmatch(ident):  # it could lead out of the season's folder
        raise ValueError
    try:
        folder = os.open(ident, _FOLDER, dir_fd=days)
    except FileNotFoundError:
        return None
    try:
        about, files = see(os.fstat(folder)), []
        with os.scandir(folder) as entries:
            for entry in entries:
                if len(files) == MAX_DAY_ENTRIES:
                    raise ValueError
                files.append((entry.name, see(entry.stat(follow_symlinks=False))))
        return about, sorted(files)
    finally:
        os.close(folder)


def _shared_look(season: Path, idents: tuple[str, ...]) -> _Look | None:
    """A look that began after this was called, by this request or by another one."""
    key = (str(season), idents)
    with _lock:
        turns = _looks.setdefault(key, _Turns())
        turns.users += 1
        if leads := turns.following is None:
            turns.following = _Shared()
        mine = turns.following
    try:
        if not leads:
            mine.done.wait()
            return mine.found
        try:
            with turns.turn:
                with _lock:
                    turns.following = None  # who comes from here on needs another look
                mine.found = _look(season, idents)
            return mine.found
        finally:
            with _lock:
                if turns.following is mine:
                    turns.following = None
            mine.done.set()
    finally:
        with _lock:
            turns.users -= 1
            if not turns.users:
                del _looks[key]


# -- rollups -------------------------------------------------------------------------------


def _facts(season: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> bytes:
    """A digest of all that a diagnostic takes from the ledger's reading for its rollup."""
    holders = [(row["contestant_id"], row["label"]) for row in rows]
    entries = [
        (ident, entry["trading_date"], entry["recorded_at"])
        for ident, entry in sorted(season.get("entries", {}).items())
    ]
    committed = sorted(season["committed"])
    facts = (str(season["folder"]), season["season_id"], holders, committed, entries)
    return hashlib.sha256(repr(facts).encode()).digest()


def _problem(row: Any) -> str | None:
    return row.get("problem") if isinstance(row, dict) else row.problem


def day_rollup(
    diagnostic: str,
    season: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    owner: bool,
    budget: int,
    read: Callable[[], tuple[list[_Row], int]],
    settings: tuple[Any, ...] = (),
) -> tuple[list[_Row], int]:
    """``read()``, or a copy of what it gave before for the same season and the same files.

    ``read`` gives something for each of ``rows``, with the ``problem`` of its files, and what it
    left of ``budget``. It must depend on nothing but the arguments here, of the season only on
    what :func:`_facts` takes, the day files of ``rows``, and ``settings``: the limits and other
    settings of the diagnostic that ``read`` uses, so that a rollup is never used with others."""
    if not rows:
        return read()
    idents = tuple(row["contestant_id"] for row in rows)
    looked = time.time_ns()  # before the files are looked at: a slow look does not settle them
    look = _shared_look(season["folder"], idents)
    if look is None:
        return read()
    key = (diagnostic, owner, budget, _facts(season, rows), settings)
    if (kept := _find(key, look.digest)) is not None:
        return kept
    if looked - look.changed < SETTLED_NS:
        return read()
    with _lock:
        running = _running.get((key, look.digest))
        if leads := running is None:
            running = _running[key, look.digest] = threading.Event()
    if not leads:
        running.wait()
        kept = _find(key, look.digest)
        return read() if kept is None else kept
    try:
        # Another request may have finished between the look at the cache and the start of this one.
        if (kept := _find(key, look.digest)) is not None:
            return kept
        found = read()
        if not any(_problem(row) in TRANSIENT for row in found[0]):
            after = _shared_look(season["folder"], idents)
            if after is not None and after.digest == look.digest:
                try:
                    content = pickle.dumps(found, pickle.HIGHEST_PROTOCOL)
                except Exception:  # noqa: BLE001 - not kept, and the answer stands
                    return found
                _keep(key, _Kept(look.digest, content))
        return found
    finally:
        with _lock:
            del _running[key, look.digest]
        running.set()
