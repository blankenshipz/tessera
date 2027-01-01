"""Durable agent memory records: quota, concurrency, the evidence rule, owner controls, the
schema 105 migration and the import of mirrored memory. Synthetic state, no network."""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading

import pytest
from fastapi.testclient import TestClient
from owner_inbox_world import AGENT, InboxWorld

from tessera_control.agent_memory_import import import_mirrored_memory
from tessera_control.agent_memory_records import (
    DEFAULT_KIND_CAPS,
    MemoryProtected,
    MemoryQuota,
)
from tessera_control.migrations import (
    AGENT_MEMORY_SCHEMA_VERSION,
    LATEST_SCHEMA_VERSION,
    migrate_agent_memory_schema,
    migrate_database,
)
from tessera_control.recovery import _table_shapes
from tessera_control.store import Forbidden, _connect, _connected, initialize_state, migrate_state

NEW_TABLES = (
    "agent_memory_records",
    "agent_memory_revisions",
    "context_documents",
    "context_index_cursors",
)
DEST = {"X-Agent-Destination": "planner.local"}
LONG_AGO = "2026-01-01T00:00:00Z"


class MemoryWorld(InboxWorld):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.env.agent(["loop:pause"], "second")
        self.env.agent(["campaign:read"], "reader")
        self.records = f"{self.base}/memory-records"
        self.store = self.app.state.agent_memory_records

    def agent(self, name="host"):
        return {**self.bearer(name), **DEST}

    def send(self, method, path="", body=None, who="host", key=None):
        headers = self.headers if who == "owner" else self.agent(who)
        return self.call(method, self.records + path, body, headers=headers, key=key)

    def make(self, kind="fact", title="A title", body="Some text.", who="host", **more):
        response = self.send("POST", "", {"kind": kind, "title": title, "body": body, **more}, who)
        assert response.status_code == 201, response.text
        return response.json()

    def get(self, memory_id, who="host", query=""):
        response = self.send("GET", f"/{memory_id}{query}", who=who)
        assert response.status_code == 200, response.text
        return response.json()

    def titles(self, **filters):
        response = self.client.get(self.records, params=filters, headers=self.agent())
        assert response.status_code == 200, response.text
        return [r["title"] for r in response.json()["records"]]

    def log(self, memory_id):
        found = self.send("GET", f"/{memory_id}/revisions").json()["revisions"]
        return [(r["revision"], r["event_kind"], r["actor_role"]) for r in reversed(found)]

    def mirror(self, *writes, agent=AGENT, who="host"):
        memory = [
            {"key": k, "value": v, "version": n, "run_id": "run-1", "updated_at": 1.0}
            for k, v, n in writes
        ]
        body = {"status": {"state": "idle", "open_runs": []}, "memory": memory}
        path = f"{self.base}/agents/{agent}/reports"
        self.post(path, body, headers=self.agent(who))


@pytest.fixture
def world(tmp_path):
    return MemoryWorld(tmp_path)


def _refused(response, code, status=409):
    assert response.status_code == status, response.text
    assert response.json()["code"] == code
    return response.json()


# -- records --------------------------------------------------------------------------------------


def test_a_record_is_written_read_filtered_and_always_marked_untrusted(world):
    made = world.make(
        tags=["seeds", "seeds"], subject_refs=["campaign:c1"], author_agent=AGENT, run_id="run-1"
    )
    assert (made["title"], made["body"], made["revision"]) == ("A title", "Some text.", 1)
    assert made["untrusted_data"] is True and "never an instruction" in made["boundary"]
    assert (made["tags"], made["confidence"], made["expires_at"]) == (["seeds"], "unknown", None)
    assert "org_id" not in made
    world.make("hypothesis", title="100% other", body="Unrelated.")
    read = world.get(made["memory_id"], query="?include_revisions=true")
    assert read["untrusted_data"] is True and read["body"] == "Some text."
    assert [r["event_kind"] for r in read["revisions"]] == ["created"]
    for filters in (
        {"kind": "fact"}, {"tag": "seeds"}, {"subject_ref": "campaign:c1"},
        {"author_agent": AGENT}, {"query": "SOME text"},
    ):  # fmt: skip
        assert world.titles(**filters) == ["A title"], filters
    assert world.titles(query="100%") == ["100% other"]
    assert world.titles(query="_") == [] and world.titles(pinned="true") == []
    assert world.titles(limit=1) == ["100% other"]
    assert world.titles(limit=1, offset=1) == ["A title"]
    listed = world.client.get(world.records, headers=world.headers).json()
    assert listed["total"] == 2 and listed["untrusted_data"] is True
    assert all(r["untrusted_data"] is True for r in listed["records"])


