"""The agent status lookups answer as the single queries they replaced, and by index seeks."""

from __future__ import annotations

import json
import random
from functools import partial

import pytest
from campaign_fixture import Env

from tessera_control.agent_loop_control import CLEAR_EVENT, KILL_EVENT
from tessera_control.agent_talk import (
    CONTROL_EVENTS,
    HOST_EVENT,
    LIST_CAP,
    MESSAGE_EVENT,
    PAUSE_EVENT,
    REPORT_EVENT,
    RESUME_EVENT,
    AgentTalkStore,
)
from tessera_control.store import _connect

AGENTS = ("chem", "physics")
ADDRESSED = (MESSAGE_EVENT, HOST_EVENT, *CONTROL_EVENTS)
INBOX = (MESSAGE_EVENT, *CONTROL_EVENTS)
PROJECT_WALK = "SEARCH events USING INDEX events_by_project_cursor (project_id=?)"
BY_CURSOR = "SEARCH events USING INTEGER PRIMARY KEY (rowid=?)"
OF_AGENT = "AND json_extract(payload_json,'$.agent')=? "


class Recorder:
    """A connection that keeps each statement with its bound values, as SQLite planned it."""

    def __init__(self, db):
        self.db, self.seen = db, []

    def execute(self, sql, args=()):
        self.seen.append((sql, args))
        return self.db.execute(sql, args)

    def plans(self):
        """The plan of each recorded statement; none may scan the whole table."""
        plans = [
            [row[3] for row in self.db.execute("EXPLAIN QUERY PLAN " + sql, args)]
            for sql, args in self.seen
        ]
        for plan in plans:
            # A virtual table here is ``json_each`` over one event's own payload.
            assert not any(s.startswith("SCAN") and "VIRTUAL TABLE" not in s for s in plan)
        return plans

    def walks(self):
        """How many of the statements walk the project's events."""
        return self.plans().count([PROJECT_WALK])


