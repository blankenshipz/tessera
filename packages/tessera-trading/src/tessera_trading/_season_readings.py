"""What was read from a verified season ledger, kept in memory while the ledger is unchanged.

Internal to this package and read-only. To verify a ledger's hash chain and parse its rows is most
of the work of a diagnostic, and SQLite does it badly for several threads at once. So the result of
a reading is kept, and a request uses it again without opening the ledger.

A reading is used only while all of this holds; otherwise the ledger is read as if there were no
cache:

* The ledger is the file that was read, by the ``tournament`` and season folders that hold it and by
  its device, inode, times and size. No link is followed. Any write, replacement or rename changes
  one of these, and the ledger is then verified anew. A writer can set a file's ``mtime`` back, but
  not its ``ctime``.
* No journal or write-ahead log is beside it: the file alone would then not be the whole ledger.
* No cutoff of the season's schedule has passed since. Whether a day counts for a contestant's
  eligibility depends on the time as well as on the ledger.

A reading is kept only if the ledger had not changed for ``SETTLED_NS`` when the read began, and was
the same when it ended. Failures are not kept. Each caller gets a copy of its own. Of concurrent
requests for the same reading one does the work and the others wait for it; they hold no lock, and
if there is nothing to share then each reads the ledger itself.
"""

from __future__ import annotations

import os
import pickle
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

from tessera_trading._paper_seasons import SETTLED_NS

# A reading is of one ledger by one function. A request looks at every season, of which there are
# at most 1000 (``inspection.MAX_SEASONS``), and then reads one of them: with fewer places than
# that, the readings of many seasons would push each other out before they are used again.
MAX_READINGS = 1024
MAX_READING_BYTES = 8 * 1024 * 1024  # of all readings together, with ``ENTRY_BYTES`` for each
ENTRY_BYTES = 2048  # allowed for what is kept beside a reading: its key, identity and objects

_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_SIDE_FILES = ("-journal", "-wal", "-shm")
_Identity = tuple[int, ...]
_Key = tuple[str, Callable[[Any], Any]]


class _Kept(NamedTuple):
    """A reading as bytes: its size is known, and each load of it is a copy of its own. It holds
    from ``since`` until before ``until``, which are times as the ledger writes them."""

    identity: _Identity
    content: bytes
    since: str
    until: str | None

    def cost(self) -> int:
        return len(self.content) + ENTRY_BYTES


_lock = threading.Lock()  # never held while a file is looked at, read or copied
_kept: OrderedDict[_Key, _Kept] = OrderedDict()
_kept_bytes = 0
_running: dict[tuple[_Key, _Identity], threading.Event] = {}


def clear_season_readings() -> None:
    global _kept_bytes
    with _lock:
        _kept.clear()
        _kept_bytes = 0


def season_readings_size() -> tuple[int, int]:
    """``(readings, bytes)`` that are kept, with ``ENTRY_BYTES`` for each."""
    with _lock:
        return len(_kept), _kept_bytes


def _now() -> str:
    """The time, as ``SeasonLedger.now`` gives it."""
    from tessera_trading_tournament.records import utc_text

    return utc_text(datetime.now(UTC))


def _find(key: _Key, identity: _Identity) -> _Kept | None:
    now = _now()
    with _lock:
        found = _kept.get(key)
        if found is None or found.identity != identity:
            return None
        if now < found.since or (found.until is not None and now >= found.until):
            return None
        _kept.move_to_end(key)
        return found


def _keep(key: _Key, reading: _Kept) -> None:
    global _kept_bytes
    with _lock:
        if (before := _kept.pop(key, None)) is not None:
            _kept_bytes -= before.cost()
        if reading.cost() > MAX_READING_BYTES:
            return
        _kept[key] = reading
        _kept_bytes += reading.cost()
        while len(_kept) > MAX_READINGS or _kept_bytes > MAX_READING_BYTES:
            _key, oldest = _kept.popitem(last=False)
            _kept_bytes -= oldest.cost()