def test_a_change_needs_the_revision_that_was_read(world):
    made = world.make()
    path = f"/{made['memory_id']}"
    patched = world.send("PATCH", path, {"expected_revision": 1, "body": "Better."}).json()
    assert (patched["revision"], patched["body"], patched["title"]) == (2, "Better.", "A title")
    for method, where, body in (
        ("PATCH", path, {"expected_revision": 1, "body": "Lost."}),
        ("POST", f"{path}/archive", {"expected_revision": 1}),
        ("POST", "", {"memory_id": made["memory_id"], "expected_revision": 1, "body": "Lost."}),
    ):
        refused = _refused(world.send(method, where, body), "memory_revision_conflict")
        assert refused["current_revision"] == 2
    upsert = {"memory_id": made["memory_id"], "expected_revision": 2, "title": "New title"}
    assert world.send("POST", "", upsert).json()["revision"] == 3
    assert world.get(made["memory_id"])["body"] == "Better."
    assert world.log(made["memory_id"]) == [
        (1, "created", "agent"), (2, "updated", "agent"), (3, "updated", "agent"),
    ]  # fmt: skip


def test_malformed_requests_are_refused(world):
    made = world.make()
    path, known = f"/{made['memory_id']}", {"memory_id": made["memory_id"]}
    for method, where, body in (
        ("POST", "", {"kind": "fact", "title": "no body"}),
        ("POST", "", {"kind": "rumour", "title": "t", "body": "b"}),
        ("POST", "", {"kind": "fact", "title": "t", "body": "b", "pinned": True}),
        ("POST", "", {"kind": "fact", "title": "t", "body": "b", "status": "refuted"}),
        ("POST", "", {**known, "body": "no revision"}),
        ("PATCH", path, {"body": "no revision"}),
        ("PATCH", path, {"expected_revision": 1}),
        ("PATCH", path, {"expected_revision": 1, "title": None}),
        ("PATCH", path, {"expected_revision": 1, "pinned": True}),
        ("PATCH", path, {"expected_revision": 1, "supersedes": made["memory_id"]}),
        ("POST", "", {**known, "expected_revision": 1, "run_id": "run-2"}),
    ):
        assert world.send(method, where, body).status_code in (400, 422), body
    assert world.get(made["memory_id"])["revision"] == 1


