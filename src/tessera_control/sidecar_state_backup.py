"""Back up the state files that live beside the control database and are in no other backup.

Examples: the guardian's ``guardian.db``, ``service.db`` and ``custody.db``, an agent's
``reasoning.sqlite3``, the approver's ``decisions.jsonl`` and an A2A ``peer.sqlite3``. The
operator lists them; nothing is discovered.

A SQLite source is copied with SQLite's online backup API from a read-only connection inside one
read transaction, so a WAL database that is being written is captured at one instant. Its file is
never opened outside SQLite: closing such a descriptor would drop the locks of a process that has
the database open (ADR 0314). A JSON Lines source is copied up to its last whole line.

Each file is one consistent copy, but the files are copied one after another: together they are
not one instant. The copies go to a hidden sibling directory that is synced and renamed into place
with ``sidecar-backup-manifest.json`` in it. A source that is missing or cannot be copied is
recorded in the manifest and does not stop the others; the result is ``ok`` only when every
required one was copied. The copies hold whatever the sources hold, so keep the directory private.

Run it as ``python -m tessera_control.sidecar_state_backup backup|verify``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import stat
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .research_data_backup import (
    FORMAT_VERSION,
    DataBackupError,
    copy_jsonl,
    freshness,
    hash_file,
    read_manifest,
    staged_directory,
    tree_files,
    write_manifest,
)

MANIFEST = "sidecar-backup-manifest.json"
KIND = "sidecar_state_backup"
KINDS = ("sqlite", "jsonl")
COPY_SECONDS = 300.0
_SUFFIX = {"sqlite": ".sqlite3", "jsonl": ".jsonl"}
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_PAGES = 256


@dataclass(frozen=True)
class SidecarSource:
    """One file to copy. ``kind`` is ``sqlite`` or ``jsonl``; unset, the suffix decides."""

    path: Path
    name: str = ""
    kind: str = ""
    required: bool = True

    def resolved(self) -> SidecarSource:
        path = Path(self.path)
        name = self.name or path.name
        kind = self.kind or ("jsonl" if path.suffix in {".jsonl", ".ndjson"} else "sqlite")
        if not _NAME.fullmatch(name):
            raise DataBackupError("a sidecar name is letters, digits, dots, dashes, underscores")
        if kind not in KINDS:
            raise DataBackupError("a sidecar kind is sqlite or jsonl")
        return SidecarSource(path.absolute(), name, kind, self.required)


def _copy_sqlite(source: Path, target: Path) -> None:
    deadline = time.monotonic() + COPY_SECONDS

    def progress(_status: int, _remaining: int, _total: int) -> None:
        if time.monotonic() > deadline:
            raise DataBackupError("copying a sidecar database took too long")

    os.close(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
    reader = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        writer = sqlite3.connect(target)
        try:
            # One read transaction: a write in between cannot restart the copy.
            reader.execute("BEGIN")
            reader.execute("SELECT count(*) FROM sqlite_schema").fetchone()
            reader.backup(writer, pages=_PAGES, progress=progress, sleep=0.001)
            # The copy inherits a WAL header; a standalone file needs no sidecars of its own.
            if writer.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise DataBackupError("a sidecar copy is not a standalone database")
            if writer.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                raise DataBackupError("a sidecar database failed its integrity check")
        finally:
            writer.close()
    finally:
        reader.close()
    descriptor = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _copy_one(source: SidecarSource, staging: Path) -> dict[str, Any]:
    suffix = _SUFFIX[source.kind]
    relative = source.name if source.name.endswith(suffix) else source.name + suffix
    entry: dict[str, Any] = {
        "name": source.name,
        "kind": source.kind,
        "source_path": str(source.path),
        "required": source.required,
        "rel_path": None,
        "size_bytes": None,
        "sha256": None,
        "status": "missing",
    }
    target = staging / relative
    try:
        # lstat only: a descriptor on a live database would cancel its owner's locks.
        if not stat.S_ISREG(source.path.lstat().st_mode):
            return {**entry, "status": "error", "error": "not_a_regular_file"}
        dropped = 0
        if source.kind == "sqlite":
            _copy_sqlite(source.path, target)
        else:
            dropped = copy_jsonl(source.path, target)
        digest, size = hash_file(target)
    except FileNotFoundError:
        target.unlink(missing_ok=True)
        return entry
    except (OSError, sqlite3.Error, DataBackupError) as error:
        for extra in ("", "-journal", "-wal", "-shm"):
            target.with_name(target.name + extra).unlink(missing_ok=True)
        return {**entry, "status": "error", "error": type(error).__name__}
    if dropped:
        entry["torn_tail_bytes"] = dropped
    return {**entry, "rel_path": relative, "size_bytes": size, "sha256": digest, "status": "ok"}


def backup(
    sources: Iterable[SidecarSource], out: Path, *, now: datetime | None = None
) -> dict[str, Any]:
    """Copy every source into the new directory ``out``; returns a summary. Raises only when
    nothing could be written at all (a bad request or a bad output directory)."""
    wanted = [source.resolved() for source in sources]
    if not wanted:
        raise DataBackupError("list at least one sidecar file")
    # Two names that end up as one file would overwrite each other; case is ignored to be safe.
    stems = {(s.name.removesuffix(_SUFFIX[s.kind]).lower(), s.kind) for s in wanted}
    if len(stems) != len(wanted) or len({s.name for s in wanted}) != len(wanted):
        raise DataBackupError("sidecar names must be different")
    with staged_directory(Path(out).absolute(), kind="sidecar-backup") as staging:
        entries = [_copy_one(source, staging) for source in wanted]
        document = {
            "kind": KIND,
            "format_version": FORMAT_VERSION,
            "created_at": (now or datetime.now(UTC)).astimezone(UTC).isoformat(),
            "entries": entries,
        }
        digest = write_manifest(staging / MANIFEST, document)
    return {
        "ok": not _incomplete(entries),
        "manifest_sha256": digest,
        "created_at": document["created_at"],
        "entries": [_brief(entry) for entry in entries],
    }


def _brief(entry: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in entry.items() if key not in {"source_path", "sha256"}}


def _incomplete(entries: list[Any]) -> bool:
    """A required source was not copied, or any source that exists could not be."""
    return any(
        not isinstance(e, dict)
        or e.get("status") not in {"ok", "missing"}
        or (e["status"] == "missing" and e.get("required") is not False)
        for e in entries
    )


def _check_sqlite(path: Path) -> bool:
    try:
        # immutable: a finished copy nobody writes; no sidecar file is made beside it.
        connection = sqlite3.connect(
            path.absolute().as_uri() + "?mode=ro&immutable=1", uri=True, timeout=1
        )
        try:
            return connection.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
        finally:
            connection.close()
    except sqlite3.Error:
        return False


def verify(directory: Path) -> dict[str, Any]:
    """Re-hash every copy and check that each database reads. Never raises for what it finds."""
    root = Path(directory)
    problems: list[dict[str, str]] = []
    result: dict[str, Any] = {"ok": False, "problems": problems}
    try:
        document, result["manifest_sha256"] = read_manifest(root / MANIFEST)
        found, odd = tree_files(root)
    except (OSError, ValueError, DataBackupError) as error:
        problems.append({"path": MANIFEST, "problem": f"unreadable ({type(error).__name__})"})
        return result
    entries = document.get("entries")
    if (
        document.get("kind") != KIND
        or document.get("format_version") != FORMAT_VERSION
        or not isinstance(entries, list)
        or not all(isinstance(e, dict) for e in entries)
    ):
        problems.append({"path": MANIFEST, "problem": "manifest_unsupported"})
        return result
    result["created_at"] = document.get("created_at")
    if _incomplete(entries):
        problems.append({"path": MANIFEST, "problem": "a source was not copied"})
    copied = {str(e.get("rel_path")): e for e in entries if e.get("status") == "ok"}
    present = set(found) - {MANIFEST}
    problems += [{"path": n, "problem": "file_missing"} for n in sorted(set(copied) - present)]
    problems += [{"path": n, "problem": "not_in_manifest"} for n in sorted(present - set(copied))]
    problems += [{"path": n, "problem": "not_a_regular_file"} for n in odd]
    for name in sorted(present & set(copied)):
        entry = copied[name]
        try:
            digest, size = hash_file(root / name)
        except (OSError, DataBackupError) as error:
            problems.append({"path": name, "problem": f"unreadable ({type(error).__name__})"})
            continue
        if digest != entry.get("sha256") or size != entry.get("size_bytes"):
            problems.append({"path": name, "problem": "sha256_mismatch"})
        elif entry.get("kind") == "sqlite" and not _check_sqlite(root / name):
            problems.append({"path": name, "problem": "database_invalid"})
    result["file_count"] = len(copied)
    result["ok"] = not problems
    return result


def status(path: Path, *, max_age_seconds: float, now: datetime | None = None) -> dict[str, Any]:
    """The ``sidecar_state`` section of a scheduled backup receipt; never raises. ``state`` is
    ``ok``, ``stale``, ``absent`` or ``incomplete`` (recent, but a source was not copied);
    ``entries`` counts the manifest's statuses. Only ``verify`` reads the copies."""
    moment = now or datetime.now(UTC)
    section, document = freshness(path, MANIFEST, KIND, max_age_seconds=max_age_seconds, now=moment)
    if document is None:
        return section
    entries = document.get("entries")
    rows = entries if isinstance(entries, list) else [None]
    states = [e.get("status") if isinstance(e, dict) else "error" for e in rows]
    section["entries"] = {name: states.count(name) for name in ("ok", "missing", "error")}
    if section["state"] == "ok" and _incomplete(rows):
        section["state"] = "incomplete"
    return section