class History:
    """Synthetic events in two organizations, two projects and two agents of one database."""

    def __init__(self, env):
        self.talk = AgentTalkStore(env.state)
        self.db = _connect(env.state / "tessera.sqlite3")
        self.db.execute("BEGIN")
        self.db.execute("PRAGMA defer_foreign_keys=ON")
        project = env.project["id"]
        (org,) = self.db.execute("SELECT org_id FROM projects WHERE id=?", (project,)).fetchone()
        self.home = (org, project)
        self.projects = [(o, p) for o in (org, "org_b") for p in (project, "other")]

    def add(self, scope, event_type, agent="chem", *, host=None, by="someone", cursor=None):
        name = "null" if agent is None else f'"{agent}"'
        bound = "null" if host is None else f'"{host}"'
        payload = f'{{"agent":{name},"host_principal_id":{bound},"has_status":1,"status":{{}}}}'
        return self.db.execute(
            "INSERT INTO events(cursor, org_id, project_id, event_type, resource_revision, "
            "actor_principal_id, created_at, payload_json) VALUES (?,?,?,?,1,?,'now',?)",
            (cursor, *scope, event_type, by, payload),
        ).lastrowid

    # The queries before the change.
    def newest(self, scope, types, agent=None):
        return self.db.execute(
            "SELECT * FROM events WHERE org_id=? AND project_id=? "
            f"AND event_type IN ({','.join('?' * len(types))}) {OF_AGENT if agent else ''}"
            "ORDER BY cursor DESC LIMIT 1",
            (*scope, *types, *([agent] if agent else [])),
        ).fetchone()

    def events(self, scope, agent, types, after, order):
        return self.db.execute(
            "SELECT cursor, created_at, actor_principal_id, event_type, payload_json FROM events "
            f"WHERE org_id=? AND project_id=? AND event_type IN ({','.join('?' * len(types))}) "
            f"{OF_AGENT}AND cursor>? ORDER BY cursor {order} LIMIT ?",
            (*scope, *types, agent, after, LIST_CAP),
        ).fetchall()

    def names(self, scope):
        rows = self.db.execute(
            "SELECT DISTINCT json_extract(payload_json,'$.agent') FROM events "
            "WHERE org_id=? AND project_id=? AND event_type IN (?,?,?,?,?,?) ORDER BY 1 LIMIT ?",
            (*scope, REPORT_EVENT, *ADDRESSED, LIST_CAP),
        )
        return [row[0] for row in rows if isinstance(row[0], str)]

    def listed(self, scope, monkeypatch, connection=None):
        """The names ``list_agents`` summarises, read on this open transaction."""
        monkeypatch.setattr(
            self.talk,
            "_reader",
            lambda _p, _id, _g, read: read(connection or self.db, {"org_id": scope[0]}),
        )
        monkeypatch.setattr(self.talk, "_summary", lambda _c, _a, _p, name, _k: name)
        return self.talk.list_agents(None, scope[1])["agents"]

    def check(self, scope):
        """Each lookup by itself, and all of them from one shared read."""
        at = (self.db, {"org_id": scope[0]}, scope[1])
        self.check_flags(scope, at, None)
        self.check_flags(scope, at, self.talk._project_events(*at))

    def check_flags(self, scope, at, known):
        talk = self.talk
        kill = self.newest(scope, (KILL_EVENT, CLEAR_EVENT))
        assert talk._killed(*at, known) is (kill is not None and kill["event_type"] == KILL_EVENT)
        for agent in AGENTS:
            pause = self.newest(scope, (PAUSE_EVENT, RESUME_EVENT), agent)
            paused = pause is not None and pause["event_type"] == PAUSE_EVENT
            assert talk._paused(*at, agent, known) is paused
            control = self.newest(scope, CONTROL_EVENTS, agent)
            shown = talk._last_control(*at, agent, known)
            assert (shown and shown["cursor"]) == (control and control["cursor"])
            bound = self.newest(scope, (HOST_EVENT,), agent)
            shown = talk._binding(*at, agent, known)
            assert (shown and shown["cursor"]) == (bound and bound["cursor"])

    def check_events(self, scope, afters):
        at = (self.db, {"org_id": scope[0]}, scope[1])
        known = self.talk._project_events(*at)
        for agent in AGENTS:
            for types in (INBOX, ADDRESSED, (MESSAGE_EVENT,), (REPORT_EVENT,)):
                for after in afters:
                    for order in ("ASC", "DESC"):
                        old = self.events(scope, agent, types, after, order)
                        for shared in (None, known):
                            rows = self.talk._agent_events(
                                *at, agent, types, after=after, order=order, known=shared
                            )
                            assert [tuple(r) for r in rows] == [tuple(r) for r in old]


@pytest.fixture
def history(tmp_path):
    made = History(Env(tmp_path))
    yield made
    made.db.rollback()
    made.db.close()


def test_every_lookup_answers_as_the_query_it_replaced(history, monkeypatch):
    for scope in history.projects:
        history.check(scope)
        history.check_events(scope, (0,))
        assert history.listed(scope, monkeypatch) == []
    rng = random.Random(7)
    types = (*ADDRESSED, REPORT_EVENT, KILL_EVENT, CLEAR_EVENT, "task.created")
    cursors = []
    for n in range(240):
        cursors.append(
            history.add(
                rng.choice(history.projects),
                rng.choice(types),
                rng.choice(AGENTS),
                host=rng.choice((None, "host-1", "host-2")),
            )
        )
        for scope in history.projects:
            history.check(scope)
        if n % 40 == 39:
            for scope in history.projects:
                history.check_events(scope, (-1, 0, *cursors[-3:], rng.choice(cursors)))
                assert history.listed(scope, monkeypatch) == history.names(scope)


