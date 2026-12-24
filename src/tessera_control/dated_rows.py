"""Dated rows: an append-only, bitemporal point-in-time row store (ADR 0199).

A dated row is one value of one keyed fact, ``(entity, field, event_time, dimension)``,
together with the times that make it point-in-time safe:

* ``event_time``: the observed or effective time the value describes (a bar's close, a
  fiscal period's end, a series' reference date).
* ``known_at``: the earliest UTC instant the value was knowable. For a connector whose
  basis is ``retrieved`` this is the download time; for a ``source`` connector it is the
  source's own authoritative publication time (for example an SEC filing date).
* ``recorded_at``: when this store appended the row (transaction time). ``known_at`` is
  never later than ``recorded_at``.
* ``release``: 1, 2, 3 ... per key, in the order the store recorded them.
* ``superseded_at``: not stored. It is derived: the ``known_at`` of the next release of the
  same key that is visible at the query time. A correction therefore *closes* the old row
  without rewriting a byte of it.

The log file is JSON Lines with a sha256 hash chain, so an edited or deleted line is detected
when the log is opened. Corrections append; nothing is ever overwritten. A failed append is
cut back to the size before it. A last line that a killed writer left without its newline is
repaired by the next holder of the writer lock and never by a reader; any other damage is
``LogTampered``.

``as_of(T)`` returns exactly what was knowable at ``T``: for every key, the latest release
with ``known_at <= T`` (optionally also ``recorded_at <= R``), with ``superseded_at`` computed
only from releases knowable at ``T``. A query never shows a later correction, not even as a
closing time. ``write_cut`` exports that view (or every vintage knowable at ``T``) with a
manifest whose ``as_of`` is the cut's availability; admission reads it through
``availability.snapshot_available_at`` and re-derives it from the rows.

This module is domain-neutral. It knows nothing about prices, filings or vendors; licence
labels in a cut manifest are declared vocabulary only and are never applied as snapshot
labels or used for provider gating.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import math
import os
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from itertools import groupby
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from .availability import AVAILABLE_AT_PATTERN, parse_available_at

if TYPE_CHECKING:
    from .dated_rows_index import LogIndex, LogVerification

LOG_VERSION = "tessera-dated-rows-log-v1"
CUT_VERSION = "tessera-dated-rows-v1"
CUT_VERSION_V2 = "tessera-dated-rows-v2"  # segmented: ``dated_rows_segments``
CUT_MANIFEST = "dated-rows.json"
CUT_ROWS = "dated-rows.jsonl"
PARTIAL_SUFFIX = ".partial"  # a cut file that is still being written
GENESIS = "0" * 64
# A log of at least this size is read through its index instead of being held in memory.
INDEX_THRESHOLD_BYTES = 256 * 1024 * 1024
# On a row stored later than its source time: the time the source itself gave (keep_source).
SOURCE_TIME_ATTRIBUTE = "source_known_at"
_logger = logging.getLogger(__name__)

UTC_TIME_PATTERN = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z$"
_UTC_TIME_RE = re.compile(UTC_TIME_PATTERN)
_AS_OF_RE = re.compile(AVAILABLE_AT_PATTERN)
# The public row limits. Connectors import these instead of repeating the numbers.
MAX_KEY_TEXT = 256  # ``entity``, ``field`` and ``dimension``, each
MAX_ATTRIBUTES = 16
MAX_ATTRIBUTE_NAME = 64
MAX_ATTRIBUTE_TEXT = 256
MAX_VALUE_TEXT = 4096
_KEY_TEXT_RE = re.compile(rf"^[^\x00-\x1f\x7f]{{1,{MAX_KEY_TEXT}}}$")
_DIMENSION_RE = re.compile(rf"^[^\x00-\x1f\x7f]{{0,{MAX_KEY_TEXT}}}$")
_SOURCE_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")
_DIGEST_RE = re.compile(r"^[a-f0-9]{64}$")
_LABEL_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")

Value = str | int | float | bool | None
Key = tuple[str, str, str, str]


class DatedRowError(ValueError):
    """A row, log line or cut that breaks the dated-row contract."""


class InvalidRow(DatedRowError):  # noqa: N818 - names the condition
    """One observation of a batch breaks the row contract; the message says which one.

    It gives the row's 1-based place, its key and the problem with actual and allowed lengths,
    never the value. ``describe`` renders it again with ``clean`` applied to each text before
    it is shortened, so a caller can redact a secret that shortening would otherwise split."""

    def __init__(self, problem: str, obs: Any, index: int, total: int):
        self.problem, self.obs, self.index, self.total = problem, obs, index, total
        super().__init__(self.describe())

    def describe(self, clean: Callable[[str], str] = str) -> str:
        label = row_label(self.obs, self.index, self.total, clean=clean)
        return f"{label}: {clean(self.problem)}"


def row_label(
    obs: Any, index: int, total: int | None = None, *, clean: Callable[[str], str] = str
) -> str:
    """``row 3 of 10 (1-based; entity='a', field='b', ...)``, long key parts shortened."""

    def shown(value: Any) -> str:
        text = clean(str(value))
        return repr(text) if len(text) <= 80 else f"{text[:80]!r}... ({len(text)} characters)"

    parts = ("entity", "field", "dimension", "event_time")
    key = ", ".join(f"{name}={shown(getattr(obs, name))}" for name in parts)
    return f"row {index}{'' if total is None else f' of {total}'} (1-based; {key})"


class LogTampered(DatedRowError):  # noqa: N818 - names the condition
    """The log's hash chain does not verify: a line was edited, removed or reordered."""


class AppendRollbackFailed(DatedRowError):  # noqa: N818 - names the condition
    """An append failed and the file could not be confirmed back at its size before it."""


def append_or_rollback(fd: int, data: bytes) -> None:
    """Append ``data`` to ``fd`` and fsync. On any failure cut the file back to its size
    before the append, fsync, confirm the size and re-raise. The caller holds the file's
    writer lock, so nobody else's bytes can be cut."""
    before = os.fstat(fd).st_size
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
        os.fsync(fd)
    except BaseException as failure:
        try:
            os.ftruncate(fd, before)
            os.fsync(fd)
            after = os.fstat(fd).st_size
        except OSError as rollback:
            raise AppendRollbackFailed(
                f"the append failed ({type(failure).__name__}) and so did its rollback "
                f"({type(rollback).__name__}); the file may hold part of the batch"
            ) from failure
        if after != before:
            raise AppendRollbackFailed(
                f"the append failed ({type(failure).__name__}) and the file is {after} bytes, "
                f"not the {before} it had before"
            ) from failure
        raise


def _fsync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def parse_utc(value: str, *, name: str = "time") -> datetime:
    """Parse a UTC ``...Z`` time with optional microseconds; refuse anything else."""
    if not isinstance(value, str) or not _UTC_TIME_RE.match(value):
        raise DatedRowError(f"{name} must be a UTC time like 2026-12-01T09:00:00Z")
    try:
        return _parse_utc_text(value)
    except ValueError:
        raise DatedRowError(f"{name} must be a real UTC time") from None


@lru_cache(maxsize=1 << 16)
def _parse_utc_text(value: str) -> datetime:
    # bulk appends parse the same few timestamps (event, known, recorded) hundreds of
    # thousands of times; strptime dominated. The result is an immutable aware datetime, so a
    # bounded cache is safe. Only already format-checked text reaches here; a ValueError (an
    # impossible date) is not cached and re-raises every time.
    text = value[:-1]
    fmt = "%Y-%m-%dT%H:%M:%S.%f" if "." in text else "%Y-%m-%dT%H:%M:%S"
    return datetime.strptime(text, fmt).replace(tzinfo=UTC)


def format_utc(instant: datetime) -> str:
    """Seconds-resolution ``...Z`` text (the ``as_of``/``available_at`` form)."""
    return instant.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_value(value: Any) -> Value:
    if value is None or isinstance(value, bool | int | str):
        if isinstance(value, str) and len(value) > MAX_VALUE_TEXT:
            raise DatedRowError(
                f"value text is too long: {len(value)} characters, at most {MAX_VALUE_TEXT}"
            )
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise DatedRowError("value must be finite")
        return value
    raise DatedRowError("value must be a JSON scalar (string, number, boolean or null)")


