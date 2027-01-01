"""How the owner inbox reads: request authors, its one snapshot, recorded lapses, and the body."""

from __future__ import annotations

import enum
import json
import sqlite3
from datetime import UTC, datetime

import pytest
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from owner_inbox_world import InboxWorld, ahead

from tessera_control import owner_inbox, owner_inbox_api

PAST = "2026-01-01T00:00:00Z"
COPY = (
    "INSERT INTO events (cursor, org_id, project_id, event_type, resource_revision, "
    "actor_principal_id, created_at, payload_json) SELECT ?, org_id, COALESCE(?, project_id), "
    "event_type, resource_revision, ?, created_at, payload_json FROM events "
    "WHERE event_type='owner_decision.requested' "
    "AND json_extract(payload_json,'$.request_id')=? ORDER BY cursor LIMIT 1"
)


@pytest.fixture
def w(tmp_path):
    return InboxWorld(tmp_path)


def _authors(w, path):
    items = w.listed(path, kind="decision_request")["items"]
    return {item["item_id"]: item["agent_text"]["author_principal_id"] for item in items}


def _everywhere(w, item_id):
    """The author as both lists and the single-item read-back of a mark give it."""
    marked = w.post(f"/inbox/{item_id}/acknowledge", None)
    return [
        _authors(w, "/inbox")[item_id],
        _authors(w, f"{w.base}/inbox")[item_id],
        marked["agent_text"]["author_principal_id"],
    ]


def test_each_request_names_its_own_author(w):
    host = w.env.agent(["loop:pause"], "host")["id"]
    person = w.env.human("person")["id"]
    by_host, by_person = w.request("one", headers=w.host), w.request("two")
    assert host != person
    assert _everywhere(w, by_host["item_id"]) == [host] * 3
    assert _everywhere(w, by_person["item_id"]) == [person] * 3


def test_the_earliest_event_of_the_same_project_names_the_author(w):
    made = w.request(headers=w.host)
    host = w.env.agent(["loop:pause"], "host")["id"]
    person = w.env.human("person")["id"]
    _second_project(w)
    # A later event, and an earlier one of another project, change nothing.
    w.env.execute(COPY, w.head() + 1, None, person, made["request_id"])
    w.env.execute(COPY, -1, "project_second", person, made["request_id"])
    assert _everywhere(w, made["item_id"]) == [host] * 3
    # An earlier one of this project, although written last, names the author.
    w.env.execute(COPY, -2, w.project, person, made["request_id"])
    assert _everywhere(w, made["item_id"]) == [person] * 3


def test_a_request_without_a_matching_event_has_no_author(w):
    made = w.request(headers=w.host)
    w.env.execute(
        "UPDATE events SET payload_json=json_remove(payload_json,'$.request_id') "
        "WHERE event_type='owner_decision.requested'"
    )
    assert _everywhere(w, made["item_id"]) == [None] * 3


@pytest.mark.parametrize("limited", [False, True])
def test_the_authors_take_one_query_however_many_requests_wait(w, monkeypatch, limited):
    path = f"{w.base}/inbox" if limited else "/inbox"
    statements, connect = [], owner_inbox._connect

    def traced(database_path):
        connection = connect(database_path)
        connection.set_trace_callback(statements.append)
        return connection

    def queries():
        statements.clear()
        with monkeypatch.context() as patch:
            patch.setattr(owner_inbox, "_connect", traced)
            listed = len(_authors(w, path))
        found = [sql for sql in statements if owner_inbox.REQUESTED_EVENT in sql]
        return listed, len(found), found

    w.request("first")
    listed, count, found = queries()
    assert (listed, count) == (1, 1)
    # It reads the events of this one type, not every event of the project.
    plan = " ".join(row["detail"] for row in w.env.query(f"EXPLAIN QUERY PLAN {found[0]}"))
    assert "events_by_type_cursor" in plan
    for name in ("second", "third", "fourth", "fifth"):
        w.request(name)
    assert queries()[:2] == (5, 1)


LOOKUP = (
    "SELECT actor_principal_id FROM events WHERE org_id=? AND project_id=? AND event_type=? "
    "AND json_extract(payload_json,'$.request_id')=? LIMIT 1"
)


