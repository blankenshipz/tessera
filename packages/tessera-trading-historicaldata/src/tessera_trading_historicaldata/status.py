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
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any

from .hdnet import COLLECTIONS, DAILY_MANIFEST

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


def _manifest_entries(root: Path, manifest: str, path: Path) -> tuple[list[_Entry], str | None]:
    """The entries a manifest lists, paths made relative to the archive root, or a problem.

    Unlike ``hdnet.parse_manifest`` (which refuses a whole manifest for one unsafe name), a
    bad entry here is kept and reported, so one traversal attempt is visible, not hidden."""
    try:
        if path.stat().st_size > MAX_MANIFEST_BYTES:
            return [], "manifest is larger than the status read allows"
        raw = path.read_bytes()
    except OSError:
        return [], "manifest is unreadable"
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError, UnicodeError):
        return [], "manifest is not JSON"
    if not isinstance(document, dict) or not isinstance(document.get("files"), list):
        return [], "manifest has no files list"
    base = manifest.rsplit("/", 1)[0] if "/" in manifest else ""
    entries: list[_Entry] = []
    for index, item in enumerate(document["files"]):
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            return [], "a manifest file entry has no name"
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
    return entries, None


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
    manifests never listed one is intact, only incomplete."""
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
    for manifest in manifests:
        path = root / manifest
        try:
            size, digest = _sha256(path)
        except OSError:
            size, digest = None, None
            entries, problem = [], "manifest is unreadable"
        else:
            entries, problem = _manifest_entries(root, manifest, path)
        report = {
            "path": manifest,
            "sha256": digest,
            "bytes": size,
            "state": "ok" if problem is None else "invalid",
            "problem": problem,
            "entries": len(entries),
        }
        manifest_reports.append(report)
        for entry in entries:
            if entry.path in checked and checked[entry.path]["status"] == "ok":
                continue  # listed twice (a root manifest and a collection one): first ok wins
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
    return {
        "state": "ok" if not problems and not bad_manifest else "mismatch",
        "manifests": manifest_reports,
        "counts": counts,
        "files": problems[:limit],
        "files_truncated": len(problems) > limit,
        "coverage": coverage,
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
