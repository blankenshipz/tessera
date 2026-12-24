"""A route that ended with no machine ever placed is retryable infrastructure (ADR 0225).

The guardian's closed frame carries ``never_allocated`` only when its own database says no machine
was placed, none seen running and (by the adapter's positive word) no custody began, and the frame
ended at the route limit or by the provider's own stop. Control retries it within
``retry.infra_retries`` and settles it at the guardian's estimate, never above the hold. Any
sighting, an unknown answer, or another recorded cause keeps today's behaviour. Fakes only."""

from __future__ import annotations

import json

import pytest
from salad_campaign_fixture import HOLD, SaladWorld, salad_provider_reset, salad_stage  # noqa: F401
from test_campaign_salad_settlement import CLEAN, run
from test_salad_never_allocated import step
from test_salad_never_allocated import world as guardian_world  # noqa: F401

from tessera_control.campaign_infra_retry import (
    EVENTS_NOTHING_READ,
    INFRA_SALAD_NEVER_ALLOCATED,
    PLACEMENT_RETRY_CLASSES,
    events_contradict_never_allocated,
    is_infra_class,
    never_allocated_marked,
)
from tessera_control.campaign_models import SALAD_NOT_PASSED_CLASSES
from tessera_control.campaign_salad import SaladStageDriver, _never_allocated, _never_marked
from tessera_control.campaign_salad_commands import _GuardianFinal
from tessera_control.campaign_salad_executor import project_guardian_final
from tessera_control.salad_events import OUTCOMES, empty_record
from tessera_control.salad_guardian import NEVER_ALLOCATED_CAUSES, RECONCILE_PROVIDER
from tessera_control.salad_safety_service import SaladSafetyService

# -- the guardian says it -------------------------------------------------------------------


def _provider_ends_the_group(seen, clock, guardian, seconds=30):
    """The provider stopped the group itself: a terminal read, no guardian stop decision."""
    seen.update(state="stopped")
    return step(guardian, clock, seconds)


def test_a_provider_stop_of_a_group_that_never_showed_a_machine_is_reported(guardian_world):  # noqa: F811
    clock, seen, stops, make = guardian_world
    guardian = make(provisioning_seconds=None)
    status = _provider_ends_the_group(seen, clock, guardian)
    assert status["status"] in {"stopped", "reconciled"}
    assert status["never_allocated"] is True
    assert "allocation_timeout" not in status and "route_deadline" not in status


def test_a_placed_machine_is_never_reported_never_allocated(guardian_world):  # noqa: F811
    clock, seen, stops, make = guardian_world
    guardian = make(provisioning_seconds=None)
    seen.update(count=1, started=True)
    step(guardian, clock, 10)
    status = _provider_ends_the_group(seen, clock, guardian)
    assert "never_allocated" not in status


@pytest.mark.parametrize("custody", [True, None])
def test_begun_or_unknown_custody_is_never_reported_never_allocated(guardian_world, custody):  # noqa: F811
    clock, seen, stops, make = guardian_world
    seen["custody"] = custody
    guardian = make(provisioning_seconds=None)
    status = _provider_ends_the_group(seen, clock, guardian)
    assert "never_allocated" not in status


def test_reads_with_no_definite_count_never_give_the_marker(guardian_world):  # noqa: F811
    """N1: an adapter that cannot say how many instances exist says nothing about placement."""
    clock, seen, stops, make = guardian_world
    seen.update(count=None, started=None)
    guardian = make(provisioning_seconds=None)
    status = _provider_ends_the_group(seen, clock, guardian)
    assert status["status"] in {"stopped", "reconciled"}
    assert "never_allocated" not in status


def test_one_read_without_a_count_disqualifies_the_marker(guardian_world):  # noqa: F811
    clock, seen, stops, make = guardian_world
    guardian = make(provisioning_seconds=None)
    step(guardian, clock, 10)  # definite zero counts
    seen.update(count=None)
    step(guardian, clock, 10)  # one read with no count
    seen.update(count=0)
    status = _provider_ends_the_group(seen, clock, guardian)
    assert "never_allocated" not in status


def test_reads_that_all_failed_give_no_marker(guardian_world):  # noqa: F811
    clock, seen, stops, make = guardian_world
    guardian = make(provisioning_seconds=None)
    seen["fail"] = True
    step(guardian, clock, 20)
    seen.update(fail=False, count=None)
    status = _provider_ends_the_group(seen, clock, guardian)
    assert "never_allocated" not in status