def _text_problem(text: Any, maximum: int) -> str:
    """Why a text failed its pattern: its type, its length or a control character."""
    if not isinstance(text, str):
        return f"it is {type(text).__name__}, not text"
    if not text or len(text) > maximum:
        return f"it has {len(text)} characters, at most {maximum} allowed"
    return "it holds a control character"


def same_value(a: Value, b: Value) -> bool:
    """Numbers compare numerically (1 == 1.0); everything else by type and value."""
    numeric = (int, float)
    if (
        isinstance(a, numeric)
        and isinstance(b, numeric)
        and not isinstance(a, bool)
        and not isinstance(b, bool)
    ):
        return a == b
    return type(a) is type(b) and a == b


@dataclass(frozen=True)
class DatedRow:
    """One recorded release of one keyed value. Immutable once appended."""

    entity: str
    field: str
    event_time: str
    known_at: str
    recorded_at: str
    release: int
    source: str
    payload_sha256: str
    value: Value = None
    dimension: str = ""
    retracted: bool = False
    attributes: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        for name in ("entity", "field"):
            text = getattr(self, name)
            if not isinstance(text, str) or not _KEY_TEXT_RE.match(text):
                raise DatedRowError(
                    f"{name} must be 1-{MAX_KEY_TEXT} printable characters: "
                    + _text_problem(text, MAX_KEY_TEXT)
                )
        if not isinstance(self.dimension, str) or not _DIMENSION_RE.match(self.dimension):
            raise DatedRowError(
                f"dimension must be at most {MAX_KEY_TEXT} printable characters: "
                + _text_problem(self.dimension, MAX_KEY_TEXT)
            )
        parse_utc(self.event_time, name="event_time")
        known = parse_utc(self.known_at, name="known_at")
        recorded = parse_utc(self.recorded_at, name="recorded_at")
        if known > recorded:
            raise DatedRowError("known_at cannot be later than recorded_at")
        if not isinstance(self.release, int) or isinstance(self.release, bool) or self.release < 1:
            raise DatedRowError("release must be a positive integer")
        if not isinstance(self.source, str) or not _SOURCE_RE.match(self.source):
            raise DatedRowError("source must be a dotted lowercase connector id")
        if not isinstance(self.payload_sha256, str) or not _DIGEST_RE.match(self.payload_sha256):
            raise DatedRowError("payload_sha256 must be a sha256 hex digest")
        _check_value(self.value)
        if not isinstance(self.retracted, bool):
            raise DatedRowError("retracted must be a boolean")
        if self.retracted and self.value is not None:
            raise DatedRowError("a retraction carries no value")
        _check_attributes(self.attributes)

    @property
    def key(self) -> Key:
        return (self.entity, self.field, self.event_time, self.dimension)

    @property
    def known(self) -> datetime:
        return parse_utc(self.known_at)

    @property
    def recorded(self) -> datetime:
        return parse_utc(self.recorded_at)

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "entity": self.entity,
            "field": self.field,
            "event_time": self.event_time,
            "dimension": self.dimension,
            "value": self.value,
            "retracted": self.retracted,
            "known_at": self.known_at,
            "recorded_at": self.recorded_at,
            "release": self.release,
            "source": self.source,
            "payload_sha256": self.payload_sha256,
        }
        if self.attributes:
            payload["attributes"] = dict(self.attributes)
        return payload

    @classmethod
    def from_json(cls, payload: Mapping[str, Any]) -> DatedRow:
        allowed = {
            "entity",
            "field",
            "event_time",
            "dimension",
            "value",
            "retracted",
            "known_at",
            "recorded_at",
            "release",
            "source",
            "payload_sha256",
            "attributes",
        }
        if not isinstance(payload, Mapping) or set(payload) - allowed:
            raise DatedRowError("unexpected dated-row fields")
        attributes = payload.get("attributes") or {}
        if not isinstance(attributes, Mapping):
            raise DatedRowError("attributes must be an object")
        try:
            return cls(
                entity=payload["entity"],
                field=payload["field"],
                event_time=payload["event_time"],
                dimension=payload.get("dimension", ""),
                value=payload.get("value"),
                retracted=payload.get("retracted", False),
                known_at=payload["known_at"],
                recorded_at=payload["recorded_at"],
                release=payload["release"],
                source=payload["source"],
                payload_sha256=payload["payload_sha256"],
                attributes=tuple(sorted(attributes.items())),
            )
        except KeyError as missing:
            raise DatedRowError(f"dated row is missing {missing.args[0]}") from None


def _check_attributes(attributes: Any) -> None:
    if not isinstance(attributes, tuple) or len(attributes) > MAX_ATTRIBUTES:
        count = f": there are {len(attributes)}" if isinstance(attributes, tuple) else ""
        raise DatedRowError(f"attributes must be at most {MAX_ATTRIBUTES} pairs{count}")
    names = [pair[0] for pair in attributes if isinstance(pair, tuple) and len(pair) == 2]
    if len(names) != len(attributes) or names != sorted(set(names)):
        raise DatedRowError("attributes must be unique sorted name/value pairs")
    for place, (name, text) in enumerate(attributes, start=1):
        if not (
            isinstance(name, str) and _KEY_TEXT_RE.match(name) and len(name) <= MAX_ATTRIBUTE_NAME
        ):
            raise DatedRowError(
                f"attribute names must be 1-{MAX_ATTRIBUTE_NAME} printable characters: name "
                f"{place}: {_text_problem(name, MAX_ATTRIBUTE_NAME)}"
            )
        if not (isinstance(text, str) and len(text) <= MAX_ATTRIBUTE_TEXT):
            raise DatedRowError(
                f"attribute values must be short strings: {name!r}: "
                + _text_problem(text, MAX_ATTRIBUTE_TEXT)
            )


@dataclass(frozen=True)
class DatedRowView:
    """A row as seen at a query time, with its ``superseded_at`` as knowable then."""

    row: DatedRow
    superseded_at: str | None = None

    def to_json(self) -> dict[str, Any]:
        payload = self.row.to_json()
        payload["superseded_at"] = self.superseded_at
        return payload


@dataclass(frozen=True)
class NewObservation:
    """What a caller asks the log to record. The log assigns ``release``."""

    entity: str
    field: str
    event_time: str
    known_at: str
    source: str
    payload_sha256: str
    value: Value = None
    dimension: str = ""
    retracted: bool = False
    attributes: tuple[tuple[str, str], ...] = ()

    @property
    def key(self) -> Key:
        return (self.entity, self.field, self.event_time, self.dimension)


def _first_invalid(items: list[NewObservation], recorded_at: str) -> InvalidRow | None:
    """The first observation, in the caller's order, that could never be a row."""
    for index, obs in enumerate(items, start=1):
        try:
            DatedRow(
                entity=obs.entity,
                field=obs.field,
                event_time=obs.event_time,
                dimension=obs.dimension,
                value=obs.value,
                retracted=obs.retracted,
                known_at=obs.known_at,
                recorded_at=recorded_at,
                release=1,
                source=obs.source,
                payload_sha256=obs.payload_sha256,
                attributes=obs.attributes,
            )
        except (DatedRowError, TypeError) as problem:
            return InvalidRow(str(problem), obs, index, len(items))
    return None


@dataclass
class AppendResult:
    """What one atomic append did. Incidents name keys, never values."""

    appended: list[DatedRow] = field(default_factory=list)
    unchanged: int = 0
    corrections: int = 0
    late_arrivals: list[Key] = field(default_factory=list)
    revised_in_place: list[Key] = field(default_factory=list)
    # keep_source only: one batch gave a key several values at one source time.
    same_time_conflicts: list[Key] = field(default_factory=list)
    # keep_source only: the source's latest value was appended again to stay the visible one.
    reasserted: list[Key] = field(default_factory=list)
    # The log head the plan was made against; ``write`` refuses a plan for an older head.
    planned_head: str | None = None


@dataclass(frozen=True)
class ReplayedDownload:
    """An earlier download whose rows are planned now (``DatedRowLog.plan(replayed=...)``)."""

    retrieved_at: str  # the last payload's download time
    finished_at: str  # when that download's own ingest or validation ended
    payloads: frozenset[str]  # the sha256 of every payload


