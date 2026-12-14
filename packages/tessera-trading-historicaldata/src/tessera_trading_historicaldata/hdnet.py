"""HistoricalData.net U.S. stock bars: the published file layout (verified Nov 27, 2026).

Source: the product README (https://historicaldata.net/api/docs/stocks/README.md, sections
1-9) and the free sample ``stocks_sample_2022H2.zip``. Nothing here goes beyond those.

Files and names (README section 1)::

    day_by_symbol/{SYMBOL}_day.csv                     a listed lifecycle, whole history
    day_by_symbol/{SYMBOL}_day_delisted_{YYYY-MM-DD}.csv  one delisted lifecycle
    day_by_date/{YYYY-MM-DD}_day.csv                   one cross-section (rolling window)
    minute_by_symbol/{SYMBOL}_minute[...].csv          the same, one-minute grain
    */manifest.json, day_by_date/last-21-days_manifest.json, symbols.csv

Underscore separates name fields and never occurs in a symbol; a symbol may contain dots.

Point-in-time rules (Tessera's, applied to the documented semantics):

* Daily raw prices: ``known_at`` = 20:00 America/New_York on the trading day (daily volume
  counts extended-hours trades, so the day is not complete at 16:00).
* ``volume``, ``vwap``, ``transactions`` are revised by the feed for about two trading weeks
  (section 1): ``known_at`` = min(download time, day end + 28 days), never earlier than the
  day end.
* ``dividend``, ``dividend_type``, ``split`` can be corrected for 90 days (section 6):
  ``known_at`` = min(download time, day end + 90 days).
* ``adj_*`` in per-security files are adjusted for every *later* action (section 4), so they
  are only known when the file was downloaded: ``known_at`` = download time. ``adj_*`` in
  ``day_by_date`` equal the raw columns by design and are not stored.
* Minute bars: ``known_at`` = minute start + 60 s; quantities and events as above.
* A blank cell is "not available", never zero: it produces no row (section 3).
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from typing import Any
from zoneinfo import ZoneInfo

from tessera_control.connector_kit import ConnectorError, Observation
from tessera_control.dated_rows import format_utc, parse_utc

NEW_YORK = ZoneInfo("America/New_York")
SOURCE = "historicaldata.net"
ENTITY = "historicaldata.net:"
COVERAGE_START = "2003-10-01"
DAY_END = dtime(20, 0)  # end of the extended session, U.S. Eastern
SETTLE_QUANTITIES = timedelta(days=28)  # "about two trading weeks", 15 trading days refetched
SETTLE_EVENTS = timedelta(days=90)  # corrections list covers 90 days
MAX_ROWS = 5_000_000

DAY_COLUMNS = (
    "date",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "vwap",
    "transactions",
    "adj_open",
    "adj_high",
    "adj_low",
    "adj_close",
    "adj_volume",
    "adj_vwap",
    "dividend",
    "dividend_type",
    "split",
)
DAY_BY_DATE_COLUMNS = (DAY_COLUMNS[0], "symbol", *DAY_COLUMNS[1:])
MINUTE_COLUMNS = ("timestamp", *DAY_COLUMNS[1:], "session")
MINUTE_BY_DATE_COLUMNS = (MINUTE_COLUMNS[0], "symbol", *MINUTE_COLUMNS[1:])
SYMBOLS_COLUMNS = (
    "symbol",
    "symbol_history",
    "name",
    "type",
    "exchange",
    "status",
    "delisted_at",
    "cik",
    "figi",
)
PRICES = ("open", "high", "low", "close")
QUANTITIES = ("volume", "vwap", "transactions")
ADJUSTED = ("adj_open", "adj_high", "adj_low", "adj_close", "adj_volume", "adj_vwap")
EVENTS = ("dividend", "dividend_type", "split")
SESSIONS = ("pre", "reg", "post", "event")
STATUSES = ("active", "delisted", "renamed")
COLLECTIONS = ("day_by_symbol", "day_by_date", "minute_by_symbol", "minute_by_date")
DAILY_MANIFEST = "day_by_date/last-21-days_manifest.json"

_SYMBOL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,31}$")
_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_RATIO = r"[0-9]+(\.[0-9]+)?:[0-9]+(\.[0-9]+)?"
_SPLIT = re.compile(rf"^{_RATIO}(\+{_RATIO})*$")
_DIVIDEND_TYPE = re.compile(r"^[A-Z]{2,3}(:[A-Z]{3,7})?(\+[A-Z]{2,3}(:[A-Z]{3,7})?)*$")
_SHA = re.compile(r"^[a-f0-9]{64}$")
_NAME = re.compile(r"^[A-Za-z0-9._/-]{1,512}$")


# -- file names and lifecycles -------------------------------------------------------------


@dataclass(frozen=True)
class FileName:
    """A parsed delivery file name (README section 1, "File names")."""

    grain: str  # day | minute
    symbol: str | None = None  # per-security files
    delisted_at: str | None = None  # a delisted lifecycle
    day: str | None = None  # cross-section files

    @property
    def lifecycle(self) -> str:
        return lifecycle_id(self.symbol or "", self.delisted_at)


def parse_file_name(name: str) -> FileName:
    """Strip the literal trailing ``.csv`` and split on ``_``; never split on dots."""
    base = name.rsplit("/", 1)[-1]
    if not base.endswith(".csv"):
        raise ConnectorError(f"{name}: not a .csv delivery file")
    parts = base[: -len(".csv")].split("_")
    if len(parts) == 2 and parts[1] in ("day", "minute"):
        if _DATE.match(parts[0]):
            return FileName(grain=parts[1], day=_valid_date(parts[0], name))
        if _SYMBOL.match(parts[0]):
            return FileName(grain=parts[1], symbol=parts[0])
    if len(parts) == 4 and parts[1] in ("day", "minute") and parts[2] == "delisted":
        if _SYMBOL.match(parts[0]):
            return FileName(
                grain=parts[1], symbol=parts[0], delisted_at=_valid_date(parts[3], name)
            )
    raise ConnectorError(f"{name}: not a HistoricalData.net file name")


def lifecycle_id(symbol: str, delisted_at: str | None) -> str:
    """One entity per lifecycle: a reused symbol is never merged across companies."""
    if not _SYMBOL.match(symbol or ""):
        raise ConnectorError("a symbol must be letters, digits, '.' or '-'")
    return f"{ENTITY}{symbol}" + (f"@delisted:{delisted_at}" if delisted_at else "")


def cross_section_entity(symbol: str) -> str:
    """Cross-section rows name the symbol *as of that day*; joining them to a lifecycle is
    the platform's decision (README section 7.5), so they keep their own namespace."""
    if not _SYMBOL.match(symbol or ""):
        raise ConnectorError("a symbol must be letters, digits, '.' or '-'")
    return f"{ENTITY}xs:{symbol}"


