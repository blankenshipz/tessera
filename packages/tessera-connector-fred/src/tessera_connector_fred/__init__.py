"""FRED/ALFRED series-vintage connector for the Tessera research connector kit (ADR 0199).

Public data from the Federal Reserve Bank of St. Louis. ALFRED returns, for each observation
date, every value the series has had and the day it became current (``realtime_start``).
Each such vintage is a release of the dated row ``(fred:<series>, value, <date>)`` with a
conservative ``known_at``: the end of the vintage's US Central (St. Louis) day, or the download
time when that is earlier. ``realtime_end`` (when a value was superseded) is later knowledge
and is never stored. A vintage dated at the real-time origin (``1776-07-04``) or after the
download date is implausible and halts the ingest.

ALFRED refuses a query spanning more than 2,000 vintage dates. With ``vintages=True`` the
connector first reads ``fred/series/vintagedates`` and, for a longer history, requests the
observations in real-time windows of at most 1,900 vintage dates; each response is its own
payload. Consecutive windows share one boundary vintage date, and rows dated at a later
window's first real-time day are dropped from that window (ALFRED clips earlier vintages to
the requested start; the previous window holds them with their true dates).

The API key is a secret: it is a query parameter on the request only, and never part of a
payload reference, a public config, an error, a report or a log line (``httpx``/``httpcore``
records are redacted while a request runs). Errors are fixed text. Requests are spaced at
least 0.5 s apart across the process (FRED allows 120 per minute). A transport error or HTTP
408, 429 or 5xx is retried a few times with backoff, honouring ``Retry-After``. Network access
goes through an injectable ``httpx.Client`` so tests never touch the network.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from typing import Annotated, Any, ClassVar
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from tessera_control.connector_kit import (
    VENDOR_RETRY,
    CappedResponse,
    Connector,
    ConnectorError,
    ConnectorLimits,
    FetchContext,
    Observation,
    RawPayload,
    ResponseTooLarge,
    limiter_for,
    redacted_http_logs,
    send_capped,
    send_with_retry,
)
from tessera_control.dated_rows import MAX_KEY_TEXT, format_utc, parse_utc

__all__ = ["FredAlfredConnector", "FredRequest", "vintage_known_at", "vintage_windows"]

DEFAULT_BASE_URL = "https://api.stlouisfed.org"
MIN_INTERVAL_SECONDS = 0.5  # FRED: 120 requests per minute
PAGE_LIMIT = 100_000  # FRED's maximum observations per request
MAX_SERIES_PER_REQUEST = 50
MAX_PAGES_PER_SERIES = 50
VINTAGE_DATES_LIMIT = 10_000  # FRED's maximum vintage dates per vintagedates request
MAX_VINTAGE_PAGES = 20
VINTAGE_WINDOW = 1_900  # ALFRED refuses more than 2,000 vintage dates per JSON query
DEFAULT_MAX_BYTES = 64 * 1024 * 1024
EARLIEST_REALTIME = "1776-07-04"
LATEST_REALTIME = "9999-12-31"
CHICAGO = ZoneInfo("America/Chicago")  # the St. Louis Fed's real-time dates are US Central
_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_KEY = re.compile(r"^[a-z0-9]{32}$")
ENTITY_PREFIX = "fred:"
# The entity is the prefix and the id, so an id can never outgrow a dated-row key.
MAX_SERIES_CHARS = min(64, MAX_KEY_TEXT - len(ENTITY_PREFIX))
SeriesId = Annotated[
    str, StringConstraints(pattern=rf"^[A-Z0-9][A-Z0-9_.]{{0,{MAX_SERIES_CHARS - 1}}}$")
]


def vintage_known_at(realtime_start: str, retrieved_at: str) -> str:
    """Conservative ``known_at`` for a vintage day: the next US Central (Chicago) midnight in
    UTC, or the download time when that is earlier (the value was demonstrably known once
    downloaded). Chicago's midnight is never earlier than New York's, so the bound is safe
    whichever of the two zones FRED uses."""
    if not _DATE.match(realtime_start or ""):
        raise ConnectorError(f"vintage date {realtime_start!r} is not YYYY-MM-DD")
    day = date.fromisoformat(realtime_start)
    bound = datetime.combine(day + timedelta(days=1), dtime(0, 0), tzinfo=CHICAGO)
    return format_utc(min(bound.astimezone(UTC), parse_utc(retrieved_at)))


def vintage_windows(vintage_dates: list[str]) -> list[tuple[str, str]]:
    """Real-time ``(start, end)`` windows that each span at most ``VINTAGE_WINDOW + 1``
    vintage dates and together cover ``EARLIEST_REALTIME..LATEST_REALTIME``.

    One window (the whole range) when the history is short enough. Otherwise window ``k > 0``
    starts on the last vintage date of window ``k - 1``; the first starts at the real-time
    origin and the last ends at ``LATEST_REALTIME``, so vintages published after the
    vintage-date read still land in the last window."""
    dates = sorted(set(vintage_dates))
    if len(dates) <= VINTAGE_WINDOW:
        return [(EARLIEST_REALTIME, LATEST_REALTIME)]
    windows: list[tuple[str, str]] = []
    for first in range(0, len(dates), VINTAGE_WINDOW):
        last = first + VINTAGE_WINDOW - 1
        start = EARLIEST_REALTIME if first == 0 else dates[first - 1]
        end = LATEST_REALTIME if last >= len(dates) - 1 else dates[last]
        windows.append((start, end))
        if end == LATEST_REALTIME:
            break
    return windows


class FredRequest(BaseModel):
    """The public ingest request: series ids, and whether to fetch every vintage (ALFRED)
    or only the current values (FRED). Observation dates come from the ingest window."""

    model_config = ConfigDict(extra="forbid", strict=True)

    series_ids: list[SeriesId] = Field(min_length=1, max_length=MAX_SERIES_PER_REQUEST)
    vintages: bool = True


class FredAlfredConnector(Connector):
    connector_id = "stlouisfed.fred.alfred"
    # 2: vintage days end at the US Central midnight (was New York); vintage windows of at
    # most 1,900 dates; implausible vintage dates halt.
    connector_version = "2"
    licence_label = "fred-terms-per-series"
    known_at_basis = "source"
    request_model = FredRequest
    secret_names: ClassVar[tuple[str, ...]] = ("api_key",)
    limits = ConnectorLimits(max_runs_per_day=8, max_window_days=36600, cost_cents_per_run=0)

    @classmethod
    def from_operator(cls, settings: Mapping[str, Any], secrets: Mapping[str, str]):
        options: dict[str, Any] = {}
        if "base_url" in settings:
            options["base_url"] = str(settings["base_url"])
        if "min_interval_seconds" in settings:
            options["min_interval_seconds"] = float(settings["min_interval_seconds"])
        return cls(api_key=secrets.get("api_key", ""), **options)

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        min_interval_seconds: float = MIN_INTERVAL_SECONDS,
        timeout_seconds: float = 30.0,
        max_bytes: int = DEFAULT_MAX_BYTES,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        if not _KEY.match(api_key or ""):
            raise ConnectorError("the FRED API key is missing or malformed (32 lowercase hex)")
        if min_interval_seconds < MIN_INTERVAL_SECONDS:
            raise ConnectorError("FRED allows at most 120 requests per minute")
        if not base_url.startswith("https://"):
            raise ConnectorError("base_url must be https")
        self._api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.min_interval_seconds = float(min_interval_seconds)
        self.timeout_seconds = float(timeout_seconds)
        self.max_bytes = int(max_bytes)
        self._client = client
        self._sleep = sleep
        self._monotonic = monotonic
        self._limiter = limiter_for(sleep, monotonic)
        self.vendor_responses = 0

    def __repr__(self) -> str:  # never show the key
        return f"FredAlfredConnector(base_url={self.base_url!r})"

    def public_config(self) -> Mapping[str, Any]:
        return {
            "base_url": self.base_url,
            "endpoint": "fred/series/observations",
            "min_interval_seconds": self.min_interval_seconds,
        }

    # -- fetch -------------------------------------------------------------------------

    def fetch(self, request: Mapping[str, Any], context: FetchContext) -> Iterable[RawPayload]:
        try:
            parsed = FredRequest.model_validate({k: v for k, v in request.items() if k != "window"})
        except ValueError:
            raise ConnectorError("the FRED request is invalid") from None
        window = request.get("window") or {}
        start, end = window.get("start"), window.get("end")
        if not (_DATE.match(str(start or "")) and _DATE.match(str(end or ""))):
            raise ConnectorError("a FRED ingest needs a window (observation dates)")
        client = self._client or httpx.Client(timeout=self.timeout_seconds)
        try:
            for series in parsed.series_ids:
                yield from self._series(client, series, start, end, parsed.vintages, context)
        finally:
            if self._client is None:
                client.close()

    def _series(self, client, series, start, end, vintages, context) -> Iterable[RawPayload]:
        public = {
            "series_id": series,
            "file_type": "json",
            "observation_start": start,
            "observation_end": end,
            "sort_order": "asc",
            "limit": str(PAGE_LIMIT),
        }
        if not vintages:
            yield from self._pages(client, series, public, context)
            return
        for realtime_start, realtime_end in vintage_windows(self._vintage_dates(client, series)):
            window = public | {"realtime_start": realtime_start, "realtime_end": realtime_end}
            yield from self._pages(client, series, window, context)

    def _pages(self, client, series, public, context) -> Iterable[RawPayload]:
        offset = 0
        for _page in range(MAX_PAGES_PER_SERIES):
            query = public | {"offset": str(offset)}
            reference = f"{self.base_url}/fred/series/observations?{urlencode(query)}"
            content = self._get(client, query)
            yield RawPayload(
                reference=reference,  # no api_key: the reference is public provenance
                content=content,
                retrieved_at=context.now(),
                media_type="application/json",
            )
            document = _document(content)
            count = _count(document, f"observations for {series}")
            rows = len(document["observations"])
            offset += rows
            if rows == 0 or offset >= count:
                return
        raise ConnectorError(f"FRED series {series} has more than {MAX_PAGES_PER_SERIES} pages")

    def _vintage_dates(self, client: httpx.Client, series: str) -> list[str]:
        """Every ALFRED vintage date of ``series`` (paged ``fred/series/vintagedates``)."""
        dates: list[str] = []
        for _page in range(MAX_VINTAGE_PAGES):
            query = {
                "series_id": series,
                "file_type": "json",
                "realtime_start": EARLIEST_REALTIME,
                "realtime_end": LATEST_REALTIME,
                "sort_order": "asc",
                "limit": str(VINTAGE_DATES_LIMIT),
                "offset": str(len(dates)),
            }
            content = self._get(client, query, endpoint="fred/series/vintagedates")
            try:
                document = json.loads(content)
            except ValueError:
                raise ConnectorError("FRED vintage dates are not JSON") from None
            page = document.get("vintage_dates") if isinstance(document, dict) else None
            if not isinstance(page, list) or not all(
                isinstance(d, str) and _DATE.match(d) for d in page
            ):
                raise ConnectorError(f"FRED vintage dates for {series} are malformed")
            dates.extend(page)
            count = _count(document, f"vintage dates for {series}")
            if not page or len(dates) >= count:
                return dates
        raise ConnectorError(
            f"FRED series {series} has more than {MAX_VINTAGE_PAGES * VINTAGE_DATES_LIMIT} "
            "vintage dates"
        )

    def _count_response(self) -> None:
        self.vendor_responses += 1

    def _send(self, client: httpx.Client, url: str, query: Mapping[str, str]) -> CappedResponse:
        # httpx logs each request URL, and the URL carries the key: redact it there.
        with redacted_http_logs((self._api_key,)):
            return send_capped(
                client,
                "GET",
                url,
                max_bytes=self.max_bytes,
                params={**query, "api_key": self._api_key},
                headers={"Accept": "application/json"},
                timeout=self.timeout_seconds,
            )

    def _get(
        self,
        client: httpx.Client,
        query: Mapping[str, str],
        *,
        endpoint: str = "fred/series/observations",
    ) -> bytes:
        url = f"{self.base_url}/{endpoint}"
        try:
            response = send_with_retry(
                lambda: self._send(client, url, query),
                host=urlsplit(self.base_url).netloc,
                limiter=self._limiter,
                min_interval_seconds=self.min_interval_seconds,
                policy=VENDOR_RETRY,
                on_response=self._count_response,
                sleep=self._sleep,
            )
        except httpx.HTTPError as failure:
            # Fixed text: an httpx error can carry the URL, and the URL carries the key.
            raise ConnectorError(f"FRED request failed: {type(failure).__name__}") from None
        if response.status_code == 429:
            raise ConnectorError("FRED rate limit reached (HTTP 429); slow down and retry later")
        if response.status_code == 400 and endpoint == "fred/series/observations":
            window = (query.get("realtime_start"), query.get("realtime_end"))
            if window[0] is not None and window != (EARLIEST_REALTIME, LATEST_REALTIME):
                # A split real-time window: the vintage-date read (same key and series)
                # succeeded, so the window is the likely cause.
                raise ConnectorError(
                    "FRED refused the request (HTTP 400): ALFRED allows at most 2,000 "
                    "vintage dates per query; check the series id and the real-time window"
                )
            if window[0] is not None:
                raise ConnectorError(
                    "FRED refused the request (HTTP 400): check the series id, the "
                    "operator's API key and ALFRED's limit of 2,000 vintage dates per query"
                )
        if response.status_code in (400, 401, 403):
            raise ConnectorError(
                f"FRED refused the request (HTTP {response.status_code}): check the series id "
                "and the operator's API key"
            )
        if response.status_code != 200:
            raise ConnectorError(f"FRED returned HTTP {response.status_code}")
        try:
            content = response.content
        except ResponseTooLarge:
            raise ConnectorError(f"FRED response is larger than {self.max_bytes} bytes") from None
        if self._api_key.encode() in content:
            raise ConnectorError("FRED response echoed the API key; refusing to keep it")
        return content

    # -- normalize ---------------------------------------------------------------------

    def normalize(self, payload: RawPayload) -> Iterable[Observation]:
        document = _document(payload.content)
        series = _series_of(payload.reference)
        window_start = _window_start_of(payload.reference)
        for row in document["observations"]:
            if (
                window_start is not None
                and isinstance(row, dict)
                and row.get("realtime_start") == window_start
            ):
                # A later window: ALFRED clips earlier vintages to the requested start, and
                # the previous window (which ends on this date) holds them with true dates.
                continue
            yield _observation(series, row, payload.retrieved_at)


def _document(content: bytes) -> dict[str, Any]:
    try:
        document = json.loads(content)
    except ValueError:
        raise ConnectorError("FRED payload is not JSON") from None
    if not isinstance(document, dict) or not isinstance(document.get("observations"), list):
        raise ConnectorError("FRED payload has no observations list")
    return document


def _count(document: Mapping[str, Any], what: str) -> int:
    """How many items FRED says there are. Without it a first page could pass for all of them,
    so a missing or malformed count halts instead of ending the paging."""
    count = document.get("count")
    if type(count) is not int or count < 0:  # a bool is not a count
        raise ConnectorError(
            f"FRED {what} have a missing or invalid count; refusing to guess whether more "
            "pages follow"
        )
    return count


def _series_of(reference: str) -> str:
    match = re.search(rf"[?&]series_id=([A-Z0-9_.]{{1,{MAX_SERIES_CHARS}}})(&|$)", reference)
    if not match:
        raise ConnectorError("FRED payload reference names no series")
    return match.group(1)


def _window_start_of(reference: str) -> str | None:
    """The requested ``realtime_start`` of a later vintage window, else ``None``."""
    values = parse_qs(urlsplit(reference).query).get("realtime_start")
    if not values or values[0] == EARLIEST_REALTIME:
        return None
    if not _DATE.match(values[0]):
        raise ConnectorError("FRED payload reference has a bad realtime_start")
    return values[0]


def _download_day(retrieved_at: str) -> str:
    """The latest calendar date, in US Central time or UTC, at the download time."""
    retrieved = parse_utc(retrieved_at)
    return max(retrieved.astimezone(CHICAGO).date(), retrieved.astimezone(UTC).date()).isoformat()


def _observation(series: str, row: Any, retrieved_at: str) -> Observation:
    if not isinstance(row, dict):
        raise ConnectorError(f"a FRED observation for {series} is not an object")
    day, vintage, value = row.get("date"), row.get("realtime_start"), row.get("value")
    if not _DATE.match(str(day or "")) or not _DATE.match(str(vintage or "")):
        raise ConnectorError(f"a FRED observation for {series} has a bad date")
    if vintage == EARLIEST_REALTIME:
        raise ConnectorError(
            f"a FRED observation for {series} has the real-time origin {EARLIEST_REALTIME} as "
            "its vintage date; refusing to store it as known since then"
        )
    if str(vintage) > _download_day(retrieved_at):
        raise ConnectorError(
            f"a FRED observation for {series} has a vintage date after the download date"
        )
    if not isinstance(value, str):
        raise ConnectorError(f"a FRED observation for {series} has a non-text value")
    if value == ".":
        number = None  # FRED's missing value; a later vintage may fill it
    else:
        try:
            number = float(value)
        except ValueError:
            raise ConnectorError(f"a FRED observation for {series} is not a number") from None
    return Observation(
        entity=f"{ENTITY_PREFIX}{series}",
        field="value",
        event_time=f"{day}T00:00:00Z",
        value=number,
        source_known_at=vintage_known_at(str(vintage), retrieved_at),
        attributes=(("vintage", str(vintage)),),
    )
