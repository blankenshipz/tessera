"""Startup failures get one bounded pool of fresh attempts with backoff (ADR 0270).

Fakes only: the campaign runner over its local-provider harness with a fake clock, the
recorded-facts reader over a real test store, and the model and submit default directly. The
Salad live check's stop tail is covered in ``test_startup_stop_tail``."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from campaign_runner_harness import World, dump, stage_spec
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_agent_campaign_ops import _attempted, _crash, _earlier, _exit1_world, _finished, _host
from test_campaign_steering_controls import Steer
from test_precustody_reallocation_retry import KILLED, METRIC, OK, reallocate  # noqa: F401

from tessera_control import campaign_startup_retry as startup
from tessera_control.campaign_infra_retry import REALLOCATED_PRECUSTODY
from tessera_control.campaign_models import RetryPolicy
from tessera_control.campaign_runner import CampaignRunner
from tessera_control.campaign_salad_retry_default import SALAD_DEFAULT_STARTUP_RETRIES
from tessera_control.store import _connect

CRASH = "salad_container_exited_nonzero"
STEP = timedelta(seconds=20)

# -- the policy ---------------------------------------------------------------------------------


def test_startup_retries_default_off_and_keep_every_earlier_digest():
    policy = RetryPolicy()
    assert policy.startup_retries == 0
    assert "startup_retries" not in policy.model_dump(mode="json")
    assert policy.startup_pool == policy.max_reallocation_retries == 2
    on = RetryPolicy(startup_retries=2)
    assert on.model_dump(mode="json")["startup_retries"] == 2
    for bad in (-1, 4, True, "2"):
        with pytest.raises(ValueError):
            RetryPolicy(startup_retries=bad)


def test_startup_retries_are_counted_in_every_exposure_bound():
    base = RetryPolicy(max_attempts=1)
    on = RetryPolicy(max_attempts=1, startup_retries=2)
    assert on.worst_case_attempts == base.worst_case_attempts + 2
    assert on.hold_attempts == base.hold_attempts + 2
    # The whole pool is inside the hold count the task budget is approved over.
    assert on.startup_pool <= on.hold_attempts - on.max_attempts


def test_a_holdout_claim_refuses_startup_retries():
    from test_campaign_holdout import _pure, _refused

    _refused(_pure({"retry": {"max_attempts": 1, "startup_retries": 1}}), "no startup_retries")


# -- backoff ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("failures", "seconds"), [(0, 0), (1, 60), (2, 180), (3, 600), (4, 600), (9, 600)]
)
def test_backoff_is_one_three_then_ten_minutes(failures, seconds):
    assert startup.backoff_seconds(failures) == seconds


def test_backoff_is_due_only_after_the_delay_and_never_on_an_unknown_end():
    ended = datetime(2026, 12, 6, 10, 0, tzinfo=UTC)
    assert not startup.backoff_due(ended, 2, ended + timedelta(seconds=179))
    assert startup.backoff_due(ended, 2, ended + timedelta(seconds=180))
    assert not startup.backoff_due(None, 1, ended + timedelta(days=1))
    assert startup.parse_time(ended.strftime("%Y-%m-%dT%H:%M:%S.%fZ")) == ended
    assert startup.parse_time("garbage") is None and startup.parse_time(None) is None


def test_exit_1_retries_stay_inside_startup_retries_and_the_shared_pool():
    def room(retry, realloc=0, exit1=0):
        attempts = [
            {"id": f"r{n}", "failure_class": REALLOCATED_PRECUSTODY} for n in range(realloc)
        ]
        attempts += [{"id": f"e{n}", "failure_class": CRASH} for n in range(exit1)]
        return startup.exit1_room(retry, attempts, {f"e{n}" for n in range(exit1)})

    stored = RetryPolicy(max_attempts=1)  # startup_retries 0: reallocation room only
    assert stored.startup_pool == 2 and not room(stored)
    on = RetryPolicy(max_attempts=1, startup_retries=2)
    assert room(on) and room(on, exit1=1) and not room(on, exit1=2)
    assert not room(RetryPolicy(max_attempts=1, max_reallocation_retries=0, startup_retries=1), 1)


def _ended(world, cid):
    """Each startup failure's end as the runner recorded it once (never moved later)."""
    ended = {}
    for event in world.events_of(startup.STARTUP_FAILURE_EVENT):
        payload = event["payload"] if "payload" in event else json.loads(event["payload_json"])
        if payload["campaign_id"] == cid:
            ended[payload["attempt_id"]] = startup.parse_time(payload["ended_at"])
    return ended