def _valid_date(text: str, where: str) -> str:
    try:
        date.fromisoformat(text)
    except ValueError:
        raise ConnectorError(f"{where}: bad date {text!r}") from None
    if not _DATE.match(text):
        raise ConnectorError(f"{where}: bad date {text!r}")
    return text


# -- manifests -----------------------------------------------------------------------------


@dataclass(frozen=True)
class ManifestEntry:
    name: str
    bytes: int
    sha256: str
    delisted: tuple[str, ...] = ()


@dataclass(frozen=True)
class Manifest:
    """README section 6. ``base`` is the manifest's directory; entry names are relative to it
    (collection manifests use bare names, the sample's root manifest uses paths)."""

    base: str
    product: str
    entries: Mapping[str, ManifestEntry]
    trading_days_missing: tuple[str, ...] = ()
    event_only_days: tuple[str, ...] = ()
    corrections: tuple[Mapping[str, str], ...] = ()
    extra: Mapping[str, Any] = field(default_factory=dict)

    def entry_for(self, path: str) -> ManifestEntry | None:
        prefix = f"{self.base}/" if self.base else ""
        if not path.startswith(prefix):
            return None
        return self.entries.get(path[len(prefix) :])

    def verify(self, path: str, content: bytes) -> ManifestEntry:
        """Fail closed: unlisted, wrong size or wrong SHA-256 halts before any parsing."""
        entry = self.entry_for(path)
        if entry is None:
            raise ConnectorError(f"{path}: not listed in its manifest; refusing it")
        if len(content) != entry.bytes:
            raise ConnectorError(f"{path}: size {len(content)} != manifest {entry.bytes}")
        if hashlib.sha256(content).hexdigest() != entry.sha256:
            raise ConnectorError(f"{path}: SHA-256 does not match the manifest")
        return entry


