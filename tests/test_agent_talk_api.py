"""The owner's talk surface for live agents (ADR 0256): owner-only routes, the host channel."""

from __future__ import annotations

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient

from tessera_control.agent_talk import CONTROL_EVENTS, AgentTalkStore
from tessera_control.api import create_app
from tessera_control.store import _connect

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


def test_the_owner_sees_which_control_came_last_and_a_replay_does_not_move_it(world):
    _, client, base = world
    assert _report(client, base).status_code == 201
    url = f"{base}/agents/{AGENT}"

    def ask(verb, key):
        answer = _post(client, f"{url}/{verb}", _auth("person"), {"reason": "rest"}, key)
        assert answer.status_code == 201, answer.text
        return answer.json()["cursor"]

    def last():
        one = client.get(url, headers=_auth("person")).json()
        many = client.get(f"{base}/agents", headers=_auth("person")).json()["agents"][0]
        assert many["last_control"] == one["last_control"]
        return one["last_control"], one["paused"]

    assert last() == (None, False)
    paused = ask("pause", "p1")
    control, held = last()
    assert (control["cursor"], control["kind"], held) == (paused, "paused", True)
    resumed = ask("resume", "r1")
    assert ask("pause", "p1") == paused  # the first answer again: nothing is paused
    control, held = last()
    assert (control["cursor"], control["kind"], held) == (resumed, "resumed", False)
    ask("stop", "s1")
    assert last()[0]["kind"] == "stop_requested"


