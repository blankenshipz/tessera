"""The limiter inside the guardian service (v0.150.0 lane 5). Fake provider and clocks only.

The fake transport has no ``attach``, so it never feeds the limiter; each test fills the
limiter's window directly (its clock is the service's fake clock).
"""

from __future__ import annotations

import threading

import pytest

pytest.importorskip("cryptography")
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from test_salad_safety_service import GROUP, Provider, make_service, reservation  # noqa: E402

from tessera_control.salad_limiter import SaladLimiter  # noqa: E402
from tessera_control.salad_safety_service import (  # noqa: E402
    EVENTS_READ_WAIT_SECONDS,
    LIMITER_P1_WAIT_SECONDS,
    POLL_MAX_DEFER_SECONDS,
    ProviderUnknown,
    validate_guardian_config,
    validate_service_parameters,
)


@pytest.fixture
def case(tmp_path):
    """A bound, running frame on a 300 s route, with a limiter on the service's fake clock."""
    tmp_path.chmod(0o700)
    clock = [100.0]
    provider = Provider()
    service = make_service(
        tmp_path, lambda: clock[0], ec.generate_private_key(ec.SECP256R1()), provider
    )
    service.retry_sleep = lambda _: None
    service.limiter = SaladLimiter(150, clock=lambda: clock[0])
    body = reservation(seconds=300)
    service.loop()
    service.admin(body)
    service.admin(
        dict(
            operation="bind", reservation=body["reservation"], provider_id=GROUP, allocation_id=None
        )
    )
    provider.state = "running"
    service.loop()
    yield service, body, clock, provider
    service.close()


def _fill(service, clock, count, age=50.0):
    """``count`` sends ``age`` seconds ago (inside the 60 s window, outside the 10 s burst)."""
    service.limiter._sends.extend([clock[0] - age] * count)


def _last_poll(service, body):
    return service.guardian.db.execute(
        "SELECT last_poll, read_fail_since FROM assignments WHERE operation=?",
        (body["proposal"]["operation_id"],),
    ).fetchone()


def _reads(provider):
    return sum(1 for call in provider.calls if call != "gpu_class")


def _beat(service, body):
    service.admin(dict(operation="heartbeat", reservation=body["reservation"]))


def test_a_stop_is_sent_at_once_with_the_window_full(case):
    service, body, clock, provider = case
    _fill(service, clock, 400, age=1.0)  # far past every class's threshold and the burst bound
    assert not service.limiter.admit("P1")
    with service.db:
        service.db.execute(
            "UPDATE reservations SET recovery=1 WHERE reservation=?", (body["reservation"],)
        )
    clock[0] += 5
    service.loop()
    assert "stop" in provider.calls


def test_a_deferred_poll_is_not_a_failed_read_and_does_not_move_last_poll(case):
    service, body, clock, provider = case
    clock[0] += 5
    service.loop()
    _beat(service, body)
    before, calls = _last_poll(service, body), _reads(provider)
    _fill(service, clock, 125)  # no P2 room, P1 room left
    clock[0] += 5
    service.loop()
    assert _reads(provider) == calls  # the tick was skipped
    assert _last_poll(service, body) == before and before[1] is None
    status = service.guardian.status(body["proposal"]["operation_id"])
    assert status["stop_cause"] is None and "poststart_read_retries" not in status
    assert service.limiter.stats()["deferred"]["P2"] == 1


def test_a_poll_deferred_past_twenty_seconds_is_promoted(case):
    service, body, clock, provider = case
    last = _last_poll(service, body)[0]
    _fill(service, clock, 125, age=1.0)
    calls = _reads(provider)
    while clock[0] - last < POLL_MAX_DEFER_SECONDS:
        clock[0] += 5
        service.loop()
        if clock[0] - last < POLL_MAX_DEFER_SECONDS:
            assert _reads(provider) == calls
    assert _reads(provider) > calls
    assert service.limiter.stats()["promoted_polls"] >= 1
    assert _last_poll(service, body)[0] == clock[0]


def test_no_poll_is_deferred_when_the_measured_pass_pace_is_slow(case):
    service, body, clock, provider = case
    _fill(service, clock, 125)
    clock[0] += 5
    service.last_pass_gap_seconds = service.missed_poll_seconds / 2  # no room for a skip
    calls = _reads(provider)
    assert service._poll_rate_decision(service._row(body["reservation"]), clock[0]) == "promote"
    # Through the loop: the pass measures its own pace (a 5 s gap), so a bound with less
    # than ``since + 2 * 5 + 10`` of room sends the poll instead of skipping it.
    service.missed_poll_seconds = 24.0
    service.loop()
    assert _reads(provider) > calls
    assert service.limiter.stats()["deferred"]["P2"] == 0