def parse_manifest(content: bytes, path: str) -> Manifest:
    try:
        document = json.loads(content)
    except ValueError:
        raise ConnectorError(f"{path}: manifest is not JSON") from None
    if not isinstance(document, dict) or not isinstance(document.get("files"), list):
        raise ConnectorError(f"{path}: manifest has no files list")
    entries: dict[str, ManifestEntry] = {}
    for item in document["files"]:
        if not isinstance(item, dict):
            raise ConnectorError(f"{path}: a manifest file entry is not an object")
        name, size, digest = item.get("name"), item.get("bytes"), item.get("sha256")
        if not isinstance(name, str) or not _NAME.match(name) or ".." in name.split("/"):
            raise ConnectorError(f"{path}: unsafe or missing file name in manifest")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ConnectorError(f"{path}: {name} has no byte size")
        if not isinstance(digest, str) or not _SHA.match(digest):
            raise ConnectorError(f"{path}: {name} has no SHA-256")
        delisted = item.get("delisted", [])
        if not isinstance(delisted, list) or not all(
            isinstance(s, str) and _SYMBOL.match(s) for s in delisted
        ):
            raise ConnectorError(f"{path}: {name} has a malformed delisted list")
        if name in entries:
            raise ConnectorError(f"{path}: {name} is listed twice")
        entries[name] = ManifestEntry(name, size, digest, tuple(delisted))
    if "files_count" in document and document["files_count"] != len(entries):
        raise ConnectorError(f"{path}: files_count does not match the files list")
    if "bytes_total" in document and document["bytes_total"] != sum(
        e.bytes for e in entries.values()
    ):
        raise ConnectorError(f"{path}: bytes_total does not match the files list")
    corrections = document.get("corrections", [])
    if not isinstance(corrections, list):
        raise ConnectorError(f"{path}: corrections is not a list")
    for item in corrections:
        if not (
            isinstance(item, dict)
            and _SYMBOL.match(str(item.get("symbol", "")))
            and _DATE.match(str(item.get("date", "")))
            and all(isinstance(item.get(k, ""), str) for k in EVENTS)
        ):
            raise ConnectorError(f"{path}: a correction entry is malformed")
    return Manifest(
        base=path.rsplit("/", 1)[0] if "/" in path else "",
        product=str(document.get("product", "")),
        entries=entries,
        trading_days_missing=_days(document.get("trading_days_missing", []), path),
        event_only_days=_days(document.get("event_only_days", []), path),
        corrections=tuple(corrections),
        extra={k: document[k] for k in ("first_day", "last_day", "coverage") if k in document},
    )


def _days(value: Any, path: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(d, str) for d in value):
        raise ConnectorError(f"{path}: a trading-day list is malformed")
    return tuple(_valid_date(d, path) for d in value)


def manifest_observations(manifest: Manifest, retrieved_at: str) -> Iterator[Observation]:
    """Keep what only the manifest knows: missing trading days, event-only days, delistings
    and the corrections list. All are known when the manifest was downloaded."""
    entity = f"{ENTITY}manifest:{manifest.product or 'unnamed'}"
    for day in manifest.trading_days_missing:
        yield Observation(
            entity, "trading_day_missing", f"{day}T00:00:00Z", True, source_known_at=retrieved_at
        )
    for day in manifest.event_only_days:
        yield Observation(
            entity, "event_only_day", f"{day}T00:00:00Z", True, source_known_at=retrieved_at
        )
    for entry in manifest.entries.values():
        if not entry.delisted:
            continue
        try:
            named = parse_file_name(entry.name)
        except ConnectorError:
            continue
        stamp = f"{named.day}T00:00:00Z" if named.day else None
        for symbol in entry.delisted if stamp else ():
            yield Observation(
                cross_section_entity(symbol),
                "delisted_as_of",
                stamp,
                True,
                source_known_at=retrieved_at,
            )
    for item in manifest.corrections:
        for column in EVENTS:
            yield Observation(
                cross_section_entity(item["symbol"]),
                f"correction.{column}",
                f"{item['date']}T00:00:00Z",
                item.get(column, ""),
                source_known_at=retrieved_at,
            )


# -- symbols.csv ---------------------------------------------------------------------------


