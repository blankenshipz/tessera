"""An exit 1 before any custody work is one startup failure, whatever stop cause the guardian saw
first (ADR 0300): ``infra_salad_exit_before_custody``, retried from the stage's startup pool with
backoff and never from ``retry.infra_retries``.

Fakes only: the provider's ``observe`` over a stub row, and the campaign runner over its
local-provider harness with the runner's attempt classification standing in for the Salad
provider (as the ADR 0179 and ADR 0270 tests do)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from campaign_runner_harness import dump
from salad_campaign_fixture import salad_provider_reset  # noqa: F401
from test_precustody_reallocation_retry import KILLED, OK
from test_salad_moved_runtime_exit import (
    EXIT_1,
    MOVED,
    NOT_BEGUN,
    observe,
    status_line,
    tail,
)
from test_startup_retry import _created, _drive, _ended, _world

from tessera_control import campaign_startup_retry as startup
from tessera_control.agent_campaign_reads import AgentCampaignReads
from tessera_control.campaign_infra_retry import (
    INFRA_SALAD_EXIT_BEFORE_CUSTODY,
    INFRA_SALAD_GUARDIAN_LATE,
    INFRA_SALAD_PROVIDER_READ_FAILED,
    INFRA_SALAD_REALLOCATED,
    INFRA_SALAD_SAFETY_STOP,
    REALLOCATED_PRECUSTODY,
    infra_attempts,
    is_infra_class,
    reallocation_attempts,
)
from tessera_control.campaign_models import FAILURE_CLASSES
from tessera_control.campaign_runner import CampaignRunner
from tessera_control.salad_exit_watch import FAILURE_CLASS

# a/s0 #1's shape (route 28182180 and its six siblings): one machine, exit code 1, custody never
# began, the frame closed. Only the guardian's first stop cause differs between the two labels.
ONE_MACHINE = dict(EXIT_1, machines=1)
EARLY = dict(MOVED, start_events=ONE_MACHINE)
EXITED_FIRST = dict(EARLY, reason="container_exited_nonzero", allocation_uncertain=False)


def early(observation):
    return (observation.outcome, observation.failure_class) == (
        "failed_transient",
        INFRA_SALAD_EXIT_BEFORE_CUSTODY,
    )


def test_the_class_is_known_and_is_infrastructure_that_spends_the_startup_pool():
    assert INFRA_SALAD_EXIT_BEFORE_CUSTODY in FAILURE_CLASSES
    assert is_infra_class(INFRA_SALAD_EXIT_BEFORE_CUSTODY)
    rows = [
        {"id": "a1", "failure_class": INFRA_SALAD_EXIT_BEFORE_CUSTODY},
        {"id": "a2", "failure_class": REALLOCATED_PRECUSTODY},
        {"id": "a3", "failure_class": INFRA_SALAD_REALLOCATED},
    ]
    assert infra_attempts(rows) == 1  # only the real infra class
    assert reallocation_attempts(rows) == 2
    assert startup.startup_used(rows, set()) == 2


# -- classification -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "final",
    [
        EARLY,
        EXITED_FIRST,
        dict(EARLY, stop_cause="allocation_changed"),
        dict(EXITED_FIRST, stop_cause="container_exited_nonzero"),
        dict(EARLY, status="reconciled"),
        dict(EARLY, start_events=dict(ONE_MACHINE, exit_codes=[1, 1, 143])),
        dict(EARLY, start_events=dict(ONE_MACHINE, machines=0)),
        dict(EARLY, container_log=tail(status_line("custody"))),
    ],
)
def test_either_first_stop_cause_gives_the_same_class(final):
    observation = observe(final, NOT_BEGUN)
    assert early(observation), observation
    assert observation.detail.startswith(f"{INFRA_SALAD_EXIT_BEFORE_CUSTODY}: ")
    assert "code 1 before any custody work began" in observation.detail


@pytest.mark.parametrize(
    "receipt",
    [
        dict(NOT_BEGUN, custody_work_begun=True),  # custody begun: today's class
        dict(NOT_BEGUN, custody_work_begun=None),  # custody unknown: today's class
        {k: v for k, v in NOT_BEGUN.items() if k != "custody_work_begun"},
        dict(NOT_BEGUN, outputs=[{"name": "x", "bytes": 1, "sha256": "0" * 64}]),
        dict(NOT_BEGUN, output_bytes=12),
    ],
)
def test_custody_begun_unknown_or_output_kept_is_never_the_new_class(receipt):
    for final in (EARLY, EXITED_FIRST):
        assert not early(observe(final, receipt))


def test_without_a_receipt_it_is_never_the_new_class():
    assert not early(observe(EXITED_FIRST, None))
    assert observe(EXITED_FIRST, None).failure_class == FAILURE_CLASS


@pytest.mark.parametrize(
    "final",
    [
        dict(EARLY, retained_before_move=True),  # output kept
        dict(EXITED_FIRST, status="stopping"),  # frame not closed
        dict(EXITED_FIRST, reason="deadline"),  # another stop cause
        dict(EXITED_FIRST, reason="workload_failed:custody"),
        dict(EXITED_FIRST, start_events=dict(ONE_MACHINE, exit_codes=[2])),
        dict(EXITED_FIRST, start_events=dict(ONE_MACHINE, exit_codes=[1, 137])),
        dict(EXITED_FIRST, start_events=dict(ONE_MACHINE, outcome="unavailable")),
        dict(EXITED_FIRST, start_events={"outcome": "read"}),  # malformed
        dict(EXITED_FIRST, container_log=tail(status_line("entry", exit_code=1))),
    ],
)
def test_fail_closed_neighbours_keep_todays_class(final):
    assert not early(observe(final, NOT_BEGUN))


def test_exited_first_without_the_rule_stays_the_permanent_exit():
    assert observe(dict(EXITED_FIRST, reason="deadline"), NOT_BEGUN).failure_class == FAILURE_CLASS


def test_a_real_move_keeps_the_reallocated_wording():
    observation = observe(MOVED, NOT_BEGUN)  # two machines in the events record
    assert observation.failure_class == INFRA_SALAD_REALLOCATED
    assert "custody never began" in observation.detail


def test_a_begin_refused_on_the_guardians_failed_read_keeps_the_read_failure_class():
    final = dict(
        EXITED_FIRST,
        workload_read_failures=1,
        last_refusal_read_failure=True,
        container_log=tail(status_line("input_fetch", step="manifest")),
    )
    assert observe(final, NOT_BEGUN).failure_class == INFRA_SALAD_PROVIDER_READ_FAILED


@pytest.mark.parametrize(
    ("final", "todays_class"),
    [
        # Exit seen first: ADR 0293's guardian-late rule takes it.
        (EXITED_FIRST, INFRA_SALAD_GUARDIAN_LATE),
        # Move seen first: the move rule, which ran before ADR 0293's rule already, takes it.
        (EARLY, INFRA_SALAD_REALLOCATED),
    ],
)
def test_a_late_guardian_answer_takes_precedence_over_the_new_class(final, todays_class):
    # Batch 1212 merge (ADR 0300 precedence note): the guardian's own record that it answered
    # this frame's begin-once/retain late, shortly before the stop, keeps the custody lane's
    # classes even when custody never began (a begin refused on a stale heartbeat), so the
    # attempt spends ``retry.infra_retries``, never the startup pool.
    late = dict(final, workload_late=1, workload_late_lead_seconds=30)
    observation = observe(dict(late, container_log=tail(status_line("custody"))), NOT_BEGUN)
    assert observation.failure_class == todays_class, observation
    # Without the lead (an earlier late call, or an older guardian) the new class still applies.
    stale = dict(final, workload_late=1, container_log=tail(status_line("custody")))
    assert early(observe(stale, NOT_BEGUN))


@pytest.mark.parametrize(
    ("final", "todays_class"),
    [
        # Exit seen first: the ADR 0227 item 3 safety-stop rule takes it.
        (EXITED_FIRST, INFRA_SALAD_SAFETY_STOP),
        # Move seen first: the move rule, which ran before ADR 0227 already, still takes it.
        (EARLY, INFRA_SALAD_REALLOCATED),
    ],
)
def test_an_adr_0227_safety_stop_takes_precedence_over_the_new_class(final, todays_class):
    # The same guardian facts as an exit before custody, but the safety plane stopped the route
    # for its own health first and the runtime then failed on a refused custody call.
    stopped = dict(
        final,
        safety_stop_cause="heartbeat_silence",
        container_log=tail(status_line("custody")),
    )
    assert early(observe(final, NOT_BEGUN))  # without the safety stop it is the new class
    observation = observe(stopped, NOT_BEGUN)
    assert not early(observation)
    assert observation.failure_class == todays_class


# -- the runner -----------------------------------------------------------------------------


@pytest.fixture
def exit_early(monkeypatch):
    """Classify the first N killed attempts as an exit before custody."""
    state = {"left": 99}
    original = CampaignRunner._infra_failure

    def classify(self, ctx, key, spec_stage, attempt, exit_code, status, failure_class, *a, **kw):
        if exit_code == KILLED and state["left"] > 0:
            state["left"] -= 1
            klass = INFRA_SALAD_EXIT_BEFORE_CUSTODY
            return "failed_transient", klass, f"{klass}: exited before custody"
        return original(
            self, ctx, key, spec_stage, attempt, exit_code, status, failure_class, *a, **kw
        )

    monkeypatch.setattr(CampaignRunner, "_infra_failure", classify)
    return state


def _infra_retry_events(world):
    return world.env.query(
        "SELECT event_type FROM events WHERE event_type=?", "campaign.stage_infra_retry"
    )


def test_one_exit_before_custody_is_retried_with_backoff_and_keeps_the_infra_retries(
    tmp_path,
    exit_early,
):
    exit_early["left"] = 1
    world, cid = _world(tmp_path, retry={"infra_retries": 2})
    world.scenarios = [(KILLED, OK), (0, OK)]
    _drive(world, cid)
    assert world.status(cid) == "succeeded", dump(world, cid)
    attempts = world.attempts(cid)
    assert [a["failure_class"] for a in attempts] == [INFRA_SALAD_EXIT_BEFORE_CUSTODY, None]
    assert infra_attempts(attempts) == 0  # both infra retries are still there
    assert not _infra_retry_events(world)
    created, ended = _created(world, cid), _ended(world, cid)[attempts[0]["id"]]
    assert created[1] - ended >= timedelta(seconds=60)  # the startup backoff, never immediate
    assert world.row("SELECT held_cents FROM campaigns WHERE id=?", cid)["held_cents"] == 0
    # The agent read lists it as a startup failure, never as an infra failure that spent an
    # infrastructure retry.
    (stage,) = AgentCampaignReads(world.env.state).campaign_retries(world.env.human(), cid)[
        "stages"
    ]
    assert stage["infra_retries_used"] == 0 and stage["infra_retries_remaining"] == 2
    assert stage["infra_failures"] == []
    assert [a["failure_class"] for a in stage["startup_failures"]] == [
        INFRA_SALAD_EXIT_BEFORE_CUSTODY
    ]


def test_an_exhausted_pool_fails_under_the_new_class(tmp_path, exit_early):
    world, cid = _world(tmp_path, retry={"infra_retries": 2})  # pool: 2 reallocation retries
    world.scenarios = [(KILLED, OK)] * 6
    _drive(world, cid)
    attempts = world.attempts(cid)
    assert len(attempts) == 3, dump(world, cid)  # 1 + the pool of 2, never further
    assert infra_attempts(attempts) == 0
    stop = world.row("SELECT stop_reason FROM campaigns WHERE id=?", cid)["stop_reason"]
    assert stop == f"stage_failed:s1:{INFRA_SALAD_EXIT_BEFORE_CUSTODY}_exhausted"


def test_a_pool_of_zero_never_retries(tmp_path, exit_early):
    world, cid = _world(tmp_path, retry={"max_reallocation_retries": 0, "infra_retries": 2})
    world.scenarios = [(KILLED, OK)] * 3
    _drive(world, cid)
    assert len(world.attempts(cid)) == 1, dump(world, cid)
    stop = world.row("SELECT stop_reason FROM campaigns WHERE id=?", cid)["stop_reason"]
    assert stop == f"stage_failed:s1:{INFRA_SALAD_EXIT_BEFORE_CUSTODY}_exhausted"


def test_the_pool_is_shared_with_pre_custody_reallocations():
    rows = [
        {"id": "a1", "failure_class": REALLOCATED_PRECUSTODY},
        {"id": "a2", "failure_class": INFRA_SALAD_EXIT_BEFORE_CUSTODY},
        {"id": "a3", "failure_class": "salad_container_exited_nonzero"},
    ]
    assert startup.startup_used(rows, {"a3"}) == 3