# -- the runner, on a fake clock ----------------------------------------------------------------


def _world(tmp_path, retry=None):
    world = World(tmp_path)
    spec = world.env.spec()
    spec["stages"] = [
        stage_spec(world.env, "s1", metrics=METRIC, retry={"max_attempts": 1, **(retry or {})})
    ]
    return world, world.campaign(spec)["id"]


def _drive(world, cid, *, limit=400):
    """Runner ticks and worker polls with the runner's clock moving STEP per round."""
    clock = [datetime.now(UTC)]
    world.runner.now = lambda: clock[0]
    for _ in range(limit):
        world.runner.tick()
        world.poller.run(max_cycles=1)
        if world.status(cid) in {"succeeded", "stopped", "failed", "cancelled"}:
            return clock[0]
        clock[0] += STEP
    raise AssertionError("campaign did not finish\n" + dump(world, cid))


def _created(world, cid):
    return [
        datetime.fromisoformat(a["created_at"].replace("Z", "+00:00")) for a in world.attempts(cid)
    ]


def test_a_burst_of_three_reallocations_in_twenty_minutes_does_not_fail_the_stage(
    tmp_path,
    reallocate,  # noqa: F811
):
    reallocate["left"] = 3
    world, cid = _world(tmp_path, retry={"startup_retries": 2})
    world.scenarios = [(KILLED, OK)] * 3 + [(0, OK)]
    _drive(world, cid)
    assert world.status(cid) == "succeeded", dump(world, cid)
    classes = [a["failure_class"] for a in world.attempts(cid)]
    assert classes == [REALLOCATED_PRECUSTODY] * 3 + [None]
    created = _created(world, cid)
    assert created[2] - created[0] < timedelta(minutes=20)  # three moves inside 20 minutes
    held = world.row("SELECT held_cents FROM campaigns WHERE id=?", cid)["held_cents"]
    assert held == 0  # every attempt's own hold settled


def test_the_reallocation_backoff_is_one_three_and_ten_minutes(tmp_path, reallocate):  # noqa: F811
    reallocate["left"] = 3
    world, cid = _world(tmp_path, retry={"startup_retries": 2})
    world.scenarios = [(KILLED, OK)] * 3 + [(0, OK)]
    _drive(world, cid)
    created = _created(world, cid)
    # Measured from the failure's recorded end, the time the backoff counts from.
    recorded = _ended(world, cid)
    ended = [recorded[a["id"]] for a in world.attempts(cid)[:3]]
    waits = [created[n + 1] - ended[n] for n in range(3)]
    for wait, seconds in zip(waits, (60, 180, 600), strict=True):
        # Never early; placed within two clock steps of the tick it falls due.
        assert timedelta(seconds=seconds) <= wait <= timedelta(seconds=seconds) + 2 * STEP, waits
    gaps = [later - earlier for earlier, later in zip(created, created[1:], strict=False)]
    assert gaps[0] < gaps[1] < gaps[2], gaps


def test_the_pool_is_still_bounded_and_counted(tmp_path, reallocate):  # noqa: F811
    world, cid = _world(tmp_path, retry={"startup_retries": 1})
    world.scenarios = [(KILLED, OK)] * 6
    _drive(world, cid)
    assert len(world.attempts(cid)) == 4, dump(world, cid)  # 1 + pool of 2 + 1
    stop = world.row("SELECT stop_reason FROM campaigns WHERE id=?", cid)["stop_reason"]
    assert stop == f"stage_failed:s1:{REALLOCATED_PRECUSTODY}_exhausted"
    budgets = {
        r["budget_cents"]
        for r in world.env.query(
            "SELECT budget_cents FROM tasks WHERE purpose LIKE ?", f"Campaign {cid} stage s1 %"
        )
    }
    hold = world.attempts(cid)[0]["hold_cents"]
    assert budgets == {hold * RetryPolicy(max_attempts=1, startup_retries=1).hold_attempts}


