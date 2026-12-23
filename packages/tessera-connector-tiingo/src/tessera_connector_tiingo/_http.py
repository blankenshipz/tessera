"""Tiingo HTTP access: the token header, request spacing, retry and the per-run request budget.

The API token is a secret. It travels only in the ``Authorization: Token <key>`` header to the
configured ``https`` host, never in a query string, a payload reference, a public config, an
error or a ``repr``. Errors are fixed text: no URL, no exception message and no response body
ever reaches one. A response that echoes the token is refused before it can be kept.

Network access goes through an injectable ``httpx.Client``, ``sleep`` and ``monotonic`` so
tests never touch the network or the wall clock.
"""

from __future__ import annotations

import dataclasses
import math
import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from tessera_control.connector_kit import (
    MAX_REFERENCE_TEXT,
    CappedResponse,
    ConnectorError,
    ResponseTooLarge,
    send_capped,
)
from tessera_control.licensed_labels import is_licensed_label

DEFAULT_BASE_URL = "https://api.tiingo.com"
DEFAULT_INTERVAL_SECONDS = 0.25  # Tiingo sets no per-second limit; this is politeness
MIN_INTERVAL_FLOOR = 0.05
MAX_RETRIES_CAP = 5
MAX_RETRY_AFTER_SECONDS = 60.0
MAX_BACKOFF_SECONDS = 60.0
DEFAULT_MAX_REQUESTS_PER_RUN = 40  # fits the Starter plan's 50 requests per hour
MAX_REQUESTS_PER_RUN_CAP = 5000
RETRY_HEADROOM_SHARE = 10  # preflight assumes one request in this many needs every retry
DEFAULT_MAX_BYTES = 64 * 1024 * 1024
DEFAULT_LICENCE_LABEL = "tiingo-internal-use"
_RETRY_STATUS = frozenset({500, 502, 503, 504})
_KEY = re.compile(r"^[A-Za-z0-9]{16,128}$")  # [verify] real tokens are 40 hex chars
_LABEL = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_RETRY_AFTER = re.compile(r"^[0-9]{1,6}(\.[0-9]{1,3})?$")
_HOST = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$")
_CONTROL_OR_SPACE = re.compile(r"[\x00-\x20\x7f]")


def _origin(base_url: Any) -> str:
    """``https://host[:port]`` only: no userinfo, path, query or fragment (fixed-text errors).

    The value is public (``public_config`` and every payload reference), so nothing that could
    hold a credential may be part of it."""
    if not isinstance(base_url, str) or not base_url.startswith("https://"):
        raise ConnectorError("base_url must be https")
    if any(ch in base_url for ch in "?#@\\") or _CONTROL_OR_SPACE.search(base_url):
        raise ConnectorError("base_url must be https://host[:port] only")
    try:
        parts = urlsplit(base_url)
        port = parts.port
    except ValueError:
        raise ConnectorError("base_url must be https://host[:port] only") from None
    host = parts.hostname or ""
    if not host:
        raise ConnectorError("base_url must name a host")
    if parts.path not in ("", "/") or not _HOST.match(host) or port == 0:
        raise ConnectorError("base_url must be https://host[:port] only")
    origin = f"https://{host}" + (f":{port}" if port is not None else "")
    try:
        httpx.URL(origin)
    except httpx.InvalidURL:
        raise ConnectorError("base_url must be https://host[:port] only") from None
    return origin