def test_the_allocation_timeout_keeps_its_own_record(guardian_world):  # noqa: F811
    clock, seen, stops, make = guardian_world
    guardian = make()
    status = step(guardian, clock, 400)
    assert status["stop_cause"] == "allocation_timeout"
    assert "never_allocated" not in status and "allocation_timeout" in status


# -- the projection and the stored final -----------------------------------------------------

MARKED = dict(CLEAN, stop_cause=None, never_allocated=True)


def test_the_projection_keeps_only_a_closed_marker_of_a_closed_frame():
    assert project_guardian_final(MARKED)["never_allocated"] is True
    assert "never_allocated" not in project_guardian_final(dict(MARKED, never_allocated=1))
    assert "never_allocated" not in project_guardian_final(dict(MARKED, status="armed"))
    assert "never_allocated" not in project_guardian_final(dict(MARKED, stop_cause="cost_cap"))
    # F1: a provider-reported allocation change is never a never-placed group.
    assert "never_allocated" not in project_guardian_final(
        dict(MARKED, stop_cause="allocation_changed")
    )
    assert project_guardian_final(dict(MARKED, stop_cause="deadline"))["never_allocated"] is True
    assert "never_allocated" not in project_guardian_final(dict(CLEAN))


def test_the_stored_final_keeps_its_shape_without_the_marker():
    from tessera_control.campaign_salad_commands import _stored_final

    plain = _GuardianFinal.model_validate(project_guardian_final(dict(CLEAN)))
    assert "never_allocated" not in json.loads(_stored_final(plain))
    marked = _GuardianFinal.model_validate(project_guardian_final(MARKED))
    assert json.loads(_stored_final(marked))["never_allocated"] is True
    with pytest.raises(ValueError):
        _GuardianFinal.model_validate(dict(project_guardian_final(CLEAN), never_allocated=False))


def test_only_the_recorded_marker_counts_for_settlement():
    stored = project_guardian_final(MARKED)
    assert _never_allocated({"guardian_final_json": json.dumps(stored)})
    contradicted = dict(stored, start_events={"outcome": "read"})
    assert not _never_allocated({"guardian_final_json": json.dumps(contradicted)})
    cut = dict(stored, route_deadline={"running_seconds": 900, "limit": "route_deadline"})
    assert not _never_allocated({"guardian_final_json": json.dumps(cut)})
    assert not _never_allocated({"guardian_final_json": json.dumps(project_guardian_final(CLEAN))})


def test_the_class_is_infrastructure_in_the_placement_retry_table():
    assert is_infra_class(INFRA_SALAD_NEVER_ALLOCATED)
    assert INFRA_SALAD_NEVER_ALLOCATED in PLACEMENT_RETRY_CLASSES


# -- control: retryable, bounded, settled at the estimate -------------------------------------


def _control(tmp_path, *, infra_retries, max_attempts=1):
    retry = {"max_attempts": max_attempts, "infra_retries": infra_retries}
    return SaladWorld(tmp_path, stages=lambda env: [salad_stage(env, retry=retry)])


def _final(**over):
    return dict(project_guardian_final(dict(MARKED, estimated_exposure_cents="1.42")), **over)


def _attempts(world):
    return world.env.query("SELECT * FROM campaign_stage_attempts ORDER BY attempt")


def test_a_never_allocated_route_is_retried_and_settled_at_the_estimate_not_the_hold(tmp_path):
    world = _control(tmp_path, infra_retries=1)
    run(world, _final(), passed=False)
    world.tick_until(lambda: len(_attempts(world)) >= 2)
    first = world.row("SELECT * FROM campaign_stage_attempts WHERE attempt=1")
    assert first["status"] == "failed_transient"
    assert first["failure_class"] == INFRA_SALAD_NEVER_ALLOCATED != "salad_not_passed"
    assert INFRA_SALAD_NEVER_ALLOCATED in first["failure_detail"]
    assert "nothing ran" in first["failure_detail"]
    assert first["settled_cents"] == 2 and 2 < HOLD  # 1.42 rounded up, never the hold
    assert first["settlement_basis"] == "guardian_bounded_hold"  # provisional, never final


def test_an_estimate_above_the_hold_bounds_nothing(tmp_path):
    world = _control(tmp_path, infra_retries=0)
    run(world, _final(estimated_exposure_cents=str(HOLD + 5)), passed=False)
    world.tick_until(lambda: world.status() == "blocked")
    attempt = world.attempt()  # fail closed as today: an estimate past the hold settles nothing
    assert attempt["status"] == "unknown" and attempt["settled_cents"] is None


