"""Who sees the Trading module's owner-only config on the module routes: the instance owner only.
Everyone else keeps the module's status and mode. Everything is synthetic."""

from __future__ import annotations

import contextlib
import copy
import json
import sqlite3

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from owner_inbox_world import InboxClient
from synthetic_module_fixture import insert_locked_synthetic_plan, install_synthetic
from test_research_module_governance import _agent, _delegated, _delegation, _post
from test_trading_owner_visibility import _approver, _child_of, _person, _session
from trading_package import insert_locked_trading_plan, install_trading, trading_plan_content

from tessera_control import owner_inbox
from tessera_control.api import create_app
from tessera_control.approval_trust import DESKTOP_OWNER_LABEL
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.module_config_visibility import (
    visible_module,
    visible_project_module,
    visible_record,
)
from tessera_control.project_modules import activate_project_module, list_project_modules
from tessera_control.research_data_commands import ResearchDataStore
from tessera_control.research_modules import reset_modules
from tessera_control.store import Forbidden, Store

MODULE = "tessera.trading"
RULE = {"actions": ["enable", "disable", "configure"], "module_ids": [MODULE]}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    reset_modules()
    reset_metric_categories()
    install_synthetic(monkeypatch)
    install_trading(monkeypatch)
    yield
    reset_modules()
    reset_metric_categories()


class World:
    def __init__(self, tmp_path):
        self.env = Env(tmp_path)
        self.app = create_app(self.env.state)
        self.client = TestClient(self.app, raise_server_exceptions=False)
        name, value = (self.env.state / "owner.header").read_text().strip().split(": ", 1)
        self.root = {name: value}
        self.owner = {**self.root, "X-Tessera-Automation": DESKTOP_OWNER_LABEL}
        waiver = {"seal_waiver": "Synthetic test: nothing is sealed."}
        self.ref = insert_locked_trading_plan(
            self.env.state / "tessera.sqlite3",
            sealed_holdout=trading_plan_content()["sealed_holdout"] | waiver,
        )
        self.config = {"experiment_ref": self.ref}
        self.keys = 0

    def post(self, path, body, headers, key=None):
        self.keys += 1
        return _post(self.client, path, body, headers, key or f"visibility-{self.keys}")

    def propose(self, action, headers, body=None, key=None):
        answer = self.post(f"/modules/{MODULE}/{action}", body or {}, headers, key)
        assert answer.status_code == 201, answer.text
        return answer

    def decide(self, verb, proposal, headers, key=None):
        body = {"expected_proposal_digest": proposal["proposal_digest"]}
        answer = self.post(f"/modules/proposals/{proposal['id']}/{verb}", body, headers, key)
        assert answer.status_code == 200, answer.text
        return answer

    def enable(self, config=None):
        proposal = self.propose("enable", self.owner, {"config": config or self.config}).json()
        self.decide("approve", proposal, self.owner)
        return proposal

    def get(self, path, headers):
        answer = self.client.get(path, headers=headers)
        assert answer.status_code == 200, answer.text
        return answer

    def rows(self, sql, *args):
        with contextlib.closing(sqlite3.connect(self.env.state / "tessera.sqlite3")) as connection:
            return [row[0] for row in connection.execute(sql, args)]

    def store_config(self, text):
        with contextlib.closing(sqlite3.connect(self.env.state / "tessera.sqlite3")) as connection:
            with connection:
                connection.execute("UPDATE research_module_state SET config_json=?", (text,))

    def hidden(self, answer):
        """Neither half of the plan reference is anywhere in the answer."""
        for part in self.ref.split("@"):
            assert part not in answer.text
        return answer.json()

    def withheld(self, answer):
        return self.withheld_record(self.hidden(answer))

    @staticmethod
    def withheld_record(record):
        assert record["config"] == {} and record["config_withheld"] is True
        return record


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def _reads(world, headers, decided, pending):
    """Every config record each read route returns, and the answers."""
    answers = {
        path: world.get(path, headers)
        for path in (
            "/modules",
            f"/modules/{MODULE}",
            "/modules/proposals",
            f"/modules/proposals/{decided}",
            f"/modules/proposals/{pending}",
        )
    }
    bodies = [answer.json() for answer in answers.values()]
    listed, status, proposals, old, new = bodies
    (entry,) = [item for item in listed["modules"] if item["module_id"] == MODULE]
    assert len(proposals["proposals"]) == 2
    records = [
        entry["state"],
        *listed["pending_proposals"],
        status["state"],
        *status["pending_proposals"],
        *proposals["proposals"],
        old,
        new,
    ]
    assert len(records) == 8
    return answers, records


