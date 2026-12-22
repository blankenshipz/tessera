"""The shared connector HTTP helper: spacing per host, bounded retry, ``Retry-After``."""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime

import httpx
import pytest

from tessera_control import connector_http, connector_kit
from tessera_control.connector_http import (
    PROCESS_LIMITER,
    RETRY_AFTER_CAP_SECONDS,
    HostRateLimiter,
    RetryPolicy,
    limiter_for,
    parse_retry_after,
    send_with_retry,
)

NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)


class FakeTime:
    """A clock that moves only when something sleeps."""

    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class Vendor:
    """Answers with each scripted outcome in turn: a status, a response or an exception."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def __call__(self) -> httpx.Response:
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return httpx.Response(outcome) if isinstance(outcome, int) else outcome


def _send(vendor, clock, *, interval=0.0, policy=None, **options):
    limiter = HostRateLimiter(monotonic=clock.monotonic, sleep=clock.sleep)
    return send_with_retry(
        vendor,
        host="vendor.example",
        limiter=limiter,
        min_interval_seconds=interval,
        policy=policy or RetryPolicy(jitter=0.0),
        sleep=clock.sleep,
        now=lambda: NOW,
        draw=lambda: 0.0,
        **options,
    )


# -- Retry-After ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "seconds"),
    [
        ("7", 7.0),
        (" 1.5 ", 1.5),
        ("0", 0.0),
        ("86400", RETRY_AFTER_CAP_SECONDS),
        ("Tue, 01 Dec 2026 12:00:09 GMT", 9.0),
        ("Tue Dec  1 12:00:09 2026", 9.0),  # the asctime form carries no zone
        ("Tue, 01 Dec 2026 11:00:00 GMT", 0.0),
        ("Wed, 02 Dec 2026 12:00:00 GMT", RETRY_AFTER_CAP_SECONDS),
        ("", None),
        (None, None),
        ("-5", None),
        ("soon", None),
        ("nan", None),
        ("inf", None),
    ],
)
def test_retry_after_reads_seconds_and_http_dates_and_is_capped(value, seconds):
    assert parse_retry_after(value, now=NOW) == seconds


def test_retry_after_takes_a_lower_maximum():
    assert parse_retry_after("30", maximum=5) == 5


# -- the limiter ---------------------------------------------------------------------------


def test_requests_to_one_host_are_spaced_whatever_its_case_and_others_are_not():
    clock = FakeTime()
    limiter = HostRateLimiter(monotonic=clock.monotonic, sleep=clock.sleep)
    assert limiter.wait("data.example", 0.5) == 0.0
    assert limiter.wait("DATA.example", 0.5) == 0.5
    assert limiter.wait("other.example", 0.5) == 0.0
    clock.now += 10
    assert limiter.wait("data.example", 0.5) == 0.0
    assert clock.sleeps == [0.5]


def test_threads_on_one_host_queue_behind_each_other():
    limiter = HostRateLimiter()
    moments: list[float] = []

    def call():
        limiter.wait("data.example", 0.02)
        moments.append(time.monotonic())

    threads = [threading.Thread(target=call) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    moments.sort()
    assert len(moments) == 5
    # Four gaps of 0.02 s; without the lock all five would pass at once.
    assert moments[-1] - moments[0] >= 0.06


def test_the_process_limiter_is_shared_unless_a_clock_is_injected():
    assert limiter_for(time.sleep, time.monotonic) is PROCESS_LIMITER
    clock = FakeTime()
    private = limiter_for(clock.sleep, clock.monotonic)
    assert private is not PROCESS_LIMITER
    assert private is not limiter_for(clock.sleep, clock.monotonic)


# -- retry ---------------------------------------------------------------------------------


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504])
def test_a_retryable_status_is_sent_again(status):
    clock, vendor = FakeTime(), Vendor(status, 200)
    assert _send(vendor, clock).status_code == 200
    assert vendor.calls == 2 and clock.sleeps == [1.0]


@pytest.mark.parametrize("status", [200, 301, 400, 401, 403, 404, 501])
def test_other_statuses_are_returned_at_once(status):
    clock, vendor = FakeTime(), Vendor(status)
    assert _send(vendor, clock).status_code == status
    assert vendor.calls == 1 and clock.sleeps == []


def test_a_transport_error_is_retried_and_the_last_one_is_raised():
    clock = FakeTime()
    assert _send(Vendor(httpx.ConnectError("x"), httpx.ReadTimeout("x"), 200), clock)
    assert clock.sleeps == [1.0, 2.0]
    last = httpx.ConnectError("last")
    vendor = Vendor(*[httpx.ConnectError("x")] * 3, last)
    with pytest.raises(httpx.ConnectError) as raised:
        _send(vendor, FakeTime())
    assert raised.value is last and vendor.calls == 4


def test_any_other_error_is_not_retried():
    vendor = Vendor(ValueError("bug"), 200)
    with pytest.raises(ValueError, match="bug"):
        _send(vendor, FakeTime())
    assert vendor.calls == 1


def test_retries_are_bounded_and_the_last_response_is_returned():
    clock, vendor = FakeTime(), Vendor(503, 503, 503, 503, 200)
    assert _send(vendor, clock).status_code == 503
    assert vendor.calls == 4 and clock.sleeps == [1.0, 2.0, 4.0]


def test_retry_after_lengthens_the_wait_in_both_forms():
    clock = FakeTime()
    seconds = httpx.Response(429, headers={"Retry-After": "7"})
    dated = httpx.Response(503, headers={"Retry-After": "Tue, 01 Dec 2026 12:00:09 GMT"})
    assert _send(Vendor(seconds, dated, 200), clock).status_code == 200
    assert clock.sleeps == [7.0, 9.0]


def test_a_huge_retry_after_waits_the_cap_and_a_short_one_never_shortens_backoff():
    clock = FakeTime()
    huge = httpx.Response(429, headers={"Retry-After": "86400"})
    short = httpx.Response(429, headers={"Retry-After": "0"})
    assert _send(Vendor(huge, short, 200), clock).status_code == 200
    assert clock.sleeps == [60.0, 2.0]


def test_the_total_wait_is_a_budget():
    clock = FakeTime()
    slow = [httpx.Response(429, headers={"Retry-After": "50"}) for _ in range(4)]
    assert _send(Vendor(*slow), clock).status_code == 429
    assert clock.sleeps == [50.0, 50.0]  # a third would pass 120 s
    vendor = Vendor(httpx.ConnectError("x"), 200)
    with pytest.raises(httpx.ConnectError):
        _send(vendor, FakeTime(), policy=RetryPolicy(max_total_wait_seconds=0.5, jitter=0.0))
    assert vendor.calls == 1


def test_jitter_only_lengthens_the_backoff_and_stays_under_the_cap():
    policy = RetryPolicy(jitter=0.25)
    assert policy.delay(0, None, 0.0) == 1.0
    assert policy.delay(1, None, 1.0) == 2.5
    assert policy.delay(20, None, 1.0) == 60.0


@pytest.mark.parametrize(
    "bad",
    [
        {"max_retries": -1},
        {"max_retries": 1.5},
        {"max_retries": True},
        {"base_delay_seconds": -1.0},
        {"max_total_wait_seconds": float("inf")},
        {"jitter": float("nan")},
    ],
)
def test_bad_retry_settings_are_refused(bad):
    with pytest.raises(ValueError):
        RetryPolicy(**bad)


def test_every_attempt_is_spaced_and_every_response_counted():
    clock, seen = FakeTime(), []
    vendor = Vendor(503, httpx.ConnectError("x"), 200)
    _send(vendor, clock, interval=5.0, on_response=lambda: seen.append(1))
    # The wait after a failure counts towards the spacing: 1 s + 4 s, then 2 s + 3 s.
    assert clock.sleeps == [1.0, 4.0, 2.0, 3.0]
    assert len(seen) == 2


def test_the_kit_re_exports_the_helper():
    for name in connector_http.__all__:
        assert getattr(connector_kit, name) is getattr(connector_http, name)
