"""A Salad group that never gets an instance is cancelled at its allocation deadline.

Guardian (provider-neutral wording, fakes only), the service setting, the receipt evidence and the
retryable placement failure on the control side."""

import json

import pytest
from salad_campaign_fixture import SaladWorld, salad_provider_reset, salad_stage  # noqa: F401
from test_campaign_salad_settlement import CLEAN, run

from tessera_control.campaign_models import SALAD_NOT_PASSED_CLASSES
from tessera_control.salad_custody import CustodyBinding, SaladCustody
from tessera_control.salad_guardian import (
    ALLOCATION_TIMEOUT_REASON,
    GuardianAssignment,
    ProviderObservation,
    SaladGuardian,
)

OPERATION = "operation"
LIMIT = 120


@pytest.fixture
def world(tmp_path):
    tmp_path.chmod(0o700)
    clock = [100.0]
    binding = CustodyBinding("tenant", "project", OPERATION, 1, "artifact")
    custody = SaladCustody(tmp_path / "custody.db", clock=lambda: clock[0])
    custody.register(binding, byte_cap=10, file_cap=1)
    assignment = GuardianAssignment(
        binding,
        "org",
        "provider-project",
        "group-id",
        "attempt-operation",
        "unallocated",
        "sha256:image",
        2000,  # the route deadline is far beyond the allocation deadline
    )
    seen = {"state": "pending", "allocation": "unallocated", "count": 0, "started": True}
    stops = []

    def observe(a):
        return ProviderObservation(
            a.organization,
            a.provider_project,
            a.group_id,
            a.group_name,
            seen["allocation"],
            a.image_digest,
            seen["state"],
            clock[0],
            instance_count=seen["count"],
            group_started=seen["started"],
        )

    def stop(a):
        stops.append(a)
        return "pending"

    def make(db="guardian.db", **extra):
        kw = dict(
            custody=custody,
            observe=observe,
            stop=stop,
            clock=lambda: clock[0],
            allocation_seconds=LIMIT,
        )
        kw.update(extra)
        guardian = SaladGuardian(tmp_path / db, **kw)
        guardian.arm(assignment)
        return guardian

    guardian = make()
    yield guardian, clock, seen, stops, make
    try:
        guardian.close()
    except Exception:
        pass


def step(guardian, clock, seconds=2):
    """Advance in poll-sized chunks, heartbeating each (the guardian stops on a missed poll)."""
    remaining, status = seconds, None
    while remaining > 0:
        chunk = min(5, remaining)
        clock[0] += chunk
        remaining -= chunk
        guardian.heartbeat(OPERATION)
        status = guardian.tick(OPERATION)
    return status


def test_a_group_that_never_gets_an_instance_is_cancelled_at_the_allocation_deadline(world):
    guardian, clock, seen, stops, _ = world
    step(guardian, clock)  # first poll: the group is started, the clock starts
    assert step(guardian, clock, LIMIT - 20)["stop_cause"] is None and not stops
    status = step(guardian, clock, 30)
    assert status["stop_cause"] == ALLOCATION_TIMEOUT_REASON and stops
    record = status["allocation_timeout"]
    assert record["deadline_seconds"] == LIMIT and LIMIT <= record["elapsed_seconds"] < LIMIT + 10
    # Cancelled through the ordinary stop path, which is retried but never re-created.
    assert status["status"] == "unknown" and status["orphan"] is True


def test_the_clock_starts_when_the_group_is_started_not_when_it_is_armed(world):
    guardian, clock, seen, stops, _ = world
    seen["started"] = False  # created but stopped: input delivery and settle wait happen here
    assert step(guardian, clock, LIMIT * 3)["stop_cause"] is None and not stops
    seen["started"] = True
    step(guardian, clock)
    assert step(guardian, clock, LIMIT - 20)["stop_cause"] is None and not stops
    assert step(guardian, clock, 30)["stop_cause"] == ALLOCATION_TIMEOUT_REASON


def test_an_instance_that_is_still_pulling_its_image_disables_the_deadline_for_good(world):
    guardian, clock, seen, stops, _ = world
    step(guardian, clock)
    seen["count"] = 1  # allocated/downloading: not running, but it exists
    step(guardian, clock, 10)
    seen["count"] = 0  # a later empty read must not bring the deadline back
    status = step(guardian, clock, LIMIT * 5)
    assert status["stop_cause"] is None and not stops
    assert "allocation_timeout" not in status