def _canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _line_digest(seq: int, prev: str, row: Mapping[str, Any]) -> str:
    body = _canonical({"prev": prev, "row": row, "seq": seq, "version": LOG_VERSION})
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _parse_line(raw: bytes, number: int, prev: str) -> tuple[DatedRow, str] | None:
    """Line ``number`` verified against the digest before it, as ``(row, digest)``. None for a
    last line without its newline that is not whole; other damage is ``LogTampered``."""
    try:
        line = json.loads(raw)
    except ValueError:
        if not raw.endswith(b"\n"):
            return None
        raise LogTampered(f"line {number} is not JSON") from None
    if not isinstance(line, dict) or set(line) != {"seq", "prev", "row", "digest"}:
        raise LogTampered(f"line {number} is not a dated-row log entry")
    if line["seq"] != number or line["prev"] != prev:
        raise LogTampered(f"line {number} breaks the chain")
    if _line_digest(number, prev, line["row"]) != line["digest"]:
        raise LogTampered(f"line {number} was changed after it was written")
    return DatedRow.from_json(line["row"]), line["digest"]


class DatedRowLog:
    """An append-only JSON Lines file of dated rows with a hash chain.

    Open verifies every line; ``append`` validates a whole batch before writing any of it,
    then writes and fsyncs. Writers take an exclusive ``fcntl.flock`` on a sidecar
    ``<name>.lock`` file and reload the log under it, so two processes appending to one file
    serialize instead of breaking the chain (M-8). ``plan`` alone takes no lock; ``write``
    refuses a plan made against an older head.

    A last line without its newline is what a killed (or still running) writer leaves.
    Opening the log never changes the file: an incomplete last line is left out and its size
    is ``torn_tail_bytes``. ``locked()`` repairs it and records what it did in
    ``tail_repairs``. A newline-terminated line that does not verify was complete once, so it
    is damage (``LogTampered``) wherever it is.

    A log of ``INDEX_THRESHOLD_BYTES`` or more is read through ``dated_rows_index`` with the same
    answers. Opening it then verifies only what is new since it was indexed; ``verify_log``
    checks every line. An unlocked reader also leaves out a whole last line that only lacks its
    newline (in memory it counts). ``use_index`` forces either mode."""

    def __init__(self, path: str | os.PathLike[str], *, use_index: bool | None = None):
        self.path = Path(path)
        self.use_index = use_index
        self._store: LogIndex | None = None  # indexed mode; the lists below then stay empty
        self._store_behind = False  # rows were appended but could not be indexed
        self._rows: list[DatedRow] = []
        self._by_key: dict[Key, list[DatedRow]] = {}
        self._head = GENESIS
        self._digests: list[str] = []
        self._max_recorded: datetime | None = None  # kept by _index, not rescanned
        self._encoded: tuple[Any, ...] | None = None  # the last encode, see encode()
        self._lock_depth = 0
        self.torn_tail_bytes = 0  # an incomplete last line seen, and left alone, by a reader
        self.tail_repairs: list[dict[str, Any]] = []  # repairs made by this object, in order
        if self.path.exists():
            self._load()

    @property
    def lock_path(self) -> Path:
        return self.path.with_name(self.path.name + ".lock")

    @contextlib.contextmanager
    def locked(self) -> Iterator[DatedRowLog]:
        """Hold the writer lock and reload from disk first, so plans see every append."""
        if self._lock_depth:
            self._lock_depth += 1
            try:
                yield self
            finally:
                self._lock_depth -= 1
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.lock_path.open("a") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            self._lock_depth = 1
            try:
                self.reload()
                yield self
            finally:
                self._lock_depth = 0
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def reload(self) -> None:
        """Re-read and re-verify the file (another process may have appended)."""
        self._rows, self._by_key, self._head, self._digests = [], {}, GENESIS, []
        self._max_recorded = None
        self.torn_tail_bytes = 0
        if self._store is not None:
            self._store.close()
        self._store, self._store_behind = None, False
        # A forced index starts with the log's first writer; a reader of no log creates nothing.
        if self.path.exists() or (self.use_index and self._lock_depth):
            self._load()

    def close(self) -> None:
        """Close the index connection, if any. The object needs ``reload`` before more use."""
        if self._store is not None:
            self._store.close()

    # -- the index ---------------------------------------------------------------------------

    def _wants_index(self) -> bool:
        if self.use_index is not None:
            return self.use_index
        return self.path.stat().st_size >= INDEX_THRESHOLD_BYTES

    def _load_indexed(self) -> None:
        from .dated_rows_index import LogIndex

        store = LogIndex(self.path)
        try:
            tail = store.open(locked=bool(self._lock_depth))
        except BaseException:
            store.close()
            raise
        self._store = store
        self._adopt_store()
        if tail.kind is not None and self._lock_depth:
            self._repair_tail(tail.kind, tail.start, tail.raw)
        else:
            self.torn_tail_bytes = len(tail.raw)

    def _adopt_store(self) -> None:
        from .dated_rows_index import from_us

        latest = self._store.max_recorded_us
        self._head = self._store.head
        self._max_recorded = None if latest is None else from_us(latest)

    def _indexed(self) -> LogIndex | None:
        """The index in indexed mode, caught up with this object's own appends."""
        if self._store_behind:
            self.reload()
        return self._store

    def _index_appended(self) -> None:
        """Bring the index up to the file after an append or a repair, under the writer lock.

        The rows are already durable, so a failure here must not report the append as failed: the
        index is only behind, and the next read or open catches it up."""
        if self._store is None:
            self._with_side_index(lambda index: None)
            return
        try:
            self._store.catch_up()
            self._adopt_store()
        except (DatedRowError, OSError) as failure:
            self._store_behind = True
            _logger.warning("dated-row log index not updated (%s)", type(failure).__name__)

    def _with_side_index(self, action: Callable[[LogIndex], None]) -> None:
        """In memory mode, keep an index that exists in step with the file. This object has
        verified the whole log, so an index that disagrees is replaced."""
        from .dated_rows_index import LogIndex, index_path

        if not index_path(self.path).exists():
            return
        index = LogIndex(self.path)
        try:
            try:
                index.open(locked=True)
            except LogTampered:
                index.rebuild()
            action(index)
        except (DatedRowError, OSError) as failure:
            _logger.warning("dated-row log index not updated (%s)", type(failure).__name__)
        finally:
            index.close()

    def verify_log(self, *, holds: Iterable[tuple[int, str]] = ()) -> LogVerification:
        """Verify the whole chain on disk in constant memory, whatever mode this object is in.
        The file must still hold the state this object was opened at and every
        ``(entries, head)`` state in ``holds``. In indexed mode every index
        row must also be what its line says, so a changed index is ``LogTampered`` too."""
        from .dated_rows_index import verify_log

        index = self._indexed()
        return verify_log(self.path, expect=[(len(self), self._head), *holds], index=index)

    def _repair_tail(self, kind: str, start: int, tail: bytes) -> None:
        """Under the writer lock only: finish or drop a last line that has no newline."""
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND)
        try:
            if kind == "newline_added":
                append_or_rollback(fd, b"\n")
            else:
                os.ftruncate(fd, start)
                os.fsync(fd)
        finally:
            os.close(fd)
        self._index_appended()
        self.tail_repairs.append(
            {
                "kind": kind,
                "log_head": self._head,
                "log_size": start + len(tail) + 1 if kind == "newline_added" else start,
                "tail_bytes": len(tail),
                "tail_sha256": hashlib.sha256(tail).hexdigest(),
            }
        )
        _logger.warning("dated-row log tail repaired (%s, %d bytes)", kind, len(tail))

    def rows_after(self, head: str) -> list[DatedRow] | None:
        """The rows appended after ``head``; None when ``head`` is not in the chain."""
        if (index := self._indexed()) is not None:
            seq = index.seq_of(head)
            return None if seq is None else list(index.rows_after(seq))
        if head == GENESIS:
            return list(self._rows)
        try:
            return self._rows[self._digests.index(head) + 1 :]
        except ValueError:
            return None

    def roll_back_to(self, head: str) -> int:
        """Drop every line after ``head`` and return how many. Only for a batch whose writer
        died part way (``connector_kit.recover_log`` decides); needs the writer lock."""
        if not self._lock_depth:
            raise DatedRowError("roll_back_to needs the writer lock")
        index = self._indexed()
        if index is not None:
            keep = index.seq_of(head)
        elif head == GENESIS:
            keep = 0
        else:
            keep = self._digests.index(head) + 1 if head in self._digests else None
        if keep is None:
            raise DatedRowError("cannot roll back to a head the log does not hold")
        dropped = len(self) - keep
        if not dropped:
            return 0
        # The index first: a crash in between then leaves it behind the file, never ahead.
        if index is not None:
            size = index.size_at(keep)
            index.truncate(keep)
        else:
            with self.path.open("rb") as handle:
                size = sum(len(handle.readline()) for _ in range(keep))
            self._with_side_index(lambda side: side.truncate(keep))
        with self.path.open("rb+") as handle:
            handle.truncate(size)
            os.fsync(handle.fileno())
        self.reload()
        _logger.warning("dated-row log: %d rows of an unfinished batch rolled back", dropped)
        return dropped

    # -- reading ---------------------------------------------------------------------------

    def _load(self) -> None:
        if self._wants_index():
            self._load_indexed()
            return
        prev = GENESIS
        offset = 0
        unterminated: tuple[str, bytes] | None = None  # only the last line can be
        with self.path.open("rb") as handle:
            for number, raw in enumerate(handle, start=1):
                parsed = _parse_line(raw, number, prev)
                if parsed is None:
                    unterminated = ("torn_line_dropped", raw)
                    break
                row, digest = parsed
                expected = len(self._by_key.get(row.key, ())) + 1
                if row.release != expected:
                    raise LogTampered(f"line {number} has release {row.release}, not {expected}")
                self._index(row)
                self._digests.append(digest)
                prev = digest
                if raw.endswith(b"\n"):
                    offset += len(raw)
                else:
                    unterminated = ("newline_added", raw)
        self._head = prev
        if unterminated is None:
            return
        kind, tail = unterminated
        if self._lock_depth:
            self._repair_tail(kind, offset, tail)
        elif kind == "torn_line_dropped":
            self.torn_tail_bytes = len(tail)

    def _index(self, row: DatedRow) -> None:
        self._rows.append(row)
        self._by_key.setdefault(row.key, []).append(row)
        recorded = row.recorded
        if self._max_recorded is None or recorded > self._max_recorded:
            self._max_recorded = recorded

    @property
    def head_digest(self) -> str:
        """Digest of the last line (``GENESIS`` when empty). Pins a cut to this log state."""
        return self._head

    def chain_heads(self) -> AbstractSet[str]:
        """Every line digest in the chain (each is the head after that line)."""
        if (index := self._indexed()) is not None:
            from .dated_rows_index import ChainHeads

            return ChainHeads(index)
        return set(self._digests)

    def __len__(self) -> int:
        index = self._indexed()
        return len(self._rows) if index is None else index.entries

    def rows(self) -> Iterator[DatedRow]:
        """Every recorded release, in recording order."""
        if (index := self._indexed()) is not None:
            return index.rows_after(0)
        return iter(tuple(self._rows))

    def keys(self, source: str | None = None) -> set[Key]:
        if (index := self._indexed()) is not None:
            return index.keys(source)
        if source is None:
            return set(self._by_key)
        return {k for k, rows in self._by_key.items() if any(r.source == source for r in rows)}

    def knowable_through(self) -> str | None:
        """The latest ``known_at`` in the log, or None when empty."""
        if (index := self._indexed()) is not None:
            from .dated_rows_index import from_us

            latest = index.max_known_us
            return None if latest is None else format_utc(from_us(latest))
        if not self._rows:
            return None
        return format_utc(max(row.known for row in self._rows))

    def releases(self, key: Key) -> tuple[DatedRow, ...]:
        if (index := self._indexed()) is not None:
            return index.releases([key])[key]
        return tuple(self._by_key.get(key, ()))

    def visible(
        self,
        key: Key,
        at: datetime | str | None = None,
        *,
        recorded_by: datetime | str | None = None,
    ) -> DatedRow | None:
        """The release of ``key`` that answers a query at ``at`` (None: latest)."""
        views = _views(self.releases(key), _instant(at), _instant(recorded_by))
        return views[-1].row if views else None

    def as_of(
        self,
        at: datetime | str,
        *,
        recorded_by: datetime | str | None = None,
        include_retracted: bool = False,
        fields: Iterable[str] | None = None,
        entities: Iterable[str] | None = None,
    ) -> list[DatedRowView]:
        """Exactly what was knowable at ``at``: one view per key, sorted by key.

        ``recorded_by`` further limits rows to those this store had recorded by then (a
        strict replay). Retracted keys are omitted unless ``include_retracted``."""
        cutoff = _instant(at)
        if cutoff is None:
            raise DatedRowError("as_of needs a time")
        return self._select(
            cutoff,
            _instant(recorded_by),
            latest_only=True,
            include_retracted=include_retracted,
            fields=fields,
            entities=entities,
        )

    def vintages(
        self,
        at: datetime | str | None = None,
        *,
        recorded_by: datetime | str | None = None,
        fields: Iterable[str] | None = None,
        entities: Iterable[str] | None = None,
    ) -> list[DatedRowView]:
        """Every release knowable at ``at`` (None: all), each with ``superseded_at``."""
        return self._select(
            _instant(at),
            _instant(recorded_by),
            latest_only=False,
            include_retracted=True,
            fields=fields,
            entities=entities,
        )

    def _select(
        self,
        at: datetime | None,
        recorded_by: datetime | None,
        *,
        latest_only: bool,
        include_retracted: bool,
        fields: Iterable[str] | None,
        entities: Iterable[str] | None,
    ) -> list[DatedRowView]:
        out: list[DatedRowView] = []
        for rows in self._key_groups(fields=fields, entities=entities):
            views = _views(rows, at, recorded_by)
            if not views:
                continue
            if latest_only:
                if views[-1].row.retracted and not include_retracted:
                    continue
                out.append(views[-1])
            else:
                out.extend(views)
        return out

    def _key_groups(
        self,
        *,
        fields: Iterable[str] | None = None,
        entities: Iterable[str] | None = None,
        source: str | None = None,
        by_month: bool = False,
        event_us: tuple[int | None, int | None] = (None, None),
    ) -> Iterator[Sequence[DatedRow]]:
        """All of one key's releases at a time, in key order, or by event month and then key.
        ``_views`` leaves out what a cutoff does not show."""
        if (index := self._indexed()) is not None:
            yield from index.groups(
                by_month=by_month,
                fields=fields,
                entities=entities,
                source=source,
                first_us=event_us[0],
                last_us=event_us[1],
            )
            return
        from .dated_rows_index import utc_us

        wanted_fields = None if fields is None else set(fields)
        wanted_entities = None if entities is None else set(entities)
        first, last = event_us
        for key in sorted(self._by_key, key=(lambda k: (k[2][:7], k)) if by_month else None):
            if wanted_entities is not None and key[0] not in wanted_entities:
                continue
            if wanted_fields is not None and key[1] not in wanted_fields:
                continue
            if first is not None and utc_us(key[2]) < first:
                continue
            if last is not None and utc_us(key[2]) > last:
                continue
            rows = self._by_key[key]
            if source is not None:
                rows = [row for row in rows if row.source == source]
            if rows:
                yield rows

    def iter_partitions(
        self,
        at: datetime | str,
        *,
        recorded_by: datetime | str | None = None,
        fields: Iterable[str] | None = None,
        entities: Iterable[str] | None = None,
        source: str | None = None,
        event_us: tuple[int | None, int | None] = (None, None),
    ) -> Iterator[tuple[str, list[DatedRowView]]]:
        """``(event month, vintages of one key knowable at ``at``)``, by month and then key.

        ``event_us`` is the inclusive event-time range in microseconds. Only one key's releases
        are built at a time."""
        cutoff, recorded = _instant(at), _instant(recorded_by)
        for rows in self._key_groups(
            fields=fields,
            entities=entities,
            source=source,
            by_month=True,
            event_us=event_us,
        ):
            if views := _views(rows, cutoff, recorded):
                yield views[0].row.event_time[:7], views

    # -- writing ---------------------------------------------------------------------------

    def _priors(self, ordered: Iterable[NewObservation]) -> Callable[[Key], Sequence[DatedRow]]:
        """The recorded releases of each key, for a caller that goes through ``ordered``."""
        if (index := self._indexed()) is not None:
            return index.priors(obs.key for obs in ordered)
        return lambda key: self._by_key.get(key, ())

    def plan(
        self,
        observations: Iterable[NewObservation],
        *,
        recorded_at: str,
        **options: Any,
    ) -> AppendResult:
        """Decide what ``append`` would write, without writing (rules and options: ``_plan``).

        A batch that breaks the row contract raises ``InvalidRow`` naming its first bad row;
        looking for it costs nothing while the batch is good."""
        parse_utc(recorded_at, name="recorded_at")
        items = list(observations)
        try:
            return self._plan(items, recorded_at=recorded_at, **options)
        except (DatedRowError, TypeError) as failure:
            invalid = _first_invalid(items, recorded_at)
            if invalid is None:
                raise
            raise invalid from failure

    def _plan(
        self,
        observations: Iterable[NewObservation],
        *,
        recorded_at: str,
        revision_known_at: str | None = None,
        late_arrival: Literal["restamp", "keep_source"] = "restamp",
        replayed: ReplayedDownload | None = None,
    ) -> AppendResult:
        """Decide what ``append`` would write, without writing.

        * An observation equal to what was visible at its ``known_at`` is unchanged.
        * One with the same ``known_at`` as a recorded release but a different value is a
          revision in place (the source changed history without a new time). It is
          re-stamped to ``revision_known_at`` (default ``recorded_at``) and reported.
        * One whose ``known_at`` is earlier than a recorded release of the same key is a
          late arrival: re-stamped (default) or kept at the source time, and reported.
        * ``replayed`` re-stamps a late arrival as the ingest of that download would have, not
          to ``recorded_at`` (``_replayed_late``). A revision in place is unaffected, and
          ``keep_source`` needs no such rule: it files a late arrival at its source time.

        The default suits times this store made (a ``retrieved`` basis): what arrives last is
        the newest. ``keep_source`` is for a source's own publication times, and arrival order
        then never decides which value is current; see ``_plan_sourced``.
        """
        recorded = parse_utc(recorded_at, name="recorded_at")
        restamp_text = revision_known_at or recorded_at
        restamp = parse_utc(restamp_text, name="revision_known_at")
        if restamp > recorded:
            raise DatedRowError("revision_known_at cannot be later than recorded_at")
        self._indexed()  # an index that is behind is caught up before its head is planned on
        if self._max_recorded is not None and recorded < self._max_recorded:
            raise DatedRowError("recorded_at is earlier than a recorded row; the clock went back")
        if late_arrival not in ("restamp", "keep_source"):
            raise DatedRowError("late_arrival must be restamp or keep_source")
        result = AppendResult(planned_head=self._head)
        if late_arrival == "keep_source":
            self._plan_sourced(result, observations, recorded, recorded_at, restamp_text)
            return result
        pending: dict[Key, list[DatedRow]] = {}
        ordered = sorted(
            observations, key=lambda o: (o.key, parse_utc(o.known_at, name="known_at"))
        )
        priors = self._priors(ordered)
        for obs in ordered:
            existing = priors(obs.key)
            batch = pending.setdefault(obs.key, [])
            prior = [*existing, *batch]
            known = parse_utc(obs.known_at, name="known_at")
            known_text = obs.known_at
            if known > recorded:
                raise DatedRowError("known_at cannot be later than recorded_at")
            same_time = [r for r in prior if r.known == known]
            visible_then = _views(prior, known, None)
            current = visible_then[-1].row if visible_then else None
            if current is not None and _same_assertion(current, obs):
                result.unchanged += 1
                continue
            if any(_same_assertion(r, obs) for r in same_time):
                result.unchanged += 1
                continue
            if same_time:
                result.revised_in_place.append(obs.key)
                known, known_text = restamp, restamp_text
            elif prior and known < max(r.known for r in prior):
                result.late_arrivals.append(obs.key)
                if replayed is None:
                    known, known_text = restamp, restamp_text
                else:
                    decided = _replayed_late(obs, known, existing, batch, replayed)
                    if decided == "recorded":
                        result.unchanged += 1
                        continue
                    if decided == "revised":
                        result.revised_in_place.append(obs.key)
                        known, known_text = restamp, restamp_text
                    elif decided is not None:
                        known, known_text = parse_utc(decided), decided
            if known_text != obs.known_at:
                after = _views(prior, known, None)
                if after and _same_assertion(after[-1].row, obs):
                    result.unchanged += 1
                    continue
            row = DatedRow(
                entity=obs.entity,
                field=obs.field,
                event_time=obs.event_time,
                dimension=obs.dimension,
                value=_check_value(obs.value),
                retracted=obs.retracted,
                known_at=known_text,
                recorded_at=recorded_at,
                release=len(prior) + 1,
                source=obs.source,
                payload_sha256=obs.payload_sha256,
                attributes=obs.attributes,
            )
            if prior:
                result.corrections += 1
            batch.append(row)
            result.appended.append(row)
        return result

    def _plan_sourced(
        self,
        result: AppendResult,
        observations: Iterable[NewObservation],
        recorded: datetime,
        recorded_at: str,
        restamp_text: str,
    ) -> None:
        """``plan`` with ``keep_source``: the source's times order the releases.

        * A late arrival is stored at its source time, so it fills in history and never
          supersedes a release the source published later.
        * Several values one batch gives a key at one source time are a conflict inside the
          source, not a revision over time. They are ordered by attributes (EDGAR's ``accn``
          sorts first), then payload sha256, and the last one is the value at that time.
        * A new value at a source time an earlier batch already recorded is a revision in
          place: re-stamped, so earlier cuts keep their answer, with the source's own time in
          the ``source_known_at`` attribute.
        * Then the value with the latest source time must be the visible one. When a
          re-stamped row hides it, it is appended once more at the re-stamp time.
        """

        def instant(obs: NewObservation) -> datetime:
            return parse_utc(obs.known_at, name="known_at")

        def add(prior: list[DatedRow], obs: NewObservation | DatedRow, at: str, source: str):
            row = DatedRow(
                entity=obs.entity,
                field=obs.field,
                event_time=obs.event_time,
                dimension=obs.dimension,
                value=_check_value(obs.value),
                retracted=obs.retracted,
                known_at=at,
                recorded_at=recorded_at,
                release=len(prior) + 1,
                source=obs.source,
                payload_sha256=obs.payload_sha256,
                attributes=_with_source_time(obs.attributes, at, source),
            )
            if prior:
                result.corrections += 1
            prior.append(row)
            result.appended.append(row)

        ordered = sorted(
            observations, key=lambda o: (o.key, instant(o), o.attributes, o.payload_sha256)
        )
        priors = self._priors(ordered)
        for key, group in groupby(ordered, key=lambda o: o.key):
            prior = list(priors(key))
            for known, same_time in groupby(group, key=instant):
                if known > recorded:
                    raise DatedRowError("known_at cannot be later than recorded_at")
                claims = _distinct(same_time, result)
                # What earlier batches recorded for this source time, oldest first.
                before = [r for r in prior if _source_time(r) == known]
                late = any(r.known > known for r in prior)
                if len(claims) > 1 and not all(_holds(before, obs) for obs in claims):
                    result.same_time_conflicts.append(key)
                for obs in claims:
                    visible_then = _views(prior, known, None)
                    if _holds(before, obs) or (
                        not before
                        and len(claims) == 1  # a conflict is recorded whole, once
                        and visible_then
                        and _same_assertion(visible_then[-1].row, obs)
                    ):
                        result.unchanged += 1
                    elif before:
                        if not any(_same_assertion(before[-1], claim) for claim in claims):
                            result.revised_in_place.append(key)
                        add(prior, obs, restamp_text, obs.known_at)
                    else:
                        if late:
                            result.late_arrivals.append(key)
                        add(prior, obs, obs.known_at, obs.known_at)
            # ``known`` and ``claims`` are now the batch's latest source time for this key.
            newest = max(prior, key=lambda r: (_source_time(r), r.release))
            current: NewObservation | DatedRow = newest
            source_text = _source_time_text(newest)
            if known >= _source_time(newest):
                current, source_text = claims[-1], claims[-1].known_at
            shown = _views(prior, None, None)[-1].row
            if not _same_assertion(shown, current):
                # An older revision_known_at could not take effect after ``shown``.
                early = parse_utc(restamp_text) < shown.known
                result.reasserted.append(key)
                add(prior, current, shown.known_at if early else restamp_text, source_text)

    def append(self, observations: Iterable[NewObservation], **options: Any) -> AppendResult:
        """Under the writer lock: reload, validate the whole batch with ``plan``, append it."""
        with self.locked():
            result = self.plan(observations, **options)
            self.write(result)
        return result

    def write(self, result: AppendResult) -> None:
        """Append a planned result under the writer lock. Refuses a plan for an older head."""
        if not result.appended:
            return
        with self.locked():
            if result.planned_head is not None and result.planned_head != self._head:
                raise DatedRowError("the log changed since this plan; plan again")
            lines, head = self.encode(result)
            digests = [json.loads(line)["digest"] for line in lines]
            if self._store is not None:
                _check_indexable(result.appended)
            created = not self.path.exists()
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o666)
            try:
                if created:  # before the rows, so a failure here writes none
                    _fsync_directory(self.path.parent)
                append_or_rollback(fd, "".join(line + "\n" for line in lines).encode("utf-8"))
            finally:
                os.close(fd)
            self._encoded = None
            if self._store is None:
                for row in result.appended:
                    self._index(row)
                self._digests.extend(digests)
            self._head = head
            self._index_appended()

    def encode(self, result: AppendResult) -> tuple[list[str], str]:
        """The log lines a plan would append and the head after them (nothing written)."""
        # ingest encodes once to journal the head-after, then ``write`` encodes the
        # same plan again. Reuse the lines when nothing moved: same plan object, same head,
        # same row count and same batch length (the encoding is a pure function of these).
        state = (self._head, len(self), len(result.appended))
        cached = self._encoded
        if cached is not None and cached[0] is result and cached[1] == state:
            return list(cached[2]), cached[3]
        lines, prev = self._encode(result)
        self._encoded = (result, state, tuple(lines), prev)
        return lines, prev

    def _encode(self, result: AppendResult) -> tuple[list[str], str]:
        lines: list[str] = []
        prev = self._head
        seq = len(self)
        if (index := self._indexed()) is not None:
            counts = index.release_counts(row.key for row in result.appended)
        else:
            counts = {row.key: len(self._by_key.get(row.key, ())) for row in result.appended}
        for row in result.appended:
            counts[row.key] += 1
            if row.release != counts[row.key]:
                raise DatedRowError("the plan no longer matches the log; plan again")
            seq += 1
            payload = row.to_json()
            digest = _line_digest(seq, prev, payload)
            lines.append(_canonical({"digest": digest, "prev": prev, "row": payload, "seq": seq}))
            prev = digest
        return lines, prev