def test_the_flags_follow_each_cycle_and_stay_in_their_own_scope(history):
    talk, home = history.talk, history.home
    at = (history.db, {"org_id": home[0]}, home[1])

    def flags(agent="chem"):
        return talk._paused(*at, agent), talk._killed(*at)

    assert flags() == (False, False)
    for event_type, expected in (
        (RESUME_EVENT, (False, False)),
        (PAUSE_EVENT, (True, False)),
        (PAUSE_EVENT, (True, False)),
        ("agent.stop_requested", (True, False)),  # A stop does not change the pause flag.
        (KILL_EVENT, (True, True)),
        (RESUME_EVENT, (False, True)),
        (PAUSE_EVENT, (True, True)),
        (CLEAR_EVENT, (True, False)),
        (KILL_EVENT, (True, True)),
    ):
        history.add(home, event_type)
        assert flags() == expected
    assert flags("physics") == (False, True)  # The kill is the project's, the pause is not.
    for scope in history.projects:
        if scope != home:
            history.add(scope, RESUME_EVENT)
            history.add(scope, CLEAR_EVENT)
    assert flags() == (True, True)


def test_the_holder_follows_binding_release_and_the_first_report_after_it(history):
    home = history.home
    at = (history.db, {"org_id": home[0]}, home[1], "chem")

    def holder():
        return history.talk._holder(*at)

    assert (history.talk._binding(*at), holder()) == (None, None)
    history.add(home, REPORT_EVENT, by="first")
    history.add(home, REPORT_EVENT, by="second")
    assert holder() == "first"
    for host in ("host-1", "host-2"):
        history.add(home, HOST_EVENT, host=host)
        history.add(home, HOST_EVENT, "physics", host="another")
        assert holder() == host
    released = history.add(home, HOST_EVENT)
    assert history.talk._binding(*at)["cursor"] == released
    assert holder() is None
    history.add(home, REPORT_EVENT, by="second")
    assert holder() == "second"


def test_a_cursor_that_is_not_positive_is_still_found(history):
    home = history.home
    history.add(home, PAUSE_EVENT, cursor=-(2**63))
    history.add(home, KILL_EVENT, cursor=-5)
    history.add(home, HOST_EVENT, host="host-1", cursor=0)
    history.check(home)
    at = (history.db, {"org_id": home[0]}, home[1])
    assert history.talk._paused(*at, "chem") and history.talk._killed(*at)
    assert history.talk._binding(*at, "chem")["cursor"] == 0
    history.add(home, RESUME_EVENT, cursor=-4)
    history.add(home, CLEAR_EVENT, cursor=-3)
    history.check(home)
    assert not history.talk._paused(*at, "chem") and not history.talk._killed(*at)


def test_the_cap_cuts_the_merged_types_where_the_single_query_did(history):
    cursors = []
    for n in range(LIST_CAP + 30):
        cursors.append(history.add(history.home, INBOX[n % len(INBOX)]))
    for _ in range(LIST_CAP + 5):
        cursors.append(history.add(history.home, MESSAGE_EVENT))
    history.check_events(history.home, (0, cursors[0], cursors[29], cursors[30], cursors[-1]))


def test_the_agent_names_keep_their_order_and_cap(history, monkeypatch):
    history.add(history.home, REPORT_EVENT, None)  # Never written; it took a place before too.
    for n in range(LIST_CAP + 10):
        history.add(history.home, (REPORT_EVENT, *ADDRESSED)[n % 6], f"agent-{n * 7 % 211}")
    names = history.listed(history.home, monkeypatch)
    assert names == history.names(history.home)
    assert len(names) == LIST_CAP - 1