def test_the_last_control_is_the_newest_of_its_own_agent_and_project_and_is_found_by_seeks(world):
    env, _, _ = world
    project = env.project["id"]
    db = _connect(env.state / "tessera.sqlite3")
    db.execute("BEGIN")  # Rolled back below.
    db.execute("PRAGMA defer_foreign_keys=ON")
    (org,) = db.execute("SELECT org_id FROM projects WHERE id=?", (project,)).fetchone()
    scopes = [
        (o, p, a) for o in (org, "org_b") for p in (project, "other") for a in (AGENT, "physics")
    ]

    def add(scope, event_type):
        db.execute(
            "INSERT INTO events(org_id, project_id, event_type, resource_revision, "
            "actor_principal_id, created_at, payload_json) VALUES (?,?,?,1,'someone','now',?)",
            (*scope[:2], event_type, f'{{"agent":"{scope[2]}"}}'),
        )

    talk = AgentTalkStore(env.state)

    def last(scope):
        return talk._last_control(db, {"org_id": scope[0]}, *scope[1:])

    def expected(scope):
        """The single query this lookup replaced."""
        row = db.execute(
            "SELECT cursor, created_at, event_type FROM events WHERE org_id=? AND project_id=? "
            "AND event_type IN (?,?,?) AND json_extract(payload_json,'$.agent')=? "
            "ORDER BY cursor DESC LIMIT 1",
            (*scope[:2], *CONTROL_EVENTS, scope[2]),
        ).fetchone()
        kind = row and row["event_type"].split(".", 1)[1]
        return row and {"cursor": row["cursor"], "kind": kind, "recorded_at": row["created_at"]}

    assert last(scopes[0]) is None
    # Each type is the newest one in turn, and the newest control is often another scope's.
    for n in range(48):
        add(scopes[(n * 5) % len(scopes)], CONTROL_EVENTS[(n // 8 + n) % 3])
        add(scopes[0], "agent.reported")
        assert [last(scope) for scope in scopes] == [expected(scope) for scope in scopes]
    assert {last(scope)["kind"] for scope in scopes} == {"paused", "resumed", "stop_requested"}

    seen: list[str] = []
    db.set_trace_callback(seen.append)
    last(scopes[0])
    db.set_trace_callback(None)
    (statement,) = seen  # One walk for all three types.
    (step,) = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + statement)]
    assert step == "SEARCH events USING INDEX events_by_project_cursor (project_id=?)"
    db.rollback()
    db.close()


HOST_WALK = "json_extract(payload_json,'$.agent') AS agent FROM events INDEXED BY"


@pytest.fixture
def watched(monkeypatch):
    """What each connection of the agent store ran (statements and SQLite steps), and a hook
    that runs once between a report's first read and its write transaction."""
    from tessera_control import agent_loop_control, agent_talk, store

    class Watched:
        def __init__(self):
            self.runs, self.between = [], None

        def report_runs(self):
            """Statements and steps of the write transactions, and of the other connections."""
            writes = [run for run in self.runs if "BEGIN IMMEDIATE" in run["sql"]]
            return writes, [run for run in self.runs if run not in writes]

    watch = Watched()
    plain = store._connect

    def connect(path):
        db = plain(path)
        run = {"sql": [], "steps": 0}
        watch.runs.append(run)

        def step():
            run["steps"] += 1
            return 0

        db.set_trace_callback(run["sql"].append)
        db.set_progress_handler(step, 1)
        return db

    for module in (store, agent_talk, agent_loop_control):
        if hasattr(module, "_connect"):
            monkeypatch.setattr(module, "_connect", connect)
    read = AgentTalkStore._read_ahead

    def read_ahead(self, principal, project_id):
        found = read(self, principal, project_id)
        between, watch.between = watch.between, None
        if between is not None:
            between()
        return found

    monkeypatch.setattr(AgentTalkStore, "_read_ahead", read_ahead)
    return watch


def _fill(env, count):
    """Unrelated events in the project."""
    db = _connect(env.state / "tessera.sqlite3")
    db.execute("BEGIN")
    row = db.execute(
        "SELECT org_id, actor_principal_id FROM events WHERE project_id=? LIMIT 1",
        (env.project["id"],),
    ).fetchone()
    db.executemany(
        "INSERT INTO events(org_id, project_id, event_type, resource_revision, "
        "actor_principal_id, created_at, payload_json) VALUES (?,?,'task.created',1,?,'now','{}')",
        ((row[0], env.project["id"], row[1]) for _ in range(count)),
    )
    db.execute("COMMIT")
    db.close()


def _walks(run):
    return [sql for sql in run["sql"] if HOST_WALK in sql]


def test_a_report_does_not_walk_the_project_under_the_write_lock(world, watched):
    env, client, base = world
    assert _bind(client, base, env.agent(name="host")["id"], "b1").status_code == 201

    def measure(key, status=201):
        watched.runs.clear()
        assert _report(client, base, key=key).status_code == status
        (write,), others = watched.report_runs()
        (walk,) = _walks(write)
        assert "INDEXED BY events_by_project_cursor" in walk and "AND cursor>" in walk
        assert "project_id=" in walk and "org_id=" in walk
        (full,) = [sql for run in others for sql in _walks(run)]
        assert "cursor>" not in full
        return write["steps"], sum(run["steps"] for run in others)

    few = measure("h1")
    replayed = measure("h1")
    count = 5_000
    _fill(env, count)
    # The walk is seen where it belongs, and not under the lock; a replay is no different.
    for key, before in (("h2", few), ("h1", replayed)):
        locked, ahead = measure(key)
        assert ahead > before[1] + count
        assert locked < before[0] + 500


def test_a_binding_made_after_the_first_read_decides(world, watched):
    env, client, base = world
    host, squatter = env.agent(name="host")["id"], env.agent(name="squatter")["id"]
    assert _bind(client, base, host, "b1").status_code == 201

    def between(host_id, key):
        def bind():
            assert _bind(client, base, host_id, key).status_code == 201

        watched.between = bind

    between(squatter, "b2")
    assert _report(client, base, key="h1").status_code == 403
    between(host, "b3")
    assert _report(client, base, key="h2").status_code == 201
    assert _report(client, base, key="s1", who="squatter").status_code == 403
    between(None, "b4")  # Released: the next to report holds the name.
    assert _report(client, base, key="s2", who="squatter").status_code == 201
    assert _report(client, base, key="h3").status_code == 403


def test_a_replayed_report_still_checks_the_host(world, watched):
    env, client, base = world
    first = _report(client, base, key="h1")
    assert first.status_code == 201
    assert _report(client, base, key="h1").json() == first.json()
    squatter = env.agent(name="squatter")["id"]
    watched.between = lambda: _bind(client, base, squatter, "b1")
    assert _report(client, base, key="h1").status_code == 403  # Bound during the replay.
    assert _report(client, base, key="h1").status_code == 403
    assert len(env.query("SELECT 1 FROM events WHERE event_type='agent.reported'")) == 1


@pytest.mark.parametrize("change", ["update", "delete", "failed", "other_actor", "other_org"])
def test_a_first_read_that_does_not_hold_is_read_again_in_full(world, watched, monkeypatch, change):
    env, client, base = world
    host, squatter = env.agent(name="host")["id"], env.agent(name="squatter")["id"]
    assert _bind(client, base, host, "b1").status_code == 201
    expected = 201
    if change == "update":  # Nothing in the product edits an event; it must be noticed anyway.
        expected = 403
        watched.between = lambda: env.execute(
            "UPDATE events SET payload_json=json_set(payload_json,'$.host_principal_id',?) "
            "WHERE event_type='agent.host_bound'",
            squatter,
        )
    elif change == "delete":
        watched.between = lambda: env.execute(
            "DELETE FROM events WHERE event_type='agent.host_bound'"
        )
    else:
        read = AgentTalkStore._read_ahead

        def altered(self, principal, project_id):
            found = read(self, principal, project_id)
            if change == "failed":
                return None
            org, actor, project = found["reader"]
            other = ("org_b", actor) if change == "other_org" else (org, squatter)
            return {**found, "reader": (*other, project), "events": {}}

        monkeypatch.setattr(AgentTalkStore, "_read_ahead", altered)
    watched.runs.clear()
    assert _report(client, base, key="h1").status_code == expected
    (write,) = [run for run in watched.report_runs()[0] if _walks(run)]
    assert not any("cursor>" in sql for sql in _walks(write))


def test_a_first_read_that_raises_is_silent(world, monkeypatch):
    import sqlite3

    env, client, base = world

    def broken(*_):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(AgentTalkStore, "_log_state", broken)
    store = AgentTalkStore(env.state)
    assert store._read_ahead(env.agent(name="host"), env.project["id"]) is None
    assert _report(client, base).status_code == 201


def test_an_unauthorized_report_is_refused_as_without_the_first_read(world, monkeypatch):
    env, client, base = world
    env.agent(["campaign:read"], "unscoped")
    assert _report(client, base).status_code == 201
    url = f"/agents/{AGENT}/reports"
    body = {"status": {"state": "idle", "inbox_cursor": 0, "open_runs": []}}

    def answers():
        found = []
        for headers, at in (
            (_auth("person"), base),
            (_agent("squatter"), base),
            (_agent("unscoped"), base),
            (_auth("host"), base),  # Without its destination.
            (_agent("host"), "/projects/project_unknown"),
            (_auth("nobody"), base),
        ):
            answer = _post(client, at + url, headers, body, "denied")
            assert answer.status_code in (401, 403, 404), answer.text
            found.append((answer.status_code, answer.json()))
        # The same key with another body is a conflict, before the host is looked at.
        changed = _report(client, base, {"state": "running", "inbox_cursor": 0, "open_runs": []})
        found.append((changed.status_code, changed.json()))
        return found

    shown = answers()
    assert shown[-1][0] == 409
    monkeypatch.setattr(AgentTalkStore, "_read_ahead", lambda *_: None)
    assert answers() == shown
    assert len(env.query("SELECT 1 FROM events WHERE event_type='agent.reported'")) == 1
