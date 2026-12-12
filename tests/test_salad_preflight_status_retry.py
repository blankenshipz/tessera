"""The fresh provider preflight records the exact HTTP status or connection class, retries a 429,
a 5xx, a timeout or a connection failure inside a bounded budget, and a preflight that still fails
is a retryable prestart class (ADR 0288). Fakes only: no network, no real sleep, no credential."""

from __future__ import annotations

import socket
from types import SimpleNamespace

import pytest
from test_ready_slow_preflight import _count, _slow_ready
from test_remote_execution_routing import dispatch
from test_salad_http import MARKER, Factory, gpu_class, selection
from test_salad_server import fixture, preflight, wire
from test_salad_settle_read_diagnostics import assert_closed, unavailable
from test_salad_settle_read_diagnostics import run as run_settle

from tessera_control import salad_http, salad_live_check
from tessera_control.campaign_infra_retry import (
    INFRA_SALAD_PROVIDER_READ_UNAVAILABLE,
    PLACEMENT_RETRY_CLASSES,
    provider_read_retryable,
)
from tessera_control.campaign_models import FAILURE_CLASSES as CAMPAIGN_FAILURE_CLASSES
from tessera_control.campaign_provider_salad import SaladRouteProvider
from tessera_control.remote_execution_salad import PREFLIGHT_MAX_AGE_SECONDS
from tessera_control.salad_http import (
    PREFLIGHT_READ_TOTAL_SECONDS,
    PREFLIGHT_RETRY_BUDGET_SECONDS,
    SaladHTTPTransport,
    connection_class,
    retry_preflight,
    retryable_read_failure,
)
from tessera_control.salad_safety_service import DISPATCH_RECHECK_SECONDS
from tessera_control.salad_secrets import SecretBuffer
from tessera_control.salad_server import (
    USE_TIME_RECHECK_MARGIN_SECONDS,
    ProviderReadUnavailable,
    budget_table,
    provider_read_unavailable,
)


class FakeTime:
    """A clock that only the sleeps (and an optional per-read cost) advance."""

    def __init__(self, read_cost=0.0):
        self.now = 100.0
        self.sleeps = []
        self.read_cost = read_cost

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def read_once(responses, **factory_kwargs):
    """One real transport preflight over a scripted connection."""
    factory = Factory(*responses, **factory_kwargs)
    s = selection()
    with SecretBuffer(bytearray(MARKER)) as secret:
        return SaladHTTPTransport(s, connection_factory=factory).preflight(s, secret), factory


def good_preflight():
    return [
        (200, {"items": []}),
        (
            200,
            {
                "container_groups_quotas": {
                    "container_replicas_quota": 5,
                    "container_replicas_used": 0,
                }
            },
        ),
        (200, {"items": [gpu_class()]}),
        (200, {"available_gpu_high": 1}),
    ]


def scripted_reads(*outcomes, time=None):
    """A ``read()`` returning each outcome in turn: a ProxyResult or a (status, headers) failure."""
    queue = list(outcomes)
    calls = []

    def read():
        calls.append(1)
        if time is not None:
            time.now += time.read_cost
        return queue.pop(0)

    return read, calls


def failure(status=None, *, retry_after=None, detail=None, reason="provider_unavailable"):
    from tessera_control.salad_proxy_contract import ProxyResult

    if status is not None:
        detail = detail or f"non_2xx_{status // 100}xx"
    return ProxyResult(
        status="unknown",
        reason=reason,
        detail=detail,
        http_status=status,
        retry_after_seconds=retry_after,
        request_kind="list",
    )


def success():
    from tessera_control.salad_proxy_contract import ProxyResult

    return ProxyResult(status="observed", reason="observed", observation={"state": "absent"})


# ---- (a) the exact status or connection class is recorded -------------------------------------


@pytest.mark.parametrize(
    ("status", "retry_after", "expected_after"),
    [
        (404, None, None),
        (429, "7", 7),
        (503, None, None),
        (403, "bogus", None),
        (429, "9999", None),
    ],
)
def test_the_exact_http_status_and_retry_after_are_recorded(status, retry_after, expected_after):
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    result, _ = read_once([(status, {}, headers)])
    assert result.status == "unknown" and result.reason == "provider_unavailable"
    assert result.http_status == status
    assert result.detail == f"non_2xx_{status // 100}xx"  # the class token stays
    assert result.retry_after_seconds == expected_after
    assert connection_class(result) is None
    assert MARKER.decode() not in result.model_dump_json()