def symbols_observations(content: bytes, retrieved_at: str) -> Iterator[Observation]:
    """One lifecycle per row (README section 6). Each row becomes reference rows on its own
    lifecycle entity, known at download time. Two rows for one lifecycle halt the ingest."""
    seen: set[str] = set()
    for number, record in _records(content, SYMBOLS_COLUMNS, exact=False):
        where = f"symbols.csv line {number}"
        symbol, status = record["symbol"], record["status"]
        if status not in STATUSES:
            raise ConnectorError(f"{where}: status must be active, delisted or renamed")
        delisted_at = record["delisted_at"] or None
        if delisted_at:
            _valid_date(delisted_at, where)
        if status == "delisted" and not delisted_at:
            raise ConnectorError(f"{where}: a delisted lifecycle needs delisted_at")
        if status == "active" and delisted_at:
            raise ConnectorError(f"{where}: an active lifecycle has no delisted_at")
        _check_history(record["symbol_history"], where)
        if status == "renamed":
            # A previous holder that changed symbol: no delivery file of its own (section 6);
            # keyed by identifier so it never collides with the symbol's current holder.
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
        for column in SYMBOLS_COLUMNS[1:]:
            if record[column] != "":
                yield Observation(
                    entity,
                    column,
                    f"{COVERAGE_START}T00:00:00Z",
                    record[column],
                    dimension="symbols.csv",
                    source_known_at=retrieved_at,
                )


def _check_history(text: str, where: str) -> None:
    if not text:
        return
    for part in text.split("|"):
        symbol, _, since = part.rpartition(":")
        if not _SYMBOL.match(symbol) or not _DATE.match(since):
            raise ConnectorError(f"{where}: symbol_history must be SYMBOL:YYYY-MM-DD|...")


# -- bars ----------------------------------------------------------------------------------


def _records(content: bytes, columns: tuple[str, ...], *, exact: bool = True):
    try:
        text = content.decode("ascii")
    except UnicodeDecodeError:
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            raise ConnectorError("the file is not text") from None
    reader = csv.reader(io.StringIO(text, newline=""))
    header = next(reader, None)
    if header is None:
        raise ConnectorError("the file is empty")
    if exact and tuple(header) != columns:
        raise ConnectorError("the header does not match the documented columns")
    if not exact and not set(columns) <= set(header):
        raise ConnectorError("the header lacks documented columns")
    for number, row in enumerate(reader, start=2):
        if number > MAX_ROWS:
            raise ConnectorError(f"more than {MAX_ROWS} rows in one file")
        if not row:
            continue
        if len(row) != len(header):
            raise ConnectorError(f"line {number}: {len(row)} fields, header has {len(header)}")
        yield number, dict(zip(header, row, strict=True))


def _number(text: str, where: str, *, positive: bool = False) -> float | int:
    try:
        value = float(text)
    except ValueError:
        raise ConnectorError(f"{where}: {text!r} is not a number") from None
    if not math.isfinite(value) or value < 0 or (positive and value <= 0):
        raise ConnectorError(f"{where}: a number must be finite and not negative")
    return int(value) if value.is_integer() and "." not in text else value


def _day_end(day: str) -> datetime:
    return datetime.combine(date.fromisoformat(day), DAY_END, NEW_YORK).astimezone(UTC)


@dataclass(frozen=True)
class Kind:
    grain: str  # day | minute
    by_date: bool  # a cross-section file (symbol column, adj_* equal raw)

    @property
    def columns(self) -> tuple[str, ...]:
        if self.grain == "day":
            return DAY_BY_DATE_COLUMNS if self.by_date else DAY_COLUMNS
        return MINUTE_BY_DATE_COLUMNS if self.by_date else MINUTE_COLUMNS


