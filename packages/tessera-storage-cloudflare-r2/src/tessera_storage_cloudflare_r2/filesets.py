"""Filesets: a set of files stored once by content, with a write-once manifest of their sha256.

Two things are stored this way: a *library* (a downloaded archive, published for one connector)
and the accepted *outputs* of a staging session. The manifest is written last, so a fileset that
can be read is complete. Layout::

    <prefix>/v1/files/<owner>/<aa>/<sha256>          owner: a connector id or a session id
    <prefix>/v1/filesets/<fileset id>/manifest.json

A library's id is the digest of its manifest: the next version of an archive is another fileset,
and the files both have are stored once. Keys name no file, symbol or licence.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .client import R2Client, R2StorageError
from .licensed import Labels
from .segments import parse_json, put_once, sha256
from .staging import _LABEL, StagingError, _check_tree, check_path

if TYPE_CHECKING:
    from .storage import R2DatedDataStorage

FORMAT = "tessera-r2-fileset-v1"
LIBRARY, OUTPUTS = "library", "outputs"
_ID = re.compile(r"(lib|stg)_[0-9a-f]{32}")
_SHA = re.compile(r"[0-9a-f]{64}")
STAYS_LOCAL = (
    "this data stays local: it is licensed and the operator has not opted in, or it cannot be "
    "classified"
)


@dataclass(frozen=True)
class FileEntry:
    path: str
    size: int
    sha256: str

    def to_json(self) -> dict[str, Any]:
        return {"path": self.path, "sha256": self.sha256, "size": self.size}


@dataclass(frozen=True)
class Fileset:
    fileset_id: str
    kind: str
    owner: str
    connector_ids: tuple[str, ...]
    licence_labels: Labels
    files: tuple[FileEntry, ...]
    source: Mapping[str, Any]

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(entry.path for entry in self.files)


def file_key(storage: R2DatedDataStorage, owner: str, digest: str) -> str:
    return storage.key("files", owner, digest[:2], digest)


def manifest_key(storage: R2DatedDataStorage, fileset_id: str) -> str:
    if not isinstance(fileset_id, str) or not _ID.fullmatch(fileset_id):
        raise ValueError("a fileset id is lib_ or stg_ and 32 hex digits")
    return storage.key("filesets", fileset_id, "manifest.json")


def parse_entries(items: Any, op: str, key: str) -> tuple[FileEntry, ...]:
    """Checked file entries: plain unique paths, sizes and digests."""
    entries = []
    try:
        for item in items if isinstance(items, list) else [None]:
            fields = item if isinstance(item, dict) else {}
            size, digest = fields.get("size"), fields.get("sha256")
            path = check_path(fields.get("path"))
            if type(size) is not int or size < 0:
                raise R2StorageError(op, key, "malformed file list: a size")
            if not isinstance(digest, str) or not _SHA.fullmatch(digest):
                raise R2StorageError(op, key, "malformed file list: a sha256")
            entries.append(FileEntry(path, size, digest))
        _check_tree([entry.path for entry in entries])
    except StagingError as error:
        raise R2StorageError(op, key, f"malformed file list: {error}") from None
    if not entries:
        raise R2StorageError(op, key, "malformed file list: no files")
    return tuple(entries)


def put_file_once(
    client: R2Client, key: str, path: Path, entry: FileEntry, stats: dict[str, int]
) -> None:
    """Store one file unless the same bytes are there (one HEAD); other bytes fail closed."""
    info = client.head(key)
    if info is None and client.put_file(key, path, sha256=entry.sha256, size=entry.size):
        stats["objects_written"] += 1
        stats["bytes_written"] += entry.size
        return
    info = info or client.head(key)
    if info is None or info.sha256 != entry.sha256 or info.size != entry.size:
        raise R2StorageError("publish", key, "a different object already has this key")


def write_manifest(
    storage: R2DatedDataStorage,
    client: R2Client,
    *,
    kind: str,
    owner: str,
    connector_ids: tuple[str, ...],
    labels: Labels,
    files: tuple[FileEntry, ...],
    source: Mapping[str, Any],
    fileset_id: str | None = None,
) -> tuple[str, str]:
    """Create the manifest; the fileset's id and the manifest's sha256."""
    document = {
        "connector_ids": sorted(connector_ids),
        "files": [entry.to_json() for entry in sorted(files, key=lambda entry: entry.path)],
        "format": FORMAT,
        "kind": kind,
        "licence_labels": list(labels),
        "owner": owner,
        "source": dict(source),
    }
    body = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    digest = sha256(body)
    fileset_id = fileset_id or f"lib_{digest[:32]}"
    stats = {"objects_written": 0, "bytes_written": 0}
    put_once(client, manifest_key(storage, fileset_id), body, stats)
    return fileset_id, digest


def publish_library(
    storage: R2DatedDataStorage,
    connector_id: str,
    root: Path,
    files: Mapping[str, tuple[str, int]],
    *,
    source: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Store ``files`` (relative path to sha256 and size) of the directory ``root`` for one
    connector. Each file is hashed and must be the one described. Unlike ``sync_connector``, data
    that must stay local is an error here, not a skip: the caller may be about to free the disk."""
    cid = storage._connector(connector_id)
    labels = storage.placeable_labels(cid)
    if labels is None:
        raise R2StorageError("publish", cid, STAYS_LOCAL)
    described = [{"path": p, "sha256": sha, "size": n} for p, (sha, n) in sorted(files.items())]
    entries = parse_entries(described, "publish", cid)
    top = Path(root).resolve(strict=True)
    for entry in entries:
        path = top / entry.path
        if path.resolve() != path or not path.is_file():
            raise R2StorageError("publish", cid, "a listed file is missing, or reached by a link")
    client = storage.writer(labels)
    stats = {"objects_written": 0, "bytes_written": 0}
    for entry in entries:
        put_file_once(client, file_key(storage, cid, entry.sha256), top / entry.path, entry, stats)
    fileset_id, digest = write_manifest(
        storage,
        client,
        kind=LIBRARY,
        owner=cid,
        connector_ids=(cid,),
        labels=labels,
        files=entries,
        source=source or {},
    )
    return {
        "provider": storage.provider_id,
        "fileset_id": fileset_id,
        "manifest_sha256": digest,
        "files": len(entries),
        "bytes": sum(entry.size for entry in entries),
        "licence_labels": list(labels),
        **stats,
    }