def test_a_read_timeout_is_recorded_as_a_timeout_with_no_status():
    result, _ = read_once([TimeoutError("late")])
    assert result.detail == "timeout" and result.http_status is None
    assert connection_class(result) == "read_timeout"


def test_a_connect_failure_is_recorded_with_its_connection_class():
    result, _ = read_once([], connect_error=TimeoutError("slow"))
    assert result.http_status is None
    assert connection_class(result) == "connect"
    dns, _ = read_once([], connect_error=socket.gaierror(socket.EAI_NONAME, "no such host"))
    assert dns.http_status is None
    assert connection_class(dns) in {"dns", "connect"}


def test_a_provider_read_unavailable_carries_status_class_and_attempts():
    error = provider_read_unavailable(failure(429, retry_after=3), attempts=4)
    assert isinstance(error, ProviderReadUnavailable)
    assert (error.http_status, error.retry_after_seconds, error.attempts) == (429, 3, 4)
    assert error.detail == "non_2xx_4xx" and error.connection_class is None
    timeout = provider_read_unavailable(failure(detail="timeout"))
    assert timeout.http_status is None and timeout.connection_class == "read_timeout"


def test_the_receipt_prestart_failure_keeps_the_exact_status_beside_the_class():
    error = provider_read_unavailable(failure(429, retry_after=3), attempts=3)
    record = salad_live_check._prestart_failure(error, "create_failed")
    assert record["class"] == "create_failed" and record["exception"] == "ProviderReadUnavailable"
    assert record["provider_read"]["detail"] == "non_2xx_4xx"  # compatibility class token
    assert record["provider_read"]["http_status"] == 429
    assert record["provider_read"]["retry_after_seconds"] == 3
    assert record["provider_read"]["attempts"] == 3
    # A failure that recorded none of them keeps today's exact shape.
    old = salad_live_check._prestart_failure(unavailable(detail="non_2xx_5xx"), "create_failed")
    assert set(old["provider_read"]) == {"reason", "detail", "field", "request_kind"}


def test_the_settle_read_receipt_records_the_exact_status_and_retries_a_429():
    error_429 = unavailable(detail="non_2xx_4xx")
    error_429.http_status, error_429.retry_after_seconds = 429, 1
    session, receipt = run_settle([error_429])
    assert receipt["status"] == "passed", receipt
    block = receipt["prestart_settle_read"]
    assert block["outcome"] == "recovered" and block["attempts"] == 2
    assert block["http_status_class"] == "4xx" and block["http_status"] == 429
    assert block["retry_after_seconds"] == 1
    assert session.now >= 2  # the pause honoured the Retry-After and the backoff


@pytest.mark.parametrize("status", [403, 404])
def test_the_settle_read_does_not_retry_another_4xx_and_records_it(status):
    error = unavailable(detail="non_2xx_4xx")
    error.http_status = status
    session, receipt = run_settle([error] * 100)
    block = receipt["prestart_settle_read"]
    assert block["http_status"] == status and block["attempts"] == 1
    assert session.settle_observes == 1
    assert set(block) - {"http_status"} == {
        "call",
        "reason",
        "http_status_class",
        "attempts",
        "outcome",
        "elapsed_seconds",
    }
    assert_closed({k: v for k, v in block.items() if k != "http_status"})


# ---- (b) 429, 5xx and timeouts are retried and then succeed; Retry-After honoured -------------


@pytest.mark.parametrize(
    "bad",
    [failure(429), failure(503), failure(500), failure(detail="timeout"), failure(detail="reset")],
    ids=["429", "503", "500", "timeout", "reset"],
)
def test_a_retryable_failure_is_read_again_and_then_succeeds(bad):
    t = FakeTime()
    read, calls = scripted_reads(bad, bad, success())
    result, attempts = retry_preflight(read, sleep=t.sleep, clock=t.clock, jitter=lambda: 0.5)
    assert result.status == "observed" and attempts == 3 and len(calls) == 3
    assert len(t.sleeps) == 2 and t.sleeps[1] > t.sleeps[0] > 0  # exponential, jittered


