"""Cloudflare R2 behind ``DatedDataStorage``: a local working copy plus an R2 replica.

The data API, the connector kit and admission keep working on local files exactly as with
``LocalDatedDataStorage`` (the working copy lives under ``cache_dir``, default
``data_root``). This class adds:

* **read-through**: a missing local log, custody directory or cut is fetched from R2 and
  written locally only after every object hashes to its recorded sha256. A local log that is
  shorter than the remote one, or damaged, is fetched again (``_check_local_log``);
* **sync_connector** (after an ingest): raw blobs are created write-once
  (``If-None-Match: *``), then the journals and the row log are pushed **append-only**: the
  remote file must be a byte prefix of the local one (same sha256 over that prefix), only the
  new bytes are sent, as write-once segments, and the manifest naming them is replaced under
  its ETag (``segments.py``). A diverged remote fails closed instead of being overwritten;
* **has_log** asks R2 only when there is no local log, with one short request (no retry). The
  process remembers the answer, or the failure, for ``PROBE_TTL`` seconds, so repeated
  connector listings do not wait for an R2 outage each time; ``sync_connector`` and a pulled
  log forget it. Another instance's first sync can therefore go unseen for that long;
* **publish_cut** (after a cut): every cut file and an ``_index.json`` of their sha256s are
  created write-once; an existing object with a different digest fails closed. A segmented
  (v2) cut's segments are created too, under their sha256, and the index lists them;
* **audit_replicas** and **delete**: what the bucket holds, and the removal of one object that
  such an audit lists (``audit.py``). Nothing else here deletes, but for a staging session's own
  temporary uploads (``plans.py``);

* **filesets and staging**: publishing a set of files with a manifest, and the plans that let a
  worker load a slice of a dataset without a credential (``filesets.py``, ``plans.py``).

**Licensed data stays local unless the operator opted in.** By default, a connector whose
declared licence label (``Connector.licence_label``) is licensed or cannot be classified is
local-only: ``has_log``, ``log`` and ``custody`` answer from the working copy, and
``sync_connector`` and ``verify_connector`` answer ``{"skipped": "licensed_local_only"}``, all
without a request (only an audit and a deletion look at copies made under an earlier label).
``publish_cut`` skips a cut whose manifest names such a source in the same
way, and refuses a cut whose manifest is missing, unreadable or names no source (nothing is
known about its rows). A pulled cut must name only unlicensed sources before it is written
locally.

With ``allow_licensed_data`` and a bucket declared private (``licensed.py``), data under a known
licence label takes the same paths as unlicensed data, and every object written for it says so in
its metadata. What cannot be classified is still skipped or refused exactly as above.

Key layout (deterministic, opaque, no secrets)::

    <prefix>/v1/logs/<connector>/rows.jsonl
    <prefix>/v1/custody/<connector>/{ingests.jsonl,raw-index.jsonl}
    <prefix>/v1/custody/<connector>/raw/<aa>/<sha256>
    <prefix>/v1/cuts/<dreq id>/{dated-rows.json,dated-rows.jsonl,_index.json}
    <prefix>/v1/segments/<aa>/<sha256>
    <prefix>/v1/files/<connector or session>/<aa>/<sha256>
    <prefix>/v1/filesets/<fileset id>/manifest.json
    <prefix>/v1/staging/<session>/{session.json,out/...}

Beside each ``.jsonl`` file of a log or custody: ``<file>.manifest.json`` and ``<file>.segments/``.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from tessera_control.connector_kit import (
    INGEST_JOURNAL,
    RAW_INDEX,
    RawCustody,
    fsync_directory,
    recover_log,
    utc_now,
    write_durably,
)
from tessera_control.dated_rows import CUT_MANIFEST, CUT_VERSION_V2, DatedRowError, DatedRowLog
from tessera_control.licensed_labels import is_licensed_label
from tessera_control.storage_provider_kit import (
    LocalDatedDataStorage,
    SegmentStore,
    declared_licence_label,
)

from . import licensed, segments
from .audit import ReplicaAuditEntry, ReplicaAuditReport
from .client import R2Client, R2StorageError
from .segments import RemoteFile, parse_json, put_once
from .segments import sha256 as _sha

if TYPE_CHECKING:
    from .filesets import Fileset
    from .staging import Plan

LAYOUT = "v1"
CUT_INDEX = "_index.json"
_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA = re.compile(r"^[a-f0-9]{64}\Z")
_SESSION = re.compile(r"stg_[0-9a-f]{32}")  # a staging session, the other owner of ``files``
_AUDIT_KINDS = {
    "logs": "log",
    "custody": "custody",
    "cuts": "cut",
    "files": "file",
    "filesets": "fileset",
    "staging": "staging",
}
JOURNALS = (INGEST_JOURNAL, RAW_INDEX)
LICENSED_REFUSAL = "licensed data is placed only through platform.artifacts"
SKIPPED_LICENSED = "licensed_local_only"
MAX_SEGMENT_BYTES = 64 * 1024 * 1024  # one PUT; there is no multipart upload
PROBE_TTL = 60.0  # seconds a ``has_log`` answer or failure is remembered
PROBE_TIMEOUT = 5.0  # seconds; ``has_log`` makes one attempt
PRIVATE_TTL = 600.0  # seconds a passed check that the bucket is not public is remembered

# Process-wide, because the data API opens the storage again for every request. Keyed by the
# client's identity, the prefix, the local root and the connector; the value is the monotonic
# expiry and the answer, or the failure to raise again.
_Probe = tuple[float, "bool | R2StorageError"]
_PROBES: dict[tuple[str, str, str, str], _Probe] = {}
# The same for the size and digest of a remote log that has a local copy (None: no answer).
_REMOTE_LOGS: dict[tuple[str, str, str, str], tuple[float, RemoteFile | None]] = {}
# The local log last found to hold its remote one: its size, its mtime and the remote digest.
_VERIFIED_LOGS: dict[tuple[str, str, str, str], tuple[int, int, str]] = {}
# When the last passed check of a bucket (the client's identity) expires.
_PRIVATE: dict[str, float] = {}
_PROBES_LOCK = threading.Lock()
_logger = logging.getLogger(__name__)


def _connector_is_unlicensed(connector_id: str) -> bool:
    """True only when the installed connector declares an unlicensed label. An unknown or
    broken connector cannot be classified: False (fail closed)."""
    try:
        label = declared_licence_label(connector_id)
    except Exception:  # noqa: BLE001 - unclassifiable data is never replicated
        return False
    return not is_licensed_label(label)


def _cut_is_licensed(manifest: Path) -> bool | None:
    """False when every source the cut manifest names is unlicensed, True when one is
    licensed or unclassifiable. None when nothing is known about the rows: no manifest, an
    unreadable or malformed one, no ``sources`` key or an empty list (a cut written through
    the library API with ``sources=()``, or an older cut)."""
    if not manifest.is_file():
        return None
    try:
        document = json.loads(manifest.read_bytes())
    except (OSError, ValueError, RecursionError):
        return None
    sources = document.get("sources") if isinstance(document, dict) else None
    if not isinstance(sources, list) or not sources:
        return None
    named = []
    for source in sources:
        if not isinstance(source, dict):
            return None
        cid, label = source.get("connector_id"), source.get("licence_label")
        if not isinstance(cid, str) or not isinstance(label, str):
            return None
        named.append((cid, label))
    return any(
        is_licensed_label(label) or not _connector_is_unlicensed(cid) for cid, label in named
    )


def _write_atomic(path: Path, content: bytes) -> None:
    """Whole or not at all, also after a power loss: a temporary file of its own name, fsynced,
    renamed, and the directory fsynced; removed again on failure."""
    write_durably(path, content)


def _complete_lines(content: bytes) -> bytes:
    """``content`` without a last line a crash left unfinished."""
    return content[: content.rfind(b"\n") + 1]


@contextlib.contextmanager
def _locked(path: Path, mode: int) -> Iterator[None]:
    """``flock`` on ``path``. ``BlockingIOError`` when ``mode`` has ``LOCK_NB`` and it is taken."""
    with path.open("ab" if mode & fcntl.LOCK_EX else "rb") as handle:
        fcntl.flock(handle.fileno(), mode)
        yield  # closing the file releases the lock


@dataclass(frozen=True)
class _Snapshot:
    """One connector's local files as they were at one moment; None for a file not there."""

    log: bytes | None
    journals: dict[str, bytes | None]