def read_fileset(storage: R2DatedDataStorage, fileset_id: str) -> Fileset:
    key = manifest_key(storage, fileset_id)
    content = storage.client.get(key)
    document = parse_json(content, "get", key, "fileset manifest")
    if fileset_id.startswith("lib_") and sha256(content)[:32] != fileset_id[4:]:
        raise R2StorageError("get", key, "sha256 mismatch: the manifest is not this library's")
    owner, source = document.get("owner"), document.get("source")
    connectors, labels = document.get("connector_ids"), document.get("licence_labels")
    texts = (owner, document.get("kind"), *(connectors or [None]), *(labels or []))
    if (
        document.get("format") != FORMAT
        or not isinstance(connectors, list)
        or not isinstance(labels, list)
        or not isinstance(source, dict)
        or not all(isinstance(text, str) for text in texts)
        or not all(_LABEL.fullmatch(label) for label in labels)
    ):
        raise R2StorageError("get", key, "malformed fileset manifest")
    return Fileset(
        fileset_id=fileset_id,
        kind=document["kind"],
        owner=owner,
        connector_ids=tuple(connectors),
        licence_labels=tuple(labels),
        files=parse_entries(document.get("files"), "get", key),
        source=source,
    )


def current_labels(
    storage: R2DatedDataStorage, connector_ids: tuple[str, ...], recorded: Labels
) -> Labels:
    """What derived or stored data is licensed under now: the labels recorded with it and those
    its connectors declare today. Refused when it may not be stored or sent."""
    found = set(recorded)
    for cid in connector_ids:
        labels = storage.placeable_labels(cid)
        if labels is None:
            raise R2StorageError("place", cid, STAYS_LOCAL)
        found.update(labels)
    if found and not storage.allow_licensed_data:
        raise R2StorageError("place", "", STAYS_LOCAL)
    return tuple(sorted(found))