def _check_indexable(rows: Iterable[DatedRow]) -> None:
    """Refuse, before anything is written, a key the index could never hold."""
    for row in rows:
        try:
            "".join(row.key).encode("utf-8")
        except UnicodeEncodeError:
            raise DatedRowError("a key holds text that is not valid Unicode") from None


def _source_time_text(row: DatedRow) -> str:
    """The source's own time for a row: ``known_at`` unless the row was stored later."""
    return dict(row.attributes).get(SOURCE_TIME_ATTRIBUTE, row.known_at)


def _source_time(row: DatedRow) -> datetime:
    return parse_utc(_source_time_text(row), name=SOURCE_TIME_ATTRIBUTE)


def _with_source_time(
    attributes: tuple[tuple[str, str], ...], known_at: str, source_time: str
) -> tuple[tuple[str, str], ...]:
    if known_at == source_time:
        return attributes
    named = dict(attributes) | {SOURCE_TIME_ATTRIBUTE: source_time}
    return tuple(sorted(named.items()))


def _holds(rows: Iterable[DatedRow], obs: NewObservation) -> bool:
    return any(_same_assertion(row, obs) for row in rows)


def _distinct(claims: Iterable[NewObservation], result: AppendResult) -> list[NewObservation]:
    """One observation per different assertion, each at its last place in the order."""
    kept: list[NewObservation] = []
    for obs in claims:
        others = [k for k in kept if not _same_assertion(k, obs)]
        result.unchanged += len(kept) - len(others)
        kept = [*others, obs]
    return kept