def _looked_up(w, made):
    """What the lookup of this one request gives: its author, or the error."""
    (row,) = w.env.query(
        "SELECT org_id, project_id FROM owner_decision_requests WHERE request_id=?",
        made["request_id"],
    )
    args = (row["org_id"], row["project_id"], owner_inbox.REQUESTED_EVENT, made["request_id"])
    try:
        return w.env.query(LOOKUP, *args)[0][0]
    except sqlite3.OperationalError as error:
        return str(error)


def _damaged_copy(w, made, cursor, project_id=None):
    person = w.env.human("person")["id"]
    w.env.execute(
        "INSERT INTO events (cursor, org_id, project_id, event_type, resource_revision, "
        "actor_principal_id, created_at, payload_json) SELECT ?, org_id, COALESCE(?, project_id), "
        "?, 1, ?, created_at, '{}' FROM owner_decision_requests WHERE request_id=?",
        cursor,
        project_id,
        owner_inbox.REQUESTED_EVENT,
        person,
        made["request_id"],
    )
    # A trigger parses the payload of a new event, so the damage comes after the insert.
    w.env.execute("UPDATE events SET payload_json='{' WHERE cursor=?", cursor)


def _second_project(w):
    w.env.execute(
        "INSERT INTO projects (id, org_id, name, created_at) "
        "SELECT 'project_second', org_id, 'second', created_at FROM projects WHERE id=?",
        w.project,
    )


def test_a_malformed_later_event_leaves_the_requests_before_it_alone(w):
    by_host, by_person = w.request("one", headers=w.host), w.request("two")
    host, person = w.env.agent(["loop:pause"], "host")["id"], w.env.human("person")["id"]
    _damaged_copy(w, by_host, w.head() + 1)
    for made, author in ((by_host, host), (by_person, person)):
        assert _looked_up(w, made) == author
        assert _everywhere(w, made["item_id"]) == [author] * 3
        w.post(f"/inbox/{made['item_id']}/snooze", {"snoozed_until": ahead(48)})
    for path in ("/inbox", f"{w.base}/inbox"):
        assert w.listed(path)["sources_unavailable"] == []


def test_a_malformed_event_of_another_project_changes_nothing(w):
    made = w.request(headers=w.host)
    host = w.env.agent(["loop:pause"], "host")["id"]
    _second_project(w)
    _damaged_copy(w, made, -1, "project_second")  # before the request's own event
    _damaged_copy(w, made, w.head() + 1, "project_second")
    assert _looked_up(w, made) == host
    assert _everywhere(w, made["item_id"]) == [host] * 3


def test_a_malformed_earlier_event_fails_as_the_lookup_does(w):
    made = w.request(headers=w.host)
    _damaged_copy(w, made, -1)
    assert _looked_up(w, made) == "malformed JSON"
    for path in ("/inbox", f"{w.base}/inbox"):
        listed = w.listed(path, kind="decision_request")
        assert listed["items"] == []
        (failed,) = [s for s in listed["sources_unavailable"] if s["source"] == "owner_requests"]
        assert failed["detail"] == "OperationalError"
    assert w.call("POST", f"/inbox/{made['item_id']}/acknowledge").status_code == 500


def _author_queries(statements):
    return [sql for sql in statements if "SELECT" in sql and owner_inbox.REQUESTED_EVENT in sql]


def test_the_list_tries_the_bulk_query_once_then_looks_up_each_request(w, monkeypatch):
    made = [w.request(name) for name in ("one", "two", "three")]
    _damaged_copy(w, made[0], w.head() + 1)
    statements, _ = _traced(monkeypatch)
    assert len(_authors(w, "/inbox")) == 3
    found = _author_queries(statements)
    assert ["json_group_array" in sql for sql in found] == [True, False, False, False]


def test_a_single_item_does_not_read_every_request_event(w):
    made = w.request()
    w.request("another")
    store, person = w.app.state.store, w.env.human("person")
    statements = []
    with owner_inbox._reading(store, person) as (connection, actor):
        stores = owner_inbox._Stores(store, None)
        q = owner_inbox._Query(connection, person, actor, stores, datetime.now(UTC))
        connection.set_trace_callback(statements.append)
        try:
            _, item = owner_inbox._find(q, made["item_id"])
        finally:
            connection.set_trace_callback(None)
    assert item["item_id"] == made["item_id"]
    (query,) = _author_queries(statements)
    assert "json_group_array" not in query and query.endswith("LIMIT 1")


