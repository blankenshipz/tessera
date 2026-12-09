"""The owner's talk surface for live agents (ADR 0256): owner-only routes, the host channel."""

from __future__ import annotations

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient

from tessera_control.api import create_app

DEST = {"X-Agent-Destination": "planner.local"}
AGENT = "chem-researcher"


def _auth(name):
    return {"Authorization": f"Bearer synthetic-{name}-token-" + "x" * 30}


def _agent(name):
    return {**_auth(name), **DEST}


@pytest.fixture
def world(tmp_path):
    env = Env(tmp_path)
    env.agent(["loop:pause", "campaign:read", "campaign:submit"], "host")
    env.agent(["loop:pause"], "squatter")
    env.human("person")
    client = TestClient(create_app(env.state), raise_server_exceptions=False)
    return env, client, f"/projects/{env.project['id']}"


def _post(client, url, headers, body, key):
    return client.post(url, headers={**headers, "Idempotency-Key": key}, json=body)


def _report(client, base, status=None, log=(), proposals=(), key="r1", who="host"):
    body = {
        "status": status or {"state": "idle", "inbox_cursor": 0, "open_runs": []},
        "log": list(log),
        "proposals": list(proposals),
    }
    return _post(client, f"{base}/agents/{AGENT}/reports", _agent(who), body, key)


OWNER_CALLS = [
    ("GET", "/agents", None),
    ("GET", f"/agents/{AGENT}", None),
    ("POST", f"/agents/{AGENT}/messages", {"text": "hi"}),
    ("POST", f"/agents/{AGENT}/pause", {"reason": "r"}),
    ("POST", f"/agents/{AGENT}/resume", {"reason": "r"}),
    ("POST", f"/agents/{AGENT}/stop", {"reason": "r"}),
    ("POST", f"/agents/{AGENT}/host", {"host_principal_id": None, "reason": "r"}),
    ("GET", f"/agents/{AGENT}/log", None),
    ("GET", "/agent-experiment-proposals", None),
    ("GET", "/agent-experiment-proposals/prop_" + "0" * 24, None),
    ("GET", "/agent-questions", None),
]


@pytest.mark.parametrize(("method", "path", "body"), OWNER_CALLS)
def test_agent_tokens_get_owner_only(world, method, path, body):
    env, client, base = world
    headers = {**_agent("host"), "Idempotency-Key": "k"}
    response = client.request(method, base + path, headers=headers, json=body)
    assert response.status_code == 403
    assert response.json()["code"] == "owner_route_denied"
    assert env.query("SELECT 1 FROM events WHERE event_type LIKE 'agent.%'") == []


def test_say_reaches_the_host_inbox_as_data(world):
    env, client, base = world
    # The host must report (and so hold the name) before reading its inbox.
    assert client.get(f"{base}/agents/{AGENT}/inbox", headers=_agent("host")).status_code == 403
    assert _report(client, base).status_code == 201
    said = _post(
        client, f"{base}/agents/{AGENT}/messages", _auth("person"), {"text": "Try 3 seeds."}, "m1"
    )
    assert said.status_code == 201, said.text
    assert said.json()["message_id"] == f"msg-{said.json()['cursor']}"
    assert "never grants" in said.json()["boundary"]
    inbox = client.get(f"{base}/agents/{AGENT}/inbox", headers=_agent("host")).json()
    assert [m["text"] for m in inbox["messages"]] == ["Try 3 seeds."]
    assert inbox["paused"] is False and inbox["killed"] is False
    assert inbox["head"] == said.json()["cursor"]
    after = client.get(
        f"{base}/agents/{AGENT}/inbox?after={inbox['head']}", headers=_agent("host")
    ).json()
    assert after["messages"] == [] and after["head"] == inbox["head"]
    # Another agent principal cannot report for, or read, a name the host holds.
    assert _report(client, base, key="r2", who="squatter").status_code == 403
    squat = client.get(f"{base}/agents/{AGENT}/inbox", headers=_agent("squatter"))
    assert squat.status_code == 403
    status = client.get(f"{base}/agents/{AGENT}", headers=_auth("person")).json()
    assert status["messages_not_yet_read"] == 1


