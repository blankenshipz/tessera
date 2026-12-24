"""Canonical JSON and the append-only journal shared by the external-oracle stores.

The stores depend only on the ``OracleJournal`` protocol, which says nothing about
files. ``JsonlOracleJournal`` is the implementation used when a store is given a path.

A JSONL journal is one JSON object per line. Each entry carries the digest of the one
before it, and a companion ``<journal>.head`` file records the last acknowledged
entry. An incomplete last line after that entry was left by a crash and is discarded
on the next open. Any other damage is refused rather than repaired, including the
loss of acknowledged entries. This detects accidental damage and careless edits; it
is not a defense against someone who can rewrite, or roll back, both files.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import stat
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, BinaryIO, NoReturn, Protocol

from pydantic import AfterValidator, BaseModel, StringConstraints

JOURNAL_VERSION = 1
# Far below any recursion limit, so an entry that was written can always be replayed.
MAX_JSON_DEPTH = 64


class FrozenDict(dict):
    """A dict that refuses mutation, so frozen models stay frozen all the way down."""

    def _refuse(self, *_args: Any, **_kwargs: Any) -> NoReturn:
        raise TypeError("This mapping is immutable.")

    __setitem__ = __delitem__ = __ior__ = _refuse
    clear = pop = popitem = setdefault = update = _refuse

    def __copy__(self) -> FrozenDict:
        return self

    def __deepcopy__(self, _memo: dict[int, Any]) -> FrozenDict:
        return self

    def __reduce__(self) -> tuple[Any, ...]:
        return (FrozenDict, (dict(self),))


def is_finite_number(value: Any) -> bool:
    """True for an int or float, but not a bool, that fits a finite float."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # An int too large for a float.
        return False


def require_unicode(value: str) -> str:
    """Refuse lone surrogates, which JSON can carry but UTF-8 cannot."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Text must be valid Unicode without lone surrogates.") from None
    return value


def freeze(value: Any, *, _depth: int = 0) -> Any:
    """Return an immutable copy of a JSON-compatible value; refuse anything else."""
    if _depth > MAX_JSON_DEPTH:
        raise ValueError(f"Canonical JSON allows at most {MAX_JSON_DEPTH} levels of nesting.")
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, str):
        return require_unicode(value)
    if isinstance(value, int | float):
        if not is_finite_number(value):
            raise ValueError("Canonical JSON does not allow NaN, infinity or oversized integers.")
        return value
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            raise ValueError("Canonical JSON requires string keys.")
        return FrozenDict(
            {require_unicode(key): freeze(item, _depth=_depth + 1) for key, item in value.items()}
        )
    if isinstance(value, list | tuple):
        return tuple(freeze(item, _depth=_depth + 1) for item in value)
    raise ValueError(f"Canonical JSON does not support {type(value).__name__} values.")


def canonical_json(value: Any) -> str:
    """Serialize with sorted keys, compact separators and ASCII escapes."""
    return json.dumps(freeze(value), sort_keys=True, separators=(",", ":"), allow_nan=False)


def sha256_digest(value: Any) -> str:
    """Return the lowercase hex SHA-256 of a value's canonical JSON."""
    return hashlib.sha256(canonical_json(value).encode("ascii")).hexdigest()


def parse_utc(value: str | datetime) -> datetime:
    """Parse an aware UTC time. Naive and non-UTC times are refused."""
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    if parsed.utcoffset() != timedelta(0):
        raise ValueError("Timestamps must be ISO-8601 with an explicit UTC offset.")
    return parsed.astimezone(UTC)


def resolve_now(now: str | datetime | None) -> datetime:
    return datetime.now(UTC) if now is None else parse_utc(now)


