"""Deciding from the inbox runs the record's own command, once, on the item as it was read."""
# ruff: noqa: F401, F811

from __future__ import annotations

import json
import sqlite3
import time
from types import SimpleNamespace

import pytest
from owner_inbox_world import AGENT, InboxClient, InboxWorld, ahead
from test_agent_authority import post as agent_post
from test_agent_authority import prepared
from test_delegated_decisions import GateHarness
from test_delegation_rules import _rule
from test_research_experiments import _clean_modules, content
from test_research_module_governance import _world as module_world
from test_review_job_tier_approval import tier_grant
from test_review_jobs import job
from test_review_jobs import world as review_world
from test_self_approval import Api

from tessera_control import owner_inbox, trading_plugins
from tessera_control.delegated_decisions import DelegationRefused
from tessera_control.store import Forbidden


@pytest.fixture
def w(tmp_path):
    return InboxWorld(tmp_path)


def _status(w, campaign):
    return w.env.query("SELECT status FROM campaigns WHERE id=?", campaign["id"])[0][0]


def _item(w, kind, subject_id):
    return next(i for i in w.items(kind) if i["subject"]["id"] == subject_id)


def _refused(response, code):
    assert response.status_code == 409, response.text
    assert response.json()["code"] == code


# -- the same record and events as the original route ------------------------------------------


def test_an_approval_is_recorded_as_by_the_approve_route(w):
    direct, inbox = w.campaign("direct"), w.campaign("inbox")
    start = w.head()
    w.post(
        f"/campaigns/{direct['id']}/approve",
        {"expected_revision": direct["revision"], "expected_spec_digest": direct["spec_digest"]},
    )
    expected, start = w.events_after(start), w.head()
    decided = w.decide(_item(w, "campaign_approval", inbox["id"]), "approve")
    assert decided.status_code == 200, decided.text
    assert decided.json()["settled"] is True
    assert decided.json()["result"]["id"] == inbox["id"]
    assert expected and w.events_after(start) == expected
    rows = [
        dict(w.env.query("SELECT * FROM campaign_approvals WHERE campaign_id=?", c["id"])[0])
        for c in (direct, inbox)
    ]
    for name in ("approving_principal_id", "decision_class", "delegation_id"):
        assert rows[0][name] == rows[1][name], name
    assert _status(w, direct) == _status(w, inbox)


def test_an_answer_is_recorded_as_by_the_answer_route(w):
    w.report("r-1", "r-2")
    w.ask("r-1")
    w.ask("r-2")
    start = w.head()
    w.post(f"{w.base}/agent-runs/r-1/questions/q1/answer", {"answer": "seed 7"})
    expected, start = w.events_after(start), w.head()
    decided = w.decide(_item(w, "agent_question", "r-2"), "answer", message="seed 7")
    assert decided.status_code in (200, 201), decided.text
    assert expected and w.events_after(start) == expected
    assert w.items("agent_question") == []


def test_a_resolution_is_recorded_as_by_the_resolve_route(w):
    direct, inbox = w.direction("direct"), w.direction("inbox")
    start = w.head()
    w.post(
        "/interaction/decisions/resolve",
        {"decision_id": direct["id"], "expected_revision": 1, "decision": "approve"},
    )
    expected, start = w.events_after(start), w.head()
    assert w.decide(w.one("decision_request"), "approve").status_code == 200
    assert expected and w.events_after(start) == expected
    rows = w.env.query("SELECT id, status, revision, resolved_by_principal_id "
                       "FROM decision_requests")  # fmt: skip
    found = {row["id"]: tuple(row)[1:] for row in rows}
    assert found[direct["id"]] == found[inbox["id"]]


