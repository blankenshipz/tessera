"""Infrastructure retries in place: the same campaign under its original approval, within the
approved pools, never after a sealed holdout's release; and how the agent loop and its host read
them. Fakes only; no provider or model calls."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from agent_host_support import CAMPAIGN, TOOLS, HostRig, wait
from agent_loop_support import limits
from campaign_runner_harness import World, dump, stage_spec
from test_holdout_admission_exemption import card  # noqa: F401 (card is a fixture)
from test_holdout_prestart_claim import _end_transient, _hold_at_grant, _stop_reason

from tessera_agent.agent_loop import WAIT_TOOL, campaign_failure, replay
from tessera_control import campaign_runner as cr
from tessera_control.campaign_held_reason import (
    HOLDOUT_RELEASED,
    IN_PLACE_RETRY,
    INFRA_RETRIES_EXHAUSTED,
    NOT_INFRASTRUCTURE,
    RETRY_REASONS,
)
from tessera_control.campaign_infra_retry import in_place_verdict, view_retries
from tessera_control.store import canonical_digest

METRIC = [{"name": "score", "path": "data.json", "json_pointer": "/score"}]
OK = {"data.json": json.dumps({"score": 3})}
KILLED = 137


def _world(tmp_path, infra_retries=1) -> tuple[World, str]:
    world = World(tmp_path)
    spec = world.env.spec()
    retry = {"max_attempts": 1, "infra_retries": infra_retries}
    spec["stages"] = [stage_spec(world.env, "s1", metrics=METRIC, retry=retry)]
    return world, world.campaign(spec)["id"]


def _view(world, cid) -> dict:
    return world.env.store.get_campaign(world.env.human(), cid)


def _count(world, table: str) -> int:
    return world.row(f"SELECT count(*) AS n FROM {table}")["n"]


# -- the control plane ------------------------------------------------------------------------


def test_the_retry_runs_in_the_same_campaign_under_the_original_approval(tmp_path):
    world, cid = _world(tmp_path)
    approval = world.row("SELECT * FROM campaign_approvals")
    world.scenarios = [(KILLED, OK), (0, OK)]
    world.tick_until(lambda: any(a["failure_class"] for a in world.attempts(cid)))
    (retry,) = view_retries(_view(world, cid))
    assert (retry["stage_key"], retry["retry_code"]) == ("s1", IN_PLACE_RETRY)
    assert retry["state"] in {"eligible", "active"}
    assert (retry["infra_retries_used"], retry["infra_retries_max"]) == (1, 1)
    world.tick_all(cid)
    assert world.status(cid) == "succeeded", dump(world, cid)
    assert [a["attempt"] for a in world.attempts(cid)] == [1, 2]
    assert _count(world, "campaigns") == _count(world, "campaign_approvals") == 1
    assert world.row("SELECT * FROM campaign_approvals")["id"] == approval["id"]
    (event,) = world.events_of("campaign.stage_infra_retry")
    assert event["payload"]["retry_code"] == IN_PLACE_RETRY
    assert view_retries(_view(world, cid)) == []  # it succeeded: nothing left to say


def test_an_exhausted_pool_ends_the_retries(tmp_path):
    world, cid = _world(tmp_path)
    world.scenarios = [(KILLED, OK), (KILLED, OK), (0, OK)]
    world.tick_all(cid)
    assert world.status(cid) == "failed", dump(world, cid)
    assert len(world.worker_runs) == 2 and _count(world, "campaigns") == 1
    (event,) = world.events_of("campaign.stage_infra_retries_exhausted")
    assert event["payload"]["retry_code"] == INFRA_RETRIES_EXHAUSTED
    (retry,) = view_retries(_view(world, cid))
    assert (retry["state"], retry["retry_code"]) == ("none", INFRA_RETRIES_EXHAUSTED)


def test_a_workload_failure_is_not_retried_in_place(tmp_path):
    world, cid = _world(tmp_path)
    world.scenarios = [(1, OK), (0, OK)]
    world.tick_all(cid)
    assert world.status(cid) == "failed", dump(world, cid)
    assert len(world.worker_runs) == 1 and not world.events_of("campaign.stage_infra_retry")
    view = _view(world, cid)
    (retry,) = view_retries(view)
    assert (retry["state"], retry["retry_code"]) == ("none", NOT_INFRASTRUCTURE)
    assert campaign_failure(view)["failure_origin"] == "workload"


def _owed_retry(tmp_path) -> tuple[World, str]:
    """A campaign whose newest attempt was killed and whose next attempt is not placed yet."""
    world, cid = _world(tmp_path)
    world.scenarios = [(KILLED, OK), (0, OK)]
    world.tick_until(lambda: world.attempts(cid))
    # The tick that records the failure would place the next attempt too: stop before it.
    world.runner._place_and_reserve = lambda *_args: False
    world.tick_until(lambda: any(a["failure_class"] for a in world.attempts(cid)))
    del world.runner._place_and_reserve
    assert len(world.attempts(cid)) == 1, dump(world, cid)
    assert [r["state"] for r in view_retries(_view(world, cid))] == ["eligible"]
    return world, cid


@pytest.mark.parametrize("status", ["blocked", "paused_delegation_lapsed"])
def test_a_blocked_or_lapsed_campaign_reports_no_retry(tmp_path, status):
    world, cid = _owed_retry(tmp_path)
    # A block without a cause is lifted by the runner itself; an overrun waits for a person.
    reason = "budget_overrun" if status == "blocked" else None
    world.env.execute("UPDATE campaigns SET status=?, stop_reason=?", status, reason)
    for _ in range(3):
        world.runner.tick()
    assert world.status(cid) == status and len(world.attempts(cid)) == 1
    view = _view(world, cid)
    assert view_retries(view) == []
    assert campaign_failure(view) == {"failure_origin": "infrastructure"}
    world.env.execute("UPDATE campaigns SET status='running', stop_reason=NULL")
    assert [r["state"] for r in view_retries(_view(world, cid))] == ["eligible"]


def test_a_paused_campaign_reports_no_retry_until_it_is_resumed(tmp_path):
    world, cid = _owed_retry(tmp_path)

    def steer(verb) -> None:
        body = {"expected_revision": _view(world, cid)["revision"], "reason": "look first"}
        act = getattr(world.env.store, f"{verb}_campaign")
        assert act(world.env.human(), cid, f"key-{verb}-01", canonical_digest(body), body)[0] == 200

    assert "paused" not in _view(world, cid)
    steer("pause")
    for _ in range(3):
        world.runner.tick()
    view = _view(world, cid)
    assert (view["status"], view["paused"]) == ("running", True)
    assert len(world.attempts(cid)) == 1 and view_retries(view) == []
    steer("resume")
    view = _view(world, cid)
    assert "paused" not in view and [r["state"] for r in view_retries(view)] == ["eligible"]
    world.tick_all(cid)
    assert world.status(cid) == "succeeded", dump(world, cid)


@pytest.mark.parametrize("held", [{"status": "blocked"}, {"status": "running", "paused": True}])
@pytest.mark.parametrize("attempt, states", [("reserved", []), ("running", ["active"])])
def test_a_held_campaign_reports_only_an_attempt_that_was_launched(held, attempt, states):
    view = {
        **held,
        "infra_retry_policy": [{"stage_key": "s1", "infra_retries": 1}],
        "stages": [{"stage_key": "s1", "status": "running"}],
        "attempts": [
            {"stage_key": "s1", **_failed("infra_container_killed", "failed_transient")},
            {"stage_key": "s1", "status": attempt, "failure_class": None},
        ],
    }
    assert [r["state"] for r in view_retries(view)] == states


def _failed(failure_class, status="failed_permanent", **extra) -> dict:
    return {"status": status, "failure_class": failure_class, "exit_code": None, **extra}


@pytest.mark.parametrize(
    "attempt, options, code",
    [
        (_failed("infra_container_killed", "failed_transient"), {}, IN_PLACE_RETRY),
        (_failed("infra_allocation_timeout"), {}, INFRA_RETRIES_EXHAUSTED),
        (_failed("step_refused_data_policy"), {}, NOT_INFRASTRUCTURE),
        (_failed("sealed_partition"), {}, NOT_INFRASTRUCTURE),
        # A recorded origin wins over the class.
        (
            _failed("infra_container_killed", "failed_transient", failure_origin="workload"),
            {},
            NOT_INFRASTRUCTURE,
        ),
        (
            _failed("infra_container_killed", "failed_transient"),
            {"holdout_released": True},
            HOLDOUT_RELEASED,
        ),
        # The startup pool is its own bound.
        (_failed("infra_salad_startup_no_work", "failed_transient"), {}, INFRA_RETRIES_EXHAUSTED),
        (
            _failed("infra_salad_startup_no_work", "failed_transient"),
            {"startup_pool": 1},
            IN_PLACE_RETRY,
        ),
        # Requeued under a bound of its own; and nothing failed.
        (_failed("not_started", "failed_transient"), {}, None),
        (_failed(None, "succeeded"), {}, None),
    ],
)
def test_the_verdict_of_one_failure(attempt, options, code):
    assert in_place_verdict([attempt], infra_retries=1, **options) == code
    assert code is None or RETRY_REASONS[code]


def test_a_released_holdout_is_never_retried_in_place(card, monkeypatch):  # noqa: F811
    world, cid = card.world, card.approved()
    _hold_at_grant(monkeypatch)
    world.tick_until(lambda: any(c["released_at"] for c in card.claims()), worker=False)
    (attempt,) = world.attempts(cid)
    _end_transient(world.runner, attempt["id"])
    world.env.execute(
        "UPDATE campaign_stage_attempts SET failure_class='infra_container_killed' WHERE id=?",
        attempt["id"],
    )
    world.tick_all(cid, worker=False)
    assert _stop_reason(world, cid) == "stage_failed:final:holdout_spent:infra_container_killed"
    assert len(world.attempts(cid)) == 1
    (claim,) = card.claims()
    assert claim["status"] == "spent"
    (retry,) = view_retries(_view(world, cid))
    assert (retry["state"], retry["retry_code"]) == ("none", HOLDOUT_RELEASED)


def test_a_reconciled_holdout_attempt_is_not_retried_even_with_room(
    card,  # noqa: F811
    monkeypatch,
):
    """Admission allows a holdout stage no infrastructure retries; the runner does not rely on
    that alone."""
    world, cid = card.world, card.approved()
    held: list = []

    def waiting(self, ctx, stage, spec_stage, attempt):
        held.append((ctx, spec_stage))
        raise cr._Waiting

    monkeypatch.setattr(cr.CampaignRunner, "_issue_grant", waiting)
    world.tick_until(lambda: bool(held), worker=False)
    ctx, spec_stage = held[-1]
    room = SimpleNamespace(
        key=spec_stage.key,
        holdout=spec_stage.holdout,
        retry=SimpleNamespace(infra_retries=1),
        max_exposure_cents=spec_stage.max_exposure_cents,
    )
    monkeypatch.setattr(cr.CampaignRunner, "_spec_stage", lambda *_args: room)
    world.env.execute("UPDATE campaign_stage_attempts SET status='unknown'")
    (attempt,) = world.attempts(cid)
    world.runner._settle_retryable(ctx, spec_stage.key, dict(attempt), 0, "human_reconcile")
    (event,) = world.events_of("campaign.attempt_reconciled_retryable")
    assert event["payload"]["retried"] is False
    assert event["payload"]["retry_code"] == HOLDOUT_RELEASED
    assert world.attempts(cid)[0]["status"] == "failed_permanent"
    (failed,) = world.events_of("campaign.stage_failed")
    assert failed["payload"]["reason"] == "holdout_spent:infra_reconciled_retryable"


# -- the agent loop and its host --------------------------------------------------------------

DONE = {"text": "Done."}


@pytest.fixture
def rig(tmp_path):
    return HostRig(tmp_path)


@pytest.fixture(scope="module")
def recorded(tmp_path_factory) -> str:
    """A real campaign view whose stage is retried in place; built once, never changed."""
    world, cid = _world(tmp_path_factory.mktemp("control"))
    world.scenarios = [(KILLED, OK), (0, OK)]
    world.tick_until(lambda: any(a["failure_class"] for a in world.attempts(cid)))
    view = {k: v for k, v in _view(world, cid).items() if k not in ("id", "status")}
    return json.dumps(view)


@pytest.fixture
def retrying(recorded) -> tuple[dict, dict]:
    """The test's own copies of that view and of the campaign's spec."""
    return json.loads(recorded), json.loads(recorded)["spec"]


def _submit(spec) -> dict:
    call = {"id": "s", "name": "tessera_submit_campaign", "arguments": {"spec": spec}}
    return {"tool_calls": [call]}


def _refusals(rig, run_id="r") -> list[str]:
    return [e["refusal_code"] for e in rig.log.events(run_id) if e["kind"] == "refusal"]


def test_loop_wait_stays_parked_through_the_retry_and_names_the_origin(rig, retrying):
    view, _spec = retrying
    rig.campaign(status="running", **view)
    rig.plays(wait(max_wait_seconds=60), DONE)
    assert rig.loop.start("r", "Go.", allowlist=TOOLS, limits=limits()).state == "waiting_campaign"
    rig.now += 15
    assert rig.loop.run("r").state == "waiting_campaign"  # the retry is no reason to wake
    rig.now += 60
    assert rig.loop.run("r").state == "completed"
    (answer,) = [
        rig.log.body(e["body_sha256"])["result"]["output"]
        for e in rig.log.events("r")
        if e["tool_name"] == WAIT_TOOL and e["kind"] == "tool_call"
    ]
    assert answer["result"] == "deadline"
    assert answer["campaign"]["failure_origin"] == "infrastructure"
    assert answer["campaign"]["infra_retry"]["state"] in {"eligible", "active"}
    assert answer["campaign"]["infra_retry"]["note"] == RETRY_REASONS[IN_PLACE_RETRY]
    replay(rig.store, "r", rig.registry)


def test_loop_refuses_to_submit_the_retried_work_again(rig, retrying):
    view, spec = retrying
    rig.campaign(status="running", **view)
    spec["name"] = "same work, new name"
    rig.plays(_submit(spec), DONE)
    tools = [*TOOLS, "tessera_submit_campaign"]
    rig.loop.start("r", "Go.", allowlist=tools, limits=limits())
    assert _refusals(rig) == ["infra_retry_in_place"]
    replay(rig.store, "r", rig.registry)


HELD = [
    {"status": "blocked"},
    {"status": "paused_delegation_lapsed"},
    {"status": "running", "paused": True},
]


@pytest.fixture
def owed(retrying) -> tuple[dict, dict]:
    """The same view before the retry's attempt was placed."""
    view, spec = retrying
    view["attempts"] = view["attempts"][:1]
    assert [r["state"] for r in view_retries({"status": "running", **view})] == ["eligible"]
    return view, spec


