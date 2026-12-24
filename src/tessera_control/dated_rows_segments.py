"""Segmented (``tessera-dated-rows-v2``) cuts: written, verified and admitted in bounded memory.

A v2 cut is one manifest (``dated-rows.json``) and content-addressed segments in the data root's
``SegmentStore``. A segment holds one connector's rows of one event month in today's line format;
an empty month has none. A month larger than ``segment_max_bytes`` continues in the next part,
always between two keys, so a part is larger only when one key alone is.

Rows are ordered by month, key ``(entity, field, event_time, dimension)`` and
``(known_at, release)``. A segment is therefore a pure function of the log and the request, and
cuts that share a month share its file.

Three steps, each of which can refuse:

* ``write_segmented_cut`` streams a log into segments and writes the manifest last.
* ``verify_segmented_cut`` re-derives every claim of a manifest from the segment bytes. It shares
  no selection code with the writer. Given the source logs, it verifies those in full too, with
  their indexes. ``record_verification`` stores its result for a snapshot.
* ``available_at`` and ``bare_cut_paths`` admit a snapshot on that record without reading a row.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

from .availability import (
    AVAILABLE_AT_PATTERN,
    DATED_ROWS_INVALID,
    AvailabilityRefused,
    parse_available_at,
)
from .dated_rows import (
    CUT_MANIFEST,
    CUT_VERSION_V2,
    CutSource,
    DatedRow,
    DatedRowError,
    DatedRowLog,
    DatedRowView,
    _canonical,
    _event_bound_test,
    _event_floor_test,
    _known_through,
    _prepare_cut_directory,
    _write_cut_files,
    check_event_floor,
    cut_event_coverage,
    parse_utc,
)
from .segment_store import SegmentStore, StagedSegment

VERIFIER_VERSION = "1"
PARTITION = "event_month"
DEFAULT_SEGMENT_MAX_BYTES = 64 * 1024 * 1024
LICENCE_VERIFICATION = "declared-not-legally-verified"
# Above any row the row limits allow; a longer line is damage and is never buffered.
MAX_LINE_BYTES = 1024 * 1024
_AS_OF = re.compile(AVAILABLE_AT_PATTERN)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_SEGMENT_PATH = re.compile(
    r"segments/(?P<source>[a-z][a-z0-9_.]*)/(?P<month>[0-9]{4}-[0-9]{2})/part-(?P<part>[0-9]+)\.jsonl"
)
_MANIFEST_KEYS = frozenset(
    "version kind mode as_of recorded_by event_bound event_floor partition segment_max_bytes "
    "row_count known_through log_heads sources fields row_date_coverage segments segments_root "
    "licence_verification".split()
)
_SEGMENT_KEYS = frozenset("path sha256 size rows known_through event_first event_last".split())


def segment_path(connector_id: str, month: str, part: int) -> str:
    return f"segments/{connector_id}/{month}/part-{part:04d}.jsonl"


def segments_root(segments: Iterable[Mapping[str, Any]]) -> str:
    """sha256 of the canonical ``[[path, sha256, size, rows], ...]`` in listed order."""
    listed = [[s["path"], s["sha256"], s["size"], s["rows"]] for s in segments]
    return hashlib.sha256(_canonical(listed).encode("utf-8")).hexdigest()


# -- writing -------------------------------------------------------------------------------


class _Span:
    """First and last event time and the row count of a stream of rows."""

    def __init__(self) -> None:
        self.first: str | None = None
        self.last: str | None = None
        self.rows = 0

    def add(self, event_time: str) -> None:
        # Of equal instants the first text is ``first`` and the last text ``last``, as in v1.
        at = parse_utc(event_time)
        if self.first is None or at < parse_utc(self.first):
            self.first = event_time
        if self.last is None or at >= parse_utc(self.last):
            self.last = event_time
        self.rows += 1

    def to_json(self) -> dict[str, Any]:
        return {"first": self.first, "last": self.last, "rows": self.rows}


def _later(a: str | None, b: str | None) -> str | None:
    if a is None or b is None:
        return b if a is None else a
    return a if parse_utc(a) >= parse_utc(b) else b


def _event_range(floor: str | None, bound: str | None) -> tuple[int | None, int | None]:
    """The inclusive event-time range in microseconds."""
    from .dated_rows_index import utc_us

    def day_or_instant(text: str) -> tuple[int, int]:
        if len(text) == len("2026-12-31"):
            start = utc_us(text + "T00:00:00Z")
            return start, start + 86_400_000_000 - 1
        return utc_us(text), utc_us(text)

    return (
        None if floor is None else day_or_instant(floor)[0],
        None if bound is None else day_or_instant(bound)[1],
    )


def write_segmented_cut(
    log: DatedRowLog,
    directory: str | os.PathLike[str],
    *,
    store: SegmentStore,
    as_of: str,
    sources: Iterable[CutSource],
    mode: Literal["latest", "vintages"] = "latest",
    recorded_by: str | None = None,
    fields: Iterable[str] | None = None,
    entities: Iterable[str] | None = None,
    event_bound: str | None = None,
    event_floor: str | None = None,
    segment_max_bytes: int = DEFAULT_SEGMENT_MAX_BYTES,
) -> dict[str, Any]:
    """Write the view of ``log`` at ``as_of`` as segments and a v2 manifest; return the manifest.

    The arguments mean what they mean for ``write_cut``, except ``sources``: it names exactly one
    connector, the one this log belongs to, and only its rows are cut. (A manifest with several
    connectors is made by merging cuts.) ``fields`` None is recorded as null: unfiltered.

    The manifest is written last, so a directory without one holds no cut. Segments a failed
    write already stored stay in the store, where a retry reuses them."""
    from .cut_manifest_reader import MAX_CUT_MANIFEST_BYTES

    declared = list(sources)
    if len(declared) != 1:
        raise DatedRowError("a segmented cut of one log needs exactly one source")
    source = declared[0].to_json()
    connector_id = source["connector_id"]
    if not isinstance(as_of, str) or not _AS_OF.fullmatch(as_of):
        raise DatedRowError("as_of must be a UTC time like 2026-12-01T09:00:00Z")
    parse_available_at(as_of)
    if mode not in ("latest", "vintages"):
        raise DatedRowError("mode must be latest or vintages")
    if recorded_by is not None:
        parse_utc(recorded_by, name="recorded_by")
    if event_bound is not None:
        _event_bound_test(event_bound)
    if event_floor is not None:
        check_event_floor(event_floor, event_bound)
    if type(segment_max_bytes) is not int or segment_max_bytes < 1:
        raise DatedRowError("segment_max_bytes must be a positive integer")
    fields = None if fields is None else sorted(set(fields))
    _prepare_cut_directory(directory)  # refused before the work, not after it

    segments: list[dict[str, Any]] = []
    total = _Span()
    through: str | None = None
    rows = _cut_rows(
        log.iter_partitions(
            as_of,
            recorded_by=recorded_by,
            fields=fields,
            entities=entities,
            source=connector_id,
            event_us=_event_range(event_floor, event_bound),
        ),
        latest_only=mode == "latest",
    )
    upcoming = next(rows, None)
    month, part = None, 0
    while upcoming is not None:
        part = part + 1 if upcoming[0] == month else 0
        month = upcoming[0]
        with store.staged() as staged:
            span, revealed = _Span(), None
            while upcoming is not None and upcoming[0] == month:
                views = upcoming[1]
                lines = b"".join(_line(view) for view in views)
                if staged.size and staged.size + len(lines) > segment_max_bytes:
                    break
                staged.write(lines)
                for view in views:
                    span.add(view.row.event_time)
                    total.add(view.row.event_time)
                revealed = _later(revealed, _known_through(views))
                upcoming = next(rows, None)
            segments.append(
                _segment_entry(staged, segment_path(connector_id, month, part), span, revealed)
            )
        through = _later(through, revealed)

    coverage = total.to_json()
    coverage["by_source"] = {connector_id: total.to_json()} if total.rows else {}
    manifest = {
        "version": CUT_VERSION_V2,
        "kind": "as_of_cut",
        "mode": mode,
        "as_of": as_of,
        "recorded_by": recorded_by,
        "event_bound": event_bound,
        "event_floor": event_floor,
        "partition": PARTITION,
        "segment_max_bytes": segment_max_bytes,
        "row_count": total.rows,
        "known_through": through,
        "log_heads": {connector_id: {"log_head": log.head_digest, "log_entries": len(log)}},
        "sources": [source],
        "fields": {connector_id: fields},
        "row_date_coverage": coverage,
        "segments": segments,
        "segments_root": segments_root(segments),
        "licence_verification": LICENCE_VERIFICATION,
    }
    content = (_canonical(manifest) + "\n").encode("utf-8")
    if len(content) > MAX_CUT_MANIFEST_BYTES:
        raise DatedRowError("the cut's manifest is over 4 MiB; use larger or fewer segments")
    _write_cut_files(directory, {CUT_MANIFEST: content})
    return manifest


def _cut_rows(
    partitions: Iterator[tuple[str, list[DatedRowView]]], *, latest_only: bool
) -> Iterator[tuple[str, list[DatedRowView]]]:
    """What the cut keeps of each key: every vintage, or the latest unless it is retracted."""
    for month, views in partitions:
        if not latest_only:
            yield month, views
        elif not views[-1].row.retracted:
            yield month, views[-1:]


def _line(view: DatedRowView) -> bytes:
    return (_canonical(view.to_json()) + "\n").encode("utf-8")


def _segment_entry(
    staged: StagedSegment, path: str, span: _Span, known_through: str | None
) -> dict[str, Any]:
    stored = staged.commit()
    return {
        "path": path,
        "sha256": stored.sha256,
        "size": stored.size,
        "rows": span.rows,
        "known_through": known_through,
        "event_first": span.first,
        "event_last": span.last,
    }


# -- the manifest --------------------------------------------------------------------------


def _is_v2(manifest_bytes: bytes) -> bool:
    try:
        manifest = json.loads(manifest_bytes)
    except (TypeError, ValueError, RecursionError):
        return False
    return isinstance(manifest, dict) and manifest.get("version") == CUT_VERSION_V2


def _count(value: Any, *, least: int = 0) -> bool:
    return type(value) is int and value >= least


def _checked_manifest(manifest_bytes: bytes) -> dict[str, Any]:
    """A v2 manifest whose structure, sources, paths and ``segments_root`` hold together. What
    it says about rows is not checked here."""
    try:
        manifest = json.loads(manifest_bytes)
    except (TypeError, ValueError, RecursionError):
        raise DatedRowError("the cut manifest is not JSON") from None
    if not isinstance(manifest, dict) or manifest.get("version") != CUT_VERSION_V2:
        raise DatedRowError("the manifest is not a segmented cut")
    if set(manifest) != _MANIFEST_KEYS:
        raise DatedRowError("the cut manifest does not have exactly the v2 fields")
    if manifest["kind"] != "as_of_cut" or manifest["mode"] not in ("latest", "vintages"):
        raise DatedRowError("the cut manifest has an unknown kind or mode")
    if (
        manifest["partition"] != PARTITION
        or manifest["licence_verification"] != LICENCE_VERIFICATION
    ):
        raise DatedRowError("the cut manifest has an unknown partition or licence_verification")
    as_of = manifest["as_of"]
    if not isinstance(as_of, str) or not _AS_OF.fullmatch(as_of):
        raise DatedRowError("a segmented cut needs an as_of like 2026-12-01T09:00:00Z")
    parse_utc(as_of, name="as_of")
    if manifest["recorded_by"] is not None:
        parse_utc(manifest["recorded_by"], name="recorded_by")
    if not _count(manifest["segment_max_bytes"], least=1) or not _count(manifest["row_count"]):
        raise DatedRowError("segment_max_bytes and row_count must be whole numbers")
    cut_event_coverage(manifest_bytes)  # the bound, the floor and, with a bound, the coverage
    connectors = _checked_sources(manifest)
    _checked_segments(manifest["segments"], connectors)
    if manifest["segments_root"] != segments_root(manifest["segments"]):
        raise DatedRowError("segments_root does not match the listed segments")
    return manifest


def _checked_sources(manifest: dict[str, Any]) -> set[str]:
    sources = manifest["sources"]
    if not isinstance(sources, list) or not sources:
        raise DatedRowError("a segmented cut must list at least one source")
    connectors = []
    for source in sources:
        if (
            not isinstance(source, dict)
            or set(source) != {"connector_id", "known_at_basis", "licence_label"}
            or not all(isinstance(value, str) for value in source.values())
        ):
            raise DatedRowError("every source needs a connector_id, basis and licence_label")
        CutSource(**source).to_json()  # the ids and labels a cut may carry
        connectors.append(source["connector_id"])
    if connectors != sorted(set(connectors)):
        raise DatedRowError("sources must be unique and sorted by connector_id")
    heads, fields = manifest["log_heads"], manifest["fields"]
    if not isinstance(heads, dict) or set(heads) != set(connectors):
        raise DatedRowError("log_heads must have one entry per source")
    for head in heads.values():
        if (
            not isinstance(head, dict)
            or set(head) != {"log_head", "log_entries"}
            or not isinstance(head["log_head"], str)
            or not _SHA256.fullmatch(head["log_head"])
            or not _count(head["log_entries"])
        ):
            raise DatedRowError("a log head needs a log_head digest and its log_entries")
    if not isinstance(fields, dict) or set(fields) != set(connectors):
        raise DatedRowError("fields must have one entry per source")
    for names in fields.values():
        if names is not None and not (
            isinstance(names, list) and all(isinstance(name, str) for name in names)
        ):
            raise DatedRowError("fields must be null or a list of names for each source")
    return set(connectors)


def _checked_segments(segments: Any, connectors: set[str]) -> None:
    """Entries are well formed and listed by connector, month and part, parts from 0 up."""
    if not isinstance(segments, list):
        raise DatedRowError("segments must be a list")
    previous: tuple[str, str, int] | None = None
    for entry in segments:
        if not isinstance(entry, dict) or set(entry) != _SEGMENT_KEYS:
            raise DatedRowError("a segment entry does not have exactly the v2 fields")
        place = _place(entry["path"])
        if place[0] not in connectors:
            raise DatedRowError(f"{entry['path']}: its connector is not a source of the cut")
        if (
            not isinstance(entry["sha256"], str)
            or not _SHA256.fullmatch(entry["sha256"])
            or not _count(entry["size"], least=1)
            or not _count(entry["rows"], least=1)
        ):
            raise DatedRowError(f"{entry['path']}: needs a sha256, a size and rows")
        continues = previous is not None and previous[:2] == place[:2]
        if place[2] != (previous[2] + 1 if continues else 0) or (
            previous is not None and place <= previous
        ):
            raise DatedRowError(f"{entry['path']}: segments are not listed in order")
        previous = place


def _place(path: Any) -> tuple[str, str, int]:
    """``(connector, month, part)`` of a canonical segment path."""
    found = _SEGMENT_PATH.fullmatch(path) if isinstance(path, str) else None
    if found is not None:
        source, month, part = found["source"], found["month"], int(found["part"])
        if segment_path(source, month, part) == path:
            return source, month, part
    raise DatedRowError("a segment path must be segments/<connector>/<YYYY-MM>/part-NNNN.jsonl")


# -- verifying -----------------------------------------------------------------------------


@dataclass(frozen=True)
class CutVerification:
    """What a full pass over a cut's segments proved. A pure function of their bytes."""

    manifest_sha256: str
    segments_root: str
    verifier_version: str
    row_count: int
    available_at: str
    known_through: str | None
    row_date_coverage: dict[str, Any]
    # path -> the segment's 4 MiB chunks, ``{offset, size, sha256}`` each, by ``chunk_plan``.
    chunk_hashes: dict[str, list[dict[str, Any]]] = field(repr=False)

    def summary(self) -> dict[str, Any]:
        """The recorded part. The chunk hashes are kept with a snapshot's chunks instead."""
        return {
            "available_at": self.available_at,
            "known_through": self.known_through,
            "manifest_sha256": self.manifest_sha256,
            "row_count": self.row_count,
            "row_date_coverage": self.row_date_coverage,
            "segments": len(self.chunk_hashes),
            "segments_root": self.segments_root,
            "verifier_version": self.verifier_version,
        }


