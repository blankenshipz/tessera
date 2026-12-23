"""Receipts of compute vendor calls: append-only, digest-chained per launch token.

A receipt names what kind of evidence it is. ``live`` comes only from the real HTTPS transport;
``synthetic`` from a fake vendor or scripted transport; ``dry_run`` marks a plan that made no
mutating call. A receipt never holds an environment value, credential, URL, header or body.
"""

from __future__ import annotations

import fcntl
import json
import os
import stat
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, get_args

from .compute_vendors import TOKEN_RE, EvidenceClass, _Json
from .store import canonical_digest

RECEIPT_SCHEMA = "tessera.compute-vendor.receipt.v1"
MAX_CHAIN_BYTES = 64 * 1024 * 1024
ReceiptKind = Literal[
    "quote",
    "cap_refusal",
    "launch_plan",
    "launch_intent",
    "launch",
    "observe",
    "stop",
    "cleanup",
    "error",
]


class ReceiptError(ValueError):
    """A receipt could not be recorded, or a chain does not verify (fixed text)."""


@dataclass(frozen=True)
class VendorReceipt(_Json):
    kind: ReceiptKind
    evidence_class: EvidenceClass
    vendor_id: str
    adapter_version: str
    manifest_digest: str
    token: str
    attempt_ref: str
    started_at: str
    finished_at: str
    external_id: str | None = None
    spec_digest: str | None = None
    request_digest: str | None = None
    quote: Mapping[str, Any] | None = None
    decision_digest: str | None = None
    observation: Mapping[str, Any] | None = None
    error: Mapping[str, Any] | None = None
    previous_digest: str | None = None
    schema: str = RECEIPT_SCHEMA

    def __post_init__(self) -> None:
        if (
            self.schema != RECEIPT_SCHEMA
            or self.kind not in get_args(ReceiptKind)
            or self.evidence_class not in get_args(EvidenceClass)
            or not TOKEN_RE.fullmatch(self.token)
        ):
            raise ReceiptError("receipt is malformed")
        # Digested and written later: take a copy no one else can change.
        for name in ("quote", "observation", "error"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, json.loads(json.dumps(value, allow_nan=False)))

    def body(self) -> dict[str, Any]:
        return self.to_json()

    @property
    def digest(self) -> str:
        return canonical_digest(self.body())

    def line(self) -> str:
        return _canonical({**self.body(), "digest": self.digest})


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class ReceiptSink(Protocol):
    def append(self, receipt: VendorReceipt) -> str: ...

    def last_digest(self, token: str) -> str | None: ...


class MemoryReceiptSink:
    def __init__(self) -> None:
        self.receipts: list[VendorReceipt] = []

    def append(self, receipt: VendorReceipt) -> str:
        if receipt.previous_digest != self.last_digest(receipt.token):
            raise ReceiptError("receipt does not follow the chain")
        self.receipts.append(receipt)
        return receipt.digest

    def last_digest(self, token: str) -> str | None:
        for receipt in reversed(self.receipts):
            if receipt.token == token:
                return receipt.digest
        return None

    def lines(self, token: str) -> list[str]:
        return [receipt.line() for receipt in self.receipts if receipt.token == token]


class FileReceiptSink:
    """``<directory>/<token>.jsonl``: an owner-only 0700 directory of owner-only 0600 files, one
    canonical JSON line per receipt, synced before ``append`` returns."""

    def __init__(self, directory: str | os.PathLike[str]):
        self.directory = Path(directory)
        if not self.directory.is_absolute() or ".." in self.directory.parts:
            raise ReceiptError("an absolute receipt directory is required")
        try:
            os.mkdir(self.directory, 0o700)
        except FileExistsError:
            pass
        except OSError:
            raise ReceiptError("receipt directory unavailable") from None
        os.close(self._open_directory())

    def _open_directory(self) -> int:
        try:
            fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            raise ReceiptError("receipt directory unavailable") from None
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            os.close(fd)
            raise ReceiptError("receipt directory must be owner-only (0700)")
        return fd

    def _open_chain(self, parent: int, token: str, *, create: bool) -> int | None:
        if not TOKEN_RE.fullmatch(token):
            raise ReceiptError("receipt token is invalid")
        flags = os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            fd = os.open(
                f"{token}.jsonl", flags | (os.O_CREAT if create else 0), 0o600, dir_fd=parent
            )
        except FileNotFoundError:
            return None
        except OSError:
            raise ReceiptError("receipt file unavailable") from None
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_nlink != 1
        ):
            os.close(fd)
            raise ReceiptError("receipt file must be one owner-only (0600) file")
        return fd

    def append(self, receipt: VendorReceipt) -> str:
        parent = self._open_directory()
        try:
            fd = self._open_chain(parent, receipt.token, create=True)
            assert fd is not None
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                if receipt.previous_digest != _tail_digest(fd):
                    raise ReceiptError("receipt does not follow the chain")
                data = (receipt.line() + "\n").encode()
                while data:
                    data = data[os.write(fd, data) :]
                os.fsync(fd)
            finally:
                os.close(fd)
            os.fsync(parent)
        finally:
            os.close(parent)
        return receipt.digest

    def last_digest(self, token: str) -> str | None:
        parent = self._open_directory()
        try:
            fd = self._open_chain(parent, token, create=False)
            if fd is None:
                return None
            try:
                fcntl.flock(fd, fcntl.LOCK_SH)
                return _tail_digest(fd)
            finally:
                os.close(fd)
        finally:
            os.close(parent)


def _tail_digest(fd: int) -> str | None:
    size = os.fstat(fd).st_size
    if size > MAX_CHAIN_BYTES:
        raise ReceiptError("receipt chain is too large")
    raw = b""
    while len(raw) < size:
        part = os.pread(fd, size - len(raw), len(raw))
        if not part:
            break
        raw += part
    if not raw:
        return None
    if not raw.endswith(b"\n"):
        raise ReceiptError("receipt chain has a torn last line")
    return _line_digest(raw[:-1].rsplit(b"\n", 1)[-1])[0]


def _line_digest(line: str | bytes) -> tuple[str, str | None]:
    """The line's recomputed digest and the one before it; ReceiptError when it is altered."""
    try:
        body = json.loads(line)
        digest = body.pop("digest")
        previous = body["previous_digest"]
        schema = body["schema"]
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ReceiptError("receipt line does not parse") from None
    if schema != RECEIPT_SCHEMA or canonical_digest(body) != digest:
        raise ReceiptError("receipt line does not match its digest")
    return digest, previous


def verify_chain(lines: Iterable[str]) -> int:
    """How many receipts the chain holds; ReceiptError (a ValueError) where it breaks.

    A chain shows edits and gaps, not a truncated tail: keep the last digest elsewhere for that."""
    count, expected = 0, None
    for line in lines:
        digest, previous = _line_digest(line)
        if previous != expected:
            raise ReceiptError("receipt chain is broken")
        count, expected = count + 1, digest
    return count