@pytest.mark.parametrize("held", HELD)
def test_loop_lets_the_same_work_through_while_the_campaign_is_held(rig, owed, held):
    view, spec = owed
    rig.campaign(**held, **view)
    rig.plays(_submit(spec), DONE)
    tools = [*TOOLS, "tessera_submit_campaign"]
    rig.loop.start("r", "Go.", allowlist=tools, limits=limits())
    assert "infra_retry_in_place" not in _refusals(rig)
    replay(rig.store, "r", rig.registry)


def test_loop_wait_on_a_blocked_campaign_promises_no_retry(rig, owed):
    view, _spec = owed
    rig.campaign(status="blocked", **view)
    rig.plays(wait(max_wait_seconds=60), DONE)
    assert rig.loop.start("r", "Go.", allowlist=TOOLS, limits=limits()).state == "completed"
    (answer,) = [
        rig.log.body(e["body_sha256"])["result"]["output"]
        for e in rig.log.events("r")
        if e["tool_name"] == WAIT_TOOL and e["kind"] == "tool_call"
    ]
    assert answer["campaign"]["failure_origin"] == "infrastructure"
    assert "infra_retry" not in answer["campaign"]


@pytest.mark.parametrize("case", ["other work", "retry over"])
def test_loop_lets_other_submissions_through(rig, retrying, case):
    view, spec = retrying
    rig.campaign(status="running" if case == "other work" else "failed", **view)
    if case == "other work":
        spec["stages"][0]["argv"] = ["python", "-c", "print(2)"]
    rig.plays(_submit(spec), DONE)
    tools = [*TOOLS, "tessera_submit_campaign"]
    rig.loop.start("r", "Go.", allowlist=tools, limits=limits())
    assert "infra_retry_in_place" not in _refusals(rig)