@dataclass
class _Tally:
    """Totals the verifier accumulates; independent of the writer's ``_Span``."""

    rows: int = 0
    first: tuple[datetime, str] | None = None
    last: tuple[datetime, str] | None = None
    revealed: datetime | None = None

    def add(self, row: DatedRow, event: datetime, revealed: datetime) -> None:
        self.rows += 1
        if self.first is None or event < self.first[0]:
            self.first = (event, row.event_time)
        if self.last is None or event >= self.last[0]:
            self.last = (event, row.event_time)
        if self.revealed is None or revealed > self.revealed:
            self.revealed = revealed

    def coverage(self) -> dict[str, Any]:
        return {
            "first": self.first and self.first[1],
            "last": self.last and self.last[1],
            "rows": self.rows,
        }

    def known_through(self) -> str | None:
        """The latest instant revealed, rounded up to a whole second."""
        if self.revealed is None:
            return None
        whole = self.revealed.replace(microsecond=0)
        text = whole.strftime("%Y-%m-%dT%H:%M:%SZ")
        if self.revealed == whole:
            return text
        return (whole + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


class _RowChecks:
    """The rules every row of the cut must meet, given the rows before it."""

    def __init__(self, manifest: dict[str, Any]):
        self.as_of = parse_utc(manifest["as_of"])
        recorded_by = manifest["recorded_by"]
        self.recorded_by = None if recorded_by is None else parse_utc(recorded_by)
        bound, floor = manifest["event_bound"], manifest["event_floor"]
        self.within = None if bound is None else _event_bound_test(bound)
        self.above = None if floor is None else _event_floor_test(floor)
        self.latest = manifest["mode"] == "latest"
        self.fields = manifest["fields"]
        self.total = _Tally()
        self.by_source: dict[str, _Tally] = {}
        self.previous: tuple[DatedRow, str | None] | None = None  # in this connector and month
        self.place: tuple[str, str] | None = None

    def start(self, connector: str, month: str) -> None:
        if self.place != (connector, month):
            self.finish_partition()
            self.place = (connector, month)

    def finish_partition(self) -> None:
        if self.previous is not None and self.previous[1] is not None:
            raise DatedRowError("the last release of a key has a superseded_at but no successor")
        self.previous = None

    def row(self, raw: bytes, segment: _Tally) -> bool:
        """Check one line; whether it starts a new key."""
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            raise DatedRowError("a line is not JSON") from None
        if not isinstance(payload, dict) or "superseded_at" not in payload:
            raise DatedRowError("a line is not a row with its superseded_at")
        closing = payload.pop("superseded_at")
        row = DatedRow.from_json(payload)
        if _canonical({**row.to_json(), "superseded_at": closing}).encode("utf-8") != raw:
            raise DatedRowError("a line is not in canonical form")
        connector, month = self.place
        if row.source != connector:
            raise DatedRowError("a row's source is not its segment's connector")
        named = self.fields[connector]
        if named is not None and row.field not in named:
            raise DatedRowError("a row's field is not one the cut lists")
        if row.event_time[:7] != month:
            raise DatedRowError("a row is dated outside its segment's month")
        if self.within is not None and not self.within(row.event_time):
            raise DatedRowError("a row is dated after the event_bound")
        if self.above is not None and not self.above(row.event_time):
            raise DatedRowError("a row is dated before the event_floor")
        known = row.known
        revealed = known if closing is None else max(known, parse_utc(closing))
        if revealed > self.as_of:
            raise DatedRowError("a row reveals something after the cut's as_of")
        if self.recorded_by is not None and row.recorded > self.recorded_by:
            raise DatedRowError("a row was recorded after the cut's recorded_by")
        if self.latest and (closing is not None or row.retracted):
            raise DatedRowError("a latest cut holds a superseded or retracted row")
        new_key = self._order(row, known)
        self.previous = (row, closing)
        event = parse_utc(row.event_time)
        for tally in (segment, self.total, self.by_source.setdefault(connector, _Tally())):
            tally.add(row, event, revealed)
        return new_key

    def _order(self, row: DatedRow, known: datetime) -> bool:
        if self.previous is None:
            return True
        before, closing = self.previous
        if row.key != before.key:
            if row.key < before.key:
                raise DatedRowError("rows are not ordered by key")
            if closing is not None:
                raise DatedRowError(
                    "the last release of a key has a superseded_at but no successor"
                )
            return True
        if self.latest:
            raise DatedRowError("a latest cut holds two releases of one key")
        if (known, row.release) <= (before.known, before.release):
            raise DatedRowError("releases of a key are not ordered by known_at and release")
        if closing != row.known_at:
            raise DatedRowError("a superseded_at is not the known_at of the next release")
        return False


def verify_segmented_cut(
    manifest_bytes: bytes,
    store: SegmentStore,
    *,
    logs: Mapping[str, DatedRowLog] | None = None,
) -> CutVerification:
    """Prove a v2 manifest from its segments' bytes, or raise ``DatedRowError``.

    The segments alone cannot show that a row is missing from them. ``logs`` (connector id ->
    its log, one for every source of the cut) also verifies each log's whole chain and index
    (``DatedRowLog.verify_log``) and that the chain holds the head the cut names. A changed line
    or index, or a log the cut was not made from, is ``LogTampered``.

    Every segment is read once: the pass hashes the file and each of its 4 MiB chunks, checks
    every row against the cut's claims and the row before it, and accumulates the totals the
    manifest must state."""
    manifest = _checked_manifest(manifest_bytes)
    if logs is not None:
        _verify_logs(manifest["log_heads"], logs)
    checks = _RowChecks(manifest)
    chunk_hashes: dict[str, list[dict[str, Any]]] = {}
    for entry in manifest["segments"]:
        try:
            chunk_hashes[entry["path"]] = _verify_segment(
                entry, store, checks, manifest["segment_max_bytes"]
            )
        except DatedRowError as failure:
            raise DatedRowError(f"{entry['path']}: {failure}") from None
    checks.finish_partition()
    coverage = checks.total.coverage()
    coverage["by_source"] = {
        name: tally.coverage() for name, tally in sorted(checks.by_source.items())
    }
    derived = {
        "row_count": checks.total.rows,
        "known_through": checks.total.known_through(),
        "row_date_coverage": coverage,
    }
    for name, value in derived.items():
        if _canonical(manifest[name]) != _canonical(value):
            raise DatedRowError(f"the manifest's {name} does not match its rows")
    return CutVerification(
        manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
        segments_root=manifest["segments_root"],
        verifier_version=VERIFIER_VERSION,
        available_at=manifest["as_of"],
        chunk_hashes=chunk_hashes,
        **derived,
    )


def _verify_logs(heads: Mapping[str, Mapping[str, Any]], logs: Mapping[str, DatedRowLog]) -> None:
    if set(logs) != set(heads):
        raise DatedRowError("logs must hold exactly the log of every source of the cut")
    for connector_id, named in heads.items():
        logs[connector_id].verify_log(holds=[(named["log_entries"], named["log_head"])])


def _verify_segment(
    entry: dict[str, Any], store: SegmentStore, checks: _RowChecks, max_bytes: int
) -> list[dict[str, Any]]:
    from .snapshot_chunks import chunk_plan

    checks.start(*_place(entry["path"])[:2])
    whole, tally, keys, pending = hashlib.sha256(), _Tally(), 0, b""
    chunks: list[dict[str, Any]] = []
    with store.open(entry["sha256"]) as handle:
        if os.fstat(handle.fileno()).st_size != entry["size"]:
            raise DatedRowError("the segment does not have its listed size")
        for item in chunk_plan([{"relative_path": entry["path"], "size": entry["size"]}]):
            data = handle.read(item["size"])
            if len(data) != item["size"]:
                raise DatedRowError("the segment is shorter than its listed size")
            whole.update(data)
            digest = hashlib.sha256(data).hexdigest()
            chunks.append({"offset": item["offset"], "size": item["size"], "sha256": digest})
            *lines, pending = (pending + data).split(b"\n")
            if len(pending) > MAX_LINE_BYTES:
                raise DatedRowError("a line is longer than any row can be")
            for line in lines:
                new_key = checks.row(line, tally)
                keys += new_key
                # A key is never split: a part's first row always starts one.
                if tally.rows == 1 and not new_key:
                    raise DatedRowError("a key continues from the part before")
    if whole.hexdigest() != entry["sha256"]:
        raise DatedRowError("the segment does not match its sha256")
    if pending:
        raise DatedRowError("the segment's last line has no newline")
    if entry["size"] > max_bytes and keys > 1:
        raise DatedRowError("the segment is over segment_max_bytes and could have been split")
    derived = {
        "rows": tally.rows,
        "known_through": tally.known_through(),
        "event_first": tally.coverage()["first"],
        "event_last": tally.coverage()["last"],
    }
    for name, value in derived.items():
        if entry[name] != value:
            raise DatedRowError(f"the listed {name} does not match the rows")
    return chunks


def record_verification(
    connection: sqlite3.Connection,
    *,
    snapshot_id: str,
    request_ids: Iterable[str],
    verification: CutVerification,
    verified_at: str | None = None,
) -> None:
    """Add the snapshot's one verification row, inside the caller's transaction. The table is
    append-only: a second record for a snapshot is an ``sqlite3.IntegrityError``."""
    from .store import utc_now

    connection.execute(
        "INSERT INTO research_cut_verifications (snapshot_id, request_ids_json, manifest_sha256, "
        "segments_root, verifier_version, row_count, available_at, verified_at, result_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            snapshot_id,
            _canonical(list(request_ids)),
            verification.manifest_sha256,
            verification.segments_root,
            verification.verifier_version,
            verification.row_count,
            verification.available_at,
            verified_at or utc_now(),
            _canonical(verification.summary()),
        ),
    )


