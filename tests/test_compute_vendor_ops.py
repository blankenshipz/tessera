"""The operations layer beyond the shared conformance checks."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from compute_vendor_payloads import (
    AMPLE,
    HARNESSES,
    FakeHarness,
    LambdaHarness,
    ModalHarness,
    RunPodHarness,
    VastHarness,
    spec,
)

from tessera_control import compute_vendor_ops as ops
from tessera_control.compute_vendor_errors import CapExceeded, ComputeVendorError
from tessera_control.compute_vendor_fixture import ManualClock, ScriptedFailure
from tessera_control.compute_vendor_receipts import MemoryReceiptSink

NOW = datetime(2026, 1, 1, tzinfo=UTC)


class Launched:
    """A world with one running workload."""

    def __init__(self, harness=None):
        self.world = (harness or FakeHarness()).world()
        self.spec = self.world.spec()
        vendor = self.world.adapter.manifest.vendor_id
        self.binding = ops.bind_launch(vendor, "attempt", 0, self.spec, now=self.world.clock.now())
        self.result = self.launch()
        self.external_id = self.result.external_id

    @property
    def timing(self):
        clock = self.world.clock
        return {"now": clock.now, "sleep": clock.sleep, "clock": clock.monotonic}

    def launch(self, one=None, binding=None):
        world = self.world
        return ops.launch_workload(
            world.adapter,
            one or self.spec,
            binding or self.binding,
            AMPLE,
            world.limits,
            world.sink,
            **self.timing,
        )

    def call(self, function, *args):
        return function(self.world.adapter, self.binding, *args, self.world.sink, **self.timing)


def test_the_token_changes_with_every_input():
    one = spec()
    base = ops.bind_launch("runpod", "attempt", 0, one, now=NOW)
    assert base.workload_name == f"tsr-{base.token}"
    assert base.deadline_at == "2026-01-01T01:15:00Z"  # 900 s to provision + 3600 s to run
    later = ops.bind_launch("runpod", "attempt", 0, one, now=NOW + timedelta(hours=1))
    assert later.token == base.token and later.deadline_at != base.deadline_at
    others = [
        ops.bind_launch("vast", "attempt", 0, one, now=NOW),
        ops.bind_launch("runpod", "attempt2", 0, one, now=NOW),
        ops.bind_launch("runpod", "attempt", 1, one, now=NOW),
        ops.bind_launch("runpod", "attempt", 0, spec(env={"SETTING": "off"}), now=NOW),
    ]
    assert len({base.token, *(item.token for item in others)}) == 5


def test_a_binding_is_checked():
    for reference in ("", "has space", "x" * 129):
        with pytest.raises(ValueError):
            ops.bind_launch("runpod", reference, 0, spec(), now=NOW)
    with pytest.raises(ValueError):
        replace(ops.bind_launch("runpod", "a", 0, spec(), now=NOW), token="0" * 32)


def test_a_binding_for_another_spec_or_vendor_is_refused():
    state = Launched()
    before = len(state.world.requests)
    with pytest.raises(ComputeVendorError, match="binding_mismatch"):
        state.launch(state.world.spec(command=("other",)))
    assert len(state.world.requests) == before
    foreign = ops.bind_launch("vast", "attempt", 0, state.spec, now=NOW)
    with pytest.raises(ValueError, match="another vendor"):
        state.launch(binding=foreign)


def test_an_expired_binding_launches_nothing_new():
    state = Launched()
    state.call(ops.cleanup_workload, state.external_id)
    state.world.clock.advance(5000)
    before = len(state.world.requests)
    with pytest.raises(ComputeVendorError, match="binding_expired"):
        state.launch()
    assert not any(item.mutating for item in state.world.requests[before:])


def test_reads_retry_inside_the_budget():
    clock = ManualClock()
    attempts = []

    def failing(after=None, retryable=True, effect_unknown=False):
        def read():
            attempts.append(clock.elapsed)
            raise ComputeVendorError(
                "rate_limit",
                "rate_limited",
                vendor_id="fake",
                operation="read",
                retryable=retryable,
                effect_unknown=effect_unknown,
                retry_after_seconds=after,
            )

        return read

    def run(read):
        attempts.clear()
        with pytest.raises(ComputeVendorError):
            ops.read_with_retry(read, sleep=clock.sleep, clock=clock.monotonic, jitter=lambda: 1.0)
        return [round(moment - attempts[0], 3) for moment in attempts]

    assert run(failing()) == [0, 0.5, 1.5]
    assert run(failing(after=3000)) == [0, 5, 10]  # Retry-After counts for at most 5 s
    assert run(failing(retryable=False)) == [0]
    assert run(failing(effect_unknown=True)) == [0]

    def slow():
        clock.advance(14.9)
        failing()()

    assert len(run(slow)) == 1


def test_reconcile_needs_two_spaced_empty_reads():
    state = Launched()
    state.call(ops.cleanup_workload, state.external_id)
    state.world.clock.sleeps.clear()
    before = len(state.world.requests)
    assert state.call(ops.reconcile_launch) is None
    assert len(state.world.requests) - before == 2
    assert sum(state.world.clock.sleeps) >= ops.SETTLE_SECONDS
    assert state.world.sink.receipts[-1].observation["state"] == "absent"


def test_reconcile_finds_a_workload_listed_late():
    state = Launched()
    late = state.world.adapter.workloads.pop(state.external_id)
    sleep = state.world.clock.sleep

    def appears(seconds):
        sleep(seconds)
        state.world.adapter.workloads[late.external_id] = late

    state.world.clock.sleep = appears
    assert state.call(ops.reconcile_launch).external_id == late.external_id


def test_a_failed_read_is_not_absence():
    state = Launched()
    state.world.fail_next("read", ScriptedFailure(401))
    with pytest.raises(ComputeVendorError, match="credential_rejected"):
        state.call(ops.reconcile_launch)


def test_cleanup_stops_then_deletes_then_proves():
    state = Launched(RunPodHarness())
    before = len(state.world.requests)
    state.call(ops.cleanup_workload, state.external_id)
    operations = [item.operation for item in state.world.requests[before:]]
    assert operations == ["stop_pod", "delete_pod", "read_pod", "list_pods"]


def test_a_failed_stop_does_not_prevent_the_delete():
    state = Launched()
    state.world.fail_next("stop", ScriptedFailure(500))
    assert state.call(ops.cleanup_workload, state.external_id).settled
    assert "error" in [receipt.kind for receipt in state.world.sink.receipts]


def test_a_failed_delete_is_raised_and_names_the_workload():
    state = Launched()
    state.world.fail_next("delete", ScriptedFailure(500))
    with pytest.raises(ComputeVendorError) as caught:
        state.call(ops.cleanup_workload, state.external_id)
    assert caught.value.external_id == state.external_id and caught.value.effect_unknown


def test_unproved_absence_is_reported_within_two_minutes():
    state = Launched()
    state.world.adapter.confirm_settled = lambda external_id, name: ops.CleanupResult(
        (external_id,), False, "already_absent"
    )
    result = state.call(ops.cleanup_workload, state.external_id)
    assert result.settled is False
    assert state.world.clock.elapsed <= ops.CLEANUP_CONFIRM_SECONDS


def test_a_full_disk_does_not_leave_the_workload_running():
    state = Launched()

    class Full(MemoryReceiptSink):
        def append(self, receipt):
            raise OSError("no space")

    state.world.sink = Full()
    with pytest.raises(OSError):
        state.call(ops.cleanup_workload, state.external_id)
    assert not state.world.adapter.find(state.binding.workload_name)


def test_one_undeletable_duplicate_does_not_shield_the_other():
    state = Launched()
    state.world.add_duplicate(state.binding.workload_name)
    state.world.fail_next("delete", ScriptedFailure(500))
    with pytest.raises(ComputeVendorError):
        state.call(ops.cleanup_by_token)
    assert len(state.world.adapter.find(state.binding.workload_name)) == 1
    assert state.call(ops.cleanup_by_token).settled


def test_a_stop_at_the_deadline_is_told_from_an_earlier_one():
    state = Launched(RunPodHarness())
    state.world.set_exit(state.external_id, None)
    assert state.call(ops.observe_workload, state.external_id).termination.reason == "stopped"
    state.world.clock.advance(4500)
    assert ops.deadline_passed(state.binding, state.world.clock.now())
    assert state.call(ops.observe_workload, state.external_id).termination.reason == "deadline"
    # An exit code still says more than the clock.
    state.world.set_exit(state.external_id, 0)
    assert state.call(ops.observe_workload, state.external_id).termination.reason == "completed"


def test_a_caller_watchdog_can_enforce_the_deadline():
    state = Launched(VastHarness())
    clock = state.world.clock
    assert not ops.deadline_passed(state.binding, clock.now())
    clock.advance(4500)
    assert ops.deadline_passed(state.binding, clock.now())
    stopped = ops.stop_workload(
        state.world.adapter, state.binding, state.external_id, state.world.sink, now=clock.now
    )
    assert (stopped.basis, stopped.state) == ("stopped", "exited")


def test_a_failing_sink_does_not_hide_the_refusal():
    state = Launched()

    class NoRefusals(MemoryReceiptSink):
        def append(self, receipt):
            if receipt.kind == "cap_refusal":
                raise OSError("no space")
            return super().append(receipt)

    world = state.world
    binding = ops.bind_launch("fake", "second", 0, state.spec, now=world.clock.now())
    with pytest.raises(CapExceeded, match="cap_missing"):
        ops.launch_workload(
            world.adapter, state.spec, binding, None, world.limits, NoRefusals(), **state.timing
        )


@pytest.mark.parametrize("harness", [VastHarness(), LambdaHarness()], ids=lambda h: h.vendor_id)
def test_the_watchdog_removes_the_workload_at_the_deadline(harness):
    state = Launched(harness)
    before = len(state.world.requests)
    assert state.call(ops.enforce_deadline_watchdog, state.external_id) is None
    state.world.clock.advance(4499)
    assert state.call(ops.enforce_deadline_watchdog, state.external_id) is None
    assert len(state.world.requests) == before
    state.world.clock.advance(1)
    result = state.call(ops.enforce_deadline_watchdog, state.external_id)
    # Gone, not merely stopped: a stopped instance would still cost money.
    assert (result.basis, result.settled) == ("deleted", True)
    assert not state.world.adapter.find(state.binding.workload_name)
    assert state.world.sink.receipts[-1].kind == "cleanup"
    again = state.call(ops.enforce_deadline_watchdog, state.external_id)
    assert (again.basis, again.settled) == ("already_absent", True)


def test_the_watchdog_reports_a_failed_removal():
    state = Launched(VastHarness())
    state.world.clock.advance(4500)
    state.world.fail_next("delete", ScriptedFailure(500))
    with pytest.raises(ComputeVendorError) as caught:
        state.call(ops.enforce_deadline_watchdog, state.external_id)
    assert caught.value.external_id == state.external_id


@pytest.mark.parametrize("harness", HARNESSES, ids=lambda harness: harness.vendor_id)
def test_a_far_deadline_does_not_get_round_the_runtime_ceiling(harness):
    world = harness.world(max_runtime_seconds=3600)
    one = world.spec()
    clock = world.clock
    vendor = world.adapter.manifest.vendor_id
    honest = ops.bind_launch(vendor, "attempt", 0, one, now=clock.now())

    def launch(binding):
        return ops.launch_workload(
            world.adapter,
            one,
            binding,
            AMPLE,
            world.limits,
            world.sink,
            now=clock.now,
            sleep=clock.sleep,
            clock=clock.monotonic,
        )

    # One second past the ceiling is caught by the deadline, a day by the quoted seconds.
    for seconds in (1, 86400 - 4500):
        far = honest.deadline + timedelta(seconds=seconds)
        with pytest.raises(CapExceeded, match="runtime_cap_exceeded"):
            launch(replace(honest, deadline_at=far.strftime("%Y-%m-%dT%H:%M:%SZ")))
        assert world.sink.receipts[-1].kind == "cap_refusal"
    assert not any(item.mutating for item in world.requests)
    assert launch(honest).created


def test_a_provisioning_allowance_the_launch_would_refuse_is_refused_when_binding():
    one = spec()
    longest = ops.PROVISIONING_ALLOWANCE_SECONDS
    assert longest == 900
    bound = ops.bind_launch(
        "runpod", "attempt", 0, one, now=NOW, provisioning_allowance_seconds=longest
    )
    assert bound.deadline_at == "2026-01-01T01:15:00Z"
    for seconds in (longest + 1, 7200, -1, True, 1.5):
        with pytest.raises(ValueError, match="must be 0 to 900"):
            ops.bind_launch(
                "runpod", "attempt", 0, one, now=NOW, provisioning_allowance_seconds=seconds
            )


def test_a_workload_the_vendor_does_not_know_is_proved_gone_twice():
    state = Launched()
    late = state.world.adapter.workloads.pop(state.external_id)
    sleep = state.world.clock.sleep

    def appears(seconds):
        sleep(seconds)
        if state.world.clock.elapsed >= 20:
            state.world.adapter.workloads.setdefault(late.external_id, late)

    state.world.clock.sleep = appears
    # Not visible to the delete nor to the first reads, and it appears within the settle time.
    result = state.call(ops.cleanup_workload, state.external_id)
    assert (result.basis, result.settled) == ("already_absent", False)
    assert state.call(ops.cleanup_workload, state.external_id).settled


@pytest.mark.parametrize("harness", HARNESSES, ids=lambda harness: harness.vendor_id)
def test_a_replay_with_a_known_id_never_starts_a_second_workload(harness):
    state = Launched(harness)
    world = state.world
    state.call(ops.cleanup_workload, state.external_id)
    if harness.vendor_id == "lambda":  # a second termination makes the fake forget it
        world.workloads.clear()
    creates = [item.operation for item in world.requests if item.mutating]

    def replay():
        return ops.launch_workload(
            world.adapter,
            state.spec,
            state.binding,
            AMPLE,
            world.limits,
            world.sink,
            known_external_id=state.external_id,
            **state.timing,
        )

    if harness.vendor_id in ("modal", "fake"):  # an ended workload stays readable by its id
        again = replay()
        assert (again.created, again.external_id) == (False, state.external_id)
        assert again.quote is None
    else:
        with pytest.raises(ComputeVendorError, match="workload_already_ended") as caught:
            replay()
        assert caught.value.external_id == state.external_id
    assert [item.operation for item in world.requests if item.mutating] == creates


def test_a_known_id_of_another_workload_is_refused():
    state = Launched(ModalHarness())
    world = state.world
    other = ops.bind_launch("modal", "second", 0, state.spec, now=world.clock.now())
    with pytest.raises(ComputeVendorError, match="binding_mismatch"):
        ops.launch_workload(
            world.adapter,
            state.spec,
            other,
            AMPLE,
            world.limits,
            world.sink,
            known_external_id=state.external_id,
            **state.timing,
        )