@pytest.mark.parametrize("evidence", [{"state": "running"}, {"allocation": "alloc-a"}])
def test_an_allocation_or_a_running_instant_disables_it(world, evidence):
    guardian, clock, seen, stops, _ = world
    step(guardian, clock)
    seen.update(evidence)
    step(guardian, clock, 10)
    seen.update(state="pending", allocation="alloc-a", count=0)
    assert step(guardian, clock, LIMIT * 5)["stop_cause"] is None and not stops


@pytest.mark.parametrize("missing", ["instance_count", "group_started"])
def test_an_adapter_that_cannot_say_never_triggers_it(world, missing):
    guardian, clock, seen, stops, _ = world
    seen["count" if missing == "instance_count" else "started"] = None
    assert step(guardian, clock, LIMIT * 4)["stop_cause"] is None and not stops


def test_the_default_without_a_setting_is_no_allocation_deadline(world):
    guardian, clock, seen, stops, make = world
    plain = make(db="plain.db", allocation_seconds=None)
    assert step(plain, clock, LIMIT * 4)["stop_cause"] is None
    plain.close()


def test_the_route_deadline_is_untouched_and_still_wins_when_earlier(world, tmp_path):
    guardian, clock, seen, stops, make = world
    short = GuardianAssignment(
        CustodyBinding("tenant", "project", "op2", 1, "artifact"),
        "org",
        "provider-project",
        "group-id",
        "attempt-op2",
        "unallocated",
        "sha256:image",
        clock[0] + 90,  # earlier than the allocation deadline
    )
    guardian.custody.register(short.binding, byte_cap=10, file_cap=1)
    guardian.arm(short)
    status = None
    for _ in range(40):
        clock[0] += 5
        guardian.heartbeat("op2")
        status = guardian.tick("op2")
    assert status["stop_cause"] == "deadline"


def test_a_non_fresh_read_that_shows_an_instance_stops_the_guardian_not_the_deadline(world):
    guardian, clock, seen, stops, _ = world
    step(guardian, clock)
    seen["count"] = 1
    clock[0] += 400  # the observation below is older than the poll window: not fresh
    guardian.heartbeat(OPERATION)
    status = guardian.tick(OPERATION)
    assert status["stop_cause"] != ALLOCATION_TIMEOUT_REASON
    seen["count"] = 0
    assert step(guardian, clock, LIMIT * 3)["stop_cause"] != ALLOCATION_TIMEOUT_REASON


@pytest.mark.parametrize("value", [59, 3601, 0, True, 90.5, "120", -1])
def test_an_invalid_allocation_setting_refuses_at_startup(world, value):
    guardian, clock, seen, stops, make = world
    with pytest.raises(ValueError, match="invalid_allocation_seconds"):
        make(db="invalid.db", allocation_seconds=value)


def test_a_group_that_never_starts_never_starts_the_allocation_clock(world):
    guardian, clock, seen, stops, _ = world
    guardian.db.execute("UPDATE assignments SET alloc_started_at=NULL, instance_seen=0")
    guardian.db.commit()
    seen["started"] = False  # never starts, so the clock is never set
    assert step(guardian, clock, LIMIT * 4)["stop_cause"] is None


# -- the service setting ------------------------------------------------------------------


@pytest.mark.parametrize("value", [0, 59, 3601, 1.5, True, "600", None])
def test_the_service_refuses_an_invalid_allocation_deadline(tmp_path, value):
    from cryptography.hazmat.primitives.asymmetric import ec
    from test_salad_safety_service import Provider, make_service

    tmp_path.chmod(0o700)
    with pytest.raises(ValueError, match="invalid_allocation_deadline"):
        make_service(
            tmp_path,
            lambda: 100,
            ec.generate_private_key(ec.SECP256R1()),
            Provider(),
            allocation_deadline_seconds=value,
        )


def test_the_service_default_is_600_and_shows_in_status(tmp_path):
    from cryptography.hazmat.primitives.asymmetric import ec
    from test_salad_safety_service import Provider, make_service

    tmp_path.chmod(0o700)
    service = make_service(
        tmp_path, lambda: 100, ec.generate_private_key(ec.SECP256R1()), Provider()
    )
    assert service.allocation_deadline_seconds == 600
    assert service.guardian.allocation_seconds == 600


