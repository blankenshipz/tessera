"""Writing an agent memory record and asking the owner a question read the project's host bindings
before the write lock; the write transaction still decides. Synthetic state, no network."""
# ruff: noqa: F401, F811

from __future__ import annotations

import pytest
from owner_inbox_world import AGENT, InboxWorld
from test_agent_talk_api import _fill, _walks, watched

from tessera_control.agent_talk import AgentTalkStore
from tessera_control.store import Conflict, Forbidden, NotFound, StoreError

DEST = {"X-Agent-Destination": "planner.local"}
STATUS = {Forbidden: 403, NotFound: 404, Conflict: 409}


class LockWorld(InboxWorld):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.env.agent(["loop:pause"], "second")
        self.env.agent(["campaign:read"], "unscoped")
        self.store = self.app.state.agent_memory_records
        self.used = 0

    def sender(self, who):
        return {**self.bearer(who), **({} if who == "person" else DEST)}

    def bind(self, who):
        """The owner binds the agent to a principal, or releases it (None)."""
        host = None if who is None else self.env.agent(name=who)["id"]
        body = {"host_principal_id": host, "reason": "rotate the host"}
        self.post(f"{self.base}/agents/{AGENT}/host", body)

    def reports(self, who):
        body = {"status": {"state": "idle", "open_runs": []}}
        self.post(f"{self.base}/agents/{AGENT}/reports", body, headers=self.sender(who))

    def write(self, path, who="host", key=None, *, project=None, text="Some text.", headers=None):
        """One write that names the agent: its status and body."""
        if key is None:
            self.used += 1
            key = f"write-{self.used}"
        project = project or self.project
        if path == "by_key":  # The key/value wrapper has no route.
            principal = self.env.human(who) if who == "person" else self.env.agent(name=who)
            try:
                return 201, self.store.write_memory(
                    principal, project, key, key="next", value=text, agent=AGENT
                )
            except StoreError as error:
                return STATUS[type(error)], str(error)
        if path == "record":
            url = f"/projects/{project}/memory-records"
            body = {"kind": "fact", "title": "t", "body": text, "author_agent": AGENT}
        else:
            url = f"/projects/{project}/owner-decision-requests"
            body = {
                "subject_kind": "note", "subject_id": "one", "subject_digest": "digest-one",
                "title": "one", "question": text, "risk": "low", "agent": AGENT,
            }  # fmt: skip
        answer = self.call("POST", url, body, headers=headers or self.sender(who), key=key)
        return answer.status_code, answer.json()

    def written(self):
        """What the three writes leave behind."""
        tables = ("agent_memory_records", "agent_memory_revisions", "owner_decision_requests")
        found = [self.env.query(f"SELECT count(*) FROM {table}")[0][0] for table in tables]
        return [*found, self.head()]


@pytest.fixture
def world(tmp_path):
    return LockWorld(tmp_path)


every_path = pytest.mark.parametrize("path", ["record", "by_key", "question"])


def _without_first_read(monkeypatch):
    monkeypatch.setattr(AgentTalkStore, "_read_ahead", lambda *_: None)


@every_path
def test_a_write_does_not_walk_the_project_under_the_write_lock(world, watched, path):
    world.bind("host")
    world.write(path)  # The key/value write below changes a record that exists.

    def measure():
        watched.runs.clear()
        status, body = world.write(path)
        assert status == 201, body
        writes, others = watched.report_runs()
        (write,) = [run for run in writes if _walks(run)]
        for walk in _walks(write):
            assert "INDEXED BY events_by_project_cursor" in walk and "AND cursor>" in walk
            assert "project_id=" in walk and "org_id=" in walk
        (first,) = [run for run in others if _walks(run)]
        (full,) = _walks(first)
        assert "cursor>" not in full
        # The first read ended before the write transaction began.
        assert watched.runs.index(first) < watched.runs.index(write)
        return write["steps"], first["steps"]

    before = measure()
    count = 5_000
    _fill(world.env, count)
    locked, ahead = measure()
    assert ahead > before[1] + count
    assert locked < before[0] + 500


def test_a_new_key_value_record_does_not_walk_the_project_under_the_write_lock(world, watched):
    world.bind("host")
    host = world.env.agent(name="host")

    def create(name):
        watched.runs.clear()
        answer = world.store.write_memory(
            host, world.project, name, key=name, value="v", agent=AGENT
        )
        assert answer["version"] == 1
        (write,) = [run for run in watched.report_runs()[0] if _walks(run)]
        assert all("AND cursor>" in walk for walk in _walks(write))
        return write["steps"]

    before = create("one")
    _fill(world.env, 5_000)
    assert create("two") < before + 500


@every_path
def test_a_binding_made_after_the_first_read_decides(world, watched, path):
    def after(change, who):
        """Status of a write during which ``change`` commits, once its first read is done."""
        done = []
        watched.between = lambda: done.append(change())
        status, _ = world.write(path, who)
        assert len(done) == 1
        return status

    world.bind("host")
    assert after(lambda: world.bind("second"), "host") == 403
    assert after(lambda: world.bind("host"), "host") == 201
    assert after(lambda: world.bind("second"), "second") == 201

    # Released, nobody holds the name: memory is open to any host, a question needs the holder.
    unheld = 403 if path == "question" else 201
    assert after(lambda: world.bind(None), "second") == unheld
    assert after(lambda: world.reports("host"), "second") == 403
    assert world.write(path, "host")[0] == 201

    def release_and_report():
        world.bind(None)
        world.reports("second")

    assert after(release_and_report, "host") == 403
    assert world.write(path, "second")[0] == 201