def _identify(path: Path) -> tuple[_Identity, int] | None:
    """``(what identifies the ledger, when it or its folder last changed)``, or None when a reading
    of it may be neither kept nor used."""
    season = None
    try:
        tournament = os.open(path.parent.parent, _FOLDER)
        try:
            outer = os.fstat(tournament)
            season = os.open(path.parent.name, _FOLDER, dir_fd=tournament)
        finally:
            os.close(tournament)
        for suffix in _SIDE_FILES:
            try:
                os.stat(path.name + suffix, dir_fd=season, follow_symlinks=False)
            except FileNotFoundError:
                continue
            return None
        file = os.stat(path.name, dir_fd=season, follow_symlinks=False)
        # Looked at last: a journal that came and went during this has changed its times.
        folder = os.fstat(season)
    except (OSError, ValueError):
        return None  # the read says what is wrong
    finally:
        if season is not None:
            os.close(season)
    if not stat.S_ISREG(file.st_mode):
        return None
    times = (file.st_mtime_ns, file.st_ctime_ns, folder.st_mtime_ns, folder.st_ctime_ns)
    places = (outer.st_dev, outer.st_ino, folder.st_dev, folder.st_ino, file.st_dev, file.st_ino)
    return (*places, file.st_size, *times), max(times)


def _span(ledger: Any, began: str) -> tuple[str, str | None] | None:
    """The time between two cutoffs that has both ``began`` and now, or None if there is none."""
    try:
        cutoffs = [day["cutoff"] for day in ledger.schedule]
        passed = [cutoff for cutoff in cutoffs if cutoff <= began]
        until = min((cutoff for cutoff in cutoffs if cutoff > began), default=None)
        if until is not None and ledger.now() >= until:
            return None
        return max(passed, default=""), until
    except Exception:  # a schedule that cannot be used is the reader's to report, not this one's
        return None


def season_reading(
    path: Path, read: Callable[[Any], Any], load: Callable[[Callable[[Any], Any]], Any]
) -> Any:
    """``load(read)``, or a copy of what it gave before for the same ledger.

    ``load`` calls what it is given with the open ledger at ``path``, and raises what the caller is
    to see. ``read`` must depend on nothing but the ledger, and on the time only by which cutoffs
    have passed. It must be a function of a module, as readings are kept by it, and its result must
    be one that ``pickle`` takes."""
    looked = time.time_ns()  # before the ledger is looked at: a slow read does not settle it
    found = _identify(path)
    if found is None:
        return load(read)
    identity, changed = found
    key = (str(path), read)
    if (kept := _find(key, identity)) is not None:
        return pickle.loads(kept.content)
    if looked - changed < SETTLED_NS:
        return load(read)
    with _lock:
        running = _running.get((key, identity))
        if leads := running is None:
            running = _running[key, identity] = threading.Event()
    if not leads:
        running.wait()
        if (kept := _find(key, identity)) is not None:
            return pickle.loads(kept.content)
        return load(read)
    try:
        # Another request may have finished between the look at the cache and the start of this one.
        if (kept := _find(key, identity)) is not None:
            return pickle.loads(kept.content)
        return _load_and_keep(key, identity, path, read, load)
    finally:
        with _lock:
            del _running[key, identity]
        running.set()


def _load_and_keep(
    key: _Key,
    identity: _Identity,
    path: Path,
    read: Callable[[Any], Any],
    load: Callable[[Callable[[Any], Any]], Any],
) -> Any:
    span: tuple[str, str | None] | None = None

    def timed(ledger: Any) -> Any:
        nonlocal span
        began = ledger.now()
        result = read(ledger)
        span = _span(ledger, began)
        return result

    result = load(timed)
    after = _identify(path)
    if span is not None and after is not None and after[0] == identity:
        try:
            content = pickle.dumps(result, pickle.HIGHEST_PROTOCOL)
        except Exception:  # noqa: BLE001 - what cannot be kept is read again; the answer stands
            return result
        _keep(key, _Kept(identity, content, *span))
    return result