# -- admission -----------------------------------------------------------------------------


def _admitted(connection: sqlite3.Connection, snapshot_id: str, manifest_bytes: bytes) -> str:
    """The availability of a snapshot that holds exactly the cut its verification row is for;
    else ``DatedRowError``. Reads the manifest, that row and the inventory, no rows."""
    recorded = connection.execute(
        "SELECT manifest_sha256, segments_root, verifier_version, row_count, available_at "
        "FROM research_cut_verifications WHERE snapshot_id=?",
        (snapshot_id,),
    ).fetchone()
    if recorded is None:
        raise DatedRowError("the segmented cut has no verification record")
    manifest_sha256, root, version, row_count, available = recorded
    digest = hashlib.sha256(manifest_bytes).hexdigest()
    if manifest_sha256 != digest:
        raise DatedRowError("the verification record is for another manifest")
    if version != VERIFIER_VERSION:
        raise DatedRowError("the segmented cut was verified by another verifier version")
    manifest = _checked_manifest(manifest_bytes)
    if (root, row_count, available) != (
        manifest["segments_root"],
        manifest["row_count"],
        manifest["as_of"],
    ):
        raise DatedRowError("the verification record does not match the manifest")
    cut = {s["path"]: (s["size"], s["sha256"]) for s in manifest["segments"]}
    cut[CUT_MANIFEST] = (len(manifest_bytes), digest)
    row = connection.execute(
        "SELECT manifest_json FROM source_snapshots WHERE id=?", (snapshot_id,)
    ).fetchone()
    try:
        entries = json.loads(row[0])["entries"]
        inventory = {e["relative_path"]: (e["size"], e["sha256"]) for e in entries}
        repeated = len(inventory) != len(entries)
    except (TypeError, ValueError, KeyError, RecursionError):
        raise DatedRowError("the snapshot's inventory cannot be read") from None
    if repeated or set(inventory) != set(cut):
        raise DatedRowError("the snapshot does not hold exactly the cut's files")
    if inventory != cut:
        raise DatedRowError("the snapshot's files are not the segments the cut lists")
    return available


