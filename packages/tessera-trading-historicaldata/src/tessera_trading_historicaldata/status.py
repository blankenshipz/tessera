"""Vendor archive status: manifest verification and coverage counts over a local library.

Pure Python over a directory laid out as ``archive.py`` describes (``*/manifest.json``,
``day_by_date/last-21-days_manifest.json``, ``symbols.csv``, the collection folders). Nothing
here writes, and the output holds **hashes and counts only**: relative file names, byte
sizes, SHA-256 digests, row/file/symbol counts and first/last dates. No licensed row content
(prices, volumes, names, identifiers) ever leaves this module.

* :func:`archive_status` verifies every file each manifest lists (``ok``, ``missing``,
  ``digest_mismatch``, ``outside_root``) and reports files no manifest lists (``extra``).
  A manifest entry reached through a symlink is reported as ``outside_root`` and never read.
* Names are checked against a strict pattern (letters, digits, ``.``, ``_``, ``-``, ``/``;
  1 to 255 characters; not absolute; no empty, ``.`` or ``..`` segment). A manifest entry or
  on-disk file whose name fails it is ``invalid_name`` and is never read or echoed: its
  ``path`` is a placeholder (``<manifest>#entry-<n>`` or ``#unnamed-<n>``). An entry with no
  integer ``bytes`` or no well-formed ``sha256`` is ``invalid_entry`` (never read). A file
  that cannot be read or parsed is ``unreadable``; a FIFO, socket or device is
  ``special_file``. A manifest that cannot be read or parsed is ``invalid`` with a fixed
  ``problem`` text. No exception text or absolute path ever reaches the output.
* Coverage per dataset (collection folder): files, data rows, distinct symbols and the first
  and last date seen, plus how many of those files did not verify.
* ``coverage_by_year`` audits the daily files year by year against the exchange calendar
  (``sessions.py``) and the days the manifests declare missing: see :func:`_by_year`.
* ``manifest_conflicts`` lists each file that manifests (or one manifest, twice) list with
  different sizes or digests. Any conflict makes ``state`` ``mismatch``, even when one of
  the listings verifies. Identical repeated listings are not conflicts.

A missing or unusable archive root, or an archive with no manifest at all, raises
:class:`ArchiveStatusError` with a fixed ``code`` (fail closed, no partial answer).

Where the root comes from: the local CLI takes the operator's own path; the API route and
MCP tool never take a path from the caller and read only the operator-configured
``local_root`` of the ``trading.historicaldata.archive`` connector (``research-data.json``).
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import stat
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from itertools import accumulate
from pathlib import Path, PurePosixPath
from typing import Any

from tessera_control.connector_kit import ConnectorError

from .hdnet import COLLECTIONS, DAILY_MANIFEST, EVENTS, PRICES, FileName, parse_file_name
from .sessions import CALENDAR_END, CALENDAR_START, sessions_between

MANIFEST_NAMES = ("manifest.json", DAILY_MANIFEST.rsplit("/", 1)[-1])
STATUSES = (
    "ok",
    "missing",
    "digest_mismatch",
    "outside_root",
    "extra",
    "invalid_name",
    "invalid_entry",
    "unreadable",
    "special_file",
)
DEFAULT_MAX_LISTED = 1000
SYMBOLS_CSV = "symbols.csv"  # the vendor's lifecycle table, at the archive root
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
_CHUNK = 1024 * 1024
_SHA = re.compile(r"[a-f0-9]{64}")  # fullmatch: ``$`` would admit a trailing newline
_DATE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})(?:\Z|[T ])")  # \Z: not before a newline
_NAME_CHARS = re.compile(r"[A-Za-z0-9._/-]+")  # fullmatch
_MAX_ON_DISK = 1024
_SYMBOL_IN_NAME = re.compile(r"^([A-Za-z0-9][A-Za-z0-9.\-]{0,31})_(day|minute)")
_DATE_COLUMNS = ("date", "timestamp")
_DAY_LISTS = ("trading_days_missing", "event_only_days")
BY_SYMBOL, BY_DATE = "day_by_symbol", "day_by_date"  # the two shapes of daily file
OUT_OF_RANGE = "calendar_out_of_range"
YEAR_COUNTS = (
    "lifecycles",
    "listed_lifecycles",
    "delisted_lifecycles",
    "priced_rows",
    "missing_sessions",
    "missing_days",
    "event_only_sessions",
    "non_session_rows",
    "non_session_priced_rows",
    "declared_missing_days",
    "declared_and_missing",
    "declared_not_missing",
    "declared_not_observable",
    "declared_event_only_days",
    "event_only_and_missing",
    "missing_not_declared",
)


class ArchiveStatusError(Exception):
    """The archive cannot be inspected at all. ``code`` is fixed; ``detail`` names no path."""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass(frozen=True)
class _Entry:
    path: str  # relative to the archive root, POSIX; a placeholder when ``status`` is set
    expected_bytes: int | None
    expected_sha256: str | None
    status: str | None = None  # ``invalid_name`` / ``invalid_entry``: decided without reading


@dataclass
class _Listing:
    """What one manifest says: its file entries and the days it declares."""

    entries: list[_Entry] = field(default_factory=list)
    problem: str | None = None
    days: dict[str, set[str]] = field(default_factory=dict)  # by _DAY_LISTS name
    day_problems: list[str] = field(default_factory=list)


def _safe_name(text: Any, limit: int = 255) -> bool:
    """Letters, digits, ``._-/`` only; relative; no empty, ``.`` or ``..`` segment."""
    if not isinstance(text, str) or not 0 < len(text) <= limit or not _NAME_CHARS.fullmatch(text):
        return False
    return not text.startswith("/") and all(part not in ("", ".", "..") for part in text.split("/"))


def _day(text: str) -> str | None:
    """``YYYY-MM-DD`` when ``text`` starts with a real calendar date (then end, ``T`` or space)."""
    match = _DATE.match(text)
    if match is None:
        return None
    try:
        return date(*(int(part) for part in match.groups())).isoformat()
    except ValueError:
        return None


def _root(archive_root: str | os.PathLike[str]) -> Path:
    root = Path(archive_root)
    if not root.is_absolute():
        root = Path.cwd() / root
    if root.is_symlink() or not root.is_dir():
        raise ArchiveStatusError(
            "archive_missing", "the archive root is not an existing directory (or is a symlink)"
        )
    return root.resolve()


def _inside(root: Path, relative: str) -> Path | None:
    """The file for ``relative`` if it stays under ``root`` with no symlink on the way."""
    if not relative or "\\" in relative or "\x00" in relative:
        return None
    pure = PurePosixPath(relative)
    if pure.is_absolute() or any(part in ("", ".", "..") for part in relative.split("/")):
        return None
    path = root.joinpath(*pure.parts)
    for parent in (path, *path.parents):
        if parent == root:
            break
        if parent.is_symlink():
            return None
    try:
        if not path.resolve().is_relative_to(root):
            return None
    except (OSError, RuntimeError):
        return None
    return path


def _walk(root: Path) -> Iterator[tuple[str, Path]]:
    """Every non-directory entry and symlink under ``root`` (symlinks are never followed)."""
    for folder, dirs, files in os.walk(root, followlinks=False, onerror=_raise_unreadable):
        base = Path(folder)
        for name in sorted(files) + sorted(d for d in dirs if (base / d).is_symlink()):
            path = base / name
            yield path.relative_to(root).as_posix(), path
        dirs[:] = sorted(d for d in dirs if not (base / d).is_symlink())


def _raise_unreadable(_error: OSError) -> None:
    raise ArchiveStatusError("archive_unreadable", "a folder in the archive cannot be listed")


def _sha256(path: Path) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK):
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def _manifest_entries(root: Path, manifest: str, path: Path) -> _Listing:
    """The entries a manifest lists, paths made relative to the archive root, or a problem.

    Unlike ``hdnet.parse_manifest`` (which refuses a whole manifest for one unsafe name), a
    bad entry here is kept and reported, so one traversal attempt is visible, not hidden."""
    try:
        if path.stat().st_size > MAX_MANIFEST_BYTES:
            return _Listing(problem="manifest is larger than the status read allows")
        raw = path.read_bytes()
    except OSError:
        return _Listing(problem="manifest is unreadable")
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError, UnicodeError):
        return _Listing(problem="manifest is not JSON")
    if not isinstance(document, dict) or not isinstance(document.get("files"), list):
        return _Listing(problem="manifest has no files list")
    base = manifest.rsplit("/", 1)[0] if "/" in manifest else ""
    entries: list[_Entry] = []
    for index, item in enumerate(document["files"]):
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            return _Listing(problem="a manifest file entry has no name")
        name = item["name"]
        if not _safe_name(name):
            entries.append(_Entry(f"{manifest}#entry-{index}", None, None, "invalid_name"))
            continue
        size, digest = item.get("bytes"), item.get("sha256")
        relative = f"{base}/{name}" if base else name
        sized = isinstance(size, int) and not isinstance(size, bool) and size >= 0
        hashed = isinstance(digest, str) and bool(_SHA.fullmatch(digest))
        if not (sized and hashed):
            entries.append(_Entry(relative, None, None, "invalid_entry"))
            continue
        entries.append(_Entry(relative, size, digest))
    listing = _Listing(entries)
    for name in _DAY_LISTS:
        days = _declared_days(document.get(name, []))
        if days is None:
            listing.day_problems.append(f"{name} is not a list of YYYY-MM-DD dates")
        else:
            listing.days[name] = days
    return listing


def _declared_days(value: Any) -> set[str] | None:
    """A manifest's day list, or None when any item is not exactly a calendar date."""
    if not isinstance(value, list):
        return None
    if not all(isinstance(d, str) and len(d) == 10 and _day(d) == d for d in value):
        return None
    return set(value)