def test_a_request_to_the_owner_is_resolved_with_the_owners_words(w):
    made = w.request(headers=w.host)
    decided = w.decide(w.one("decision_request"), "answer", message="use the smaller one")
    assert decided.status_code == 200, decided.text
    row = w.env.query(
        "SELECT * FROM owner_decision_requests WHERE request_id=?", made["request_id"]
    )[0]
    assert (row["state"], row["resolution_action"]) == ("resolved", "answer")
    assert row["resolution_message"] == "use the smaller one"
    assert row["resolved_by"] == w.env.human("person")["id"]
    (event,) = w.env.events("owner_decision.resolved")
    assert event["payload"]["request_id"] == made["request_id"]
    assert event["payload"]["claimed_subject_digest"] == "digest-one"
    assert event["payload"]["subject_digest"] == decided.json()["result"]["subject_digest"]
    assert event["payload"]["subject_digest"] != "digest-one"
    assert w.items("decision_request") == []


# -- a request that lapses at its deadline ----------------------------------------------------

PAST = "2026-01-01T00:00:00Z"


def _lapse(w, *made):
    for each in made:
        w.env.execute(
            "UPDATE owner_decision_requests SET deadline=? WHERE request_id=?",
            PAST,
            each["request_id"],
        )


def _request_row(w, made):
    sql = "SELECT * FROM owner_decision_requests WHERE request_id=?"
    return w.env.query(sql, made["request_id"])[0]


def _assert_expired(w, made):
    row = _request_row(w, made)
    assert (row["state"], row["revision"]) == ("expired", 2)
    unresolved = ("resolution_action", "resolution_message", "resolved_by", "resolved_at")
    assert [row[name] for name in unresolved] == [None] * 4
    (event,) = w.env.events("owner_decision.expired")
    assert event["payload"] == {
        "request_id": made["request_id"],
        "cause": "deadline_passed",
        "deadline": PAST,
        "on_timeout": "stop",
    }
    assert w.env.events("owner_decision.resolved") == []


@pytest.mark.parametrize("path", ["list", "decide", "acknowledge"])
def test_a_lapsed_request_is_recorded_as_expired_and_cannot_be_decided(w, path):
    made = w.request(headers=w.host, deadline=ahead(), on_timeout="stop")
    item = w.one("decision_request")
    _lapse(w, made)
    if path == "list":
        assert w.items("decision_request") == []
    elif path == "decide":
        _refused(w.decide(item, "approve"), "item_already_settled")
    else:
        mark = w.call("POST", f"/inbox/{item['item_id']}/acknowledge")
        _refused(mark, "item_already_settled")
    _assert_expired(w, made)
    # Nothing later decides it or records it twice.
    _refused(w.decide(item, "approve"), "item_already_settled")
    assert w.items("decision_request") == []
    _assert_expired(w, made)


def test_an_overdue_request_without_a_fallback_never_expires(w):
    made = w.request(headers=w.host, deadline=ahead())
    _lapse(w, made)
    assert w.one("decision_request")["overdue"] is True
    assert _request_row(w, made)["state"] == "open"
    assert w.env.events("owner_decision.expired") == []


def test_lapsed_requests_expire_with_the_next_request_and_free_the_quota(w):
    fallback = {"headers": w.host, "deadline": ahead(), "on_timeout": "stop"}
    made = [w.request(f"n-{n}", **fallback) for n in range(owner_inbox.MAX_OPEN_REQUESTS_PER_ASKER)]
    _lapse(w, *made)
    w.request("next", headers=w.host)  # past the quota if the lapsed ones counted
    assert {_request_row(w, each)["state"] for each in made} == {"expired"}
    assert len(w.env.events("owner_decision.expired")) == len(made)
    assert [i["agent_text"]["title"] for i in w.items("decision_request")] == ["next"]


