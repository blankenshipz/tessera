"""Offline ingest of a downloaded HistoricalData.net library (or a configured bar CSV).

The owner keeps the purchased library under an operator-only ``local_root`` (private
deployment storage, never the public repo)::

    local_root/symbols.csv
    local_root/day_by_symbol/manifest.json, {SYMBOL}_day.csv, {SYMBOL}_day_delisted_{date}.csv
    local_root/day_by_date/manifest.json or last-21-days_manifest.json, {date}_day.csv
    local_root/minute_by_symbol/manifest.json, {SYMBOL}_minute[...].csv

An agent proposes an ingest naming files by relative path. Before any row is parsed, each
data file is checked against the manifest that lists it (its own directory's
``manifest.json`` / ``last-21-days_manifest.json``, else the nearest parent's): an unlisted
file, a size mismatch or a SHA-256 mismatch halts the ingest with no rows. The manifest is
kept in raw custody too, and its missing-day, event-only-day, delisting and correction
metadata become dated rows.

A daily file holding a priced row on a day that is not a U.S. exchange session
(``sessions.py``), or past the end of that calendar, halts the ingest with no rows, whatever
the window. Unpriced (event-only) daily rows, minute bars and ``configured_csv`` are not
checked. The HTTP connector does not apply this rule.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Iterator, Mapping
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal
from urllib.parse import parse_qs, urlencode

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from tessera_control.connector_kit import (
    Connector,
    ConnectorError,
    ConnectorLimits,
    FetchContext,
    Observation,
    RawPayload,
)

from . import _common
from ._common import (
    DATA_CLASS,
    DEFAULT_LICENCE_LABEL,
    MODULE_SCOPE,
    BarLayout,
    check_data_class,
    interval_seconds,
    licence_label_of,
    require_trading_scope,
)
from .hdnet import (
    COVERAGE_START,
    DAILY_MANIFEST,
    PRICES,
    Kind,
    Manifest,
    _records,
    bar_observations,
    manifest_observations,
    parse_file_name,
    parse_manifest,
    symbols_observations,
)
from .sessions import CalendarRangeError, is_session

REFERENCE_SCHEME = "historicaldata-archive:"
DEFAULT_MAX_FILE_BYTES = 1024 * 1024 * 1024
_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


def _relative(path: str) -> str:
    if any(part in ("", ".", "..") for part in path.split("/")):
        raise ValueError("a relative path without '.', '..' or empty segments is required")
    return path


RelPath = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9_-][A-Za-z0-9._/-]{0,511}$"),
    AfterValidator(_relative),
]
Symbol = Annotated[str, StringConstraints(pattern=r"^[A-Z0-9][A-Z0-9._-]{0,31}$")]
Interval = Annotated[str, StringConstraints(pattern=r"^[1-9][0-9]{0,3}(s|m|h|d)$")]


class ArchiveRequest(BaseModel):
    """What an agent may propose: files under the operator's root, and their format."""

    model_config = ConfigDict(extra="forbid", strict=True)

    paths: list[RelPath] = Field(min_length=1, max_length=2000)
    format: Literal["historicaldata_net", "configured_csv"] = "historicaldata_net"
    # Only for configured_csv (a fallback for other vendors' bar files).
    symbol: Symbol | None = None
    interval: Interval | None = None


