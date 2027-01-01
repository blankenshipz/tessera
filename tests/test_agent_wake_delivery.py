"""A wake is not lost with the run that carried it: a failed run returns it to the queue, the next
run is told what the earlier one already did, and a wake that keeps failing is set aside and
reported. The real supervisor, loop and stores over an in-memory control plane."""

from __future__ import annotations

from dataclasses import replace

import pytest
from agent_host_support import AGENT, TOOLS, HostRig, profile, wait
from agent_loop_support import PROJECT

from tessera_agent.agent_loop import DETAILS_TOOL
from tessera_agent.agent_policy import AgentSpendLedger
from tessera_agent.agent_supervisor import (
    AGENT_UNHEALTHY,
    MAX_DELIVERY_ATTEMPTS,
    MAX_GOAL,
    REDELIVERY_SECONDS,
    compose_goal_parts,
    harness_code,
)
from tessera_agent.model_spend_client import Reservation, SpendLedger

OBSERVE = "tessera_record_observation"
DONE = {"text": "Noted."}
FAILS = {"text": ""}  # an empty answer: the run ends ``failed``
OBSERVING = {"tool_calls": [{"name": OBSERVE, "arguments": {"text": "basis set B"}}]}
ASKING = {"tool_calls": [{"name": "ask_owner", "arguments": {"question": "Which one?"}}]}


@pytest.fixture
def rig(tmp_path):
    return HostRig(tmp_path, tools=[*TOOLS, OBSERVE])


def _wake(rig):
    """The delivery of the newest wake that did not come from the first check-in."""
    return rig.store.deliveries(AGENT)[-1]


def _observations(rig):
    return [path for _, path in rig.control.paths() if path.endswith("/observations")]


def test_a_failed_run_returns_the_message_and_the_next_run_is_told_what_was_done(rig):
    rig.say("Compare the basis sets.")
    rig.plays(OBSERVING, FAILS)
    rig.tick()
    first = rig.runs()[-1]
    held = _wake(rig)
    assert (held["state"], held["attempt_count"], held["last_error"]) == (
        "queued", 1, "answer_empty",
    )  # fmt: skip
    assert [(c["run_id"], c["tool"], c["outcome"]) for c in held["prior_commits"]] == [
        (first, OBSERVE, "committed")
    ]
    assert "Earlier attempt" not in rig.provider.goals[-1]

    rig.tick(REDELIVERY_SECONDS - 1)
    assert rig.runs()[-1] == first  # not before its delay
    rig.plays(DONE)
    rig.tick(1)
    second = rig.runs()[-1]
    assert second != first and rig.loop.wake_of(second)["attempt"] == 2
    goal = rig.provider.goals[-1]
    assert "[msg-1] Compare the basis sets." in goal
    assert "Earlier attempt: attempt 1" in goal and "answer_empty" in goal
    assert f"{OBSERVE} (done, run {first})" in goal and "basis set B" in goal
    assert _wake(rig)["state"] == "done" and len(_observations(rig)) == 1

    rig.tick(3600)
    assert rig.runs()[-1] == second  # delivered: never started again


def test_a_call_with_an_unknown_outcome_is_named_as_such(rig):
    rig.say()
    rig.plays(OBSERVING, DONE)
    request = rig.control.request

    def lost(method, path, body, key, headers=None):
        if path.endswith("/observations"):
            raise TimeoutError("timed out")
        return request(method, path, body, key, headers)

    rig.control.request = lost
    rig.loop.sleep = lambda seconds: None
    assert rig.tick() == "waiting_outcome"
    run_id = rig.runs()[-1]
    assert _wake(rig)["state"] == "claimed"  # still this run's
    assert [(c["tool"], c["outcome"]) for c in rig.log.committed_effects(run_id)] == [
        (OBSERVE, "unknown")
    ]


