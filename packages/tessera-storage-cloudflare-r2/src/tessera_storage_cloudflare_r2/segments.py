"""An append-only file in R2 as write-once segments plus one small manifest.

A log or journal only grows, so each sync uploads just its new bytes: one or more segment
objects that are created and never replaced, then the manifest, which is the only object ever
rewritten and only under ``If-Match`` (``If-None-Match: *`` the first time). A segment that no
manifest names was left by a sync that failed; it is harmless, and reused when the same bytes
are sent again.

Layout, for a file stored under ``<key>``::

    <key>                                      the first segment
    <key>.segments/<offset, 20 digits>-<sha256>   each later one
    <key>.manifest.json                        size, sha256 and the segments in order

The first segment has the key that plugin versions before 0.2 used for the whole file. An
object without a manifest is therefore a complete file, and its first sync adopts it as the
first segment without sending it again. Those older versions must not write to a bucket this
version has written to: they would replace the first segment, which every read then refuses.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from .client import R2Client, R2Conflict, R2StorageError

MANIFEST_SUFFIX = ".manifest.json"
SEGMENTS_SUFFIX = ".segments"
FORMAT = "tessera-r2-segments-v1"
MAX_SEGMENT_BYTES = 256 * 1024 * 1024  # one PUT; the store's own limit is far higher
SYNC_ATTEMPTS = 3  # times one append is planned again after losing a race
_SHA = re.compile(r"^[a-f0-9]{64}\Z")


def sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def parse_json(content: bytes, op: str, key: str, what: str) -> dict[str, Any]:
    """A JSON object, or ``R2StorageError(op, key, "malformed <what> ...")``."""
    try:
        value = json.loads(content)
    except (ValueError, RecursionError):  # ValueError covers bytes that are not UTF-8
        raise R2StorageError(op, key, f"malformed {what}: not JSON") from None
    if not isinstance(value, dict):
        raise R2StorageError(op, key, f"malformed {what}: not a JSON object")
    return value


@dataclass(frozen=True)
class Segment:
    offset: int
    size: int
    sha256: str
    first: bool = False

    def key(self, key: str) -> str:
        """Derived, never read from the manifest, so a manifest cannot name another object."""
        return key if self.first else f"{key}{SEGMENTS_SUFFIX}/{self.offset:020d}-{self.sha256}"


@dataclass(frozen=True)
class RemoteFile:
    """What the store holds for one file. ``etag`` is the manifest's; None: no manifest yet."""

    size: int
    sha256: str
    segments: tuple[Segment, ...]
    etag: str | None


def _manifest(size: int, digest: str, segments: tuple[Segment, ...]) -> bytes:
    listed = [{"offset": s.offset, "sha256": s.sha256, "size": s.size} for s in segments]
    body = {"format": FORMAT, "segments": listed, "sha256": digest, "size": size}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def _parse_manifest(content: bytes, key: str, etag: str | None) -> RemoteFile:
    def malformed(why: str) -> R2StorageError:
        return R2StorageError("get", key, f"malformed segment manifest: {why}")

    body = parse_json(content, "get", key, "segment manifest")
    if body.get("format") != FORMAT:
        raise malformed("unknown format")
    listed, size, digest = body.get("segments"), body.get("size"), body.get("sha256")
    if not isinstance(listed, list) or not listed:
        raise malformed("no segments")
    segments: list[Segment] = []
    end = 0
    for item in listed:
        fields = item if isinstance(item, dict) else {}
        length, sha = fields.get("size"), fields.get("sha256")
        if type(length) is not int or length < 0 or fields.get("offset") != end:
            raise malformed("the segments do not follow each other")
        if not isinstance(sha, str) or not _SHA.match(sha):
            raise malformed("a segment has no valid sha256")
        segments.append(Segment(end, length, sha, first=not segments))
        end += length
    if (
        type(size) is not int
        or size != end
        or not isinstance(digest, str)
        or not _SHA.match(digest)
    ):
        raise malformed("the size or sha256 is wrong")
    if not etag:
        raise R2StorageError("get", key, "remote object has no ETag")
    return RemoteFile(size, digest, tuple(segments), etag)