def test_the_attempt_cap_still_stops_the_retries(tmp_path):
    world = _control(tmp_path, infra_retries=0)
    run(world, _final(), passed=False)
    world.tick_until(lambda: world.status() == "failed")
    attempt = world.attempt()
    assert (attempt["status"], attempt["failure_class"]) == (
        "failed_permanent",
        INFRA_SALAD_NEVER_ALLOCATED,
    )
    assert len(_attempts(world)) == 1


def test_a_stage_that_ran_keeps_today_s_behaviour(tmp_path):
    world = _control(tmp_path, infra_retries=1)
    run(world, dict(CLEAN, reason="allocation_changed"), passed=False)
    world.tick_until(lambda: world.status() == "failed")
    attempt = world.attempt()
    assert attempt["failure_class"] in SALAD_NOT_PASSED_CLASSES
    assert attempt["settled_cents"] == HOLD
    assert len(_attempts(world)) == 1


@pytest.mark.parametrize(
    "contradiction",
    [
        {"route_deadline": {"running_seconds": 900, "limit": "route_deadline"}},
        {"status": "unknown"},
    ],
)
def test_a_contradicted_marker_is_not_a_never_allocated_attempt(tmp_path, contradiction):
    from tessera_control.campaign_provider_salad import SaladRouteProvider

    class Rt:
        def __init__(self, final):
            self.final = final

        def _one(self, *_):
            return {"guardian_final_json": json.dumps(self.final)}

    attempt = {"id": "a1"}
    assert SaladRouteProvider._guardian_never_allocated(Rt(_final()), attempt)
    assert not SaladRouteProvider._guardian_never_allocated(Rt(_final(**contradiction)), attempt)
    assert not SaladRouteProvider._guardian_never_allocated(None, attempt)
    assert not SaladRouteProvider._guardian_never_allocated(
        Rt(project_guardian_final(CLEAN)), attempt
    )


def test_the_allocation_change_is_not_a_never_allocated_cause():
    assert "allocation_changed" not in NEVER_ALLOCATED_CAUSES


# -- F2: only the marker widens settlement -------------------------------------------------------

PROVIDER_CLOSED = dict(
    status="reconciled",
    reason=RECONCILE_PROVIDER,
    allocation_uncertain=True,
    published_hourly_rate_usd="0.5",
    estimated_exposure_cents="1.42",
)


def _bounded(final, failure_class):
    driver = object.__new__(SaladStageDriver)
    row = {"guardian_final_json": json.dumps(dict(CLEAN, **final))}
    attempt = {
        "hold_cents": 5,
        "failure_class": failure_class,
        "failure_detail": "x",
        "salad_verdict": "failed",
    }
    return driver.bounded_hold(attempt, row)


def test_a_provider_confirmed_close_settles_only_with_the_marker():
    marked = dict(PROVIDER_CLOSED, never_allocated=True)
    assert _bounded(marked, INFRA_SALAD_NEVER_ALLOCATED) == 2
    # The allocation timeout and the provisioning overrun keep today's behaviour: a reconciled,
    # uncertain close bounds nothing for them.
    timeout = dict(
        PROVIDER_CLOSED, allocation_timeout={"elapsed_seconds": 9, "deadline_seconds": 9}
    )
    assert _bounded(timeout, "infra_allocation_timeout") is None
    overrun = dict(
        PROVIDER_CLOSED,
        route_deadline={
            "running_seconds": 0,
            "limit": "route_deadline",
            "custody_work_begun": False,
        },
    )
    assert _bounded(overrun, "infra_salad_provisioning_overrun") is None
    assert _never_marked({"guardian_final_json": json.dumps(dict(CLEAN, **marked))})
    assert not _never_marked({"guardian_final_json": json.dumps(dict(CLEAN, **timeout))})
    assert not _never_marked({"guardian_final_json": json.dumps(dict(CLEAN, **overrun))})


def test_a_stopped_allocation_timeout_still_settles_at_its_estimate():
    stopped = dict(
        estimated_exposure_cents="0.2",
        allocation_timeout={"elapsed_seconds": 9, "deadline_seconds": 9},
    )
    assert _bounded(stopped, "infra_allocation_timeout") == 1


# -- F3: the safety service keeps the marker only when the reservation shows no sighting ---------