def _replayed_late(
    obs: NewObservation,
    known: datetime,
    existing: Sequence[DatedRow],
    batch: list[DatedRow],
    download: ReplayedDownload,
) -> str | None:
    """When a late arrival of a replayed download becomes known: None for its own time, an
    instant, ``recorded`` (nothing to write) or ``revised`` (a revision in place, known now).

    Only releases recorded before the download make it late: the download's own ingest would
    have filed it at its own time whatever was recorded afterwards. When it is late, it was
    first held at the download, so that is when it became known."""
    got = parse_utc(download.retrieved_at)
    ended = max(got, parse_utc(download.finished_at))
    newest = max(batch, key=lambda r: r.known, default=None)
    if newest is not None and newest.known > ended:
        # An older value of this batch was just revised to now; stay visible over it.
        return newest.known_at
    earlier = [
        r
        for r in existing
        if r.recorded < got or (r.recorded == got and r.payload_sha256 not in download.payloads)
    ]
    if not any(known < r.known for r in (*earlier, *batch)):
        return None
    # What the download's own ingest, or a previous replay of it, re-stamped.
    own = [r for r in existing if r.payload_sha256 in download.payloads and got <= r.known <= ended]
    if any(_same_assertion(r, obs) for r in own):
        return "recorded"
    return "revised" if own else download.retrieved_at