def test_deadline_and_heartbeat_silence_fire_while_polls_are_deferred(case):
    service, body, clock, provider = case
    _fill(service, clock, 125, age=1.0)
    clock[0] += service.heartbeat_silence_seconds + 1  # no beat: silence
    service.loop()
    row = service._row(body["reservation"])
    assert row["recovery"] == 1
    clock[0] += 5
    service.loop()
    assert "stop" in provider.calls


def test_bind_and_ready_wait_at_most_one_second_then_refuse_as_transient(case):
    service, body, clock, provider = case
    mono, slept = [0.0], []

    def sleep(seconds):
        slept.append(seconds)
        mono[0] += seconds

    service.limiter_sleep, service.limiter_monotonic = sleep, lambda: mono[0]
    _fill(service, clock, 145, age=1.0)  # no P1 room
    assert service.retry_windows is None
    with pytest.raises(ProviderUnknown) as raised:
        service._limit_wait("P1")
    assert raised.value.reason == "provider_unavailable" and raised.value.detail == "rate_deferred"
    assert sum(slept) <= LIMITER_P1_WAIT_SECONDS + 0.05
    # A strict price read outside a pass (the heartbeat's) is refused the same way.
    calls = provider.calls.count("gpu_class")
    service._shared_prices = {}
    slept.clear()
    row = service._row(body["reservation"])
    with pytest.raises(ValueError):
        service._read_rate(row, service._price_key(row))
    assert sum(slept) <= LIMITER_P1_WAIT_SECONDS + 0.05  # its retries do not wait again
    assert provider.calls.count("gpu_class") == calls
    assert service.limiter.stats()["deferred"]["P1"] >= 2
    # P0 never waits.
    slept.clear()
    service._limit_wait("P0")
    assert slept == []


def test_no_limiter_sleep_happens_inside_a_pass(case):
    service, body, clock, provider = case

    def sleep(_):
        raise AssertionError("limiter slept inside a pass")

    service.limiter_sleep = sleep
    _fill(service, clock, 400, age=1.0)
    for _ in range(6):
        clock[0] += 5
        service.loop()
    assert service.retry_windows is None


def test_an_open_breaker_still_ends_a_running_frame_after_sixty_seconds_of_failed_reads(case):
    service, body, clock, provider = case
    for _ in range(5):
        service.limiter.note_result("5xx")
    assert service.limiter.stats()["state"] == "open"
    provider.read_failures = 10**6
    operation = body["proposal"]["operation_id"]
    start = clock[0]
    while clock[0] - start < 200:
        clock[0] += 5
        service.loop()
        _beat_quietly(service, body)
        if service.guardian.status(operation)["stop_cause"] is not None:
            break
    status = service.guardian.status(operation)
    assert status["stop_cause"] == "provider_unavailable" and "stop" in provider.calls
    assert clock[0] - start <= 60 + 20 + 15


def _beat_quietly(service, body):
    try:
        _beat(service, body)
    except ValueError:
        pass


def _stop_and_read_events(service, body):
    """Cancel the frame, run the pass that stops it (which starts the one events read), wait
    for the read's own thread and record its result. Returns the recorded outcome."""
    service.admin(dict(operation="cancel", reservation=body["reservation"]))
    service.loop()
    for thread in list(service._start_events_threads):
        thread.join(10)
    service._drain_start_events()
    status = service.guardian.status(body["proposal"]["operation_id"])
    return status.get("start_events", {}).get("outcome")


@pytest.mark.parametrize("window", [100, 110, 135])
def test_the_events_read_is_sent_at_the_target_load(case, window):
    """Review S2: the 60 s window at or above L - 50 (no P3 room) no longer skips the one
    post-stop events read; it is binding (P1) and is sent, counted and recorded."""
    service, body, clock, provider = case
    _fill(service, clock, window)
    assert not service.limiter.admit("P3") and service.limiter.admit("P1")
    before = provider.calls.count("read_events")  # the exit watch's own reads while it ran
    outcome = _stop_and_read_events(service, body)
    assert provider.calls.count("read_events") == before + 1
    assert outcome is not None  # a closed outcome is on the frame record
    assert service._limit_class("events") == "P1"
    assert service.limiter.stats()["deferred"]["P1"] == 0


def test_an_events_read_with_no_slot_is_recorded_unavailable_never_silently_lost(case):
    """Review S2: with no P1 room for the whole bounded wait the read is not sent, and the
    frame record says so with the closed outcome ``unavailable`` (a deferred P1 is counted)."""
    service, body, clock, provider = case
    mono, slept = [0.0], []

    def sleep(seconds):
        slept.append(seconds)
        mono[0] += seconds

    service.limiter_sleep, service.limiter_monotonic = sleep, lambda: mono[0]
    _fill(service, clock, 150, age=1.0)  # the window is full: no P1 slot
    before = provider.calls.count("read_events")
    outcome = _stop_and_read_events(service, body)
    assert provider.calls.count("read_events") == before
    assert outcome == "unavailable"
    assert service.limiter.stats()["deferred"]["P1"] == 1
    assert EVENTS_READ_WAIT_SECONDS <= sum(slept) <= 21
    # The single attempt is spent: a later pass does not read it either.
    service.limiter._sends.clear()
    service._read_start_events(body["reservation"])
    assert service._start_events_threads == []
    assert provider.calls.count("read_events") == before