def _check(root: Path, entry: _Entry) -> dict[str, Any]:
    result: dict[str, Any] = {
        "path": entry.path,
        "status": "ok",
        "expected_sha256": entry.expected_sha256,
        "actual_sha256": None,
        "expected_bytes": entry.expected_bytes,
        "actual_bytes": None,
    }
    if entry.status is not None:
        result["status"] = entry.status
        return result
    try:
        path = _inside(root, entry.path)
        if path is None:
            result["status"] = "outside_root"
            return result
        mode = path.lstat().st_mode
    except FileNotFoundError:
        result["status"] = "missing"
        return result
    except OSError:
        result["status"] = "unreadable"
        return result
    if not stat.S_ISREG(mode):
        result["status"] = "missing" if stat.S_ISDIR(mode) else "special_file"
        return result
    try:
        size, digest = _sha256(path)
    except OSError:
        result["status"] = "unreadable"
        return result
    result["actual_sha256"], result["actual_bytes"] = digest, size
    if digest != entry.expected_sha256 or size != entry.expected_bytes:
        result["status"] = "digest_mismatch"
    return result


def _dataset(relative: str) -> str:
    head = relative.split("/", 1)[0]
    return head if "/" in relative and head in COLLECTIONS else "other"


def _csv_counts(path: Path) -> tuple[int, set[str], str | None, str | None]:
    """Data rows, distinct ``symbol`` cells and the first/last date. Nothing else is kept."""
    rows, symbols, first, last = 0, set(), None, None
    with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as handle:
        reader = csv.reader(handle)
        header = next(reader, None)
        if header is None:
            return 0, symbols, None, None
        columns = [cell.strip().lower() for cell in header]
        when = next((columns.index(c) for c in _DATE_COLUMNS if c in columns), None)
        symbol = columns.index("symbol") if "symbol" in columns else None
        for record in reader:
            if not record:
                continue
            rows += 1
            if symbol is not None and symbol < len(record) and record[symbol]:
                symbols.add(record[symbol])
            if when is not None and when < len(record):
                day = _day(record[when])
                if day is not None:
                    first = day if first is None or day < first else first
                    last = day if last is None or day > last else last
    return rows, symbols, first, last


