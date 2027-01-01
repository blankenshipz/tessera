"""Who sees a proposed private plan in the owner inbox: the instance owner only. For anyone else,
its proposer included, the item does not exist. Everything is synthetic."""

from __future__ import annotations

import json
import secrets
import sqlite3
from types import SimpleNamespace

import pytest
from owner_inbox_world import InboxClient
from test_research_experiments import (
    _agent,
    _clean_modules,  # noqa: F401 - fixture
    _post,
    _synthetic_experiment,
    _world,
    content,
)
from test_trading_owner_visibility import _approver, _child_of, _person, _session

from tessera_control import owner_alerts, owner_inbox, plan_ref_visibility, research_module_commands
from tessera_control.store import Forbidden

KIND = "experiment_or_module_change"
TITLE, REASON = "Synthetic private title", "synthetic private reason"
OPEN_TITLE = "Synthetic open title"
OWNERS = ["root owner", "owner session"]
# A smoke approver's own credential is refused by the routes; a session issued below it is not.
OTHERS = ["person", "proposing person", "below the approver"]


class World:
    def __init__(self, tmp_path):
        self.env, self.client, self.owner, _human = _world(tmp_path)
        self.project = self.env.project["id"]
        self.root = {"Authorization": self.owner["Authorization"]}
        self.agent = _agent(self.env, ["experiments:read", "experiments:propose"], "proposer")
        self.person = _person(self.client, self.owner)
        # The agent's credential is bound to the project, so its items are in the project's inbox.
        self.private = self.propose(self.agent, TITLE, private=True)
        self.open = self.propose(self.agent, OPEN_TITLE, private=False)

    def post(self, path, body, headers):
        answer = _post(self.client, path, body, headers, secrets.token_hex(8))
        assert answer.status_code in (200, 201), answer.text
        return answer.json()

    def propose(self, headers, title, *, private):
        """A proposed version. Only a later version has a reason, so a private plan's first one
        is rejected to make room for it."""
        over = {"extensions": {"synthetic": _synthetic_experiment()}} if private else {}
        body = {"content": content(title=title, **over)}
        made = self.post("/experiments", body, headers)
        experiment, version = made["id"], made["version"]
        if private:
            digest = {"expected_content_digest": version["content_digest"]}
            self.post(f"/experiments/versions/{version['id']}/reject", digest, self.owner)
            body["reason"] = REASON
            version = self.post(f"/experiments/{experiment}/versions", body, headers)
        return SimpleNamespace(
            experiment=experiment,
            version=version["id"],
            digest=version["content_digest"],
            item_id=f"{KIND}:{version['id']}",
        )

    def headers(self, who):
        return {
            "root owner": lambda: self.owner,
            "owner session": lambda: _session(self.client, self.owner),
            "person": lambda: self.person,
            "proposing person": lambda: self.person,
            "below the approver": lambda: _child_of(
                self.env, self.client.app.state.store, _approver(self.env)
            ),
        }[who]()

    def routes(self):
        return ("/inbox", f"/projects/{self.project}/inbox")

    def inbox(self, headers):
        return InboxClient(self.client, headers)

    def status(self, plan):
        (row,) = self.env.query(
            "SELECT status FROM experiment_definition_versions WHERE id=?", plan.version
        )
        return row["status"]


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def _names(plan):
    return (plan.experiment, plan.version, plan.digest, TITLE, REASON)


def _assert_hidden(world, answer, *plans):
    for plan in plans or (world.private,):
        assert not [name for name in _names(plan) if name in answer.text]


def _ids(body):
    return {item["item_id"] for item in body["items"]}


@pytest.mark.parametrize("who", OWNERS)
def test_the_owner_sees_the_whole_item_in_both_routes(world, who):
    inbox = world.inbox(world.headers(who))
    for path in world.routes():
        body = inbox.listed(path)
        assert _ids(body) == {world.private.item_id, world.open.item_id}
        assert body["counts"]["by_kind"][KIND] == body["counts"]["total"] == 2
        item = next(i for i in body["items"] if i["item_id"] == world.private.item_id)
        assert item["subject"] == {"kind": "experiment_version", "id": world.private.version}
        assert item["subject_digest"] == world.private.digest
        assert (item["agent_text"]["title"], item["agent_text"]["reason"]) == (TITLE, REASON)


def test_the_root_owner_needs_no_label_to_see_it(world):
    for path in world.routes():
        assert world.private.item_id in _ids(world.inbox(world.root).listed(path))


@pytest.mark.parametrize("who", OTHERS)
def test_anyone_else_gets_neither_the_item_nor_its_count(world, who):
    headers = world.headers(who)
    plans = [world.private]
    if who == "proposing person":
        plans.append(world.propose(headers, TITLE, private=True))
    shown = {item["item_id"]: item for item in world.inbox(world.owner).listed("/inbox")["items"]}
    for path in world.routes():
        # One item per page: a hidden item must leave no gap, no extra page and no cursor.
        for filters in ({}, {"limit": 1}, {"kind": KIND}, {"include_snoozed": True}):
            answer = world.client.get(path, params=filters, headers=headers)
            assert answer.status_code == 200, answer.text
            _assert_hidden(world, answer, *plans)
            body = answer.json()
            # An experiment without an extension is unchanged.
            assert body["items"] == [shown[world.open.item_id]]
            assert body["counts"]["by_kind"][KIND] == body["counts"]["total"] == 1
            assert body["next_cursor"] is None and body["sources_unavailable"] == []


