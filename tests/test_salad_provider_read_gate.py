"""ADR 0298: a Salad read outage delays launches and never spends a stage's tries.

Fakes only: the guardian's read record is driven on a bare service object with a fake clock;
the executor gate uses the runtime-window harness; the control requeue uses ``_abandon`` with a
stub runner and the synthetic ``SaladWorld``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: F401
from test_campaign_salad_executor import item
from test_salad_guardian_busy_precreate import Script, _run
from test_salad_runtime_window_capacity import (
    BoundedControl,
    _bounds,
    _closed,
    _details,
    _first,
    _harness,
    _record_never_sent,
)

from tessera_control import campaign_salad_provider_wait as provider_wait
from tessera_control import salad_precreate as pc
from tessera_control import salad_safety_service as sss
from tessera_control.campaign_autoreconcile import NOT_STARTED
from tessera_control.campaign_salad import (
    CREATE_NOT_SENT,
    PROVIDER_UNREADABLE_BEFORE_CREATE,
    SaladStageDriver,
)
from tessera_control.campaign_salad_executor import provider_reads_unreadable
from tessera_control.campaign_salad_lease_lapse import QUEUE_WAIT_DEFERRALS
from tessera_control.salad_server import (
    CapacityAnswer,
    GuardianRefused,
    ProviderReadUnavailable,
)

# -- guardian read record --------------------------------------------------------------------


def _guardian(now):
    service = object.__new__(sss.SaladSafetyService)
    service.clock = lambda: now[0]
    service.retry_windows = None
    service.retry_monotonic = lambda: 0.0
    service.retry_sleep = lambda seconds: None
    service.failures = []
    service._record_read_failure = lambda row, kind, code, error=None: service.failures.append(code)
    service.provider_read_last_success = None
    service.provider_read_consecutive_failures = 0
    service.provider_read_failure_times = []
    return service


def _read(service, outcomes):
    queue = list(outcomes)

    def read():
        outcome = queue.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return service._retrying_read(
        {},
        "rate_read_retries",
        read,
        give_up=ValueError("rate_unknown"),
        failure_kind=sss.RATE_READ_KIND,
    )


def test_the_record_moves_on_success_failure_and_retry():
    now = [1000.0]
    g = _guardian(now)
    assert g.provider_reads()["last_success_at"] is None
    assert _read(g, [TimeoutError(), "ok"]) == "ok"  # one retried failure, then success
    block = g.provider_reads()
    assert block["last_success_at"] == 1000.0
    assert block["consecutive_failures"] == 0 and block["failures_in_window"] == 1
    now[0] = 1010.0
    with pytest.raises(ValueError, match="rate_unknown"):
        _read(g, [TimeoutError()] * sss.PROVIDER_READ_ATTEMPTS)
    block = g.provider_reads()
    assert block["consecutive_failures"] == sss.PROVIDER_READ_ATTEMPTS
    assert block["failures_in_window"] == 1 + sss.PROVIDER_READ_ATTEMPTS
    assert block["now"] == 1010.0 and block["last_success_at"] == 1000.0
    # Failures age out of the window.
    now[0] = 1010.0 + sss.PROVIDER_READ_HEALTH_WINDOW_SECONDS + 1
    assert g.provider_reads()["failures_in_window"] == 0


def test_the_capacity_answer_carries_the_block_and_an_old_answer_has_none():
    answer = CapacityAnswer(0, 2, {"now": 1.0})
    count, limit = answer
    assert (count, limit) == (0, 2) and answer == (0, 2)
    assert answer.provider_reads_present and answer.provider_reads == {"now": 1.0}
    assert not CapacityAnswer(0, 2).provider_reads_present


# -- executor gate ---------------------------------------------------------------------------


def _block(*, now=1000.0, last=999.0, consecutive=0, recent=0):
    return dict(
        now=now,
        last_success_at=last,
        consecutive_failures=consecutive,
        failures_in_window=recent,
        window_seconds=120,
    )


@pytest.mark.parametrize(
    "block",
    [
        _block(consecutive=2, recent=2),  # failing now, even with a fresh success
        _block(last=960.0, consecutive=1, recent=1),  # no success in 30 s
        _block(last=None, consecutive=1, recent=1),
        None,
        "x",
        _block(consecutive=-1),
        _block(recent=True),
        {**_block(), "now": float("nan")},
    ],
)
def test_stale_failing_or_malformed_health_defers(block):
    assert provider_reads_unreadable(block) is not None


@pytest.mark.parametrize(
    "block",
    [
        _block(),
        _block(consecutive=1, recent=3),  # a retried read that recovered quickly
        _block(last=None),  # idle guardian with no failure in its window
        _block(last=10.0, consecutive=5, recent=0),  # failures aged out: never held forever
    ],
)
def test_fresh_or_idle_health_passes(block):
    assert provider_reads_unreadable(block) is None


def test_the_executor_defers_on_failing_reads_then_launches_when_fresh(tmp_path):
    failing = CapacityAnswer(0, 2, _block(last=900.0, consecutive=3, recent=3))
    control = BoundedControl(bounds=_bounds(remaining=10**6), capacity=failing)
    h = _harness(tmp_path, control)
    control.items = [item("route_started")]
    log = h.executor.run_once()
    deferred = [d for a, d in _details(log) if a == "route_deferred"]
    assert deferred == ["provider_unreadable:consecutive=3,recent=3,age_seconds=100"]
    assert "mark_executing" not in h.names() and h.runs == [] and control.rejections == []
    control.capacity = CapacityAnswer(0, 2, _block())
    h.executor.run_once()
    assert "mark_executing" in h.names() and len(h.runs) == 1


def test_an_old_guardian_answer_launches(tmp_path):
    control = BoundedControl(bounds=_bounds(remaining=10**6), capacity=(0, 2))
    h = _harness(tmp_path, control)
    control.items = [item("route_started")]
    h.executor.run_once()
    assert len(h.runs) == 1


def test_a_lapse_while_deferred_is_a_queue_wait():
    assert "provider_unreadable" in QUEUE_WAIT_DEFERRALS


# -- dispatch_create ---------------------------------------------------------------------------


def _timeout():
    error = ProviderReadUnavailable("Fresh provider preflight unavailable.")
    error.failure = error.reason = "timeout"
    return error


def test_timeouts_that_run_out_record_provider_unreadable():
    script = Script([_timeout() for _ in range(pc.CREATE_PREFLIGHT_ATTEMPTS)])
    with pytest.raises(ProviderReadUnavailable):
        _run(script)
    assert script.calls == pc.CREATE_PREFLIGHT_ATTEMPTS


def test_receipt_fields_after_timeouts():
    script = Script([_timeout() for _ in range(pc.CREATE_PREFLIGHT_ATTEMPTS)])
    receipt: dict = {}
    with pytest.raises(ProviderReadUnavailable):
        pc.dispatch_create(
            script.dispatch,
            lambda: {},
            clock=script.clock,
            sleep=script.sleep,
            deadline=10**6,
            receipt=receipt,
        )
    assert receipt["reason"] == pc.CREATE_NOT_ATTEMPTED
    assert receipt["create_preflight_refusal"] == "provider_unreadable"


def _give_up(refusal):
    script = Script([GuardianRefused(refusal)])
    receipt: dict = {}
    with pytest.raises(GuardianRefused):
        pc.dispatch_create(
            script.dispatch,
            lambda: {},
            clock=script.clock,
            sleep=script.sleep,
            deadline=10**6,
            receipt=receipt,
        )
    return script, receipt


def test_rate_unreadable_records_provider_unreadable_without_a_futile_retry():
    # The reserve's rate read gave up on a transient failure: give up at once, as a provider
    # wait (a new attempt makes a new reservation).
    script, receipt = _give_up("rate_unreadable")
    assert script.calls == 1
    assert receipt["reason"] == pc.CREATE_NOT_ATTEMPTED
    assert receipt["create_preflight_refusal"] == "provider_unreadable"


def test_rate_unknown_is_classified_at_once_and_never_a_provider_wait():
    # A deterministic cause (a revoked credential, a stale or mismatched observation), or any
    # rate refusal from an older guardian that gives no cause: final, never requeued as a wait.
    script, receipt = _give_up("rate_unknown")
    assert script.calls == 1
    assert receipt["reason"] == pc.CREATE_NOT_ATTEMPTED
    assert "create_preflight_refusal" not in receipt


def _reserve_refusal(outcomes):
    g = _guardian([1000.0])
    try:
        _read(g, outcomes)
    except ValueError as error:
        return sss.refusal_code(sss.reserve_rate_refusal(error))
    raise AssertionError("the read did not give up")


def test_the_reserve_answers_rate_unreadable_only_for_a_transient_read_failure():
    assert _reserve_refusal([TimeoutError()] * sss.PROVIDER_READ_ATTEMPTS) == "rate_unreadable"
    assert (
        _reserve_refusal([ValueError("provider_unknown")] * sss.PROVIDER_READ_ATTEMPTS)
        == "rate_unreadable"
    )
    # Deterministic causes are not retried and stay rate_unknown.
    assert _reserve_refusal([ValueError("rate_stale")]) == "rate_unknown"
    assert _reserve_refusal([TimeoutError(), ValueError("rate_stale")]) == "rate_unknown"
    # An unmarked rate_unknown (no retry verdict) and other refusals fail closed unchanged.
    assert sss.refusal_code(sss.reserve_rate_refusal(ValueError("rate_unknown"))) == (
        "rate_unknown"
    )
    assert sss.refusal_code(sss.reserve_rate_refusal(ValueError("cost_cap"))) == "cost_cap"


def test_a_timeout_then_success_is_one_receipt_without_a_refusal():
    result, receipt = _run(Script([_timeout()]))
    assert result == "created" and "create_preflight_refusal" not in receipt


def test_a_create_effect_propagates_with_no_refusal_recorded():
    script = Script([_timeout()])
    receipt: dict = {}
    with pytest.raises(ProviderReadUnavailable):
        pc.dispatch_create(
            script.dispatch,
            lambda: {"effects": [{"action": "create", "id": "e"}]},
            clock=script.clock,
            sleep=script.sleep,
            deadline=10**6,
            receipt=receipt,
        )
    assert receipt == {}


def test_other_refusals_keep_their_receipts():
    script = Script([GuardianRefused("custody_unready")])
    receipt: dict = {}
    with pytest.raises(GuardianRefused):
        pc.dispatch_create(
            script.dispatch,
            lambda: {},
            clock=script.clock,
            sleep=script.sleep,
            deadline=10**6,
            receipt=receipt,
        )
    assert "create_preflight_refusal" not in receipt


# -- control: time-bounded requeue ---------------------------------------------------------------

T0 = datetime(2026, 12, 12, 16, 0, tzinfo=UTC)


def _waited(number, at):
    return {
        "id": number,
        "attempt": number,
        "failure_class": NOT_STARTED,
        "failure_detail": (
            f"{PROVIDER_UNREADABLE_BEFORE_CREATE}: x ({PROVIDER_UNREADABLE_BEFORE_CREATE})"
        ),
        "updated_at": at.isoformat().replace("+00:00", "Z"),
    }


def _abandon(prior, now):
    saved = {}
    stub = SimpleNamespace(
        unwind=lambda ctx, key, attempt: True,
        # No pre-approval here (ctx is None), so no money-cap decline is pending (v0.149.0).
        _pending_money_cap_declines=lambda ctx, key, attempt: [],
        runner=SimpleNamespace(
            _attempts=lambda ctx, key: prior + [{"id": 99}],
            _set_attempt=lambda attempt_id, **fields: saved.update(fields),
            now=lambda: now,
        ),
    )
    # retry.wait_for_person_on_declined_review is the v0.149.0 optional field (default False).
    retry = SimpleNamespace(infra_retries=0, wait_for_person_on_declined_review=False)
    spec = SimpleNamespace(retry=retry)
    SaladStageDriver._abandon(
        stub,
        None,
        {"stage_key": "g1"},
        spec,
        {"id": 99, "attempt": len(prior) + 1},
        PROVIDER_UNREADABLE_BEFORE_CREATE,
    )
    return saved


def test_a_third_outage_inside_sixty_minutes_is_still_not_started():
    prior = [_waited(1, T0), _waited(2, T0 + timedelta(minutes=5))]
    saved = _abandon(prior, T0 + timedelta(minutes=59))
    assert saved["failure_class"] == NOT_STARTED
    assert "released at 0 and deferred" in saved["failure_detail"]
    assert saved["failure_class"] != "t1_salad_unclaimed"


def test_past_sixty_minutes_the_ordinary_handling_applies():
    saved = _abandon([_waited(1, T0)], T0 + timedelta(minutes=61))
    assert saved["failure_class"] == "t1_salad_unclaimed"
    assert saved["failure_detail"].startswith(CREATE_NOT_SENT)
    assert "past 60 minutes" in saved["failure_detail"]


def test_an_unreadable_first_timestamp_fails_closed_to_the_ordinary_handling():
    bad = dict(_waited(1, T0), updated_at="not a time")
    assert provider_wait.within_window([bad], T0) is False


def test_the_next_placement_is_held_one_three_then_ten_minutes():
    one = [_waited(1, T0)]
    assert provider_wait.hold_until(one) == T0 + timedelta(minutes=1)
    two = one + [_waited(2, T0 + timedelta(minutes=2))]
    assert provider_wait.hold_until(two) == T0 + timedelta(minutes=5)
    three = two + [_waited(3, T0 + timedelta(minutes=6))]
    assert provider_wait.hold_until(three) == T0 + timedelta(minutes=16)
    other = three + [dict(_waited(4, T0), failure_detail="other")]
    assert provider_wait.hold_until(other) is None


def test_a_never_sent_receipt_with_unreadable_reads_requeues_free(tmp_path):
    world = SaladWorld(tmp_path)
    _record_never_sent(world, "provider_unreadable")
    world.tick_until(lambda: _closed(world))
    first = _first(world)
    assert first["status"] == "failed_transient", world.dump()
    assert first["failure_class"] == NOT_STARTED
    assert f"({PROVIDER_UNREADABLE_BEFORE_CREATE})" in first["failure_detail"]
    assert first["settled_cents"] == 0


@pytest.mark.parametrize(("refusal", "waits"), [("rate_unreadable", True), ("rate_unknown", False)])
def test_only_a_transient_rate_refusal_is_requeued_as_a_wait(tmp_path, refusal, waits):
    # The receipt dispatch_create writes for the guardian's refusal, through control.
    _, receipt = _give_up(refusal)
    world = SaladWorld(tmp_path)
    _record_never_sent(world, receipt.get("create_preflight_refusal"))
    world.tick_until(lambda: _closed(world))
    first = _first(world)
    assert (first["failure_class"] == NOT_STARTED) is waits, world.dump()
    assert (f"({PROVIDER_UNREADABLE_BEFORE_CREATE})" in first["failure_detail"]) is waits