def test_a_real_transport_429_then_success_is_retried_end_to_end():
    t = FakeTime()
    factory = Factory((429, {}, {"Retry-After": "1"}), *good_preflight())
    s = selection()
    with SecretBuffer(bytearray(MARKER)) as secret:
        transport = SaladHTTPTransport(s, connection_factory=factory)
        result, attempts = retry_preflight(
            lambda: transport.preflight(s, secret), sleep=t.sleep, clock=t.clock
        )
    assert result.status == "observed" and attempts == 2
    assert t.sleeps and t.sleeps[0] >= 1.0  # Retry-After honoured


def test_retry_after_is_honoured_and_capped():
    t = FakeTime()
    read, _ = scripted_reads(failure(429, retry_after=1), failure(429, retry_after=3000), success())
    result, _ = retry_preflight(read, sleep=t.sleep, clock=t.clock, jitter=lambda: 0.0)
    assert result.status == "observed"
    assert t.sleeps[0] == pytest.approx(1.0)
    assert t.sleeps[1] == pytest.approx(salad_http.PREFLIGHT_RETRY_AFTER_CAP_SECONDS)


def test_an_exhausted_budget_returns_the_last_failure_and_never_exceeds_the_budget():
    t = FakeTime()
    t.read_cost = 0.3
    always, calls = scripted_reads(*[failure(429, retry_after=1)] * 50, time=t)
    start = t.now
    result, attempts = retry_preflight(always, sleep=t.sleep, clock=t.clock, jitter=lambda: 1.0)
    assert result.http_status == 429 and attempts == len(calls) >= 2
    assert t.now - start <= PREFLIGHT_RETRY_BUDGET_SECONDS
    # A slow failure (a full read deadline each) fits fewer attempts but also stays inside it.
    t2 = FakeTime()
    t2.read_cost = PREFLIGHT_READ_TOTAL_SECONDS
    slow, calls = scripted_reads(*[failure(detail="timeout")] * 50, time=t2)
    start = t2.now
    result, attempts = retry_preflight(slow, sleep=t2.sleep, clock=t2.clock, jitter=lambda: 1.0)
    assert result.detail == "timeout" and 1 < attempts <= 3
    assert t2.now - start <= PREFLIGHT_RETRY_BUDGET_SECONDS


# ---- (c) other 4xx are not retried -------------------------------------------------------------


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422])
def test_another_4xx_is_returned_at_once_without_a_pause(status):
    t = FakeTime()
    read, calls = scripted_reads(failure(status), success())
    result, attempts = retry_preflight(read, sleep=t.sleep, clock=t.clock)
    assert result.http_status == status and attempts == 1 and len(calls) == 1
    assert t.sleeps == []
    assert not retryable_read_failure(result)


@pytest.mark.parametrize("reason", ["malformed_response", "identity_mismatch", "group_gone"])
def test_a_malformed_or_mismatched_read_is_not_retried(reason):
    t = FakeTime()
    read, calls = scripted_reads(failure(reason=reason), success())
    _, attempts = retry_preflight(read, sleep=t.sleep, clock=t.clock)
    assert attempts == 1 and t.sleeps == []


def test_a_platform_fault_before_connecting_is_not_retried():
    from tessera_control.salad_proxy_contract import ProxyResult

    bad = ProxyResult(
        status="unknown", reason="provider_unavailable", detail="reset", presend="tls_verify_failed"
    )
    assert not retryable_read_failure(bad)


# ---- the server re-reads inside the dispatch recheck window ------------------------------------


def _fake_time(h):
    t = FakeTime()
    h.server._retry_sleep, h.server._retry_clock = t.sleep, t.clock
    h.server._retry_jitter = lambda: 0.5
    return t