def _coverage(
    root: Path, present: list[str], verified: set[str], unreadable: set[str]
) -> dict[str, dict[str, Any]]:
    """Per-dataset counts; a CSV that cannot be read or parsed is added to ``unreadable``."""
    out: dict[str, dict[str, Any]] = {}
    symbols: dict[str, set[str]] = {}
    for relative in present:
        if not relative.endswith(".csv") or relative == SYMBOLS_CSV:
            continue
        name = _dataset(relative)
        item = out.setdefault(
            name,
            {"files": 0, "rows": 0, "symbols": 0, "first_date": None, "last_date": None},
        )
        item.setdefault("unverified_files", 0)
        item["files"] += 1
        try:
            rows, seen, first, last = _csv_counts(root / relative)
        except (OSError, csv.Error):
            unreadable.add(relative)
            item["unverified_files"] += 1
            continue
        if relative not in verified:
            item["unverified_files"] += 1
        found = _SYMBOL_IN_NAME.match(relative.rsplit("/", 1)[-1])
        if found and not _DATE.match(found.group(1)):
            seen = seen | {found.group(1)}
        symbols.setdefault(name, set()).update(seen)
        item["rows"] += rows
        if first is not None and (item["first_date"] is None or first < item["first_date"]):
            item["first_date"] = first
        if last is not None and (item["last_date"] is None or last > item["last_date"]):
            item["last_date"] = last
    for name, item in out.items():
        item["symbols"] = len(symbols.get(name, ()))
    return dict(sorted(out.items()))


