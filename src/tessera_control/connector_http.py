"""Shared HTTP behaviour for research connectors: spacing, bounded retry, ``Retry-After``.

An adapter keeps its own client, URL, headers and error text; this module decides only *when*
a request may go out and whether it goes out again:

* ``HostRateLimiter`` spaces requests to one host. ``PROCESS_LIMITER`` is shared by every
  connector in the process, so two connectors on one host obey one limit. It does not reach
  across processes.
* ``send_with_retry`` repeats a request after a transport error or a retryable status, at most
  ``RetryPolicy.max_retries`` times and within ``max_total_wait_seconds`` of waiting.
* ``parse_retry_after`` reads both forms of the header: seconds and an HTTP date.
* ``send_capped`` sends one request and reads its body in chunks under a running byte cap, so
  an oversized response is dropped part way and never held whole.

Nothing here logs or builds a message, so a URL or header that carries a secret cannot leak
from it. The last ``httpx`` error is re-raised as it is; it can carry the URL, so an adapter
must turn it into fixed text (``raise ... from None``).
"""

from __future__ import annotations

import math
import random
import re
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, TypeVar

import httpx

RETRYABLE_STATUS = frozenset({408, 429, 500, 502, 503, 504})
RETRY_AFTER_CAP_SECONDS = 60.0
_DELTA_SECONDS = re.compile(r"[0-9]{1,9}(\.[0-9]{1,6})?")


def _utc_now() -> datetime:
    return datetime.now(UTC)


def parse_retry_after(
    value: str | None,
    *,
    now: datetime | None = None,
    maximum: float = RETRY_AFTER_CAP_SECONDS,
) -> float | None:
    """Seconds to wait for a ``Retry-After`` value, at most ``maximum``; None if unreadable.

    Accepts delta-seconds (``"7"``, ``"1.5"``) and an HTTP date (RFC 7231). A date in the past
    means now (0)."""
    text = (value or "").strip()
    if not text:
        return None
    if _DELTA_SECONDS.fullmatch(text):
        return min(float(text), maximum)
    try:
        moment = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if moment.tzinfo is None:  # HTTP dates are GMT; the asctime form does not say so
        moment = moment.replace(tzinfo=UTC)
    return min(max((moment - (now or _utc_now())).total_seconds(), 0.0), maximum)


@dataclass
class _HostSlot:
    lock: threading.Lock = field(default_factory=threading.Lock)
    last: float | None = None


class HostRateLimiter:
    """At least ``min_interval_seconds`` between two requests to one host, across threads.

    The host's lock is held while waiting, so threads on one host queue and other hosts are
    not delayed."""

    def __init__(
        self,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._monotonic = monotonic
        self._sleep = sleep
        self._guard = threading.Lock()
        self._slots: dict[str, _HostSlot] = {}

    def wait(self, host: str, min_interval_seconds: float) -> float:
        """Block until ``host`` may be called again; returns the seconds waited."""
        with self._guard:
            slot = self._slots.setdefault(host.lower(), _HostSlot())
        with slot.lock:
            waited = 0.0
            if slot.last is not None:
                waited = max(0.0, min_interval_seconds - (self._monotonic() - slot.last))
                if waited > 0:
                    self._sleep(waited)
            slot.last = self._monotonic()
            return waited


PROCESS_LIMITER = HostRateLimiter()


def limiter_for(sleep: Callable[[float], None], monotonic: Callable[[], float]) -> HostRateLimiter:
    """The process-wide limiter, or a private one when a caller injects its own clock (an
    injected clock must neither read nor move the shared state)."""
    if sleep is time.sleep and monotonic is time.monotonic:
        return PROCESS_LIMITER
    return HostRateLimiter(monotonic=monotonic, sleep=sleep)


@dataclass(frozen=True)
class RetryPolicy:
    """Exponential backoff with added jitter: ``base * 2**attempt``, up to ``jitter`` longer.

    ``max_delay_seconds`` caps each wait, a ``Retry-After`` included; ``max_total_wait_seconds``
    is the budget for all waits of one request. With ``stop_beyond_cap`` a ``Retry-After`` above
    ``max_delay_seconds`` ends the retries instead of being cut to the cap."""

    max_retries: int = 3
    base_delay_seconds: float = 1.0
    max_delay_seconds: float = RETRY_AFTER_CAP_SECONDS
    max_total_wait_seconds: float = 120.0
    jitter: float = 0.25
    statuses: frozenset[int] = RETRYABLE_STATUS
    stop_beyond_cap: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.max_retries, bool) or not isinstance(self.max_retries, int):
            raise ValueError("max_retries must be an integer")
        numbers = (
            self.max_retries,
            self.base_delay_seconds,
            self.max_delay_seconds,
            self.max_total_wait_seconds,
            self.jitter,
        )
        if any(not math.isfinite(number) or number < 0 for number in numbers):
            raise ValueError("retry settings must be finite and not negative")

    def delay(self, attempt: int, retry_after: float | None, draw: float) -> float:
        """The wait after failed attempt ``attempt`` (0-based); ``draw`` is in [0, 1)."""
        backoff = self.base_delay_seconds * 2**attempt * (1 + self.jitter * draw)
        return min(max(backoff, retry_after or 0.0), self.max_delay_seconds)