@pytest.mark.parametrize("who", OTHERS)
def test_no_item_route_tells_a_hidden_item_from_an_absent_one(world, who):
    headers = world.headers(who)
    plan = world.private
    if who == "proposing person":
        plan = world.propose(headers, TITLE, private=True)
    decision = {"subject_digest": plan.digest, "expected_revision": 1, "message": "no"}
    for verb, body in (
        ("acknowledge", None),
        ("snooze", {"snoozed_until": "2999-01-01T00:00:00Z"}),
        ("decide", {**decision, "action": "lock"}),
        ("decide", {**decision, "action": "reject"}),
        ("decide", {**decision, "action": "steer", "subject_digest": "0" * 64}),
    ):
        found = [
            world.inbox(headers).call("POST", f"/inbox/{item_id}/{verb}", body)
            for item_id in (plan.item_id, f"{KIND}:absent")
        ]
        assert [answer.status_code for answer in found] == [404, 404], found[0].text
        assert found[0].json()["detail"] == found[1].json()["detail"]
        _assert_hidden(world, found[0], plan)
    assert world.status(plan) == "proposed"
    assert world.env.query("SELECT * FROM owner_inbox_state") == []


@pytest.mark.parametrize("who", ["agent", "read-only agent", "approver"])
def test_an_agent_or_smoke_approver_is_refused_every_route(world, who):
    headers = {
        "agent": lambda: world.agent,
        "read-only agent": lambda: _agent(world.env, ["experiments:read"], "reader"),
        "approver": lambda: _approver(world.env),
    }[who]()
    decision = {"action": "lock", "subject_digest": world.private.digest, "expected_revision": 1}
    item = f"/inbox/{world.private.item_id}"
    for method, path, body in (
        *(("GET", path, None) for path in world.routes()),
        ("POST", f"{item}/acknowledge", None),
        ("POST", f"{item}/snooze", {"snoozed_until": "2999-01-01T00:00:00Z"}),
        ("POST", f"{item}/decide", decision),
    ):
        answer = world.inbox(headers).call(method, path, body)
        assert answer.status_code == 403, answer.text
        _assert_hidden(world, answer)
    assert world.status(world.private) == "proposed"


def test_the_inbox_itself_hides_it_from_a_smoke_approver(world):
    """Without the routes' own refusal, as an in-process caller reads it."""
    store = world.client.app.state.store
    token = _approver(world.env)["Authorization"].removeprefix("Bearer ")
    approver = store.authenticate(token)
    for project in (None, world.project):
        body = owner_inbox.list_inbox(store, approver, project)
        assert _ids(body) == {world.open.item_id} and body["counts"]["total"] == 1
    with pytest.raises(Forbidden, match="smoke_grant_approval_only"):
        owner_inbox.acknowledge_item(store, approver, world.private.item_id)


@pytest.mark.parametrize("who", OWNERS)
@pytest.mark.parametrize(("action", "status"), [("lock", "locked"), ("reject", "rejected")])
def test_the_owner_still_marks_and_decides_it(world, who, action, status):
    inbox = world.inbox(world.headers(who))
    marked = inbox.post(f"/inbox/{world.private.item_id}/acknowledge", None)
    assert marked["state"] == "acknowledged" and marked["subject_digest"] == world.private.digest
    first = inbox.decide(marked, action, key="same-key", message="read it")
    assert first.status_code == 200, first.text
    assert world.status(world.private) == status
    again = inbox.decide(marked, action, key="same-key", message="read it")
    assert (again.status_code, again.json()) == (200, first.json())


def test_a_decision_is_not_replayed_once_the_experiment_is_private(world):
    """A non-owner decides an open experiment, which then gains a module extension."""
    inbox = world.inbox(world.headers("below the approver"))
    item = inbox.one(KIND)
    first = inbox.decide(item, "reject", key="same-key", message="no")
    assert first.status_code == 200, first.text
    assert inbox.decide(item, "reject", key="same-key", message="no").json() == first.json()
    plan = content(title=TITLE, extensions={"synthetic": _synthetic_experiment()})
    world.post(
        f"/experiments/{world.open.experiment}/versions",
        {"content": plan, "reason": REASON},
        world.agent,
    )
    again = inbox.decide(item, "reject", key="same-key", message="no")
    assert again.status_code == 404
    _assert_hidden(world, again, world.open)
    assert inbox.items(KIND) == []


def _boom(*_args, **_kwargs):
    raise sqlite3.OperationalError("synthetic failure")


@pytest.mark.parametrize("result", ["raises", 1, "yes", None])
def test_only_an_exact_true_from_the_owner_check_shows_it(world, monkeypatch, result):
    check = _boom if result == "raises" else lambda *_args: result
    monkeypatch.setattr(research_module_commands, "owner_reader", check)
    for headers in (world.owner, world.person):
        for path in world.routes():
            answer = world.client.get(path, headers=headers)
            _assert_hidden(world, answer)
            assert _ids(answer.json()) == {world.open.item_id}


def test_an_experiment_that_cannot_be_checked_is_hidden(world, monkeypatch):
    monkeypatch.setattr(plan_ref_visibility, "experiment_versions", _boom)
    for path in world.routes():
        assert world.inbox(world.person).listed(path)["items"] == []
        assert len(world.inbox(world.owner).listed(path)["items"]) == 2


def test_the_health_alert_counts_only_what_its_reader_may_see(world):
    store = world.client.app.state.store
    for headers, count in ((world.owner, 2), (world.person, 1)):
        principal = store.authenticate(headers["Authorization"].removeprefix("Bearer "))
        (alert,) = owner_alerts._inbox_alerts(store, principal)
        assert alert["count"] == count
        assert world.private.version not in json.dumps(alert)