def test_pause_resume_and_stop_reach_open_runs(world):
    env, client, base = world
    _report(client, base, {"state": "running", "inbox_cursor": 0, "open_runs": ["cr-1"]})
    paused = _post(client, f"{base}/agents/{AGENT}/pause", _auth("person"), {"reason": "x"}, "p")
    assert paused.status_code == 201
    assert client.get(f"{base}/agents/{AGENT}/inbox", headers=_agent("host")).json()["paused"]
    stop = _post(client, f"{base}/agents/{AGENT}/stop", _auth("person"), {"reason": "y"}, "s")
    assert stop.json()["runs_stop_requested"] == ["cr-1"]
    # The ordinary per-run stop is written, so the running loop observes it through its signals.
    signals = client.get(f"{base}/agent-runs/cr-1/signals", headers=_agent("host")).json()
    assert signals["stop"] is not None
    _post(client, f"{base}/agents/{AGENT}/resume", _auth("person"), {"reason": "z"}, "r")
    inbox = client.get(f"{base}/agents/{AGENT}/inbox", headers=_agent("host")).json()
    assert inbox["paused"] is False
    assert [c["kind"] for c in inbox["controls"]] == ["paused", "stop_requested", "resumed"]
    # Idempotent: the same key replays, no second event.
    again = _post(client, f"{base}/agents/{AGENT}/pause", _auth("person"), {"reason": "x"}, "p")
    assert again.json()["cursor"] == paused.json()["cursor"]


def test_status_log_proposals_and_questions_for_the_owner(world):
    env, client, base = world
    proposal = {
        "proposal_id": "prop_" + "a" * 24,
        "state": "submitted",
        "hypothesis": "basis set",
        "campaign_id": "campaign_1",
        "created_at": 1.0,
    }
    status = {
        "state": "waiting_owner",
        "current_run": "cr-2",
        "open_runs": ["cr-2"],
        "inbox_cursor": 0,
        "model_cents_today": 12.5,
        "open_proposals": 1,
        "waiting_questions": [{"run_id": "cr-2", "question_id": "q1"}],
        "last_reply": "I proposed one campaign.",
    }
    log = [{"run_id": "cr-2", "seq": 3, "kind": "tool_call", "line": "tool submit"}]
    assert _report(client, base, status, log, [proposal]).status_code == 201
    later = {**proposal, "state": "running"}
    _report(client, base, status, [{"run_id": "cr-3", "seq": 1, "line": "x"}], [later], key="r2")
    owner = _auth("person")
    agents = client.get(f"{base}/agents", headers=owner).json()["agents"]
    assert [a["agent"] for a in agents] == [AGENT]
    assert agents[0]["last_reply"] == "I proposed one campaign."
    found = client.get(f"{base}/agents/{AGENT}/log?run_id=cr-2", headers=owner).json()
    assert [e["line"] for e in found["entries"]] == ["tool submit"]
    every = client.get(f"{base}/agents/{AGENT}/log", headers=owner).json()
    assert len(every["entries"]) == 2
    tail = client.get(f"{base}/agents/{AGENT}/log?after={every['next_after']}", headers=owner)
    assert tail.json()["entries"] == []
    listed = client.get(f"{base}/agent-experiment-proposals?state=running", headers=owner).json()
    assert [p["state"] for p in listed["proposals"]] == ["running"]
    one = client.get(f"{base}/agent-experiment-proposals/{proposal['proposal_id']}", headers=owner)
    assert one.json()["agent"] == AGENT
    # An owner question asked through the existing run route shows until answered.
    asked = _post(
        client,
        f"{base}/agent-runs/cr-2/questions",
        _agent("host"),
        {"question_id": "q1", "question": "Use 3 seeds?"},
        "q",
    )
    assert asked.status_code == 201
    assert len(client.get(f"{base}/agent-questions", headers=owner).json()["questions"]) == 1
    answered = _post(
        client, f"{base}/agent-runs/cr-2/questions/q1/answer", owner, {"answer": "yes"}, "a"
    )
    assert answered.status_code == 201
    assert client.get(f"{base}/agent-questions", headers=owner).json()["questions"] == []
    inbox = client.get(f"{base}/agents/{AGENT}/inbox", headers=_agent("host")).json()
    assert [(a["run_id"], a["answer"]) for a in inbox["answers"]] == [("cr-2", "yes")]


