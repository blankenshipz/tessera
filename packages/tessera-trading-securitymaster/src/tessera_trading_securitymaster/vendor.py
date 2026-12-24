"""Vendor lifecycles: ``symbols.csv`` plus the first and last trade of every price file.

Builder input from a downloaded HistoricalData.net library (the same operator-only
``local_root`` the historicaldata archive reads). Two raw payloads per run:

* ``symbols.csv`` exactly as delivered (README section 6: one row per lifecycle, with
  ``symbol_history``, ``exchange``, ``status``, ``delisted_at``, ``cik``, ``figi``);
* an *edges index*: for each ``day_by_symbol`` file, its name, size and SHA-256 (checked
  against the collection manifest when one is present), the line number, date and raw
  close of its first and last row, and an identity scan: the largest calendar gap between
  priced rows, the rows on either side of every gap that skips more than
  ``GAP_SCAN_WEEKDAYS`` weekdays, and, for a delisted file, any priced rows after the
  delisting date in its name, and the opaque entity its bars are written to by
  ``tessera-trading-historicaldata`` version 3 (``opaque_lifecycle_id`` of the symbol and the
  file's first row date). When the library also holds the lifecycle's per-security minute
  file (``minute_by_symbol/SYM_minute[_delisted_DATE].csv``), the index names that file and
  its own opaque entity (from its first row's date; only the head of the file is read, so it
  is not checksum-verified here: the archive verifies the bars it ingests). The bars
  themselves stay in the historicaldata log.

``symbols.csv`` is checked against a manifest that lists it. Its facts are ``confidence=high``
only then; a file no manifest lists gives ``confidence=medium`` facts marked
``vendor_unverified``. With ``symbols: optional`` a library that has no ``symbols.csv`` (a
partial vendor sample) still builds: the edges index is marked ``"symbols": "missing"`` and
every priced file gives a *provisional* lifecycle, its symbol and delisting date read from the
file name and its span from the bars, all ``confidence=low`` with a ``vendor.symbols_missing``
fact the resolver turns into a review item. A file with no priced row gives none.

Every fact is a dated row on the vendor lifecycle entity (``historicaldata.net:SYM`` or
``historicaldata.net:SYM@delisted:DATE``), ``known_at`` = the download time (the vendor
told us then), with a ``cite`` (file and line) and ``confidence`` attribute. The legacy
entity is kept on purpose: security ids are anchored on these lifecycles and must not move.
``vendor.price_entity`` maps a lifecycle to its opaque bar entity, so prices resolve whether
they were ingested under the legacy or the opaque name: one row per grain, dimension ``""``
for the day file and ``1m`` for the minute file (whose first row, and so entity, can differ).

``vendor.snapshot`` holds a lifecycle's whole ``symbols.csv`` row under one fixed key, blank
cells included, so a later download that corrects a date or blanks a cell replaces what the
earlier one said. The per-column rows are still written: the first symbol and day ever recorded
anchor the security id, and logs older than version 4 have nothing else.

Join day and minute bars of one listing through these rows (the security master), never
through ``lifecycle.symbol``, which a reused ticker shares. Turning lifecycles into securities
is the resolver's job (``master.py``).
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
from collections.abc import Iterable, Iterator, Mapping
from datetime import date
from pathlib import Path
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict
from tessera_trading_historicaldata.hdnet import (
    COVERAGE_START,
    SYMBOLS_COLUMNS,
    Manifest,
    lifecycle_id,
    opaque_lifecycle_id,
    parse_file_name,
    parse_manifest,
)

from tessera_control.connector_kit import (
    Connector,
    ConnectorError,
    ConnectorLimits,
    FetchContext,
    Observation,
    RawPayload,
)
from tessera_control.dated_rows import MAX_VALUE_TEXT

from ._scope import (
    DATA_CLASS,
    MODULE_SCOPE,
    VENDOR_CONNECTOR_ID,
    day,
    day_time,
    require_trading_scope,
)
from .identity import GAP_SCAN_WEEKDAYS, weekdays_between

SOURCE = "historicaldata.net"
SYMBOLS_REFERENCE = "secmaster-vendor:symbols.csv"  # listed in no manifest: unverified
SYMBOLS_VERIFIED_REFERENCE = "secmaster-vendor:symbols.csv?verified=manifest"
INDEX_REFERENCE = "secmaster-vendor:edges-index:day_by_symbol"
INDEX_VERSION = "secmaster-edges-index-v3"
# v1 indexes (first/last rows only) still normalize; the resolver flags their lifecycles
# ``identity_unscanned``. v2 indexes lack ``price_entity`` (v3).
INDEX_VERSIONS = ("secmaster-edges-index-v1", "secmaster-edges-index-v2", INDEX_VERSION)
_PRICE_ENTITY_PREFIX = "historicaldata.net:lc:"
MINUTE_COLLECTION = "minute_by_symbol"
_HEAD_BYTES = 64 * 1024  # enough for a header and a first row of a minute file
DEFAULT_MAX_FILE_BYTES = 1024 * 1024 * 1024
MAX_FILES = 100_000


class VendorRequest(BaseModel):
    """What an agent may propose: which collection's edges to index. Paths are fixed.

    ``symbols: optional`` lets a library without ``symbols.csv`` build provisional
    lifecycles; a ``symbols.csv`` that is present is always read, and a broken one refused."""

    model_config = ConfigDict(extra="forbid", strict=True)

    collection: Literal["day_by_symbol"] = "day_by_symbol"
    require_manifest: bool = True
    symbols: Literal["required", "optional"] = "required"


class VendorLifecycleConnector(Connector):
    connector_id = VENDOR_CONNECTOR_ID
    # 2: ``vendor.price_entity`` (the opaque historicaldata bar entity of each lifecycle).
    # 3: ``symbols.csv`` facts are ``high`` only when a manifest verified the file;
    # provisional lifecycles for a library without one.
    # 4: ``vendor.snapshot`` (the whole ``symbols.csv`` row of a lifecycle under one key).
    connector_version = "4"
    licence_label = "historicaldata-net-license"
    known_at_basis = "source"
    request_model = VendorRequest
    limits = ConnectorLimits(max_runs_per_day=4, max_window_days=36600, cost_cents_per_run=0)
    module_scope: ClassVar[str] = MODULE_SCOPE
    data_class: ClassVar[str] = DATA_CLASS

    @classmethod
    def from_operator(cls, settings: Mapping[str, Any], secrets: Mapping[str, str]):
        require_trading_scope()
        if "local_root" not in settings:
            raise ConnectorError("the operator must set local_root (the vendor library)")
        return cls(
            local_root=str(settings["local_root"]),
            max_file_bytes=int(settings.get("max_file_bytes", DEFAULT_MAX_FILE_BYTES)),
        )

    def __init__(
        self, *, local_root: str | os.PathLike[str], max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    ):
        root = Path(local_root)
        if not root.is_absolute() or not root.is_dir() or root.is_symlink():
            raise ConnectorError("local_root must be an existing absolute directory")
        self._root = root.resolve()
        self.max_file_bytes = int(max_file_bytes)

    def __repr__(self) -> str:
        return "VendorLifecycleConnector()"

    def public_config(self) -> Mapping[str, Any]:
        # local_root names the deployment's private disk: never in provenance.
        return {
            "data_class": DATA_CLASS,
            "index_version": INDEX_VERSION,
            "max_file_bytes": self.max_file_bytes,
            "module_scope": MODULE_SCOPE,
            "source": SOURCE,
        }

    # -- fetch -------------------------------------------------------------------------

    def fetch(self, request: Mapping[str, Any], context: FetchContext) -> Iterable[RawPayload]:
        try:
            parsed = VendorRequest.model_validate(
                {k: v for k, v in request.items() if k != "window"}
            )
        except ValueError:
            raise ConnectorError("the vendor lifecycle request is invalid") from None
        path = self._root / "symbols.csv"
        missing = parsed.symbols == "optional" and not path.exists() and not path.is_symlink()
        if not missing:
            symbols = self._read("symbols.csv")
            verified = self._verify_symbols(symbols)
            reference = SYMBOLS_VERIFIED_REFERENCE if verified else SYMBOLS_REFERENCE
            yield RawPayload(reference, symbols, context.now(), "text/csv")
        index = self._edges(parsed.collection, require_manifest=parsed.require_manifest)
        if missing:
            index["symbols"] = "missing"
        content = json.dumps(index, sort_keys=True, separators=(",", ":")).encode("ascii")
        yield RawPayload(INDEX_REFERENCE, content, context.now(), "application/json")

    def _verify_symbols(self, content: bytes) -> bool:
        """True when a manifest lists ``symbols.csv`` and its size and SHA-256 match; False
        when none lists it (or the root manifest is not the vendor's format, so it vouches for
        nothing). A listed file that does not match is refused.

        The library's root manifest names it by path; a collection manifest cannot (its names
        are relative to its own folder), so only the root one can vouch for it."""
        path = self._root / "manifest.json"
        if not path.exists() and not path.is_symlink():
            return False
        content_of_manifest = self._read("manifest.json")
        try:
            manifest = parse_manifest(content_of_manifest, "manifest.json")
        except ConnectorError:
            return False
        if manifest.entry_for("symbols.csv") is None:
            return False
        manifest.verify("symbols.csv", content)
        return True

    def _edges(self, collection: str, *, require_manifest: bool) -> dict[str, Any]:
        folder = self._root / collection
        if folder.is_symlink() or not folder.is_dir():
            raise ConnectorError(f"{collection}: no such directory under local_root")
        manifest: Manifest | None = None
        manifest_sha = None
        if (folder / "manifest.json").exists():
            raw = self._read(f"{collection}/manifest.json")
            manifest = parse_manifest(raw, f"{collection}/manifest.json")
            manifest_sha = hashlib.sha256(raw).hexdigest()
        elif require_manifest:
            raise ConnectorError(f"{collection}: no manifest.json; set require_manifest false")
        minute = self._root / MINUTE_COLLECTION
        with_minute = collection == "day_by_symbol" and minute.is_dir() and not minute.is_symlink()
        files = []
        names = sorted(p.name for p in folder.iterdir() if p.name.endswith(".csv"))
        if len(names) > MAX_FILES:
            raise ConnectorError(f"{collection}: more than {MAX_FILES} files")
        for name in names:
            relative = f"{collection}/{name}"
            named = parse_file_name(relative)
            if named.symbol is None:
                raise ConnectorError(f"{relative}: not a per-security file")
            content = self._read(relative)
            if manifest is not None:
                manifest.verify(relative, content)
            scan = _scan(content, relative, delisted_at=named.delisted_at)
            first_row = scan.pop("first_row_date")
            item = {
                **scan,
                "lifecycle": named.lifecycle,
                "price_entity": (
                    opaque_lifecycle_id(named.symbol, first_row) if first_row else None
                ),
                "name": relative,
                "sha256": hashlib.sha256(content).hexdigest(),
                "size": len(content),
            }
            if with_minute:
                item.update(self._minute(named.symbol, named.delisted_at))
            files.append(item)
        return {
            "collection": collection,
            "files": files,
            "manifest_sha256": manifest_sha,
            "version": INDEX_VERSION,
        }

    def _minute(self, symbol: str, delisted_at: str | None) -> dict[str, Any]:
        """The lifecycle's minute file and its opaque bar entity, when the library has one.

        The archive names a minute file's entity after its own first row, which can fall on
        another day than the day file's, so the two grains are indexed separately."""
        suffix = f"_delisted_{delisted_at}" if delisted_at else ""
        relative = f"{MINUTE_COLLECTION}/{symbol}_minute{suffix}.csv"
        path = self._root / relative
        if not path.exists() and not path.is_symlink():
            return {}
        first = _first_minute_day(self._head(relative), relative)
        if first is None:
            return {}
        return {
            "minute_file": relative,
            "minute_price_entity": opaque_lifecycle_id(symbol, first),
        }

    def _head(self, relative: str) -> bytes:
        # Only the head is read, so a minute file over max_file_bytes is not refused.
        with self._path(relative, capped=False).open("rb") as handle:
            return handle.read(_HEAD_BYTES)

    def _read(self, relative: str) -> bytes:
        return self._path(relative).read_bytes()

    def _path(self, relative: str, *, capped: bool = True) -> Path:
        path = self._root / relative
        for parent in (path, *path.parents):
            if parent == self._root:
                break
            if parent.is_symlink():
                raise ConnectorError(f"{relative}: a symlink under local_root; refusing it")
        if not path.resolve().is_relative_to(self._root):
            raise ConnectorError(f"{relative}: outside local_root")
        if not path.is_file():
            raise ConnectorError(f"{relative}: no such file under local_root")
        if capped and path.stat().st_size > self.max_file_bytes:
            raise ConnectorError(f"{relative}: larger than {self.max_file_bytes} bytes")
        return path

    # -- normalize ---------------------------------------------------------------------

    def normalize(self, payload: RawPayload) -> Iterable[Observation]:
        if payload.reference in (SYMBOLS_REFERENCE, SYMBOLS_VERIFIED_REFERENCE):
            yield from symbols_facts(
                payload.content,
                payload.retrieved_at,
                verified=payload.reference == SYMBOLS_VERIFIED_REFERENCE,
            )
        elif payload.reference == INDEX_REFERENCE:
            yield from index_facts(payload.content, payload.retrieved_at)
        else:
            raise ConnectorError("unexpected vendor payload reference")


