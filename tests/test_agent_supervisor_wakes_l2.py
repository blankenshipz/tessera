"""The agent host's wakes, reports and outage behaviour: a campaign that is approved, blocked or
ends wakes its agent once with a compact outcome; an idle host stays quiet; an unreachable control
plane is retried ever more slowly; a harness trip is never reported as a campaign's failure."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from agent_host_support import AGENT, CAMPAIGN, HostRig, profile, wait
from agent_loop_support import Harness, limits, read

from tessera_agent.agent_loop import RunLimits, replay
from tessera_agent.agent_proposals import campaign_outcome
from tessera_agent.agent_supervisor import (
    CAMPAIGN_REASONS,
    WAKE_REASONS,
    ProfileError,
    compose_goal,
    harness_code,
)

DONE = {"text": "Noted."}
STAGES = [{"status": "succeeded"}, {"status": "failed"}, {"status": "skipped"}]


@pytest.fixture
def rig(tmp_path):
    return HostRig(tmp_path)


# -- wakes ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status, reason, state",
    [
        ("stopped", "campaign_stopped", "withdrawn"),
        ("cancelled", "campaign_cancelled", "withdrawn"),
        ("succeeded", "campaign_finished", "finished"),
        ("failed", "campaign_failed", "failed"),
        ("running", "campaign_approved", "running"),
    ],
)
def test_a_campaign_transition_wakes_the_agent_once(rig, status, reason, state):
    pid = rig.campaign()
    rig.tick()
    assert len(rig.runs()) == 1  # still waiting for approval: nobody is woken
    rig.moves(status, stop_reason="deadline reached", stages=STAGES)
    rig.plays(DONE)
    rig.tick()
    wake = rig.last_wake()
    assert len(rig.runs()) == 2 and wake["reasons"] == [reason]
    assert wake["payload"] == {
        reason: [
            {
                "proposal_id": pid,
                "campaign_id": CAMPAIGN,
                "state": state,
                "campaign_status": status,
                "reason": "deadline reached",
                "stages": {"total": 3, "done": 1, "failed": 1},
            }
        ]
    }
    assert reason in rig.provider.goals[-1] and pid in rig.provider.goals[-1]
    for _ in range(3):
        rig.tick()
    rig.restart()
    rig.tick()
    assert len(rig.runs()) == 2


def test_an_approval_seen_before_the_campaign_runs_wakes_once(rig):
    rig.campaign()
    rig.moves("submitted", approval={"id": "a1"})
    rig.plays(DONE)
    rig.tick()
    assert rig.last_wake()["reasons"] == ["campaign_approved"]
    rig.moves("running")
    rig.tick()
    assert len(rig.runs()) == 2


def test_each_block_wakes_once_and_the_proposal_stays_running(rig):
    pid = rig.campaign(status="running")
    rig.plays(DONE)
    rig.tick()
    proposals = rig.hosted[AGENT].budget.proposals
    for blocks in (1, 2):
        rig.moves("blocked", stop_reason="unknown_frame")
        rig.plays(DONE)
        rig.tick()
        assert rig.last_wake()["reasons"] == ["campaign_blocked"]
        assert proposals.show(pid)["state"] == "running"  # still live, still charged
        rig.tick()
        rig.restart()
        rig.tick()
        assert len(rig.runs()) == 2 + blocks
        rig.moves("running", stop_reason=None)
        rig.tick()  # unblocked: recorded, nobody woken
        assert len(rig.runs()) == 2 + blocks
        assert proposals.show(pid)["campaign_status"] == "running"


def test_wakes_merge_into_the_one_pending_wake(rig):
    rig.campaign("camp-1")
    rig.campaign("camp-2")
    rig.moves("stopped", "camp-1")
    rig.moves("cancelled", "camp-2")
    rig.say("How is it going?")
    rig.plays(DONE)
    rig.tick()
    assert len(rig.runs()) == 2
    assert set(rig.last_wake()["reasons"]) == {
        "owner_message", "campaign_stopped", "campaign_cancelled",
    }  # fmt: skip


def test_one_unrecordable_proposal_does_not_hide_the_others(rig, monkeypatch):
    bad = rig.campaign("camp-1")
    rig.campaign("camp-2")
    proposals = rig.hosted[AGENT].budget.proposals
    record = proposals.record

    def flaky(**kw):
        if kw.get("pid") == bad:
            raise ValueError("cannot move")
        return record(**kw)

    monkeypatch.setattr(proposals, "record", flaky)
    rig.moves("stopped", "camp-1")
    rig.moves("stopped", "camp-2")
    rig.plays(DONE)
    rig.tick()
    (item,) = rig.last_wake()["payload"]["campaign_stopped"]
    assert item["campaign_id"] == "camp-2"


def test_the_outcome_is_bounded_and_one_line():
    attempts = [{"failure_class": "f" * 500}, {"failure_class": None}]
    found = campaign_outcome(
        {"status": "failed", "stop_reason": "a\nb\x1b[0m " + "x" * 5000, "attempts": attempts}
    )
    assert found["reason"].startswith("a b ") and len(found["reason"]) == 160
    assert len(found["failure_class"]) == 64 and "stages" not in found
    assert campaign_outcome({"status": "running", "stages": "odd", "attempts": 3}) == {
        "campaign_status": "running"
    }


def test_compose_goal_renders_every_campaign_reason_as_data():
    item = {
        "proposal_id": "prop_1", "campaign_id": "c", "state": "withdrawn",
        "campaign_status": "stopped", "reason": 'cap "hit"', "failure_class": "oom",
        "stages": {"total": 4, "done": 3, "failed": 1},
    }  # fmt: skip
    old = {"proposal_id": "prop_0", "campaign_id": "c0", "state": "finished"}
    payload = {reason: [item] for reason in CAMPAIGN_REASONS} | {"campaign_finished": [old]}
    goal = compose_goal(profile(), {"reasons": list(CAMPAIGN_REASONS), "payload": payload})
    updates = goal.split("Campaign updates:\n")[1].splitlines()
    assert updates[0] == "- proposal prop_0 campaign c0: finished [campaign_finished]"
    assert (
        '- proposal prop_1 campaign c: withdrawn (campaign status stopped; reason "cap \\"hit\\""; '
        "last failure class oom; stages 3 done, 1 failed of 4) [campaign_stopped]"
    ) in updates
    assert len(updates) == len(CAMPAIGN_REASONS) and set(CAMPAIGN_REASONS) < set(WAKE_REASONS)


# -- a parked run and its campaign's wake -----------------------------------------------------


def _parked(rig, *after, **arguments) -> str:
    rig.campaign(status="running")
    rig.plays(DONE)
    rig.tick()  # the approval wake
    rig.say()
    rig.plays(wait(**arguments), *after)
    assert rig.tick() == "waiting_campaign"
    return rig.runs()[-1]


def test_a_parked_run_answers_its_campaigns_wake(rig):
    run_id = _parked(rig, {"text": "It stopped; next I will try fewer seeds."})
    runs = len(rig.runs())
    (waits,) = rig.status()["waiting_campaigns"]
    assert (waits["run_id"], waits["campaign_id"]) == (run_id, CAMPAIGN)
    assert rig.tick() == "waiting_campaign"
    rig.moves("stopped", stop_reason="budget")
    assert rig.tick() == "idle"
    # The same run resumed; the wake it answered starts no second run.
    assert len(rig.runs()) == runs and rig.book.pending(AGENT) is None
    assert rig.status()["last_reply"].startswith("It stopped")
    replay(rig.store, run_id, rig.registry)


def test_a_wake_about_an_awaited_campaign_is_held_until_the_run_sees_it(rig):
    rig.campaign()
    rig.say()
    rig.plays(wait(until=["succeeded"]), DONE)
    assert rig.tick() == "waiting_campaign"
    runs = len(rig.runs())
    rig.moves("running")
    assert rig.tick() == "waiting_campaign"
    assert rig.book.pending(AGENT)["reasons"] == ["campaign_approved"] and len(rig.runs()) == runs
    rig.moves("succeeded")
    assert rig.tick() == "idle"
    assert rig.book.pending(AGENT) is None and len(rig.runs()) == runs


def test_a_wake_survives_a_parked_run_that_never_saw_it(rig):
    run_id = _parked(rig, DONE)
    runs = len(rig.runs())
    rig.loop.stop(run_id)
    rig.moves("failed")
    rig.plays(DONE)
    rig.tick()
    assert rig.log.last_state(run_id)["state"] == "stopped"
    assert len(rig.runs()) == runs + 1 and rig.last_wake()["reasons"] == ["campaign_failed"]


def test_an_owner_message_is_not_held_by_a_parked_run(rig):
    run_id = _parked(rig, DONE)
    rig.say("Something else, please.")
    rig.plays(DONE)
    assert rig.tick() == "waiting_campaign"
    assert rig.last_wake()["reasons"] == ["owner_message"]
    assert rig.log.last_state(run_id)["state"] == "waiting_campaign"


# -- reports ----------------------------------------------------------------------------------


def test_an_idle_host_writes_at_most_once_per_agent_per_minute(tmp_path):
    rig = HostRig(tmp_path, agents=("alpha", "beta"))
    rig.tick(agent="alpha")
    before, start = len(rig.control.reports), rig.now
    for _ in range(120):
        rig.tick(5.0, agent="alpha")
    minutes = (rig.now - start) / 60
    for agent in ("alpha", "beta"):
        sent = [r for r in rig.control.reports[before:] if r[0] == agent]
        assert minutes - 1 <= len(sent) <= minutes  # the heartbeat, and nothing else
        keys = [key for _, _, key in sent]
        assert len(set(keys)) == len(keys)  # an equal body is still a new report
        assert all(len(key) <= 128 for key in keys)
    writes = [a for a in rig.control.attempts[-240:] if not a.startswith("GET")]
    assert all(a.endswith("/reports") for a in writes)


def test_the_report_sequence_increases_across_a_restart(rig):
    rig.tick(61.0)
    rig.restart()
    rig.tick(61.0)
    rig.tick(61.0)
    sequences = [int(re.match(r"agent-report:(\d+):", r[2]).group(1)) for r in rig.control.reports]
    assert sequences == sorted(set(sequences))


def test_a_changed_status_is_reported_at_once_and_a_lost_answer_is_re_sent_alike(rig):
    rig.tick()
    count = len(rig.control.reports)
    rig.tick(1.0)
    assert len(rig.control.reports) == count
    rig.marker.write_text("engaged")
    real, keys = rig.control.request, []

    def lossy(method, path, body, key, headers=None):
        answer = real(method, path, body, key, headers)
        if path.endswith("/reports"):
            keys.append(key)
            if len(keys) == 1:
                raise TimeoutError("answer lost")
        return answer

    rig.control.request = lossy
    assert rig.tick(1.0) == "killed" and rig.status()["state"] == "killed"
    rig.tick()
    assert len(keys) == 2 and keys[0] == keys[1]  # the control plane replays the first


def test_reports_read_only_unreported_events(rig, monkeypatch):
    rig.tick()

    def never(*_):
        raise AssertionError("a whole log was read on an idle tick")

    monkeypatch.setattr(rig.supervisor.log, "events", never)
    asked = []
    after = rig.supervisor.log.events_after
    monkeypatch.setattr(
        rig.supervisor.log, "events_after", lambda *a: asked.append(a[0]) or after(*a)
    )
    rig.tick(61.0)
    assert asked == []  # every run is closed and reported
    rig.say()
    rig.plays(DONE)
    rig.tick()
    assert set(asked) == {rig.runs()[-1]}


def test_every_event_is_reported_exactly_once_past_the_cap(rig, monkeypatch):
    monkeypatch.setattr("tessera_agent.agent_supervisor.REPORT_LOG_CAP", 4)
    rig.say()
    rig.plays(*({"tool_calls": [read(f"c-{i}")]} for i in range(5)), DONE)
    for _ in range(12):
        rig.tick()
    run_id = rig.runs()[-1]
    sent = [e["seq"] for _, b, _ in rig.control.reports for e in b["log"] if e["run_id"] == run_id]
    assert sent == [e["seq"] for e in rig.log.events(run_id)]


def test_runs_are_read_once_per_tick_and_closed_runs_never_folded(rig, monkeypatch):
    reads, folded = [], []
    runs = rig.supervisor._runs
    monkeypatch.setattr(rig.supervisor, "_runs", lambda agent: reads.append(agent) or runs(agent))
    monkeypatch.setattr("tessera_agent.agent_supervisor.fold", lambda *a: folded.append(a))
    rig.tick()
    rig.say()
    rig.plays(DONE)
    rig.tick()  # also a tick that starts and drives a run
    rig.tick()
    assert reads == [AGENT] * 3 and folded == []


def test_events_after_and_last_state(tmp_path):
    h = Harness(tmp_path)
    h.loop([{"tool_calls": [read()]}, DONE]).start(
        "r", "Go.", allowlist=["tessera_get_campaign"], limits=limits()
    )
    every = h.log.events("r")
    assert h.log.events_after("r", 0) == every
    assert h.log.events_after("r", 2) == every[2:]
    assert h.log.events_after("r", 2, 1) == every[2:3]
    assert h.log.events_after("r", len(every)) == [] == h.log.events_after("other", 0)
    assert h.log.last_state("r") == every[-1] and h.log.last_state("other") is None


# -- outages ----------------------------------------------------------------------------------


def test_an_outage_is_retried_ever_more_slowly_and_ends_no_run(rig):
    """T12: the control plane is unreachable while a run waits for its campaign."""
    run_id = _parked(rig, {"text": "The round is complete."})
    rig.control.down = True
    rig.control.attempts.clear()
    tried = []
    for _ in range(40):  # ten minutes of polls
        before = rig.control.tries("/reports")
        assert rig.tick() == "control_unreachable"
        if rig.control.tries("/reports") > before:
            tried.append(rig.now)
    gaps = [b - a for a, b in zip(tried, tried[1:], strict=False)]
    assert gaps[:3] == [15.0, 30.0, 60.0] and set(gaps[3:]) == {60.0}
    assert rig.control.tries("/inbox") == len(tried)
    assert rig.log.last_state(run_id)["state"] == "waiting_campaign"
    rig.control.down = False
    rig.moves("succeeded")
    states = [rig.tick() for _ in range(5)]
    assert states[-1] == "idle" and rig.status()["last_reply"] == "The round is complete."
    assert not any(
        row["state"] == "failed" for r in rig.runs() if (row := rig.log.last_state(r)) is not None
    )
    replay(rig.store, run_id, rig.registry)
    # A later blip starts again from the poll interval.
    rig.control.down = True
    rig.tick()
    rig.control.down = False
    assert rig.tick() == "idle"


def test_refused_reports_back_off_without_holding_up_the_agent(rig):
    rig.tick()
    rig.control.refuse_reports = True
    rig.control.attempts.clear()
    rig.say()
    rig.plays(DONE)
    for _ in range(20):
        rig.tick()
    assert len(rig.runs()) == 2  # its work goes on; only the reports wait
    # Every tick polls the inbox, and the new run's start-up brief reads it once more.
    assert rig.control.tries("/reports") <= 8 and rig.control.tries("/inbox") == 20 + 1
    rig.control.refuse_reports = False
    for _ in range(5):
        rig.tick()
    lines = [e["line"] for _, b, _ in rig.control.reports for e in b["log"]]
    assert "state completed reply: Noted." in lines


def test_one_agents_backoff_never_delays_another(tmp_path):
    rig = HostRig(tmp_path, agents=("alpha", "beta"))
    real = rig.control.request

    def alpha_down(method, path, body, key, headers=None):
        if "/agents/alpha/" in path:
            raise ConnectionRefusedError("refused")
        return real(method, path, body, key, headers)

    rig.control.request = alpha_down
    rig.control.attempts.clear()
    for _ in range(8):
        assert rig.tick(agent="beta") == "idle"
    assert rig.control.tries("/agents/beta/inbox") == 8


# -- harness codes ----------------------------------------------------------------------------


def test_harness_codes_are_distinct_from_run_and_campaign_codes():
    assert harness_code("failed", "stuck") == "harness_stuck"
    assert harness_code("step_limit", "step_limit") == "harness_budget"
    assert harness_code("failed", "wall_clock") == "harness_budget"
    assert harness_code("budget_exhausted", "agent_cap_model_day") == "harness_budget"
    assert harness_code("stopped", "signals_unavailable") == "control_unreachable"
    for state, code in [
        ("completed", None), ("failed", "provider_not_enabled"), ("stopped", "run_stopped"),
        ("running", None), (None, None),
    ]:  # fmt: skip
        assert harness_code(state, code) is None


def test_a_stuck_run_is_reported_as_the_harness_and_a_failed_campaign_is_not(rig):
    rig.say()
    same = {"tool_calls": [{"name": "tessera_status", "arguments": {}}]}
    rig.plays(*[same] * 5)
    rig.tick()
    run_id = rig.runs()[-1]
    assert rig.status()["last_run_outcome"] == {
        "run_id": run_id, "state": "failed", "code": "no_progress", "harness_code": "harness_stuck",
    }  # fmt: skip
    entry = rig.control.reports[-1][1]["log"][-1]
    assert (entry["code"], entry["harness_code"]) == ("no_progress", "harness_stuck")
    assert entry["line"] == "state failed (no_progress) [harness_stuck]"
    assert f"{AGENT}: run {run_id} failed no_progress [harness_stuck]" in rig.printed
    rig.campaign()
    rig.moves("failed")
    rig.plays(DONE)
    rig.tick()
    assert rig.last_wake()["reasons"] == ["campaign_failed"]
    assert rig.status()["last_run_outcome"]["harness_code"] is None


# -- the profile's schedule and the unit ------------------------------------------------------


def test_a_schedule_in_minutes(tmp_path):
    base = {
        "version": 1, "agent": AGENT, "project_id": "p1", "goal": "g", "tools": ["stop"],
    }  # fmt: skip
    build = type(profile()).from_dict
    assert build(base).schedule_seconds == 6 * 3600
    assert build({**base, "schedule_hours": 2}).schedule_seconds == 7200
    assert build({**base, "schedule_minutes": 1}).schedule_seconds == 60
    assert build({**base, "schedule_minutes": 7 * 24 * 60}).schedule_seconds == 7 * 86400
    for bad in (0, -5, 7 * 24 * 60 + 1, 1.5, True, "10", None):
        with pytest.raises(ProfileError):
            build({**base, "schedule_minutes": bad})
    with pytest.raises(ProfileError, match="exclusive"):
        build({**base, "schedule_minutes": 30, "schedule_hours": 6})
    assert build(base).limits == RunLimits(24, 50, 1800)


def test_the_unit_names_its_poll_interval():
    root = Path(__file__).resolve().parents[1]
    unit = (root / "deploy/remote-agent-platform/tessera-agents.service").read_text()
    (start,) = [line for line in unit.splitlines() if line.startswith("ExecStart=")]
    assert start.endswith(" --poll-seconds 15")


def test_wake_payloads_stay_json(rig):
    rig.campaign()
    rig.moves("stopped", stop_reason="é" * 400)
    rig.plays(DONE)
    rig.tick()
    assert len(json.dumps(rig.last_wake()["payload"])) < 2000