def test_another_error_of_the_bulk_query_is_not_hidden(w, monkeypatch):
    w.request()
    fetch = owner_inbox._json_rows

    def broken(connection, columns, rest, args=()):
        if "FROM events" in rest:
            raise sqlite3.OperationalError("disk I/O error")
        return fetch(connection, columns, rest, args)

    monkeypatch.setattr(owner_inbox, "_json_rows", broken)
    listed = w.listed("/inbox", kind="decision_request")
    assert listed["items"] == []
    assert [s["source"] for s in listed["sources_unavailable"]] == ["owner_requests"]


@pytest.mark.parametrize(
    "payload",
    [
        *(
            json.dumps({"request_id": value})
            for value in (
                *("a", "", "1", "[1]", "null", 'quote" \\ \n é \U0001f600'),
                *(5, -(2**63), 1.5, True, False, None),
                *([], [1, "x", [None]], {}, {"a": [1, {"b": "é"}]}),
            )
        ),
        "{}",
        "[]",
    ],
)
def test_the_request_id_of_an_event_is_what_json_extract_gives(payload):
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE TABLE events (payload_json TEXT)")
        connection.execute("INSERT INTO events VALUES (?)", (payload,))
        plain = connection.execute(
            "SELECT json_extract(payload_json,'$.request_id') FROM events"
        ).fetchone()
        packed = owner_inbox._json_rows(connection, owner_inbox._EVENT_REQUEST_ID, "FROM events")
    finally:
        connection.close()
    assert repr(packed) == repr([list(plain)])


def _pass_deadline(w, made):
    w.env.execute(
        "UPDATE owner_decision_requests SET deadline=? WHERE request_id=?",
        PAST,
        made["request_id"],
    )


def _traced(monkeypatch):
    """Every statement the inbox runs on its own connections, and how many it opened."""
    statements, opened, connect = [], [], owner_inbox._connect

    def traced(database_path):
        connection = connect(database_path)
        connection.set_trace_callback(statements.append)
        opened.append(connection)
        return connection

    monkeypatch.setattr(owner_inbox, "_connect", traced)
    return statements, opened


@pytest.mark.parametrize("limited", [False, True])
def test_a_list_read_with_nothing_lapsed_is_one_snapshot_and_writes_nothing(
    w, monkeypatch, limited
):
    w.request("waits", deadline=ahead(), on_timeout="stop")
    overdue = w.request("overdue", deadline=ahead())  # without ``on_timeout`` it never lapses
    _pass_deadline(w, overdue)
    head = w.head()
    statements, opened = _traced(monkeypatch)
    assert len(w.listed(f"{w.base}/inbox" if limited else "/inbox")["items"]) == 2
    assert len(opened) == 1
    assert {sql.split()[0] for sql in statements} <= {"BEGIN", "SELECT", "ROLLBACK"}
    assert w.head() == head


def _lapsed(w):
    _pass_deadline(w, w.request("lapses", deadline=ahead(), on_timeout="stop"))


def test_a_list_read_records_a_lapse_once_and_lists_the_rest(w):
    w.request("stays")
    _lapsed(w)
    owner_inbox.list_inbox(w.app.state.store, w.env.human("person"), sweep=False)
    assert w.env.events(owner_inbox.EXPIRED_EVENT) == []
    # The sweep covers the owner's reach, even when the list itself is then refused.
    assert w.call("GET", "/projects/project_missing/inbox").status_code == 404
    assert len(w.env.events(owner_inbox.EXPIRED_EVENT)) == 1
    _lapsed(w)
    for _ in range(2):
        assert [item["agent_text"]["title"] for item in w.items()] == ["stays"]
        assert len(w.env.events(owner_inbox.EXPIRED_EVENT)) == 2


def test_a_failing_lapse_check_does_not_fail_the_list(w, monkeypatch):
    w.request("stays")
    _lapsed(w)

    def broken(*_):
        raise sqlite3.OperationalError("synthetic")

    monkeypatch.setattr(owner_inbox, "_lapsed_requests", broken)
    assert [item["agent_text"]["title"] for item in w.items()] == ["stays"]
    assert w.env.events(owner_inbox.EXPIRED_EVENT) == []


