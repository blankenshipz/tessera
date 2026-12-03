"""ADR 0238: the missed-poll clock covers a frame's worst tick interval under frame rotation.

Each pass starts one frame later, so once per cycle a frame moves from first in one pass to last
in the next: its two guardian ticks are one start-to-start gap plus most of a pass apart. With
four bound, running frames and passes near the admitted size, that interval is well over the
start-to-start gap but under the default missed-poll bound (frame_tick_interval_seconds), so no
healthy frame stops; a frame whose ticks really stop for longer than the bound still stops as
``missed_poll``. Guardian health reports the per-frame interval next to the pass gap. Fake
provider and clock only; no network."""

from __future__ import annotations

import pytest

pytest.importorskip("cryptography")
from test_guardian_ipc_drain import GROUPS, OPERATIONS, SlowProvider
from test_salad_safety_concurrent_frames import _body, _service

from tessera_control.salad_safety_service import (
    LIVENESS_BOUND_MAX_SECONDS,
    frame_tick_interval_seconds,
    unseen_run_gap_seconds,
)

FRAMES = 4
GAP = unseen_run_gap_seconds(FRAMES)
# A pass takes 92 s of the 108 s admitted gap (23 s a frame) and passes start 97 s apart: near
# the admitted size, never over it. The fake workload's running cap is 300 s, so three passes
# after the first fit inside it. Whole seconds: the fake provider's rate timestamps must not
# round past the fake clock.
FRAME_SECONDS = 23
PASS_START_TO_START = 97
assert FRAMES * FRAME_SECONDS < PASS_START_TO_START < GAP


def _four_running(tmp_path):
    provider = SlowProvider([0.0])
    service, clock, _ = _service(tmp_path, provider, max_open_billable_frames=FRAMES)
    provider.ticks = clock
    bodies = []
    for operation in OPERATIONS[:FRAMES]:
        body = _body(operation, clock[0], seconds=3600, workload_seconds=300)
        service.loop()
        service.admin(body)
        bodies.append(body)
    for body, group in zip(bodies, GROUPS, strict=True):
        service.admin(
            dict(
                operation="bind",
                reservation=body["reservation"],
                provider_id=group,
                allocation_id=None,
            )
        )
    provider.state = "running"
    clock[0] += 1
    service.loop()
    for body in bodies:
        service.admin(dict(operation="heartbeat", reservation=body["reservation"]))
    return service, clock, bodies


def _slow_frames(service, clock, bodies, skip=None, frame_seconds=FRAME_SECONDS):
    """Each frame's tick takes FRAME_SECONDS; a live controller's heartbeats are answered
    between frames (as the IPC drain does). ``skip`` names a frame whose tick is not run."""
    real = service._loop_frame
    order = []

    def loop_frame(reservation, now):
        order.append(reservation)
        if not skip or reservation != skip[0]:
            real(reservation, now)
        clock[0] += frame_seconds
        service.mark_loop_live()  # as the drain does before serving a call between frames
        for body in bodies:
            try:
                service.admin(dict(operation="heartbeat", reservation=body["reservation"]))
            except ValueError as error:
                # Only a frame already stopping refuses its heartbeat (``stop_only``).
                assert str(error) == "stop_only"

    service._loop_frame = loop_frame
    return order


def _passes(service, clock, count, spacing=PASS_START_TO_START):
    for _ in range(count):
        started = clock[0]
        service.loop()
        clock[0] = started + spacing


def _causes(service, bodies):
    return [
        tuple(
            service.db.execute(
                "SELECT stop_cause, recovery FROM reservations WHERE reservation=?",
                (body["reservation"],),
            ).fetchone()
        )
        for body in bodies
    ]


def test_the_frame_interval_is_twice_the_gap_and_within_the_ceiling():
    for frames in range(1, FRAMES + 1):
        assert frame_tick_interval_seconds(frames) == 2 * unseen_run_gap_seconds(frames)
        assert frame_tick_interval_seconds(frames) <= LIVENESS_BOUND_MAX_SECONDS


def test_rotation_over_many_passes_near_the_admitted_size_stops_no_healthy_frame(tmp_path):
    service, clock, bodies = _four_running(tmp_path)
    try:
        assert service.missed_poll_seconds == frame_tick_interval_seconds(FRAMES) == 2 * GAP
        order = _slow_frames(service, clock, bodies)
        _passes(service, clock, 3)  # each pass boundary moves one frame from first to last
        assert len(set(order)) == FRAMES and len(order) == 3 * FRAMES
        assert _causes(service, bodies) == [(None, 0)] * FRAMES
        for operation in OPERATIONS[:FRAMES]:
            status = service.guardian.status(operation)
            assert status["status"] == "armed", status
            assert status.get("stop_cause") is None
        metrics = service.pass_metrics()
        # The start-to-start gap stays within the admitted one: not a pass finding.
        assert metrics["max_pass_gap_seconds"] <= GAP
        assert metrics["passes_over_gap"] == 0
        # The rotated frame's interval is over that gap (the old default would have stopped it)
        # and within the per-frame bound reported next to it.
        assert GAP < metrics["max_frame_tick_seconds"] <= metrics["frame_tick_bound_seconds"]
        assert metrics["frame_tick_bound_seconds"] == 2 * GAP
        assert metrics["frame_ticks_over_bound"] == 0
        assert metrics["last_pass_max_frame_tick_seconds"] is not None
    finally:
        service.close()


def test_a_frame_whose_ticks_stop_past_the_bound_still_stops_as_a_missed_poll(tmp_path):
    service, clock, bodies = _four_running(tmp_path)
    try:
        skip = [bodies[1]["reservation"]]
        # Short passes, so the other frames are polled well inside the bound and the route's
        # running cap is not reached first.
        _slow_frames(service, clock, bodies, skip=skip, frame_seconds=4)
        # Skip that frame's ticks for longer than the bound (heartbeats stay fresh throughout).
        _passes(service, clock, 4, spacing=60)
        assert 4 * 60 > service.missed_poll_seconds
        skip[0] = None
        _passes(service, clock, 1, spacing=60)
        causes = _causes(service, bodies)
        assert causes[1][1] == 1
        assert service.guardian.status(OPERATIONS[1])["stop_cause"] == "missed_poll"
        assert [c for i, c in enumerate(causes) if i != 1] == [(None, 0)] * (FRAMES - 1)
    finally:
        service.close()


def test_a_pass_gap_past_the_frame_bound_is_counted_in_health_and_stops_as_a_missed_poll(
    tmp_path,
):
    service, clock, bodies = _four_running(tmp_path)
    try:
        # The controller stays live (heartbeats just before the pass), but no pass runs for
        # longer than the per-frame bound: every frame's tick interval is past it.
        clock[0] += service.missed_poll_seconds + 1
        service.mark_loop_live()
        for body in bodies:
            service.admin(dict(operation="heartbeat", reservation=body["reservation"]))
        service.loop()
        metrics = service.pass_metrics()
        assert metrics["frame_ticks_over_bound"] == FRAMES
        assert metrics["max_frame_tick_seconds"] > metrics["frame_tick_bound_seconds"]
        assert {service.guardian.status(op)["stop_cause"] for op in OPERATIONS[:FRAMES]} == {
            "missed_poll"
        }
    finally:
        service.close()
