"""Shared rules: trading scope, data class, and the generic ``configured_csv`` bar layout.

The HistoricalData.net layout itself lives in ``hdnet.py``.

Point-in-time rules (no lookahead):

For ``configured_csv`` (a fallback for other vendors' bar CSVs, not HistoricalData.net):

* A bar's ``event_time`` is its **open** instant in UTC; its ``known_at`` is its **close**
  instant (open + interval). A bar is only knowable once it has closed.
* A bar that had not closed when the payload was downloaded is unfinished: its OHLC would
  still change. It is never stored with an earlier ``known_at``; it is refused (archive) or
  dropped (HTTP, configurable to refuse).
"""

from __future__ import annotations

import csv
import io
import math
import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from tessera_control.connector_kit import ConnectorError, Observation
from tessera_control.dated_rows import format_utc, parse_utc
from tessera_control.licensed_labels import is_licensed_label

TRADING_MODULE_ID = "tessera.trading"
MODULE_SCOPE = "trading"
# Purchased or vendor data: never public. Core's DataClass vocabulary has exactly two
# values and ``public`` needs a human declaration with evidence; these wrappers only
# ever declare ``private_derived`` and refuse any attempt to configure ``public``.
DATA_CLASS = "private_derived"
DEFAULT_LICENCE_LABEL = "historicaldata-net-license"
ENTITY_PREFIX = "configured:"  # configured_csv rows; HistoricalData.net uses hdnet.py
_SYMBOL = re.compile(r"^[A-Z0-9][A-Z0-9._-]{0,31}$")
_INTERVAL = re.compile(r"^([1-9][0-9]{0,3})(s|m|h|d)$")
_LABEL = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
MAX_ROWS_PER_PAYLOAD = 5_000_000

Unfinished = Literal["refuse", "drop"]


# -- scope and data class ------------------------------------------------------------------


def trading_scope_problem() -> str | None:
    """Why a historicaldata connector may not run here, or None inside the trading scope.

    The wrappers belong to the Trading platform: they run only on an instance where the
    ``trading`` research module is registered (installed *and* enabled by the owner)."""
    try:
        from tessera_control.trading_plugins import trading_enabled
    except Exception:  # noqa: BLE001 - a broken control plane is out of scope too
        return "the Tessera research module registry is unavailable"
    if not trading_enabled():  # the one registry check, owned by core's plugin hooks
        return (
            "historicaldata connectors run only in the trading platform scope: "
            "the trading module is not enabled on this instance"
        )
    return None


def require_trading_scope() -> None:
    problem = trading_scope_problem()
    if problem is not None:
        raise ConnectorError(problem)


def check_data_class(settings: Mapping[str, Any]) -> None:
    """Fail closed: vendor or purchased data can never be configured as public."""
    declared = settings.get("data_class", DATA_CLASS)
    if declared != DATA_CLASS:
        raise ConnectorError(
            "historicaldata data is licensed vendor data; data_class must be private_derived"
        )


def licence_label_of(settings: Mapping[str, Any]) -> str:
    label = settings.get("licence_label", DEFAULT_LICENCE_LABEL)
    if not isinstance(label, str) or not _LABEL.match(label):
        raise ConnectorError("licence_label must be a lowercase slug")
    # Core's own test, not a local list: any label core treats as not licensed (unlabelled,
    # us-gov-public, public-domain, cc0, synthetic, and any added later) cannot label vendor data.
    if not is_licensed_label(label) or label == "public":
        raise ConnectorError("licence_label must name the vendor licence, not a public one")
    return label


def check_symbol(symbol: str) -> str:
    if not isinstance(symbol, str) or not _SYMBOL.match(symbol):
        raise ConnectorError("symbol must be 1-32 characters of A-Z, 0-9, '.', '_' or '-'")
    return symbol