def test_a_spec_without_startup_retries_keeps_its_approved_immediate_retry(
    tmp_path,
    reallocate,  # noqa: F811
):
    reallocate["left"] = 1
    world, cid = _world(tmp_path)
    world.scenarios = [(KILLED, OK), (0, OK)]
    world.tick_all(cid)  # the real clock: no backoff applies to a spec that did not opt in
    assert world.status(cid) == "succeeded", dump(world, cid)


# -- exit 1 in the runner ------------------------------------------------------------------------


@pytest.fixture
def crash_on_exit_1(monkeypatch):
    """Classify a local exit 1 as a Salad container crash (exit code recorded as 1)."""
    original = CampaignRunner._infra_failure

    def classify(self, ctx, key, spec_stage, attempt, exit_code, status, failure_class, *a, **kw):
        if exit_code == 1:
            return "failed_permanent", CRASH, "container exited 1"
        return original(
            self, ctx, key, spec_stage, attempt, exit_code, status, failure_class, *a, **kw
        )

    monkeypatch.setattr(CampaignRunner, "_infra_failure", classify)


def _facts_say(monkeypatch, verdict):
    calls = []

    def fake(connection, attempt, org_id, now, ended_at):
        calls.append(attempt["id"])
        return verdict

    monkeypatch.setattr(startup, "exit1_verdict", fake)
    return calls


def test_a_startup_exit_1_is_retried_with_backoff_and_succeeds(
    tmp_path, monkeypatch, crash_on_exit_1
):
    calls = _facts_say(monkeypatch, startup.RETRY)
    world, cid = _world(tmp_path, retry={"startup_retries": 2})
    world.scenarios = [(1, {}), (0, OK)]
    _drive(world, cid)
    assert world.status(cid) == "succeeded", dump(world, cid)
    first, second = world.attempts(cid)
    assert (first["status"], first["failure_class"], first["exit_code"]) == (
        "failed_permanent",
        CRASH,
        1,
    )
    created = _created(world, cid)
    assert created[1] - _ended(world, cid)[first["id"]] >= timedelta(seconds=60)
    (event,) = world.events_of(startup.STARTUP_RETRY_EVENT)
    payload = event["payload"] if "payload" in event else json.loads(event["payload_json"])
    assert payload["attempt_id"] == first["id"] and payload["class"] == startup.STARTUP_EXIT1
    # The facts are read on each pass of the backoff (the event is recorded only when the
    # retry is due), then never again: the second attempt's own run never asks.
    assert set(calls) == {first["id"]}


def test_exit_1_with_real_log_output_still_fails_permanently(
    tmp_path, monkeypatch, crash_on_exit_1
):
    _facts_say(monkeypatch, startup.NO)  # the reader found new output
    world, cid = _world(tmp_path, retry={"startup_retries": 2})
    world.scenarios = [(1, {}), (0, OK)]
    _drive(world, cid)
    assert world.status(cid) in {"failed", "stopped"}, dump(world, cid)
    assert len(world.attempts(cid)) == 1
    stop = world.row("SELECT stop_reason FROM campaigns WHERE id=?", cid)["stop_reason"]
    assert stop == f"stage_failed:s1:{CRASH}:exit_code=1"
    assert world.events_of(startup.STARTUP_RETRY_EVENT) == []