def test_reads_show_the_plan_reference_to_the_owner_only(world):
    decided = world.enable()["id"]
    pending = world.propose("disable", world.owner).json()["id"]
    client, env = world.client, world.env
    person, approver = _person(client, world.root), _approver(env)
    store = ResearchDataStore(env.state)

    full = {}
    for headers in (world.root, world.owner, _session(client, world.root)):
        answers, records = _reads(world, headers, decided, pending)
        for record in records:
            assert record["config"] == world.config and "config_withheld" not in record
        full = records

    for headers in (
        person,
        _child_of(env, store, person),
        approver,
        _child_of(env, store, approver),
        _agent(env, ["modules:read"], "module-reader"),
    ):
        answers, records = _reads(world, headers, decided, pending)
        for answer in answers.values():
            world.hidden(answer)
        for record, shown in zip(records, full, strict=True):
            assert record["config"] == {} and record["config_withheld"] is True
            # Everything else a module screen or a decision needs is unchanged.
            for key in shown.keys() - {"config", "impact"}:
                assert record[key] == shown[key], key


def test_data_only_mode_is_shown_to_everyone_without_a_withheld_mark(world):
    world.enable({"mode": "data_only"})
    state = world.get(f"/modules/{MODULE}", _person(world.client, world.root)).json()["state"]
    assert state["config"] == {"mode": "data_only"} and "config_withheld" not in state


def test_proposing_returns_no_stored_reference_and_neither_does_a_replay(world):
    """``disable`` and a config-less ``enable`` copy the stored config into the answer, and a
    proposer needs no read scope."""
    proposer = _agent(world.env, ["modules:propose"], "proposer")
    own = world.withheld(
        world.propose("enable", proposer, {"config": world.config}, key="own")
    )  # also its own proposal
    replayed = world.propose("enable", proposer, {"config": world.config}, key="own")
    assert world.withheld(replayed) == own
    # Only the answer is filtered: the proposal and the recorded response keep the config.
    sql = "SELECT config_json FROM research_module_proposals WHERE id=?"
    assert json.loads(world.rows(sql, own["id"])[0]) == world.config
    (recorded,) = world.rows("SELECT response_json FROM idempotency WHERE idempotency_key='own'")
    assert json.loads(recorded)["config"] == world.config

    world.decide("approve", own, world.owner)
    first = world.withheld(world.propose("disable", proposer, key="off"))
    assert world.withheld(world.propose("disable", proposer, key="off")) == first
    closed = world.withheld(world.decide("withdraw", first, proposer, key="close"))
    assert closed["approval_class"] == "withdrawn"
    assert world.withheld(world.decide("withdraw", first, proposer, key="close")) == closed

    off = world.propose("disable", world.owner).json()
    world.decide("approve", off, world.owner)
    world.withheld(world.propose("enable", proposer))


def test_the_owners_writes_and_replays_keep_the_full_config(world):
    session = _session(world.client, world.root)
    for headers, verb in ((world.owner, "reject"), (session, "approve")):
        sent = {"config": world.config}
        proposal = world.propose("enable", headers, sent, key=f"p-{verb}").json()
        assert proposal["config"] == world.config
        assert world.propose("enable", headers, sent, key=f"p-{verb}").json() == proposal
        for _ in range(2):
            decided = world.decide(verb, proposal, headers, key=f"d-{verb}").json()
            assert decided["config"] == world.config and "config_withheld" not in decided