def _bind(client, base, host_id, key, reason="rotate the host"):
    body = {"host_principal_id": host_id, "reason": reason}
    return _post(client, f"{base}/agents/{AGENT}/host", _auth("person"), body, key)


def test_owner_binds_releases_and_reassigns_the_host(world):
    env, client, base = world
    host, squatter = env.agent(name="host")["id"], env.agent(name="squatter")["id"]
    # Bound before anyone reports: another credential cannot claim the name first.
    bound = _bind(client, base, host, "b1")
    assert bound.status_code == 201, bound.text
    assert _report(client, base, key="s1", who="squatter").status_code == 403
    assert client.get(f"{base}/agents/{AGENT}/inbox", headers=_agent("squatter")).status_code == 403
    assert _report(client, base, key="h1").status_code == 201
    status = client.get(f"{base}/agents/{AGENT}", headers=_auth("person")).json()
    assert status["bound_host_principal_id"] == host
    # Reassign: the old host is refused from then on, the new one reports and reads.
    assert _bind(client, base, squatter, "b2").status_code == 201
    assert _report(client, base, key="h2").status_code == 403
    assert client.get(f"{base}/agents/{AGENT}/inbox", headers=_agent("host")).status_code == 403
    assert _report(client, base, key="s2", who="squatter").status_code == 201
    # Release: the next principal to report holds the name again.
    assert _bind(client, base, None, "b3").status_code == 201
    assert _report(client, base, key="h3").status_code == 201
    assert _report(client, base, key="s3", who="squatter").status_code == 403
    # Only an active agent principal of the organization can be bound; humans never.
    person = env.human("person")["id"]
    assert _bind(client, base, person, "b4").status_code == 400
    assert _bind(client, base, "nobody", "b5").status_code == 400
    # Binding is owner-only: an agent host cannot bind or reassign a name itself.
    denied = _post(
        client,
        f"{base}/agents/{AGENT}/host",
        _agent("host"),
        {"host_principal_id": host, "reason": "self"},
        "b6",
    )
    assert denied.status_code == 403


def test_inbox_answers_only_for_runs_this_host_reported(world):
    env, client, base = world
    env.agent(["loop:pause"], "other")
    owner = _auth("person")
    # Another host reports another agent and asks in its own run.
    other = {"status": {"state": "waiting_owner", "open_runs": ["or-1"]}, "log": []}
    assert (
        _post(client, f"{base}/agents/physics/reports", _agent("other"), other, "o").status_code
        == 201
    )
    asked = _post(
        client, f"{base}/agent-runs/or-1/questions", _agent("other"),
        {"question_id": "q1", "question": "Other?"}, "oq",
    )  # fmt: skip
    assert asked.status_code == 201, asked.text
    # This host reports its own run and asks in it.
    _report(client, base, {"state": "waiting_owner", "inbox_cursor": 0, "open_runs": ["cr-1"]})
    _post(
        client, f"{base}/agent-runs/cr-1/questions", _agent("host"),
        {"question_id": "q1", "question": "Mine?"}, "hq",
    )  # fmt: skip
    for run_id, text in (("or-1", "theirs"), ("cr-1", "yours")):
        answered = _post(
            client, f"{base}/agent-runs/{run_id}/questions/q1/answer", owner,
            {"answer": text}, f"a-{run_id}",
        )  # fmt: skip
        assert answered.status_code == 201, answered.text
    mine = client.get(f"{base}/agents/{AGENT}/inbox", headers=_agent("host")).json()
    assert [(a["run_id"], a["answer"]) for a in mine["answers"]] == [("cr-1", "yours")]
    theirs = client.get(f"{base}/agents/physics/inbox", headers=_agent("other")).json()
    assert [(a["run_id"], a["answer"]) for a in theirs["answers"]] == [("or-1", "theirs")]


def test_unknown_agent_and_bad_names(world):
    env, client, base = world
    assert client.get(f"{base}/agents/nobody", headers=_auth("person")).status_code == 404
    bad = client.get(f"{base}/agents/Not%20Valid", headers=_auth("person"))
    assert bad.status_code == 422