@pytest.mark.parametrize(
    "sighting",
    [
        {"allocation": "alloc:machine"},
        {"machine": "machine"},
        {"seen_running": 1},
        {"seen_running_at": 12.0},
        {"first_running_at": 12.0},
        {"allocation_uncertain": 1},
    ],
)
def test_any_reservation_sighting_drops_the_marker(sighting):
    clear = dict(
        allocation=None,
        machine=None,
        seen_running=0,
        seen_running_at=None,
        first_running_at=None,
        allocation_uncertain=0,
    )
    assert SaladSafetyService._sighted(clear) is False
    assert SaladSafetyService._sighted(dict(clear, **sighting)) is True


# -- an events read that read nothing no longer contradicts the marker (ADR 0225 amendment) -----


def _events(outcome="empty", events=(), exit_codes=(), machines=0, **extra):
    return dict(
        outcome=outcome,
        events=list(events),
        exit_codes=list(exit_codes),
        machines=machines,
        **extra,
    )


def test_the_nothing_read_outcomes_are_closed_outcomes_other_than_read():
    assert EVENTS_NOTHING_READ < OUTCOMES and "read" not in EVENTS_NOTHING_READ
    assert EVENTS_NOTHING_READ == OUTCOMES - {"read"}


@pytest.mark.parametrize("outcome", sorted(EVENTS_NOTHING_READ))
def test_a_read_of_nothing_does_not_contradict(outcome):
    assert not events_contradict_never_allocated(empty_record(outcome))
    assert not events_contradict_never_allocated(None)


@pytest.mark.parametrize(
    "record",
    [
        _events("read"),  # a successful read is never "nothing read", even with no events
        _events("empty", events=["instance_allocated"]),
        _events("unavailable", events=["other"]),
        _events("empty", exit_codes=[0]),
        _events("unavailable", exit_codes=[137]),
        _events("empty", machines=1),
        _events("log_quota_exhausted", machines=2),
        _events("read", events=["instance_started"], machines=1),
    ],
)
def test_a_read_that_shows_anything_still_contradicts(record):
    assert events_contradict_never_allocated(record)


@pytest.mark.parametrize(
    "record",
    [
        {"outcome": "empty"},  # keys missing
        _events("empty", note="x"),  # a key outside the closed shape
        _events("nothing"),  # an outcome outside the closed set
        _events("empty", machines=-1),
        _events("empty", machines="0"),
        _events("empty", events="none"),
        _events("empty", exit_codes=[300]),
        "empty",
        [],
    ],
)
def test_a_malformed_record_still_contradicts(record):
    assert events_contradict_never_allocated(record)


def _stored(**over):
    return {"guardian_final_json": json.dumps(_final(**over))}


@pytest.mark.parametrize(
    ("over", "marked"),
    [
        ({}, True),
        ({"start_events": empty_record("empty")}, True),
        ({"start_events": empty_record("unavailable")}, True),
        ({"start_events": empty_record("log_quota_exhausted")}, True),
        ({"start_events": _events("read")}, False),
        ({"start_events": _events("empty", machines=1)}, False),
        ({"start_events": _events("empty", exit_codes=[1])}, False),
        ({"start_events": _events("unavailable", events=["image_pull"])}, False),
        ({"start_events": {"outcome": "empty"}}, False),
        ({"start_events": empty_record("empty"), "never_allocated": None}, False),
        ({"start_events": empty_record("empty"), "status": "armed"}, False),
        ({"start_events": empty_record("empty"), "start_failure": {"machines": 3}}, False),
        (
            {
                "start_events": empty_record("empty"),
                "allocation_timeout": {"elapsed_seconds": 9, "deadline_seconds": 9},
            },
            False,
        ),
        (
            {
                "start_events": empty_record("empty"),
                "route_deadline": {"running_seconds": 900, "limit": "route_deadline"},
            },
            False,
        ),
    ],
)
def test_classification_and_settlement_read_one_predicate(over, marked):
    """The class (the provider's observation), the settlement widening (``_never_marked``) and the
    never-ran settlement path (``_never_allocated``) agree on every marked final."""
    from tessera_control.campaign_provider_salad import SaladRouteProvider

    row = _stored(**over)
    final = json.loads(row["guardian_final_json"])

    class Rt:
        def _one(self, *_):
            return row

    assert never_allocated_marked(final) is marked
    assert SaladRouteProvider._guardian_never_allocated(Rt(), {"id": "a1"}) is marked
    assert _never_marked(row) is marked
    if "allocation_timeout" not in over and "route_deadline" not in over:
        # (an allocation timeout or a provisioning overrun has its own never-ran record)
        assert _never_allocated(row) is marked