@pytest.mark.parametrize(
    "failure_class, origin, code",
    [
        ("infra_allocation_timeout", "infrastructure", INFRA_RETRIES_EXHAUSTED),
        ("salad_workload_failed", "workload", NOT_INFRASTRUCTURE),
    ],
)
def test_loop_host_wakes_the_agent_with_the_origin(rig, failure_class, origin, code):
    rig.campaign(status="running")
    rig.plays(DONE)
    rig.tick()  # the approval wake
    rig.moves(
        "failed",
        stages=[{"stage_key": "s1", "status": "failed"}],
        attempts=[{"stage_key": "s1", "attempt": 1, **_failed(failure_class)}],
        infra_retry_policy=[{"stage_key": "s1", "infra_retries": 1}],
    )
    rig.plays(DONE)
    rig.tick()
    (item,) = rig.last_wake()["payload"]["campaign_failed"]
    assert item["campaign_id"] == CAMPAIGN and item["failure_origin"] == origin
    assert (item["infra_retry"]["state"], item["infra_retry"]["retry_code"]) == ("none", code)
    goal = rig.provider.goals[-1]
    assert f"failure origin {origin}" in goal and RETRY_REASONS[code] in goal


def test_loop_host_starts_no_run_while_the_retry_is_under_way(rig, retrying):
    view, _spec = retrying
    rig.campaign(status="running")
    rig.plays(DONE)
    rig.tick()  # the approval wake
    runs = len(rig.runs())
    rig.moves("running", **view)
    for _ in range(3):
        rig.tick()
    assert len(rig.runs()) == runs