def test_the_service_observation_counts_an_instance_that_is_still_pulling():
    from tessera_control.salad_safety_service import _group_started, _instance_count

    counts = dict(allocating_count=0, creating_count=0, running_count=0, stopping_count=0)
    assert _instance_count({"instance_status_counts": counts}) == 0
    # a group still waiting for a node (allocating) has no machine: it is not an instance
    assert _instance_count({"instance_status_counts": {**counts, "allocating_count": 1}}) == 0
    # a creating instance is named by no machine in counts: not an allocation
    assert _instance_count({"instance_status_counts": {**counts, "creating_count": 1}}) == 0
    assert _instance_count({"instance_status_counts": {**counts, "running_count": 1}}) == 1
    assert _instance_count({"instances": [{"state": "allocating"}]}) == 0
    assert _instance_count({"instances": [{"state": "creating"}]}) == 0
    assert _instance_count({"instances": [{"state": "downloading", "machine_id": "m"}]}) == 1
    assert (
        _instance_count({"instance_status_counts": counts, "instance_counts_complete": False})
        is None
    )
    assert _instance_count({}) is None
    assert _group_started({"state": "stopped"}) is False
    assert _group_started({"state": "pending", "pending_change": False}) is True
    # the create-settle transient and an adapter that cannot say are not start evidence
    assert _group_started({"state": "pending", "pending_change": True}) is False
    assert _group_started({"state": "pending"}) is False
    assert _group_started({}) is None


# -- the receipt evidence ------------------------------------------------------------------


def test_the_final_carries_the_timeout_and_stays_within_the_stored_bound():
    from tessera_control.campaign_salad_executor import project_guardian_final

    status = dict(
        CLEAN,
        reason="allocation_timeout",
        stop_cause="allocation_timeout",
        allocation_timeout={"elapsed_seconds": 123, "deadline_seconds": 120},
    )
    final = project_guardian_final(status)
    assert final["allocation_timeout"] == {"elapsed_seconds": 123, "deadline_seconds": 120}
    assert len(json.dumps(final, sort_keys=True, separators=(",", ":"))) <= 2000
    plain = project_guardian_final(dict(CLEAN))
    assert "allocation_timeout" not in plain  # the shape of every other run is unchanged
    other = project_guardian_final(
        dict(CLEAN, stop_cause="deadline", allocation_timeout={"elapsed_seconds": 1})
    )
    assert "allocation_timeout" not in other


def test_the_live_check_reports_the_timeout_as_its_reason_and_it_survives_the_stop_path():
    from tessera_control.salad_live_check import _allocation_timeout

    assert _allocation_timeout({"elapsed_seconds": 130, "deadline_seconds": 120}) == {
        "elapsed_seconds": 130,
        "deadline_seconds": 120,
    }
    for bad in (None, {}, {"elapsed_seconds": "1", "deadline_seconds": 2}, [1]):
        assert _allocation_timeout(bad) is None


# -- control: a retryable placement failure, never a stage logic failure -------------------

TIMEOUT_FINAL = dict(
    CLEAN,
    reason="allocation_timeout",
    estimated_exposure_cents="0",
    allocation_timeout={"elapsed_seconds": 125, "deadline_seconds": 120},
)


def _timeout_world(tmp_path, *, infra_retries):
    retry = {"max_attempts": 1, "infra_retries": infra_retries}
    return SaladWorld(tmp_path, stages=lambda env: [salad_stage(env, retry=retry)])


def test_a_timed_out_attempt_fails_permanently_when_no_infrastructure_retry_is_enabled(tmp_path):
    world = _timeout_world(tmp_path, infra_retries=0)
    run(world, TIMEOUT_FINAL, passed=False)
    world.tick_until(lambda: world.attempt()["status"] in {"failed_permanent", "failed_transient"})
    attempt = world.attempt()
    assert attempt["failure_class"] == "infra_allocation_timeout"
    assert attempt["status"] == "failed_permanent"  # bounded: never an unbounded retry
    assert "no infrastructure retry left" in attempt["failure_detail"]
    assert attempt["failure_class"] not in SALAD_NOT_PASSED_CLASSES  # not a stage logic failure