def test_a_read_does_not_wait_for_a_busy_database_to_record_a_lapse(w):
    made = w.request(headers=w.host, deadline=ahead(), on_timeout="stop")
    _lapse(w, made)
    writer = sqlite3.connect(w.env.state / "tessera.sqlite3", isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        assert w.items("decision_request") == []  # hidden although it is not recorded yet
        assert time.monotonic() - started < 10
        writer.execute("ROLLBACK")
    finally:
        writer.close()
    assert _request_row(w, made)["state"] == "open"
    assert w.items("decision_request") == []
    _assert_expired(w, made)


def test_no_lapse_is_recorded_while_restored_state_is_held(w):
    made = w.request(headers=w.host, deadline=ahead(), on_timeout="stop")
    _lapse(w, made)
    head = w.head()
    audits = "SELECT count(*) FROM operator_audit_events"
    before = w.env.query(audits)[0][0]
    w.env.execute("UPDATE control_recovery SET state='held_restore' WHERE singleton=1")
    assert w.items("decision_request") == []
    assert _request_row(w, made)["state"] == "open" and w.head() == head
    assert w.env.query(audits)[0][0] == before  # the read was allowed: no denial is recorded


def test_neither_another_tenant_nor_an_agent_records_a_lapse(w):
    made = w.request(headers=w.host, deadline=ahead(), on_timeout="stop")
    _lapse(w, made)
    token = w.env.other_org_human()["token"]
    other = InboxClient(w.client, {"Authorization": f"Bearer {token}"})
    assert other.listed()["items"] == []
    with pytest.raises(Forbidden):
        owner_inbox.list_inbox(w.env.plain, w.env.agent(["loop:pause"], "host"))
    assert _request_row(w, made)["state"] == "open"
    assert w.env.events("owner_decision.expired") == []


# -- replays, stale items, settled items -------------------------------------------------------


def test_a_replayed_key_returns_the_first_result(w):
    w.campaign()
    item = w.one("campaign_approval")
    first = w.decide(item, "approve", key="once")
    head = w.head()
    again = w.decide(item, "approve", key="once")
    assert first.status_code == again.status_code == 200, again.text
    assert again.json() == first.json()
    assert w.head() == head
    assert len(w.env.query("SELECT id FROM campaign_approvals")) == 1


def test_a_used_key_with_another_body_is_refused(w):
    campaign = w.campaign()
    item = w.one("campaign_approval")
    assert w.decide(item, "approve", key="once").status_code == 200
    status = _status(w, campaign)
    assert w.decide(item, "cancel", key="once").status_code == 409
    assert _status(w, campaign) == status


@pytest.mark.parametrize("first", ["inbox", "direct"])
@pytest.mark.parametrize("second", ["inbox", "direct"])
def test_one_key_never_approves_two_campaigns(w, first, second):
    campaigns = [w.campaign("one"), w.campaign("two")]

    def approve(route, campaign, key):
        if route == "inbox":
            return w.decide(_item(w, "campaign_approval", campaign["id"]), "approve", key=key)
        body = {
            "expected_revision": campaign["revision"],
            "expected_spec_digest": campaign["spec_digest"],
        }
        return w.call("POST", f"/campaigns/{campaign['id']}/approve", body, key=key)

    assert approve(first, campaigns[0], "same").status_code == 200
    head = w.head()
    refused = approve(second, campaigns[1], "same")
    assert refused.status_code == 409 and "different campaign" in refused.json()["detail"]
    assert _status(w, campaigns[1]) == "submitted" and w.head() == head
    assert approve(second, campaigns[1], "fresh").status_code == 200


def test_a_key_used_to_cancel_in_the_inbox_may_approve_another_campaign(w):
    one, two = w.campaign("one"), w.campaign("two")
    cancelled = w.decide(_item(w, "campaign_approval", one["id"]), "cancel", key="same")
    assert cancelled.status_code == 200, cancelled.text
    approved = w.decide(_item(w, "campaign_approval", two["id"]), "approve", key="same")
    assert approved.status_code == 200, approved.text


@pytest.mark.parametrize("changed", [{"subject_digest": "0" * 64}, {"expected_revision": 99}])
def test_an_item_that_changed_since_it_was_read_is_refused(w, changed):
    campaign = w.campaign()
    head = w.head()
    _refused(w.decide(w.one("campaign_approval"), "approve", **changed), "item_changed")
    assert _status(w, campaign) == "submitted" and w.head() == head


def test_an_item_settled_by_its_own_route_is_refused(w):
    campaign = w.campaign()
    item = w.one("campaign_approval")
    w.env.approve(campaign)
    head = w.head()
    _refused(w.decide(item, "cancel"), "item_already_settled")
    mark = w.call("POST", f"/inbox/{item['item_id']}/acknowledge")
    _refused(mark, "item_already_settled")
    assert w.head() == head


def test_an_action_the_item_does_not_offer_is_refused(w):
    campaign = w.campaign()
    _refused(w.decide(w.one("campaign_approval"), "answer", message="x"), "action_not_allowed")
    assert _status(w, campaign) == "submitted"


# -- steering ----------------------------------------------------------------------------------


def test_steer_writes_to_the_agent_and_keeps_the_item_open(w):
    w.report("r-1")
    w.ask()
    item, start = w.one("agent_question"), w.head()
    w.post(f"{w.base}/agents/{AGENT}/messages", {"text": "look at the seed list"})
    expected, start = w.events_after(start), w.head()
    steered = w.decide(item, "steer", message="look at the seed list")
    assert steered.status_code in (200, 201), steered.text
    assert steered.json()["settled"] is False
    assert expected and w.events_after(start) == expected
    assert w.one("agent_question") == item


def test_steer_needs_an_agent_and_a_message(w):
    w.campaign()  # submitted by the owner, so no agent is behind it
    item = w.one("campaign_approval")
    assert w.decide(item, "steer", message="hello").status_code >= 400
    assert w.decide(item, "steer", agent=AGENT).status_code >= 400
    assert w.env.events("agent.owner_message") == []


# -- who may decide, and when ------------------------------------------------------------------


def test_nothing_is_decided_while_restored_state_is_held(w):
    campaign = w.campaign()
    item, head = w.one("campaign_approval"), w.head()
    w.env.execute("UPDATE control_recovery SET state='held_restore' WHERE singleton=1")
    assert w.decide(item, "approve").status_code == 403
    assert _status(w, campaign) == "submitted" and w.head() == head


def test_an_agent_credential_cannot_decide(w):
    campaign = w.campaign()
    item, head = w.one("campaign_approval"), w.head()
    refused = w.decide(item, "approve", headers=w.host)
    assert refused.status_code == 403 and refused.json()["code"] == "owner_route_denied"
    assert _status(w, campaign) == "submitted" and w.head() == head


# -- every other kind of record ----------------------------------------------------------------


def _rows(state, sql, *args):
    connection = sqlite3.connect(state / "tessera.sqlite3")
    try:
        return connection.execute(sql, args).fetchall()
    finally:
        connection.close()


def _closures(state):
    found = _rows(
        state, "SELECT payload_json FROM events WHERE event_type='owner_inbox.item_closed'"
    )
    return [json.loads(row[0]) for row in found]


def _decided(response):
    assert response.status_code in (200, 201), response.text
    assert response.json()["settled"] is True
    return response.json()


@pytest.mark.parametrize("decision", ["go", "no_go"])
def test_a_gate_is_decided(tmp_path, decision):
    gate = GateHarness(tmp_path)
    unmapped = gate.delegation(_rule(gate.world, gate.lock, on_pass=None))
    with pytest.raises(DelegationRefused):
        gate.decide(unmapped, rule="improves")
    owner = InboxClient(gate.world.client, gate.world.headers)
    item = owner.one("gate_decision")
    assert item["allowed_actions"][:2] == ["go", "no_go"]
    result = _decided(owner.decide(item, decision, message="as measured"))["result"]
    assert (result["campaign_id"], result["decision"]) == (gate.campaign_id, decision)
    recorded = _rows(
        gate.world.state,
        "SELECT decision, note FROM campaign_gate_decisions WHERE campaign_id=?",
        gate.campaign_id,
    )
    assert recorded == [(decision, "as measured")]
    assert owner.items("gate_decision") == []


def _authority_item(prepared):
    state, client, owner, agent, project, bounds, _ = prepared
    path = f"/projects/{project}/agent-authority-requests"
    asked = agent_post(client, agent, path, {"bounds": bounds})
    inbox = InboxClient(client, owner)
    return state, inbox, inbox.one("authority_request"), asked["id"]


def test_an_authority_request_is_granted(prepared):
    state, inbox, item, request_id = _authority_item(prepared)
    _decided(inbox.decide(item, "approve"))
    granted = _rows(state, "SELECT request_id FROM agent_authority_grants")
    assert granted == [(request_id,)]
    assert inbox.items("authority_request") == [] and _closures(state) == []


def test_an_authority_request_is_refused_once_and_grants_nothing(prepared):
    state, inbox, item, _ = _authority_item(prepared)
    first = inbox.decide(item, "reject", key="once", message="too broad")
    assert _decided(first)["result"]["reason"] == "too broad"
    again = inbox.decide(item, "reject", key="once", message="too broad")
    assert again.status_code == first.status_code and again.json() == first.json()
    (closed,) = _closures(state)
    assert (closed["item_id"], closed["action"]) == (item["item_id"], "reject")
    assert _rows(state, "SELECT id FROM agent_authority_grants") == []
    assert inbox.items("authority_request") == []
    _refused(inbox.decide(item, "approve"), "item_already_settled")
    assert _rows(state, "SELECT id FROM agent_authority_grants") == []


@pytest.mark.parametrize(("action", "status"), [("lock", "locked"), ("reject", "rejected")])
def test_an_experiment_version_is_decided(w, action, status):
    w.post("/experiments", {"content": content()})
    item = w.one("experiment_or_module_change")
    _decided(w.decide(item, action, message="read it"))
    row = w.env.query(
        "SELECT status, rationale, decided_by FROM experiment_definition_versions WHERE id=?",
        item["subject"]["id"],
    )[0]
    assert tuple(row) == (status, "read it", w.env.human("person")["id"])
    assert w.items("experiment_or_module_change") == []


@pytest.mark.parametrize(("action", "status"), [("approve", "approved"), ("reject", "rejected")])
def test_a_module_proposal_is_decided(tmp_path, action, status):
    env, client, _, human = module_world(tmp_path)
    inbox = InboxClient(client, human)
    proposal = inbox.post("/modules/tessera.synthetic/enable", {"config": env.synthetic_config})
    item = inbox.one("experiment_or_module_change")
    _decided(inbox.decide(item, action, message="read it"))
    row = env.query(
        "SELECT status, rationale FROM research_module_proposals WHERE id=?", proposal["id"]
    )[0]
    assert tuple(row) == (status, "read it")
    assert inbox.items("experiment_or_module_change") == []


def _proposal(prepared):
    state, client, owner, agent, project, _, _ = prepared
    study = {"purpose": "draft", "protocol": "pending", "mode": "exploratory"}
    proposed = agent_post(
        client,
        agent,
        f"/projects/{project}/agent-workflow-proposals",
        {
            "proposal": {"kind": "study", "study": study},
            "provenance": {"client": "test", "model": "attested", "session_id": "s"},
        },
    )
    return state, InboxClient(client, owner), proposed


def test_a_research_proposal_is_promoted(prepared):
    state, inbox, proposed = _proposal(prepared)
    result = _decided(inbox.decide(inbox.one("research_review"), "approve"))["result"]
    assert (result["proposal_id"], result["kind"]) == (proposed["id"], "study")
    promoted = _rows(state, "SELECT proposal_id FROM agent_research_promotions")
    assert promoted == [(proposed["id"],)]
    assert inbox.items("research_review") == []


def test_a_research_proposal_is_declined(prepared):
    state, inbox, proposed = _proposal(prepared)
    decided = _decided(inbox.decide(inbox.one("research_review"), "reject", message="not now"))
    result = decided["result"]
    assert (result["proposal_id"], result["declined"]) == (proposed["id"], True)
    assert result["rationale"] == "not now"
    assert _rows(state, "SELECT proposal_id FROM agent_research_promotions") == []
    assert inbox.items("research_review") == []


def test_a_review_request_is_marked_reviewed_once(prepared):
    state, inbox, proposed = _proposal(prepared)
    _, client, _, agent, project, _, _ = prepared
    agent_post(
        client,
        agent,
        f"/projects/{project}/agent-review-requests",
        {
            "subject_type": "proposal",
            "subject_id": proposed["id"],
            "expected_revision": 1,
            "reason": "please read this",
        },
    )
    item = next(i for i in inbox.items("research_review") if "reviewed" in i["allowed_actions"])
    assert item["subject"] == {"kind": "proposal", "id": proposed["id"]}
    first = inbox.decide(item, "reviewed", key="once")
    _decided(first)
    again = inbox.decide(item, "reviewed", key="once")
    assert again.status_code == first.status_code and again.json() == first.json()
    (closed,) = _closures(state)
    assert (closed["item_id"], closed["action"]) == (item["item_id"], "reviewed")
    _refused(inbox.decide(item, "reviewed"), "item_already_settled")
    # The proposal itself still waits: reviewing a request decides nothing about its subject.
    (left,) = inbox.items("research_review")
    assert left["item_id"] == f"research_review:{proposed['id']}"


def test_a_review_tier_is_approved_with_its_grant(review_world):
    created = review_world.submit(job(tier="fable")).json()
    inbox = InboxClient(review_world.client, review_world.owner)
    grant = tier_grant(review_world, "vendor-fable-1")
    item = inbox.one("research_review")
    decided = inbox.decide(item, "approve", options={"grant_id": grant}, message="worth it")
    assert _decided(decided)["result"]["id"] == created["id"]
    state = review_world.state
    assert _rows(state, "SELECT state FROM review_jobs WHERE id=?", created["id"]) == [("queued",)]
    approvals = _rows(state, "SELECT job_id, rationale FROM review_job_approvals")
    assert approvals == [(created["id"], "worth it")]
    assert _rows(state, "SELECT grant_id FROM review_job_tier_grants") == [(grant,)]
    assert inbox.items("research_review") == []


@pytest.mark.parametrize(
    ("kind", "action", "route"),
    [
        ("build", "approve", "/builds/{proposal_id}/run"),
        ("policy", "approve", "/policies/{proposal_id}/approve"),
        ("resolution", "approve", "/resolutions/{proposal_id}/approve"),
        ("policy", "reject", "/proposals/{proposal_id}/reject"),
    ],
)
def test_a_trading_data_proposal_is_decided_once(w, monkeypatch, kind, action, route):
    """The plugin's own handlers are stood in for; the real ones have their own package tests."""
    security_master = pytest.importorskip("tessera_trading_securitymaster.api")
    decisions = pytest.importorskip("tessera_trading_securitymaster.owner_decisions")
    proposal = {
        "id": "proposal-1", "kind": kind, "status": "proposed", "digest": "d" * 64,
        "body": {"rule": "x"}, "proposed_at": "2026-01-01T00:00:00Z", "proposed_by": "someone",
    }  # fmt: skip
    calls = []

    def handler(method, path):
        def read(*, actor, store, kind, as_of_cursor):
            return {"proposals": [proposal]}

        def decide(*, proposal_id, body, actor, key, store):
            calls.append((path, proposal_id, body.expected_digest, body.rationale))
            proposal["status"] = "settled"
            return {"proposal_id": proposal_id, "status": "settled"}

        return read if method == "GET" else decide

    def build_router():
        """The security master's own routes, each with its handler stood in for."""
        return SimpleNamespace(
            routes=[
                SimpleNamespace(
                    path=route.path,
                    methods=route.methods,
                    endpoint=handler(*route.methods, route.path),
                )
                for route in security_master.build_router().routes
            ]
        )

    source = decisions.owner_decision_source(build_router, security_master.PREFIX)
    build_router.owner_decision_source = source
    plugin = trading_plugins.LoadedPlugin("routers", "fake", "fake:build", build_router)
    monkeypatch.setattr(trading_plugins, "trading_enabled", lambda: True)
    monkeypatch.setattr(trading_plugins, "load_plugins", lambda group: (plugin,))
    item = w.one("trading_data_decision")
    first = w.decide(item, action, key="once", message="read it")
    assert _decided(first)["result"] == {"proposal_id": "proposal-1", "status": "settled"}
    assert calls == [("/trading/data/secmaster" + route, "proposal-1", "d" * 64, "read it")]
    again = w.decide(item, action, key="once", message="read it")
    assert again.status_code == first.status_code and again.json() == first.json()
    _refused(w.decide(item, action, message="read it"), "item_already_settled")
    assert len(calls) == 1 and w.items("trading_data_decision") == []


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_any_plugins_proposal_is_decided_once_by_its_own_command(w, monkeypatch, action):
    """Core's own path, without any Trading package installed."""
    proposal = {
        "id": "proposal-1", "kind": "thing", "status": "proposed", "digest": "d" * 64,
        "body": {}, "proposed_at": "2026-01-01T00:00:00Z", "proposed_by": "someone",
    }  # fmt: skip
    calls = []

    def command(name):
        def run(*, actor, key, store, **given):
            calls.append((name, actor["id"], key, given))
            proposal["status"] = "settled"
            return {"status": "settled"}

        return run

    def build_router():
        raise AssertionError("the inbox needs no router")

    build_router.owner_decision_source = trading_plugins.OwnerDecisionSource(
        label="sample",
        subject_prefix="sample",
        proposals=lambda *, actor, store: [proposal],
        approve=command("approve"),
        reject=command("reject"),
    )
    plugin = trading_plugins.LoadedPlugin("routers", "sample", "sample:build", build_router)
    monkeypatch.setattr(trading_plugins, "trading_enabled", lambda: True)
    monkeypatch.setattr(trading_plugins, "load_plugins", lambda group: (plugin,))
    item = w.one("trading_data_decision")
    assert item["title"] == "Decide a sample thing proposal"
    _refused(w.decide({**item, "subject_digest": "e" * 64}, action), "item_changed")
    assert calls == []
    first = w.decide(item, action, key="once", message="read it")
    assert _decided(first)["result"] == {"status": "settled"}
    given = {
        "kind": "thing", "proposal_id": "proposal-1", "expected_digest": "d" * 64,
        "rationale": "read it",
    }  # fmt: skip
    assert calls == [(action, w.env.human("person")["id"], "once", given)]
    assert w.decide(item, action, key="once", message="read it").json() == first.json()
    assert len(calls) == 1 and w.items("trading_data_decision") == []


def test_a_stuck_campaign_is_cancelled_as_by_the_cancel_route(w):
    direct, inbox = w.campaign("direct"), w.campaign("inbox")
    w.stuck(inbox)
    start = w.head()
    w.post(
        f"/campaigns/{direct['id']}/cancel",
        {"expected_revision": direct["revision"], "reason": "stuck"},
    )
    expected, start = w.events_after(start), w.head()
    _decided(w.decide(w.one("stuck_campaign"), "cancel", message="stuck"))
    assert expected and w.events_after(start) == expected
    assert _status(w, inbox) == _status(w, direct) == "cancelled"
    assert w.items("stuck_campaign") == []


# -- approving one's own work ------------------------------------------------------------------


def test_the_submitting_agent_cannot_approve_its_own_campaign_through_the_inbox(tmp_path):
    api = Api(tmp_path)
    submitter, headers = api.agent("submitter")
    campaign = api.env.submit(actor=submitter)
    api.refused_without_writes(headers, campaign, "self_approval")

    owner = InboxClient(api.client, InboxWorld.bearer("human"))
    item = owner.one("campaign_approval")
    assert item["agent_text"]["author_principal_id"] == submitter["id"]
    refused = owner.decide(item, "approve", headers=headers)
    assert refused.status_code == 403 and refused.json()["code"] == "owner_route_denied"
    assert api.env.query("SELECT id FROM campaign_approvals") == []
    assert owner.one("campaign_approval") == item

    _decided(owner.decide(item, "approve"))
    (approval,) = api.env.query("SELECT approving_principal_id FROM campaign_approvals")
    assert approval[0] != submitter["id"]