# -- coverage by year ----------------------------------------------------------------------


@dataclass
class _Days:
    """Rows per day of one lifecycle, or of all cross-sections together."""

    priced: Counter[str] = field(default_factory=Counter)
    event_only: Counter[str] = field(default_factory=Counter)  # an event, not four prices
    dated: Counter[str] = field(default_factory=Counter)  # every row with a valid date
    delisted: bool = False


@lru_cache(maxsize=1)
def _sessions() -> tuple[str, ...]:
    return tuple(day.isoformat() for day in sessions_between(CALENDAR_START, CALENDAR_END))


_cached_day = lru_cache(maxsize=16384)(_day)  # daily files repeat the same few thousand days


def _in_range(day: str) -> bool:
    return CALENDAR_START.isoformat() <= day <= CALENDAR_END.isoformat()


def _read_days(root: Path, relative: str, report: dict[str, Any]) -> _Days | None:
    """One daily file's days, or None (counted ``unusable``) when it cannot be read or parsed
    or its header lacks the date or a price column. Only dates and row counts are kept."""
    found, undated = _Days(), 0
    try:
        path = _inside(root, relative)
        if path is None:
            raise OSError
        with path.open("r", encoding="utf-8-sig", errors="replace", newline="") as handle:
            reader = csv.reader(handle)
            columns = [cell.strip().lower() for cell in next(reader, ())]
            if not {"date", *PRICES} <= set(columns):
                raise csv.Error
            when = columns.index("date")
            prices = [columns.index(c) for c in PRICES]
            events = [columns.index(c) for c in EVENTS if c in columns]
            for record in reader:
                if not record:
                    continue
                size = len(record)
                day = _cached_day(record[when]) if when < size else None
                if day is None:
                    undated += 1
                    continue
                found.dated[day] += 1
                if all(i < size and record[i].strip() for i in prices):
                    found.priced[day] += 1
                elif any(i < size and record[i].strip() for i in events):
                    found.event_only[day] += 1
    except (OSError, csv.Error):
        report["unusable_files"] += 1
        return None
    report["undated_rows"] += undated
    return found


def _lifecycles(root: Path, names: list[tuple[str, FileName]], report) -> Iterator[_Days]:
    """One ``_Days`` per lifecycle. As in ``hdnet.opaque_lifecycle_id``, files with the same
    symbol and the same first row date are one lifecycle (a listed copy and its later
    ``_delisted_`` copy), and it is delisted when any of its files is."""
    by_symbol: dict[str, list[tuple[str, FileName]]] = {}
    for relative, named in names:
        by_symbol.setdefault(named.symbol or "", []).append((relative, named))
    for files in by_symbol.values():
        merged: dict[str, _Days] = {}
        for relative, named in files:
            days = _read_days(root, relative, report)
            if days is None or not days.dated:
                continue
            item = merged.setdefault(min(days.dated), _Days())
            item.priced |= days.priced
            item.event_only |= days.event_only
            item.dated |= days.dated
            item.delisted |= named.delisted_at is not None
        yield from merged.values()


