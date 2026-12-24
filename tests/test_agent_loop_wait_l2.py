"""``wait_for_campaign``: the run parks on one of the agent's own campaigns, resumes at a watched
status or the deadline, never trips the stuck guards by waiting, ends on a stop or kill, is
bounded by the run's own time, and replays exactly."""

from __future__ import annotations

import pytest
from agent_host_support import AGENT, CAMPAIGN, TOOLS, HostRig, wait
from agent_loop_support import Harness, limits, read

from tessera_agent.agent_loop import MAX_WAIT_SECONDS, WAIT_TOOL, RunLimits, fold, replay
from tessera_agent.agent_policy import AgentPolicy

DONE = {"text": "Done."}


@pytest.fixture
def rig(tmp_path):
    return HostRig(tmp_path)


def _start(rig, *script, run_id="r", **over):
    rig.plays(*script)
    return rig.loop.start(run_id, f"Goal {run_id}.", allowlist=TOOLS, limits=limits(**over))


def _resume(rig, seconds=15.0, run_id="r"):
    rig.now += seconds
    return rig.loop.run(run_id)


def _answers(rig, run_id="r"):
    return [
        rig.log.body(e["body_sha256"])["result"]
        for e in rig.log.events(run_id)
        if e["tool_name"] == WAIT_TOOL and e["kind"] in ("tool_call", "refusal")
    ]


def _guard(rig, run_id="r"):
    return next(e for e in rig.log.events(run_id) if e["kind"] == "guard")


def test_a_wait_parks_and_resumes_at_the_watched_status(rig):
    rig.campaign(status="running")
    assert _start(rig, wait(), DONE).state == "waiting_campaign"
    assert WAIT_TOOL in rig.provider.tools
    events = len(rig.log.events("r"))
    assert _resume(rig).state == "waiting_campaign"
    assert len(rig.log.events("r")) == events  # a poll that changes nothing logs nothing
    replay(rig.store, "r", rig.registry)  # a parked run replays too
    rig.moves("stopped", stop_reason="deadline", stages=[{"status": "succeeded"}])
    out = _resume(rig)
    assert (out.state, out.steps) == ("completed", 2)
    (answer,) = _answers(rig)
    assert answer["output"] == {
        "campaign_id": CAMPAIGN,
        "result": "status_reached",
        "waited_seconds": 30,
        "campaign": {
            "campaign_status": "stopped",
            "reason": "deadline",
            "stages": {"total": 1, "done": 1, "failed": 0},
        },
    }
    replay(rig.store, "r", rig.registry)


def test_repeated_identical_waits_are_never_stuck(rig):
    rig.campaign(status="running")
    out = _start(
        rig, *(wait(f"w{i}", max_wait_seconds=60) for i in range(9)), DONE,
        max_steps=12, stuck_no_progress=2,
    )  # fmt: skip
    for _ in range(9):
        assert out.state == "waiting_campaign"
        out = _resume(rig, 60.0)
    assert out.state == "completed"
    assert {a["output"]["result"] for a in _answers(rig)} == {"deadline"}
    replay(rig.store, "r", rig.registry)


def test_waiting_again_for_an_ended_campaign_is_still_stuck(rig):
    rig.campaign(status="succeeded")
    out = _start(rig, *(wait(f"w{i}") for i in range(5)))
    # Nothing was waited for: identical calls, answered at once.
    assert (out.state, out.code, out.steps) == ("failed", "no_progress", 5)
    replay(rig.store, "r", rig.registry)


def test_status_reads_may_repeat_in_a_run_that_may_wait(rig):
    rig.campaign(status="running")
    step = {"tool_calls": [read(CAMPAIGN)]}
    assert _start(rig, *[step] * 5, DONE).state == "completed"
    # Unchanged answers are still bounded by the no-new-output guard, other tools by both.
    out = _start(rig, *[step] * 8, run_id="r2", max_steps=20)
    assert (out.code, out.steps, _guard(rig, "r2")["as_of_cursor_in"]) == (
        "stuck", 7, "no_new_output",
    )  # fmt: skip
    other = {"tool_calls": [{"name": "tessera_status", "arguments": {}}]}
    assert _start(rig, *[other] * 6, run_id="r3").code == "no_progress"
    assert _guard(rig, "r3")["as_of_cursor_in"] == "repeat:tessera_status"
    for run_id in ("r", "r2", "r3"):
        replay(rig.store, run_id, rig.registry)