def interval_seconds(interval: str) -> int:
    match = _INTERVAL.match(interval or "")
    if not match:
        raise ConnectorError("interval must look like 1m, 5m, 1h or 1d")
    return int(match.group(1)) * _UNIT_SECONDS[match.group(2)]


def resolve_timezone(name: str) -> Any:
    if name == "UTC":
        return UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ConnectorError(f"unknown timezone {name!r}") from None


# -- numbers -------------------------------------------------------------------------------


def _price(text: str, where: str) -> float:
    try:
        value = float(text)
    except (TypeError, ValueError):
        raise ConnectorError(f"{where}: a price is not a number") from None
    if not math.isfinite(value) or value <= 0:
        raise ConnectorError(f"{where}: a price must be a positive finite number")
    return value


def _volume(text: str, where: str) -> int | float:
    try:
        value = float(text)
    except (TypeError, ValueError):
        raise ConnectorError(f"{where}: volume is not a number") from None
    if not math.isfinite(value) or value < 0:
        raise ConnectorError(f"{where}: volume must be a non-negative finite number")
    return int(value) if value.is_integer() else value


# -- bars ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Bar:
    opened: datetime  # UTC
    open: float
    high: float
    low: float
    close: float
    volume: int | float | None


def make_bar(opened: datetime, o: str, h: str, low: str, c: str, v: str | None, where: str) -> Bar:
    bar = Bar(
        opened=opened.astimezone(UTC),
        open=_price(o, where),
        high=_price(h, where),
        low=_price(low, where),
        close=_price(c, where),
        volume=None if v in (None, "") else _volume(v, where),
    )
    if bar.high < max(bar.open, bar.close, bar.low) or bar.low > min(bar.open, bar.close):
        raise ConnectorError(f"{where}: high/low do not bound open/close")
    return bar


def bar_observations(
    bars: Iterable[Bar],
    *,
    symbol: str,
    interval: str,
    retrieved_at: str,
    price_side: str,
    unfinished: Unfinished,
    window: tuple[datetime, datetime] | None = None,
) -> Iterator[Observation]:
    """Dated rows for bars: one row per field, ``known_at`` = bar close (never earlier)."""
    step = timedelta(seconds=interval_seconds(interval))
    downloaded = parse_utc(retrieved_at, name="retrieved_at")
    entity = ENTITY_PREFIX + check_symbol(symbol)
    seen: set[datetime] = set()
    attributes = (("price_side", price_side),)
    for bar in bars:
        if bar.opened in seen:
            raise ConnectorError(f"{symbol}: two bars open at {format_utc(bar.opened)}")
        seen.add(bar.opened)
        if window is not None and not (window[0] <= bar.opened < window[1]):
            continue
        closed = bar.opened + step
        if closed > downloaded:
            if unfinished == "drop":
                continue
            raise ConnectorError(
                f"{symbol}: the bar opening {format_utc(bar.opened)} had not closed when it "
                "was downloaded (unfinished bar)"
            )
        event, known = format_utc(bar.opened), format_utc(closed)
        fields: list[tuple[str, Any]] = [
            ("open", bar.open),
            ("high", bar.high),
            ("low", bar.low),
            ("close", bar.close),
        ]
        if bar.volume is not None:
            fields.append(("volume", bar.volume))
        for name, value in fields:
            yield Observation(
                entity=entity,
                field=name,
                event_time=event,
                value=value,
                dimension=interval,
                source_known_at=known,
                attributes=attributes,
            )


# -- configurable (unverified) column-mapped CSV / JSON bars --------------------------------

TimestampFormat = Literal["iso8601", "epoch_s", "epoch_ms", "ascii_ymd_hms"]
COLUMN_NAMES = ("timestamp", "open", "high", "low", "close", "volume")