@pytest.mark.parametrize("outcome", ["empty", "unavailable"])
def test_settlement_agrees_with_the_class_for_an_empty_read(outcome):
    marked = dict(estimated_exposure_cents="1.42", never_allocated=True)
    marked["start_events"] = empty_record(outcome)
    assert _bounded(marked, INFRA_SALAD_NEVER_ALLOCATED) == 2  # the estimate, not the hold
    closed = dict(PROVIDER_CLOSED, never_allocated=True, start_events=empty_record(outcome))
    assert _bounded(closed, INFRA_SALAD_NEVER_ALLOCATED) == 2
    seen = dict(marked, start_events=_events(outcome, machines=1))
    assert _bounded(seen, "salad_not_passed") == 5  # contradicted: the whole hold, as today


@pytest.mark.parametrize("outcome", ["empty", "unavailable"])
def test_an_empty_or_unavailable_read_is_retried_as_never_allocated(tmp_path, outcome):
    world = _control(tmp_path, infra_retries=1)
    run(world, _final(start_events=empty_record(outcome)), passed=False)
    world.tick_until(lambda: len(_attempts(world)) >= 2)
    first = world.row("SELECT * FROM campaign_stage_attempts WHERE attempt=1")
    assert (first["status"], first["failure_class"]) == (
        "failed_transient",
        INFRA_SALAD_NEVER_ALLOCATED,
    )
    assert first["settled_cents"] == 2 and 2 < HOLD  # settled like any never-allocated frame
    assert first["settlement_basis"] == "guardian_bounded_hold"


@pytest.mark.parametrize(
    "record",
    [
        _events("read", events=["instance_started"], machines=1),
        _events("empty", exit_codes=[1]),
        _events("unavailable", machines=1),
    ],
)
def test_a_read_that_shows_something_keeps_today_s_failure(tmp_path, record):
    """(A malformed stored record contradicts too: see the unit cases above. The executor never
    records one, and settlement refuses to parse such a final at all, holding the attempt.)"""
    world = _control(tmp_path, infra_retries=1)
    run(world, _final(start_events=record), passed=False)
    world.tick_until(lambda: world.status() == "failed")
    attempt = world.attempt()
    assert attempt["failure_class"] != INFRA_SALAD_NEVER_ALLOCATED
    assert attempt["settled_cents"] in (None, HOLD)
    assert len(_attempts(world)) == 1


def test_an_unmarked_final_with_an_empty_read_is_unchanged():
    row = {"guardian_final_json": json.dumps(dict(project_guardian_final(CLEAN)))}
    stored = json.loads(row["guardian_final_json"])
    stored["start_events"] = empty_record("empty")
    row = {"guardian_final_json": json.dumps(stored)}
    assert not _never_marked(row) and not _never_allocated(row)


# -- the campaign receipt shows the recorded marker and first stop cause ------------------------


def _receipt_attempt(world):
    from tessera_control.campaign_receipts import build_receipt

    campaign = dict(world.row("SELECT * FROM campaigns WHERE id=?", world.campaign_id))
    with world.runner.store.runner_connection() as connection:
        receipt, _ = build_receipt(connection, campaign, campaign["status"])
    (stage,) = [s for s in receipt["stages"] if s["stage_key"] == "g1"]
    return stage["attempts"][0]


def test_the_receipt_carries_the_recorded_marker_and_first_stop_cause(tmp_path):
    world = _control(tmp_path, infra_retries=0)
    final = project_guardian_final(
        dict(
            MARKED,
            stop_cause="deadline",
            estimated_exposure_cents="1.42",
            start_events=empty_record("unavailable"),
        )
    )
    assert final["stop_cause"] == "deadline" and final["never_allocated"] is True
    run(world, final, passed=False)
    world.tick_until(lambda: world.status() == "failed")
    entry = _receipt_attempt(world)
    assert entry["guardian_never_allocated"] is True
    assert entry["guardian_first_stop_cause"] == "deadline"
    assert entry["guardian_start_events"] == empty_record("unavailable")


def test_a_receipt_without_them_keeps_its_shape(tmp_path):
    world = _control(tmp_path, infra_retries=0)
    run(world, dict(CLEAN, reason="allocation_changed"), passed=False)
    world.tick_until(lambda: world.status() == "failed")
    entry = _receipt_attempt(world)
    assert "guardian_never_allocated" not in entry
    assert "guardian_first_stop_cause" not in entry