def _text(content: bytes) -> str:
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ConnectorError("the file is not text") from None


def _first_minute_day(head: bytes, where: str) -> str | None:
    """New York date of a minute file's first row (its ``timestamp`` is New York wall-clock
    time), read from the head of the file; None for a file without rows."""
    lines = _text_head(head, where).splitlines()
    complete = lines if len(head) < _HEAD_BYTES else lines[:-1]  # the last may be cut
    reader = csv.reader(io.StringIO("\n".join(complete), newline=""))
    header = next(reader, None)
    if not header or "timestamp" not in header:
        raise ConnectorError(f"{where}: no timestamp header")
    at = header.index("timestamp")
    for number, row in enumerate(reader, start=2):
        if not row:
            continue
        if len(row) != len(header):
            raise ConnectorError(f"{where} line {number}: field count differs from header")
        return day(row[at][:10], f"{where} line {number}")
    if len(head) >= _HEAD_BYTES:
        raise ConnectorError(f"{where}: no complete first row in the head of the file")
    return None


def _text_head(head: bytes, where: str) -> str:
    try:
        return head.decode("utf-8-sig")
    except UnicodeDecodeError as failure:
        if failure.start >= len(head) - 3:  # a multi-byte character cut at the end
            return head[: failure.start].decode("utf-8-sig")
        raise ConnectorError(f"{where}: the file is not text") from None