def _same_assertion(row: DatedRow | NewObservation, obs: NewObservation | DatedRow) -> bool:
    return row.retracted == obs.retracted and same_value(row.value, obs.value)


def _instant(value: datetime | str | None) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    return parse_utc(value)


def _views(
    rows: Iterable[DatedRow], at: datetime | None, recorded_by: datetime | None
) -> list[DatedRowView]:
    """Releases knowable at ``at``, oldest first, each closed by the next knowable one."""
    knowable = [
        r
        for r in rows
        if (at is None or r.known <= at) and (recorded_by is None or r.recorded <= recorded_by)
    ]
    knowable.sort(key=lambda r: (r.known, r.release))
    views = []
    for index, row in enumerate(knowable):
        closer = knowable[index + 1].known_at if index + 1 < len(knowable) else None
        views.append(DatedRowView(row=row, superseded_at=closer))
    return views


# -- cuts: what a snapshot carries -------------------------------------------------------


@dataclass(frozen=True)
class CutSource:
    """A connector that contributed rows. ``licence_label`` is declared vocabulary only."""

    connector_id: str
    licence_label: str
    known_at_basis: Literal["retrieved", "source"]

    def to_json(self) -> dict[str, str]:
        if not _SOURCE_RE.match(self.connector_id):
            raise DatedRowError("connector_id must be a dotted lowercase id")
        if not _LABEL_RE.match(self.licence_label):
            raise DatedRowError("licence_label must be a lowercase slug")
        if self.known_at_basis not in ("retrieved", "source"):
            raise DatedRowError("known_at_basis must be retrieved or source")
        return {
            "connector_id": self.connector_id,
            "known_at_basis": self.known_at_basis,
            "licence_label": self.licence_label,
        }


def cut_rows_bytes(views: Iterable[DatedRowView]) -> bytes:
    return "".join(_canonical(view.to_json()) + "\n" for view in views).encode("utf-8")


def write_cut(
    log: DatedRowLog,
    directory: str | os.PathLike[str],
    *,
    as_of: str,
    mode: Literal["latest", "vintages"] = "latest",
    recorded_by: str | None = None,
    sources: Iterable[CutSource] = (),
    fields: Iterable[str] | None = None,
    entities: Iterable[str] | None = None,
    event_bound: str | None = None,
    event_floor: str | None = None,
) -> dict[str, Any]:
    """Write ``dated-rows.jsonl`` and ``dated-rows.json`` for the view at ``as_of``.

    The directory can then be adopted as an ordinary snapshot; its availability is
    ``as_of`` (the cut asserts nothing arrived between its rows and ``as_of``).

    ``event_bound`` (a UTC day ``YYYY-MM-DD`` or a ``...Z`` instant) further excludes every
    row whose ``event_time`` is after it, whatever ``as_of`` is; the manifest then records the
    bound and the cut's ``row_date_coverage``. Without it the manifest is unchanged.

    ``event_floor`` (same forms; needs ``event_bound`` and must not pass it) also excludes
    every row dated before it and is recorded as the manifest key ``event_floor``. Without
    it nothing about the cut changes (ADR 0342)."""
    within = None if event_bound is None else _event_bound_test(event_bound)
    above = None
    if event_floor is not None:
        check_event_floor(event_floor, event_bound)
        above = _event_floor_test(event_floor)
    if not isinstance(as_of, str) or not _AS_OF_RE.match(as_of):
        raise DatedRowError("as_of must be a UTC time like 2026-12-01T09:00:00Z")
    parse_available_at(as_of)
    if mode == "latest":
        views = log.as_of(as_of, recorded_by=recorded_by, fields=fields, entities=entities)
    elif mode == "vintages":
        views = log.vintages(as_of, recorded_by=recorded_by, fields=fields, entities=entities)
    else:
        raise DatedRowError("mode must be latest or vintages")
    if within is not None:
        views = [view for view in views if within(view.row.event_time)]
    if above is not None:
        views = [view for view in views if above(view.row.event_time)]
    manifest = _manifest(
        "as_of_cut",
        views,
        log,
        mode=mode,
        as_of=as_of,
        recorded_by=recorded_by,
        sources=sources,
        event_bound=event_bound,
        event_floor=event_floor,
    )
    return _write(directory, views, manifest)