class _YearCounts:
    """Adds lifecycles up into per-year counts. Days are ISO strings throughout."""

    def __init__(self) -> None:
        self.years: dict[str, Counter[str]] = {}
        self.outside: set[str] = set()  # years holding a day the calendar cannot judge
        self.missing: set[str] = set()
        self._edges = [0] * (len(_sessions()) + 1)  # +1/-1 where a span starts/ends

    def bump(self, days: Iterable[str], key: str, rows: Counter[str] | None = None) -> None:
        """Add one per day (or, with ``rows``, that day's rows) to ``key`` of its year."""
        for day in days:
            self.years.setdefault(day[:4], Counter())[key] += 1 if rows is None else rows[day]

    def add(self, item: _Days, *, lifecycle: bool) -> None:
        sessions = _sessions()
        for year in {day[:4] for day in item.dated}:
            counts = self.years.setdefault(year, Counter())
            if lifecycle:
                counts["lifecycles"] += 1
                counts["delisted_lifecycles" if item.delisted else "listed_lifecycles"] += 1
        self.bump(item.priced, "priced_rows", item.priced)
        dated = {day for day in item.dated if _in_range(day)}
        self.outside |= {day[:4] for day in item.dated.keys() - dated}
        closed = dated.difference(sessions)
        self.bump(closed, "non_session_rows", item.dated)
        self.bump(closed, "non_session_priced_rows", item.priced)
        priced = dated & item.priced.keys()
        if not priced:
            return
        low, high = bisect_left(sessions, min(priced)), bisect_right(sessions, max(priced))
        self._edges[low] += 1
        self._edges[high] -= 1
        unpriced = set(sessions[low:high]) - priced
        event_only = unpriced & item.event_only.keys()
        self.bump(event_only, "event_only_sessions")
        self.bump(unpriced - event_only, "missing_sessions")
        self.missing |= unpriced - event_only

    def declare(self, missing: set[str], event_only: set[str]) -> None:
        """Compare the days some lifecycle misses with the days the manifests declare."""
        event_only = event_only - missing  # declared as both: missing wins
        self.outside |= {day[:4] for day in missing | event_only if not _in_range(day)}
        spans = accumulate(self._edges)  # one longer than the sessions: the final zero
        observable = {day for day, held in zip(_sessions(), spans, strict=False) if held}
        self.bump(self.missing, "missing_days")
        self.bump(missing, "declared_missing_days")
        self.bump(missing & self.missing, "declared_and_missing")
        self.bump((missing & observable) - self.missing, "declared_not_missing")
        self.bump(missing - observable, "declared_not_observable")
        self.bump(event_only, "declared_event_only_days")
        self.bump(event_only & self.missing, "event_only_and_missing")
        self.bump(self.missing - missing - event_only, "missing_not_declared")

    def result(self, *, lifecycle: bool) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for year in sorted(set(self.years) | self.outside):
            known = year not in self.outside
            counts = self.years.get(year, Counter())
            out[year] = {"state": "ok" if known else OUT_OF_RANGE} | {
                key: counts[key]
                if known and (lifecycle or not key.endswith("lifecycles"))
                else None
                for key in YEAR_COUNTS
            }
        return out


def _applies(manifest: str, kind: str, names: list[tuple[str, FileName]]) -> bool:
    """Whether the days ``manifest`` declares are about this kind of daily file: a root
    manifest covers both, a collection's covers its own, any other the files beneath it."""
    base = manifest.rpartition("/")[0]
    head = base.split("/", 1)[0]
    if not base or head in COLLECTIONS:
        return not base or head == kind
    return any(relative.startswith(f"{base}/") for relative, _ in names)


