"""v0.150.0 lane 3: the pass-time model (``EXTRA_FRAME_PASS_REQUESTS``) is true again.

The re-derivation harness: every frame turn of ``_loop_frame`` is run against the shared fake
provider, each provider action is weighted by the HTTP requests it makes on the wire (a stop is
an identity GET plus the POST; an instance observe is a group GET plus an instances GET), and
every request is charged its full transport deadline. A later change to a deadline or to what a
turn does must keep this file green. Fake provider and clock only; no network."""

from __future__ import annotations

import pytest

pytest.importorskip("cryptography")
from test_salad_safety_concurrent_frames import _bind, _reserve, _service
from test_salad_safety_service import GROUP

from tessera_control.salad_safety_service import (
    CHUNK_REQUEST_SECONDS,
    EXTRA_FRAME_PASS_REQUESTS,
    EXTRA_FRAME_PASS_SECONDS,
    LOOP_PASS_ALLOWANCE_SECONDS,
    MAX_OPEN_BILLABLE_FRAMES_LIMIT,
    PROVIDER_READ_SECONDS,
    UNIX_ADMIN_BUDGET_SECONDS,
    UNIX_ADMIN_FRAME_SECONDS,
    unseen_run_gap_seconds,
)

# HTTP requests each provider action makes on the wire (salad_http): a stop is the identity GET
# plus the POST; read_instance is the group GET plus the instances GET; read_absence is the
# exact-name GET plus the list GET.
WIRE_REQUESTS = {
    "gpu_class": 1,
    "read_group": 1,
    "read_instance": 2,
    "stop": 2,
    "read_absence": 2,
    "list_groups": 1,
    "read_name": 1,
}
# Off the loop thread (a short-lived daemon thread under its own deadline): not pass time.
OFF_LOOP = {"read_events", "read_logs"}
FRAMES = range(1, MAX_OPEN_BILLABLE_FRAMES_LIMIT + 1)


def _requests(calls, *, price=False):
    """Wire requests of a turn's loop-thread calls; with ``price`` the turn is charged its own
    price read even when the fake took the price from elsewhere (the worst mix)."""
    loop = [call for call in calls if call not in OFF_LOOP]
    return sum(WIRE_REQUESTS[call] for call in loop) + (price and "gpu_class" not in loop)


def _cold(service, reservation):
    """The worst mix: this frame's price read is due and no shared price is cached."""
    service.next_rate[reservation] = 0
    service._shared_prices.clear()
    service.next_poll[reservation] = 0
    service.next_close_check.pop(reservation, None)


def _stopping_turn(tmp_path):
    """A bound frame whose tick observes and stops while its allocation is uncertain: the
    turn that used to add the close check's reads on top of the stop."""
    service, clock, provider = _service(tmp_path)
    body = _reserve(service, clock, "a" * 32)
    _bind(service, body)
    reservation = body["reservation"]
    row = service._row(reservation)
    status = dict(status="unknown", allocation_uncertain=True)
    closes = []

    def tick(operation):
        # The guardian's worst tick: an exact observe, then the stop it decides on.
        service._send(service._row(reservation), "read_instance", GROUP)
        service._send(service._row(reservation), "stop", GROUP)

    service.guardian.tick = tick
    service.guardian.status = lambda operation: dict(status)
    service.guardian.arm = lambda *args, **kwargs: None
    service._close_uncertain_stopped = lambda row: closes.append(row["reservation"])
    service._watch_container_exit = lambda reservation: None
    service._read_start_events = lambda reservation: None
    return service, clock, provider, reservation, row, closes


def _turn(service, clock, provider, reservation):
    _cold(service, reservation)
    del provider.calls[:]
    service._loop_frame(reservation, clock[0])
    return list(provider.calls)


def test_the_model_is_five_requests_inside_the_pinned_sixteen_seconds():
    assert EXTRA_FRAME_PASS_REQUESTS == 5
    assert EXTRA_FRAME_PASS_SECONDS == 16.0
    assert EXTRA_FRAME_PASS_REQUESTS * PROVIDER_READ_SECONDS <= EXTRA_FRAME_PASS_SECONDS
    assert [unseen_run_gap_seconds(n) for n in FRAMES] == [60 + 16 * (n - 1) for n in FRAMES]


