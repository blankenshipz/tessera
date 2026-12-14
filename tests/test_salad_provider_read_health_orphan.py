"""A never-bound recovering frame's name read is not provider read-health (ADR 0309).

A create refused before the provider call leaves a reserved, recovering frame with no
provider group. The guardian reads that reserved name every pass and gets the expected
"not found". That answer is not a failed provider read: it is tried once per pass and moves
neither side of the ADR 0298 record, so the executor does not defer launches on it. A real
read failure (a bound frame's read, the rate read) still counts and still defers.

Real guardian service and store on a fake provider; no network.
"""

from __future__ import annotations

import pytest

pytest.importorskip("cryptography")
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: F401
from test_campaign_salad_executor import item
from test_lost_create_full_list_clock import PASS_SECONDS, _lost
from test_salad_runtime_window_capacity import BoundedControl, _bounds, _details, _harness

from tessera_control import salad_safety_service as sss
from tessera_control.campaign_salad_executor import provider_reads_unreadable
from tessera_control.salad_server import CapacityAnswer


def _counted_sends(s):
    """Count every exact provider send the guardian makes, by request kind."""
    calls = []
    send = s._send

    def counted(row, action, provider_id):
        calls.append(action)
        return send(row, action, provider_id)

    s._send = counted
    return calls


def _orphan(tmp_path, passes=4):
    s, clock, provider, (body,) = _lost(tmp_path)
    calls = _counted_sends(s)
    row = s._row(body["reservation"])
    assert row["recovery"] and not row["provider_id"]
    for _ in range(passes):
        clock[0] += PASS_SECONDS
        s.loop()
    return s, clock, provider, body, calls


def test_the_orphan_name_read_is_not_counted_and_not_retried(tmp_path):
    s, clock, _provider, body, calls = _orphan(tmp_path)
    try:
        # (b) one exact name read per pass, never retried.
        assert calls.count("read_group") == 4
        assert s._row(body["reservation"])["provider_read_retries"] == 0
        # (a) the expected "not found" moves neither side of the record.
        block = s.provider_reads()
        assert block["failures_in_window"] == 0
        assert block["consecutive_failures"] == 0
        assert block["last_success_at"] == 100.0  # the reserve's rate read, never moved since
        assert provider_reads_unreadable(block) is None
        # The frame is still held: this change only stops the false health signal.
        assert s._row(body["reservation"])["recovery"] == 1
    finally:
        s.close()


def test_the_executor_launches_beside_the_orphan_frame(tmp_path):
    s, _clock, _provider, _body, _calls = _orphan(tmp_path)
    try:
        block = s.provider_reads()
    finally:
        s.close()
    control = BoundedControl(bounds=_bounds(remaining=10**6), capacity=CapacityAnswer(0, 2, block))
    h = _harness(tmp_path / "executor", control)
    control.items = [item("route_started")]
    log = h.executor.run_once()
    assert not [d for a, d in _details(log) if a == "route_deferred"]
    assert "mark_executing" in h.names() and len(h.runs) == 1


def test_a_failing_rate_read_beside_the_orphan_still_counts_and_defers(tmp_path):
    s, _clock, _provider, _body, _calls = _orphan(tmp_path)
    try:
        s.retry_sleep = lambda seconds: None

        def failing():
            raise TimeoutError("read timed out")

        with pytest.raises(ValueError, match="rate_unknown"):
            s._retrying_read(
                {},
                "rate_read_retries",
                failing,
                give_up=ValueError("rate_unknown"),
                failure_kind=sss.RATE_READ_KIND,
            )
        block = s.provider_reads()
    finally:
        s.close()
    assert block["failures_in_window"] >= 2 and block["consecutive_failures"] >= 2
    assert provider_reads_unreadable(block) is not None
    control = BoundedControl(bounds=_bounds(remaining=10**6), capacity=CapacityAnswer(0, 2, block))
    h = _harness(tmp_path / "executor", control)
    control.items = [item("route_started")]
    log = h.executor.run_once()
    deferred = [d for a, d in _details(log) if a == "route_deferred"]
    assert len(deferred) == 1 and deferred[0].startswith("provider_unreadable:")
    assert "mark_executing" not in h.names() and h.runs == []


def _bare(now):
    service = object.__new__(sss.SaladSafetyService)
    service.clock = lambda: now
    service.retry_windows = None
    service.retry_monotonic = lambda: 0.0
    service.retry_sleep = lambda seconds: None
    service._record_read_failure = lambda row, kind, code, error=None: None
    service.provider_read_last_success = None
    service.provider_read_consecutive_failures = 0
    service.provider_read_failure_times = []
    return service


def _failing_provider_read(service, row, *, health):
    tries = []

    def send(row, action, provider_id):
        tries.append(action)
        raise ValueError("provider_unknown")

    service._send = send
    with pytest.raises(ValueError, match="provider_unknown"):
        service._provider_read(row, health=health)
    return tries


def test_a_bound_frame_read_failure_still_counts_and_is_retried():
    service = _bare(1000.0)
    bound = dict(reservation=None, provider_id="a" * 32)
    tries = _failing_provider_read(service, bound, health=True)
    assert tries == ["read_instance"] * sss.PROVIDER_READ_ATTEMPTS
    block = service.provider_reads()
    assert block["failures_in_window"] == sss.PROVIDER_READ_ATTEMPTS
    assert provider_reads_unreadable(block) is not None


def test_only_the_health_free_read_is_tried_once_and_uncounted():
    service = _bare(1000.0)
    unbound = dict(reservation=None, provider_id=None)
    assert _failing_provider_read(service, unbound, health=False) == ["read_group"]
    assert service.provider_reads()["failures_in_window"] == 0
    # The same unbound read on the default path keeps the ADR 0298 behaviour.
    tries = _failing_provider_read(service, unbound, health=True)
    assert tries == ["read_group"] * sss.PROVIDER_READ_ATTEMPTS
    assert service.provider_reads()["failures_in_window"] == sss.PROVIDER_READ_ATTEMPTS
