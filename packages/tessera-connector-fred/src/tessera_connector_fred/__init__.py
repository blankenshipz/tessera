"""FRED/ALFRED series-vintage connector for the Tessera research connector kit (ADR 0199).

Public data from the Federal Reserve Bank of St. Louis. ALFRED returns, for each observation
date, every value the series has had and the day it became current (``realtime_start``).
Each such vintage is a release of the dated row ``(fred:<series>, value, <date>)`` with a
conservative ``known_at``: the end of the vintage's New York day, or the download time when
that is earlier. ``realtime_end`` (when a value was superseded) is later knowledge and is
never stored.

The API key is a secret: it is a query parameter on the request only, and never part of a
payload reference, a public config, an error or a report. Errors are fixed text. Requests are
spaced at least 0.5 s apart (FRED allows 120 per minute). Network access goes through an
injectable ``httpx.Client`` so tests never touch the network.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from datetime import time as dtime
from typing import Annotated, Any, ClassVar
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from tessera_control.connector_kit import (
    Connector,
    ConnectorError,
    ConnectorLimits,
    FetchContext,
    Observation,
    RawPayload,
)
from tessera_control.dated_rows import format_utc, parse_utc

__all__ = ["FredAlfredConnector", "FredRequest", "vintage_known_at"]

DEFAULT_BASE_URL = "https://api.stlouisfed.org"
MIN_INTERVAL_SECONDS = 0.5  # FRED: 120 requests per minute
PAGE_LIMIT = 100_000  # FRED's maximum observations per request
MAX_SERIES_PER_REQUEST = 50
MAX_PAGES_PER_SERIES = 50
DEFAULT_MAX_BYTES = 64 * 1024 * 1024
EARLIEST_REALTIME = "1776-07-04"
LATEST_REALTIME = "9999-12-31"
NEW_YORK = ZoneInfo("America/New_York")
_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_KEY = re.compile(r"^[a-z0-9]{32}$")
SeriesId = Annotated[str, StringConstraints(pattern=r"^[A-Z0-9][A-Z0-9_.]{0,63}$")]


def vintage_known_at(realtime_start: str, retrieved_at: str) -> str:
    """Conservative ``known_at`` for a vintage day: the next New York midnight in UTC, or the
    download time when that is earlier (the value was demonstrably known once downloaded)."""
    if not _DATE.match(realtime_start or ""):
        raise ConnectorError(f"vintage date {realtime_start!r} is not YYYY-MM-DD")
    day = date.fromisoformat(realtime_start)
    bound = datetime.combine(day + timedelta(days=1), dtime(0, 0), tzinfo=NEW_YORK)
    return format_utc(min(bound.astimezone(UTC), parse_utc(retrieved_at)))


class FredRequest(BaseModel):
    """The public ingest request: series ids, and whether to fetch every vintage (ALFRED)
    or only the current values (FRED). Observation dates come from the ingest window."""

    model_config = ConfigDict(extra="forbid", strict=True)

    series_ids: list[SeriesId] = Field(min_length=1, max_length=MAX_SERIES_PER_REQUEST)
    vintages: bool = True


class FredAlfredConnector(Connector):
    connector_id = "stlouisfed.fred.alfred"
    connector_version = "1"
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
        self._last_request: float | None = None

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
        if vintages:
            public |= {"realtime_start": EARLIEST_REALTIME, "realtime_end": LATEST_REALTIME}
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
            count, rows = document.get("count"), len(document["observations"])
            offset += rows
            if not isinstance(count, int) or rows == 0 or offset >= count:
                return
        raise ConnectorError(f"FRED series {series} has more than {MAX_PAGES_PER_SERIES} pages")

    def _get(self, client: httpx.Client, query: Mapping[str, str]) -> bytes:
        if self._last_request is not None:
            wait = self.min_interval_seconds - (self._monotonic() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._monotonic()
        url = f"{self.base_url}/fred/series/observations"
        try:
            response = client.get(
                url,
                params={**query, "api_key": self._api_key},
                headers={"Accept": "application/json"},
                timeout=self.timeout_seconds,
            )
        except httpx.HTTPError as failure:
            # Fixed text: an httpx error can carry the URL, and the URL carries the key.
            raise ConnectorError(f"FRED request failed: {type(failure).__name__}") from None
        if response.status_code == 429:
            raise ConnectorError("FRED rate limit reached (HTTP 429); slow down and retry later")
        if response.status_code in (400, 401, 403):
            raise ConnectorError(
                f"FRED refused the request (HTTP {response.status_code}): check the series id "
                "and the operator's API key"
            )
        if response.status_code != 200:
            raise ConnectorError(f"FRED returned HTTP {response.status_code}")
        content = response.content
        if len(content) > self.max_bytes:
            raise ConnectorError(f"FRED response is larger than {self.max_bytes} bytes")
        if self._api_key.encode() in content:
            raise ConnectorError("FRED response echoed the API key; refusing to keep it")
        return content

    # -- normalize ---------------------------------------------------------------------

    def normalize(self, payload: RawPayload) -> Iterable[Observation]:
        document = _document(payload.content)
        series = _series_of(payload.reference)
        for row in document["observations"]:
            yield _observation(series, row, payload.retrieved_at)


def _document(content: bytes) -> dict[str, Any]:
    try:
        document = json.loads(content)
    except ValueError:
        raise ConnectorError("FRED payload is not JSON") from None
    if not isinstance(document, dict) or not isinstance(document.get("observations"), list):
        raise ConnectorError("FRED payload has no observations list")
    return document


def _series_of(reference: str) -> str:
    match = re.search(r"[?&]series_id=([A-Z0-9_.]{1,64})(&|$)", reference)
    if not match:
        raise ConnectorError("FRED payload reference names no series")
    return match.group(1)


def _observation(series: str, row: Any, retrieved_at: str) -> Observation:
    if not isinstance(row, dict):
        raise ConnectorError(f"a FRED observation for {series} is not an object")
    day, vintage, value = row.get("date"), row.get("realtime_start"), row.get("value")
    if not _DATE.match(str(day or "")) or not _DATE.match(str(vintage or "")):
        raise ConnectorError(f"a FRED observation for {series} has a bad date")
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
        entity=f"fred:{series}",
        field="value",
        event_time=f"{day}T00:00:00Z",
        value=number,
        source_known_at=vintage_known_at(str(vintage), retrieved_at),
        attributes=(("vintage", str(vintage)),),
    )
