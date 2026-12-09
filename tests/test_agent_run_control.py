"""Per-run stop, project kill flag, owner questions and answers: one event each, owner-gated."""

from __future__ import annotations

import json

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from test_artifact_disposition_authority import _other_tenant_headers

from tessera_control.api import create_app

DEST = {"X-Agent-Destination": "planner.local"}
TYPES = (
    "agent_run.stop_requested",
    "agent_loop.killed",
    "agent_loop.kill_cleared",
    "agent_run.owner_question",
    "agent_run.owner_answer",
)


def _auth(name):
    return {"Authorization": f"Bearer synthetic-{name}-token-" + "x" * 30}


def _agent(name):
    return {**_auth(name), **DEST}


@pytest.fixture
def world(tmp_path):
    env = Env(tmp_path)
    env.submit()
    env.agent(["loop:pause"], "pauser")
    env.agent(["context:read"], "plain")
    env.human("person")
    client = TestClient(create_app(env.state))
    return env, client, f"/projects/{env.project['id']}"


def _count(env):
    marks = ",".join("?" * len(TYPES))
    return len(env.query(f"SELECT * FROM events WHERE event_type IN ({marks})", *TYPES))


def _post(client, url, headers, body, key="k1"):
    return client.post(url, headers={**headers, "Idempotency-Key": key}, json=body)


def _signals(client, base, headers, run="run-1"):
    response = client.get(f"{base}/agent-runs/{run}/signals", headers=headers)
    assert response.status_code == 200
    return response.json()


def test_stop_by_agent_and_human(world):
    env, client, base = world
    url = f"{base}/agent-runs/run-1/stop"
    first = _post(client, url, _agent("pauser"), {"reason": "enough"}, "a")
    assert first.status_code == 201
    body = first.json()
    assert body["event"] == "agent_run.stop_requested"
    assert body["run_id"] == "run-1"
    assert "does not prove" in body["boundary"]
    assert _count(env) == 1
    row = env.query("SELECT payload_json FROM events WHERE cursor=?", body["cursor"])[0]
    payload = json.loads(row["payload_json"])
    assert payload["scope"] == "agent_run_stop_request"
    assert payload["reason"] == "enough" and len(payload["reason_sha256"]) == 64
    assert _post(client, url, _auth("person"), {"reason": "again"}, "b").status_code == 201
    signals = _signals(client, base, _agent("pauser"))
    assert signals["stop"]["cursor"] == body["cursor"]
    assert _signals(client, base, _agent("pauser"), "run-2")["stop"] is None


def test_stop_refused_without_scope_and_cross_tenant(world):
    env, client, base = world
    url = f"{base}/agent-runs/run-1/stop"
    assert _post(client, url, _agent("plain"), {"reason": "r"}).status_code == 403
    assert _post(client, url, _other_tenant_headers(env.state), {"reason": "r"}).status_code == 404
    assert _count(env) == 0


def test_kill_owner_only_clear_and_rekill(world):
    env, client, base = world
    kill, clear = f"{base}/agent-loop/kill", f"{base}/agent-loop/kill/clear"
    assert _post(client, kill, _agent("pauser"), {"reason": "r"}).status_code == 403
    assert _post(client, clear, _agent("pauser"), {"reason": "r"}).status_code == 403
    assert _count(env) == 0
    response = _post(client, kill, _auth("person"), {"reason": "stop all"}, "k")
    assert response.status_code == 201
    assert response.json()["event"] == "agent_loop.killed"
    assert "run_id" not in response.json()
    assert _count(env) == 1
    assert _signals(client, base, _agent("pauser"))["kill"]["cursor"] == response.json()["cursor"]
    assert _post(client, clear, _auth("person"), {"reason": "ok"}, "c").status_code == 201
    assert _signals(client, base, _agent("pauser"))["kill"] is None
    again = _post(client, kill, _auth("person"), {"reason": "again"}, "k2")
    assert _signals(client, base, _agent("pauser"))["kill"]["cursor"] == again.json()["cursor"]
    assert _count(env) == 3


def test_question_answer_flow(world):
    env, client, base = world
    q = f"{base}/agent-runs/run-1/questions"
    body = {"question_id": "q1", "question": "Which?", "options": ["a", "b"]}
    first = _post(client, q, _agent("pauser"), body, "q")
    assert first.status_code == 201
    assert first.json()["question_id"] == "q1"
    replay = _post(client, q, _agent("pauser"), body, "q")
    assert replay.status_code == 201 and replay.json() == first.json()
    assert _count(env) == 1
    assert _post(client, q, _agent("pauser"), body, "q2").status_code == 409
    assert _count(env) == 1
    listed = client.get(q, headers=_agent("pauser")).json()["questions"]
    assert [(x["question_id"], x["answered"], x["options"]) for x in listed] == [
        ("q1", False, ["a", "b"])
    ]
    ans = f"{q}/q1/answer"
    assert _post(client, ans, _agent("pauser"), {"answer": "a"}, "x").status_code == 403
    assert _post(client, f"{q}/nope/answer", _auth("person"), {"answer": "a"}).status_code == 404
    assert _count(env) == 1
    done = _post(client, ans, _auth("person"), {"answer": "a"}, "y")
    assert done.status_code == 201
    payload = json.loads(
        env.query("SELECT payload_json FROM events WHERE cursor=?", done.json()["cursor"])[0][
            "payload_json"
        ]
    )
    assert payload["answer"] == "a" and len(payload["answer_sha256"]) == 64
    assert "never a grant" in done.json()["boundary"]
    assert _post(client, ans, _auth("person"), {"answer": "b"}, "z").status_code == 409
    assert _count(env) == 2
    assert client.get(q, headers=_agent("pauser")).json()["questions"][0]["answered"] is True
    signals = _signals(client, base, _agent("pauser"))
    assert [(a["question_id"], a["answer"]) for a in signals["answers"]] == [("q1", "a")]
    assert signals["head"] >= done.json()["cursor"]
    assert set(signals) == {"run_id", "stop", "kill", "answers", "head", "boundary"}
    assert _signals(client, base, _agent("pauser"), "run-2")["answers"] == []


def test_invalid_ids_and_agent_without_scope(world):
    env, client, base = world
    assert (
        _post(
            client, f"{base}/agent-runs/bad%20id/stop", _auth("person"), {"reason": "r"}
        ).status_code
        == 422
    )
    bad = {"question_id": "a b", "question": "q"}
    assert _post(client, f"{base}/agent-runs/r/questions", _auth("person"), bad).status_code == 422
    assert (
        client.get(f"{base}/agent-runs/bad%20id/signals", headers=_auth("person")).status_code
        == 422
    )
    assert client.get(f"{base}/agent-runs/r/signals", headers=_agent("plain")).status_code == 403
    assert _count(env) == 0