def test_every_parked_run_is_reported_whatever_the_state_and_code_name(rig, monkeypatch):
    request = rig.control.request

    def lost(method, path, body, key, headers=None):
        if path.endswith("/observations"):
            raise TimeoutError("timed out")
        return request(method, path, body, key, headers)

    rig.control.request = lost
    rig.loop.sleep = lambda seconds: None
    parked = []
    for text in ("One.", "Two."):
        rig.say(text)
        rig.plays(OBSERVING, DONE)
        assert rig.tick() == "waiting_outcome"
        run = {"run_id": rig.runs()[-1], "state": "waiting_outcome", "parked_since": rig.now}
        parked.append(run)
        assert rig.status()["parked_runs"] == parked
    rig.say()
    rig.plays(ASKING)
    rig.tick()
    asking = {"run_id": rig.runs()[-1], "state": "waiting_owner", "parked_since": None}
    assert rig.status()["parked_runs"] == [*parked, asking]

    rig.say("This one always fails.")
    for seconds in (15.0, REDELIVERY_SECONDS, 2 * REDELIVERY_SECONDS):
        rig.plays(FAILS)
        rig.tick(seconds)
    status = rig.status()
    assert status["health"]["code"] == AGENT_UNHEALTHY  # it hides the parked state
    assert status["parked_runs"] == [*parked, asking]

    def broken(*args):
        raise OSError("disk")

    monkeypatch.setattr(rig.supervisor, "_take_inbox", broken)
    assert rig.tick(120) == "tick_failed"
    status = rig.status()
    assert (status["health"]["code"], status["health"]["parked_since"]) == ("tick_failed", None)
    assert status["parked_runs"] == [*parked, asking]


def test_a_message_sent_while_a_wake_is_retried_is_kept_too(rig):
    rig.say("First.")
    rig.plays(FAILS)
    rig.tick()
    rig.say("Second.")
    rig.plays(DONE)
    rig.tick(1)
    assert "Second." in rig.provider.goals[-1] and "First." not in rig.provider.goals[-1]
    rig.plays(DONE)
    rig.tick(REDELIVERY_SECONDS)
    assert "First." in rig.provider.goals[-1]
    assert {d["state"] for d in rig.store.deliveries(AGENT)} == {"done"}


def test_a_retry_survives_a_restart_of_the_host(rig):
    rig.say("Keep this.")
    rig.plays(FAILS)
    rig.tick()
    rig.restart()
    rig.plays(DONE)
    rig.tick(REDELIVERY_SECONDS)
    assert "Keep this." in rig.provider.goals[-1] and _wake(rig)["state"] == "done"


def test_completing_marks_the_wake_done(rig):
    rig.say()
    rig.plays(DONE)
    assert rig.tick() == "idle"
    assert (_wake(rig)["state"], _wake(rig)["attempt_count"]) == ("done", 1)
    assert rig.status()["health"]["code"] is None


def test_parking_on_the_owner_marks_the_wake_done(rig):
    rig.say()
    rig.plays(ASKING, DONE)
    assert rig.tick() == "waiting_owner"
    assert _wake(rig)["state"] == "done"


def test_parking_on_a_campaign_marks_the_wake_done(rig):
    rig.campaign(status="running")
    rig.plays(DONE)
    rig.tick()  # the approval's own wake
    rig.say()
    rig.plays(wait(), DONE)
    assert rig.tick() == "waiting_campaign"
    assert _wake(rig)["state"] == "done"


def test_the_third_failure_sets_the_wake_aside_and_reports_the_agent(rig):
    rig.say("This one always fails.")
    waits = [15.0, REDELIVERY_SECONDS, 2 * REDELIVERY_SECONDS]
    for attempt, seconds in enumerate(waits, 1):
        assert rig.status()["health"]["code"] is None
        rig.plays(FAILS)
        rig.tick(seconds)
        assert _wake(rig)["attempt_count"] == attempt
    assert MAX_DELIVERY_ATTEMPTS == 3 and _wake(rig)["state"] == "dead_letter"
    found = rig.store.agent_health(AGENT)
    assert found["last_failure_code"] == AGENT_UNHEALTHY and found["consecutive_failures"] == 3
    health = rig.status()["health"]
    assert (health["code"], health["undelivered_wakes"]) == (AGENT_UNHEALTHY, 1)
    assert health["consecutive_failures"] == 3 and health["last_failure_at"] == rig.now
    assert any(AGENT_UNHEALTHY in line for line in rig.printed)

    runs = len(rig.runs())
    rig.tick(86_400)
    assert len(rig.runs()) == runs  # not tried again
    # A later wake is delivered, which ends the streak; the lost one stays counted.
    rig.say("Hello again.")
    rig.plays(DONE)
    rig.tick()
    health = rig.status()["health"]
    assert (health["code"], health["undelivered_wakes"]) == (None, 1)