@pytest.mark.parametrize("decision", ["approved", "rejected"])
def test_a_delegated_decision_and_its_replay_are_filtered(world, decision):
    proposal = world.propose("enable", world.owner, {"config": world.config}).json()
    decider = _agent(world.env, ["modules:decide_delegated"], "decider")
    delegation = _delegation(world.env, "rule", module_rule=RULE)["id"]
    for _ in range(2):
        answer = _delegated(world.client, proposal, delegation, decider, "decide", decision)
        assert answer.status_code == 200, answer.text
        assert world.withheld(answer)["status"] == decision
    if decision == "approved":
        (stored,) = world.rows("SELECT config_json FROM research_module_state")
        assert json.loads(stored) == world.config


def test_a_stored_config_that_no_longer_validates_is_not_quoted(world):
    world.enable()
    world.store_config(json.dumps({**world.config, "later_key": world.ref}))
    proposer = _agent(world.env, ["modules:propose", "modules:read"], "proposer")
    path = f"/modules/{MODULE}/configure"
    refused = world.post(path, {}, proposer)
    assert refused.status_code >= 400
    assert "does not match the installed schema" in world.hidden(refused)["detail"]
    # The validator shortens long values, so look for any part of a reference.
    assert "rexp_" not in refused.text and "input_value" not in refused.text
    assert "input_value='rexp_" in world.post(path, {}, world.owner).text
    world.withheld(world.propose("disable", proposer))


def test_an_unknown_reader_is_not_the_owner(world, monkeypatch):
    world.enable()

    class Broken:
        def __init__(self, answer):
            self.answer = answer

        def reads_as_owner(self, _actor):
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

    locked = sqlite3.OperationalError("database is locked")
    for store in (None, Broken(Forbidden("synthetic")), Broken(locked), Broken(1)):
        monkeypatch.setattr(world.app.state, "research_data", store)
        world.hidden(world.get("/modules", world.owner))
        world.withheld(world.propose("disable", world.owner))


def test_access_refusals_are_unchanged(world):
    world.enable()
    assert world.client.get("/modules").status_code == 401
    unscoped = _agent(world.env, ["data:read"], "unscoped")
    assert world.client.get("/modules", headers=unscoped).status_code == 403
    assert world.post(f"/modules/{MODULE}/disable", {}, _approver(world.env)).status_code == 403


def test_another_modules_config_is_unchanged(world):
    config = {"experiment_ref": insert_locked_synthetic_plan(world.env.state / "tessera.sqlite3")}
    proposer = _agent(world.env, ["modules:propose"], "proposer")
    answer = world.post("/modules/tessera.synthetic/enable", {"config": config}, proposer)
    assert answer.status_code == 201, answer.text
    assert answer.json()["config"]["experiment_ref"] == config["experiment_ref"]
    assert "config_withheld" not in answer.json()


@pytest.mark.parametrize(
    ("config", "shown"),
    [
        ({"mode": "data_only", "later_key": "x"}, {"mode": "data_only"}),
        ({"mode": "rexp_x"}, {}),
        ({"mode": ["data_only"]}, {}),
        ({"later_key": None}, {}),
        (["rexp_x"], {}),
        ("rexp_x", {}),
        (None, {}),
    ],
)
def test_unlisted_and_malformed_config_is_withheld_without_changing_the_record(config, shown):
    record = {"module_id": MODULE, "config": config, "revision": 3}
    entry = {"module_id": MODULE, "state": record, "pending_proposals": [record]}
    before = copy.deepcopy(entry)
    expected = {**record, "config": shown, "config_withheld": True}
    assert visible_record(record, owner=False) == expected
    assert visible_module(entry, owner=False) == {
        **entry,
        "state": expected,
        "pending_proposals": [expected],
    }
    assert entry == before
    assert visible_record(record, owner=True) == record