class HistoricalDataArchiveConnector(Connector):
    connector_id = "trading.historicaldata.archive"
    # 3: per-security bars on the opaque lifecycle entity (historicaldata.net:lc:<hash>)
    # with lifecycle.* rows; dividend_type accepts ADJ:SPIN:n:d.
    # 4: daily per-security files also write a delivery row; a split with a zero side, a zero
    # adjusted price and a priced daily row on a non-session day are refused.
    connector_version = "4"
    licence_label = DEFAULT_LICENCE_LABEL
    known_at_basis = "source"
    request_model = ArchiveRequest
    secret_names: ClassVar[tuple[str, ...]] = ()
    limits = ConnectorLimits(max_runs_per_day=24, max_window_days=36600, cost_cents_per_run=0)
    module_scope: ClassVar[str] = MODULE_SCOPE
    data_class: ClassVar[str] = DATA_CLASS
    # The first day the vendor covers; the parser refuses an earlier row.
    coverage_start: ClassVar[str] = COVERAGE_START

    @classmethod
    def from_operator(cls, settings: Mapping[str, Any], secrets: Mapping[str, str]):
        require_trading_scope()
        if "local_root" not in settings:
            raise ConnectorError("the operator must set local_root for archive ingests")
        return cls(
            local_root=str(settings["local_root"]),
            settings=settings,
            max_file_bytes=int(settings.get("max_file_bytes", DEFAULT_MAX_FILE_BYTES)),
        )

    def __init__(
        self,
        *,
        local_root: str | os.PathLike[str],
        settings: Mapping[str, Any] | None = None,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    ):
        settings = dict(settings or {})
        check_data_class(settings)
        root = Path(local_root)
        if not root.is_absolute() or not root.is_dir() or root.is_symlink():
            raise ConnectorError("local_root must be an existing absolute directory")
        self._root = root.resolve()
        self.licence_label = licence_label_of(settings)
        self.max_file_bytes = max_file_bytes
        self._layout = BarLayout.from_settings(settings) if settings.get("columns") else None
        self._manifests: dict[str, Manifest | None] = {}

    def __repr__(self) -> str:
        return "HistoricalDataArchiveConnector()"

    def public_config(self) -> Mapping[str, Any]:
        # local_root names the deployment's private disk: never in provenance.
        return {
            "data_class": DATA_CLASS,
            "layout": None if self._layout is None else self._layout.public(),
            "max_file_bytes": self.max_file_bytes,
            "module_scope": MODULE_SCOPE,
            "source": "historicaldata.net",
        }

    # -- fetch -------------------------------------------------------------------------

    def fetch(self, request: Mapping[str, Any], context: FetchContext) -> Iterable[RawPayload]:
        try:
            parsed = ArchiveRequest.model_validate(
                {k: v for k, v in request.items() if k != "window"}
            )
        except ValueError:
            raise ConnectorError("the archive request is invalid") from None
        query: dict[str, str] = {}
        window = request.get("window") or {}
        if window:
            start, end = str(window.get("start", "")), str(window.get("end", ""))
            if not (_is_date(start) and _is_date(end)) or start > end:
                raise ConnectorError("the window must be two YYYY-MM-DD dates, start <= end")
            query |= {"start": start, "end": end}
        self._manifests = {}
        if parsed.format == "configured_csv":
            yield from self._configured(parsed, query, context)
            return
        sent: set[str] = set()
        for path in dict.fromkeys(parsed.paths):
            if path.rsplit("/", 1)[-1].endswith("manifest.json"):
                manifest_content = self._read(path)
                parse_manifest(manifest_content, path)
                if path not in sent:
                    sent.add(path)
                    yield self._payload(path, manifest_content, "manifest", query, context)
                continue
            content = self._read(path)
            if path == "symbols.csv":
                listed = self._listing(path)
                if listed is not None:
                    listed[0].verify(path, content)
                kind = "symbols" if listed is not None else "symbols-unlisted"
                yield self._payload(path, content, kind, query, context)
                continue
            parse_file_name(path)  # refuse anything that is not a delivery file name
            listing = self._listing(path)
            if listing is None:
                raise ConnectorError(f"{path}: no manifest under local_root lists it")
            manifest, manifest_path, manifest_content = listing
            manifest.verify(path, content)  # size + SHA-256, before any parsing
            if manifest_path not in sent:
                sent.add(manifest_path)
                yield self._payload(manifest_path, manifest_content, "manifest", query, context)
            yield self._payload(path, content, "bars", query, context)

    def _payload(self, path, content, kind, query, context) -> RawPayload:
        described = urlencode(sorted({**query, "kind": kind}.items()))
        return RawPayload(
            reference=f"{REFERENCE_SCHEME}{path}?{described}",
            content=content,
            retrieved_at=context.now(),
            media_type="application/json" if kind == "manifest" else "text/csv",
        )

    def _listing(self, path: str) -> tuple[Manifest, str, bytes] | None:
        """The nearest manifest that lists ``path``: its own directory first, then parents."""
        parts = path.split("/")[:-1]
        candidates: list[str] = []
        for depth in range(len(parts), -1, -1):
            folder = "/".join(parts[:depth])
            prefix = f"{folder}/" if folder else ""
            candidates.append(f"{prefix}manifest.json")
            if folder == "day_by_date":
                candidates.append(DAILY_MANIFEST)
        for candidate in candidates:
            if candidate not in self._manifests:
                target = self._root / candidate
                if not target.exists():
                    self._manifests[candidate] = None
                    continue
                self._manifests[candidate] = parse_manifest(self._read(candidate), candidate)
            manifest = self._manifests[candidate]
            if manifest is not None and manifest.entry_for(path) is not None:
                return manifest, candidate, self._read(candidate)
        return None

    def _read(self, relative: str) -> bytes:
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
        if path.stat().st_size > self.max_file_bytes:
            raise ConnectorError(f"{relative}: larger than {self.max_file_bytes} bytes")
        return path.read_bytes()

    def _configured(self, parsed, query, context) -> Iterator[RawPayload]:
        if self._layout is None:
            raise ConnectorError("configured_csv needs operator column settings")
        if parsed.interval is None or parsed.symbol is None:
            raise ConnectorError("configured_csv needs a symbol and an interval")
        query = query | {"symbol": parsed.symbol, "interval": parsed.interval}
        for path in parsed.paths:
            yield self._payload(path, self._read(path), "configured", query, context)

    # -- normalize ---------------------------------------------------------------------

    def normalize(self, payload: RawPayload) -> Iterable[Observation]:
        if not payload.reference.startswith(REFERENCE_SCHEME) or "?" not in payload.reference:
            raise ConnectorError("not a historicaldata archive payload")
        path, _, raw_query = payload.reference[len(REFERENCE_SCHEME) :].partition("?")
        query = {k: v[0] for k, v in parse_qs(raw_query).items()}
        kind = query.get("kind")
        window = (query["start"], query["end"]) if "start" in query else None
        if kind == "manifest":
            yield from manifest_observations(
                parse_manifest(payload.content, path), payload.retrieved_at
            )
        elif kind in ("symbols", "symbols-unlisted"):
            yield from symbols_observations(payload.content, payload.retrieved_at)
        elif kind == "bars":
            _refuse_priced_non_sessions(payload.content, path)
            yield from bar_observations(
                payload.content,
                path=path,
                retrieved_at=payload.retrieved_at,
                unfinished="refuse",
                window=window,
            )
        elif kind == "configured" and self._layout is not None:
            interval = query.get("interval", "")
            step = timedelta(seconds=interval_seconds(interval))
            utc_window = None
            if window is not None:
                first = datetime.combine(date.fromisoformat(window[0]), datetime.min.time(), UTC)
                last = datetime.combine(date.fromisoformat(window[1]), datetime.min.time(), UTC)
                utc_window = (first, last + timedelta(days=1))
            yield from _common.bar_observations(
                self._layout.csv_bars(payload.content, step),
                symbol=query.get("symbol", ""),
                interval=interval,
                retrieved_at=payload.retrieved_at,
                price_side=str(query.get("price_side", "trade")),
                unfinished="refuse",
                window=utc_window,
            )
        else:
            raise ConnectorError("unknown archive payload kind")


def _refuse_priced_non_sessions(content: bytes, path: str) -> None:
    """Halt on a daily row with all four prices on a day the exchanges held no session.

    The whole file is checked before any row is yielded, whatever the window: such a row
    means the file's dates cannot be trusted. A malformed date, and a day before
    ``COVERAGE_START``, are left to ``bar_observations``, which refuses both itself."""
    named = parse_file_name(path)
    if named.grain != "day":
        return
    for number, record in _records(content, Kind("day", named.day is not None).columns):
        day = record["date"]
        if not all(record[c] for c in PRICES) or not _is_date(day) or day < COVERAGE_START:
            continue
        try:
            session = is_session(day)
        except CalendarRangeError as error:
            raise ConnectorError(f"{path} line {number}: {error}; refusing it") from None
        except ValueError:
            continue
        if not session:
            raise ConnectorError(
                f"{path} line {number}: a priced daily row on {day}, not an exchange session"
            )


def _is_date(text: str) -> bool:
    return bool(_DATE.match(text))