def test_a_run_the_owner_stopped_is_not_retried(rig):
    rig.say()
    step = rig.provider.step

    def stopped(messages, tools):
        rig.loop.stop(rig.runs()[-1])
        return step(messages, tools)

    rig.provider.step = stopped
    rig.plays(OBSERVING, DONE)
    rig.tick()
    rig.provider.step = step
    assert rig.log.last_state(rig.runs()[-1])["state"] == "stopped"
    runs = len(rig.runs())
    assert _wake(rig)["last_error"] == "run_stopped"
    rig.tick(3600)
    assert len(rig.runs()) == runs and _observations(rig) == []


def test_the_loop_gets_the_wakes_subjects_and_the_control_client(rig):
    rig.campaign(status="running")
    rig.say("SECRET text")
    rig.plays(DONE)
    rig.tick()
    wake = rig.loop.wake_of(rig.runs()[-1])
    assert wake["key"] == _wake(rig)["message_key"] and wake["attempt"] == 1
    assert set(wake["reasons"]) == {"owner_message", "campaign_approved"}
    assert wake["subject_refs"] == [
        {"kind": "owner_message", "message_id": "msg-1"},
        {"kind": "campaign", "campaign_id": "camp-1", "reason": "campaign_approved"},
    ]
    assert "SECRET" not in str(wake)  # references only
    assert rig.loop.control_client is rig.control
    assert rig.loop.wake_of("no-such-run") == {}


# -- caps and limits -------------------------------------------------------------------------------

DAY = 86_400


READING = {"tool_calls": [{"name": "tessera_status", "arguments": {}}]}