def _by_year(
    root: Path, present: list[str], verified: set[str], listings: dict[str, _Listing]
) -> dict[str, Any]:
    """Coverage by year of the daily files (minute files are not audited here).

    ``day_by_symbol`` (per-security files) and ``day_by_date`` (cross-sections, read together
    as one series, so its lifecycle counts are null) are separate because they repeat the
    same rows. Per year:

    * ``lifecycles``: those with a dated row in the year, split listed / delisted.
    * ``priced_rows``: rows with all four prices. A day that both files of one lifecycle hold
      counts once.
    * ``missing_sessions``: calendar sessions between a lifecycle's first and last priced day
      with no priced row, summed over lifecycles (``day_by_date``: with none at all).
      ``event_only_sessions`` are those with an unpriced row carrying an event; they are not
      missing. Nothing is inferred before the first or after the last priced day.
      ``missing_days`` is the distinct dates.
    * ``non_session_rows``: dated rows on a day with no session (``non_session_priced_rows``:
      the priced ones, which the archive ingest refuses).
    * ``declared_missing_days`` (``trading_days_missing``) is the sum of
      ``declared_and_missing``, ``declared_not_missing`` and ``declared_not_observable`` (not
      a session, or inside no lifecycle's span). ``missing_days`` is the sum of
      ``declared_and_missing``, ``event_only_and_missing`` and ``missing_not_declared``.

    A year holding a row or a declared day outside the calendar is ``calendar_out_of_range``
    with null counts, and days outside the calendar never extend a span."""
    daily: dict[str, list[tuple[str, FileName]]] = {BY_SYMBOL: [], BY_DATE: []}
    for relative in present:
        try:
            named = parse_file_name(relative)
        except ConnectorError:
            continue
        if named.grain == "day":
            daily[BY_DATE if named.day is not None else BY_SYMBOL].append((relative, named))
    datasets: dict[str, dict[str, Any]] = {}
    for kind, names in daily.items():
        report: dict[str, Any] = {
            "files": len(names),
            "unverified_files": sum(relative not in verified for relative, _ in names),
            "unusable_files": 0,
            "undated_rows": 0,
        }
        years = _YearCounts()
        if kind == BY_SYMBOL:
            for item in _lifecycles(root, names, report):
                years.add(item, lifecycle=True)
        else:
            whole = _Days()
            for relative, _ in names:
                days = _read_days(root, relative, report)
                if days is not None:
                    whole.priced += days.priced
                    whole.event_only += days.event_only
                    whole.dated += days.dated
            years.add(whole, lifecycle=False)
        declared: dict[str, set[str]] = {name: set() for name in _DAY_LISTS}
        for manifest, listing in listings.items():
            if _applies(manifest, kind, names):
                for name, days_listed in listing.days.items():
                    declared[name] |= days_listed
        years.declare(*(declared[name] for name in _DAY_LISTS))
        report["years"] = years.result(lifecycle=kind == BY_SYMBOL)
        datasets[kind] = report
    states = {y["state"] for item in datasets.values() for y in item["years"].values()}
    return {
        "state": OUT_OF_RANGE if OUT_OF_RANGE in states else "ok",
        "calendar_start": CALENDAR_START.isoformat(),
        "calendar_end": CALENDAR_END.isoformat(),
        "declared_day_problems": [
            {"manifest": manifest, "problem": problem}
            for manifest, listing in listings.items()
            for problem in listing.day_problems
        ],
        "datasets": datasets,
    }


def _conflicts(listings: dict[str, _Listing]) -> list[dict[str, Any]]:
    """Files listed more than once with different bytes or SHA-256. Entries that are already
    ``invalid_name`` or ``invalid_entry`` carry neither and are not compared."""
    seen: dict[str, dict[tuple[str, str | None, int | None], None]] = {}
    for manifest, listing in listings.items():
        for entry in listing.entries:
            if entry.status is None:
                key = (manifest, entry.expected_sha256, entry.expected_bytes)
                seen.setdefault(entry.path, {})[key] = None
    return [
        {
            "path": path,
            "listings": [{"manifest": m, "sha256": sha, "bytes": size} for m, sha, size in found],
        }
        for path, found in sorted(seen.items())
        if len({(sha, size) for _, sha, size in found}) > 1
    ]


def _blank(path: str, status: str) -> dict[str, Any]:
    return {
        "path": path,
        "status": status,
        "expected_sha256": None,
        "actual_sha256": None,
        "expected_bytes": None,
        "actual_bytes": None,
    }