def _scan(content: bytes, where: str, *, delisted_at: str | None = None) -> dict[str, Any]:
    """First and last priced rows, plus the identity scan (gaps, rows after delisting)."""
    reader = csv.reader(io.StringIO(_text(content), newline=""))
    header = next(reader, None)
    if not header or "date" not in header or "close" not in header:
        raise ConnectorError(f"{where}: no date/close header")
    at_date, at_close = header.index("date"), header.index("close")
    first = last = None
    count = 0
    gaps: list[dict[str, Any]] = []
    largest: dict[str, Any] | None = None
    after_rows = 0
    after_first = None
    first_row_date = None  # of any row, priced or not: the opaque bar entity's anchor
    for number, row in enumerate(reader, start=2):
        if not row:
            continue
        if len(row) != len(header):
            raise ConnectorError(f"{where} line {number}: field count differs from header")
        if first_row_date is None:
            first_row_date = day(row[at_date], f"{where} line {number}")
        if row[at_close] == "":
            continue  # event-only row (no trade): not a trading day for this purpose
        day(row[at_date], f"{where} line {number}")
        point = {"close": row[at_close], "date": row[at_date], "line": number}
        if first is None:
            first = point
        if last is not None:
            if row[at_date] <= last["date"]:
                raise ConnectorError(f"{where} line {number}: dates are not ascending")
            calendar = (date.fromisoformat(row[at_date]) - date.fromisoformat(last["date"])).days
            skipped = weekdays_between(last["date"], row[at_date])
            gap = {"after": point, "before": last, "calendar_days": calendar, "weekdays": skipped}
            if largest is None or calendar > largest["calendar_days"]:
                largest = gap
            if skipped > GAP_SCAN_WEEKDAYS:
                gaps.append(gap)
        if delisted_at is not None and row[at_date] > delisted_at:
            after_rows += 1
            after_first = after_first or point
        last = point
        count += 1
    return {
        "after_delisting": (
            None if not after_rows else {"first": after_first, "last": last, "rows": after_rows}
        ),
        "first": first,
        "first_row_date": first_row_date,
        "gap_scan_weekdays": GAP_SCAN_WEEKDAYS,
        "gaps": gaps,
        "largest_gap": largest,
        "last": last,
        "rows": count,
    }