def write_log_export(
    log: DatedRowLog,
    directory: str | os.PathLike[str],
    *,
    sources: Iterable[CutSource] = (),
) -> dict[str, Any]:
    """Export every release. Its availability is the latest time in it, so a campaign
    with an earlier ``as_of`` is refused: cut first."""
    views = log.vintages()
    return _write(directory, views, _manifest("log", views, log, mode="vintages", sources=sources))


def _manifest(
    kind: str,
    views: list[DatedRowView],
    log: DatedRowLog,
    *,
    mode: str,
    as_of: str | None = None,
    recorded_by: str | None = None,
    sources: Iterable[CutSource],
    event_bound: str | None = None,
    event_floor: str | None = None,
) -> dict[str, Any]:
    rows = cut_rows_bytes(views)
    through = _known_through(views)
    manifest: dict[str, Any] = {
        "version": CUT_VERSION,
        "kind": kind,
        "mode": mode,
        "rows_path": CUT_ROWS,
        "rows_sha256": hashlib.sha256(rows).hexdigest(),
        "row_count": len(views),
        "known_through": through,
        "log_head": log.head_digest,
        "log_entries": len(log),
        "sources": sorted((s.to_json() for s in sources), key=lambda s: s["connector_id"]),
        "licence_verification": "declared-not-legally-verified",
    }
    if as_of is not None:
        manifest["as_of"] = as_of
    if recorded_by is not None:
        parse_utc(recorded_by, name="recorded_by")
        manifest["recorded_by"] = recorded_by
    if event_bound is not None:
        manifest["event_bound"] = event_bound
        manifest["row_date_coverage"] = _row_date_coverage(
            views, by_source=bool(manifest["sources"])
        )
    if event_floor is not None:
        manifest["event_floor"] = event_floor
    return manifest


_DAY_BOUND_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


def _event_bound_test(event_bound: Any):
    """A predicate on ``event_time`` text: is the row's event date within the bound?"""
    if isinstance(event_bound, str) and _DAY_BOUND_RE.match(event_bound):
        try:
            day = datetime.strptime(event_bound, "%Y-%m-%d").date()
        except ValueError:
            raise DatedRowError("event_bound must be a real UTC day") from None
        return lambda text: parse_utc(text).date() <= day
    if isinstance(event_bound, str) and _AS_OF_RE.match(event_bound):
        instant = parse_utc(event_bound, name="event_bound")
        return lambda text: parse_utc(text) <= instant
    raise DatedRowError(
        "event_bound must be a UTC day like 2026-12-31 or a time like 2026-12-31T21:00:00Z"
    )


def check_event_bound(event_bound: Any) -> str:
    """Return ``event_bound`` if it is a real UTC day or ``...Z`` instant; else raise."""
    _event_bound_test(event_bound)
    return event_bound


def _event_floor_test(event_floor: Any):
    """A predicate on ``event_time`` text: is the row's event date on or after the floor?
    A day keeps rows dated on or after it; an instant keeps rows at or after it."""
    if isinstance(event_floor, str) and _DAY_BOUND_RE.match(event_floor):
        try:
            day = datetime.strptime(event_floor, "%Y-%m-%d").date()
        except ValueError:
            raise DatedRowError("event_floor must be a real UTC day") from None
        return lambda text: parse_utc(text).date() >= day
    if isinstance(event_floor, str) and _AS_OF_RE.match(event_floor):
        instant = parse_utc(event_floor, name="event_floor")
        return lambda text: parse_utc(text) >= instant
    raise DatedRowError(
        "event_floor must be a UTC day like 2026-12-01 or a time like 2026-12-01T21:00:00Z"
    )


def _first_instant(value: str) -> datetime:
    if _DAY_BOUND_RE.match(value):
        return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)
    return parse_utc(value)


def _last_instant(value: str) -> datetime:
    if _DAY_BOUND_RE.match(value):
        day = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)
        return day + timedelta(days=1) - timedelta(microseconds=1)
    return parse_utc(value)


def check_event_floor(event_floor: Any, event_bound: Any) -> str:
    """Return ``event_floor`` if it is a real UTC day or ``...Z`` instant, ``event_bound`` is
    set and well formed, and the floor's first instant is not after the bound's last
    instant; else raise ``DatedRowError``."""
    _event_floor_test(event_floor)
    if event_bound is None:
        raise DatedRowError("event_floor needs an event_bound")
    _event_bound_test(event_bound)
    if _first_instant(event_floor) > _last_instant(event_bound):
        raise DatedRowError("event_floor is after event_bound")
    return event_floor


def _coverage(views: list[DatedRowView]) -> dict[str, Any]:
    times = sorted((view.row.event_time for view in views), key=parse_utc)
    return {
        "first": times[0] if times else None,
        "last": times[-1] if times else None,
        "rows": len(times),
    }


def _row_date_coverage(views: list[DatedRowView], *, by_source: bool) -> dict[str, Any]:
    coverage = _coverage(views)
    if by_source:
        groups: dict[str, list[DatedRowView]] = {}
        for view in views:
            groups.setdefault(view.row.source, []).append(view)
        coverage["by_source"] = {name: _coverage(group) for name, group in sorted(groups.items())}
    return coverage


_EVENT_KEYS = ("event_bound", "row_date_coverage", "event_floor")


def _manifest_object(manifest_bytes: bytes) -> dict[str, Any]:
    try:
        manifest = json.loads(manifest_bytes)
    except (TypeError, ValueError):
        raise DatedRowError("dated-rows manifest is not JSON") from None
    if not isinstance(manifest, dict):
        raise DatedRowError("dated-rows manifest is not an object")
    return manifest


def cut_event_coverage(manifest_bytes: bytes) -> tuple[str, dict[str, Any]] | None:
    """``(event_bound, row_date_coverage)`` from a cut manifest, or None for an unbounded cut.

    Fail-closed: a manifest that carries any of ``event_bound``, ``row_date_coverage`` and
    ``event_floor`` must carry a well-formed bound and coverage on an ``as_of_cut`` (and a
    floor, when present, that does not pass the bound); anything else raises
    ``DatedRowError``. This reads the claim only; ``cut_available_at`` checks it against the
    rows. ``cut_event_floor`` reads the floor.

    A v2 manifest always has the three keys: a null bound and floor mean an unbounded cut, and
    a null floor means none. Its rows are checked by ``verify_segmented_cut``."""
    manifest = _manifest_object(manifest_bytes)
    if manifest.get("version") == CUT_VERSION_V2:
        # Null says "none" here; from there on both versions read alike.
        absent = {key for key in ("event_bound", "event_floor") if manifest.get(key) is None}
        if len(absent) == 2:
            return None
        manifest = {key: value for key, value in manifest.items() if key not in absent}
    if not any(key in manifest for key in _EVENT_KEYS):
        return None
    if manifest.get("kind") != "as_of_cut":
        raise DatedRowError("only an as_of_cut can carry an event_bound")
    bound = manifest.get("event_bound")
    _event_bound_test(bound)
    coverage = manifest.get("row_date_coverage")
    _check_coverage(coverage, allow_by_source=True)
    if "event_floor" in manifest:
        check_event_floor(manifest["event_floor"], bound)
    return bound, coverage