@dataclass(frozen=True)
class BarLayout:
    """How a configured vendor lays out bars. Nothing here is a verified vendor format."""

    columns: Mapping[str, str]
    timestamp_format: TimestampFormat = "iso8601"
    timezone: str = "UTC"
    timestamp_marks: Literal["open", "close"] = "open"
    delimiter: str = ","

    @classmethod
    def from_settings(cls, settings: Mapping[str, Any]) -> BarLayout:
        columns = settings.get("columns") or {name: name for name in COLUMN_NAMES}
        if not isinstance(columns, Mapping) or not all(
            isinstance(k, str) and isinstance(v, str) and v for k, v in columns.items()
        ):
            raise ConnectorError("columns must map field names to source column names")
        unknown = set(columns) - set(COLUMN_NAMES)
        missing = {"timestamp", "open", "high", "low", "close"} - set(columns)
        if unknown or missing:
            raise ConnectorError("columns must name timestamp, open, high, low, close (+volume)")
        layout = cls(
            columns=dict(columns),
            timestamp_format=settings.get("timestamp_format", "iso8601"),
            timezone=str(settings.get("timezone", "UTC")),
            timestamp_marks=settings.get("timestamp_marks", "open"),
            delimiter=str(settings.get("delimiter", ",")),
        )
        if layout.timestamp_format not in ("iso8601", "epoch_s", "epoch_ms", "ascii_ymd_hms"):
            raise ConnectorError("timestamp_format is not supported")
        if layout.timestamp_marks not in ("open", "close"):
            raise ConnectorError("timestamp_marks must be open or close")
        if layout.delimiter not in (",", ";", "\t", "|"):
            raise ConnectorError("delimiter must be one of , ; tab |")
        resolve_timezone(layout.timezone)
        return layout

    def public(self) -> dict[str, Any]:
        return {
            "columns": dict(sorted(self.columns.items())),
            "delimiter": self.delimiter,
            "timestamp_format": self.timestamp_format,
            "timestamp_marks": self.timestamp_marks,
            "timezone": self.timezone,
        }

    def instant(self, raw: Any, where: str) -> datetime:
        zone = resolve_timezone(self.timezone)
        try:
            if self.timestamp_format == "epoch_s":
                return datetime.fromtimestamp(float(raw), UTC)
            if self.timestamp_format == "epoch_ms":
                return datetime.fromtimestamp(float(raw) / 1000.0, UTC)
            if self.timestamp_format == "ascii_ymd_hms":
                return datetime.strptime(str(raw), "%Y%m%d %H%M%S").replace(tzinfo=zone)
            text = str(raw).replace("Z", "+00:00")
            value = datetime.fromisoformat(text)
        except (TypeError, ValueError, OverflowError, OSError):
            raise ConnectorError(f"{where}: bad timestamp") from None
        return value if value.tzinfo is not None else value.replace(tzinfo=zone)

    def bar(self, record: Mapping[str, Any], step: timedelta, where: str) -> Bar:
        def cell(name: str) -> Any:
            column = self.columns.get(name)
            if column is None:
                return None
            if column not in record:
                raise ConnectorError(f"{where}: missing column {column!r}")
            return record[column]

        stamp = self.instant(cell("timestamp"), where)
        opened = stamp - step if self.timestamp_marks == "close" else stamp
        volume = cell("volume")
        return make_bar(
            opened,
            *(str(cell(name)) for name in ("open", "high", "low", "close")),
            None if volume is None else str(volume),
            where=where,
        )

    def csv_bars(self, content: bytes, step: timedelta) -> Iterator[Bar]:
        try:
            text = content.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ConnectorError("the payload is not UTF-8 text") from None
        reader = csv.DictReader(io.StringIO(text), delimiter=self.delimiter)
        for number, record in enumerate(reader, start=2):
            if number > MAX_ROWS_PER_PAYLOAD:
                raise ConnectorError(f"more than {MAX_ROWS_PER_PAYLOAD} rows in one payload")
            if None in record:
                raise ConnectorError(f"line {number}: more cells than header columns")
            yield self.bar(record, step, f"line {number}")