def test_a_timed_out_attempt_is_a_retryable_placement_failure_within_the_bound(tmp_path):
    world = _timeout_world(tmp_path, infra_retries=1)
    run(world, TIMEOUT_FINAL, passed=False)
    # Not a scientific retry: max_attempts is 1, yet a second attempt is placed (with its own
    # hold under the campaign and project caps), so look at attempt 1 by number.
    world.tick_until(
        lambda: world.row("SELECT count(*) AS n FROM campaign_stage_attempts")["n"] >= 2
    )
    assert world.row("SELECT count(*) AS n FROM campaign_stage_attempts")["n"] == 2
    first = world.row("SELECT * FROM campaign_stage_attempts WHERE attempt=1")
    assert first["status"] == "failed_transient"
    assert first["failure_class"] == "infra_allocation_timeout"
    assert "retry 1 of 1" in first["failure_detail"]


def test_the_receipt_shows_the_timeout_with_the_spend_so_far(tmp_path):
    world = _timeout_world(tmp_path, infra_retries=0)
    run(world, TIMEOUT_FINAL, passed=False)
    world.tick_until(lambda: world.status() == "failed")
    receipt = json.loads(world.row("SELECT receipt_json FROM campaign_receipts")["receipt_json"])
    entry = receipt["stages"][0]["attempts"][0]
    assert entry["allocation_timeout"] == {
        "reason": "allocation_timeout",
        "elapsed_seconds": 125,
        "deadline_seconds": 120,
    }
    assert entry["guardian_estimate"]["label"] == "estimate_not_invoice"
    assert entry["guardian_estimate"]["estimated_exposure_cents"] == "0"


def test_the_executor_reported_reason_alone_is_not_a_placement_failure(tmp_path):
    from tessera_control.campaign_provider_salad import SaladRouteProvider

    provider = SaladRouteProvider(SaladWorld(tmp_path).profiles)
    base = {"salad_evidence_digest": "e" * 64, "manifest_id": "m1", "salad_verdict": "failed"}
    forged = provider.observe(
        None, {**base, "failure_detail": "live receipt not passed: allocation_timeout"}
    )
    assert forged.outcome == "failed_permanent" and forged.failure_class in SALAD_NOT_PASSED_CLASSES


def test_the_retry_detail_keeps_the_deadline_and_elapsed_seconds(tmp_path):
    world = _timeout_world(tmp_path, infra_retries=1)
    run(world, TIMEOUT_FINAL, passed=False)
    world.tick_until(
        lambda: world.row("SELECT count(*) AS n FROM campaign_stage_attempts")["n"] >= 2
    )
    first = world.row("SELECT * FROM campaign_stage_attempts WHERE attempt=1")
    assert "120s (elapsed 125s)" in first["failure_detail"]


# -- a no-capacity group reports ``running`` with no machine (q-2625) ---------------------------

# The shape of a started Salad group with no capacity: group status running, one instance
# waiting for a node, nothing placed, no allocation id.
NO_CAPACITY = {
    "provider_id": "group-id",
    "state": "running",
    "instance_status_counts": dict(
        allocating_count=1, creating_count=0, running_count=0, stopping_count=0
    ),
    "instance_counts_complete": True,
    "pending_change": False,
}
PLACED = {
    **NO_CAPACITY,
    "instance_status_counts": dict(
        allocating_count=0, creating_count=0, running_count=1, stopping_count=0
    ),
}


def _from_group(observation):
    from tessera_control.salad_safety_service import _group_started, _instance_count, _running

    return dict(
        state="running" if _running(observation) else "pending",
        count=_instance_count(observation),
        started=_group_started(observation),
    )


def test_a_no_capacity_group_is_neither_running_nor_an_instance():
    from tessera_control.salad_safety_service import _instance_count, _running

    assert _running(NO_CAPACITY) is False and _instance_count(NO_CAPACITY) == 0
    empty = {
        **NO_CAPACITY,
        "instance_status_counts": dict.fromkeys(
            ("allocating_count", "creating_count", "running_count", "stopping_count"), 0
        ),
    }
    assert _running(empty) is False
    assert _running(PLACED) is True and _instance_count(PLACED) == 1
    # fail closed where the read cannot say: a running group with unknown counts still runs
    assert _running({"state": "running"}) is True
    assert _running({**NO_CAPACITY, "instance_counts_complete": False}) is True
    assert _running({"state": "running", "instances": [{"state": "creating"}]}) is True
    assert _running({"state": "pending", "instances": [{"state": "running"}]}) is True
    stopping = {
        **PLACED,
        "instance_status_counts": {
            **PLACED["instance_status_counts"],
            "running_count": 0,
            "stopping_count": 1,
        },
    }
    assert _running(stopping) is True


