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
when the log is opened. Corrections append; nothing is ever overwritten.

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
import math
import os
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from .availability import AVAILABLE_AT_PATTERN, parse_available_at

LOG_VERSION = "tessera-dated-rows-log-v1"
CUT_VERSION = "tessera-dated-rows-v1"
CUT_MANIFEST = "dated-rows.json"
CUT_ROWS = "dated-rows.jsonl"
GENESIS = "0" * 64

UTC_TIME_PATTERN = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z$"
_UTC_TIME_RE = re.compile(UTC_TIME_PATTERN)
_AS_OF_RE = re.compile(AVAILABLE_AT_PATTERN)
_KEY_TEXT_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,256}$")
_DIMENSION_RE = re.compile(r"^[^\x00-\x1f\x7f]{0,256}$")
_SOURCE_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$")
_DIGEST_RE = re.compile(r"^[a-f0-9]{64}$")
_LABEL_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
MAX_ATTRIBUTES = 16
MAX_ATTRIBUTE_TEXT = 256
MAX_VALUE_TEXT = 4096

Value = str | int | float | bool | None
Key = tuple[str, str, str, str]


class DatedRowError(ValueError):
    """A row, log line or cut that breaks the dated-row contract."""


class LogTampered(DatedRowError):  # noqa: N818 - names the condition
    """The log's hash chain does not verify: a line was edited, removed or reordered."""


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
            raise DatedRowError("value text is too long")
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise DatedRowError("value must be finite")
        return value
    raise DatedRowError("value must be a JSON scalar (string, number, boolean or null)")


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
                raise DatedRowError(f"{name} must be 1-256 printable characters")
        if not isinstance(self.dimension, str) or not _DIMENSION_RE.match(self.dimension):
            raise DatedRowError("dimension must be at most 256 printable characters")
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
        raise DatedRowError(f"attributes must be at most {MAX_ATTRIBUTES} pairs")
    names = [pair[0] for pair in attributes if isinstance(pair, tuple) and len(pair) == 2]
    if len(names) != len(attributes) or names != sorted(set(names)):
        raise DatedRowError("attributes must be unique sorted name/value pairs")
    for name, text in attributes:
        if not (isinstance(name, str) and _KEY_TEXT_RE.match(name) and len(name) <= 64):
            raise DatedRowError("attribute names must be 1-64 printable characters")
        if not (isinstance(text, str) and len(text) <= MAX_ATTRIBUTE_TEXT):
            raise DatedRowError("attribute values must be short strings")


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


@dataclass
class AppendResult:
    """What one atomic append did. Incidents name keys, never values."""

    appended: list[DatedRow] = field(default_factory=list)
    unchanged: int = 0
    corrections: int = 0
    late_arrivals: list[Key] = field(default_factory=list)
    revised_in_place: list[Key] = field(default_factory=list)
    # The log head the plan was made against; ``write`` refuses a plan for an older head.
    planned_head: str | None = None


def _canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _line_digest(seq: int, prev: str, row: Mapping[str, Any]) -> str:
    body = _canonical({"prev": prev, "row": row, "seq": seq, "version": LOG_VERSION})
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