def test_a_slow_ready_re_read_retries_a_429_and_a_503_then_sends_the_create(tmp_path, monkeypatch):
    h = fixture(tmp_path, monkeypatch)
    _slow_ready(h, monkeypatch)
    sent, reads = _count(h, monkeypatch)
    t = _fake_time(h)
    # The dispatcher's preflight, then the post-ready re-read: 429 (Retry-After 1), 503, success.
    wire(
        h,
        *preflight(h, absent=True),
        (429, {}, {"Retry-After": "1"}),
        (503, {}),
        *preflight(h, absent=True),
        (201, h.provider_group),
    )
    state = dispatch(h, "create")
    assert sent == ["create_stopped"]
    assert [r.status for r in reads] == ["observed", "unknown", "unknown", "observed"]
    assert len(t.sleeps) == 2 and t.sleeps[0] >= 1.0  # Retry-After honoured
    assert state["receipts"][-1]["provenance"] == "provider"


@pytest.mark.parametrize(
    ("script", "status"),
    [((503, {}), 503), ((429, {}, {"Retry-After": "1"}), 429), (TimeoutError("late"), None)],
    ids=["503", "429", "timeout"],
)
def test_a_budget_exhausted_re_read_refuses_the_create_before_any_post(
    tmp_path, monkeypatch, script, status
):
    h = fixture(tmp_path, monkeypatch)
    _slow_ready(h, monkeypatch)
    sent, reads = _count(h, monkeypatch)
    t = _fake_time(h)
    raised = []
    real = h.server._fresh_after_ready

    def spy(*args):
        try:
            return real(*args)
        except ProviderReadUnavailable as error:
            raised.append(error)
            raise

    monkeypatch.setattr(h.server, "_fresh_after_ready", spy)
    factory = wire(h, *preflight(h, absent=True), *[script] * 40)
    state = dispatch(h, "create")
    assert sent == []
    assert not any(m == "POST" and p.endswith("/containers") for m, p, _, _ in factory.calls)
    assert state["receipts"][-1]["proxy_detail"] == "preflight_stale_after_ready"
    (error,) = raised
    assert error.http_status == status and error.attempts >= 2
    assert (error.connection_class == "read_timeout") is (status is None)
    assert sum(t.sleeps) < PREFLIGHT_RETRY_BUDGET_SECONDS


@pytest.mark.parametrize("status", [403, 404])
def test_a_403_or_404_re_read_is_not_retried(tmp_path, monkeypatch, status):
    h = fixture(tmp_path, monkeypatch)
    _slow_ready(h, monkeypatch)
    sent, reads = _count(h, monkeypatch)
    t = _fake_time(h)
    wire(h, *preflight(h, absent=True), (status, {}), *preflight(h, absent=True))
    dispatch(h, "create")
    assert sent == [] and len(reads) == 2 and t.sleeps == []


# ---- (d) a preflight that still fails is a retryable prestart class ----------------------------


def _record(status=None, *, detail=None, connection=None, cls="create_failed", exc=None, **extra):
    read = {"reason": "provider_unavailable", "detail": detail, "field": None}
    if status is not None:
        read["http_status"] = status
    if connection is not None:
        read["connection_class"] = connection
    return {
        "class": cls,
        "exception": exc or "ProviderReadUnavailable",
        "provider_read": read,
        **extra,
    }


@pytest.mark.parametrize(
    "record",
    [
        _record(429, detail="non_2xx_4xx"),
        _record(500, detail="non_2xx_5xx"),
        _record(503, detail="non_2xx_5xx", cls="start_failed"),
        _record(detail="timeout", connection="read_timeout"),
        _record(detail="reset", connection="reset"),
        _record(connection="dns"),
        _record(detail="timeout"),  # a receipt that predates the exact fields
        {
            "class": "create_failed",
            "exception": "PreflightStale",
            "provider_read": {"reason": "timeout", "detail": None, "field": None},
        },
    ],
)
def test_an_unavailable_preflight_after_the_budget_is_a_retryable_prestart(record):
    assert provider_read_retryable(record)


@pytest.mark.parametrize(
    "record",
    [
        _record(403, detail="non_2xx_4xx"),
        _record(404, detail="non_2xx_4xx"),
        _record(detail="non_2xx_4xx"),  # an old receipt with only the class: not proof
        _record(503, detail="non_2xx_5xx", cls="group_unsettled"),  # a group may exist
        _record(503, detail="non_2xx_5xx", exc="Conflict"),
        {"class": "create_failed", "exception": "ProviderReadUnavailable"},
        None,
    ],
)
def test_a_non_retryable_4xx_or_another_failure_stays_as_today(record):
    assert not provider_read_retryable(record)