def test_a_close_check_never_shares_a_turn_with_a_stop(tmp_path):
    service, clock, provider, reservation, _, closes = _stopping_turn(tmp_path)
    try:
        calls = _turn(service, clock, provider, reservation)
        assert "stop" in calls and closes == []
        # No stop in the next turn: the throttled close check runs then.
        service.guardian.tick = lambda operation: service._send(
            service._row(reservation), "read_instance", GROUP
        )
        clock[0] += 5
        calls = _turn(service, clock, provider, reservation)
        assert "stop" not in calls and closes == [reservation]
    finally:
        service.close()


def test_no_turn_makes_more_than_the_modelled_requests(tmp_path):
    service, clock, provider, reservation, _, _ = _stopping_turn(tmp_path)
    try:
        calls = _turn(service, clock, provider, reservation)
        assert calls.count("gpu_class") <= 1
        assert _requests(calls, price=True) <= EXTRA_FRAME_PASS_REQUESTS
    finally:
        service.close()


def _unbound_recovering(tmp_path):
    service, clock, provider = _service(tmp_path)
    body = _reserve(service, clock, "b" * 32)
    reservation = body["reservation"]
    with service.db:
        service.db.execute("UPDATE reservations SET recovery=1 WHERE reservation=?", (reservation,))
    ticks = []
    real_tick = service.guardian.tick

    def tick(operation):
        ticks.append(operation)
        return real_tick(operation)

    service.guardian.tick = tick
    return service, clock, provider, reservation, ticks


def test_a_probe_that_binds_leaves_the_tick_to_the_next_pass(tmp_path):
    service, clock, provider, reservation, ticks = _unbound_recovering(tmp_path)
    try:
        calls = _turn(service, clock, provider, reservation)
        assert service._row(reservation)["provider_id"]  # the probe bound the group
        assert ticks == [] and service.next_poll[reservation] == 0
        assert _requests(calls, price=True) <= 3  # price read plus the probe's exact read
        clock[0] += 5
        service.next_rate[reservation] = clock[0] + 5  # the price is fresh now
        del provider.calls[:]
        service._loop_frame(reservation, clock[0])
        assert len(ticks) == 1  # the next pass ticks it
        assert _requests(provider.calls, price=True) <= EXTRA_FRAME_PASS_REQUESTS
    finally:
        service.close()


@pytest.mark.parametrize("frames", list(FRAMES))
def test_worst_case_pass_fits_the_modelled_allowance_for_every_frame_count(tmp_path, frames):
    # Every frame's turn is the measured worst turn, each request a full transport deadline.
    service, clock, provider, reservation, _, _ = _stopping_turn(tmp_path)
    try:
        calls = _turn(service, clock, provider, reservation)
        measured = _requests(calls, price=True) * PROVIDER_READ_SECONDS
    finally:
        service.close()
    provider_time = frames * measured
    assert (
        provider_time <= (LOOP_PASS_ALLOWANCE_SECONDS - 1) + (frames - 1) * EXTRA_FRAME_PASS_SECONDS
    )
    assert (
        UNIX_ADMIN_FRAME_SECONDS
        + UNIX_ADMIN_BUDGET_SECONDS
        + CHUNK_REQUEST_SECONDS
        + LOOP_PASS_ALLOWANCE_SECONDS
        + (frames - 1) * EXTRA_FRAME_PASS_SECONDS
        <= unseen_run_gap_seconds(frames)
    )


def test_the_modelled_pass_plus_ipc_and_https_fits_the_admitted_gap():
    for frames in FRAMES:
        measured = LOOP_PASS_ALLOWANCE_SECONDS + (frames - 1) * (
            EXTRA_FRAME_PASS_REQUESTS * PROVIDER_READ_SECONDS
        )
        assert (
            UNIX_ADMIN_FRAME_SECONDS + UNIX_ADMIN_BUDGET_SECONDS + CHUNK_REQUEST_SECONDS + measured
            <= unseen_run_gap_seconds(frames)
        )