def _number(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        raise ConnectorError(f"Tiingo setting {name} must be a number")
    return float(value)


def _integer(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConnectorError(f"Tiingo setting {name} must be an integer")
    return value


def check_int(name: str, value: Any, low: int, high: int) -> None:
    """Shared range check for policy integers (bool is not an integer here)."""
    if not low <= _integer(name, value) <= high:
        raise ConnectorError(f"Tiingo setting {name} must be between {low} and {high}")


def check_choice(name: str, value: Any, choices: tuple[str, ...]) -> None:
    if value not in choices:
        raise ConnectorError(f"Tiingo setting {name} must be one of {', '.join(choices)}")


@dataclass(frozen=True)
class TiingoHttpConfig:
    """Operator-tunable HTTP settings. Every field is public (none is secret-like)."""

    base_url: str = DEFAULT_BASE_URL
    min_interval_seconds: float = DEFAULT_INTERVAL_SECONDS
    max_retries: int = 3
    max_requests_per_run: int = DEFAULT_MAX_REQUESTS_PER_RUN
    timeout_seconds: float = 30.0
    max_bytes: int = DEFAULT_MAX_BYTES

    def __post_init__(self) -> None:
        origin = _origin(self.base_url)
        if _number("min_interval_seconds", self.min_interval_seconds) < MIN_INTERVAL_FLOOR:
            raise ConnectorError(
                f"min_interval_seconds must be at least {MIN_INTERVAL_FLOOR} (be polite to Tiingo)"
            )
        check_int("max_retries", self.max_retries, 0, MAX_RETRIES_CAP)
        check_int("max_requests_per_run", self.max_requests_per_run, 1, MAX_REQUESTS_PER_RUN_CAP)
        if _number("timeout_seconds", self.timeout_seconds) <= 0:
            raise ConnectorError("timeout_seconds must be positive")
        check_int("max_bytes", self.max_bytes, 1, 1 << 40)
        object.__setattr__(self, "base_url", origin)

    @classmethod
    def from_settings(cls, settings: Mapping[str, Any]) -> TiingoHttpConfig:
        names = {f.name for f in dataclasses.fields(cls)}
        return cls(**{name: settings[name] for name in names if name in settings})

    def public(self) -> dict[str, Any]:
        return {
            "base_url": self.base_url,
            "max_requests_per_run": self.max_requests_per_run,
            "max_retries": self.max_retries,
            "min_interval_seconds": float(self.min_interval_seconds),
        }


def operator_options(
    settings: Mapping[str, Any], policy_type: type[Any]
) -> tuple[TiingoHttpConfig, Any, str]:
    """Split operator ``settings`` into HTTP config, policy and licence label.

    An unknown key is refused (a typo must not silently fall back to a default)."""
    if not isinstance(settings, Mapping):
        raise ConnectorError("Tiingo settings must be an object")
    http_names = {f.name for f in dataclasses.fields(TiingoHttpConfig)}
    policy_names = {f.name for f in dataclasses.fields(policy_type)}
    unknown = sorted(set(settings) - http_names - policy_names - {"licence_label"})
    if unknown:
        raise ConnectorError(f"unknown Tiingo setting {unknown[0]!r}")
    http = TiingoHttpConfig.from_settings(settings)
    policy = policy_type(**{name: settings[name] for name in policy_names if name in settings})
    return http, policy, licence_label_of(settings)


def licence_label_of(settings: Mapping[str, Any]) -> str:
    label = settings.get("licence_label", DEFAULT_LICENCE_LABEL)
    if not isinstance(label, str) or not _LABEL.match(label):
        raise ConnectorError("licence_label must be a lowercase slug")
    # Core's own test: a label core treats as not licensed can never label Tiingo data.
    if not is_licensed_label(label) or label == "public":
        raise ConnectorError("licence_label must name the Tiingo licence, not a public one")
    return label


def check_api_key(api_key: Any) -> str:
    if not isinstance(api_key, str) or not _KEY.match(api_key):
        raise ConnectorError("the Tiingo API token is missing or malformed")
    return api_key


class TiingoHttp:
    """Authenticated, spaced, budgeted GETs against one Tiingo host."""

    def __init__(
        self,
        *,
        api_key: str,
        config: TiingoHttpConfig | None = None,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ):
        self._api_key = check_api_key(api_key)
        self.config = config if config is not None else TiingoHttpConfig()
        if not isinstance(self.config, TiingoHttpConfig):
            raise ConnectorError("the Tiingo HTTP config is invalid")
        self._host = httpx.URL(self.config.base_url).host
        self._client = client
        self._sleep = sleep
        self._monotonic = monotonic
        self._last_request: float | None = None
        self._requests = 0
        self.responses = 0  # every answer of any status, over this object's life

    def __repr__(self) -> str:  # never show the token
        return f"TiingoHttp(base_url={self.config.base_url!r})"

    @property
    def requests_made(self) -> int:
        return self._requests

    def retry_headroom(self, requests: int) -> int:
        """Requests to reserve for retries: as if one request in ten used every retry."""
        return requests * self.config.max_retries // RETRY_HEADROOM_SHARE

    def preflight(
        self, minimum_requests: int, references: Iterable[str], *, expected: int | None = None
    ) -> None:
        """Refuse before the first request when the run cannot fit its budget or a reference
        would exceed the kit's limit (so no request is spent on a run that must halt).

        ``expected`` is what to budget for when that is more than the bare minimum."""
        budgeted = minimum_requests if expected is None else max(expected, minimum_requests)
        if budgeted > self.config.max_requests_per_run:
            detail = "" if budgeted == minimum_requests else f" and should budget {budgeted}"
            raise ConnectorError(
                f"Tiingo request budget for this run is too small: the request needs at least "
                f"{minimum_requests} requests{detail}, max_requests_per_run is "
                f"{self.config.max_requests_per_run}; narrow the request"
            )
        if any(len(reference) > MAX_REFERENCE_TEXT for reference in references):
            raise ConnectorError(
                f"a Tiingo payload reference would exceed {MAX_REFERENCE_TEXT} characters; "
                "narrow the request"
            )

    @contextmanager
    def session(self) -> Iterator[httpx.Client]:
        """The injected client, or a new one that never follows redirects. Resets the budget."""
        self._requests = 0
        if self._client is not None:
            yield self._client
            return
        client = httpx.Client(timeout=self.config.timeout_seconds, follow_redirects=False)
        try:
            yield client
        finally:
            client.close()

    def reference(
        self,
        path: str,
        params: Mapping[str, str],
        fragment: Mapping[str, str] | None = None,
    ) -> str:
        """Public provenance for a request: never the token (the kit re-checks that)."""
        text = f"{self.config.base_url}{path}"
        if params:
            text += "?" + urlencode(sorted(params.items()), safe=",")
        if fragment:
            text += "#" + urlencode(sorted(fragment.items()), safe=",")
        return text

    def get(self, client: httpx.Client, path: str, params: Mapping[str, str]) -> bytes:
        if any("token" in str(name).lower() for name in params):
            raise ConnectorError("the Tiingo token never travels in a query string")
        if not path.startswith("/"):
            raise ConnectorError("a Tiingo path must start with '/'")
        try:
            url = httpx.URL(f"{self.config.base_url}{path}")
        except httpx.InvalidURL:
            raise ConnectorError("a Tiingo request path is not a valid URL") from None
        if url.scheme != "https" or url.host != self._host:
            raise ConnectorError("a Tiingo request may only go to the configured https host")
        retries = self.config.max_retries
        attempt = 0
        retried_429 = False
        while True:
            self._spend()
            self._space()
            try:
                response = send_capped(
                    client,
                    "GET",
                    url,
                    max_bytes=self.config.max_bytes,
                    params=dict(params),
                    headers=self._headers(),
                    timeout=self.config.timeout_seconds,
                    follow_redirects=False,
                )
                self.responses += 1
                status = response.status_code
            except httpx.InvalidURL:
                raise ConnectorError("a Tiingo request is not a valid URL") from None
            except httpx.HTTPError as failure:
                # Fixed text: an httpx error can carry the URL and request details.
                if attempt < retries:
                    self._backoff(attempt)
                    attempt += 1
                    continue
                raise ConnectorError(f"Tiingo request failed: {type(failure).__name__}") from None
            if status in _RETRY_STATUS:
                if attempt < retries:
                    self._backoff(attempt)
                    attempt += 1
                    continue
                raise ConnectorError(f"Tiingo returned HTTP {status}")
            if status == 429:
                wait = _retry_after(response)
                if wait is not None and not retried_429 and attempt < retries:
                    retried_429 = True
                    attempt += 1
                    self._sleep(wait)
                    continue
                raise ConnectorError(
                    "Tiingo usage limit reached (HTTP 429): the hourly, daily or monthly "
                    "allowance is spent"
                )
            return self._accept(response, path)

    # -- internals -----------------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Token {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _spend(self) -> None:
        if self._requests >= self.config.max_requests_per_run:
            raise ConnectorError(
                f"Tiingo request budget for this run is spent ({self._requests} requests); "
                "narrow the request"
            )
        self._requests += 1

    def _space(self) -> None:
        if self._last_request is not None:
            wait = self.config.min_interval_seconds - (self._monotonic() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._monotonic()

    def _backoff(self, attempt: int) -> None:
        base = max(float(self.config.min_interval_seconds), 1.0)
        self._sleep(min(base * 2**attempt, MAX_BACKOFF_SECONDS))

    def _accept(self, response: CappedResponse, path: str) -> bytes:
        status = response.status_code
        if status in (401, 403):
            raise ConnectorError(
                f"Tiingo refused the token (HTTP {status}): check the operator's api_key and plan"
            )
        if status == 404:
            raise ConnectorError(f"Tiingo has no such resource (HTTP 404): {path}")
        if 300 <= status < 400:
            raise ConnectorError("Tiingo redirected the request; refusing to follow")
        if status != 200:
            raise ConnectorError(f"Tiingo returned HTTP {status}")
        try:
            content = response.content
        except ResponseTooLarge:
            raise ConnectorError(
                f"Tiingo response is larger than {self.config.max_bytes} bytes"
            ) from None
        if self._api_key.encode() in content:
            raise ConnectorError("Tiingo response echoed the API token; refusing to keep it")
        return content


def _retry_after(response: CappedResponse) -> float | None:
    """A numeric ``Retry-After`` of at most 60 s, else None (an HTTP date is not honoured)."""
    text = (response.headers.get("Retry-After") or "").strip()
    if not _RETRY_AFTER.match(text):
        return None
    seconds = float(text)
    return seconds if seconds <= MAX_RETRY_AFTER_SECONDS else None