def test_a_stored_spec_without_startup_retries_never_retries_an_exit_1(
    tmp_path, monkeypatch, crash_on_exit_1
):
    # Its reallocation room is outside the experiment-ceiling count: never spent on a crash.
    calls = _facts_say(monkeypatch, startup.RETRY)
    world, cid = _world(tmp_path)
    world.scenarios = [(1, {}), (0, OK)]
    _drive(world, cid)
    assert len(world.attempts(cid)) == 1, dump(world, cid)
    stop = world.row("SELECT stop_reason FROM campaigns WHERE id=?", cid)["stop_reason"]
    assert stop == f"stage_failed:s1:{CRASH}:exit_code=1"
    assert calls == [] and world.events_of(startup.STARTUP_RETRY_EVENT) == []


def test_exit_1_retries_end_at_startup_retries(tmp_path, monkeypatch, crash_on_exit_1):
    _facts_say(monkeypatch, startup.RETRY)
    world, cid = _world(tmp_path, retry={"startup_retries": 1})  # pool 3, exit-1 part 1
    world.scenarios = [(1, {})] * 5
    _drive(world, cid)
    assert len(world.attempts(cid)) == 2, dump(world, cid)  # one retry, then a stage failure
    assert len(world.events_of(startup.STARTUP_RETRY_EVENT)) == 1


def test_exit_1_and_reallocations_share_one_pool(
    tmp_path,
    monkeypatch,
    crash_on_exit_1,
    reallocate,  # noqa: F811
):
    calls = _facts_say(monkeypatch, startup.RETRY)
    reallocate["left"] = 1
    world, cid = _world(tmp_path, retry={"max_reallocation_retries": 0, "startup_retries": 1})
    world.scenarios = [(KILLED, OK), (1, {}), (0, OK)]
    _drive(world, cid)
    # The reallocation used the pool of 1, so the exit-1 crash after it fails the stage.
    assert len(world.attempts(cid)) == 2, dump(world, cid)
    assert [a["failure_class"] for a in world.attempts(cid)] == [REALLOCATED_PRECUSTODY, CRASH]
    assert calls == [] and world.events_of(startup.STARTUP_RETRY_EVENT) == []


def test_waiting_for_facts_holds_the_stage_without_a_new_attempt(
    tmp_path, monkeypatch, crash_on_exit_1
):
    _facts_say(monkeypatch, startup.WAIT)
    world, cid = _world(tmp_path, retry={"startup_retries": 2})
    world.scenarios = [(1, {})]
    for _ in range(12):
        world.runner.tick()
        world.poller.run(max_cycles=1)
    assert len(world.attempts(cid)) == 1
    assert world.status(cid) == "running", dump(world, cid)


def test_an_expired_facts_wait_fails_the_stage_in_a_runner_run(
    tmp_path, monkeypatch, crash_on_exit_1
):
    # The real verdict over facts that never arrive: the stop is never confirmed.
    from tessera_control import agent_campaign_ops

    monkeypatch.setattr(
        agent_campaign_ops,
        "exit1_facts",
        lambda connection, attempt, org_id: {
            "stop_confirmed": False,
            "exposure_open": False,
            "output_sha256": None,
            "earlier_exit1_sha256": frozenset(),
        },
    )
    world, cid = _world(tmp_path, retry={"startup_retries": 2})
    world.scenarios = [(1, {}), (0, OK)]
    finished = _drive(world, cid)
    (attempt,) = world.attempts(cid)
    stop = world.row("SELECT stop_reason FROM campaigns WHERE id=?", cid)["stop_reason"]
    assert stop == f"stage_failed:s1:{CRASH}:exit_code=1", dump(world, cid)
    waited = finished - _ended(world, cid)[attempt["id"]]
    wait = timedelta(seconds=startup.FACTS_WAIT_SECONDS)
    assert wait <= waited <= wait + 2 * STEP, waited
    assert world.events_of(startup.STARTUP_RETRY_EVENT) == []