def available_at(
    connection: sqlite3.Connection | None, snapshot_id: str, manifest_bytes: bytes
) -> str | None:
    """A verified segmented cut's availability, its ``as_of``.

    None when the manifest is not a v2 one (the v1 rules then decide) or there is no connection
    to look its verification up in. A v2 cut that is not verified, or whose snapshot is not
    exactly that cut, is refused with ``dated_rows_invalid``. A busy database raises."""
    if connection is None or not _is_v2(manifest_bytes):
        return None
    try:
        return _admitted(connection, snapshot_id, manifest_bytes)
    except DatedRowError as failure:
        detail = str(failure)
    except sqlite3.OperationalError as error:
        if (getattr(error, "sqlite_errorcode", None) or 0) & 0xFF in (5, 6):
            raise
        detail = "its verification cannot be read"
    raise AvailabilityRefused(DATED_ROWS_INVALID, f"snapshot {snapshot_id!r}: {detail}")


def bare_cut_paths(
    connection: sqlite3.Connection | None, snapshot_id: str, manifest_bytes: bytes
) -> frozenset[str] | None:
    """Every path of a verified segmented cut's snapshot: the manifest and its segments. None
    when this is not one; the caller then expects a v1 cut's two files and refuses a v2 one."""
    if connection is None or not _is_v2(manifest_bytes):
        return None
    try:
        available_at(connection, snapshot_id, manifest_bytes)
    except AvailabilityRefused:
        return None
    segments = json.loads(manifest_bytes)["segments"]
    return frozenset({CUT_MANIFEST, *(segment["path"] for segment in segments)})


__all__ = [
    "CUT_VERSION_V2",
    "DEFAULT_SEGMENT_MAX_BYTES",
    "VERIFIER_VERSION",
    "CutVerification",
    "available_at",
    "bare_cut_paths",
    "record_verification",
    "segment_path",
    "segments_root",
    "verify_segmented_cut",
    "write_segmented_cut",
]