def find(client: R2Client, key: str, **options: Any) -> RemoteFile | None:
    """The file's size and digest, from its manifest or, without one, the single object.
    ``options`` (``attempts``, ``timeout``) narrow each request. No segment is read."""
    manifest_key = key + MANIFEST_SUFFIX
    found = client.read(manifest_key, **options)
    if found is not None:
        content, info = found
        return _parse_manifest(content, manifest_key, info.etag)
    info = client.head(key, **options)
    if info is None:
        return None
    if info.sha256 is None or info.size < 0:
        raise R2StorageError("sync", key, "remote object has no recorded sha256")
    return RemoteFile(info.size, info.sha256, (Segment(0, info.size, info.sha256, True),), None)


def read(client: R2Client, key: str) -> bytes | None:
    """The whole file, every segment and the result hash-checked; None when there is none."""
    remote = find(client, key)
    if remote is None:
        return None
    content = b"".join(
        client.get(segment.key(key), expected_sha256=segment.sha256) for segment in remote.segments
    )
    if len(content) != remote.size or sha256(content) != remote.sha256:
        raise R2StorageError("get", key, "sha256 mismatch: the segments do not make up the file")
    return content


def _pieces(content: bytes, start: int) -> list[tuple[int, bytes]]:
    """``content[start:]`` cut at line ends into parts of at most ``MAX_SEGMENT_BYTES`` (a
    longer line stays whole). At least one part, so an empty file is stored too."""
    parts = []
    while True:
        end = len(content)
        if end - start > MAX_SEGMENT_BYTES:
            cut = content.rfind(b"\n", start, start + MAX_SEGMENT_BYTES)
            cut = content.find(b"\n", start) if cut < 0 else cut
            end = len(content) if cut < 0 else cut + 1
        parts.append((start, content[start:end]))
        start = end
        if start >= len(content):
            return parts


def append(client: R2Client, key: str, content: bytes, stats: dict[str, int]) -> None:
    """Make the remote file equal ``content``, sending only what it lacks.

    The remote must be a byte prefix of ``content``; one that is ahead or diverged fails closed.
    A lost race (another sync of this file) is planned again from the new remote state."""
    for _ in range(SYNC_ATTEMPTS):
        remote = find(client, key)
        if remote is not None:
            if remote.size > len(content):
                raise R2StorageError("sync", key, "remote is ahead of the local working copy")
            if sha256(content[: remote.size]) != remote.sha256:
                raise R2StorageError("sync", key, "remote diverged from the local working copy")
            if remote.etag is not None:
                _check_first(client, key, remote.segments[0], content, stats)
            if remote.size == len(content):
                return
        if _extend(client, key, content, remote, stats):
            return
    raise R2Conflict("sync", key, "the remote object kept changing during sync")


def _check_first(
    client: R2Client, key: str, first: Segment, content: bytes, stats: dict[str, int]
) -> None:
    """The first segment has a key older plugin versions replace, so look before building on it."""
    info = client.head(key)
    if info is None:
        put_once(client, key, content[: first.size], stats)
    elif info.sha256 != first.sha256:
        raise R2StorageError("sync", key, "remote diverged from its own manifest")


def _extend(
    client: R2Client, key: str, content: bytes, remote: RemoteFile | None, stats: dict[str, int]
) -> bool:
    """Upload what follows ``remote`` and publish it; False when another writer got there first."""
    segments = [] if remote is None else list(remote.segments)
    for offset, piece in _pieces(content, 0 if remote is None else remote.size):
        segment = Segment(offset, len(piece), sha256(piece), first=not segments)
        if segment.first:
            if client.put(key, piece, create_only=True) is None:
                return False  # the file appeared since ``find``
            _count(stats, piece)
        else:
            put_once(client, segment.key(key), piece, stats)
        segments.append(segment)
    body = _manifest(len(content), sha256(content), tuple(segments))
    condition: dict[str, Any] = {"create_only": True}
    if remote is not None and remote.etag is not None:
        condition = {"if_match": remote.etag}
    try:
        written = client.put(
            key + MANIFEST_SUFFIX, body, content_type="application/json", **condition
        )
    except R2Conflict:
        return False
    if written is None:
        return False
    stats["manifests_written"] = stats.get("manifests_written", 0) + 1
    return True


def put_once(client: R2Client, key: str, content: bytes, stats: dict[str, int]) -> None:
    """Create one object. The same bytes already there are fine; other bytes fail closed."""
    if client.put(key, content, create_only=True) is None:
        info = client.head(key)
        if info is None or info.sha256 != sha256(content):
            raise R2StorageError("sync", key, "a different object already has this key")
        return
    _count(stats, content)


def _count(stats: dict[str, int], content: bytes) -> None:
    stats["objects_written"] += 1
    stats["bytes_written"] += len(content)