class R2DatedDataStorage(LocalDatedDataStorage):
    provider_id = "cloudflare.r2"
    journals = JOURNALS
    raw_index = RAW_INDEX

    def __init__(
        self,
        root: str | Path,
        client: R2Client,
        prefix: str = "",
        *,
        clock: Callable[[], float] = time.monotonic,
        allow_licensed_data: bool = False,
        bucket_access: str | None = None,
    ):
        super().__init__(root)
        self._clock = clock
        self.client = client
        self.prefix = prefix.strip("/")
        self.allow_licensed_data = licensed.check_opt_in(allow_licensed_data, bucket_access)

    def __repr__(self) -> str:
        return f"R2DatedDataStorage(root={str(self.root)!r}, [remote redacted])"

    # -- licensed data -----------------------------------------------------------------------

    def placeable_labels(self, connector_id: str) -> licensed.Labels | None:
        """The licensed labels (none for unlicensed data) under which this connector's data may
        be stored remotely; None when it must stay local."""
        labels = licensed.connector_labels(connector_id)
        return None if labels and not self.allow_licensed_data else labels

    def _may_place(self, connector_id: str) -> bool:
        return self.placeable_labels(connector_id) is not None

    def placeable_cut_labels(self, document: Any) -> licensed.Labels | None:
        """``placeable_labels`` for the sources of a cut manifest."""
        labels = licensed.source_labels(document)
        return None if labels and not self.allow_licensed_data else labels

    def require_private(self, labels: licensed.Labels) -> None:
        """Before licensed data moves: the bucket must refuse a request without a signature. A
        pass is remembered for ``PRIVATE_TTL`` seconds; any doubt fails closed."""
        if not labels:
            return
        if not self.allow_licensed_data:
            raise R2StorageError("place", "", LICENSED_REFUSAL)
        identity = self.client.identity()
        with _PROBES_LOCK:
            if self._clock() < _PRIVATE.get(identity, float("-inf")):
                return
        if not self.client.refuses_anonymous():
            raise R2StorageError("place", "", "the bucket answers requests without a signature")
        with _PROBES_LOCK:
            _PRIVATE[identity] = self._clock() + PRIVATE_TTL

    def writer(self, labels: licensed.Labels) -> R2Client:
        """The client to write data under ``labels`` with. For licensed data the bucket is
        checked and each object records the opt-in and the labels."""
        if not labels:
            return self.client
        self.require_private(labels)
        return self.client.tagged(licensed.provenance(labels))

    # -- keys --------------------------------------------------------------------------------

    def key(self, *parts: str) -> str:
        return "/".join(p for p in (self.prefix, LAYOUT, *parts) if p)

    def _log_key(self, cid: str) -> str:
        return self.key("logs", self._connector(cid), "rows.jsonl")

    def _custody_key(self, cid: str, *parts: str) -> str:
        return self.key("custody", self._connector(cid), *parts)

    def _cut_key(self, cut_id: str, name: str) -> str:
        return self.key("cuts", cut_id, name)

    # -- DatedDataStorage (read-through) -----------------------------------------------------

    def log(self, connector_id: str) -> DatedRowLog:
        cid = self._connector(connector_id)
        path = self._log_path(cid)
        labels = self.placeable_labels(cid)
        if labels is not None:
            if path.exists():
                self._check_local_log(cid, path)
            else:
                self.require_private(labels)
                content = segments.read(self.client, self._log_key(cid))
                if content is not None:
                    _write_atomic(path, content)
                    self._forget_probe(cid)
        return super().log(cid)

    def _log_path(self, cid: str) -> Path:
        return self.root / "logs" / cid / "rows.jsonl"

    def _check_local_log(self, cid: str, path: Path) -> None:
        """Fetch the log again when the local copy lost bytes the remote has.

        That is a local file that is a shorter prefix of the remote (a crash, or another
        instance synced since), or one whose hash chain is broken; the damaged bytes of the
        latter are kept beside it. A valid log that differs from the remote is left alone: its
        rows may be nowhere else, and ``sync_connector`` refuses it. So is any log while a
        writer holds its lock, or when R2 does not answer (one attempt, remembered)."""
        remote = self._remote_log(cid)
        if remote is None or self._verified(cid, path, remote):
            return
        try:
            with _locked(path.with_name(path.name + ".lock"), fcntl.LOCK_EX | fcntl.LOCK_NB):
                local = path.read_bytes()
                if self._holds(local, remote):
                    return
                self.require_private(self.placeable_labels(cid) or ())
                content = segments.read(self.client, self._log_key(cid))
                if content is None:
                    return
                if not content.startswith(_complete_lines(local)):
                    if self._is_intact(path):
                        _logger.warning("%s: the local log diverged from its replica", cid)
                        return
                    _write_atomic(path.with_name(f"{path.name}.damaged-{_sha(local)[:16]}"), local)
                _write_atomic(path, content)
        except BlockingIOError:
            return
        except R2StorageError as failure:
            _logger.warning("%s: the local log could not be repaired: %s", cid, failure)
            return
        self._forget_probe(cid)
        _logger.warning("%s: a short or damaged local log was fetched again", cid)

    def _verified(self, cid: str, path: Path, remote: RemoteFile) -> bool:
        """``_holds`` for the log at ``path``, hashed again only when the file or the remote
        changed. The file is looked at before it is read, so a later write is never missed."""
        found = path.stat()
        verdict = (found.st_size, found.st_mtime_ns, remote.sha256)
        cache_key = self._probe_key(cid)
        with _PROBES_LOCK:
            if _VERIFIED_LOGS.get(cache_key) == verdict:
                return True
        if not self._holds(path.read_bytes(), remote):
            return False
        with _PROBES_LOCK:
            _VERIFIED_LOGS[cache_key] = verdict
        return True

    @staticmethod
    def _holds(local: bytes, remote: RemoteFile) -> bool:
        return len(local) >= remote.size and _sha(local[: remote.size]) == remote.sha256

    @staticmethod
    def _is_intact(path: Path) -> bool:
        try:
            DatedRowLog(path)
        except (ValueError, RuntimeError):
            return False
        return True

    def _remote_log(self, cid: str) -> RemoteFile | None:
        """The remote log's size and digest, at most ``PROBE_TTL`` old; None when there is none
        or R2 did not say."""
        cache_key = self._probe_key(cid)
        with _PROBES_LOCK:
            expires, remote = _REMOTE_LOGS.get(cache_key, (float("-inf"), None))
        if self._clock() < expires:
            return remote
        try:
            remote = segments.find(
                self.client, self._log_key(cid), attempts=1, timeout=PROBE_TIMEOUT
            )
        except R2StorageError as failure:
            _logger.warning("%s: the local log was not compared with R2: %s", cid, failure)
            remote = None
        with _PROBES_LOCK:
            _REMOTE_LOGS[cache_key] = (self._clock() + PROBE_TTL, remote)
        return remote

    def has_log(self, connector_id: str) -> bool:
        if super().has_log(connector_id):
            return True
        if not self._may_place(connector_id):
            return False  # licensed or unclassifiable: no request, nothing is off-box by policy
        return self._probe_log(connector_id)

    def _probe_key(self, cid: str) -> tuple[str, str, str, str]:
        return (self.client.identity(), self.prefix, str(self.root), cid)

    def _probe_log(self, cid: str) -> bool:
        """Whether R2 holds the log, from the last ``PROBE_TTL`` seconds when known."""
        cache_key = self._probe_key(cid)
        with _PROBES_LOCK:
            expires, answer = _PROBES.get(cache_key, (float("-inf"), False))
        if self._clock() >= expires:
            try:
                info = self.client.head(self._log_key(cid), attempts=1, timeout=PROBE_TIMEOUT)
                answer = info is not None
            except R2StorageError as failure:
                answer = failure
            with _PROBES_LOCK:
                _PROBES[cache_key] = (self._clock() + PROBE_TTL, answer)
        if isinstance(answer, R2StorageError):
            # A new error each time: a cached one would collect every caller's traceback.
            raise R2StorageError(
                answer.op,
                answer.key,
                answer.why,
                s3_code=answer.s3_code,
                retryable=answer.retryable,
            )
        return answer

    def _forget_probe(self, cid: str) -> None:
        with _PROBES_LOCK:
            _PROBES.pop(self._probe_key(cid), None)
            _REMOTE_LOGS.pop(self._probe_key(cid), None)

    def custody(self, connector_id: str) -> RawCustody:
        directory = self.root / "custody" / self._connector(connector_id)
        labels = None if directory.exists() else self.placeable_labels(connector_id)
        if labels is not None:
            self.require_private(labels)
            self._pull_custody(connector_id, directory)
        return super().custody(connector_id)

    def cut_directory(self, cut_id: str) -> Path:
        directory = super().cut_directory(cut_id)
        if not directory.exists():
            self._pull_cut(cut_id, directory)
        return directory

    def _pull_custody(self, cid: str, directory: Path) -> None:
        journals = {n: segments.read(self.client, self._custody_key(cid, n)) for n in JOURNALS}
        if all(content is None for content in journals.values()):
            return
        digests = self._indexed_digests(journals[RAW_INDEX] or b"")
        staging = Path(tempfile.mkdtemp(prefix=f".{cid}.pull-", dir=self._parent(directory)))
        try:
            for name, content in journals.items():
                if content is not None:
                    _write_atomic(staging / name, content)
            for digest in digests:
                blob = self.client.get(
                    self._custody_key(cid, "raw", digest[:2], digest), expected_sha256=digest
                )
                _write_atomic(staging / "raw" / digest[:2] / digest, blob)
            os.replace(staging, directory)
            fsync_directory(directory.parent)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    def _pull_cut(self, cut_id: str, directory: Path) -> None:
        index_key = self._cut_key(cut_id, CUT_INDEX)
        found = self.client.read(index_key)
        if found is None:
            return
        files = self._cut_index(parse_json(found[0], "get", index_key, "cut index"))
        staging = Path(tempfile.mkdtemp(prefix=f".{cut_id}.pull-", dir=self._parent(directory)))
        try:
            for name, digest in files.items():
                content = self.client.get(self._cut_key(cut_id, name), expected_sha256=digest)
                _write_atomic(staging / name, content)
            if _cut_is_licensed(staging / CUT_MANIFEST) is not False:
                labels = self._opted_in_cut_labels(staging / CUT_MANIFEST)
                if labels is None:
                    raise R2StorageError("pull", cut_id, LICENSED_REFUSAL)
                self.require_private(labels)
            os.replace(staging, directory)
            fsync_directory(directory.parent)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    @staticmethod
    def _parent(directory: Path) -> Path:
        directory.parent.mkdir(parents=True, exist_ok=True)
        return directory.parent

    @staticmethod
    def _indexed_digests(content: bytes) -> list[str]:
        """Every sha256 the raw index names, once each. A line that is not a whole entry, the
        last one too, is an error: a payload it stood for would silently be left out."""
        digests: dict[str, None] = {}
        for line in content.splitlines():
            digest = parse_json(line, "get", RAW_INDEX, "raw index").get("sha256")
            if not isinstance(digest, str) or not _SHA.match(digest):
                raise R2StorageError(
                    "get", RAW_INDEX, "malformed raw index: an entry has an invalid sha256"
                )
            digests[digest] = None
        return list(digests)

    @staticmethod
    def _cut_index(index: Any) -> dict[str, str]:
        files = index.get("files") if isinstance(index, dict) else None
        if not isinstance(files, list) or not files:
            raise R2StorageError("get", CUT_INDEX, "malformed cut index: no files")
        out = {}
        for item in files:
            if not isinstance(item, dict):
                raise R2StorageError("get", CUT_INDEX, "malformed cut index: not a file entry")
            name, digest = item.get("name"), item.get("sha256")
            if not (isinstance(name, str) and _FILE.match(name) and name != CUT_INDEX):
                raise R2StorageError(
                    "get", CUT_INDEX, "malformed cut index: it names an unsafe file"
                )
            if not (isinstance(digest, str) and _SHA.match(digest)):
                raise R2StorageError(
                    "get", CUT_INDEX, "malformed cut index: it names an invalid sha256"
                )
            out[name] = digest
        return out

    # -- StorageReplication ------------------------------------------------------------------

    def sync_connector(self, connector_id: str) -> dict[str, Any]:
        """Push one connector's custody and row log. Order: blobs, journals, log, so a
        remote journal or log never references bytes the remote does not hold. A no-op for a
        licensed (without the opt-in) or unclassifiable connector."""
        cid = self._connector(connector_id)
        labels = self.placeable_labels(cid)
        if labels is None:
            return {"skipped": SKIPPED_LICENSED}
        try:
            return self._sync(cid, self.writer(labels))
        finally:  # a failed sync may have written the log too
            self._forget_probe(cid)

    def _snapshot(self, cid: str) -> _Snapshot:
        """The log and journals, read once under the log's writer lock.

        Part of a batch whose writer died is rolled back first (``recover_log``): the remote is
        append-only, so rows the next ingest removes must never reach it. Only the ingest
        journal can show such a batch, and it names the batch before any row is written; the
        log is read before the journal, so without a journal the log holds no part of one."""
        log_path = self._log_path(cid)
        if not self.has_local_custody(cid):
            lock_path = log_path.with_name(log_path.name + ".lock")
            with contextlib.ExitStack() as stack:
                if log_path.exists() or lock_path.exists():
                    stack.enter_context(_locked(lock_path, fcntl.LOCK_EX))
                snapshot = self._read_snapshot(cid)
            if snapshot.journals[INGEST_JOURNAL] is None:
                return snapshot
            # The first ingest began meanwhile: start over with its journal.
        try:
            log = DatedRowLog(log_path)
            with log.locked():
                recover_log(log, RawCustody(self.root / "custody" / cid))
                return self._read_snapshot(cid)
        except DatedRowError as failure:
            why = f"the local log cannot be verified ({type(failure).__name__})"
            raise R2StorageError("sync", self._log_key(cid), why) from failure

    def _read_snapshot(self, cid: str) -> _Snapshot:
        """``_snapshot``'s reads; the caller holds the log's writer lock.

        The raw index is read last: custody indexes a payload before the log or the ingest
        journal can name it, so the snapshot holds every payload they refer to. An unfinished
        last line of the log or the ingest journal is left out; its writer cuts it off."""
        log_path = self._log_path(cid)
        log = _complete_lines(log_path.read_bytes()) if log_path.exists() else None
        journals: dict[str, bytes | None] = {}
        for name in JOURNALS:
            path = self.root / "custody" / cid / name
            journals[name] = None
            if path.exists():
                with _locked(path, fcntl.LOCK_SH):  # its appenders lock the file itself
                    journals[name] = path.read_bytes()
        ingests = journals[INGEST_JOURNAL]
        if ingests is not None:
            journals[INGEST_JOURNAL] = _complete_lines(ingests)
        return _Snapshot(log, journals)

    def _sync(self, cid: str, client: R2Client) -> dict[str, Any]:
        stats = {"objects_written": 0, "bytes_written": 0, "manifests_written": 0}
        snapshot = self._snapshot(cid)
        index = snapshot.journals[RAW_INDEX] or b""
        digests = self._indexed_digests(index)
        pushed = self._pushed_digests(cid, index) if digests else set()
        for digest in digests:
            key = self._custody_key(cid, "raw", digest[:2], digest)
            if digest in pushed:
                # The remote index names it; only the store can say that it is still there.
                info = client.head(key)
                if info is not None and info.sha256 == digest:
                    continue
            put_once(client, key, self._local_blob(cid, digest), stats)
        for name, content in snapshot.journals.items():
            if content is not None:
                segments.append(client, self._custody_key(cid, name), content, stats)
        if snapshot.log is not None:
            segments.append(client, self._log_key(cid), snapshot.log, stats)
        log_sha = None if snapshot.log is None else _sha(snapshot.log)
        return {"provider": self.provider_id, **stats, "log_sha256": log_sha}

    def _pushed_digests(self, cid: str, index: bytes) -> set[str]:
        """What the remote raw index names, when it is a prefix of the local one. (When it is
        not, every blob is offered and the push of the index then fails closed.)"""
        remote = segments.find(self.client, self._custody_key(cid, RAW_INDEX))
        if remote is None or not self._holds(index, remote):
            return set()
        return set(self._indexed_digests(index[: remote.size]))

    def _local_blob(self, cid: str, digest: str) -> bytes:
        try:
            blob = (self.root / "custody" / cid / "raw" / digest[:2] / digest).read_bytes()
        except FileNotFoundError:
            raise R2StorageError("sync", digest, "local raw payload is missing") from None
        if _sha(blob) != digest:
            raise R2StorageError("sync", digest, "local raw payload is corrupt")
        return blob

    def publish_cut(self, cut_id: str) -> dict[str, Any]:
        directory = super().cut_directory(cut_id)
        is_licensed = _cut_is_licensed(directory / CUT_MANIFEST)
        if is_licensed is None:
            raise R2StorageError("publish", cut_id, LICENSED_REFUSAL)
        labels = self._opted_in_cut_labels(directory / CUT_MANIFEST) if is_licensed else ()
        if labels is None:
            return {"skipped": SKIPPED_LICENSED}
        stats = {"objects_written": 0, "bytes_written": 0}
        listed = self._cut_segments(cut_id, directory / CUT_MANIFEST)
        # Every segment is checked before the first request, and read again when it is sent.
        for digest, size in listed or ():
            self._local_segment(digest, size)
        client = self.writer(labels)
        for digest, size in listed or ():
            key = self.key("segments", digest[:2], digest)
            put_once(client, key, self._local_segment(digest, size), stats)
        files = []
        for path in sorted(directory.iterdir()):
            if not path.is_file() or not _FILE.match(path.name) or path.name == CUT_INDEX:
                continue
            content = path.read_bytes()
            put_once(client, self._cut_key(cut_id, path.name), content, stats)
            files.append({"name": path.name, "sha256": _sha(content), "size": len(content)})
        if not files:
            raise R2StorageError("publish", cut_id, "the cut directory is empty")
        document: dict[str, Any] = {"cut_id": cut_id, "files": files}
        if listed is not None:  # a v1 cut's index stays as it was
            document["segments"] = [{"sha256": digest, "size": size} for digest, size in listed]
        index = json.dumps(document, sort_keys=True).encode()
        put_once(client, self._cut_key(cut_id, CUT_INDEX), index, stats)
        return {"provider": self.provider_id, **stats, "index_sha256": _sha(index)}

    def _opted_in_cut_labels(self, manifest: Path) -> licensed.Labels | None:
        """The labels of a licensed cut that may be stored remotely; None when it may not."""
        if not self.allow_licensed_data:
            return None
        try:
            return self.placeable_cut_labels(json.loads(manifest.read_bytes()))
        except (OSError, ValueError, RecursionError):
            return None

    @staticmethod
    def _cut_segments(cut_id: str, manifest: Path) -> list[tuple[str, int]] | None:
        """``(sha256, size)`` of every segment a v2 cut lists, once each; None for a v1 cut.

        A segment path names its connector. One that ``sources`` does not name is refused: the
        licence check, which reads ``sources``, did not cover its rows."""
        document = parse_json(manifest.read_bytes(), "publish", cut_id, "cut manifest")
        if document.get("version") != CUT_VERSION_V2:
            return None
        entries = document.get("segments")
        if not isinstance(entries, list):
            raise R2StorageError("publish", cut_id, "malformed cut manifest: no segment list")
        sources = {source["connector_id"] for source in document["sources"]}
        found: dict[str, int] = {}
        for entry in entries:
            digest = entry.get("sha256") if isinstance(entry, dict) else None
            size = entry.get("size") if isinstance(entry, dict) else None
            path = entry.get("path") if isinstance(entry, dict) else None
            parts = path.split("/") if isinstance(path, str) else []
            if len(parts) != 4 or parts[0] != "segments" or parts[1] not in sources:
                raise R2StorageError("publish", cut_id, "malformed cut manifest: a segment path")
            if not (isinstance(digest, str) and _SHA.match(digest)):
                raise R2StorageError("publish", cut_id, "malformed cut manifest: a segment sha256")
            if type(size) is not int or size < 1 or found.setdefault(digest, size) != size:
                raise R2StorageError("publish", cut_id, "malformed cut manifest: a segment size")
            if size > MAX_SEGMENT_BYTES:
                raise R2StorageError("publish", digest, "the segment is larger than 64 MiB")
        return list(found.items())

    def _local_segment(self, digest: str, size: int) -> bytes:
        """The verified bytes of one stored segment; links are never followed."""
        try:
            with SegmentStore(self.root).open(digest) as handle:
                content = handle.read(size + 1)
        except (DatedRowError, OSError):
            why = "the local segment is missing or unreadable"
            raise R2StorageError("publish", digest, why) from None
        if len(content) != size or _sha(content) != digest:
            raise R2StorageError("publish", digest, "the local segment is corrupt")
        return content

    def verify_connector(self, connector_id: str) -> dict[str, Any]:
        """Hashed read of the remote log, compared with the local working copy. Skipped for
        a connector whose data must stay local, which has no remote copy."""
        cid = self._connector(connector_id)
        labels = self.placeable_labels(cid)
        if labels is None:
            return {"provider": self.provider_id, "skipped": SKIPPED_LICENSED}
        self.require_private(labels)
        remote = segments.read(self.client, self._log_key(cid))
        if remote is None:
            raise R2StorageError("get", self._log_key(cid), "object not found")
        local_path = self._log_path(cid)
        local = local_path.read_bytes() if local_path.exists() else b""
        return {
            "provider": self.provider_id,
            "remote_size": len(remote),
            "remote_sha256": _sha(remote),
            "remote_is_prefix_of_local": local[: len(remote)] == remote,
            "level": "sha256",
        }

    # -- filesets and worker staging ----------------------------------------------------------
    # Imported on use: ``python -m ...staging`` must not find its module loaded already.

    def publish_library(
        self,
        connector_id: str,
        root: Path,
        files: Mapping[str, tuple[str, int]],
        *,
        source: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Store a downloaded archive as a fileset (``filesets.publish_library``)."""
        from . import filesets

        return filesets.publish_library(self, connector_id, root, files, source=source)

    def fileset(self, fileset_id: str) -> Fileset:
        from . import filesets

        return filesets.read_fileset(self, fileset_id)

    def staging_plan(self, **options: Any) -> Plan:
        """What a worker needs to load one dataset slice (``plans.issue_plan``)."""
        from . import plans

        return plans.issue_plan(self, **options)

    def renew_outputs(self, session: str, **options: Any) -> Plan:
        from . import plans

        return plans.renew_outputs(self, session, **options)

    def accept_outputs(self, session: str) -> dict[str, Any]:
        from . import plans

        return plans.accept_outputs(self, session)

    def discard_outputs(self, session: str) -> int:
        from . import plans

        return plans.discard_outputs(self, session)

    # -- replica audit and deletion ----------------------------------------------------------

    def list_objects(self, prefix: str = "") -> Iterator[tuple[str, int]]:
        """``(key, size)`` of every object of this storage whose key starts with ``prefix`` (a
        full key prefix, as in the results). Keys outside this storage are never listed."""
        root = self.key() + "/"
        if prefix and not prefix.startswith(root):
            raise R2StorageError("list", prefix, "the prefix is outside this storage")
        return self.client.list_objects(prefix or root)

    def audit_replicas(self, connector_id: str | None = None) -> ReplicaAuditReport:
        """What the bucket holds, for one connector's log and custody or for everything.

        One HEAD for each listed object and no download. Licensed connectors are included, as
        labelled now: finding copies made before a label changed is what this is for. A copy
        stored under the opt-in has ``licensed_basis``; a licensed one without it should go."""
        prefixes = [self.key() + "/"]
        if connector_id is not None:
            cid = self._connector(connector_id)
            prefixes = [self.key(scope, cid) + "/" for scope in ("logs", "custody", "files")]
        known: dict[str, bool] = {}
        entries = []
        for prefix in prefixes:
            for key, size in self.client.list_objects(prefix):
                info = self.client.head(key)
                if info is not None:  # None: deleted since the listing
                    entries.append(self._audit_entry(key, size, info, known))
        entries.sort(key=lambda entry: entry.key)
        report = ReplicaAuditReport(
            prefix=self.key() + "/" if connector_id is None else self.key("*", connector_id),
            audited_at=utc_now(),
            entries=tuple(entries),
            missing=self._missing_blobs({entry.key for entry in entries}, connector_id),
        )
        return replace(report, token=report.seal(self._identity()))

    replica_audit = audit_replicas

    def _identity(self) -> str:
        return f"{self.client.identity()}/{self.key()}"

    def _audit_entry(
        self, key: str, size: int, info: Any, known: dict[str, bool]
    ) -> ReplicaAuditEntry:
        kind, _, rest = key.removeprefix(self.key() + "/").partition("/")
        owner, _, name = rest.partition("/")
        cid, is_licensed = None, None
        if kind in ("logs", "custody") or (kind == "files" and not _SESSION.fullmatch(owner)):
            cid = owner
            if cid not in known:
                known[cid] = not _connector_is_unlicensed(cid)
            is_licensed = known[cid]
        elif kind == "cuts":
            with contextlib.suppress(ValueError):  # not a cut id
                is_licensed = _cut_is_licensed(super().cut_directory(owner) / CUT_MANIFEST)
        basis = info.metadata.get(licensed.BASIS_META)
        labels = info.metadata.get(licensed.LABELS_META, "")
        if basis is not None and is_licensed is None:
            is_licensed = True  # it was when it was stored, and nothing here says otherwise
        intact = info.sha256 is not None and info.size == size
        if kind == "files" or (kind == "custody" and name.startswith("raw/")):
            intact = intact and name.rpartition("/")[2] == info.sha256
        return ReplicaAuditEntry(
            key=key,
            size=info.size,
            sha256=info.sha256,
            etag=info.etag,
            kind=_AUDIT_KINDS.get(kind, "other"),
            connector_id=cid,
            licensed=is_licensed,
            intact=intact,
            licensed_basis=basis,
            licence_labels=tuple(label for label in labels.split(",") if label),
        )

    def _missing_blobs(self, present: set[str], connector_id: str | None) -> tuple[str, ...]:
        custody = self.root / "custody"
        names = [connector_id] if connector_id is not None else []
        if connector_id is None and custody.is_dir():
            names = sorted(d.name for d in custody.iterdir() if not d.name.startswith("."))
        missing = []
        for cid in names:
            index = custody / cid / RAW_INDEX
            if not index.is_file() or not self._may_place(cid):
                continue
            for digest in self._indexed_digests(index.read_bytes()):
                key = self._custody_key(cid, "raw", digest[:2], digest)
                if key not in present:
                    missing.append(key)
        return tuple(missing)

    def delete(self, key: str, *, audit: ReplicaAuditReport | None = None) -> bool:
        """Delete one remote object that ``audit`` lists; the local copy is never touched.

        Refused without a report of this storage (``audit_replicas``) that names ``key``, and
        when the object is not the one it saw. False when it is already gone. The licence label
        does not matter: a copy whose connector is licensed now is the usual reason to delete."""
        if not isinstance(audit, ReplicaAuditReport) or not audit.verifies(self._identity()):
            raise R2StorageError("delete", key, "refused: no replica audit of this storage")
        entry = audit.entry(key)
        if entry is None or not key.startswith(self.key() + "/"):
            raise R2StorageError("delete", key, "refused: the replica audit does not list the key")
        info = self.client.head(key)
        if info is None:
            return False
        if not entry.matches(info):
            raise R2StorageError("delete", key, "refused: the object changed since the audit")
        deleted = self.client.delete(key)
        if entry.connector_id is not None:
            self._forget_probe(entry.connector_id)
        return deleted

    # Last in the class: the name would hide the builtin from the annotations above.
    list = list_objects
