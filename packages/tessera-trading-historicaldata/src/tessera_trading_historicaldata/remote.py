"""Subscription sync for HistoricalData.net: manifest first, then checksum-verified files.

Verified (product README, FAQ, terms and API page, Nov 27, 2026):

* Paid files are delivered through the purchase's **download link** (no API key; the public
  coverage API at ``/api/*`` is metadata only and cannot fetch paid files). Download links
  and access credentials may only be shared with covered users (licence section 3).
* Subscribers fetch ``day_by_date/last-21-days_manifest.json``; each collection has its own
  ``manifest.json`` listing ``name``, ``bytes``, ``sha256`` (plus ``delisted``,
  ``trading_days_missing``, ``corrections``). Files can be corrected: follow the current
  manifest and its checksums, not file names.

Not published (so configurable, default unverified): how a collection path joins onto a
download link. ``file_url_template`` defaults to ``{link}/{path}``; ``{link_path}`` and
``{link_query}`` are available for signed links with a query string. The supplied
``update.py`` that ships with a purchase is the authority; set the template from it.

Secrets: the download link is a bearer capability, so it is a ``credential-ref:`` secret
(``download_link``) exactly like a key. It is never written into a payload reference, a
journal, a report, an error, a log line (``httpx``/``httpcore`` records are redacted while a
request runs, in the raw form and in the normalised, percent-encoded form httpx prints),
``repr`` or ``public_config``; references use the logical ``historicaldata.net:<path>``. A
link whose capability path and query are both shorter than 8 characters is refused: a
fragment that short cannot be redacted safely. An optional header secret (``api_key`` +
``auth_header``) is supported for operators whose delivery needs one; it is not documented by
the vendor.
Requests are spaced, retried with backoff on 408/429/5xx/transport errors (both forms of
``Retry-After`` are honoured, up to 60 s), and every file is
verified against the manifest (size + SHA-256) before it is yielded.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Annotated, Any, ClassVar, Literal
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from tessera_control.connector_kit import (
    RETRY_AFTER_CAP_SECONDS,
    CappedResponse,
    Connector,
    ConnectorError,
    ConnectorLimits,
    FetchContext,
    Observation,
    RawPayload,
    ResponseTooLarge,
    RetryPolicy,
    limiter_for,
    redacted_http_logs,
    send_capped,
    send_with_retry,
)

from ._common import (
    DATA_CLASS,
    DEFAULT_LICENCE_LABEL,
    MODULE_SCOPE,
    check_data_class,
    licence_label_of,
    require_trading_scope,
)
from .hdnet import (
    COVERAGE_START,
    DAILY_MANIFEST,
    Manifest,
    bar_observations,
    manifest_observations,
    parse_file_name,
    parse_manifest,
    symbols_observations,
)

REFERENCE_SCHEME = "historicaldata.net:"
Symbol = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,31}$")]
_DATE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_HEADER = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,63}$")
_TEMPLATE_FIELDS = {"link", "link_path", "link_query", "path"}
MIN_INTERVAL_FLOOR = 0.25
MAX_RETRIES_CAP = 5
DEFAULT_MAX_BYTES = 1024 * 1024 * 1024
MIN_SECRET_CHARS = 8  # shorter text cannot be redacted without hiding ordinary log text
# Rendered in place of {path} to learn how httpx prints the link around a file path.
_PATH_PROBE = "tesseraPathProbe0"
Collection = Literal["day_by_date", "day_by_symbol", "minute_by_symbol"]


class SyncRequest(BaseModel):
    """What an agent may propose. Dates come from the ingest window."""

    model_config = ConfigDict(extra="forbid", strict=True)

    collection: Collection = "day_by_date"
    # Per-security collections: which symbols. Every lifecycle of a symbol (listed and each
    # delisted one) is fetched as its own file and kept as its own entity.
    symbols: list[Symbol] = Field(default_factory=list, max_length=200)
    include_symbols_csv: bool = False


def manifest_path(collection: str) -> str:
    return DAILY_MANIFEST if collection == "day_by_date" else f"{collection}/manifest.json"


class HistoricalDataHttpConnector(Connector):
    connector_id = "trading.historicaldata.http"
    # 3: per-security bars on the opaque lifecycle entity (historicaldata.net:lc:<hash>)
    # with lifecycle.* rows; dividend_type accepts ADJ:SPIN:n:d; redacted HTTP logs.
    # 4: daily per-security files also write a delivery row; a split with a zero side and a zero
    # adjusted price are refused.
    connector_version = "4"
    licence_label = DEFAULT_LICENCE_LABEL
    known_at_basis = "source"
    request_model = SyncRequest
    secret_names: ClassVar[tuple[str, ...]] = ("download_link", "api_key")
    # Subscription data is paid; the operator config must declare the real per-run cost.
    # Core's default daily_cost_cents_max (0) refuses runs until the owner allows spend.
    limits = ConnectorLimits(max_runs_per_day=4, max_window_days=3660, cost_cents_per_run=1)
    module_scope: ClassVar[str] = MODULE_SCOPE
    data_class: ClassVar[str] = DATA_CLASS
    # The first day the vendor covers; the parser refuses an earlier row.
    coverage_start: ClassVar[str] = COVERAGE_START

    @classmethod
    def from_operator(cls, settings: Mapping[str, Any], secrets: Mapping[str, str]):
        require_trading_scope()
        options = {
            name: settings[name]
            for name in (
                "file_url_template",
                "auth_header",
                "min_interval_seconds",
                "max_retries",
                "max_files",
                "unfinished_bars",
            )
            if name in settings
        }
        return cls(
            download_link=secrets.get("download_link", ""),
            api_key=secrets.get("api_key", ""),
            settings=settings,
            **options,
        )

    def __init__(
        self,
        *,
        download_link: str,
        api_key: str = "",
        settings: Mapping[str, Any] | None = None,
        file_url_template: str = "{link}/{path}",
        auth_header: str = "Authorization",
        min_interval_seconds: float = 1.0,
        max_retries: int = 3,
        max_files: int = 500,
        unfinished_bars: str = "drop",
        timeout_seconds: float = 60.0,
        max_bytes: int = DEFAULT_MAX_BYTES,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        settings = dict(settings or {})
        check_data_class(settings)
        split = urlsplit(download_link or "")
        if split.scheme != "https" or not split.netloc or split.fragment or "@" in split.netloc:
            raise ConnectorError("the download link is missing or not a plain https URL")
        if len(download_link) < 16 or (
            len(split.path.strip("/")) < MIN_SECRET_CHARS and len(split.query) < MIN_SECRET_CHARS
        ):
            raise ConnectorError(
                "the download link must carry its capability path or query "
                f"(at least {MIN_SECRET_CHARS} characters, so it can be redacted safely)"
            )
        if api_key and len(api_key) < MIN_SECRET_CHARS:
            raise ConnectorError("the header secret is too short to be redacted safely")
        fields = set(re.findall(r"\{([a-z_]+)\}", file_url_template or ""))
        if not fields <= _TEMPLATE_FIELDS or "path" not in fields:
            raise ConnectorError("file_url_template uses {link}/{link_path}/{link_query}/{path}")
        if not (fields & {"link", "link_path"}) or not file_url_template.startswith("{link"):
            raise ConnectorError("file_url_template must start from the download link")
        if not _HEADER.match(auth_header or ""):
            raise ConnectorError("auth_header must be a header name")
        if float(min_interval_seconds) < MIN_INTERVAL_FLOOR:
            raise ConnectorError(f"min_interval_seconds must be at least {MIN_INTERVAL_FLOOR}")
        if not isinstance(max_retries, int) or not 0 <= max_retries <= MAX_RETRIES_CAP:
            raise ConnectorError(f"max_retries must be 0-{MAX_RETRIES_CAP}")
        if not isinstance(max_files, int) or not 1 <= max_files <= 5000:
            raise ConnectorError("max_files must be 1-5000")
        if unfinished_bars not in ("drop", "refuse"):
            raise ConnectorError("unfinished_bars must be drop or refuse")
        self._link = download_link.rstrip("/")
        self._link_path = urlunsplit((split.scheme, split.netloc, split.path.rstrip("/"), "", ""))
        self._link_query = split.query
        self._host = split.netloc.lower()  # the only host the header secret may reach
        self._api_key = api_key
        self._hidden = tuple(
            v for v in (self._link, self._link_query, api_key) if len(v) >= MIN_SECRET_CHARS
        )
        self.file_url_template = file_url_template
        # httpx logs the URL it sends, normalised (host lower-cased, default port dropped,
        # unsafe characters percent-encoded): redact that form as well as the raw one.
        try:
            probe = str(httpx.URL(self._url(_PATH_PROBE)))
            link, link_path = httpx.URL(self._link), httpx.URL(self._link_path)
        except (httpx.InvalidURL, ValueError):
            # Fixed text: the parser's message would quote the link.
            raise ConnectorError("the download link is not a valid URL") from None
        self._sent_prefix, found, self._sent_suffix = probe.partition(_PATH_PROBE)
        if not found:  # not expected; every request then redacts its whole URL
            self._sent_prefix, self._sent_suffix = probe, ""
        forms = (
            # Raw: the link, its path (a template may use it alone) and its query.
            self._link,
            self._link_path,
            split.path.rstrip("/"),
            self._link_query,
            # As sent: what precedes and follows the file path, and each part on its own.
            self._sent_prefix,
            self._sent_suffix,
            str(link),
            str(link_path),
            link.raw_path.decode("ascii").partition("?")[0].rstrip("/"),
            link.query.decode("ascii"),
            link.path.rstrip("/"),  # decoded
        )
        self._log_secrets = (
            *self._hidden,
            *(v for v in forms if len(v.strip("/?")) >= MIN_SECRET_CHARS),
        )
        self.auth_header = auth_header
        self.min_interval_seconds = float(min_interval_seconds)
        self.max_retries = max_retries
        self.max_files = max_files
        self.unfinished_bars = unfinished_bars
        self.timeout_seconds = float(timeout_seconds)
        self.max_bytes = int(max_bytes)
        self.licence_label = licence_label_of(settings)
        self._client = client
        self._sleep = sleep
        self._monotonic = monotonic
        self._limiter = limiter_for(sleep, monotonic)
        # One subscriber, so no jitter; every allowed retry may use its full wait.
        self._retry = RetryPolicy(
            max_retries=max_retries,
            base_delay_seconds=self.min_interval_seconds,
            max_total_wait_seconds=max_retries * RETRY_AFTER_CAP_SECONDS,
            jitter=0.0,
        )

    def __repr__(self) -> str:  # never show the link or the key
        return "HistoricalDataHttpConnector()"

    def public_config(self) -> Mapping[str, Any]:
        return {
            "data_class": DATA_CLASS,
            "file_url_template": self.file_url_template,  # placeholders only, no link
            "max_files": self.max_files,
            "max_retries": self.max_retries,
            "min_interval_seconds": self.min_interval_seconds,
            "module_scope": MODULE_SCOPE,
            "source": "historicaldata.net",
            "unfinished_bars": self.unfinished_bars,
        }

    # -- fetch -------------------------------------------------------------------------

    def fetch(self, request: Mapping[str, Any], context: FetchContext) -> Iterable[RawPayload]:
        try:
            parsed = SyncRequest.model_validate({k: v for k, v in request.items() if k != "window"})
        except ValueError:
            raise ConnectorError("the historicaldata.net request is invalid") from None
        window = request.get("window") or {}
        start, end = str(window.get("start", "")), str(window.get("end", ""))
        if not (_DATE.match(start) and _DATE.match(end)) or start > end:
            raise ConnectorError("a historicaldata.net sync needs a window (YYYY-MM-DD dates)")
        if parsed.collection != "day_by_date" and not parsed.symbols:
            raise ConnectorError("a per-security collection needs symbols")
        query = {"start": start, "end": end}
        client = self._client or httpx.Client(timeout=self.timeout_seconds, follow_redirects=False)
        try:
            path = manifest_path(parsed.collection)
            content = self._get(client, path)
            manifest = parse_manifest(content, path)
            yield self._payload(path, content, "manifest", query, context)
            for file_path in self._select(manifest, parsed, start, end):
                body = self._get(client, file_path)
                manifest.verify(file_path, body)  # size + SHA-256 before it is kept
                yield self._payload(file_path, body, "bars", query, context)
            if parsed.include_symbols_csv:
                body = self._get(client, "symbols.csv")
                yield self._payload("symbols.csv", body, "symbols-unlisted", query, context)
        finally:
            if self._client is None:
                client.close()

    def _select(self, manifest: Manifest, parsed: SyncRequest, start: str, end: str):
        wanted = set(parsed.symbols)
        chosen: list[str] = []
        for name in sorted(manifest.entries):
            try:
                named = parse_file_name(name)
            except ConnectorError:
                continue  # e.g. a README listed in a manifest: not a bar file
            if parsed.collection == "day_by_date":
                if named.day is None or not start <= named.day <= end:
                    continue
            elif named.symbol not in wanted:
                continue
            prefix = f"{manifest.base}/" if manifest.base else ""
            chosen.append(prefix + name)
        if len(chosen) > self.max_files:
            raise ConnectorError(f"more than {self.max_files} files selected; narrow the request")
        return chosen

    def _payload(self, path, content, kind, query, context) -> RawPayload:
        described = urlencode(sorted({**query, "kind": kind}.items()))
        return RawPayload(
            reference=f"{REFERENCE_SCHEME}{path}?{described}",  # logical: never the link
            content=content,
            retrieved_at=context.now(),
            media_type="application/json" if kind == "manifest" else "text/csv",
        )

    def _url(self, path: str) -> str:
        return self.file_url_template.format(
            link=self._link, link_path=self._link_path, link_query=self._link_query, path=path
        )

    def _get(self, client: httpx.Client, path: str) -> bytes:
        headers = {}
        if self._api_key:
            headers[self.auth_header] = self._api_key
        url = self._url(path)
        target = urlsplit(url)
        if target.scheme != "https" or target.netloc.lower() != self._host:
            # The header secret goes only to the download link's own host (review F-m7).
            raise ConnectorError(f"historicaldata.net {path}: not the download link's host")
        log_secrets = self._log_secrets
        sent = str(httpx.URL(url))  # the form httpx logs
        if not (sent.startswith(self._sent_prefix) and sent.endswith(self._sent_suffix)):
            log_secrets = (*log_secrets, sent)  # a path changed the link's form: hide it all

        def send() -> CappedResponse:
            # A redirect is never followed: it could carry the secret to another host.
            # httpx logs the request URL (the link) at INFO: redact it there.
            with redacted_http_logs(log_secrets):
                return send_capped(
                    client,
                    "GET",
                    url,
                    max_bytes=self.max_bytes,
                    headers=headers,
                    follow_redirects=False,
                )

        try:
            response = send_with_retry(
                send,
                host=self._host,
                limiter=self._limiter,
                min_interval_seconds=self.min_interval_seconds,
                policy=self._retry,
                sleep=self._sleep,
            )
        except httpx.HTTPError as failure:
            # Fixed text: an httpx error carries the URL, and the URL is the link.
            raise ConnectorError(
                f"historicaldata.net {path}: request failed ({type(failure).__name__})"
            ) from None
        status = response.status_code
        if status in (401, 403, 404, 410):
            raise ConnectorError(
                f"historicaldata.net {path}: HTTP {status} (expired link or not entitled)"
            )
        if status != 200:
            raise ConnectorError(f"historicaldata.net {path}: HTTP {status}")
        try:
            content = response.content
        except ResponseTooLarge:
            raise ConnectorError(
                f"historicaldata.net {path}: over {self.max_bytes} bytes"
            ) from None
        if any(secret.encode() in content for secret in self._hidden):
            raise ConnectorError(f"historicaldata.net {path}: echoed a secret; refusing it")
        return content

    # -- normalize ---------------------------------------------------------------------

    def normalize(self, payload: RawPayload) -> Iterable[Observation]:
        if not payload.reference.startswith(REFERENCE_SCHEME):
            raise ConnectorError("not a historicaldata.net payload")
        path, _, raw = payload.reference[len(REFERENCE_SCHEME) :].partition("?")
        query = {k: v[0] for k, v in parse_qs(raw).items()}
        kind = query.get("kind")
        if kind == "manifest":
            yield from manifest_observations(
                parse_manifest(payload.content, path), payload.retrieved_at
            )
        elif kind == "symbols-unlisted":
            yield from symbols_observations(payload.content, payload.retrieved_at)
        elif kind == "bars":
            yield from _bars(payload, path, query, self.unfinished_bars)
        else:
            raise ConnectorError("unknown historicaldata.net payload kind")


def _bars(payload: RawPayload, path: str, query: Mapping[str, str], unfinished: str):
    window = (query["start"], query["end"]) if "start" in query else None
    yield from bar_observations(
        payload.content,
        path=path,
        retrieved_at=payload.retrieved_at,
        unfinished=unfinished,
        window=window,
    )


__all__ = ["HistoricalDataHttpConnector", "SyncRequest", "manifest_path"]