def test_requests_and_marks_keep_the_values_and_types_of_a_plain_fetch(w):
    text = 'nul\x00 controls\x01\x1f\x7f\t\n quote" back\\slash Zürich 日本 \U0001f600 \u2028'
    made = w.request("plain", cost_cents=2**53, deadline=ahead())
    bare = w.request("bare")
    w.env.execute(
        "UPDATE owner_decision_requests SET title=?, question=? WHERE request_id=?",
        text,
        text,
        made["request_id"],
    )
    w.post(f"/inbox/{made['item_id']}/acknowledge", None)
    given = {item["item_id"]: item["agent_text"] for item in w.items()}
    assert given[made["item_id"]]["title"] == given[made["item_id"]]["question"] == text
    assert given[bare["item_id"]]["claimed_cost_cents"] is None

    connection = owner_inbox._connect(w.app.state.store.database_path)
    try:
        for columns, table in (
            (owner_inbox._REQUEST_COLUMNS, "owner_decision_requests r"),
            ("item_id, acknowledged_at, snoozed_until, updated_at", "owner_inbox_state"),
        ):
            plain = [list(row) for row in connection.execute(f"SELECT {columns} FROM {table}")]
            packed = owner_inbox._json_rows(connection, columns, f"FROM {table}")
            assert plain and sorted(map(repr, packed)) == sorted(map(repr, plain))
            assert owner_inbox._json_rows(connection, columns, f"FROM {table} WHERE 0") == []
    finally:
        connection.close()


@pytest.mark.parametrize("backwards", [False, True])
def test_the_author_does_not_depend_on_the_order_of_the_rows(w, monkeypatch, backwards):
    made = w.request(headers=w.host)
    host = w.env.agent(["loop:pause"], "host")["id"]
    w.env.execute(COPY, w.head() + 1, None, w.env.human("person")["id"], made["request_id"])
    fetch = owner_inbox._json_rows

    def reordered(*args):
        rows = fetch(*args)
        return rows[::-1] if backwards else rows

    monkeypatch.setattr(owner_inbox, "_json_rows", reordered)
    assert _everywhere(w, made["item_id"]) == [host] * 3


class _Word(enum.StrEnum):
    YES = "yes"


@pytest.mark.parametrize(
    ("value", "plain"),
    [
        ({"a": [1, 1.5, True, None, "_sa", {"b": [], "x_sa": {}}]}, True),
        ({"scope": [{"_sa_x": 1, "b": 2}]}, False),
        ({"a": [[{"b": {"_sa": 1}}]]}, False),
        ({"a": [{1: "b"}]}, False),
        ({"a": [{_Word.YES: "b"}]}, False),
        ({"a": [(1, 2)]}, False),
        ({"a": [_Word.YES]}, False),
        ({"a": {"b": {1}}}, False),
    ],
)
def test_only_plain_json_skips_the_encoder(value, plain):
    item = {"kind": "decision_request", "agent_text": value}
    given = owner_inbox_api._encodable(item)
    assert (given is item) is plain
    assert JSONResponse(given).body == JSONResponse(jsonable_encoder(item)).body


def test_plugin_data_always_goes_through_the_encoder():
    item = {"kind": "trading_data_decision", "agent_text": None}
    given = owner_inbox_api._encodable(item)
    assert given == item and given is not item


@pytest.mark.parametrize(
    "scope",
    [
        {"_sample": 1, "kept": {"_sa": 2, "x": [1.5, None]}},
        {"scope": [{"_sa_x": 1, "b": 2}]},
        [{"_sa_x": 1, "b": 2}],
    ],
)
@pytest.mark.parametrize("limited", [False, True])
def test_the_body_is_what_fastapi_would_encode(w, monkeypatch, limited, scope):
    w.request("Zürich <b>", headers=w.host, deadline=ahead(), reasons=["é"])
    w.ask()
    w.campaign()
    made = w.direction()
    w.env.execute(
        "UPDATE decision_requests SET scope_json=? WHERE id=?",
        json.dumps(scope),
        made["id"],
    )
    answers, listing = [], owner_inbox.list_inbox

    def recorded(*args, **options):
        answers.append(listing(*args, **options))
        return answers[-1]

    monkeypatch.setattr(owner_inbox, "list_inbox", recorded)
    path = f"{w.base}/inbox" if limited else "/inbox"
    response = w.client.get(path, headers=w.headers)
    (answer,) = answers
    assert len(answer["items"]) == 4
    expected = JSONResponse(jsonable_encoder(answer))
    assert response.status_code == 200 and response.content == expected.body
    assert b'"_sa' not in response.content
    for name in ("content-type", "content-length"):
        assert response.headers[name] == expected.headers[name]