def test_a_no_capacity_group_read_fires_the_deadline_and_never_accrues(world):
    guardian, clock, seen, stops, _ = world
    seen.update(_from_group(NO_CAPACITY))
    assert seen["state"] == "pending"
    step(guardian, clock)  # the clock starts: nothing latched it off
    assert step(guardian, clock, LIMIT - 20)["stop_cause"] is None and not stops
    status = step(guardian, clock, 30)
    assert status["stop_cause"] == ALLOCATION_TIMEOUT_REASON and stops
    assert status["allocation_timeout"]["deadline_seconds"] == LIMIT


def test_a_placed_running_instance_disables_the_deadline(world):
    guardian, clock, seen, stops, _ = world
    seen.update(_from_group(NO_CAPACITY))
    step(guardian, clock)
    seen.update(_from_group(PLACED), allocation="alloc-a")
    step(guardian, clock, 10)
    seen.update(_from_group(NO_CAPACITY))
    assert step(guardian, clock, LIMIT * 5)["stop_cause"] is None and not stops


def test_a_no_capacity_group_starts_no_accrual():
    from tessera_control import salad_safety_service as service

    # the accrual start (first_running_at) and the deadline both key on _running
    assert service._running(NO_CAPACITY) is False
    assert service._running(PLACED) is True
    assert service._positively_not_running({"state": "running", "instances": []}) is False


def test_a_route_limit_with_no_allocation_is_recorded_as_a_retryable_timeout(world):
    guardian, clock, seen, stops, make = world
    short = GuardianAssignment(
        CustodyBinding("tenant", "project", "op3", 1, "artifact"),
        "org",
        "provider-project",
        "group-id",
        "attempt-op3",
        "unallocated",
        "sha256:image",
        clock[0] + 90,  # the route limit falls before the allocation deadline
    )
    guardian.custody.register(short.binding, byte_cap=10, file_cap=1)
    guardian.arm(short)
    status = None
    for _ in range(40):
        clock[0] += 5
        guardian.heartbeat("op3")
        status = guardian.tick("op3")
    assert status["stop_cause"] == "deadline"
    assert status["allocation_timeout"]["elapsed_seconds"] > 0


def _route_limit_status(world):
    guardian, clock, seen, stops, make = world
    short = GuardianAssignment(
        CustodyBinding("tenant", "project", "op4", 1, "artifact"),
        "org",
        "provider-project",
        "group-id",
        "attempt-op4",
        "unallocated",
        "sha256:image",
        clock[0] + 90,
    )
    guardian.custody.register(short.binding, byte_cap=10, file_cap=1)
    guardian.arm(short)
    status = None
    for _ in range(40):
        clock[0] += 5
        guardian.heartbeat("op4")
        status = guardian.tick("op4")
    return status


def test_the_route_limit_evidence_survives_the_control_projection():
    from tessera_control.campaign_salad_executor import project_guardian_final

    raw = dict(CLEAN, stop_cause="deadline", allocation_timeout=TIMEOUT_FINAL["allocation_timeout"])
    assert project_guardian_final(raw)["allocation_timeout"] == TIMEOUT_FINAL["allocation_timeout"]
    # Only the two causes the guardian writes it for keep it; any other stop never does.
    for cause in ("control_disconnect", "provider_unknown", None):
        assert "allocation_timeout" not in project_guardian_final(dict(raw, stop_cause=cause))
    assert "allocation_timeout" not in project_guardian_final(dict(raw, allocation_timeout=None))