class ResponseTooLarge(RuntimeError):  # noqa: N818 - names the condition
    """A response body passed its byte cap. Fixed text: no URL and no content."""

    def __init__(self, max_bytes: int):
        super().__init__(f"the response is larger than {max_bytes} bytes")
        self.max_bytes = max_bytes


def _declared_over(response: httpx.Response, max_bytes: int) -> bool:
    text = (response.headers.get("Content-Length") or "").strip()
    if not (text.isascii() and text.isdigit()):
        return False  # absent or unreadable: the running count decides
    text = text.lstrip("0")
    return len(text) > 18 or int(text or "0") > max_bytes


def iter_capped(response: httpx.Response, max_bytes: int) -> Iterator[bytes]:
    """The decoded body of a streamed ``response`` in chunks, at most ``max_bytes`` in total.

    Raises ``ResponseTooLarge`` before the first read when ``Content-Length`` already says so,
    otherwise as soon as the running count passes the cap; that chunk is not yielded. The count
    is of decoded bytes, so a compressed body cannot expand past the cap unnoticed."""
    if _declared_over(response, max_bytes):
        raise ResponseTooLarge(max_bytes)
    total = 0
    for chunk in response.iter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise ResponseTooLarge(max_bytes)
        yield chunk


def read_capped(response: httpx.Response, max_bytes: int) -> bytes:
    """The whole body of a streamed ``response``, or ``ResponseTooLarge`` (``iter_capped``)."""
    return b"".join(iter_capped(response, max_bytes))


@dataclass(frozen=True)
class CappedResponse:
    """What an adapter needs of one response whose body was read under a byte cap.

    ``content`` raises ``ResponseTooLarge`` when the body passed the cap. The error waits there,
    not in ``send_capped``, so the response still counts as one the vendor sent."""

    status_code: int
    headers: httpx.Headers = field(repr=False)
    max_bytes: int
    body: bytes | None = field(repr=False)  # None: over the cap

    @property
    def content(self) -> bytes:
        if self.body is None:
            raise ResponseTooLarge(self.max_bytes)
        return self.body


def send_capped(
    client: httpx.Client, method: str, url: Any, *, max_bytes: int, **options: Any
) -> CappedResponse:
    """Send one request and read a 200 body under ``max_bytes``; ``options`` go to ``httpx``.

    The body of any other status is not read (``content`` is empty): adapters answer those with
    fixed text. A transport error while reading is raised as it is, so ``send_with_retry``
    repeats the request."""
    with client.stream(method, url, **options) as response:
        body: bytes | None = b""
        if response.status_code == 200:
            try:
                body = read_capped(response, max_bytes)
            except ResponseTooLarge:
                body = None
        return CappedResponse(response.status_code, response.headers, max_bytes, body)


ResponseT = TypeVar("ResponseT", httpx.Response, CappedResponse)


def send_with_retry(
    send: Callable[[], ResponseT],
    *,
    host: str,
    limiter: HostRateLimiter,
    min_interval_seconds: float,
    policy: RetryPolicy | None = None,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], datetime] = _utc_now,
    draw: Callable[[], float] = random.random,
    on_response: Callable[[], None] | None = None,
) -> ResponseT:
    """Call ``send`` with spacing, again after a transport error or a retryable status.

    Returns the last response whatever its status, or raises the last ``httpx.TransportError``
    unchanged; the caller owns both messages. Any other error is raised at once.
    ``on_response`` runs once per response received."""
    policy = policy or RetryPolicy()
    waited = 0.0
    attempt = 0
    while True:
        limiter.wait(host, min_interval_seconds)
        final = attempt >= policy.max_retries
        try:
            response = send()
        except httpx.TransportError:
            delay = policy.delay(attempt, None, draw())
            if final or waited + delay > policy.max_total_wait_seconds:
                raise
        else:
            if on_response is not None:
                on_response()
            if final or response.status_code not in policy.statuses:
                return response
            asked = parse_retry_after(
                response.headers.get("Retry-After"), now=now(), maximum=math.inf
            )
            if policy.stop_beyond_cap and (asked or 0.0) > policy.max_delay_seconds:
                return response
            delay = policy.delay(attempt, asked, draw())
            if waited + delay > policy.max_total_wait_seconds:
                return response
        sleep(delay)
        waited += delay
        attempt += 1


__all__ = [
    "PROCESS_LIMITER",
    "RETRYABLE_STATUS",
    "RETRY_AFTER_CAP_SECONDS",
    "CappedResponse",
    "HostRateLimiter",
    "ResponseTooLarge",
    "RetryPolicy",
    "iter_capped",
    "limiter_for",
    "parse_retry_after",
    "read_capped",
    "send_capped",
    "send_with_retry",
]
