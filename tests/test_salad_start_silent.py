"""ADR 0299: an assigned Salad container that never makes a custody call is stopped at the
first-call deadline (``start_silent``) and retried as infrastructure; a route-limit stop of the
same shape from an older guardian is retried as a provisioning overrun."""

from __future__ import annotations

import pytest
from salad_campaign_fixture import HOLD, SaladWorld, salad_provider_reset, salad_stage  # noqa: F401
from test_campaign_salad_settlement import CLEAN
from test_salad_never_allocated import step
from test_salad_never_allocated import world as _guardian_world  # noqa: F401

from tessera_control.campaign_infra_retry import (
    INFRA_SALAD_PROVISIONING_OVERRUN,
    INFRA_SALAD_START_SILENT,
    PLACEMENT_RETRY_CLASSES,
    receipt_nothing_ran,
    stalled_before_first_call,
    start_silent_record,
)
from tessera_control.salad_guardian import (
    ALLOCATION_TIMEOUT_REASON,
    START_SILENT_REASON,
)

FIRST_CALL = 300


@pytest.fixture
def world(_guardian_world):  # noqa: F811
    """The guardian world from test_salad_never_allocated (imported under another name)."""
    return _guardian_world


def _assigned(world, work):
    """A guardian with the first-call deadline whose group shows one assigned machine."""
    clock, seen, stops, make = world
    guardian = make(first_call_seconds=FIRST_CALL, custody_work_started=lambda op: work[0])
    seen.update(count=1, started=True, allocation="machine-1", state="pending")
    step(guardian, clock, 5)  # the first exact read that shows the machine latches its instant
    return guardian


# -- guardian -----------------------------------------------------------------------------------


def test_an_assigned_silent_container_is_stopped_at_the_first_call_deadline(world):
    clock, seen, stops, make = world
    guardian = _assigned(world, [False])
    assert step(guardian, clock, FIRST_CALL - 10)["stop_cause"] is None and not stops
    status = step(guardian, clock, 15)
    assert status["stop_cause"] == START_SILENT_REASON and stops
    record = status["start_silent"]
    assert record["deadline_seconds"] == FIRST_CALL
    assert FIRST_CALL <= record["elapsed_seconds"] < FIRST_CALL + 10
    assert record["instance_seen"] is True and record["first_running"] is False
    assert "allocation_timeout" not in status and "route_deadline" not in status


def test_custody_work_begun_one_second_before_the_deadline_is_never_stopped(world):
    clock, seen, stops, make = world
    work = [False]
    guardian = _assigned(world, work)
    assert step(guardian, clock, FIRST_CALL - 1 - 5)["stop_cause"] is None
    work[0] = True  # begin-once (or an input served) one second before the deadline
    status = step(guardian, clock, FIRST_CALL * 3)
    assert status["stop_cause"] is None and not stops


@pytest.mark.parametrize("answer", [True, None, "raise"])
def test_custody_work_begun_or_unknown_never_fires_it(world, answer):
    clock, seen, stops, make = world

    def work(op):
        if answer == "raise":
            raise RuntimeError("custody lookup failed")
        return answer

    guardian = make(first_call_seconds=FIRST_CALL, custody_work_started=work)
    seen.update(count=1, started=True, allocation="machine-1")
    status = step(guardian, clock, FIRST_CALL * 3)
    assert status["stop_cause"] is None and not stops


def test_without_the_setting_an_assigned_silent_container_runs_on_as_before(world):
    clock, seen, stops, make = world
    guardian = make(custody_work_started=lambda op: False)
    seen.update(count=1, started=True, allocation="machine-1")
    status = step(guardian, clock, FIRST_CALL * 3)
    assert status["stop_cause"] is None and not stops


def test_a_never_assigned_group_is_still_an_allocation_timeout(world):
    clock, seen, stops, make = world
    guardian = make(first_call_seconds=FIRST_CALL, custody_work_started=lambda op: False)
    status = step(guardian, clock, FIRST_CALL + 10)
    assert status["stop_cause"] == ALLOCATION_TIMEOUT_REASON and "start_silent" not in status


def test_a_latch_without_its_instant_starts_the_clock_later_never_earlier(world):
    clock, seen, stops, make = world
    guardian = _assigned(world, [False])
    assert step(guardian, clock, FIRST_CALL - 20)["stop_cause"] is None
    with guardian.db:  # a row latched by an older build (or before a resume)
        guardian.db.execute("UPDATE assignments SET instance_seen_at=NULL")
    # Past the original instant's deadline, but the clock restarted at the next tick.
    assert step(guardian, clock, 30)["stop_cause"] is None and not stops
    assert step(guardian, clock, FIRST_CALL - 40)["stop_cause"] is None and not stops
    assert step(guardian, clock, 20)["stop_cause"] == START_SILENT_REASON


@pytest.mark.parametrize("value", [299, 3601, 1.5, True, "900"])
def test_an_out_of_range_first_call_deadline_is_refused(world, value):
    clock, seen, stops, make = world
    with pytest.raises(ValueError, match="invalid_first_call_seconds"):
        make(first_call_seconds=value)