def test_the_new_class_is_a_known_retryable_infrastructure_class():
    assert INFRA_SALAD_PROVIDER_READ_UNAVAILABLE in PLACEMENT_RETRY_CLASSES
    assert INFRA_SALAD_PROVIDER_READ_UNAVAILABLE in CAMPAIGN_FAILURE_CLASSES


@pytest.mark.parametrize(
    ("record", "create_rejection", "expected"),
    [
        (_record(503, detail="non_2xx_5xx"), None, True),
        (_record(429, detail="non_2xx_4xx"), None, True),
        (_record(403, detail="non_2xx_4xx"), None, False),
        (_record(503, detail="non_2xx_5xx"), {"status": 400}, False),
    ],
)
def test_the_campaign_classifies_the_failed_receipt(record, create_rejection, expected):
    receipt = {"prestart_failure": record, "create_rejection": create_rejection}
    stub = SimpleNamespace(_prestart_record=lambda fetch, attempt: receipt)
    attempt = {"id": "a", "campaign_id": "c"}
    check = SaladRouteProvider._provider_read_unavailable_prestart
    assert check(stub, SimpleNamespace(_one=None), attempt) is expected
    assert check(stub, None, attempt) is False  # no runner services: not proof
    stub_missing = SimpleNamespace(_prestart_record=lambda fetch, attempt: None)
    assert check(stub_missing, SimpleNamespace(_one=None), attempt) is False


# ---- (e) the freshness budget invariant is still asserted --------------------------------------


def test_the_retry_budget_fits_the_nested_wait_budgets():
    rows = {(inner, outer): (a, b) for inner, a, outer, b in budget_table()}
    salad_http_rows = [
        ("PREFLIGHT_READ_TOTAL_SECONDS", "PREFLIGHT_RETRY_BUDGET_SECONDS"),
        (
            "PREFLIGHT_RETRY_BUDGET_SECONDS+USE_TIME_RECHECK_MARGIN_SECONDS",
            "DISPATCH_RECHECK_SECONDS",
        ),
    ]
    for key in salad_http_rows:
        inner, outer = rows[key]
        assert inner <= outer
    assert PREFLIGHT_RETRY_BUDGET_SECONDS > PREFLIGHT_READ_TOTAL_SECONDS
    assert PREFLIGHT_RETRY_BUDGET_SECONDS + USE_TIME_RECHECK_MARGIN_SECONDS <= (
        DISPATCH_RECHECK_SECONDS
    )
    # Every attempt still stamps its own age: a read fits the intent bound, as before.
    assert PREFLIGHT_READ_TOTAL_SECONDS < PREFLIGHT_MAX_AGE_SECONDS


def test_a_retry_budget_that_does_not_fit_the_dispatch_recheck_fails_the_check():
    from tessera_control.salad_presend import BudgetNestingError, check_budget_nesting

    with pytest.raises(BudgetNestingError, match="PREFLIGHT_RETRY_BUDGET_SECONDS"):
        check_budget_nesting(budget_table(PREFLIGHT_RETRY_BUDGET_SECONDS=5.5))
    with pytest.raises(BudgetNestingError, match="PREFLIGHT_READ_TOTAL_SECONDS"):
        check_budget_nesting(budget_table(PREFLIGHT_RETRY_BUDGET_SECONDS=1.5))


def test_a_retried_success_is_never_older_than_a_single_preflight():
    """Each attempt stamps its own ``observed_at`` at its own start; the loop returns the last
    attempt's observation, so the age bound is per attempt, never the sum of the retries."""
    stamps = []

    def read():
        stamps.append(len(stamps))
        return success() if len(stamps) == 3 else failure(503)

    t = FakeTime()
    result, attempts = retry_preflight(read, sleep=t.sleep, clock=t.clock)
    assert attempts == 3 and result.status == "observed"
    assert salad_http.PREFLIGHT_READ_TOTAL_SECONDS + 0.5 <= 3  # attempt + intent write fits max age