def archive_status(
    archive_root: str | os.PathLike[str], *, max_listed: int = DEFAULT_MAX_LISTED
) -> dict[str, Any]:
    """Verify every manifest under ``archive_root`` and count its coverage (read-only).

    ``files`` lists only entries whose status is not ``ok`` (at most ``max_listed``; the
    ``counts`` always cover everything). Raises :class:`ArchiveStatusError` with
    ``archive_missing``, ``archive_unreadable`` or ``manifest_missing``. Malformed content
    never raises: it is reported per file or per manifest with a fixed status.

    ``symbols_csv`` says whether the root ``symbols.csv`` (the vendor's lifecycle table) is
    there. An archive without it can still verify (``state`` ``ok``): a partial sample whose
    manifests never listed one is intact, only incomplete.

    ``coverage_by_year`` never changes ``state``; a manifest conflict does (at most
    ``max_listed`` are listed)."""
    root = _root(archive_root)
    present: list[str] = []
    links: set[str] = set()
    manifests: list[str] = []
    odd: dict[str, dict[str, Any]] = {}  # on-disk entries that are never read
    for relative, path in _walk(root):
        if not _safe_name(relative, _MAX_ON_DISK):
            label = f"#unnamed-{sum(1 for k in odd if k.startswith('#unnamed-'))}"
            odd[label] = _blank(label, "invalid_name")
            continue
        try:
            mode = path.lstat().st_mode
        except OSError:
            odd[relative] = _blank(relative, "unreadable")
            continue
        if stat.S_ISLNK(mode):
            links.add(relative)
        elif not stat.S_ISREG(mode):
            odd[relative] = _blank(relative, "special_file")
        elif relative.rsplit("/", 1)[-1] in MANIFEST_NAMES:
            manifests.append(relative)
        else:
            present.append(relative)
    if not manifests:
        raise ArchiveStatusError("manifest_missing", "no manifest.json under the archive root")

    checked: dict[str, dict[str, Any]] = {}
    manifest_reports = []
    listings: dict[str, _Listing] = {}
    for manifest in manifests:
        path = root / manifest
        try:
            size, digest = _sha256(path)
        except OSError:
            size, digest = None, None
            listing = _Listing(problem="manifest is unreadable")
        else:
            listing = _manifest_entries(root, manifest, path)
        listings[manifest] = listing
        report = {
            "path": manifest,
            "sha256": digest,
            "bytes": size,
            "state": "ok" if listing.problem is None else "invalid",
            "problem": listing.problem,
            "entries": len(listing.entries),
        }
        manifest_reports.append(report)
        for entry in listing.entries:
            if entry.path in checked and checked[entry.path]["status"] == "ok":
                continue  # listed twice (a root manifest and a collection one): first ok wins
                # (different listings are reported by _conflicts)
            checked[entry.path] = _check(root, entry)

    listed = set(checked)
    for relative in sorted(set(present) | links):
        if relative not in listed:
            checked[relative] = _blank(relative, "extra")
    for relative, result in odd.items():
        checked.setdefault(relative, result)  # a listed path was already checked by _check
    verified = {key for key, value in checked.items() if value["status"] == "ok"}
    unreadable: set[str] = set()
    coverage = _coverage(root, sorted(set(present)), verified, unreadable)
    for relative in unreadable:
        checked.setdefault(relative, _blank(relative, "unreadable"))["status"] = "unreadable"
    counts = dict.fromkeys(STATUSES, 0)
    for result in checked.values():
        counts[result["status"]] += 1
    problems = [checked[key] for key in sorted(checked) if checked[key]["status"] != "ok"]
    bad_manifest = any(m["state"] != "ok" for m in manifest_reports)
    symbols = checked.get(SYMBOLS_CSV, {"status": "missing"})["status"]
    limit = max(0, max_listed)
    conflicts = _conflicts(listings)
    return {
        "state": "ok" if not (problems or bad_manifest or conflicts) else "mismatch",
        "manifests": manifest_reports,
        "counts": counts,
        "files": problems[:limit],
        "files_truncated": len(problems) > limit,
        "coverage": coverage,
        "coverage_by_year": _by_year(root, sorted(set(present)), verified, listings),
        "manifest_conflicts": conflicts[:limit],
        "manifest_conflicts_truncated": len(conflicts) > limit,
        "symbols_csv": {
            "present": SYMBOLS_CSV in present or SYMBOLS_CSV in links or SYMBOLS_CSV in odd,
            "status": symbols,
        },
    }


def render_json(status: dict[str, Any]) -> str:
    out = io.StringIO()
    json.dump(status, out, indent=2, sort_keys=True)
    out.write("\n")
    return out.getvalue()