def test_the_service_defaults_to_900_seconds_and_refuses_out_of_range(tmp_path):
    from test_salad_never_allocated import _service

    for name in ("a", "off", "299", "3601", "1.5", "True"):
        (tmp_path / name).mkdir()
    service = _service(tmp_path / "a")
    assert service.guardian.first_call_seconds == 900
    for value in (299, 3601, 1.5, True):
        with pytest.raises(ValueError, match="invalid_first_call_deadline"):
            _service(tmp_path / str(value), first_call_deadline_seconds=value)
    off = _service(tmp_path / "off", first_call_deadline_seconds=None)
    assert off.guardian.first_call_seconds is None


def test_the_guardian_config_defaults_to_900_and_null_keeps_todays_behaviour():
    # ADR 0299 batch 1212: an unset key gets the code default 900; an explicit JSON null (what
    # garage's guardian config ships while round 3 runs) turns the deadline off, so the guardian
    # builds exactly today's service with no first-call stop.
    from test_salad_guardian_config import minimal

    from tessera_control import salad_safety_service as service
    from tessera_control.salad_guardian import DEFAULT_FIRST_CALL_SECONDS

    assert DEFAULT_FIRST_CALL_SECONDS == 900
    unset = service.validate_guardian_config(minimal())
    assert unset["first_call_deadline_seconds"] == 900
    off = service.validate_guardian_config(minimal() | {"first_call_deadline_seconds": None})
    assert off["first_call_deadline_seconds"] is None
    assert (
        service.validate_guardian_config(minimal() | {"first_call_deadline_seconds": 600})[
            "first_call_deadline_seconds"
        ]
        == 600
    )
    for value in (299, 3601, "900", True):
        with pytest.raises(ValueError):
            service.validate_guardian_config(minimal() | {"first_call_deadline_seconds": value})


def test_an_off_deadline_never_stops_a_silent_assigned_container(world):
    clock, seen, stops, make = world
    guardian = make(first_call_seconds=None, custody_work_started=lambda op: False)
    seen.update(count=1, started=True, allocation="machine-1", state="pending")
    step(guardian, clock, 5)
    status = step(guardian, clock, FIRST_CALL * 3)
    assert status["stop_cause"] is None and not stops


# -- executor projection ------------------------------------------------------------------------

RECORD = {"elapsed_seconds": 905, "deadline_seconds": 900, "instance_seen": True,
          "first_running": False}  # fmt: skip


def test_the_final_carries_the_record_only_for_a_start_silent_stop():
    from tessera_control.campaign_salad_commands import _GuardianFinal, _stored_final
    from tessera_control.campaign_salad_executor import project_guardian_final

    projected = project_guardian_final(dict(CLEAN, stop_cause="start_silent", start_silent=RECORD))
    assert projected["start_silent"] == RECORD and projected["stop_cause"] == "start_silent"
    other = project_guardian_final(dict(CLEAN, stop_cause="deadline", start_silent=RECORD))
    assert "start_silent" not in other
    plain = project_guardian_final(dict(CLEAN))
    assert '"start_silent"' not in _stored_final(_GuardianFinal.model_validate(plain))


# -- control predicates -------------------------------------------------------------------------

NOTHING_RAN = {"custody_work_begun": False, "outputs": []}
# How a Salad live receipt records a non-zero exit (salad_exit_watch.container_exit_receipt).
EXITED = {"exit_codes": [1], "stderr_tail": {"outcome": "unavailable", "reason": "not_read"}}


def test_the_class_is_a_placement_retry_and_its_predicates_fail_closed():
    assert INFRA_SALAD_START_SILENT in PLACEMENT_RETRY_CLASSES
    final = dict(CLEAN, stop_cause="start_silent", start_silent=RECORD)
    assert start_silent_record(final) == RECORD
    assert start_silent_record(dict(final, stop_cause="deadline")) is None
    assert start_silent_record(dict(final, container_log={"x": 1})) is None
    assert start_silent_record(dict(final, start_silent=dict(RECORD, extra=1))) is None
    assert receipt_nothing_ran(NOTHING_RAN)
    assert not receipt_nothing_ran({"outputs": []})  # custody unknown
    assert not receipt_nothing_ran(dict(NOTHING_RAN, exit_code=1))
    # Salad live receipts carry a recorded exit as guardian_container_exit.
    assert not receipt_nothing_ran(dict(NOTHING_RAN, guardian_container_exit=EXITED))
    # Present but malformed still fails closed.
    assert not receipt_nothing_ran(dict(NOTHING_RAN, guardian_container_exit=None))
    assert not receipt_nothing_ran(dict(NOTHING_RAN, guardian_container_exit="junk"))
    assert not receipt_nothing_ran(dict(NOTHING_RAN, outputs=[{"name": "metrics.json"}]))
    cut = {"running_seconds": 1860, "limit": "running_cap", "custody_work_begun": False}
    assert stalled_before_first_call(cut)
    assert not stalled_before_first_call({"running_seconds": 1860, "limit": "running_cap"})


# -- control end to end -------------------------------------------------------------------------