# -- inbox ------------------------------------------------------------------------------------


def _inbox_item(world, headers, path="/inbox"):
    answer = world.get(path, headers)
    (item,) = [
        item for item in answer.json()["items"] if item["kind"] == "experiment_or_module_change"
    ]
    return answer, item


def test_the_inbox_shows_the_plan_reference_to_the_owner_only(world):
    """In the instance list, in a project's list and in the answers of both marks."""
    project = world.env.project["id"]
    session, person = _session(world.client, world.root), _person(world.client, world.root)
    child = _child_of(world.env, ResearchDataStore(world.env.state), person)
    proposer = _agent(world.env, ["modules:propose"], "proposer")
    world.propose("enable", proposer, {"config": world.config})
    with contextlib.closing(sqlite3.connect(world.env.state / "tessera.sqlite3")) as connection:
        with connection:  # a proposer limited to one project puts the item in that project's list
            connection.execute(
                "UPDATE credentials SET project_id=? WHERE id=("
                "SELECT created_credential_id FROM research_module_proposals)",
                (project,),
            )
    until = {"snoozed_until": "2999-01-01T00:00:00+00:00"}
    for path in ("/inbox", f"/projects/{project}/inbox"):
        _, full = _inbox_item(world, session, path)
        assert full["agent_text"]["config"] == world.config
        assert "config_withheld" not in full["agent_text"]
        for headers in (person, child):
            answer, item = _inbox_item(world, headers, path)
            world.hidden(answer)
            assert item["agent_text"]["config"] == {}
            assert item["agent_text"]["config_withheld"] is True
            for key in full.keys() - {"agent_text"}:
                assert item[key] == full[key], key
    mark = f"/inbox/{full['item_id']}"
    for verb, body in (("acknowledge", {}), ("snooze", until)):
        answer = world.post(f"{mark}/{verb}", body, person)
        assert answer.status_code == 200, answer.text
        assert world.hidden(answer)["agent_text"]["config_withheld"] is True
        answer = world.post(f"{mark}/{verb}", body, session)
        assert answer.json()["agent_text"]["config"] == world.config


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_an_inbox_decision_and_its_replay_follow_the_reader(world, monkeypatch, action):
    session, person = _session(world.client, world.root), _person(world.client, world.root)
    world.propose("enable", world.owner, {"config": world.config})
    _, item = _inbox_item(world, session)
    refused = InboxClient(world.client, person).decide(item, action)
    assert refused.status_code == 403
    world.hidden(refused)

    inbox = InboxClient(world.client, session)
    first = inbox.decide(item, action, key="decide")
    assert first.status_code == 200, first.text
    assert first.json()["result"]["config"] == world.config
    assert inbox.decide(item, action, key="decide").json() == first.json()
    # The recorded answer is the full one, so a replay is filtered for its reader as well.
    monkeypatch.setattr(world.app.state, "research_data", _Lost())
    replay = inbox.decide(item, action, key="decide")
    assert replay.status_code == 200, replay.text
    world.withheld_record(world.hidden(replay)["result"])


class _Lost:
    def reads_as_owner(self, _actor):
        raise sqlite3.OperationalError("database is locked")


def test_a_direct_inbox_caller_gets_the_same_view(world):
    """Without the API's store instances, as the alerts call it."""
    world.propose("enable", world.owner, {"config": world.config})
    store = Store(world.env.state)
    for headers, shown in (
        (_session(world.client, world.root), world.config),
        (_person(world.client, world.root), {}),
    ):
        actor = store.authenticate(headers["Authorization"].removeprefix("Bearer "))
        (item,) = owner_inbox.list_inbox(store, actor, kind="experiment_or_module_change")["items"]
        assert item["agent_text"]["config"] == shown


# -- a project's modules ----------------------------------------------------------------------