@pytest.mark.parametrize("code", ["agent_cap_model_day", "model_spend_cap_exceeded"])
def test_a_used_up_daily_cap_keeps_the_message_for_the_next_day(rig, code):
    ledger, asked = rig.loop.ledger, []
    reserve = ledger.reserve

    def capped(run_id, *args, **kw):
        asked.append(run_id)
        return Reservation(False, code=code)

    ledger.reserve = capped
    rig.say("Do not lose this.")
    rig.tick()
    held = _wake(rig)
    assert (held["state"], held["attempt_count"], held["last_error"]) == ("queued", 0, code)
    assert rig.status()["health"]["code"] is None
    rig.book.add_wake(AGENT, "schedule", None, rig.now)
    midnight = (rig.now // DAY + 1) * DAY
    while rig.now + 3600 < midnight:
        rig.tick(3600)
    assert len(asked) == 1  # neither the message nor a check-in is tried before the day is over

    ledger.reserve = reserve
    rig.plays(DONE)
    rig.tick(midnight + 61 - rig.now)
    assert "Do not lose this." in rig.provider.goals[-1]
    assert "Earlier attempt" in rig.provider.goals[-1] and code in rig.provider.goals[-1]
    assert rig.store.delivery(held["delivery_id"])["state"] == "done"


class CappedControl:
    """The control plane's reservation route under ``per_call`` and ``daily`` limits, in cents."""

    def __init__(self, per_call, daily, used=0, says_which=True):
        self.per_call, self.daily, self.used = per_call, daily, used
        self.says_which, self.asked = says_which, 0

    def call(self, method, path, body=None, key=None):
        self.asked += 1
        worst = body["worst_case_cents"]
        cap = "per_call" if worst > self.per_call else "daily"
        assert cap == "per_call" or self.used + worst > self.daily
        limit = {"cap": cap, "limit_cents": float(getattr(self, cap))} if self.says_which else {}
        return {"allowed": False, "code": "model_spend_cap_exceeded", **limit}


def _ledger(rig, control, worst=5):
    rig.provider.worst_case_cents = lambda messages, tools: worst
    inner = SpendLedger(control, PROJECT, "fake", "fake-scripted")
    rig.loop.ledger = AgentSpendLedger(inner, rig.hosted[AGENT].budget)


def test_the_control_planes_daily_cap_waits_for_the_next_day(rig):
    control = CappedControl(per_call=10, daily=20, used=18)
    _ledger(rig, control)
    rig.say()
    for _ in range(MAX_DELIVERY_ATTEMPTS + 1):
        rig.tick(DAY + 61)
    held = _wake(rig)
    assert (held["state"], held["attempt_count"]) == ("queued", 0)
    assert held["last_error"] == "model_spend_cap_exceeded" and control.asked >= 2
    assert rig.status()["health"]["code"] is None


@pytest.mark.parametrize(
    ("control", "agent_cap", "code"),
    [
        (CappedControl(per_call=4, daily=20), None, "model_spend_call_cap_exceeded"),
        (CappedControl(per_call=10, daily=4), None, "model_spend_call_cap_exceeded"),
        (CappedControl(10, 20, 18, says_which=False), None, "model_spend_call_cap_exceeded"),
        (CappedControl(per_call=10, daily=20), 4, "agent_cap_model_call"),
    ],
    ids=["per-call", "above-the-whole-day", "cap-not-named", "above-the-agents-day"],
)
def test_a_call_no_day_admits_is_a_failure(rig, control, agent_cap, code):
    if agent_cap is not None:
        budget = rig.hosted[AGENT].budget
        budget.policy = replace(budget.policy, model_cents_per_day=agent_cap)
    _ledger(rig, control)
    rig.say()
    for attempt in range(1, MAX_DELIVERY_ATTEMPTS + 1):
        rig.tick(3600 if attempt > 1 else 15)
        held = _wake(rig)
        assert (held["attempt_count"], held["last_error"]) == (attempt, code)
    assert held["state"] == "dead_letter"
    assert rig.status()["health"]["code"] == AGENT_UNHEALTHY
    assert harness_code("budget_exhausted", code) == "harness_budget"


def test_many_capped_days_never_set_the_message_aside(rig):
    rig.loop.ledger.reserve = lambda *a, **k: Reservation(False, code="agent_cap_model_day")
    rig.say()
    for _ in range(MAX_DELIVERY_ATTEMPTS + 2):
        rig.tick(DAY + 61)
    found = rig.store.deliveries(AGENT)
    assert {d["state"] for d in found if d["last_error"]} == {"queued"}


def test_a_run_that_handed_off_at_its_limit_is_not_run_again(tmp_path):
    rig = HostRig(tmp_path, max_steps=2)
    rig.say()
    rig.plays(READING, {"text": "Read the status; plan next."})
    rig.tick()
    assert rig.log.last_state(rig.runs()[-1])["state"] == "step_limit"
    assert _wake(rig)["state"] == "done" and rig.status()["health"]["code"] is None
    runs = len(rig.runs())
    rig.tick(3600)
    assert len(rig.runs()) == runs


def test_a_limit_without_a_handoff_gets_one_continuation(tmp_path):
    rig = HostRig(tmp_path, max_steps=2)
    rig.say()
    for attempt, state in ((1, "queued"), (2, "dead_letter")):
        rig.plays(READING, {"text": ""})  # asked for a handoff, it wrote nothing
        rig.tick(REDELIVERY_SECONDS)
        assert (_wake(rig)["state"], _wake(rig)["attempt_count"]) == (state, attempt)
    runs = len(rig.runs())
    rig.tick(3600)
    assert len(rig.runs()) == runs


# -- what the next run is told ---------------------------------------------------------------------


def _delivery(commits):
    return {"prior_commits": commits, "attempt_count": 2, "last_error": "stuck"}


def _call(i, tool=OBSERVE, outcome="committed"):
    result = "" if outcome == "unknown" else f"{i}:" + "x" * 235
    return {"run_id": f"run-{i}", "tool": tool, "outcome": outcome, "result": result}


@pytest.mark.parametrize("message", ["Go.", "y" * 9000])
def test_an_unknown_submit_is_told_first_and_the_whole_list_is_in_the_details(message):
    submit = "tessera_submit_campaign"
    commits = [*(_call(i) for i in range(12)), _call(12, submit), _call(13, submit, "unknown")]
    wake = {
        "reasons": ["owner_message"],
        "payload": {"owner_message": [{"message_id": "msg-1", "text": message}]},
        "delivery": _delivery(commits),
    }
    goal, details = compose_goal_parts(profile(), wake)
    assert len(goal) <= MAX_GOAL and DETAILS_TOOL in goal and "[msg-1]" in goal
    lines = [line for line in goal.splitlines() if line.startswith("- tessera_")]
    assert lines[0] == f"- {submit} (sent, outcome unknown, run run-13)"
    assert lines[1].startswith(f"- {submit} (done, run run-12)")
    if message == "Go.":
        assert len(lines) == len(commits)  # shortened, none dropped
    else:
        assert "more calls are only in" in goal
    assert all(call["result"] in details and call["run_id"] in details for call in commits)


def test_a_short_list_of_earlier_calls_needs_no_details():
    wake = {"reasons": ["schedule"], "payload": {}, "delivery": _delivery([_call(1)])}
    goal, details = compose_goal_parts(profile(), wake)
    assert details is None and _call(1)["result"] in goal