def _stop_when(world, cid, monkeypatch, ready):
    """Start a fail-fast stop (once) at the first placement after ``ready()`` holds, instead of
    placing: a stop that arrives between the retry decision and the successor (a restart in
    between, then the stop). The runner applies this stop stage by stage. An operator cancel
    instead marks every stage cancelled in the same write that records the cancel, so the
    stage never reaches the runner's retry decision again."""
    original = CampaignRunner._place_and_reserve
    done = []

    def place(self, ctx, key, **kw):
        if not done and ready():
            done.append(True)
            world.env.execute(
                "UPDATE campaigns SET stop_reason='stage_failed:other:crash' WHERE id=?", cid
            )
            return False
        return original(self, ctx, key, **kw)

    monkeypatch.setattr(CampaignRunner, "_place_and_reserve", place)
    return done


def test_a_stop_after_the_retry_was_recorded_marks_it_cancelled(
    tmp_path, monkeypatch, crash_on_exit_1
):
    _facts_say(monkeypatch, startup.RETRY)
    world, cid = _world(tmp_path, retry={"startup_retries": 2})
    world.scenarios = [(1, {}), (0, OK)]
    done = _stop_when(world, cid, monkeypatch, lambda: world.events_of(startup.STARTUP_RETRY_EVENT))
    _drive(world, cid)
    assert done and len(world.attempts(cid)) == 1, dump(world, cid)
    (retry,) = world.events_of(startup.STARTUP_RETRY_EVENT)
    (cancelled,) = world.events_of(startup.STARTUP_RETRY_CANCELLED_EVENT)
    retry = retry["payload"] if "payload" in retry else json.loads(retry["payload_json"])
    cancelled = (
        cancelled["payload"] if "payload" in cancelled else json.loads(cancelled["payload_json"])
    )
    assert cancelled["attempt_id"] == retry["attempt_id"] == world.attempts(cid)[0]["id"]
    assert cancelled["reason"] == "campaign_stopping"


def test_a_stop_during_the_backoff_records_no_retry(tmp_path, monkeypatch, crash_on_exit_1):
    _facts_say(monkeypatch, startup.RETRY)
    world, cid = _world(tmp_path, retry={"startup_retries": 2})
    world.scenarios = [(1, {}), (0, OK)]
    clock = [datetime.now(UTC)]
    world.runner.now = lambda: clock[0]
    for _ in range(40):
        world.runner.tick()
        world.poller.run(max_cycles=1)
        if world.events_of(startup.STARTUP_FAILURE_EVENT):
            break
        clock[0] += STEP
    assert world.events_of(startup.STARTUP_FAILURE_EVENT), dump(world, cid)
    world.cancel({"id": cid})  # inside the first 60 s backoff
    _drive(world, cid)
    assert len(world.attempts(cid)) == 1, dump(world, cid)
    assert world.events_of(startup.STARTUP_RETRY_EVENT) == []
    assert world.events_of(startup.STARTUP_RETRY_CANCELLED_EVENT) == []


def test_an_exit_1_crash_with_alternates_and_a_confirmed_termination_still_holds(
    tmp_path, monkeypatch
):
    """The strict alternate-profile rule (ADR 0169) is applied first: a crash it holds is never
    retried as a startup failure, even when the recorded facts would say RETRY."""
    import test_salad_profile_fallback as pf

    from tessera_control import campaign_salad_fallback as fallback
    from tessera_control.campaign_provider_salad import register_provider_instance

    calls = _facts_say(monkeypatch, startup.RETRY)
    # Treat the unstable run's permanent failure as an exit-1 candidate.
    monkeypatch.setattr(
        startup, "exit1_candidate", lambda attempt: attempt.get("status") == "failed_permanent"
    )

    def stages(env):
        stage = pf._stage(env)
        # 12 cents x 8 holds fits the fixture profile's 100-cent per-task ceiling.
        stage["max_exposure_cents"] = 12
        stage["retry"] = {**stage["retry"], "startup_retries": 1}
        return [stage]

    world = pf.SaladWorld(tmp_path, stages=stages)
    world.profiles = pf._profiles(world.env)
    register_provider_instance(world.profiles, guardian_reader=world.guardian)
    pf._first_attempt_started(world)
    pf._ran_unstable(world, within=False)  # a provider-confirmed termination
    pf._ended_and_charged(world)
    [stop] = world.events(fallback.STOP_EVENT)
    assert stop["outcome"] == fallback.POST_START_REFUSED
    assert stop["reason"] == fallback.TRIGGER_TERMINATION_CONFIRMED
    stage = world.row("SELECT status FROM campaign_stages WHERE campaign_id=?", world.campaign_id)
    assert stage["status"] == "blocked_unknown"
    world.tick(3)
    assert world.attempt()["attempt"] == 1
    assert calls == [] and world.events(startup.STARTUP_RETRY_EVENT) == []