def _control(tmp_path, *, infra_retries):
    retry = {"max_attempts": 1, "infra_retries": infra_retries}
    return SaladWorld(tmp_path, stages=lambda env: [salad_stage(env, retry=retry)])


def _run(control, final, receipt):
    control.to_route_started()
    control.run_to_outcome(passed=False, outputs=False, guardian_final=final, receipt_extra=receipt)


def _first(control):
    control.tick_until(
        lambda: (
            control.row("SELECT count(*) AS n FROM campaign_stage_attempts")["n"] >= 2
            or control.status() == "failed"
        )
    )
    return control.row("SELECT * FROM campaign_stage_attempts WHERE attempt=1")


SILENT_FINAL = dict(CLEAN, reason="start_silent", stop_cause="start_silent", start_silent=RECORD)


def test_a_start_silent_stop_is_retried_as_infrastructure_at_the_hold(tmp_path):
    control = _control(tmp_path, infra_retries=1)
    _run(control, SILENT_FINAL, NOTHING_RAN)
    first = _first(control)
    assert (first["status"], first["failure_class"]) == (
        "failed_transient",
        INFRA_SALAD_START_SILENT,
    )
    assert "retry 1 of 1" in first["failure_detail"]
    assert first["settlement_basis"] == "guardian_bounded_hold"
    assert first["settled_cents"] == HOLD


def test_with_no_retry_left_it_fails_under_its_own_class(tmp_path):
    control = _control(tmp_path, infra_retries=0)
    _run(control, SILENT_FINAL, NOTHING_RAN)
    control.tick_until(lambda: control.status() == "failed")
    attempt = control.attempt()
    assert (attempt["status"], attempt["failure_class"]) == (
        "failed_permanent",
        INFRA_SALAD_START_SILENT,
    )


@pytest.mark.parametrize(
    "receipt",
    [
        {"outputs": []},
        dict(NOTHING_RAN, exit_code=1),
        dict(NOTHING_RAN, workload_exit_code=1),
        dict(NOTHING_RAN, guardian_container_exit=EXITED),
    ],
    ids=["custody_unknown", "exit_code", "workload_exit_code", "guardian_container_exit"],
)
def test_unknown_custody_or_an_exit_code_keeps_todays_class(tmp_path, receipt):
    control = _control(tmp_path, infra_retries=1)
    _run(control, SILENT_FINAL, receipt)
    control.tick_until(lambda: control.status() == "failed")
    attempt = control.attempt()
    assert attempt["failure_class"] not in (
        INFRA_SALAD_START_SILENT,
        INFRA_SALAD_PROVISIONING_OVERRUN,
    )


# Today's four receipts (2f85d905, 756f3830, a9516ab4, 442522b5): stopped at the 32 or 62 minute
# run limit with cause ``deadline``, no custody ever, no output, no exit code.
@pytest.mark.parametrize(
    "cut",
    [
        {"running_seconds": 1890, "limit": "route_deadline"},
        {"running_seconds": 3690, "limit": "running_cap"},
        {"running_seconds": 0, "limit": "running_cap"},
    ],
)
def test_todays_deadline_shape_without_a_first_call_is_a_provisioning_overrun(tmp_path, cut):
    control = _control(tmp_path, infra_retries=1)
    final = dict(CLEAN, stop_cause="deadline", route_deadline=dict(cut, custody_work_begun=False))
    receipt = dict(NOTHING_RAN, reason="custody_stop_or_reconnect_unresolved")
    _run(control, final, receipt)
    first = _first(control)
    assert (first["status"], first["failure_class"]) == (
        "failed_transient",
        INFRA_SALAD_PROVISIONING_OVERRUN,
    )
    assert "retry 1 of 1" in first["failure_detail"]
    # Settlement keeps the narrow record: a long cut settles at the hold, never an estimate.
    if cut["running_seconds"] > 60 or cut["limit"] != "route_deadline":
        assert first["settled_cents"] == HOLD


def test_todays_shape_with_custody_unknown_everywhere_keeps_todays_class(tmp_path):
    control = _control(tmp_path, infra_retries=1)
    final = dict(CLEAN, stop_cause="deadline",
                 route_deadline={"running_seconds": 1890, "limit": "route_deadline"})  # fmt: skip
    _run(control, final, {"outputs": []})  # neither the route record nor the receipt says
    control.tick_until(lambda: control.status() == "failed")
    assert control.attempt()["failure_class"] != INFRA_SALAD_PROVISIONING_OVERRUN


def test_the_guardians_status_word_counts_when_its_route_record_lacks_it(tmp_path):
    # ADR 0315 (rehearsal 4b): the running cap stopped a container that never called in; the
    # route record lacked the word, the receipt (the guardian's status) said False.
    control = _control(tmp_path, infra_retries=1)
    final = dict(CLEAN, stop_cause="deadline",
                 route_deadline={"running_seconds": 1200, "limit": "running_cap"})  # fmt: skip
    _run(control, final, NOTHING_RAN)
    first = _first(control)
    assert (first["status"], first["failure_class"]) == (
        "failed_transient",
        INFRA_SALAD_PROVISIONING_OVERRUN,
    )
    assert first["settled_cents"] == HOLD  # settlement keeps the narrow record: the hold