def test_until_and_approval(rig):
    rig.campaign()
    out = _start(rig, wait(until=["approved"]), DONE)
    assert out.state == "waiting_campaign"
    rig.moves("submitted", approval={"id": "a"})
    assert _resume(rig).state == "completed"
    rig.moves("blocked")
    # A blocked campaign ends an explicit wait too: it moves only when someone acts.
    assert _start(rig, wait(until=["succeeded"]), DONE, run_id="r2").state == "completed"
    assert _start(rig, wait(), DONE, run_id="r3").state == "completed"  # blocked by default
    rig.moves("running")
    out = _start(rig, wait(until=["succeeded"]), DONE, run_id="r4")
    assert out.state == "waiting_campaign"
    rig.moves("cancelled")  # an ended campaign ends every wait: a parked one, and a new one
    assert _resume(rig, run_id="r4").state == "completed"
    (answer,) = _answers(rig, "r4")
    assert answer["output"]["result"] == "status_reached"
    assert answer["output"]["campaign"]["campaign_status"] == "cancelled"
    assert _start(rig, wait(until=["succeeded"]), DONE, run_id="r5").state == "completed"


def test_the_wait_is_cut_to_the_runs_time_and_charged_to_it(rig):
    rig.campaign(status="running")
    out = _start(
        rig, wait("a", max_wait_seconds=MAX_WAIT_SECONDS), wait("b"), DONE,
        max_duration_seconds=1000,
    )  # fmt: skip
    st = fold(rig.log, "r")
    assert st.campaign_wait["seconds"] == 900  # 100 s stay for acting on the answer
    # A host that comes back an hour late charges the granted time only: no wall-clock failure.
    out = _resume(rig, 3600.0)
    st = fold(rig.log, "r")
    assert (out.state, out.code) == ("completed", None) and st.active_seconds == 900
    assert _answers(rig)[1]["refusal"]["code"] == "wait_unavailable"
    replay(rig.store, "r", rig.registry)


@pytest.mark.parametrize(
    "arguments, code",
    [
        ({"campaign_id": "someone-elses"}, "not_own_campaign"),
        ({"campaign_id": "bad id"}, "invalid_request"),
        ({"until": ["finished"]}, "invalid_request"),
        ({"until": []}, "invalid_request"),
        ({"until": [["blocked"]]}, "invalid_request"),
        ({"max_wait_seconds": 0}, "invalid_request"),
        ({"max_wait_seconds": True}, "invalid_request"),
        ({"other": 1}, "invalid_request"),
    ],
)
def test_a_bad_or_foreign_wait_is_refused(rig, arguments, code):
    rig.campaign(status="running")
    rig.control.campaigns["someone-elses"] = {"status": "running"}
    rig.control.attempts.clear()
    assert _start(rig, wait(**arguments), DONE).state == "completed"
    assert _answers(rig)[0]["refusal"]["code"] == code
    assert not any("tessera_get_campaign" in a for a in rig.control.attempts)
    replay(rig.store, "r", rig.registry)


def test_a_wait_reads_through_the_agents_policy(rig, monkeypatch):
    rig.campaign(status="running")
    gate = rig.loop.router.remote
    monkeypatch.setattr(
        gate, "policy", AgentPolicy(agent=AGENT, project_id="p1", sealed_scopes=(CAMPAIGN,))
    )
    assert _start(rig, wait(), DONE).state == "completed"
    assert _answers(rig)[0]["refusal"]["code"] == "sealed_partition"


@pytest.mark.parametrize("how", ["stop", "kill"])
def test_a_stop_or_kill_ends_a_parked_run_without_a_model_call(rig, how):
    rig.campaign(status="running")
    _start(rig, wait(), DONE)
    rig.moves("succeeded")
    rig.loop.stop("r") if how == "stop" else rig.marker.write_text("engaged")
    out = _resume(rig)
    assert (out.state, out.steps) == ("stopped" if how == "stop" else "killed", 1)
    replay(rig.store, "r", rig.registry)