def test_the_lookups_seek_by_index(history, monkeypatch):
    home = history.home
    for event_type in (*ADDRESSED, REPORT_EVENT, KILL_EVENT, CLEAR_EVENT):
        history.add(home, event_type)

    def plans(call, *args, **options):
        recorder = Recorder(history.db)
        call(recorder, {"org_id": home[0]}, home[1], *args, **options)
        return recorder.plans()

    talk = history.talk
    walk, payload = [PROJECT_WALK], [BY_CURSOR]
    by_agent = "SEARCH events USING INDEX events_agent_reports_by_agent "
    after = "(org_id=? AND project_id=? AND <expr>=? AND cursor>?)"
    # One walk over the project's events, however many types are asked for.
    assert plans(talk._binding, "chem") == [walk, payload]
    assert plans(talk._paused, "chem") == [walk]
    assert plans(talk._killed) == [walk]
    assert plans(talk._last_control, "chem") == [walk]
    assert plans(talk._agent_events, "chem", INBOX) == [walk, payload]
    assert plans(talk._agent_events, "chem", ADDRESSED) == [walk, payload]
    assert plans(talk._agent_events, "chem", (REPORT_EVENT,)) == [[by_agent + after]]
    assert plans(talk._latest_report, "chem") == [
        [by_agent + "(org_id=? AND project_id=? AND <expr>=?)"]
    ]
    # The name was released, so its holder is the first report after that.
    assert plans(talk._holder, "chem") == [walk, payload, [by_agent + after]]

    recorder = Recorder(history.db)
    assert history.listed(home, monkeypatch, recorder) == ["chem"]
    others, (reports, *rest) = recorder.plans()
    assert others == walk
    # Each index of the reports starts with the same scope; SQLite versions differ in their pick.
    assert reports.startswith("SEARCH events USING INDEX events_agent_reports_by_")
    assert reports.endswith(" (org_id=? AND project_id=?)")
    assert not any(step.startswith("SEARCH") for step in rest)


def test_the_inbox_answers_and_the_proposals_seek_by_index(history, monkeypatch):
    org, project = history.home
    recorder = Recorder(history.db)
    actor = {"org_id": org, "id": "someone"}
    monkeypatch.setattr(history.talk, "_reader", lambda _p, _id, _g, read: read(recorder, actor))
    history.talk.proposals(None, project)
    assert recorder.plans() == [["SEARCH events USING INDEX events_by_type_cursor (event_type=?)"]]

    recorder.seen.clear()
    history.talk.inbox(None, project, "chem")
    (plan,) = [
        plan
        for (sql, _), plan in zip(recorder.seen, recorder.plans(), strict=True)
        if "FROM events a " in sql
    ]
    assert [step for step in plan if step.startswith("SEARCH")] == [
        "SEARCH a USING INDEX events_by_type_cursor (event_type=? AND cursor>?)",
        "SEARCH q USING INDEX events_by_type_cursor (event_type=?)",
        "SEARCH r USING INDEX events_agent_reports_by_host "
        "(org_id=? AND project_id=? AND actor_principal_id=? AND <expr>=?)",
    ]


def test_a_whole_status_read_never_seeks_by_type_alone(history):
    for event_type in (*ADDRESSED, REPORT_EVENT, KILL_EVENT):
        history.add(history.home, event_type)
    recorder = Recorder(history.db)
    org, project = history.home
    shown = history.talk._summary(recorder, {"org_id": org}, project, "chem")
    assert (shown["paused"], shown["killed"]) == (False, True)
    plans = recorder.plans()
    assert (len(plans), recorder.walks()) == (3, 1)  # The report, the walk, the binding.
    # The type index spans every organization.
    assert not any("events_by_type_cursor" in step for plan in plans for step in plan)