def test_project_modules_show_the_plan_reference_to_the_owner_only(world):
    env, client = world.env, world.client
    path = f"/projects/{env.project['id']}/modules"
    activate = f"{path}/{MODULE}/activate"
    session, person = _session(client, world.root), _person(client, world.root)
    approver = _approver(env)
    env.agent(name="plain")
    plain = {"Authorization": "Bearer synthetic-plain-token-" + "x" * 30}
    sent = {"config": world.config}

    created = world.post(activate, sent, session, key="owner")
    assert created.status_code == 201, created.text
    full = created.json()
    assert json.loads(full["config_json"]) == world.config and "config_withheld" not in full
    assert world.post(activate, sent, session, key="owner").json() == full
    for headers in (world.root, session):
        assert world.get(path, headers).json()["modules"] == [full]

    reduced = {**full, "config_json": "{}", "config_withheld": True}
    for headers in (person, _child_of(env, ResearchDataStore(env.state), person), approver, plain):
        assert world.hidden(world.get(path, headers))["modules"] == [reduced]
    # Activating an active module returns its stored config, also when the caller sent none.
    for key, body in (("none", {}), ("same", sent)):
        for _ in range(2):
            answer = world.post(activate, body, person, key=key)
            assert answer.status_code == 200, answer.text
            assert world.hidden(answer) == reduced
    # Only the answers are filtered: the row and the recorded responses keep the config.
    assert json.loads(world.rows("SELECT config_json FROM project_modules")[0]) == world.config
    for key in ("none", "same"):
        (recorded,) = world.rows(
            "SELECT response_json FROM idempotency WHERE idempotency_key=?", key
        )
        assert json.loads(recorded) == full


def test_direct_project_module_callers_get_the_same_view(world):
    store, project = Store(world.env.state), world.env.project["id"]
    seen = {}
    for name, headers in (
        ("owner", _session(world.client, world.root)),
        ("person", _person(world.client, world.root)),
    ):
        actor = store.authenticate(headers["Authorization"].removeprefix("Bearer "))
        _, record = activate_project_module(store, actor, project, MODULE, name, world.config)
        assert list_project_modules(store, actor, project) == [record]
        seen[name] = record
    assert json.loads(seen["owner"]["config_json"]) == world.config
    assert seen["person"] == {**seen["owner"], "config_json": "{}", "config_withheld": True}


def test_project_modules_fail_closed_and_keep_public_config(world, monkeypatch):
    path = f"/projects/{world.env.project['id']}/modules"
    session, person = _session(world.client, world.root), _person(world.client, world.root)
    sent = {"config": {"mode": "data_only"}}
    shown = world.post(f"{path}/{MODULE}/activate", sent, person).json()
    assert json.loads(shown["config_json"]) == {"mode": "data_only"}
    assert "config_withheld" not in shown
    assert world.get(path, person).json()["modules"] == [shown]

    world.post(f"{path}/{MODULE}/activate", {"config": world.config}, session)
    monkeypatch.setattr(ResearchDataStore, "reads_as_owner", _Lost.reads_as_owner)
    (row,) = world.hidden(world.get(path, session))["modules"]
    assert row["config_json"] == "{}" and row["config_withheld"] is True


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ('{"mode":"data_only","later_key":"rexp_x"}', '{"mode":"data_only"}'),
        ('{"experiment_ref":', "{}"),
        ('["rexp_x"]', "{}"),
        ("null", "{}"),
    ],
)
def test_unlisted_and_undecodable_project_config_is_withheld(text, shown):
    record = {"module_id": MODULE, "config_json": text}
    expected = {"module_id": MODULE, "config_json": shown, "config_withheld": True}
    assert visible_project_module(record, owner=False) == expected
    assert visible_project_module(record, owner=True) is record
    none = {"module_id": MODULE, "config_json": None}
    assert visible_project_module(none, owner=False) is none
    other = {"module_id": "tessera.synthetic", "config_json": text}
    assert visible_project_module(other, owner=False) is other
