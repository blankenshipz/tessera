"""B3 (liveness): the executor never resends an old guardian reading as if it were current.

Fakes only, in the patterns of test_lease_at_executor_admission.py.
"""

from __future__ import annotations

from datetime import timedelta

from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_campaign_salad_executor import item
from test_lease_at_executor_admission import NOW, LedgerControl, _executor, _leases
from test_salad_executor_concurrent_routes import ConcurrentControl, GatedRunner

from tessera_control.campaign_salad_executor import GUARDIAN_SAMPLE_MAX_AGE_SECONDS


class GuardianControl(LedgerControl):
    def __init__(self, count, capacity):
        super().__init__(count)
        self.capacity = capacity
        self.reports = []
        self.set_route_capacity = lambda report: self.reports.append(dict(report))

    def guardian_capacity(self, route_id):
        return self.capacity

    def mark_executing(self, attempt_id):  # no lease was taken by this fake's own ledger
        ConcurrentControl.mark_executing(self, attempt_id)


def _stamp(clock_seconds):
    return (NOW + timedelta(seconds=clock_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_a_stale_full_reading_is_never_resent_and_a_fresh_item_is_leased(tmp_path):
    control = GuardianControl(0, capacity=(1, 1))
    control.items = [item("route_started", attempt_id="att_1", route_id="route_1")]
    executor = _executor(tmp_path, control, GatedRunner(), 2)
    executor.run_once()  # the launch check reads the guardian: full, so the route is deferred
    assert executor._guardian_seen == (1, 1)
    executor._send_heartbeat()
    assert control.reports[-1]["guardian_open_frames"] == 1
    assert control.reports[-1]["guardian_sampled_at"] == _stamp(0)

    control.items = []  # the attempt was requeued: no route is listed or in flight any more
    control.clock = 30
    executor._send_heartbeat()
    assert control.reports[-1]["guardian_sampled_at"] == _stamp(0)  # honest age, not "now"

    control.clock = GUARDIAN_SAMPLE_MAX_AGE_SECONDS + 1
    executor._send_heartbeat()
    last = control.reports[-1]
    assert last["guardian_open_frames"] is None
    assert last["guardian_max_open_frames"] is None
    assert last["guardian_sampled_at"] is None

    # A fresh item is leased: the stale full reading does not gate anything.
    control.items = [
        item(
            "awaiting_lease",
            attempt_id="att_9",
            grant_id="grant_9",
            admitted_attempt_id="adm_9",
            route_id=None,
            operation_id=None,
        )
    ]
    control.pending = {"grant_9"}
    executor.run_once()
    assert [c[1] for c in _leases(control)] == ["grant_9"]


def test_an_in_flight_route_gives_a_fresh_sample_with_room(tmp_path):
    control = GuardianControl(0, capacity=(0, 2))
    control.items = [item("route_started", attempt_id="att_1", route_id="route_1")]
    runner = GatedRunner()
    executor = _executor(tmp_path, control, runner, 2)
    executor.run_once()  # launches route_1
    runner.wait_started("route_1")
    control.capacity = (1, 2)
    control.clock = 500
    executor._send_heartbeat()
    last = control.reports[-1]
    assert (last["guardian_open_frames"], last["guardian_max_open_frames"]) == (1, 2)
    assert last["guardian_sampled_at"] == _stamp(500)
    runner.finish(executor, "route_1")
    executor.run_once()


def test_a_fresh_limit_never_keeps_an_old_open_frame_count_alive(tmp_path):
    control = GuardianControl(0, capacity=None)
    executor = _executor(tmp_path, control, GatedRunner(), 2)
    executor._guardian_seen, executor._guardian_sampled_at = (2, 2), control.now()
    control.clock = GUARDIAN_SAMPLE_MAX_AGE_SECONDS + 1
    executor._guardian_limit_seen, executor._guardian_limit_at = 2, control.now()
    assert executor._fresh_guardian() == (None, 2)
    report = executor.capacity_report()
    assert report["guardian_open_frames"] is None and report["guardian_max_open_frames"] == 2
    assert report["guardian_sampled_at"] == _stamp(GUARDIAN_SAMPLE_MAX_AGE_SECONDS + 1)