def format_utc(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _utc_text(value: str) -> str:
    # The original text is kept: rewriting it would change digests signed elsewhere.
    parse_utc(require_unicode(value))
    return value


def _identifier(value: str) -> str:
    require_unicode(value)
    if value != value.strip() or re.search(r"[\x00-\x1f\x7f]", value):
        raise ValueError("Identifiers must not have surrounding space or control characters.")
    return value


def _prose(value: str) -> str:
    if not require_unicode(value).strip():
        raise ValueError("Text must not be blank.")
    return value


Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$", min_length=64, max_length=64)]
Identifier = Annotated[
    str, StringConstraints(min_length=1, max_length=256), AfterValidator(_identifier)
]
Prose = Annotated[str, StringConstraints(min_length=1, max_length=8192), AfterValidator(_prose)]
UtcTimestamp = Annotated[str, AfterValidator(_utc_text)]


class OracleJournalError(Exception):
    """The journal is damaged, unsupported, or can no longer be written safely."""


ParseEntry = Callable[[str, dict[str, Any]], dict[str, Any]]
ApplyEntry = Callable[[str, dict[str, Any]], None]


class OracleJournal(Protocol):
    """Ordered, durable storage for one store's entries, wherever they are kept.

    A store attaches once and keeps its state in memory. ``parse`` validates a payload
    without side effects, returning it with models in place of their JSON. ``apply``
    takes that result and is the only place the store's state changes.

    An implementation must never leave that state ahead of what is stored. If an entry
    may not have been kept, or ``apply`` did not finish, it must refuse further use.
    """

    def attach(self, *, stream: str, parse: ParseEntry, apply: ApplyEntry) -> None:
        """Bind one store and apply every recorded entry in order.

        ``stream`` names the kind of store. Entries of another stream are refused.
        """

    def transaction(self) -> AbstractContextManager[None]:
        """Hold the stream exclusively, with every recorded entry applied. Reentrant."""

    def append(self, kind: str, payload: Mapping[str, Any]) -> int:
        """Record one entry, apply it and return its sequence number, counted from 1.

        Requires an open transaction. The entry must pass ``require_exact`` first, and
        nothing is recorded when it does not.
        """


def require_exact(parse: ParseEntry, kind: str, payload: dict[str, Any]) -> None:
    """Refuse a payload that replay would reject or read back as something else."""
    replayed = {
        name: value.model_dump(mode="json") if isinstance(value, BaseModel) else value
        for name, value in parse(kind, payload).items()
    }
    if canonical_json(replayed) != canonical_json(payload):
        raise ValueError("The entry would not replay as the same content.")


def attach_journal(
    source: str | os.PathLike[str] | OracleJournal,
    *,
    stream: str,
    parse: ParseEntry,
    apply: ApplyEntry,
) -> OracleJournal:
    """Attach a store to a journal. A path means a JSONL journal at that path."""
    journal = JsonlOracleJournal(source) if isinstance(source, str | os.PathLike) else source
    journal.attach(stream=stream, parse=parse, apply=apply)
    return journal


def _write_all(fd: int, data: bytes) -> None:
    """Write everything, straight to the descriptor so no buffer can outlive a failure."""
    remaining = memoryview(data)
    while remaining:
        remaining = remaining[os.write(fd, remaining) :]


# Canonical JSON sorts keys, so every entry of every journal starts like this.
_ENTRY_PREFIX = b'{"entry_digest":"'


class JsonlOracleJournal:
    """An ``OracleJournal`` kept in a locked, fsynced JSONL file.

    Live writes and replay use the same ``parse`` and ``apply``, and a live entry must
    pass the replay checks before it is written.

    Every transaction takes an exclusive file lock and first replays entries written
    by other instances, so checks made inside it see current state.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._head_path = self.path.with_name(f"{self.path.name}.head")
        self._stream: str | None = None
        self._parse: ParseEntry
        self._apply: ApplyEntry
        self._lock = threading.RLock()
        self._file: BinaryIO | None = None
        self._identity: tuple[int, int] | None = None
        self._offset = 0
        self._sequence = 0
        self._previous: str | None = None
        self._failed = False

    def attach(self, *, stream: str, parse: ParseEntry, apply: ApplyEntry) -> None:
        if self._stream is not None:
            raise OracleJournalError("This journal is already attached to a store.")
        self._stream = stream
        self._parse = parse
        self._apply = apply
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction():
            pass

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Hold the journal exclusively with the projection caught up. Reentrant."""
        with self._lock:
            if self._stream is None:
                raise OracleJournalError("The journal is not attached to a store.")
            if self._file is not None:
                yield
                return
            if self._failed:
                raise OracleJournalError("An earlier journal failure requires reopening the store.")
            with self._open() as stream:
                # Closing the descriptor releases the lock.
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
                try:
                    self._catch_up(stream)
                except BaseException:
                    self._failed = True
                    raise
                self._file = stream
                try:
                    yield
                finally:
                    self._file = None

    def append(self, kind: str, payload: Mapping[str, Any]) -> int:
        """Durably append one entry, then apply it. Requires an open transaction.

        An entry that could not be replayed exactly is refused and nothing is written.
        """
        stream = self._file
        if stream is None:
            raise OracleJournalError("Journal appends require an open transaction.")
        if self._failed:
            raise OracleJournalError("An earlier journal failure requires reopening the store.")
        body = {
            "journal_version": JOURNAL_VERSION,
            "stream": self._stream,
            "sequence": self._sequence + 1,
            "kind": kind,
            "recorded_at": format_utc(datetime.now(UTC)),
            "payload": payload,
            "previous_digest": self._previous,
        }
        digest = sha256_digest(body)
        line = canonical_json({**body, "entry_digest": digest}).encode("ascii") + b"\n"
        ((entry, length),) = self._verified(line)
        require_exact(self._parse, kind, entry["payload"])
        try:
            stream.seek(self._offset)
            _write_all(stream.fileno(), line)
            os.fsync(stream.fileno())
        except BaseException:
            # Durability is now unknown. Try to withdraw the entry, then stop using
            # this instance: reopening replays whatever actually reached the disk.
            self._failed = True
            try:
                os.ftruncate(stream.fileno(), self._offset)
                os.fsync(stream.fileno())
            except OSError:
                pass
            raise
        try:
            self._write_head(self._sequence + 1, digest)
        except BaseException:
            # The new head may already be in place, so the entry must stay. Reopening
            # replays it, and repeating the command then returns the recorded result.
            self._failed = True
            raise
        self._commit(entry, length)
        return entry["sequence"]

    def _open(self) -> BinaryIO:
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            fd = os.open(self.path, flags)
        except FileNotFoundError:
            if self._identity is not None:
                raise OracleJournalError("The journal file disappeared while in use.") from None
            fd = os.open(self.path, flags | os.O_CREAT, 0o600)
            self._sync_directory()
        # Unbuffered: after a failed write, closing must not flush leftover bytes.
        return os.fdopen(fd, "r+b", buffering=0)

    def _sync_directory(self) -> None:
        directory = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def _head_bytes(self, sequence: Any, digest: Any) -> bytes:
        head = {
            "journal_version": JOURNAL_VERSION,
            "stream": self._stream,
            "last_sequence": sequence,
            "last_digest": digest,
        }
        return canonical_json(head).encode("ascii") + b"\n"

    def _read_head(self) -> tuple[int, str | None] | None:
        """Return the last acknowledged sequence and digest, or None without a file."""
        try:
            fd = os.open(self._head_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            data = stream.read()
        try:
            head = json.loads(data)
            sequence, digest = head["last_sequence"], head["last_digest"]
            intact = isinstance(sequence, int) and data == self._head_bytes(sequence, digest)
        except (ValueError, KeyError, TypeError) as error:
            raise OracleJournalError("The journal head is not readable.") from error
        if not intact:
            raise OracleJournalError("The journal head belongs to another version or stream.")
        return sequence, digest

    def _write_head(self, sequence: int, digest: str | None) -> None:
        """Atomically replace the head. Call only once the entry it names is synced."""
        temporary = self._head_path.with_name(f"{self._head_path.name}.tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(temporary, flags, 0o600)
        try:
            _write_all(fd, self._head_bytes(sequence, digest))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, self._head_path)
        self._sync_directory()

    def _catch_up(self, stream: BinaryIO) -> None:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OracleJournalError("The journal must be a regular file.")
        identity = (info.st_dev, info.st_ino)
        if self._identity not in (None, identity) or info.st_size < self._offset:
            raise OracleJournalError("The journal file was replaced or truncated while in use.")
        self._identity = identity
        stream.seek(self._offset)
        data = stream.read()
        committed = data.rfind(b"\n") + 1
        # Check everything before changing anything: this may not be our file.
        entries = self._verified(data[:committed])
        head = self._read_head()
        if head is None:
            if info.st_size:
                raise OracleJournalError("The file is not a journal, or its head file is missing.")
            head = (0, None)
            self._write_head(*head)
        digests = {self._sequence: self._previous}
        digests.update((entry["sequence"], entry["entry_digest"]) for entry, _ in entries)
        if head[0] not in digests or digests[head[0]] != head[1]:
            raise OracleJournalError(
                f"The journal does not match its head at entry {head[0]}. Acknowledged entries "
                "were lost, or an older copy of either file was restored."
            )
        tail = data[committed:]
        if not data:
            return
        if tail:
            size = len(_ENTRY_PREFIX)
            if self._offset + committed == 0 and tail[:size] != _ENTRY_PREFIX[: len(tail)]:
                raise OracleJournalError("The file is not a journal.")
            os.ftruncate(stream.fileno(), self._offset + committed)
        # A writer may have died before syncing the entry or its head. Settle both
        # before acting on it.
        os.fsync(stream.fileno())
        if entries and entries[-1][0]["sequence"] > head[0]:
            self._write_head(entries[-1][0]["sequence"], entries[-1][0]["entry_digest"])
        for entry, length in entries:
            self._commit(entry, length)

    def _verified(self, data: bytes) -> list[tuple[dict[str, Any], int]]:
        """Return each complete line's entry and length, or refuse them all."""
        entries = []
        sequence, previous = self._sequence, self._previous
        for line in data.splitlines(keepends=True):
            sequence += 1
            where = f"Journal entry {sequence}"
            try:
                entry = json.loads(line)
                digest = entry.pop("entry_digest")
                intact = digest == sha256_digest(entry)
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                raise OracleJournalError(f"{where} is not readable.") from error
            if not intact:
                raise OracleJournalError(f"{where} does not match its digest.")
            if (
                entry.get("journal_version") != JOURNAL_VERSION
                or entry.get("stream") != self._stream
            ):
                raise OracleJournalError(f"{where} belongs to another journal version or stream.")
            if entry.get("sequence") != sequence or entry.get("previous_digest") != previous:
                raise OracleJournalError(f"{where} breaks the journal sequence.")
            previous = digest
            entries.append(({**entry, "entry_digest": digest}, len(line)))
        return entries

    def _commit(self, entry: dict[str, Any], length: int) -> None:
        try:
            self._apply(entry["kind"], self._parse(entry["kind"], entry["payload"]))
            self._offset += length
            self._sequence = entry["sequence"]
            self._previous = entry["entry_digest"]
        except BaseException as error:
            # Even an interrupt may leave the entry applied but not counted. Using this
            # instance again would then apply it twice.
            self._failed = True
            if not isinstance(error, Exception):
                raise
            raise OracleJournalError(
                f"Journal entry {entry['sequence']} could not be applied."
            ) from error