def test_a_holdout_stage_never_takes_a_startup_retry(monkeypatch):
    calls = _facts_say(monkeypatch, startup.RETRY)
    runner = CampaignRunner.__new__(CampaignRunner)
    latest = {"id": "a1", "status": "failed_permanent", "failure_class": CRASH, "exit_code": 1}
    holdout = SimpleNamespace(holdout=object(), retry=RetryPolicy(max_attempts=1))
    verdict = runner._startup_exit1(
        None, "s1", holdout, {"attempts_used": 1}, [latest], latest, False
    )
    assert verdict == startup.NO and calls == []


# -- the recorded-facts reader (shared with the agents' exit-1 rule) ----------------------------


def _verdict(s, now, attempt_id="att_a"):
    connection = _connect(s.env.state / "tessera.sqlite3")
    try:
        attempt = connection.execute(
            "SELECT * FROM campaign_stage_attempts WHERE id=?", (attempt_id,)
        ).fetchone()
        campaign = connection.execute(
            "SELECT org_id FROM campaigns WHERE id=?", (s.cid,)
        ).fetchone()
        return startup.exit1_verdict(
            connection, dict(attempt), campaign["org_id"], now, RECORDED_END
        )
    finally:
        connection.close()


RECORDED_END = datetime(2026, 12, 5, 0, 0, tzinfo=UTC)  # the failure's recorded end
SOON = datetime(2026, 12, 5, 0, 5, tzinfo=UTC)  # 5 minutes after the recorded failure
LATE = datetime(2026, 12, 5, 1, 0, tzinfo=UTC)  # past the facts wait


@pytest.mark.parametrize(
    ("kw", "earlier", "now", "expect"),
    [
        ({"log": "empty"}, None, SOON, startup.RETRY),
        ({"log": "seen output"}, "seen output", SOON, startup.RETRY),
        ({"log": "new output"}, "other output", SOON, startup.NO),  # real output: permanent
        ({"log": "new output"}, None, SOON, startup.NO),
        ({"exit_code": 2}, None, SOON, startup.NO),
        ({"exit_code": 137}, None, SOON, startup.NO),
        ({"stop": False}, None, SOON, startup.WAIT),  # not confirmed yet: wait, bounded
        ({"stop": False}, None, LATE, startup.NO),
        ({"phase": "awaiting_charge"}, None, SOON, startup.WAIT),  # exposure still open
        ({"phase": "awaiting_charge"}, None, LATE, startup.NO),
        ({"log": None}, None, LATE, startup.NO),  # digest missing
        ({"receipt": False}, None, LATE, startup.NO),
    ],
)
def test_exit1_verdict_reads_only_recorded_facts(tmp_path, kw, earlier, now, expect):
    s = _exit1_world(tmp_path)
    if earlier is not None:
        _earlier(s, earlier)
    _crash(s, "att_a", **kw)
    assert _verdict(s, now) == expect


def _two_stage_crash_world(tmp_path):
    """One campaign, stages ``a`` and ``b``, each with one exit-1 crash attempt that began at
    the same moment (``att_a``, ``att_b``)."""
    s = Steer(tmp_path, stages=("a", "b"))
    _host(s, s.agent)
    _attempted(s)
    _finished(s, {"a": CRASH, "b": CRASH}, infra_retries=5)
    return s