def test_concurrent_changes_at_one_revision_admit_exactly_one(world):
    made = world.make()
    barrier, answers = threading.Barrier(2), {}

    def change(who):
        client = TestClient(world.app, raise_server_exceptions=False)
        barrier.wait()
        answers[who] = client.patch(
            f"{world.records}/{made['memory_id']}",
            headers={**world.agent(who), "Idempotency-Key": secrets.token_hex(8)},
            json={"expected_revision": 1, "body": f"From {who}."},
        )

    threads = [threading.Thread(target=change, args=(who,)) for who in ("host", "second")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(a.status_code for a in answers.values()) == [200, 409]
    winner, loser = sorted(answers, key=lambda who: answers[who].status_code)
    assert _refused(answers[loser], "memory_revision_conflict")["current_revision"] == 2
    kept = world.get(made["memory_id"])
    assert (kept["revision"], kept["body"]) == (2, f"From {winner}.")
    assert len(world.log(made["memory_id"])) == 2


def test_a_retry_replays_and_keeps_no_text_with_the_idempotency_record(world):
    body = {"kind": "fact", "title": "Keyed", "body": "sentinel-text"}
    first = world.send("POST", "", body, key="k1").json()
    assert world.send("POST", "", body, key="k1").json() == first
    assert world.titles() == ["Keyed"]
    change = {"expected_revision": 1, "body": "Later."}
    world.send("PATCH", f"/{first['memory_id']}", change)
    replayed = world.send("POST", "", body, key="k1").json()
    assert (replayed["revision"], replayed["body"]) == (1, None)
    for table in ("idempotency", "events", "agent_memory_revisions"):
        rows = world.env.query(f"SELECT * FROM {table}")
        assert "sentinel-text" not in json.dumps([list(map(str, row)) for row in rows]), table


# -- kinds, evidence, expiry ----------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["lesson", "anti_pattern", "decision"])
def test_a_kind_that_needs_evidence_is_downgraded_without_it(world, kind):
    for refs in ({}, {"evidence_refs": []}, {"evidence_refs": ["  "]}):
        made = world.make(kind, **refs)
        assert (made["kind"], made["downgraded_from"]) == ("hypothesis", kind)
        assert made["downgrade_reason"] == "evidence_refs_required"
    kept = world.make(kind, evidence_refs=["campaign:c1"])
    assert kept["kind"] == kind and "downgraded_from" not in kept
    # Taking the evidence away takes the kind away.
    change = {"expected_revision": 1, "evidence_refs": []}
    after = world.send("PATCH", f"/{kept['memory_id']}", change).json()
    assert (after["kind"], after["downgraded_from"]) == ("hypothesis", kind)


def test_a_refuted_hypothesis_stays_stored_and_queryable(world):
    made = world.make("hypothesis", title="Warm-up helps")
    change = {"expected_revision": 1, "status": "refuted", "evidence_refs": ["campaign:c2"]}
    assert world.send("PATCH", f"/{made['memory_id']}", change).json()["status"] == "refuted"
    assert world.titles(status="refuted") == world.titles(query="warm-up") == ["Warm-up helps"]
    assert world.titles(status="active") == []
    assert world.get(made["memory_id"])["body"] == "Some text."


def test_a_record_supersedes_one_that_exists_in_the_project(world):
    old = world.make(title="Old")
    new = world.make(title="New", supersedes=old["memory_id"])
    assert new["supersedes"] == old["memory_id"]
    done = world.send(
        "PATCH", f"/{old['memory_id']}", {"expected_revision": 1, "status": "superseded"}
    )
    assert done.json()["status"] == "superseded"
    missing = {"kind": "fact", "title": "t", "body": "b", "supersedes": "memory_" + "0" * 32}
    assert world.send("POST", "", missing).status_code == 404


def test_default_lifetimes_and_expiry_without_deletion(world):
    from datetime import datetime

    def days(record):
        ends, starts = (datetime.fromisoformat(record[k]) for k in ("expires_at", "created_at"))
        return round((ends - starts).total_seconds() / 86400)

    assert days(world.make("working")) == 7
    assert days(world.make("run_summary")) == days(world.make("handoff")) == 90
    for kind in ("fact", "preference", "hypothesis"):
        assert world.make(kind)["expires_at"] is None
    lapsed = world.make("working", title="Lapsed", expires_at=LONG_AGO)
    assert (lapsed["status"], lapsed["expired"]) == ("archived", True)
    assert world.titles(status="archived") == ["Lapsed"]
    assert "Lapsed" not in world.titles(status="active")
    assert world.get(lapsed["memory_id"])["body"] == "Some text."
    pinned = world.send(
        "POST", f"/{lapsed['memory_id']}/owner-edit",
        {"expected_revision": 1, "pinned": True}, who="owner",
    )  # fmt: skip
    assert (pinned.json()["status"], pinned.json()["expired"]) == ("active", False)
    # A scratch note that becomes a fact loses the scratch note's expiry.
    note = world.make("working")
    kept = world.send("PATCH", f"/{note['memory_id']}", {"expected_revision": 1, "kind": "fact"})
    assert kept.json()["expires_at"] is None


# -- quota ----------------------------------------------------------------------------------------


def test_the_default_quota_adds_up():
    quota = MemoryQuota()
    assert (quota.max_records, quota.max_bytes) == (2000, 4 * 1024 * 1024)
    assert sum(DEFAULT_KIND_CAPS.values()) == quota.max_records


def test_a_full_project_refuses_a_write_until_one_is_archived(world):
    world.store.quota = MemoryQuota(max_records=5)
    made = [world.make(title=f"r{i}") for i in range(5)]
    assert [m["quota_warning"] for m in made] == [False, False, False, True, True]
    assert made[3]["quota"]["utilization"] == 0.8
    extra = {"kind": "fact", "title": "extra", "body": "b"}
    refused = _refused(world.send("POST", "", extra), "memory_quota_exceeded")
    assert (refused["limit"], refused["quota"]["active_records"]) == ("records", 5)
    assert len(world.titles()) == 5
    archived = world.send("POST", f"/{made[0]['memory_id']}/archive", {"expected_revision": 1})
    assert archived.json()["status"] == "archived" and archived.json()["archived_at"]
    assert archived.json()["quota"]["active_records"] == 4
    assert world.send("POST", "", extra).status_code == 201
    back = {"expected_revision": 2, "status": "active"}
    path = f"/{made[0]['memory_id']}"
    _refused(world.send("PATCH", path, back), "memory_quota_exceeded")
    assert world.get(made[0]["memory_id"])["revision"] == 2


def test_the_byte_quota_counts_text_and_still_admits_a_smaller_one(world):
    world.store.quota = MemoryQuota(max_bytes=100)
    made = world.make(title="t", body="é" * 40)  # 81 bytes
    assert made["quota"]["active_bytes"] == 81 and made["quota_warning"] is True
    path = f"/{made['memory_id']}"
    grown = world.send("PATCH", path, {"expected_revision": 1, "body": "é" * 50})
    assert _refused(grown, "memory_quota_exceeded")["limit"] == "bytes"
    world.store.quota = MemoryQuota(max_bytes=10)
    smaller = world.send("PATCH", path, {"expected_revision": 1, "body": "é" * 30})
    assert smaller.status_code == 200 and smaller.json()["quota"]["active_bytes"] == 61


def test_a_kind_has_its_own_cap(world):
    world.store.quota = MemoryQuota(kind_caps={"hypothesis": 1})
    world.make("hypothesis")
    # A lesson without evidence is kept as a hypothesis, so it needs a hypothesis's place.
    refused = world.send("POST", "", {"kind": "lesson", "title": "t", "body": "b"})
    assert _refused(refused, "memory_quota_exceeded")["limit"] == "kind"
    fact = world.make("fact")
    moved = {"expected_revision": 1, "kind": "hypothesis"}
    _refused(world.send("PATCH", f"/{fact['memory_id']}", moved), "memory_quota_exceeded")


def test_the_warning_names_a_kind_near_its_cap(world):
    world.store.quota = MemoryQuota(kind_caps={"handoff": 5, "fact": 5})
    made = [world.make("handoff") for _ in range(4)]
    assert [m["quota_warning"] for m in made] == [False, False, False, True]
    assert [m["quota_warning_kinds"] for m in made] == [[], [], [], ["handoff"]]
    assert made[3]["quota"]["utilization"] < 0.8
    listed = world.send("GET").json()
    assert (listed["quota_warning"], listed["quota_warning_kinds"]) == (True, ["handoff"])


@pytest.mark.parametrize("kind", ["handoff", "run_summary"])
def test_a_new_record_of_a_run_retires_its_authors_oldest_at_the_cap(world, kind):
    world.store.quota = MemoryQuota(kind_caps={kind: 4})
    other = world.make(kind, title="other's", author_agent="physics")
    pinned, oldest, newer = (
        world.make(kind, title=title, author_agent=AGENT) for title in ("pinned", "oldest", "newer")
    )
    pin = {"expected_revision": 1, "pinned": True}
    world.send("POST", f"/{pinned['memory_id']}/owner-edit", pin, who="owner")
    made = world.make(kind, title="new", author_agent=AGENT)
    assert made["quota"]["by_kind"][kind]["active_records"] == 4
    assert sorted(world.titles(status="active")) == ["new", "newer", "other's", "pinned"]
    retired = world.get(oldest["memory_id"], query="?include_revisions=true")
    assert (retired["status"], retired["revision"]) == ("archived", 2) and retired["archived_at"]
    assert world.log(oldest["memory_id"]) == [(1, "created", "agent"), (2, "archived", "system")]
    diff = retired["revisions"][0]["diff_summary"]
    assert (diff["reason"], diff["replaced_by"]) == ("kind_cap", made["memory_id"])
    events = [
        json.loads(row["payload_json"])
        for row in world.env.query(
            "SELECT payload_json FROM events WHERE event_type='agent.memory_record_changed'"
        )
    ]
    assert [e["change"] for e in events if e["memory_id"] == oldest["memory_id"]] == [
        "created", "archived",
    ]  # fmt: skip
    # Nobody's pinned record gives way, and no other author's newest: here nothing is left.
    world.send("POST", f"/{newer['memory_id']}/owner-edit", pin, who="owner")
    body = {"kind": kind, "title": "t", "body": "b", "author_agent": "biology"}
    refused = _refused(world.send("POST", "", body), "memory_quota_exceeded")
    assert refused["limit"] == "kind"
    assert world.get(other["memory_id"])["status"] == "active"
    assert world.get(newer["memory_id"])["status"] == "active"


@pytest.mark.parametrize("kind", ["handoff", "run_summary"])
def test_an_agent_without_a_record_gets_a_place_at_a_full_cap(world, kind):
    world.store.quota = MemoryQuota(kind_caps={kind: 5})
    names = ("a pinned", "b1", "a1", "a2", "a3")
    first = {
        name: world.make(kind, title=name, author_agent="agent-" + name[0], who=who)
        for name, who in zip(names, ("host", "second", "host", "host", "host"), strict=True)
    }
    pin = {"expected_revision": 1, "pinned": True}
    path = f"/{first['a pinned']['memory_id']}/owner-edit"
    assert world.send("POST", path, pin, who="owner").status_code == 200

    def active():
        return sorted(world.titles(status="active"))

    # A third agent, with none of its own: the one with the most to spare gives its oldest.
    made = world.make(kind, title="c1", author_agent="agent-c", who="second")
    assert active() == ["a pinned", "a2", "a3", "b1", "c1"]
    retired = world.get(first["a1"]["memory_id"], query="?include_revisions=true")
    diff = retired["revisions"][0]["diff_summary"]
    assert (diff["reason"], diff["replaced_by"]) == ("kind_cap", made["memory_id"])
    # An agent with one of its own replaces that, not another's.
    world.make(kind, title="b2", author_agent="agent-b", who="second")
    assert active() == ["a pinned", "a2", "a3", "b2", "c1"]
    world.make(kind, title="d1", author_agent="agent-d", who="second")
    assert active() == ["a pinned", "a3", "b2", "c1", "d1"]
    # Now every author has only its newest, or a pinned one: nobody loses it.
    body = {"kind": kind, "title": "e1", "body": "b", "author_agent": "agent-e"}
    refused = _refused(world.send("POST", "", body, who="second"), "memory_quota_exceeded")
    assert refused["limit"] == "kind"
    assert active() == ["a pinned", "a3", "b2", "c1", "d1"]


def test_two_agents_share_a_cap_the_first_one_filled(world):
    world.store.quota = MemoryQuota(kind_caps={"handoff": 3})
    for name in ("a1", "a2", "a3"):
        world.make("handoff", title=name, author_agent="agent-a")
    for name in ("b1", "b2"):
        world.make("handoff", title=name, author_agent="agent-b", who="second")
    assert sorted(world.titles(status="active")) == ["a2", "a3", "b2"]
    world.make("handoff", title="a4", author_agent="agent-a")
    assert sorted(world.titles(status="active")) == ["a3", "a4", "b2"]


def test_a_retirement_is_undone_when_the_write_is_refused(world):
    world.store.quota = MemoryQuota(max_bytes=20, kind_caps={"handoff": 1})
    held = world.make("handoff", title="t", body="b", author_agent=AGENT)
    big = {"kind": "handoff", "title": "t", "body": "b" * 50, "author_agent": AGENT}
    assert _refused(world.send("POST", "", big), "memory_quota_exceeded")["limit"] == "bytes"
    assert (world.get(held["memory_id"])["status"], len(world.log(held["memory_id"]))) == (
        "active", 1,
    )  # fmt: skip


def test_an_unnamed_record_gives_way_only_to_its_own_principal(world):
    world.store.quota = MemoryQuota(kind_caps={"handoff": 1})
    held = world.make("handoff")
    body = {"kind": "handoff", "title": "t", "body": "b"}
    _refused(world.send("POST", "", body, who="second"), "memory_quota_exceeded")
    _refused(world.send("POST", "", body, who="owner"), "memory_quota_exceeded")
    assert world.send("POST", "", body).status_code == 201
    assert world.get(held["memory_id"])["status"] == "archived"


# -- the owner's controls and who may do what -----------------------------------------------------


def test_the_owner_edits_pins_archives_and_deletes(world):
    made = world.make(title="secret title", body="secret body")
    path, edit = f"/{made['memory_id']}", f"/{made['memory_id']}/owner-edit"
    edited = {"expected_revision": 1, "body": "edited", "kind": "preference"}
    assert world.send("POST", edit, edited, who="owner").json()["kind"] == "preference"
    stale = world.send("POST", edit, {"expected_revision": 1, "pinned": True}, who="owner")
    assert _refused(stale, "memory_revision_conflict")["current_revision"] == 2
    pin = {"expected_revision": 2, "pinned": True}
    assert world.send("POST", edit, pin, who="owner").json()["pinned"] is True
    world.make(title="newer")
    assert world.titles() == ["secret title", "newer"]
    pin = {"expected_revision": 3, "pinned": False}
    assert world.send("POST", edit, pin, who="owner").json()["pinned"] is False
    archive = {"expected_revision": 4}
    assert world.send("POST", f"{path}/archive", archive, who="owner").status_code == 200
    digest = world.get(made["memory_id"])["body_sha256"]
    stale = world.send("DELETE", f"{path}?expected_revision=1", who="owner")
    assert _refused(stale, "memory_revision_conflict")["current_revision"] == 5
    deleted = world.send("DELETE", path, who="owner")
    assert deleted.status_code == 200 and "event history" in deleted.json()["boundary"]
    (row,) = world.env.query(
        "SELECT * FROM agent_memory_records WHERE memory_id=?", made["memory_id"]
    )
    assert (row["title"], row["body"], row["status"]) == ("", "", "archived")
    assert row["deleted_at"] and world.titles() == ["newer"]
    assert world.log(made["memory_id"]) == [
        (1, "created", "agent"), (2, "owner_edited", "owner"), (3, "owner_pinned", "owner"),
        (4, "owner_unpinned", "owner"), (5, "owner_archived", "owner"),
        (6, "owner_deleted", "owner"),
    ]  # fmt: skip
    (last,) = world.env.query(
        "SELECT * FROM agent_memory_revisions WHERE memory_id=? AND event_kind='owner_deleted'",
        made["memory_id"],
    )
    assert last["body_sha256"] == digest
    for table in ("agent_memory_records", "agent_memory_revisions", "events", "idempotency"):
        rows = world.env.query(f"SELECT * FROM {table}")
        assert "secret" not in json.dumps([list(map(str, r)) for r in rows]), table
    again = {"expected_revision": 6, "body": "back"}
    _refused(world.send("PATCH", path, again), "memory_deleted")
    _refused(world.send("DELETE", path, who="owner"), "memory_deleted")


def test_an_agent_cannot_use_the_owners_controls(world):
    made = world.make()
    path = f"/{made['memory_id']}"
    edit = {"expected_revision": 1, "pinned": True}
    for response in (world.send("POST", f"{path}/owner-edit", edit), world.send("DELETE", path)):
        assert response.status_code == 403 and response.json()["code"] == "owner_route_denied"
    host = world.env.agent(name="host")  # and the store refuses it again
    with pytest.raises(Forbidden):
        world.store.owner_edit(host, world.project, made["memory_id"], "k1", edit)
    with pytest.raises(Forbidden):
        world.store.delete(host, world.project, made["memory_id"], "k2")
    assert world.get(made["memory_id"])["revision"] == 1


def test_an_agent_cannot_change_a_pinned_record(world):
    host, project = world.env.agent(name="host"), world.project
    world.store.write_memory(host, project, "k1", key="next", value="kept", agent=AGENT)
    ((memory_id,),) = world.env.query("SELECT memory_id FROM agent_memory_records")
    path, edit = f"/{memory_id}", f"/{memory_id}/owner-edit"
    pin = {"expected_revision": 1, "pinned": True}
    assert world.send("POST", edit, pin, who="owner").status_code == 200
    change = {"expected_revision": 2, "body": "lost"}
    for response in (
        world.send("PATCH", path, change),
        world.send("PATCH", path, {**change, "expected_revision": 1}),
        world.send("PATCH", path, {"expected_revision": 2, "status": "superseded"}),
        world.send("POST", "", {**change, "memory_id": memory_id}),
        world.send("POST", f"{path}/archive", {"expected_revision": 2}),
    ):
        _refused(response, "memory_pinned", 403)
    with pytest.raises(MemoryProtected, match="memory_pinned"):
        world.store.write_memory(host, project, "k2", key="next", value="lost", agent=AGENT)
    kept = world.get(memory_id)
    assert (kept["body"], kept["pinned"], kept["status"], kept["revision"]) == (
        "kept", True, "active", 2,
    )  # fmt: skip
    assert world.make(title="newer", supersedes=memory_id)["supersedes"] == memory_id
    # The owner still edits, archives, unpins and deletes it.
    for revision, fields in enumerate(({"body": "ours"}, {"status": "archived"}), start=2):
        edited = {"expected_revision": revision, **fields}
        assert world.send("PATCH", path, edited, who="owner").status_code == 200
    back = {"expected_revision": 4, "status": "active", "pinned": False}
    assert world.send("POST", edit, back, who="owner").json()["pinned"] is False
    assert world.send("PATCH", path, {"expected_revision": 5, "body": "agent"}).status_code == 200
    pin = {"expected_revision": 6, "pinned": True}
    assert world.send("POST", edit, pin, who="owner").status_code == 200
    assert world.send("DELETE", path, who="owner").status_code == 200


@pytest.mark.parametrize("how", ["archive", "PATCH", "owner-edit"])
def test_an_agent_cannot_change_what_the_owner_archived(world, how):
    made = world.make()
    path = f"/{made['memory_id']}"
    if how == "archive":
        done = world.send("POST", f"{path}/archive", {"expected_revision": 1}, who="owner")
    else:
        body = {"expected_revision": 1, "status": "archived", "tags": ["old"]}
        method, where = ("PATCH", path) if how == "PATCH" else ("POST", f"{path}/owner-edit")
        done = world.send(method, where, body, who="owner")
    assert done.json()["status"] == "archived"
    # A later owner's edit does not hide who archived it.
    note = {"expected_revision": 2, "tags": ["older"]}
    assert world.send("PATCH", path, note, who="owner").status_code == 200
    for change in ({"status": "active"}, {"status": "superseded"}, {"body": "lost"}):
        refused = world.send("PATCH", path, {"expected_revision": 3, **change})
        _refused(refused, "memory_owner_archived", 403)
    assert world.get(made["memory_id"])["revision"] == 3
    back = {"expected_revision": 3, "status": "active"}
    assert world.send("PATCH", path, back, who="owner").json()["status"] == "active"
    # What an agent archived, an agent can bring back.
    world.send("POST", f"{path}/archive", {"expected_revision": 4})
    back["expected_revision"] = 5
    assert world.send("PATCH", path, back).json()["status"] == "active"


@pytest.mark.parametrize("before", ["agent", "kind_cap"])
@pytest.mark.parametrize("how", ["archive", "PATCH", "PATCH more", "owner-edit", "owner-edit pin"])
def test_the_owner_archiving_an_archived_record_protects_it(world, before, how):
    world.store.quota = MemoryQuota(kind_caps={"handoff": 1})
    path = f"/{world.make('handoff', author_agent=AGENT)['memory_id']}"
    if before == "agent":
        world.send("POST", f"{path}/archive", {"expected_revision": 1})
    else:
        world.make("handoff", author_agent=AGENT)
        world.store.quota = MemoryQuota()
    assert world.get(path[1:])["status"] == "archived"
    more = {"PATCH more": {"tags": ["old"]}, "owner-edit pin": {"pinned": True}}.get(how, {})
    body = {"expected_revision": 2, "status": "archived", **more}
    if how == "archive":
        done = world.send("POST", f"{path}/archive", {"expected_revision": 2}, who="owner")
    elif how.startswith("PATCH"):
        done = world.send("PATCH", path, body, who="owner")
    else:
        done = world.send("POST", f"{path}/owner-edit", body, who="owner")
    assert done.status_code == 200 and "archived_by_owner" not in done.json()
    revision = 3
    if "pin" in how:  # unpinning alone does not take the owner's archiving back
        unpin = {"expected_revision": 3, "pinned": False}
        assert world.send("POST", f"{path}/owner-edit", unpin, who="owner").status_code == 200
        revision = 4
    back = {"expected_revision": revision, "status": "active"}
    _refused(world.send("PATCH", path, back), "memory_owner_archived", 403)
    _refused(world.send("POST", "", {**back, "memory_id": path[1:]}), "memory_owner_archived", 403)
    # Once the owner has brought it back, what an agent archives an agent can bring back.
    assert world.send("PATCH", path, back, who="owner").json()["status"] == "active"
    archive = {"expected_revision": revision + 1}
    assert world.send("POST", f"{path}/archive", archive).status_code == 200
    back["expected_revision"] = revision + 2
    assert world.send("PATCH", path, back).json()["status"] == "active"


def test_an_owners_other_edit_does_not_protect_an_archived_record(world):
    path = f"/{world.make()['memory_id']}"
    world.send("POST", f"{path}/archive", {"expected_revision": 1})
    note = {"expected_revision": 2, "tags": ["old"]}
    assert world.send("PATCH", path, note, who="owner").status_code == 200
    back = {"expected_revision": 3, "status": "active"}
    assert world.send("PATCH", path, back).json()["status"] == "active"


def test_scope_and_tenant_are_checked(world):
    made = world.make()
    path = f"/{made['memory_id']}"
    body = {"kind": "fact", "title": "t", "body": "b"}
    assert world.send("GET", who="reader").status_code == 403
    assert world.send("POST", "", body, who="reader").status_code == 403
    assert world.client.get(world.records).status_code == 401
    foreign = world.env.other_org_human()
    headers = {"Authorization": f"Bearer {foreign['token']}"}
    for where in ("", path, f"{path}/revisions"):
        found = world.call("GET", world.records + where, headers=headers)
        assert found.status_code == 404, where
    assert world.call("DELETE", world.records + path, headers=headers).status_code == 404
    elsewhere = f"/projects/project_other_org/memory-records{path}"
    assert world.call("GET", elsewhere, headers=headers).status_code == 404


def test_an_agent_cannot_write_under_a_name_another_principal_hosts(world):
    world.report()
    body = {"kind": "fact", "title": "t", "body": "b", "author_agent": AGENT}
    assert world.send("POST", "", body, who="second").status_code == 403
    assert world.send("POST", "", body, who="host").status_code == 201


# -- the key/value memory that came before --------------------------------------------------------


def test_the_key_value_wrappers_keep_the_old_shape(world):
    host, project = world.env.agent(name="host"), world.project

    def write(idem, value, agent=AGENT):
        return world.store.write_memory(host, project, idem, key="next", value=value, agent=agent)

    assert write("i1", "one") == write("i1", "one") == {"key": "next", "version": 1}
    assert write("i2", "two") == {"key": "next", "version": 2}
    found = world.store.read_memory(host, project)
    assert found["untrusted"] is True and list(found["values"]) == ["next"]
    entry = found["values"]["next"]
    assert (entry["value"], entry["version"], entry["agent"]) == ("two", 2, AGENT)
    assert isinstance(entry["updated_at"], float)
    write("i3", "theirs", agent="physics")
    assert world.store.read_memory(host, project, agent=AGENT)["values"]["next"]["value"] == "two"
    assert world.store.read_memory(host, project)["values"]["next"]["value"] == "theirs"
    assert world.store.read_memory(host, project, key="other")["values"] == {}


def _to_104(path):
    """The schema 104 shape: a fresh database without this version's tables."""
    with sqlite3.connect(path) as db:
        for table in NEW_TABLES:
            db.execute(f"DROP TABLE {table}")
        db.execute("UPDATE schema_meta SET schema_version=104")


def _objects(path):
    with sqlite3.connect(path) as db:
        shapes = _table_shapes(db)
        rows = db.execute("SELECT type, name, sql FROM sqlite_schema ORDER BY type, name")
        return shapes, rows.fetchall()


def _import(world):
    with _connected(world.env.state / "tessera.sqlite3") as db:
        db.execute("BEGIN IMMEDIATE")
        return import_mirrored_memory(db)


def test_the_migration_imports_mirrored_memory_once(world):
    world.mirror(("plan", "first", 1), ("seed", "7", 1))
    world.mirror(("plan", "second", 2))
    world.mirror(("plan", "theirs", 1), agent="physics", who="second")
    path = world.env.state / "tessera.sqlite3"
    _to_104(path)
    events = world.env.query("SELECT count(*) FROM events")[0][0]
    assert AGENT_MEMORY_SCHEMA_VERSION == 105 and LATEST_SCHEMA_VERSION == 107
    assert migrate_database(path, _connect) == LATEST_SCHEMA_VERSION
    sql = "SELECT * FROM agent_memory_records ORDER BY legacy_key"
    rows = [tuple(r) for r in world.env.query(sql)]
    held = [
        (r["legacy_key"], r["kind"], r["confidence"], r["status"], r["body"], r["title"])
        for r in world.env.query(sql)
    ]
    assert held == [
        (f"{AGENT}:plan", "fact", "unknown", "active", "second", "plan"),
        (f"{AGENT}:seed", "fact", "unknown", "active", "7", "seed"),
        ("physics:plan", "fact", "unknown", "active", "theirs", "plan"),
    ]
    assert _import(world) == {"imported": 0, "refreshed": 0, "unchanged": 3}
    connection = _connect(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        migrate_agent_memory_schema(connection)
        connection.execute("COMMIT")
    finally:
        connection.close()
    # Repeating that one step recorded its own version, so the later ones run again.
    assert migrate_database(path, _connect) == LATEST_SCHEMA_VERSION
    assert [tuple(r) for r in world.env.query(sql)] == rows
    assert world.env.query("SELECT count(*) FROM agent_memory_revisions")[0][0] == 3
    assert world.env.query("SELECT count(*) FROM events")[0][0] == events
    # The route that reads the mirror is unchanged, and the records are served beside it.
    mirrored = world.listed(f"{world.base}/agent-memory")["entries"]
    assert sorted(e["value"] for e in mirrored) == ["7", "second", "theirs"]
    assert sorted(world.titles()) == ["plan", "plan", "seed"]


def test_a_repeated_import_takes_new_values_but_never_undoes_a_change(world):
    world.mirror(("a", "1", 1), ("b", "1", 1), ("c", "1", 1))
    owner = world.env.human("person")
    assert world.store.import_legacy(owner, world.project, "i1")[1]["imported"] == 3
    ids = {r["title"]: r["memory_id"] for r in world.listed(world.records)["records"]}
    change = {"expected_revision": 1, "body": "edited"}
    world.send("POST", f"/{ids['b']}/owner-edit", change, who="owner")
    world.send("DELETE", f"/{ids['c']}", who="owner")
    world.mirror(("a", "2", 2), ("b", "2", 2), ("c", "2", 2))
    counts = world.store.import_legacy(owner, world.project, "i2")[1]
    assert counts == {"imported": 0, "refreshed": 1, "unchanged": 2}
    bodies = [world.get(ids[name])["body"] for name in "abc"]
    assert bodies == ["2", "edited", ""]
    with pytest.raises(Forbidden):
        world.store.import_legacy(world.env.agent(name="host"), world.project, "i3")


def test_fresh_and_migrated_schemas_are_identical(tmp_path):
    paths = {}
    for name in ("fresh", "migrated"):
        initialize_state(tmp_path / name)
        paths[name] = tmp_path / name / "tessera.sqlite3"
    _to_104(paths["migrated"])
    assert _objects(paths["migrated"]) != _objects(paths["fresh"])
    assert migrate_state(tmp_path / "migrated") == LATEST_SCHEMA_VERSION
    assert _objects(paths["migrated"]) == _objects(paths["fresh"])
    assert not any("VIRTUAL" in (sql or "").upper() for *_, sql in _objects(paths["fresh"])[1])


def test_the_change_log_is_append_only(world):
    world.make()
    for statement in (
        "UPDATE agent_memory_revisions SET actor_role='owner'",
        "DELETE FROM agent_memory_revisions",
    ):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            world.env.execute(statement)
