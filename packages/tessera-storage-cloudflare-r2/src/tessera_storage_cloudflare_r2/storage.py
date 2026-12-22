"""Cloudflare R2 behind ``DatedDataStorage``: a local working copy plus an R2 replica.

The data API, the connector kit and admission keep working on local files exactly as with
``LocalDatedDataStorage`` (the working copy lives under ``cache_dir``, default
``data_root``). This class adds:

* **read-through**: a missing local log, custody directory or cut is fetched from R2 and
  written locally only after every object hashes to its recorded sha256;
* **sync_connector** (after an ingest): raw blobs are created write-once
  (``If-None-Match: *``), then the journals and the row log are pushed **append-only**: the
  remote object must be a byte prefix of the local file (same sha256 over that prefix), and
  the replace is conditional on its ETag, so a diverged or concurrently changed remote fails
  closed instead of being overwritten;
* **has_log** asks R2 only when there is no local log, with one short request (no retry). The
  process remembers the answer, or the failure, for ``PROBE_TTL`` seconds, so repeated
  connector listings do not wait for an R2 outage each time; ``sync_connector`` and a pulled
  log forget it. Another instance's first sync can therefore go unseen for that long;
* **publish_cut** (after a cut): every cut file and an ``_index.json`` of their sha256s are
  created write-once; an existing object with a different digest fails closed.

**Licensed data never goes through this provider: it stays local.** A connector whose
declared licence label (``Connector.licence_label``) is licensed or cannot be classified is
local-only: ``has_log``, ``log`` and ``custody`` answer from the working copy, and
``sync_connector`` and ``verify_connector`` answer ``{"skipped": "licensed_local_only"}``, all
without a request. ``publish_cut`` skips a cut whose manifest names such a source in the same
way, and refuses a cut whose manifest is missing, unreadable or names no source (nothing is
known about its rows). A pulled cut must name only unlicensed sources before it is written
locally. Licensed data is placed only through ``platform.artifacts`` under an owner-approved
licence policy.

Key layout (deterministic, opaque, no secrets)::

    <prefix>/v1/logs/<connector>/rows.jsonl
    <prefix>/v1/custody/<connector>/{ingests.jsonl,raw-index.jsonl}
    <prefix>/v1/custody/<connector>/raw/<aa>/<sha256>
    <prefix>/v1/cuts/<dreq id>/{dated-rows.json,dated-rows.jsonl,_index.json}
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tessera_control import platform_artifacts_storage
from tessera_control.connector_kit import INGEST_JOURNAL, RAW_INDEX, RawCustody
from tessera_control.dated_data_store import LocalDatedDataStorage
from tessera_control.dated_rows import CUT_MANIFEST, DatedRowLog
from tessera_control.licensed_labels import is_licensed_label

from .client import R2Client, R2StorageError

LAYOUT = "v1"
CUT_INDEX = "_index.json"
_FILE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SHA = re.compile(r"^[a-f0-9]{64}$")
JOURNALS = (INGEST_JOURNAL, RAW_INDEX)
LICENSED_REFUSAL = "licensed data is placed only through platform.artifacts"
SKIPPED_LICENSED = "licensed_local_only"
PROBE_TTL = 60.0  # seconds a ``has_log`` answer or failure is remembered
PROBE_TIMEOUT = 5.0  # seconds; ``has_log`` makes one attempt

# Process-wide, because the data API opens the storage again for every request. Keyed by the
# client's identity, the prefix, the local root and the connector; the value is the monotonic
# expiry and the answer, or the failure to raise again.
_Probe = tuple[float, "bool | R2StorageError"]
_PROBES: dict[tuple[str, str, str, str], _Probe] = {}
_PROBES_LOCK = threading.Lock()


def _connector_is_unlicensed(connector_id: str) -> bool:
    """True only when the installed connector declares an unlicensed label. An unknown or
    broken connector cannot be classified: False (fail closed)."""
    try:
        label = platform_artifacts_storage.declared_licence_label(connector_id)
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
    except (OSError, ValueError):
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


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _write_atomic(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".partial")
    temporary.write_bytes(content)
    os.replace(temporary, path)


class R2DatedDataStorage(LocalDatedDataStorage):
    provider_id = "cloudflare.r2"

    def __init__(
        self,
        root: str | Path,
        client: R2Client,
        prefix: str = "",
        *,
        clock: Callable[[], float] = time.monotonic,
    ):
        super().__init__(root)
        self._clock = clock
        self.client = client
        self.prefix = prefix.strip("/")

    def __repr__(self) -> str:
        return f"R2DatedDataStorage(root={str(self.root)!r}, [remote redacted])"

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
        path = self.root / "logs" / self._connector(connector_id) / "rows.jsonl"
        if not path.exists() and _connector_is_unlicensed(connector_id):
            if self.client.head(self._log_key(connector_id)) is not None:
                _write_atomic(path, self.client.get(self._log_key(connector_id)))
                self._forget_probe(connector_id)
        return super().log(connector_id)

    def has_log(self, connector_id: str) -> bool:
        if super().has_log(connector_id):
            return True
        if not _connector_is_unlicensed(connector_id):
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

    def custody(self, connector_id: str) -> RawCustody:
        directory = self.root / "custody" / self._connector(connector_id)
        if not directory.exists() and _connector_is_unlicensed(connector_id):
            self._pull_custody(connector_id, directory)
        return super().custody(connector_id)

    def cut_directory(self, cut_id: str) -> Path:
        directory = super().cut_directory(cut_id)
        if not directory.exists():
            self._pull_cut(cut_id, directory)
        return directory

    def _pull_custody(self, cid: str, directory: Path) -> None:
        present = {n: self.client.head(self._custody_key(cid, n)) for n in JOURNALS}
        if not any(present.values()):
            return
        staging = Path(tempfile.mkdtemp(prefix=f".{cid}.pull-", dir=self._parent(directory)))
        try:
            for name, info in present.items():
                if info is not None:
                    (staging / name).write_bytes(self.client.get(self._custody_key(cid, name)))
            for digest in self._indexed_digests(staging / RAW_INDEX):
                blob = self.client.get(
                    self._custody_key(cid, "raw", digest[:2], digest), expected_sha256=digest
                )
                _write_atomic(staging / "raw" / digest[:2] / digest, blob)
            os.replace(staging, directory)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    def _pull_cut(self, cut_id: str, directory: Path) -> None:
        if self.client.head(self._cut_key(cut_id, CUT_INDEX)) is None:
            return
        files = self._cut_index(json.loads(self.client.get(self._cut_key(cut_id, CUT_INDEX))))
        staging = Path(tempfile.mkdtemp(prefix=f".{cut_id}.pull-", dir=self._parent(directory)))
        try:
            for name, digest in files.items():
                content = self.client.get(self._cut_key(cut_id, name), expected_sha256=digest)
                (staging / name).write_bytes(content)
            if _cut_is_licensed(staging / CUT_MANIFEST) is not False:
                raise R2StorageError("pull", cut_id, LICENSED_REFUSAL)
            os.replace(staging, directory)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise

    @staticmethod
    def _parent(directory: Path) -> Path:
        directory.parent.mkdir(parents=True, exist_ok=True)
        return directory.parent

    @staticmethod
    def _indexed_digests(path: Path) -> list[str]:
        if not path.exists():
            return []
        digests = []
        for line in path.read_text(encoding="utf-8").splitlines():
            digest = json.loads(line).get("sha256")
            if not isinstance(digest, str) or not _SHA.match(digest):
                raise R2StorageError("get", RAW_INDEX, "raw index names an invalid sha256")
            if digest not in digests:
                digests.append(digest)
        return digests

    @staticmethod
    def _cut_index(index: Any) -> dict[str, str]:
        files = index.get("files") if isinstance(index, dict) else None
        if not isinstance(files, list) or not files:
            raise R2StorageError("get", CUT_INDEX, "cut index is malformed")
        out = {}
        for item in files:
            name, digest = item.get("name"), item.get("sha256")
            if not (isinstance(name, str) and _FILE.match(name) and name != CUT_INDEX):
                raise R2StorageError("get", CUT_INDEX, "cut index names an unsafe file")
            if not (isinstance(digest, str) and _SHA.match(digest)):
                raise R2StorageError("get", CUT_INDEX, "cut index names an invalid sha256")
            out[name] = digest
        return out

    # -- StorageReplication ------------------------------------------------------------------

    def _push_append_only(self, key: str, content: bytes, stats: dict[str, int]) -> None:
        info = self.client.head(key)
        if info is None:
            if self.client.put(key, content, create_only=True) is None:
                raise R2StorageError("put", key, "the object appeared during sync")
            stats["objects_written"] += 1
            stats["bytes_written"] += len(content)
            return
        if info.sha256 is None or info.size < 0:
            raise R2StorageError("sync", key, "remote object has no recorded sha256")
        if info.size > len(content):
            raise R2StorageError("sync", key, "remote is ahead of the local working copy")
        if _sha(content[: info.size]) != info.sha256:
            raise R2StorageError("sync", key, "remote diverged from the local working copy")
        if info.size == len(content):
            return
        if not info.etag:
            raise R2StorageError("sync", key, "remote object has no ETag")
        self.client.put(key, content, if_match=info.etag)
        stats["objects_written"] += 1
        stats["bytes_written"] += len(content)

    def _push_once(self, key: str, content: bytes, stats: dict[str, int]) -> None:
        if self.client.put(key, content, create_only=True) is None:
            info = self.client.head(key)
            if info is None or info.sha256 != _sha(content):
                raise R2StorageError("sync", key, "a different object already has this key")
            return
        stats["objects_written"] += 1
        stats["bytes_written"] += len(content)

    def sync_connector(self, connector_id: str) -> dict[str, Any]:
        """Push one connector's custody and row log. Order: blobs, journals, log, so a
        remote journal or log never references bytes the remote does not hold. A no-op for a
        licensed or unclassifiable connector."""
        cid = self._connector(connector_id)
        if not _connector_is_unlicensed(cid):
            return {"skipped": SKIPPED_LICENSED}
        try:
            return self._sync(cid)
        finally:  # a failed sync may have written the log too
            self._forget_probe(cid)

    def _sync(self, cid: str) -> dict[str, Any]:
        stats = {"objects_written": 0, "bytes_written": 0}
        directory = self.root / "custody" / cid
        index_path = directory / RAW_INDEX
        remote_index = self.client.head(self._custody_key(cid, RAW_INDEX))
        pushed: set[str] = set()
        if remote_index is not None and index_path.exists():
            local_index = index_path.read_bytes()
            if remote_index.size >= 0 and remote_index.size <= len(local_index):
                head = local_index[: remote_index.size]
                if _sha(head) == remote_index.sha256:
                    for line in head.decode("utf-8").splitlines():
                        pushed.add(json.loads(line)["sha256"])
        for digest in self._indexed_digests(index_path):
            if digest in pushed:
                continue
            blob = (directory / "raw" / digest[:2] / digest).read_bytes()
            if _sha(blob) != digest:
                raise R2StorageError("sync", digest, "local raw payload is corrupt")
            self._push_once(self._custody_key(cid, "raw", digest[:2], digest), blob, stats)
        for name in JOURNALS:
            path = directory / name
            if path.exists():
                self._push_append_only(self._custody_key(cid, name), path.read_bytes(), stats)
        log_path = self.root / "logs" / cid / "rows.jsonl"
        log_sha = None
        if log_path.exists():
            content = log_path.read_bytes()
            log_sha = _sha(content)
            self._push_append_only(self._log_key(cid), content, stats)
        return {"provider": self.provider_id, **stats, "log_sha256": log_sha}

    def publish_cut(self, cut_id: str) -> dict[str, Any]:
        directory = super().cut_directory(cut_id)
        licensed = _cut_is_licensed(directory / CUT_MANIFEST)
        if licensed:
            return {"skipped": SKIPPED_LICENSED}
        if licensed is None:
            raise R2StorageError("publish", cut_id, LICENSED_REFUSAL)
        stats = {"objects_written": 0, "bytes_written": 0}
        files = []
        for path in sorted(directory.iterdir()):
            if not path.is_file() or not _FILE.match(path.name) or path.name == CUT_INDEX:
                continue
            content = path.read_bytes()
            self._push_once(self._cut_key(cut_id, path.name), content, stats)
            files.append({"name": path.name, "sha256": _sha(content), "size": len(content)})
        if not files:
            raise R2StorageError("publish", cut_id, "the cut directory is empty")
        index = json.dumps({"cut_id": cut_id, "files": files}, sort_keys=True).encode()
        self._push_once(self._cut_key(cut_id, CUT_INDEX), index, stats)
        return {"provider": self.provider_id, **stats, "index_sha256": _sha(index)}

    def verify_connector(self, connector_id: str) -> dict[str, Any]:
        """Hashed read of the remote log, compared with the local working copy. Skipped for
        a licensed or unclassifiable connector, which has no remote copy."""
        cid = self._connector(connector_id)
        if not _connector_is_unlicensed(cid):
            return {"provider": self.provider_id, "skipped": SKIPPED_LICENSED}
        remote = self.client.get(self._log_key(cid))
        local_path = self.root / "logs" / cid / "rows.jsonl"
        local = local_path.read_bytes() if local_path.exists() else b""
        return {
            "provider": self.provider_id,
            "remote_size": len(remote),
            "remote_sha256": _sha(remote),
            "remote_is_prefix_of_local": local[: len(remote)] == remote,
            "level": "sha256",
        }