def test_two_concurrent_crashes_with_the_same_new_output_both_fail(tmp_path):
    s = _two_stage_crash_world(tmp_path)
    _crash(s, "att_a", log="new output")
    _crash(s, "att_b", log="new output")
    assert _verdict(s, SOON, "att_a") == startup.NO
    assert _verdict(s, SOON, "att_b") == startup.NO


def test_a_sibling_stage_of_the_same_campaign_never_vouches_for_the_output(tmp_path):
    s = _two_stage_crash_world(tmp_path)
    _crash(s, "att_b", log="same output")
    s.env.execute(
        "UPDATE campaign_stage_attempts SET updated_at='2026-12-04T00:00:00Z' WHERE id='att_b'"
    )  # ended a day before att_a began, but in the same campaign
    _crash(s, "att_a", log="same output")
    assert _verdict(s, SOON, "att_a") == startup.NO


@pytest.mark.parametrize(
    ("ended", "expect"),
    [
        ("2026-12-04T23:59:59Z", startup.RETRY),  # ended before this attempt began
        ("2026-12-05T00:00:00Z", startup.NO),  # not before: at the same moment
        ("2026-12-05T00:03:00Z", startup.NO),  # ended while this attempt ran
        ("garbage", startup.NO),  # unreadable: not counted
    ],
)
def test_only_a_crash_that_ended_before_this_attempt_began_counts(tmp_path, ended, expect):
    s = _exit1_world(tmp_path)
    _earlier(s, "same output")
    s.env.execute("UPDATE campaign_stage_attempts SET updated_at=? WHERE id='att_old'", ended)
    _crash(s, "att_a", log="same output")
    assert _verdict(s, SOON) == expect


# -- the submit default -------------------------------------------------------------------------


def test_an_explicit_startup_retries_value_is_kept(tmp_path):
    from salad_campaign_fixture import SaladWorld, salad_stage

    world = SaladWorld(
        tmp_path,
        stages=lambda env: [salad_stage(env, retry={"max_attempts": 1, "startup_retries": 0})],
    )
    world.start()
    spec = json.loads(
        world.row("SELECT spec_json FROM campaigns WHERE id=?", world.campaign_id)["spec_json"]
    )
    assert "startup_retries" not in spec["stages"][0]["retry"]


def test_an_unset_salad_stage_gets_the_startup_default_in_its_digest(tmp_path):
    from salad_campaign_fixture import SaladWorld, salad_stage

    from tessera_control.campaign_models import parse_spec, spec_digest

    def unset(env):
        # 14 cents x 7 holds fits the fixture profile's 100-cent per-task ceiling.
        stage = salad_stage(env, hold=14)
        stage["retry"] = {"max_attempts": 1}
        return stage

    world = SaladWorld(tmp_path, stages=lambda env: [unset(env)])
    world.start()
    row = world.row("SELECT spec_json, spec_digest FROM campaigns WHERE id=?", world.campaign_id)
    stored = json.loads(row["spec_json"])
    assert stored["stages"][0]["retry"]["startup_retries"] == SALAD_DEFAULT_STARTUP_RETRIES
    parsed = parse_spec(stored)
    assert spec_digest(parsed) == row["spec_digest"]  # re-parsing never re-defaults
    assert parsed.stages[0].retry.hold_attempts == 1 + 2 + 2 + SALAD_DEFAULT_STARTUP_RETRIES


def test_the_startup_default_is_skipped_where_the_profile_task_ceiling_refuses_it(tmp_path):
    from salad_campaign_fixture import SaladWorld, salad_stage

    def unset(env):
        stage = salad_stage(env)  # 20 cents x 7 holds is over the 100-cent ceiling
        stage["retry"] = {"max_attempts": 1}
        return stage

    world = SaladWorld(tmp_path, stages=lambda env: [unset(env)])
    world.start()
    spec = json.loads(
        world.row("SELECT spec_json FROM campaigns WHERE id=?", world.campaign_id)["spec_json"]
    )
    retry = spec["stages"][0]["retry"]
    assert "startup_retries" not in retry  # never loosened to fit
    assert retry["infra_retries"] == 2  # the other default is tried on its own and kept