def test_a_route_limit_with_no_instance_is_retried_as_an_allocation_timeout(world, tmp_path):
    from tessera_control.campaign_salad_executor import project_guardian_final

    status = _route_limit_status(world)
    assert status["stop_cause"] == "deadline"
    final = project_guardian_final(
        dict(
            CLEAN,
            stop_cause=status["stop_cause"],
            allocation_timeout=status["allocation_timeout"],
        )
    )
    assert (
        final["allocation_timeout"]["elapsed_seconds"]
        == status["allocation_timeout"]["elapsed_seconds"]
    )
    other = tmp_path / "control-world"
    other.mkdir(mode=0o700)
    control = _timeout_world(other, infra_retries=1)
    run(control, final, passed=False)
    control.tick_until(
        lambda: control.row("SELECT count(*) AS n FROM campaign_stage_attempts")["n"] >= 2
    )
    first = control.row("SELECT * FROM campaign_stage_attempts WHERE attempt=1")
    assert first["status"] == "failed_transient"
    assert first["failure_class"] == "infra_allocation_timeout"


def test_a_route_limit_after_an_instance_was_seen_is_not_a_timeout(world):
    guardian, clock, seen, stops, _ = world
    seen.update(_from_group(PLACED), allocation="alloc-a")
    step(guardian, clock, 10)
    seen.update(_from_group(NO_CAPACITY))  # same allocation id, group now empty
    status = step(guardian, clock, 2000)
    assert status["stop_cause"] == "deadline" and "allocation_timeout" not in status


# -- an allocating instance with no machine never disables the deadline ---------------------------

ALLOCATING_NO_MACHINE = {
    "provider_id": "group-id",
    "state": "running",
    "instances": [{"state": "allocating", "machine_id": None}],
    "instance_status_counts": dict(
        allocating_count=1, creating_count=0, running_count=0, stopping_count=0
    ),
    "instance_counts_complete": True,
    "pending_change": False,
}
ALLOCATING_WITH_MACHINE = {
    **ALLOCATING_NO_MACHINE,
    "instances": [{"state": "allocating", "machine_id": "m" * 32}],
}
GONE = {
    **NO_CAPACITY,
    "instance_status_counts": dict.fromkeys(
        ("allocating_count", "creating_count", "running_count", "stopping_count"), 0
    ),
    "instances": [],
}


@pytest.fixture
def flaky(world, tmp_path):
    """The same guardian, but a read can be made to fail (a timeout) via ``mode['fail']``."""
    guardian, clock, seen, stops, make = world
    mode = {"fail": False}

    def observe(a):
        if mode["fail"]:
            raise TimeoutError("provider read timed out")
        return ProviderObservation(
            a.organization,
            a.provider_project,
            a.group_id,
            a.group_name,
            seen["allocation"],
            a.image_digest,
            seen["state"],
            clock[0],
            instance_count=seen["count"],
            group_started=seen["started"],
        )

    mode["custody"] = False
    guardian = make("flaky.db", observe=observe, custody_started=lambda op: mode["custody"])
    return guardian, clock, seen, stops, mode


def test_an_allocating_instance_without_a_machine_does_not_disable_the_deadline(flaky):
    guardian, clock, seen, stops, mode = flaky
    seen.update(_from_group(GONE))
    step(guardian, clock)  # the group is started: the clock starts
    seen.update(_from_group(ALLOCATING_NO_MACHINE))
    assert seen["count"] == 0 and seen["state"] == "pending"
    step(guardian, clock, 30)  # a fresh, exact poll sees it: not placed
    seen.update(_from_group(GONE))  # then it disappears
    assert step(guardian, clock, LIMIT - 60)["stop_cause"] is None and not stops
    status = step(guardian, clock, 60)
    assert status["stop_cause"] == ALLOCATION_TIMEOUT_REASON and stops
    assert status["allocation_timeout"]["deadline_seconds"] == LIMIT


def test_an_allocating_instance_with_a_machine_still_disables_it(flaky):
    guardian, clock, seen, stops, mode = flaky
    seen.update(_from_group(GONE))
    step(guardian, clock)
    seen.update(_from_group(ALLOCATING_WITH_MACHINE))
    assert seen["count"] == 1  # placed (the 10:32 decision)
    step(guardian, clock, 10)
    seen.update(_from_group(GONE))
    status = step(guardian, clock, LIMIT * 5)
    assert status["stop_cause"] is None and not stops and "allocation_timeout" not in status