# -- command line -------------------------------------------------------------------------------


def _pair(text: str, *, required: bool) -> SidecarSource:
    name, separator, path = text.partition("=")
    if not separator or not name or not path:
        raise argparse.ArgumentTypeError("use NAME=PATH")
    return SidecarSource(Path(path), name, required=required)


def load_sources(path: Path) -> list[SidecarSource]:
    """Sources from a JSON list of ``{"path", "name"?, "kind"?, "required"?}`` objects."""
    try:
        rows = json.loads(Path(path).read_bytes())
    except (OSError, ValueError):
        raise DataBackupError("the sources file is not readable JSON") from None
    if not isinstance(rows, list):
        raise DataBackupError("the sources file must be a JSON list")
    sources = []
    for row in rows:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("path"), str)
            or set(row) - {"path", "name", "kind", "required"}
            or not all(isinstance(row.get(key, ""), str) for key in ("name", "kind"))
            or type(row.get("required", True)) is not bool
        ):
            raise DataBackupError("a sources entry has path, and optionally name, kind, required")
        sources.append(
            SidecarSource(
                Path(row["path"]),
                row.get("name", ""),
                row.get("kind", ""),
                row.get("required", True),
            )
        )
    return sources


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tessera_control.sidecar_state_backup",
        description="Back up sidecar state files, or check such a backup.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("backup", help="copy the listed files into a new directory")
    make.add_argument("--out", type=Path, required=True, help="a new directory")
    make.add_argument(
        "--source",
        action="append",
        default=[],
        metavar="NAME=PATH",
        type=lambda text: _pair(text, required=True),
        help="a file that must exist (repeatable)",
    )
    make.add_argument(
        "--optional-source",
        action="append",
        default=[],
        metavar="NAME=PATH",
        type=lambda text: _pair(text, required=False),
        help="a file that may be missing (repeatable)",
    )
    make.add_argument("--sources-file", type=Path, help="a JSON list of sources")
    check = commands.add_parser("verify", help="verify a backup; exit 1 if it fails")
    check.add_argument("directory", type=Path)
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "backup":
            listed = load_sources(arguments.sources_file) if arguments.sources_file else []
            sources = [*listed, *arguments.source, *arguments.optional_source]
            result = backup(sources, arguments.out)
        else:
            result = verify(arguments.directory)
    except (DataBackupError, OSError) as error:
        text = str(error) if isinstance(error, DataBackupError) else type(error).__name__
        result = {"ok": False, "error": text}
    print(json.dumps(result, sort_keys=True, indent=1))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