def test_an_events_read_waits_for_a_slot_off_the_loop_thread(case):
    """The wait happens on the read's own thread: the pass returns without sleeping, and the
    read is sent once the window has room again."""
    service, body, clock, provider = case
    mono, slept = [0.0], []

    def sleep(seconds):
        slept.append((threading.current_thread().name, seconds))
        mono[0] += seconds
        if len(slept) == 3:
            service.limiter._sends.clear()

    service.limiter_sleep, service.limiter_monotonic = sleep, lambda: mono[0]
    _fill(service, clock, 150, age=1.0)
    before = provider.calls.count("read_events")
    outcome = _stop_and_read_events(service, body)
    assert provider.calls.count("read_events") == before + 1 and outcome is not None
    assert len(slept) == 3 and {name for name, _ in slept} == {"start-events-read"}


@pytest.mark.parametrize(
    ("outcome", "stale", "wire"),
    [("2xx", False, 1), ("2xx", True, 2), ("timeout", True, 2), ("connect", True, 1)],
)
def test_a_stale_resend_is_counted_as_two_requests(case, outcome, stale, wire):
    """Review S5: the transport reports one request whose stale first attempt was resent; the
    limiter window and the call counter count both. A resend that never connected is one."""
    service, _, clock, _ = case
    flags = {"html": False, "reused": stale, "stale_retry": stale, "retry_after": None}
    window = service.limiter.stats()["in_window_60s"]
    total = service.call_stats.snapshot(clock[0])["total"]
    service._call_observer("read_group")("read_group", outcome, 0.05, flags)
    assert service.limiter.stats()["in_window_60s"] == window + wire
    calls = service.call_stats.snapshot(clock[0])
    assert calls["total"] == total + wire and calls["sliding_60s"] >= wire
    assert calls["stale_reconnects_total"] == int(stale)


def test_the_setting_is_validated_with_a_closed_name(tmp_path):
    assert validate_service_parameters(salad_requests_per_minute=150) is not None
    for bad in (30, 59, 221, True, 150.5, "150"):
        with pytest.raises(ValueError, match="^invalid_salad_requests_per_minute$"):
            validate_service_parameters(salad_requests_per_minute=bad)
    base = {
        "state_directory": "/x",
        "credential_directory": "/x",
        "credential_reference": "credential-ref:salad-guardian",
        "credential_version": 1,
        "organization_ids": {"acme": "org"},
        "destination": "d",
        "listen_host": "127.0.0.1",
        "listen_port": 9443,
        "tls_certificate": "/x",
        "tls_key": "/x",
        "admin_token_file": "/x",
    }
    assert "salad_requests_per_minute" not in validate_guardian_config(base)  # default 150
    params = validate_guardian_config(base | {"salad_requests_per_minute": 200})
    assert params["salad_requests_per_minute"] == 200
    for bad in (30, 59, 221, 1.5, True, "150"):
        with pytest.raises(ValueError) as caught:
            validate_guardian_config(base | {"salad_requests_per_minute": bad})
        assert str(caught.value) in {
            "invalid_salad_requests_per_minute",
            "invalid_config_value: salad_requests_per_minute",
        }


def _accrued(service, body):
    return service._row(body["reservation"])["accrued_cents"]


def _run_and_stop(service, body, clock, fill):
    """15 s of passes (with or without a full P2 window), then a stop; the accrued charge."""
    if fill:
        _fill(service, clock, 125, age=1.0)
    for _ in range(3):
        clock[0] += 5
        service.loop()
        _beat(service, body)
    service.limiter._sends.clear()
    with service.db:
        service.db.execute(
            "UPDATE reservations SET recovery=1 WHERE reservation=?", (body["reservation"],)
        )
    for _ in range(4):
        clock[0] += 5
        service.loop()
    return _accrued(service, body)


def test_accrual_while_polls_are_deferred_equals_accrual_without_the_limiter(tmp_path):
    charges, deferred = [], []
    for fill in (False, True):
        path = tmp_path / str(fill)
        path.mkdir()
        gen = case.__wrapped__(path)
        service, body, clock, provider = next(gen)
        try:
            charges.append(_run_and_stop(service, body, clock, fill))
            deferred.append(service.limiter.stats()["deferred"]["P2"])
        finally:
            gen.close()
    assert deferred[0] == 0 and deferred[1] >= 1
    assert charges[1] >= charges[0] and charges[0] is not None
    assert charges[1] == charges[0]  # accrual runs by the clock, not by polls
