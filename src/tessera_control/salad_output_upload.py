"""Bounded-memory upload of a Salad route's verified output files into control quarantine.

The Salad executor runs control's stores in its own process (``StoreControl``), so whatever it
hands them is held in its memory. Each output file is uploaded the way a worker uploads
retained outputs (``tessera_worker.artifacts.upload_output_set``):

* a file of at most ``LEGACY_INLINE_BYTES`` (16 MiB), which the project store places, as the one
  request the executor always sent (same idempotency key, payload and digest). It costs one
  database write, as before. Its memory is bounded by 16 MiB: the base64 is built from bounded
  reads and the request digest is streamed, so neither the whole file's bytes nor a whole-request
  JSON copy sit beside it;
* a larger file through the chunked large-artifact upload (begin, status, one ``CHUNK_BYTES``
  chunk at a time, complete), which control keeps in its chunk store and exempts from project
  placement. Salad outputs are capped at 16 MiB in total, so no Salad stage reaches it today.

The resumable inline upload (256 KiB parts) is not used: control rewrites its staged bytes on
every part, which multiplied the database writes of a 1-16 MiB file about twelvefold.

Every file is hashed with bounded reads and checked against its import entry before anything is
sent. Control's checks are unchanged and still decide: lease, epoch, operation, declared path,
budget, checksum and size, quarantine, placement and the manifest. Control's own upload command,
placement and manifest check each still hold one stored file of at most 16 MiB at a time (they
run in this process too).

Every step has a stable idempotency key derived from the attempt's operation, the file and the
step (for a file of at most 16 MiB, the executor's own earlier key), so a retry after any failure
(a lost reply, a restarted executor, an executor upgrade) replays or resumes from control's
recorded progress and never uploads a file twice.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, BinaryIO

from . import artifact_limits as limits
from .artifacts import MAX_CHUNK_BYTES
from .store import canonical_digest

# One read when hashing a file: the same bound as one inline upload part.
READ_BYTES = MAX_CHUNK_BYTES
# Base64 is built from reads of this many bytes (a multiple of 3, so the pieces join exactly).
ENCODE_READ_BYTES = 3 * MAX_CHUNK_BYTES
# A stand-in for the content inside the canonical request JSON; no other value can contain it.
_CONTENT_MARK = "@@content@@"
# How long a large file's completion may stay "verifying" (control hashing its chunks) before the
# upload stops and is retried on a later pass; the worker client's bound (ADR 0064 stall window).
COMPLETE_MAX_WAIT_SECONDS = 540.0


class OutputUploadError(ValueError):
    """An output file or a control receipt did not match what was retained."""


def _key(step: str, operation_id: str, name: str, at: int | None = None) -> str:
    """A stable idempotency key for one upload step of one file of one attempt."""
    encoded = json.dumps([step, operation_id, name, at], separators=(",", ":")).encode()
    return f"salad-exec-{step}-{hashlib.sha256(encoded).hexdigest()[:40]}"


def open_output(directory: Path | str, name: str) -> BinaryIO:
    """Open one imported output read-only: a plain file, never through a symlink."""
    fd = os.open(Path(directory) / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    handle = os.fdopen(fd, "rb")
    if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
        handle.close()
        raise OutputUploadError("an output is not a plain file")
    return handle


def stream_digest(handle: BinaryIO) -> tuple[str, int]:
    """(sha256, size) of a whole file from fixed-size reads, from its start."""
    handle.seek(0)
    digest, size = hashlib.sha256(), 0
    while block := handle.read(READ_BYTES):
        digest.update(block)
        size += len(block)
    return digest.hexdigest(), size


def file_digest(path: Path | str) -> tuple[str, int]:
    """(sha256, size) of one file, streamed."""
    with open(path, "rb") as handle:
        return stream_digest(handle)


def _read_exact(handle: BinaryIO, offset: int, count: int) -> bytes:
    handle.seek(offset)
    data = handle.read(count)
    if len(data) != count:
        raise OutputUploadError("an output file changed while it was uploaded")
    return data


def _check(receipt: Mapping[str, Any], expected: Mapping[str, Any], message: str) -> None:
    if any(
        type(receipt.get(name)) is not type(value) or receipt.get(name) != value
        for name, value in expected.items()
    ):
        raise OutputUploadError(message)


def _base64_of(handle: BinaryIO, size: int) -> str:
    """Base64 of the whole file, built from bounded reads into one ASCII buffer."""
    encoded = bytearray()
    for offset in range(0, size, ENCODE_READ_BYTES):
        encoded += base64.b64encode(
            _read_exact(handle, offset, min(ENCODE_READ_BYTES, size - offset))
        )
    return encoded.decode("ascii")


def single_request_digest(fields: Mapping[str, Any], payload: Mapping[str, Any]) -> str:
    """``canonical_digest(payload)`` for a request whose only large value is ``content_base64``,
    hashed in slices so the whole request is never serialised a second time. Base64 needs no
    JSON escaping, so the canonical text is the fields' JSON with the content in place."""
    content = payload["content_base64"]
    if set(payload) != set(fields) | {"content_base64"} or _CONTENT_MARK in json.dumps(fields):
        raise OutputUploadError("an upload request is not acceptable")
    text = json.dumps(
        dict(fields, content_base64=_CONTENT_MARK),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    head, tail = text.split(_CONTENT_MARK)
    digest = hashlib.sha256(head.encode("utf-8"))
    for at in range(0, len(content), ENCODE_READ_BYTES):
        digest.update(content[at : at + ENCODE_READ_BYTES].encode("ascii"))
    digest.update(tail.encode("utf-8"))
    return digest.hexdigest()


class OutputUploader:
    """Uploads one attempt's verified output files and records its manifest, as the worker.

    ``artifacts`` is the project artifact store (inline uploads, placement, manifest) and
    ``large`` the large-artifact store; both act for ``worker``. ``sleep`` and ``clock`` pace a
    large file's completion while control verifies it."""

    def __init__(
        self,
        artifacts: Any,
        large: Any,
        worker: dict[str, Any],
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.artifacts, self.large, self.worker = artifacts, large, worker
        self.sleep, self.clock = sleep, clock

    def upload_outputs(
        self,
        lease_id: str,
        epoch: int,
        operation_id: str,
        directory: Path | str,
        files: Iterable[Mapping[str, Any]],
        partial: bool = False,
        placement_key: str | None = None,
        manifest_key: str | None = None,
        single_key: Callable[[str], str] | None = None,
    ) -> dict[str, Any]:
        """``placement_key``, ``manifest_key`` and ``single_key(name)`` (a file sent as one
        request) default to keys derived here; the executor passes the keys it always used, so
        a retry across an executor upgrade replays instead of conflicting."""
        entries = []
        for entry in files:
            name = entry["name"]
            with open_output(directory, name) as handle:
                sha256, size = stream_digest(handle)
                if sha256 != entry["sha256"] or ("bytes" in entry and size != entry["bytes"]):
                    raise OutputUploadError("an output file differs from its manifest entry")
                target = dict(
                    expected_epoch=epoch,
                    operation_id=operation_id,
                    relative_path=name,
                    sha256=sha256,
                    size=size,
                )
                if size > limits.LEGACY_INLINE_BYTES:
                    uploaded = self._upload_large(lease_id, handle, target)
                else:
                    key = single_key(name) if single_key else _key("upload", operation_id, name)
                    uploaded = self._upload_single(lease_id, handle, target, key)
                # Control's whole-file check passed on what was sent; the file must still be
                # the one that was hashed (a changed file was refused or is refused here).
                if stream_digest(handle) != (sha256, size):
                    raise OutputUploadError("an output file changed while it was uploaded")
            entries.append(dict(id=uploaded["id"], relative_path=name, sha256=sha256, size=size))
        # Large artifacts are exempt from project placement (control stores them chunked); an
        # all-large set has nothing to place. A set of small files is placed exactly as before.
        placed = [item for item in entries if item["size"] <= limits.LEGACY_INLINE_BYTES]
        if placed or not entries:
            placement = dict(
                expected_epoch=epoch,
                operation_id=operation_id,
                artifacts=[
                    {name: item[name] for name in ("id", "sha256", "size")} for item in placed
                ],
            )
            self.artifacts.commit_project_artifacts(
                self.worker,
                lease_id,
                placement_key or _key("placement", operation_id, ""),
                canonical_digest(placement),
                placement,
            )
        payload: dict[str, Any] = dict(
            expected_epoch=epoch, operation_id=operation_id, artifacts=entries
        )
        if partial:
            payload["partial"] = True
        return self.artifacts.create_manifest(
            self.worker,
            lease_id,
            manifest_key or _key("manifest", operation_id, ""),
            canonical_digest(payload),
            payload,
        )[1]

    # -- at most LEGACY_INLINE_BYTES: one request, as before -------------------------------

    def _upload_single(
        self, lease_id: str, handle: BinaryIO, target: dict[str, Any], key: str
    ) -> dict[str, Any]:
        """The request the executor always sent, with the same key and digest. Its base64 is
        built from bounded reads (no whole-file bytes beside it) and the digest is streamed over
        the canonical JSON (no whole-request JSON copy)."""
        fields = dict(
            expected_epoch=target["expected_epoch"],
            operation_id=target["operation_id"],
            relative_path=target["relative_path"],
            sha256=target["sha256"],
        )
        content = _base64_of(handle, target["size"])
        payload = dict(fields, content_base64=content)
        del content
        _, uploaded = self.artifacts.upload_artifact(
            self.worker, lease_id, key, single_request_digest(fields, payload), payload
        )
        return self._quarantined(uploaded, lease_id, target)

    # -- above LEGACY_INLINE_BYTES: the chunked large-artifact upload ----------------------

    def _upload_large(
        self, lease_id: str, handle: BinaryIO, target: dict[str, Any]
    ) -> dict[str, Any]:
        name, operation_id, size = target["relative_path"], target["operation_id"], target["size"]
        _, begun = self.large.begin_upload(
            self.worker,
            lease_id,
            _key("upload-large-begin", operation_id, name),
            canonical_digest(target),
            target,
        )
        upload_id = begun.get("id")
        chunk_bytes = begun.get("chunk_bytes")
        if not isinstance(upload_id, str) or not upload_id:
            raise OutputUploadError("artifact upload receipt has no identity")
        if type(chunk_bytes) is not int or not 1 <= chunk_bytes <= limits.CHUNK_BYTES:
            raise OutputUploadError("artifact upload chunk size is not acceptable")
        chunk_count = -(-size // chunk_bytes)
        expected = dict(
            id=upload_id,
            lease_id=lease_id,
            relative_path=name,
            sha256=target["sha256"],
            size=size,
            chunk_bytes=chunk_bytes,
            chunk_count=chunk_count,
        )
        _check(begun, expected, "artifact upload receipt does not match the file")
        _, status = self.large.upload_status(
            self.worker,
            lease_id,
            upload_id,
            "salad-exec-upload-status-" + uuid.uuid4().hex,
            canonical_digest({}),
        )
        _check(status, expected, "artifact upload status does not match the file")
        seq = status.get("next_seq")
        if type(seq) is not int or not 0 <= seq <= chunk_count:
            raise OutputUploadError("artifact upload status has an unexpected sequence")
        if status.get("status") == "uploading":
            while seq < chunk_count:
                offset = seq * chunk_bytes
                chunk = _read_exact(handle, offset, min(chunk_bytes, size - offset))
                part = {
                    "content_base64": base64.b64encode(chunk).decode(),
                    "sha256": hashlib.sha256(chunk).hexdigest(),
                }
                del chunk
                _, receipt = self.large.put_chunk(self.worker, lease_id, upload_id, seq, part)
                del part
                following = receipt.get("next_seq")
                if (
                    receipt.get("seq") != seq
                    or type(following) is not int
                    or not seq + 1 <= following <= chunk_count
                ):
                    raise OutputUploadError("artifact chunk receipt has an unexpected sequence")
                # Every chunk is sent, so a stored chunk that differs from the file is refused by
                # control instead of being skipped.
                seq += 1
        elif status.get("status") != "completed" or seq != chunk_count:
            raise OutputUploadError("artifact upload status is not acceptable")
        started = self.clock()
        key = _key("upload-large-complete", operation_id, name)
        _, done = self.large.complete_upload(
            self.worker, lease_id, upload_id, key, canonical_digest({})
        )
        while done.get("status") == "verifying":
            # Control is hashing the stored chunks: ask again with the same key (it joins the
            # verification that is running), within the worker client's bound.
            delay = done.get("retry_after_seconds")
            delay = float(min(max(delay, 1), 30)) if type(delay) is int else 5.0
            if self.clock() - started + delay > COMPLETE_MAX_WAIT_SECONDS:
                raise TimeoutError("control is still verifying a large output")
            self.sleep(delay)
            _, done = self.large.complete_upload(
                self.worker, lease_id, upload_id, key, canonical_digest({})
            )
        return self._quarantined(done, lease_id, target)

    @staticmethod
    def _quarantined(
        receipt: Mapping[str, Any], lease_id: str, target: dict[str, Any]
    ) -> dict[str, Any]:
        _check(
            receipt,
            dict(
                lease_id=lease_id,
                epoch=target["expected_epoch"],
                operation_id=target["operation_id"],
                relative_path=target["relative_path"],
                sha256=target["sha256"],
                size=target["size"],
                status="quarantined",
                classification="unclassified",
            ),
            "artifact completion receipt does not match the file",
        )
        if not isinstance(receipt.get("id"), str) or not receipt["id"]:
            raise OutputUploadError("artifact completion receipt has no identity")
        return dict(receipt)


__all__ = [
    "COMPLETE_MAX_WAIT_SECONDS",
    "READ_BYTES",
    "single_request_digest",
    "OutputUploadError",
    "OutputUploader",
    "file_digest",
    "open_output",
    "stream_digest",
]