def test_failed_reads_after_an_unplaced_sighting_do_not_prevent_the_deadline(flaky):
    guardian, clock, seen, stops, mode = flaky
    seen.update(_from_group(GONE))
    step(guardian, clock)
    seen.update(_from_group(ALLOCATING_NO_MACHINE))
    step(guardian, clock, LIMIT - 3)  # reads keep answering until just before the deadline
    mode["fail"] = True  # then they time out; the next poll lands after it
    status = None
    for _ in range(60):
        status = step(guardian, clock, 5)
        if status["stop_cause"] is not None:
            break
    assert status["stop_cause"] == ALLOCATION_TIMEOUT_REASON
    assert status["allocation_timeout"]["elapsed_seconds"] >= LIMIT
    # kept through control's projection, so control retries it as infra_allocation_timeout
    from tessera_control.campaign_salad_executor import project_guardian_final

    final = project_guardian_final(
        dict(
            CLEAN,
            stop_cause=status["stop_cause"],
            allocation_timeout=status["allocation_timeout"],
        )
    )
    assert final["allocation_timeout"]["elapsed_seconds"] >= LIMIT


def test_failed_reads_never_fire_it_once_a_placed_instance_was_seen(flaky):
    guardian, clock, seen, stops, mode = flaky
    seen.update(_from_group(GONE))
    step(guardian, clock)
    seen.update(_from_group(ALLOCATING_WITH_MACHINE))
    step(guardian, clock, 10)
    mode["fail"] = True
    status = None
    for _ in range(60):
        status = step(guardian, clock, 5)
        if status["stop_cause"] is not None:
            break
    assert status["stop_cause"] != ALLOCATION_TIMEOUT_REASON
    assert "allocation_timeout" not in status


def test_failed_reads_before_the_clock_started_never_fire_it(flaky):
    guardian, clock, seen, stops, mode = flaky
    mode["fail"] = True  # the group was never seen started
    status = step(guardian, clock, LIMIT * 3)
    assert status["stop_cause"] != ALLOCATION_TIMEOUT_REASON
    assert "allocation_timeout" not in status


def _fail_past_the_deadline(guardian, clock, seen, mode):
    seen.update(_from_group(GONE))
    step(guardian, clock)
    seen.update(_from_group(ALLOCATING_NO_MACHINE))
    step(guardian, clock, LIMIT - 3)
    mode["fail"] = True
    status = None
    for _ in range(60):
        status = step(guardian, clock, 5)
        if status["stop_cause"] is not None:
            break
    return status


def test_failed_reads_after_custody_began_never_become_an_allocation_timeout(flaky):
    guardian, clock, seen, stops, mode = flaky
    mode["custody"] = True  # input fetched or output written: not an unallocated empty group
    status = _fail_past_the_deadline(guardian, clock, seen, mode)
    assert status["stop_cause"] == "provider_unavailable"
    assert "allocation_timeout" not in status


def test_an_adapter_that_cannot_say_or_raises_never_fires_the_read_failure_timeout(flaky, tmp_path):
    guardian, clock, seen, stops, mode = flaky

    def boom(operation):
        raise RuntimeError("custody lookup failed")

    guardian.custody_started = boom
    status = _fail_past_the_deadline(guardian, clock, seen, mode)
    assert status["stop_cause"] == "provider_unavailable"
    assert "allocation_timeout" not in status
    guardian.custody_started = None
    assert guardian._allocation_expired(OPERATION, clock[0] + 10**6) is None


def test_a_database_error_in_the_expiry_check_falls_back_to_the_ordinary_read_failure(
    flaky, monkeypatch
):
    guardian, clock, seen, stops, mode = flaky

    def broken(operation, now):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(guardian, "_allocation_expired", broken)
    status = _fail_past_the_deadline(guardian, clock, seen, mode)  # tick never raises
    status = step(guardian, clock, 600)  # the ordinary pre-start read-retry window runs out
    assert status["stop_cause"] == "provider_unavailable"
    assert "allocation_timeout" not in status


def test_a_placement_written_earlier_blocks_the_read_failure_timeout(flaky):
    guardian, clock, seen, stops, mode = flaky
    seen.update(_from_group(GONE))
    step(guardian, clock)
    # the placement is bound in the database (as an earlier read of the same tick would do)
    with guardian.db:
        guardian.db.execute(
            "UPDATE assignments SET assigned_allocation='alloc-a' WHERE operation=?", (OPERATION,)
        )
    assert guardian._allocation_expired(OPERATION, clock[0] + 10**6) is None
