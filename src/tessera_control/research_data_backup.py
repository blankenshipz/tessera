"""Back up the research ``data_root`` and check that the copy would restore.

A control backup does not hold the dated-row logs, the raw custody or the cuts
(``dated_data_store.LocalDatedDataStorage``). ``backup`` copies them into one new directory:

* ``logs/<connector>/rows.jsonl``, streamed while holding the log's own writer lock
  (``dated_rows.DatedRowLog.lock_path``), so no append is ever seen half done;
* ``custody/<connector>/``: the ingest journal (copied under that same lock, so the log's head is
  in it), then ``raw-index.jsonl``, then the ``raw/`` payloads it names;
* ``cuts/<cut id>/``;
* ``segments/``, at the root or under a connector's log, when a release writes it. Segment files
  never change once written, so they are hard-linked on the same filesystem and copied otherwise.

No source data is changed (a log without a lock file gets an empty one, as any writer would make):
a last line a killed writer left is finished or dropped in the copy only, as the log's next writer
would do. Lock files and ``.partial`` payloads are not copied.
Anything else found is listed in ``not_copied``, never dropped in silence.

The copy is made in a hidden sibling directory, synced, and renamed into place with
``data-backup-manifest.json`` in it. ``restore_check`` re-hashes every file, verifies each log's
hash chain and compares it with the manifest and the ingest journal. ``status`` is the cheap view
the scheduled backup receipt records: it reads the manifest and does not re-hash the files.

Run it as ``python -m tessera_control.research_data_backup backup|restore-check``.
"""

from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .connector_kit import INGEST_JOURNAL, RAW_INDEX
from .dated_rows import GENESIS, DatedRowError, DatedRowLog
from .migrations import LATEST_SCHEMA_VERSION

MANIFEST = "data-backup-manifest.json"
KIND = "research_data_backup"
FORMAT_VERSION = 1
LOCK_WAIT_SECONDS = 120.0
_CHUNK = 1 << 20
_MAX_MANIFEST_BYTES = 256 << 20
_CONNECTOR = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")
_CLOCK_SKEW_SECONDS = 300.0
_LOG_FILE = "rows.jsonl"
_SEGMENTS = "segments"


class DataBackupError(Exception):
    """A backup or check was refused. The message is fixed text and names no absolute path."""


# -- shared file helpers (also used by sidecar_state_backup) ------------------------------------


def fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _open_regular(path: Path) -> int:
    """A read descriptor of a regular file; a link at the last component is refused."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise DataBackupError("a source is not a regular file")
    return descriptor


def hash_file(path: Path) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    with os.fdopen(_open_regular(path), "rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def copy_file(source: Path, target: Path) -> None:
    """Copy one regular file to a new private file and sync it."""
    with os.fdopen(_open_regular(source), "rb") as reader, _create(target) as writer:
        shutil.copyfileobj(reader, writer, _CHUNK)
        _sync(writer)


def copy_jsonl(source: Path, target: Path, *, lock: bool = False) -> int:
    """Copy an append-only JSON Lines file as it is now, with only whole lines in the copy.

    A last line without its newline is completed when it is JSON and left out when it is not (an
    append in progress, or one a killed writer left). Returns the bytes left out. Reads no
    further than the size at the start, so a busy writer cannot keep the copy going. ``lock``
    takes the file's own ``flock`` shared, which ``connector_kit``'s journal writer holds
    exclusively for each append."""
    with os.fdopen(_open_regular(source), "rb") as reader, _create(target) as writer:
        if lock:
            _flock(reader.fileno(), fcntl.LOCK_SH, LOCK_WAIT_SECONDS)
        left = os.fstat(reader.fileno()).st_size
        while left and (chunk := reader.read(min(_CHUNK, left))):
            writer.write(chunk)
            left -= len(chunk)
        writer.flush()
        dropped = _whole_lines(writer)
        _sync(writer)
    return dropped


def _create(target: Path):
    descriptor = os.open(target, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    return os.fdopen(descriptor, "w+b")


def _sync(handle: Any) -> None:
    handle.flush()
    os.fsync(handle.fileno())


def _whole_lines(handle: Any) -> int:
    end = handle.seek(0, os.SEEK_END)
    if not end:
        return 0
    start, tail = end, b""
    while start and b"\n" not in tail:  # back to the last newline, a chunk at a time
        step = min(_CHUNK, start)
        start -= step
        handle.seek(start)
        tail = handle.read(step) + tail
    last = tail[tail.rfind(b"\n") + 1 :]
    if not last:
        return 0
    try:
        json.loads(last)
    except ValueError:
        handle.truncate(end - len(last))
        handle.seek(0, os.SEEK_END)
        return len(last)
    handle.seek(0, os.SEEK_END)
    handle.write(b"\n")
    return 0


def _flock(descriptor: int, kind: int, wait: float) -> None:
    """Take a lock another process may hold briefly; give up with a plain error."""
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(descriptor, kind | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise DataBackupError("a writer lock stayed busy; try again later") from None
            time.sleep(0.02)


@contextmanager
def staged_directory(out: Path, *, kind: str) -> Iterator[Path]:
    """A private sibling of ``out`` that becomes ``out`` by one rename, or is removed."""
    out = Path(out)
    if os.path.lexists(out) or not out.parent.is_dir():
        raise DataBackupError("the output must be a new directory under an existing directory")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    staging = out.parent / f".{kind}-{stamp}-{secrets.token_hex(4)}.partial"
    staging.mkdir(mode=0o700)
    try:
        yield staging
        for current, _dirs, _files in os.walk(staging, topdown=False):
            fsync_directory(Path(current))
        if os.path.lexists(out):
            raise DataBackupError("the output appeared while the backup was made")
        os.rename(staging, out)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    fsync_directory(out.parent)


def write_manifest(path: Path, document: dict[str, Any]) -> str:
    """Write a private, synced JSON manifest; returns the digest of its bytes."""
    data = (json.dumps(document, sort_keys=True, indent=1) + "\n").encode()
    with _create(path) as handle:
        handle.write(data)
        _sync(handle)
    return hashlib.sha256(data).hexdigest()


def read_manifest(path: Path, limit: int = _MAX_MANIFEST_BYTES) -> tuple[dict[str, Any], str]:
    """A manifest and the digest of its bytes. Raises ``OSError`` or ``ValueError``."""
    with os.fdopen(_open_regular(path), "rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError("manifest too large")
    document = json.loads(data)
    if not isinstance(document, dict):
        raise ValueError("manifest is not an object")
    return document, hashlib.sha256(data).hexdigest()


def tree_files(root: Path) -> tuple[list[str], list[str]]:
    """Every regular file under ``root``, and everything that is neither that nor a directory
    (links included), as sorted relative paths. No link is followed."""
    files: list[str] = []
    odd: list[str] = []
    stack = [(root, "")]
    while stack:
        directory, prefix = stack.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                mode = entry.stat(follow_symlinks=False).st_mode
                relative = prefix + entry.name
                if stat.S_ISDIR(mode):
                    stack.append((Path(entry.path), relative + "/"))
                else:
                    (files if stat.S_ISREG(mode) else odd).append(relative)
    return sorted(files), sorted(odd)


def newest_backup(path: Path, manifest_name: str) -> Path | None:
    """``path`` when it is itself a backup, else its newest direct child that is one (by the
    manifest's ``created_at``), else ``None``. Unreadable children are passed over."""
    if (path / manifest_name).is_file():
        return path
    # Newest written first, so the usual case reads one manifest. A manifest lists every file
    # and can be large, and this runs inside the scheduled control backup pass.
    children: list[tuple[int, str]] = []
    for name in os.listdir(path):
        if name.startswith("."):
            continue  # another run's staging directory
        try:
            children.append(((path / name / manifest_name).lstat().st_mtime_ns, name))
        except OSError:
            continue
    readable: list[tuple[datetime, str, int]] = []
    children.sort(reverse=True)
    for index, (mtime, name) in enumerate(children):
        try:
            created = _created(read_manifest(path / name / manifest_name)[0])
        except (OSError, ValueError, DataBackupError):
            continue
        readable.append((created, name, mtime))
        # Every child written before this manifest was created is older than it, unless a clock
        # or a copied tree says otherwise; then keep reading. Two manifests written within one
        # tick of the file system's clock share an mtime, so all the unread ones are compared.
        if all(other <= created.timestamp() * 1e9 for other, _ in children[index + 1 :]):
            break
    return path / max((c, n) for c, n, _ in readable)[1] if readable else None


def _created(document: dict[str, Any]) -> datetime:
    value = document.get("created_at")
    if not isinstance(value, str):
        raise ValueError("created_at is missing")
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def freshness(
    path: Path, manifest_name: str, kind: str, *, max_age_seconds: float, now: datetime
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The ``state`` / ``manifest_sha256`` / ``age_seconds`` a receipt records for the newest
    backup at ``path``, and its manifest. Never raises: what cannot be read is ``absent`` with an
    ``error`` type name. A backup stamped in the future is ``stale``, never trusted as fresh."""
    absent: dict[str, Any] = {"state": "absent", "manifest_sha256": None, "age_seconds": None}
    try:
        newest = newest_backup(Path(path), manifest_name)
        if newest is None:
            return absent, None
        document, digest = read_manifest(newest / manifest_name)
        if document.get("kind") != kind or document.get("format_version") != FORMAT_VERSION:
            return {**absent, "error": "unsupported_manifest"}, None
        age = (now - _created(document)).total_seconds()
    except FileNotFoundError:
        return absent, None
    except Exception as error:  # noqa: BLE001 - a report must never stop the control backup
        return {**absent, "error": type(error).__name__}, None
    fresh = -_CLOCK_SKEW_SECONDS <= age <= max_age_seconds
    state = "ok" if fresh else "stale"
    return {"state": state, "manifest_sha256": digest, "age_seconds": age}, document


# -- backup -------------------------------------------------------------------------------------


def control_schema_version(control_db: Path) -> int:
    """The schema version stored in a control database (SQLite, read-only)."""
    try:
        connection = sqlite3.connect(
            Path(control_db).absolute().as_uri() + "?mode=ro", uri=True, timeout=5
        )
        try:
            return int(connection.execute("SELECT schema_version FROM schema_meta").fetchone()[0])
        finally:
            connection.close()
    except (sqlite3.Error, TypeError, ValueError):
        raise DataBackupError("the control database's schema version is unreadable") from None


def _plain(path: Path) -> bool:
    try:
        return stat.S_ISDIR(path.lstat().st_mode)
    except FileNotFoundError:
        return False


def _link_or_copy(source: Path, target: Path) -> None:
    """Hard-link an immutable file, or copy it where a link is not possible."""
    if not stat.S_ISREG(source.lstat().st_mode):
        raise DataBackupError("a source is not a regular file")
    try:
        os.link(source, target, follow_symlinks=False)
    except OSError as error:
        if error.errno not in {errno.EXDEV, errno.EPERM, errno.EMLINK, errno.EOPNOTSUPP}:
            raise
        copy_file(source, target)


class _Backup:
    def __init__(self, source: Path, target: Path) -> None:
        self.source, self.target = source, target
        self.connectors: dict[str, dict[str, Any]] = {}
        self.not_copied: list[str] = []

    def _tree(self, relative: str, *, link: bool = False, partial_ok: bool = False) -> None:
        base = self.source / relative
        if not _plain(base):
            return
        files, odd = tree_files(base)
        self.not_copied += [f"{relative}/{name}" for name in odd]
        for name in files:
            if partial_ok and name.endswith(".partial"):
                continue  # a payload being written: the index does not name it yet
            target = self.target / relative / name
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            (_link_or_copy if link else copy_file)(base / name, target)

    def _leftovers(self, relative: str, known: set[str]) -> None:
        base = self.source / relative if relative else self.source
        if _plain(base):
            prefix = f"{relative}/" if relative else ""
            self.not_copied += [prefix + n for n in os.listdir(base) if n not in known]

    def _names(self, relative: str) -> list[str]:
        base = self.source / relative
        if not _plain(base):
            return []
        names = sorted(os.listdir(base))
        good = [n for n in names if _CONNECTOR.fullmatch(n) and _plain(base / n)]
        self.not_copied += [f"{relative}/{n}" for n in names if n not in good]
        return good

    def _log(self, connector: str) -> None:
        source = self.source / "logs" / connector / _LOG_FILE
        target = self.target / "logs" / connector / _LOG_FILE
        custody = self.source / "custody" / connector
        held = source.with_name(source.name + ".lock")  # ``DatedRowLog.lock_path``
        with open(held, "a") as lock:  # opened as ``DatedRowLog.locked`` does
            _flock(lock.fileno(), fcntl.LOCK_EX, LOCK_WAIT_SECONDS)
            if source.exists():
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                copy_jsonl(source, target)
            # A ``started`` entry precedes its rows, so under this lock the journal has the head.
            self._journal(custody, connector, INGEST_JOURNAL)
        if target.exists():
            head, entries = _last_entry(target)
            self.connectors[connector] = {
                "head_digest": head,
                "entry_count": entries,
                "ingest_journal": (self.target / "custody" / connector / INGEST_JOURNAL).exists(),
            }

    def _journal(self, custody: Path, connector: str, name: str) -> None:
        if (custody / name).exists():
            target = self.target / "custody" / connector / name
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            copy_jsonl(custody / name, target, lock=True)

    def run(self) -> None:
        logs, custodies = self._names("logs"), self._names("custody")
        for connector in logs:
            self._log(connector)
            self._tree(f"logs/{connector}/{_SEGMENTS}", link=True)
            self._leftovers(f"logs/{connector}", {_LOG_FILE, _LOG_FILE + ".lock", _SEGMENTS})
        for connector in custodies:
            custody = self.source / "custody" / connector
            if connector not in logs:
                self._journal(custody, connector, INGEST_JOURNAL)
            # The index before the payloads: a payload is stored before its index line.
            self._journal(custody, connector, RAW_INDEX)
            self._tree(f"custody/{connector}/raw", partial_ok=True)
            self._leftovers(f"custody/{connector}", {INGEST_JOURNAL, RAW_INDEX, "raw"})
        self._tree("cuts")
        self._tree(_SEGMENTS, link=True)
        self._leftovers("", {"logs", "custody", "cuts", _SEGMENTS})


def _last_entry(log: Path) -> tuple[str, int]:
    """Head digest and number of lines of a copied log (its chain is ``restore_check``'s job)."""
    count, last = 0, b""
    with log.open("rb") as handle:
        for line in handle:
            count, last = count + 1, line
    if not count:
        return GENESIS, 0
    try:
        return str(json.loads(last)["digest"]), count
    except (ValueError, KeyError, TypeError):
        raise DataBackupError("a dated-row log's last line is not a log entry") from None


def backup(
    data_root: Path,
    out: Path,
    *,
    schema_version: int | None = None,
    control_db: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Copy ``data_root`` into the new directory ``out``; returns a summary.

    The control schema version recorded beside the data is ``schema_version``, else the one in
    ``control_db``, else this release's."""
    if not Path(data_root).is_dir():
        raise DataBackupError("the data root is not a directory")
    source = Path(data_root).resolve()
    out = Path(out).absolute()
    if out.parent.resolve().is_relative_to(source):
        raise DataBackupError("the output must be outside the data root")
    if schema_version is None:
        schema_version = (
            LATEST_SCHEMA_VERSION if control_db is None else control_schema_version(control_db)
        )
    with staged_directory(out, kind="data-backup") as staging:
        run = _Backup(source, staging)
        run.run()
        files: dict[str, str] = {}
        total = 0
        for name in tree_files(staging)[0]:
            files[name], size = hash_file(staging / name)
            total += size
        document: dict[str, Any] = {
            "kind": KIND,
            "format_version": FORMAT_VERSION,
            "created_at": (now or datetime.now(UTC)).astimezone(UTC).isoformat(),
            "control_schema_version": schema_version,
            "connectors": run.connectors,
            "files": files,
            "total_bytes": total,
        }
        if run.not_copied:
            document["not_copied"] = sorted(run.not_copied)
        digest = write_manifest(staging / MANIFEST, document)
    result = {
        "ok": True,
        "manifest_sha256": digest,
        "created_at": document["created_at"],
        "control_schema_version": schema_version,
        "connectors": run.connectors,
        "file_count": len(files),
        "total_bytes": total,
    }
    if run.not_copied:
        result["not_copied"] = document["not_copied"]
    return result


# -- restore check ------------------------------------------------------------------------------


def _journal_heads(path: Path) -> set[str]:
    """Every log head any entry of an ingest journal names."""
    heads: set[str] = set()
    with os.fdopen(_open_regular(path), "rb") as handle:
        for line in handle:
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # damaged lines stay in a journal; recovery skips them too
            if isinstance(entry, dict):
                for key in ("log_head", "log_head_after"):
                    if isinstance(entry.get(key), str):
                        heads.add(entry[key])
    return heads


def _check_connector(root: Path, connector: str, declared: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"ok": False, "problems": []}
    problems: list[str] = result["problems"]
    if not isinstance(declared, dict) or not _CONNECTOR.fullmatch(connector):
        problems.append("manifest_entry_invalid")
        return result
    path = root / "logs" / connector / _LOG_FILE
    if not path.is_file():
        problems.append("log_missing")
        return result
    try:
        log = DatedRowLog(path)
    except (DatedRowError, OSError, ValueError, KeyError, TypeError) as error:
        detail = str(error) if isinstance(error, DatedRowError) else _kind(error)
        problems.append(f"log_invalid: {detail}")
        return result
    result.update(head_digest=log.head_digest, entry_count=len(log))
    if log.torn_tail_bytes:
        problems.append("log_torn_tail")
    if log.head_digest != declared.get("head_digest"):
        problems.append("head_digest_mismatch")
    if len(log) != declared.get("entry_count"):
        problems.append("entry_count_mismatch")
    if len(log):  # an empty log has no ingest to look for
        journal = root / "custody" / connector / INGEST_JOURNAL
        if not journal.is_file():
            problems.append("ingest_journal_missing")
        elif log.head_digest not in _journal_heads(journal):
            problems.append("head_not_in_ingest_journal")
    result["ok"] = not problems
    return result


def restore_check(directory: Path) -> dict[str, Any]:
    """Prove a backup would restore: every file is there with its digest and nothing else is,
    and every log verifies and agrees with the manifest and its ingest journal. Never raises for
    what it finds: ``ok`` is false and ``problems`` says what."""
    root = Path(directory)
    problems: list[dict[str, str]] = []
    result: dict[str, Any] = {"ok": False, "problems": problems, "connectors": {}}
    try:
        document, result["manifest_sha256"] = read_manifest(root / MANIFEST)
    except (OSError, ValueError, DataBackupError) as error:
        problems.append({"path": MANIFEST, "problem": f"manifest_unreadable ({_kind(error)})"})
        return result
    files, connectors = document.get("files"), document.get("connectors")
    if (
        document.get("kind") != KIND
        or document.get("format_version") != FORMAT_VERSION
        or not isinstance(files, dict)
        or not isinstance(connectors, dict)
    ):
        problems.append({"path": MANIFEST, "problem": "manifest_unsupported"})
        return result
    result["created_at"] = document.get("created_at")
    result["control_schema_version"] = document.get("control_schema_version")
    try:
        found, odd = tree_files(root)
    except OSError as error:
        problems.append({"path": ".", "problem": f"unreadable ({_kind(error)})"})
        return result
    present = set(found) - {MANIFEST}
    problems += [{"path": name, "problem": "file_missing"} for name in sorted(set(files) - present)]
    problems += [
        {"path": name, "problem": "not_in_manifest"} for name in sorted(present - set(files))
    ]
    problems += [{"path": name, "problem": "not_a_regular_file"} for name in odd]
    for name in sorted(present & set(files)):
        try:
            same = hash_file(root / name)[0] == files[name]
        except (OSError, DataBackupError) as error:
            problems.append({"path": name, "problem": f"unreadable ({_kind(error)})"})
            continue
        if not same:
            problems.append({"path": name, "problem": "sha256_mismatch"})
    logs = {
        parts[1]
        for name in present
        if len(parts := name.split("/")) == 3 and parts[0] == "logs" and parts[2] == _LOG_FILE
    }
    for connector in sorted(logs | set(connectors)):
        try:
            checked = _check_connector(root, connector, connectors.get(connector))
        except (OSError, DataBackupError) as error:
            checked = {"ok": False, "problems": [f"unreadable ({_kind(error)})"]}
        result["connectors"][connector] = checked
    result["file_count"] = len(files)
    result["ok"] = not problems and all(c["ok"] for c in result["connectors"].values())
    return result


def _kind(error: BaseException) -> str:
    return type(error).__name__


def status(path: Path, *, max_age_seconds: float, now: datetime | None = None) -> dict[str, Any]:
    """The ``research_data`` section of a scheduled backup receipt; never raises. ``ok`` means the
    newest backup's manifest is readable and recent. Only ``restore_check`` reads the files."""
    moment = now or datetime.now(UTC)
    return freshness(path, MANIFEST, KIND, max_age_seconds=max_age_seconds, now=moment)[0]


# -- command line -------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tessera_control.research_data_backup",
        description="Back up the research data root, or check such a backup.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("backup", help="copy the data root into a new directory")
    make.add_argument("--data-root", type=Path, required=True)
    make.add_argument("--out", type=Path, required=True, help="a new directory")
    version = make.add_mutually_exclusive_group()
    version.add_argument("--control-db", type=Path, help="read the schema version from here")
    version.add_argument("--control-schema-version", type=int)
    check = commands.add_parser("restore-check", help="verify a backup; exit 1 if it fails")
    check.add_argument("directory", type=Path)
    arguments = parser.parse_args(argv)
    try:
        if arguments.command == "backup":
            result = backup(
                arguments.data_root,
                arguments.out,
                schema_version=arguments.control_schema_version,
                control_db=arguments.control_db,
            )
        else:
            result = restore_check(arguments.directory)
    except (DataBackupError, OSError) as error:
        text = str(error) if isinstance(error, DataBackupError) else _kind(error)
        result = {"ok": False, "error": text}
    print(json.dumps(result, sort_keys=True, indent=1))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