def test_a_lookup_without_a_match_never_reads_another_organization(history, monkeypatch):
    talk, db, home = history.talk, history.db, history.home
    foreign = ("org_b", "other")
    for _ in range(20):
        history.add(home, "task.created")
    at = ({"org_id": home[0]}, home[1])
    lookups = {
        "binding": (lambda c: talk._binding(c, *at, "chem"), None),
        "paused": (lambda c: talk._paused(c, *at, "chem"), False),
        "last_control": (lambda c: talk._last_control(c, *at, "chem"), None),
        "killed": (lambda c: talk._killed(c, *at), False),
        "events": (lambda c: talk._agent_events(c, *at, "chem", ADDRESSED), []),
        "newest_events": (
            lambda c: talk._agent_events(c, *at, "chem", ADDRESSED, order="DESC"),
            [],
        ),
        "list": (lambda c: history.listed(home, monkeypatch, c), []),
    }

    def steps(read):
        """The virtual machine steps SQLite takes for a read."""
        taken = 0

        def count():
            nonlocal taken
            taken += 1
            return 0

        db.set_progress_handler(count, 1)
        try:
            read()
        finally:
            db.set_progress_handler(None, 0)
        return taken

    statements = {}
    for name, (lookup, nothing) in lookups.items():
        recorder = Recorder(db)
        assert lookup(recorder) == nothing
        plans = recorder.plans()
        assert recorder.walks() == 1, name
        assert not any("events_by_type_cursor" in step for plan in plans for step in plan), name
        # The names of reports, by the reports' own index, are the only other statement.
        statements[name] = [seen for seen in recorder.seen if "events_by_project_cursor" in seen[0]]
        assert len(plans) - len(statements[name]) == (name == "list"), name

    def by_type(name):
        """The same statements, when they seek by the event type instead."""
        for sql, args in statements[name]:
            sql = sql.replace("events_by_project_cursor", "events_by_type_cursor")
            assert db.execute(sql, args).fetchall() == []

    def measured():
        return {
            name: (steps(partial(lookup, db)), steps(partial(by_type, name)))
            for name, (lookup, _) in lookups.items()
        }

    before = measured()
    types = (*ADDRESSED, KILL_EVENT, CLEAR_EVENT)
    count = 21_000
    db.executemany(
        "INSERT INTO events(org_id, project_id, event_type, resource_revision, "
        "actor_principal_id, created_at, payload_json) VALUES (?,?,?,1,'someone','now',?)",
        ((*foreign, types[n % len(types)], '{"agent":"chem"}') for n in range(count)),
    )
    after = measured()
    for name, (lookup, nothing) in lookups.items():
        assert after[name][0] <= before[name][0] + 50, name
        # The measure does see the other organization's events: by type they are all read.
        assert after[name][1] > before[name][1] + count // len(types), name
        assert lookup(db) == nothing
    history.check(home)
    history.check(foreign)
    assert history.listed(foreign, monkeypatch) == ["chem"]


def test_a_request_walks_the_project_once_however_many_agents_it_has(history, monkeypatch):
    home, db, talk = history.home, history.db, history.talk
    actor = {"org_id": home[0], "id": "host-1", "role": "agent"}
    monkeypatch.setattr(talk, "_authorize", lambda *_: None)
    monkeypatch.setattr(talk, "_owner_only", lambda *_: None)

    def read(connection):
        def reader(_principal, _project, guard, answer):
            guard(connection, actor)
            return answer(connection, actor)

        return reader

    requests = {
        "summary": lambda c: talk._summary(c, actor, home[1], "agent-0"),
        "holder": lambda c: talk._holder(c, actor, home[1], "agent-0"),
        "host": lambda c: talk._host(c, actor, home[1], "agent-0", first_ok=True),
        "status": lambda c: talk.status(None, home[1], "agent-0"),
        "inbox": lambda c: talk.inbox(None, home[1], "agent-0"),
        "list": lambda c: talk.list_agents(None, home[1]),
    }

    def measured():
        """Per request: walks over the project, and the steps SQLite takes."""
        found = {}
        for name, request in requests.items():
            recorder, steps = Recorder(db), [0]
            monkeypatch.setattr(talk, "_reader", read(recorder))

            def count(steps=steps):
                steps[0] += 1
                return 0

            db.set_progress_handler(count, 1)
            try:
                request(recorder)
            finally:
                db.set_progress_handler(None, 0)
            assert not any("events_by_type_cursor" in s for p in recorder.plans()[:3] for s in p)
            found[name] = (recorder.walks(), steps[0])
        return found

    def add_agents(numbers):
        for n in numbers:
            history.add(home, HOST_EVENT, f"agent-{n}", host="host-1")
            history.add(home, REPORT_EVENT, f"agent-{n}", by="host-1")
            history.add(home, MESSAGE_EVENT, f"agent-{n}")

    add_agents(range(2))
    db.execute("UPDATE events SET payload_json=json_set(payload_json,'$.text','hi')")
    few = measured()
    add_agents(range(2, 20))
    db.execute("UPDATE events SET payload_json=json_set(payload_json,'$.text','hi')")
    many = measured()
    assert len(talk.list_agents(None, home[1])["agents"]) == 20
    for found in (few, many):
        assert {name: walks for name, (walks, _) in found.items()} == dict.fromkeys(requests, 1)

    count = 5_000
    db.executemany(
        "INSERT INTO events(org_id, project_id, event_type, resource_revision, "
        "actor_principal_id, created_at, payload_json) "
        "VALUES (?,?,'task.created',1,'someone','now','{}')",
        (home for _ in range(count)),
    )
    # A walk takes at least one step per event, so a second one would show here.
    one_walk = measured()
    base = one_walk["holder"][1] - many["holder"][1]
    assert base > count
    for name, (walks, steps) in one_walk.items():
        assert walks == 1, name
        assert steps - many[name][1] < 1.5 * base, name