def cut_event_floor(manifest_bytes: bytes) -> str | None:
    """The verified ``event_floor`` of a cut manifest, or None when it carries none. Raises
    ``DatedRowError`` exactly as ``cut_event_coverage`` does for a malformed claim."""
    cut_event_coverage(manifest_bytes)
    return _manifest_object(manifest_bytes).get("event_floor")


def field_last_event_dates(rows_bytes: bytes) -> dict[str, str]:
    """The latest UTC event date (``YYYY-MM-DD``) of each field in a cut's rows file."""
    latest: dict[str, str] = {}
    for number, raw in enumerate(rows_bytes.splitlines(), start=1):
        try:
            payload = json.loads(raw)
            name, day = payload["field"], parse_utc(payload["event_time"]).date().isoformat()
        except (ValueError, TypeError, KeyError):
            raise DatedRowError(f"dated-rows line {number} has no field and event_time") from None
        if name not in latest or day > latest[name]:
            latest[name] = day
    return dict(sorted(latest.items()))


def _check_coverage(coverage: Any, *, allow_by_source: bool) -> None:
    keys = {"first", "last", "rows"}
    if not isinstance(coverage, dict) or not (
        set(coverage) == keys or (allow_by_source and set(coverage) == keys | {"by_source"})
    ):
        raise DatedRowError("row_date_coverage must hold first, last and rows")
    rows = coverage["rows"]
    if not isinstance(rows, int) or isinstance(rows, bool) or rows < 0:
        raise DatedRowError("row_date_coverage rows must be a non-negative integer")
    first, last = coverage["first"], coverage["last"]
    if rows == 0:
        if first is not None or last is not None:
            raise DatedRowError("an empty row_date_coverage has no first or last")
    elif parse_utc(first, name="first") > parse_utc(last, name="last"):
        raise DatedRowError("row_date_coverage first is after its last")
    if "by_source" in coverage:
        groups = coverage["by_source"]
        if not isinstance(groups, dict):
            raise DatedRowError("row_date_coverage by_source must be an object")
        for name, group in groups.items():
            if not isinstance(name, str) or not _SOURCE_RE.match(name):
                raise DatedRowError("row_date_coverage by_source needs connector ids")
            _check_coverage(group, allow_by_source=False)


def _known_through(views: Iterable[DatedRowView]) -> str | None:
    """Latest instant any row in the view reveals (a known_at or a closing time)."""
    latest: datetime | None = None
    for view in views:
        for text in (view.row.known_at, view.superseded_at):
            if text is None:
                continue
            instant = parse_utc(text)
            latest = instant if latest is None or instant > latest else latest
    if latest is None:
        return None
    # Round a fractional time up to the next second so availability never comes early.
    if latest.microsecond:
        latest = latest.replace(microsecond=0) + _ONE_SECOND
    return format_utc(latest)


def _write(directory, views, manifest) -> dict[str, Any]:
    _write_cut_files(
        directory,
        {
            CUT_ROWS: cut_rows_bytes(views),
            CUT_MANIFEST: (_canonical(manifest) + "\n").encode("utf-8"),
        },
    )
    return manifest


def _prepare_cut_directory(directory: str | os.PathLike[str]) -> Path:
    """A new or empty directory, after clearing what a killed ``_write_cut_files`` left.

    That is recognised by a ``.partial`` file beside no manifest: the manifest is renamed into
    place last, so a directory without one never held a finished cut."""
    target = Path(directory)
    finals = (CUT_ROWS, CUT_MANIFEST)
    partials = tuple(name + PARTIAL_SUFFIX for name in finals)
    if target.is_dir():
        found = {entry.name for entry in target.iterdir()}
        if (
            found & set(partials)
            and found <= {CUT_ROWS, *partials}
            and all((target / name).is_file() or (target / name).is_symlink() for name in found)
        ):
            # The marker goes last, so a crash here is still recognised.
            for name in sorted(found, key=lambda name: name.endswith(PARTIAL_SUFFIX)):
                (target / name).unlink()
            _fsync_directory(target)
    # L-3: a cut directory is adopted whole as a snapshot, so it must be new or empty.
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise DatedRowError("a cut needs a new or empty directory")
    if not target.exists():
        target.mkdir(parents=True)
        _fsync_directory(target.parent)
    return target


def _write_cut_files(directory: str | os.PathLike[str], files: Mapping[str, bytes]) -> None:
    """Write a cut's files whole or not at all (audit P2-08); the manifest must be the last.

    Every file is staged as ``<name>.partial`` and fsynced, then all are renamed into place and
    the directory is fsynced. On an error nothing is left behind."""
    target = _prepare_cut_directory(directory)
    try:
        for name, content in files.items():
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(target / (name + PARTIAL_SUFFIX), flags, 0o666)
            with open(fd, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
        _fsync_directory(target)
        for name in files:
            os.replace(target / (name + PARTIAL_SUFFIX), target / name)
        _fsync_directory(target)
    except BaseException:
        for name in reversed(files):  # the manifest first: without it the rest is no cut
            for left in (target / name, target / (name + PARTIAL_SUFFIX)):
                with contextlib.suppress(OSError):
                    left.unlink(missing_ok=True)
        raise


def cut_available_at(manifest_bytes: bytes, rows_bytes: bytes | None) -> str | None:
    """The availability a dated-rows snapshot proves, re-derived from its rows.

    * ``as_of_cut``: its ``as_of``, after checking the rows digest and that no row reveals
      anything (a ``known_at`` or ``superseded_at``) after ``as_of``.
    * ``log``: the latest instant any row reveals (None when it has no rows).

    Raises ``DatedRowError`` for a malformed manifest, a digest mismatch, or a cut that
    contains rows from after its own ``as_of``."""
    try:
        manifest = json.loads(manifest_bytes)
    except (TypeError, ValueError):
        raise DatedRowError("dated-rows manifest is not JSON") from None
    if not isinstance(manifest, dict) or manifest.get("version") != CUT_VERSION:
        raise DatedRowError("dated-rows manifest has an unknown version")
    kind = manifest.get("kind")
    if kind not in ("as_of_cut", "log") or manifest.get("rows_path") != CUT_ROWS:
        raise DatedRowError("dated-rows manifest has an unknown kind or rows path")
    if rows_bytes is None:
        raise DatedRowError("dated-rows snapshot is missing its rows file")
    if hashlib.sha256(rows_bytes).hexdigest() != manifest.get("rows_sha256"):
        raise DatedRowError("dated-rows file does not match its manifest digest")
    views = []
    for number, raw in enumerate(rows_bytes.splitlines(), start=1):
        try:
            payload = json.loads(raw)
        except ValueError:
            raise DatedRowError(f"dated-rows line {number} is not JSON") from None
        if not isinstance(payload, dict):
            raise DatedRowError(f"dated-rows line {number} is not an object")
        closing = payload.pop("superseded_at", None)
        if closing is not None:
            parse_utc(closing, name="superseded_at")
        views.append(DatedRowView(row=DatedRow.from_json(payload), superseded_at=closing))
    if manifest.get("row_count") != len(views):
        raise DatedRowError("dated-rows row count does not match its manifest")
    through = _known_through(views)
    if kind == "log":
        cut_event_coverage(manifest_bytes)  # a log carrying an event claim is refused
        return through
    as_of = manifest.get("as_of")
    if not isinstance(as_of, str) or not _AS_OF_RE.match(as_of):
        raise DatedRowError("a dated-rows cut needs an as_of like 2026-12-01T09:00:00Z")
    if through is not None and parse_utc(through) > parse_utc(as_of):
        raise DatedRowError("dated-rows cut contains rows known after its as_of")
    claim = cut_event_coverage(manifest_bytes)
    if claim is not None:
        bound, coverage = claim
        within = _event_bound_test(bound)
        if not all(within(view.row.event_time) for view in views):
            raise DatedRowError("dated-rows cut contains rows dated after its event_bound")
        floor = manifest.get("event_floor")
        if floor is not None:
            above = _event_floor_test(floor)
            if not all(above(view.row.event_time) for view in views):
                raise DatedRowError("dated-rows cut contains rows dated before its event_floor")
        expected = _row_date_coverage(views, by_source=bool(manifest.get("sources")))
        if coverage != expected:
            raise DatedRowError("dated-rows row_date_coverage does not match its rows")
    return as_of


_ONE_SECOND = timedelta(seconds=1)
