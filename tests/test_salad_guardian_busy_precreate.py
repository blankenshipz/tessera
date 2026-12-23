"""A guardian busy in a long loop pass gets a bounded wait before the create, then a deferral.

Fakes only: a fake clock and sleep, a scripted dispatch and a synthetic route read; the runner
mapping reuses the synthetic ``SaladWorld`` of the runtime-window tests.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset  # noqa: F401
from test_salad_runtime_window_capacity import _closed, _first, _record_never_sent

from tessera_control import salad_precreate as pc
from tessera_control.campaign_autoreconcile import MAX_AUTO_REQUEUES, NOT_STARTED
from tessera_control.campaign_salad import (
    CREATE_NOT_SENT,
    GUARDIAN_BUSY_BEFORE_CREATE,
    GUARDIAN_BUSY_REFUSALS,
    SaladStageDriver,
)
from tessera_control.salad_server import GuardianRefused, GuardianUnavailable

BUSY_CODES = sorted(GUARDIAN_BUSY_REFUSALS)


class Script:
    """Fake clock, sleep and a dispatch that raises scripted errors, then answers."""

    def __init__(self, errors, then="created"):
        self.errors = list(errors)
        self.then = then
        self.now = 0.0
        self.calls = 0
        self.sleeps: list[float] = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def dispatch(self, action):
        assert action == "create"
        self.calls += 1
        if self.errors:
            error = self.errors.pop(0)
            if error is not None:
                raise error
        return self.then


def _run(script, *, read_state=lambda: {}, deadline=10**6):
    receipt: dict = {}
    result = pc.dispatch_create(
        script.dispatch,
        read_state,
        clock=script.clock,
        sleep=script.sleep,
        deadline=deadline,
        receipt=receipt,
    )
    return result, receipt


def _forever(error_factory):
    return Script([error_factory() for _ in range(1000)])


def test_an_unavailable_guardian_is_retried_past_four_attempts_then_recorded():
    script = _forever(GuardianUnavailable)
    receipt: dict = {}
    with pytest.raises(GuardianUnavailable):
        pc.dispatch_create(
            script.dispatch,
            lambda: {},
            clock=script.clock,
            sleep=script.sleep,
            deadline=10**6,
            receipt=receipt,
        )
    assert script.calls > pc.CREATE_PREFLIGHT_ATTEMPTS
    assert script.now >= pc.GUARDIAN_BUSY_WAIT_SECONDS
    assert script.now <= pc.GUARDIAN_BUSY_WAIT_SECONDS + 8
    assert script.sleeps[:3] == [2, 4, 8]
    assert set(script.sleeps[3:]) <= {8, *script.sleeps[-1:]}
    assert receipt["reason"] == pc.CREATE_NOT_ATTEMPTED
    assert receipt["create_preflight_refusal"] == "guardian_unavailable"
    assert receipt["create_preflight_busy_seconds"] == int(script.now)
    assert isinstance(receipt["create_preflight_busy_seconds"], int)


def test_busy_and_failed_reads_are_bounded_apart():
    from tessera_control.salad_server import ProviderReadUnavailable

    def failed():
        return ProviderReadUnavailable("Fresh provider preflight unavailable.")

    # Three busy answers do not use up the retries of a failed read.
    result, _ = _run(Script([*[GuardianUnavailable() for _ in range(3)], failed()]))
    assert result == "created"
    # A failed read between two busy spells starts the busy wait again; the reads stay bounded.
    script = Script([e for _ in range(50) for e in (GuardianUnavailable(), failed())])
    with pytest.raises(ProviderReadUnavailable):
        _run(script)
    assert script.calls == 2 * pc.CREATE_PREFLIGHT_ATTEMPTS


@pytest.mark.parametrize("code", sorted(pc.BUSY_GUARDIAN_REFUSALS))
def test_a_busy_refusal_records_its_own_code(code):
    script = _forever(lambda: GuardianRefused(code))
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
    assert script.calls > pc.CREATE_PREFLIGHT_ATTEMPTS
    assert receipt["create_preflight_refusal"] == code
    assert "create_preflight_busy_seconds" in receipt


def test_a_busy_guardian_that_answers_on_the_sixth_try_lets_the_create_proceed():
    script = Script([GuardianUnavailable() for _ in range(5)])
    result, receipt = _run(script)
    assert result == "created"
    assert script.calls == 6
    assert "create_preflight_refusal" not in receipt
    assert "create_preflight_busy_seconds" not in receipt
    assert "reason" not in receipt
    assert receipt["create_preflight_retries"] == 5


def test_a_launch_effect_after_a_busy_failure_propagates_at_once():
    script = _forever(GuardianUnavailable)
    state = {"effects": [{"id": "e1", "action": "create"}]}
    with pytest.raises(GuardianUnavailable):
        _run(script, read_state=lambda: state)
    assert script.calls == 1
    assert script.sleeps == []


def test_an_unreadable_route_propagates_at_once():
    script = _forever(GuardianUnavailable)

    def unreadable():
        raise OSError("read failed")

    with pytest.raises(GuardianUnavailable):
        _run(script, read_state=unreadable)
    assert script.calls == 1


def test_a_non_transient_refusal_propagates_after_one_dispatch():
    script = _forever(lambda: GuardianRefused("budget_exhausted"))
    with pytest.raises(GuardianRefused):
        _, _ = _run(script)
    assert script.calls == 1
    receipt: dict = {}
    script = _forever(lambda: GuardianRefused("budget_exhausted"))
    with pytest.raises(GuardianRefused):
        pc.dispatch_create(
            script.dispatch,
            lambda: {},
            clock=script.clock,
            sleep=script.sleep,
            deadline=10**6,
            receipt=receipt,
        )
    assert receipt == {"reason": pc.CREATE_NOT_ATTEMPTED}


def test_the_deadline_bounds_the_busy_wait():
    script = _forever(GuardianUnavailable)
    receipt: dict = {}
    with pytest.raises(GuardianUnavailable):
        pc.dispatch_create(
            script.dispatch,
            lambda: {},
            clock=script.clock,
            sleep=script.sleep,
            deadline=20,
            receipt=receipt,
        )
    assert script.now <= 20
    assert script.calls < 8
    assert receipt["create_preflight_refusal"] == "guardian_unavailable"


def test_a_frame_fence_refusal_keeps_the_four_attempt_bound_and_its_digest():
    script = _forever(lambda: GuardianRefused("single_operation_orphan_exposure"))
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
    assert script.calls == pc.CREATE_PREFLIGHT_ATTEMPTS
    assert receipt["create_preflight_refusal"] == "single_operation_orphan_exposure"
    assert "create_preflight_busy_seconds" not in receipt


def test_a_receipt_without_the_busy_path_has_no_new_keys():
    _, receipt = _run(Script([]))
    assert receipt == {}
    _, receipt = _run(Script([GuardianRefused("service_deadline")]))
    assert set(receipt) == {"create_preflight_retries"}


# -- runner mapping -----------------------------------------------------------------------------


@pytest.mark.parametrize("code", BUSY_CODES)
def test_a_never_sent_receipt_with_a_busy_guardian_requeues_free(tmp_path, code):
    world = SaladWorld(tmp_path)
    _record_never_sent(world, code)
    world.tick_until(lambda: _closed(world))
    first = _first(world)
    assert first["status"] == "failed_transient", world.dump()
    assert first["failure_class"] == NOT_STARTED
    assert f"({GUARDIAN_BUSY_BEFORE_CREATE})" in first["failure_detail"]
    assert "bounded wait" in first["failure_detail"]
    assert first["settled_cents"] == 0


def _abandon_stub(prior):
    saved = {}
    stub = SimpleNamespace(
        unwind=lambda ctx, key, attempt: True,
        # No pre-approval here (ctx is None), so no money-cap decline is pending (v0.149.0).
        _pending_money_cap_declines=lambda ctx, key, attempt: [],
        runner=SimpleNamespace(
            _attempts=lambda ctx, key: prior + [{"id": 99}],
            _set_attempt=lambda attempt_id, **fields: saved.update(fields),
        ),
    )
    return stub, saved


def _abandon(prior):
    stub, saved = _abandon_stub(prior)
    stage = {"stage_key": "g1"}
    # retry.wait_for_person_on_declined_review is the v0.149.0 optional field (default False).
    retry = SimpleNamespace(infra_retries=0, wait_for_person_on_declined_review=False)
    spec = SimpleNamespace(retry=retry)
    SaladStageDriver._abandon(
        stub, None, stage, spec, {"id": 99, "attempt": len(prior) + 1}, GUARDIAN_BUSY_BEFORE_CREATE
    )
    return saved


def _deferred(number):
    return {
        "id": number,
        "failure_class": NOT_STARTED,
        "failure_detail": f"{GUARDIAN_BUSY_BEFORE_CREATE}: x ({GUARDIAN_BUSY_BEFORE_CREATE})",
    }


def test_busy_deferrals_are_free_within_the_repeat_bound_then_never_sent():
    saved = _abandon([_deferred(n) for n in range(MAX_AUTO_REQUEUES - 1)])
    assert saved["failure_class"] == NOT_STARTED
    assert "did not answer the reserve within its bounded wait" in saved["failure_detail"]
    assert "nothing was sent to the provider" in saved["failure_detail"]
    assert "released at 0 and deferred" in saved["failure_detail"]

    saved = _abandon([_deferred(n) for n in range(MAX_AUTO_REQUEUES)])
    assert saved["failure_class"] != NOT_STARTED
    assert saved["failure_detail"].startswith(CREATE_NOT_SENT)
    assert (
        f"{GUARDIAN_BUSY_BEFORE_CREATE} repeated {MAX_AUTO_REQUEUES + 1} times"
        in (saved["failure_detail"])
    )