def test_a_read_after_a_write_in_the_same_transaction_sees_it(history):
    home, talk = history.home, history.talk
    at = (history.db, {"org_id": home[0]}, home[1], "chem")

    def shown():
        summary = talk._summary(*at)
        return summary["paused"], summary["killed"], summary["messages_not_yet_read"]

    assert shown() == (False, False, 0)
    history.add(home, PAUSE_EVENT)
    assert shown() == (True, False, 0)
    history.add(home, MESSAGE_EVENT)
    history.db.execute("SAVEPOINT undone")
    history.add(home, KILL_EVENT)
    history.add(home, RESUME_EVENT)
    assert shown() == (False, True, 1)
    # Undoing a write does not lower the connection's count of changes.
    history.db.execute("ROLLBACK TO undone")
    assert shown() == (True, False, 1)


def test_an_agent_value_that_is_not_a_plain_name_matches_as_in_sqlite(history, monkeypatch):
    home, values = (
        history.home,
        ("5", 5, 5.0, 1, True, False, None, "true", {"a": 1}, [1], "é", "Z"),
    )
    payloads = [{"agent": value} for value in values] + [{}, [], "chem", 7]
    for event_type in (*ADDRESSED, REPORT_EVENT):
        for payload in payloads:
            history.db.execute(
                "INSERT INTO events(org_id, project_id, event_type, resource_revision, "
                "actor_principal_id, created_at, payload_json) VALUES (?,?,?,1,'x','now',?)",
                (*home, event_type, json.dumps(payload)),
            )
    at = (history.db, {"org_id": home[0]}, home[1])
    for agent in ("5", "5.0", "1", "true", "null", "chem", '{"a":1}', "[1]", "é", "Z", "z"):
        for types in (ADDRESSED, (REPORT_EVENT, *INBOX)):
            rows = history.talk._agent_events(*at, agent, types)
            old = history.events(home, agent, types, 0, "ASC")
            assert [tuple(r) for r in rows] == [tuple(r) for r in old]
        newest = history.newest(home, CONTROL_EVENTS, agent)
        shown = history.talk._last_control(*at, agent)
        assert (shown and shown["cursor"]) == (newest and newest["cursor"])
    # With these values under the cap too: null and the numbers take places before the names.
    assert history.listed(home, monkeypatch) == history.names(home)
    for n in range(LIST_CAP):
        history.add(home, (REPORT_EVENT, *ADDRESSED)[n % 6], f"agent-{n:03}")
    names = history.listed(home, monkeypatch)
    assert names == history.names(home)
    assert len(names) == LIST_CAP - 4  # null, 0, 1 and 5