def test_a_parked_run_stays_parked_while_control_is_unreachable(rig):
    rig.campaign(status="running")
    _start(rig, wait(max_wait_seconds=60), DONE)
    rig.control.down = True
    for _ in range(5):
        assert _resume(rig, 60.0).state == "waiting_campaign"
    rig.control.down = False
    assert _resume(rig).state == "completed"
    assert _answers(rig)[0]["output"]["result"] == "deadline"


def test_an_unreadable_campaign_still_meets_the_deadline(rig):
    rig.campaign(status="running")
    _start(rig, wait(max_wait_seconds=60), DONE)
    rig.control.campaigns.clear()
    assert _resume(rig, 30.0).state == "waiting_campaign"
    assert _resume(rig, 30.0).state == "completed"
    assert _answers(rig)[0]["output"]["campaign"] is None


def test_calls_after_a_wait_in_one_turn_run_when_it_ends(rig):
    rig.campaign(status="running")
    turn = {"tool_calls": [*wait("w")["tool_calls"], read(CAMPAIGN)]}
    _start(rig, turn, DONE)
    assert not any(e["tool_name"] == "tessera_get_campaign" for e in rig.log.events("r"))
    rig.moves("failed")
    assert _resume(rig).state == "completed"
    reads = [e for e in rig.log.events("r") if e["tool_name"] == "tessera_get_campaign"]
    assert len(reads) == 1
    replay(rig.store, "r", rig.registry)


@pytest.mark.parametrize("stopped", [False, True])
@pytest.mark.parametrize("before", ["parked", "running"])
def test_a_crash_around_the_wait_resumes_once_and_replays(rig, monkeypatch, before, stopped):
    """The process dies just before the ``waiting_campaign`` row, or before the ``running`` row
    that follows the logged answer."""
    rig.campaign(status="running")
    append = rig.loop.log.append
    died = []

    def crash(run_id, kind, **kw):
        wanted = "waiting_campaign" if before == "parked" else "running"
        parked = rig.log.last_state(run_id)
        if kind == "state" and kw.get("state") == wanted and parked and not died:
            died.append(1)
            raise SystemExit("crash")
        return append(run_id, kind, **kw)

    monkeypatch.setattr(rig.loop.log, "append", crash)
    if before == "parked":
        with pytest.raises(SystemExit):
            _start(rig, wait(), DONE)
    else:
        _start(rig, wait(), DONE)
        rig.moves("succeeded")
        with pytest.raises(SystemExit):
            _resume(rig)
    if stopped:
        rig.loop.stop("r")
    out = _resume(rig)
    if before == "parked" and not stopped:
        assert out.state == "waiting_campaign"
        rig.moves("succeeded")
        out = _resume(rig)
    assert out.state == ("stopped" if stopped else "completed")
    assert len(_answers(rig)) == (0 if stopped and before == "parked" else 1)
    replay(rig.store, "r", rig.registry)


def test_only_a_hosted_root_run_that_may_read_campaigns_is_offered_the_wait(rig, tmp_path):
    rig.campaign(status="running")
    rig.plays(wait(), DONE)
    rig.loop.start("r", "No reads.", allowlist=["stop"], limits=limits())
    assert WAIT_TOOL not in rig.provider.tools
    assert _answers(rig)[0]["refusal"]["code"] == "tool_not_allowed"
    assert "loop_tools" not in rig.log.run("r")["spec"]
    # The standalone loop has nothing that would drive a parked run again.
    (tmp_path / "alone").mkdir()
    h = Harness(tmp_path / "alone")
    h.loop([wait(), DONE]).start("s", "Alone.", allowlist=TOOLS, limits=RunLimits())
    assert "loop_tools" not in h.log.run("s")["spec"]


def test_the_catalog_digest_does_not_change(rig):
    from tessera_control.tool_registry import RunToolset

    _start(rig, DONE)
    spec = rig.log.run("r")["spec"]
    assert spec["catalog_digest"] == RunToolset.build(rig.registry, TOOLS).catalog_digest
    assert WAIT_TOOL not in spec["tool_names"]