class DatedRowLog:
    """An append-only JSON Lines file of dated rows with a hash chain.

    Open verifies every line; ``append`` validates a whole batch before writing any of it,
    then writes and fsyncs. Writers take an exclusive ``fcntl.flock`` on a sidecar
    ``<name>.lock`` file and reload the log under it, so two processes appending to one file
    serialize instead of breaking the chain (M-8). ``plan`` alone takes no lock; ``write``
    refuses a plan made against an older head."""

    def __init__(self, path: str | os.PathLike[str]):
        self.path = Path(path)
        self._rows: list[DatedRow] = []
        self._by_key: dict[Key, list[DatedRow]] = {}
        self._head = GENESIS
        self._digests: list[str] = []
        self._max_recorded: datetime | None = None  # kept by _index, not rescanned
        self._encoded: tuple[Any, ...] | None = None  # the last encode, see encode()
        self._lock_depth = 0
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
        if self.path.exists():
            self._load()

    # -- reading ---------------------------------------------------------------------------

    def _load(self) -> None:
        prev = GENESIS
        with self.path.open("rb") as handle:
            for number, raw in enumerate(handle, start=1):
                try:
                    line = json.loads(raw)
                except ValueError:
                    raise LogTampered(f"line {number} is not JSON") from None
                if not isinstance(line, dict) or set(line) != {"seq", "prev", "row", "digest"}:
                    raise LogTampered(f"line {number} is not a dated-row log entry")
                if line["seq"] != number or line["prev"] != prev:
                    raise LogTampered(f"line {number} breaks the chain")
                if _line_digest(number, prev, line["row"]) != line["digest"]:
                    raise LogTampered(f"line {number} was changed after it was written")
                row = DatedRow.from_json(line["row"])
                expected = len(self._by_key.get(row.key, ())) + 1
                if row.release != expected:
                    raise LogTampered(f"line {number} has release {row.release}, not {expected}")
                self._index(row)
                self._digests.append(line["digest"])
                prev = line["digest"]
        self._head = prev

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

    def chain_heads(self) -> set[str]:
        """Every line digest in the chain (each is the head after that line)."""
        return set(self._digests)

    def __len__(self) -> int:
        return len(self._rows)

    def rows(self) -> Iterator[DatedRow]:
        """Every recorded release, in recording order."""
        return iter(tuple(self._rows))

    def keys(self, source: str | None = None) -> set[Key]:
        if source is None:
            return set(self._by_key)
        return {k for k, rows in self._by_key.items() if any(r.source == source for r in rows)}

    def knowable_through(self) -> str | None:
        """The latest ``known_at`` in the log, or None when empty."""
        if not self._rows:
            return None
        return format_utc(max(row.known for row in self._rows))

    def releases(self, key: Key) -> tuple[DatedRow, ...]:
        return tuple(self._by_key.get(key, ()))

    def visible(
        self,
        key: Key,
        at: datetime | str | None = None,
        *,
        recorded_by: datetime | str | None = None,
    ) -> DatedRow | None:
        """The release of ``key`` that answers a query at ``at`` (None: latest)."""
        views = _views(self._by_key.get(key, ()), _instant(at), _instant(recorded_by))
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
        wanted_fields = None if fields is None else set(fields)
        wanted_entities = None if entities is None else set(entities)
        out: list[DatedRowView] = []
        for key in sorted(self._by_key):
            if wanted_entities is not None and key[0] not in wanted_entities:
                continue
            if wanted_fields is not None and key[1] not in wanted_fields:
                continue
            views = _views(self._by_key[key], at, recorded_by)
            if not views:
                continue
            if latest_only:
                if views[-1].row.retracted and not include_retracted:
                    continue
                out.append(views[-1])
            else:
                out.extend(views)
        return out

    # -- writing ---------------------------------------------------------------------------

    def plan(
        self,
        observations: Iterable[NewObservation],
        *,
        recorded_at: str,
        revision_known_at: str | None = None,
        late_arrival: Literal["restamp", "keep_source"] = "restamp",
    ) -> AppendResult:
        """Decide what ``append`` would write, without writing.

        * An observation equal to what was visible at its ``known_at`` is unchanged.
        * One with the same ``known_at`` as a recorded release but a different value is a
          revision in place (the source changed history without a new time). It is
          re-stamped to ``revision_known_at`` (default ``recorded_at``) and reported.
        * One whose ``known_at`` is earlier than a recorded release of the same key is a
          late arrival: re-stamped (default) or kept at the source time, and reported.
        """
        recorded = parse_utc(recorded_at, name="recorded_at")
        restamp_text = revision_known_at or recorded_at
        restamp = parse_utc(restamp_text, name="revision_known_at")
        if restamp > recorded:
            raise DatedRowError("revision_known_at cannot be later than recorded_at")
        if self._max_recorded is not None and recorded < self._max_recorded:
            raise DatedRowError("recorded_at is earlier than a recorded row; the clock went back")
        if late_arrival not in ("restamp", "keep_source"):
            raise DatedRowError("late_arrival must be restamp or keep_source")
        pending: dict[Key, list[DatedRow]] = {}
        result = AppendResult(planned_head=self._head)
        ordered = sorted(
            observations, key=lambda o: (o.key, parse_utc(o.known_at, name="known_at"))
        )
        for obs in ordered:
            existing = self._by_key.get(obs.key, [])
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
                if late_arrival == "restamp":
                    known, known_text = restamp, restamp_text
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
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write("".join(line + "\n" for line in lines))
                handle.flush()
                os.fsync(handle.fileno())
            for row in result.appended:
                self._index(row)
            self._digests.extend(digests)
            self._head = head
            self._encoded = None

    def encode(self, result: AppendResult) -> tuple[list[str], str]:
        """The log lines a plan would append and the head after them (nothing written)."""
        # ingest encodes once to journal the head-after, then ``write`` encodes the
        # same plan again. Reuse the lines when nothing moved: same plan object, same head,
        # same row count and same batch length (the encoding is a pure function of these).
        state = (self._head, len(self._rows), len(result.appended))
        cached = self._encoded
        if cached is not None and cached[0] is result and cached[1] == state:
            return list(cached[2]), cached[3]
        lines, prev = self._encode(result)
        self._encoded = (result, state, tuple(lines), prev)
        return lines, prev

    def _encode(self, result: AppendResult) -> tuple[list[str], str]:
        lines: list[str] = []
        prev = self._head
        seq = len(self._rows)
        counts: dict[Key, int] = {}
        for row in result.appended:
            counts[row.key] = counts.get(row.key, len(self._by_key.get(row.key, ()))) + 1
            if row.release != counts[row.key]:
                raise DatedRowError("the plan no longer matches the log; plan again")
            seq += 1
            payload = row.to_json()
            digest = _line_digest(seq, prev, payload)
            lines.append(_canonical({"digest": digest, "prev": prev, "row": payload, "seq": seq}))
            prev = digest
        return lines, prev


def _same_assertion(row: DatedRow, obs: NewObservation) -> bool:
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
    rows. ``cut_event_floor`` reads the floor."""
    manifest = _manifest_object(manifest_bytes)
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
    target = Path(directory)
    # L-3: a cut directory is adopted whole as a snapshot, so it must be new or empty.
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise DatedRowError("a cut needs a new or empty directory")
    target.mkdir(parents=True, exist_ok=True)
    (target / CUT_ROWS).write_bytes(cut_rows_bytes(views))
    (target / CUT_MANIFEST).write_text(_canonical(manifest) + "\n", encoding="utf-8")
    return manifest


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