@every_path
@pytest.mark.parametrize("first_read", [True, False])
def test_a_pause_or_kill_after_the_first_read_changes_nothing(
    world, watched, monkeypatch, path, first_read
):
    world.bind("host")
    if not first_read:
        _without_first_read(monkeypatch)
    for url in (f"/agents/{AGENT}/pause", "/agent-loop/kill"):

        def stop(url=url):
            world.post(world.base + url, {"reason": "stop"})

        if first_read:
            watched.between = stop
        else:
            stop()
        assert world.write(path, "host")[0] == 201
        assert watched.between is None
        assert world.write(path, "second")[0] == 403


@every_path
def test_refusals_are_the_same_as_without_the_first_read(world, monkeypatch, path):
    world.env._other_org_owner()
    world.bind("host")
    assert world.write(path, key="used")[0] == 201
    start = world.written()

    def answers():
        found = [
            world.write(path, "second", "denied"),
            world.write(path, "unscoped", "denied"),
            world.write(path, "host", "denied", project="project_unknown"),
            world.write(path, "host", "denied", project="project_other_org"),
            world.write(path, "person", "denied", project="project_other_org"),
            # The same key with another request is a conflict.
            world.write(path, "host", "used", text="Other text."),
        ]
        if path != "by_key":
            for headers in (world.bearer("host"), world.sender("nobody")):
                found.append(world.write(path, key="denied", headers=headers))
        return found

    shown = answers()
    assert [status for status, _ in shown[:2]] == [403, 403]
    assert all(status in (403, 404) for status, _ in shown[2:5])
    assert shown[5][0] == 409
    assert all(status in (401, 403) for status, _ in shown[6:])
    _without_first_read(monkeypatch)
    assert answers() == shown
    assert world.written() == start


@every_path
def test_a_replay_answers_as_without_the_first_read(world, watched, monkeypatch, path):
    world.bind("host")
    first = world.write(path, key="again")
    assert first[0] == 201
    start = world.written()
    watched.runs.clear()
    assert world.write(path, key="again") == first
    # A replay only authorizes the caller: it does not look the holder up.
    assert not any(_walks(run) for run in watched.report_runs()[0])
    assert world.written() == start
    # So it is answered also when the host changes during it, or changed before it.
    watched.between = lambda: world.bind("second")
    assert world.write(path, key="again") == first
    assert watched.between is None
    assert world.write(path, key="again") == first
    refused = world.write(path, key="new")
    assert refused[0] == 403
    _without_first_read(monkeypatch)
    assert world.write(path, key="again") == first
    assert world.write(path, key="new") == refused


@every_path
@pytest.mark.parametrize(
    "change", ["edited", "failed", "other_actor", "other_org", "other_project"]
)
def test_a_first_read_that_does_not_hold_is_read_again_in_full(
    world, watched, monkeypatch, path, change
):
    world.bind("host")
    second = world.env.agent(name="second")["id"]
    expected = {"host": 201, "second": 403}
    if change == "edited":  # Nothing in the product edits an event; it must be noticed anyway.
        expected = {"host": 403, "second": 201}
        watched.between = lambda: world.env.execute(
            "UPDATE events SET payload_json=json_set(payload_json,'$.host_principal_id',?) "
            "WHERE event_type='agent.host_bound'",
            second,
        )
    else:
        read = AgentTalkStore._read_ahead

        def altered(self, principal, project_id):
            found = read(self, principal, project_id)
            if change == "failed":
                return None
            org, actor, project = found["reader"]
            reader = {
                "other_actor": (org, "principal_other", project),
                "other_org": ("org_b", actor, project),
                "other_project": (org, actor, "project_b"),
            }[change]
            return {**found, "reader": reader, "events": {}}

        monkeypatch.setattr(AgentTalkStore, "_read_ahead", altered)
    watched.runs.clear()
    assert world.write(path, "host")[0] == expected["host"]
    (write,) = [run for run in watched.report_runs()[0] if _walks(run)]
    assert not any("cursor>" in sql for sql in _walks(write))
    assert world.write(path, "second")[0] == expected["second"]


def test_only_an_agent_that_names_an_agent_reads_first(world, monkeypatch):
    world.bind("host")
    made = world.write("record")[1]
    reads = []
    read = AgentTalkStore._read_ahead

    def counted(self, principal, project_id):
        reads.append(principal["id"])
        return read(self, principal, project_id)

    monkeypatch.setattr(AgentTalkStore, "_read_ahead", counted)
    records = f"{world.base}/memory-records"
    host = world.sender("host")
    # The owner, a write without an agent's name, and a change of a record: no holder is needed.
    for path in ("record", "by_key", "question"):
        assert world.write(path, "person")[0] == 201
    world.post(records, {"kind": "fact", "title": "t", "body": "b"}, headers=host)
    change = {"memory_id": made["memory_id"], "expected_revision": 1, "body": "Changed."}
    world.post(records, change, headers=host)
    world.request(headers=host)
    assert reads == []
    for path in ("record", "by_key", "question"):
        assert world.write(path)[0] == 201
    assert reads == [world.env.agent(name="host")["id"]] * 3


def test_the_first_read_is_not_kept_on_the_store(world):
    world.bind("host")
    stores = (world.store, world.app.state.agent_talk)
    before = [dict(vars(store)) for store in stores]
    for path in ("record", "by_key", "question"):
        assert world.write(path)[0] == 201
    assert [vars(store) for store in stores] == before