def bar_observations(
    content: bytes,
    *,
    path: str,
    retrieved_at: str,
    unfinished: str = "refuse",
    window: tuple[str, str] | None = None,
) -> Iterator[Observation]:
    """Dated rows for one verified bar file (day or minute, per-security or cross-section)."""
    named = parse_file_name(path)
    kind = Kind(named.grain, named.day is not None)
    downloaded = parse_utc(retrieved_at, name="retrieved_at")
    previous: dict[str, str] = {}
    for number, record in _records(content, kind.columns):
        where = f"{path} line {number}"
        stamp = record[kind.columns[0]]
        if kind.grain == "day":
            day = _valid_date(stamp, where)
            event_time, closed = f"{day}T00:00:00Z", _day_end(day)
            session = None
        else:
            try:
                local = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=NEW_YORK)
            except ValueError:
                raise ConnectorError(f"{where}: bad timestamp") from None
            day, session = local.date().isoformat(), record["session"]
            if session not in SESSIONS:
                raise ConnectorError(f"{where}: session must be pre, reg, post or event")
            if session == "event" and local.time() != dtime(0, 0):
                raise ConnectorError(f"{where}: an event marker is stamped 00:00:00")
            event_time = format_utc(local.astimezone(UTC))
            closed = local.astimezone(UTC) + timedelta(minutes=1)
        if named.day is not None and day != named.day:
            raise ConnectorError(f"{where}: row date is not the file's date")
        if kind.by_date:
            symbol = record["symbol"]
            entity = cross_section_entity(symbol)
            order_key = symbol
        else:
            entity = named.lifecycle
            order_key = stamp
        if order_key <= previous.get("key", ""):
            raise ConnectorError(f"{where}: rows are not in ascending order without repeats")
        previous["key"] = order_key
        if window is not None and not (window[0] <= day <= window[1]):
            continue
        _check_row(record, where, kind, session)
        day_end = _day_end(day)
        if session == "event":
            closed = day_end
        if closed > downloaded:
            if unfinished == "drop":
                continue
            raise ConnectorError(f"{where}: the bar had not closed at download (unfinished bar)")
        known = {
            "price": closed,
            "quantity": max(closed, min(downloaded, day_end + SETTLE_QUANTITIES)),
            "event": max(closed, min(downloaded, day_end + SETTLE_EVENTS)),
            "adjusted": downloaded,
        }
        attributes = (("session", session),) if session else ()
        dimension = "1d" if kind.grain == "day" else "1m"
        for column, group in (
            *((c, "price") for c in PRICES),
            *((c, "quantity") for c in QUANTITIES),
            *(((c, "adjusted") for c in ADJUSTED) if not kind.by_date else ()),
            *((c, "event") for c in EVENTS),
        ):
            text = record[column]
            if text == "":
                continue  # blank means "not available"; never written as zero
            if column in ("dividend_type", "split"):
                value: Any = text
            else:
                value = _number(text, where)
            yield Observation(
                entity=entity,
                field=column,
                event_time=event_time,
                value=value,
                dimension=dimension,
                source_known_at=format_utc(known[group]),
                attributes=attributes,
            )


def _check_row(record: Mapping[str, str], where: str, kind: Kind, session: str | None) -> None:
    """The README's section 9 invariants that a parser can check row by row."""
    prices = [record[c] for c in PRICES]
    priced = all(prices)
    if any(prices) and not priced:
        raise ConnectorError(f"{where}: some but not all prices are blank")
    if priced:
        o, h, low, c = (_number(p, where, positive=kind.grain == "day") for p in prices)
        if not (low <= o <= h and low <= c <= h):  # I3
            raise ConnectorError(f"{where}: high/low do not bound open/close")
        if record["volume"] == "":  # I6
            raise ConnectorError(f"{where}: a priced row has no volume")
        adjusted = [record[c] for c in ADJUSTED[:4]]
        if any(adjusted) and not all(adjusted):  # I7
            raise ConnectorError(f"{where}: adjusted prices are partly blank")
    if session == "event" and (priced or record["volume"] != ""):  # I13
        raise ConnectorError(f"{where}: an event marker carries prices or volume")
    for column in ("volume", "transactions", "vwap", *ADJUSTED):
        if record[column] != "":
            _number(record[column], where)  # I5: never negative
    split = record["split"]
    if split and not _SPLIT.match(split):  # I10
        raise ConnectorError(f"{where}: split must be from:to")
    dividend, kind_text = record["dividend"], record["dividend_type"]
    if kind_text and not _DIVIDEND_TYPE.match(kind_text):
        raise ConnectorError(f"{where}: dividend_type is malformed")
    cash_type = bool(kind_text) and kind_text != "ADJ:UNKNOWN"
    if bool(dividend) != cash_type:  # I11 (ADJ:UNKNOWN alone is an availability tag)
        raise ConnectorError(f"{where}: dividend and dividend_type disagree")
    if dividend:
        _number(dividend, where, positive=True)  # I12