def _attrs(cite: str, **extra: str) -> tuple[tuple[str, str], ...]:
    pairs = {"cite": cite, "confidence": "high", "source": SOURCE, **extra}
    return tuple(sorted((k, v) for k, v in pairs.items() if v))


def parse_history(text: str, where: str) -> list[tuple[str, str]]:
    """``SYM:YYYY-MM-DD|SYM2:YYYY-MM-DD`` to ``[(symbol, since), ...]`` in date order."""
    if not text:
        return []
    out = []
    for part in text.split("|"):
        symbol, _, since = part.rpartition(":")
        if not symbol:
            raise ConnectorError(f"{where}: symbol_history must be SYMBOL:YYYY-MM-DD|...")
        out.append((symbol, day(since, where)))
    if [s for _, s in out] != sorted(s for _, s in out):
        raise ConnectorError(f"{where}: symbol_history is not in date order")
    return out


def symbols_facts(
    content: bytes, retrieved_at: str, *, verified: bool = False
) -> Iterator[Observation]:
    """One lifecycle's facts per row. Unless a manifest ``verified`` the file, nothing but the
    download vouches for it, so its facts are ``medium`` and marked ``vendor_unverified``."""
    trust = (
        {"vendor_verified": "manifest"}
        if verified
        else {"confidence": "medium", "vendor_unverified": "true"}
    )
    reader = csv.DictReader(io.StringIO(_text(content), newline=""))
    if reader.fieldnames is None or not set(SYMBOLS_COLUMNS) <= set(reader.fieldnames):
        raise ConnectorError("symbols.csv lacks documented columns")
    seen: set[str] = set()
    for number, record in enumerate(reader, start=2):
        where = f"symbols.csv line {number}"
        cite = f"{SOURCE}:symbols.csv#L{number}"
        symbol, status = record["symbol"], record["status"]
        if status not in ("active", "delisted", "renamed"):
            raise ConnectorError(f"{where}: status must be active, delisted or renamed")
        delisted_at = record["delisted_at"] or None
        if delisted_at:
            day(delisted_at, where)
        if status == "delisted" and not delisted_at:
            raise ConnectorError(f"{where}: a delisted lifecycle needs delisted_at")
        history = parse_history(record["symbol_history"], where)
        if status == "renamed":
            ident = (
                record["figi"]
                or record["cik"]
                or hashlib.sha256(record["name"].encode()).hexdigest()[:16]
            )
            entity = f"{lifecycle_id(symbol, delisted_at)}@renamed:{ident}"
        else:
            entity = lifecycle_id(symbol, delisted_at)
        if entity in seen:
            raise ConnectorError(f"{where}: a second row for lifecycle {entity}")
        seen.add(entity)
        anchor_day = history[0][1] if history else COVERAGE_START
        anchor = day_time(anchor_day)

        def fact(
            field: str,
            event_time: str,
            value: Any,
            dimension: str = "",
            entity: str = entity,
            cite: str = cite,
        ):
            return Observation(
                entity,
                field,
                event_time,
                value,
                dimension=dimension,
                source_known_at=retrieved_at,
                attributes=_attrs(cite, **trust),
            )

        # One row per download: the resolver only uses lifecycles in the latest snapshot,
        # so a lifecycle the vendor later re-files (listed -> _delisted_) is not counted twice.
        yield fact("vendor.seen", retrieved_at, True)
        cik = _cik_text(record["cik"], where) if record["cik"] else ""
        snapshot = json.dumps(
            {
                "cik": cik,
                "delisted_at": delisted_at or "",
                "history": history,
                "status": status,
                "symbol": symbol,
                **{column: record[column] or "" for column in ("name", "type", "exchange", "figi")},
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,  # the limit counts characters, not their escapes
        )
        if len(snapshot) > MAX_VALUE_TEXT:
            raise ConnectorError(f"{where}: the row is longer than one stored value")
        # The key names no date of the row, so a corrected date cannot leave the old one behind.
        yield fact("vendor.snapshot", day_time(COVERAGE_START), snapshot)
        yield fact("vendor.symbol", anchor, symbol)
        yield fact("vendor.status", anchor, status)
        for column in ("name", "type", "exchange", "cik", "figi"):
            if record[column]:
                yield fact(f"vendor.{column}", anchor, cik if column == "cik" else record[column])
        for held, since in history:
            yield fact("vendor.symbol_since", day_time(since), held)
        if delisted_at:
            yield fact("vendor.delisted_at", day_time(delisted_at), delisted_at)


def _cik_text(value: str, where: str) -> str:
    try:
        number = int(value.strip().removeprefix("CIK"))
    except ValueError:
        raise ConnectorError(f"{where}: cik {value!r} is not a number") from None
    if not 0 < number < 10**10:
        raise ConnectorError(f"{where}: cik {value!r} is out of range")
    return f"{number:010d}"


def index_facts(content: bytes, retrieved_at: str) -> Iterator[Observation]:
    try:
        index = json.loads(content)
    except ValueError:
        raise ConnectorError("the edges index is not JSON") from None
    if not isinstance(index, dict) or index.get("version") not in INDEX_VERSIONS:
        raise ConnectorError("the edges index has the wrong version")
    symbols = index.get("symbols")
    if symbols not in (None, "missing"):
        raise ConnectorError("the edges index names an unknown symbols state")
    for item in index.get("files", []):
        entity = item["lifecycle"]
        sha = item["sha256"][:16]
        if symbols == "missing" and item.get("first") is not None:
            yield from _provisional_facts(item, sha, retrieved_at)
        if index["version"] != INDEX_VERSIONS[0]:
            yield from _scan_facts(item, entity, sha, retrieved_at)
        price_entity = item.get("price_entity")
        if price_entity is not None:
            if not _is_price_entity(price_entity):
                raise ConnectorError(f"{item['name']}: malformed price entity")
            first = item.get("first")
            yield Observation(
                entity,
                "vendor.price_entity",
                day_time(first["date"]) if first else day_time(COVERAGE_START),
                price_entity,
                source_known_at=retrieved_at,
                attributes=_attrs(f"{SOURCE}:{item['name']}", file_sha256=sha),
            )
        minute_entity = item.get("minute_price_entity")
        if minute_entity is not None:
            minute_file = item.get("minute_file")
            if not _is_price_entity(minute_entity) or not isinstance(minute_file, str):
                raise ConnectorError(f"{item['name']}: malformed minute price entity")
            first = item.get("first")
            yield Observation(
                entity,
                "vendor.price_entity",
                day_time(first["date"]) if first else day_time(COVERAGE_START),
                minute_entity,
                dimension="1m",
                source_known_at=retrieved_at,
                attributes=_attrs(f"{SOURCE}:{minute_file}"),
            )
        for edge in ("first", "last"):
            point = item.get(edge)
            if point is None:
                continue
            try:
                close = float(point["close"])
            except ValueError:
                raise ConnectorError(f"{item['name']}: close is not a number") from None
            yield Observation(
                entity,
                f"vendor.{edge}_trade",
                day_time(point["date"]),
                close,
                source_known_at=retrieved_at,
                attributes=_attrs(f"{SOURCE}:{item['name']}#L{point['line']}", file_sha256=sha),
            )


def _provisional_facts(
    item: Mapping[str, Any], sha: str, retrieved_at: str
) -> Iterator[Observation]:
    """A lifecycle known only from its price file: the symbol and delisting date of its name,
    anchored at its first priced day. No history, name, exchange, CIK or FIGI is guessed."""
    named = parse_file_name(item["name"])
    if named.symbol is None or named.lifecycle != item["lifecycle"]:
        raise ConnectorError(f"{item['name']}: the file name does not match its lifecycle")
    anchor = day_time(item["first"]["date"])
    facts: list[tuple[str, str, Any]] = [
        ("vendor.seen", retrieved_at, True),
        ("vendor.symbols_missing", retrieved_at, True),
        ("vendor.symbol", anchor, named.symbol),
        ("vendor.status", anchor, "delisted" if named.delisted_at else "active"),
    ]
    if named.delisted_at:
        facts.append(("vendor.delisted_at", day_time(named.delisted_at), named.delisted_at))
    for field, event_time, value in facts:
        yield Observation(
            item["lifecycle"],
            field,
            event_time,
            value,
            source_known_at=retrieved_at,
            attributes=_attrs(f"{SOURCE}:{item['name']}", confidence="low", file_sha256=sha),
        )


def _is_price_entity(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value.startswith(_PRICE_ENTITY_PREFIX)
        and len(value) == len(_PRICE_ENTITY_PREFIX) + 16
        and all(c in "0123456789abcdef" for c in value[-16:])
    )


def _scan_facts(item: Mapping[str, Any], entity: str, sha: str, retrieved_at: str):
    """``vendor.scan`` (one per file) and ``vendor.gap`` (one per long gap) facts."""
    name = item["name"]
    first = item.get("first")
    anchor = day_time(first["date"]) if first else day_time(COVERAGE_START)
    summary = {
        "after_delisting": item.get("after_delisting"),
        "file": name,
        "gap_scan_weekdays": item.get("gap_scan_weekdays"),
        "gaps": len(item.get("gaps") or []),
        "largest_gap": item.get("largest_gap"),
        "rows": item.get("rows"),
    }
    yield Observation(
        entity,
        "vendor.scan",
        anchor,
        json.dumps(summary, sort_keys=True, separators=(",", ":"))[:4096],
        source_known_at=retrieved_at,
        attributes=_attrs(f"{SOURCE}:{name}", file_sha256=sha),
    )
    for gap in item.get("gaps") or []:
        before, after = gap["before"], gap["after"]
        for point in (before, after):
            try:
                float(point["close"])
            except ValueError:
                raise ConnectorError(f"{name}: close is not a number") from None
        value = {
            "after": after,
            "before": before,
            "calendar_days": gap["calendar_days"],
            "file": name,
            "weekdays": gap["weekdays"],
        }
        yield Observation(
            entity,
            "vendor.gap",
            day_time(after["date"]),
            json.dumps(value, sort_keys=True, separators=(",", ":")),
            dimension=before["date"],
            source_known_at=retrieved_at,
            attributes=_attrs(
                f"{SOURCE}:{name}#L{before['line']}-L{after['line']}", file_sha256=sha
            ),
        )
