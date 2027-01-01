"""The owner's inbox: what is listed, in which order, and what makes an item leave the list."""
# ruff: noqa: F401, F811

from __future__ import annotations

import dataclasses

import pytest
from fastapi import APIRouter
from owner_inbox_world import AGENT, InboxClient, InboxWorld, ahead
from test_agent_authority import post as agent_post
from test_agent_authority import prepared
from test_delegated_decisions import GateHarness, _terms
from test_delegated_decisions import World as DelegationWorld
from test_delegation_rules import _rule
from test_research_experiments import _clean_modules, content
from test_research_module_governance import _world as module_world
from test_review_job_tier_approval import approve as approve_tier
from test_review_job_tier_approval import tier_grant
from test_review_jobs import job
from test_review_jobs import world as review_world

from tessera_control import owner_inbox, trading_plugins
from tessera_control.delegated_decisions import DelegationRefused
from tessera_control.route_access import declare_routes


@pytest.fixture
def w(tmp_path):
    return InboxWorld(tmp_path)


# -- each kind is listed, and leaves the list when its own route settles it --------------------


def test_a_campaign_approval_ends_with_the_approve_route(w):
    campaign = w.campaign(cap=10)
    item = w.one("campaign_approval")
    assert item["item_id"] == f"campaign_approval:{campaign['id']}"
    assert (item["subject_digest"], item["revision"]) == (
        campaign["spec_digest"],
        campaign["revision"],
    )
    assert item["allowed_actions"] == ["approve", "cancel", "steer"]
    assert item["cost_cents"] == 10 and item["project_id"] == w.project
    assert item["title"] == "Approve campaign"
    submitter = w.env.query("SELECT submitted_by_principal_id FROM campaigns")[0][0]
    assert item["agent_text"]["campaign_name"] == "synthetic campaign"
    assert item["agent_text"]["author_principal_id"] == submitter
    w.post(
        f"/campaigns/{campaign['id']}/approve",
        {
            "expected_revision": campaign["revision"],
            "expected_spec_digest": campaign["spec_digest"],
        },
    )
    assert w.items("campaign_approval") == []


def test_a_question_ends_with_the_answer_route(w):
    w.report("r-1")
    w.ask()
    item = w.one("agent_question")
    assert item["run_id"] == item["subject"]["id"]
    assert item["agent"] == AGENT and item["agent_text"]["untrusted"] is True
    assert item["agent_text"]["question"] == "Which seed?"
    w.post(f"{w.base}/agent-runs/r-1/questions/q1/answer", {"answer": "seed 7"})
    assert w.items("agent_question") == []


def test_a_decision_request_ends_with_the_resolve_route(w):
    asked = w.direction()
    item = w.one("decision_request")
    assert item["item_id"] == f"decision_request:{asked['id']}"
    w.post(
        "/interaction/decisions/resolve",
        {"decision_id": asked["id"], "expected_revision": 1, "decision": "reject"},
    )
    assert w.items("decision_request") == []


def test_an_agents_request_to_the_owner_is_listed_as_its_own_words(w):
    made = w.request(
        headers=w.host, recommended_action="approve", recommended_by="someone-else", cost_cents=900
    )
    item = w.one("decision_request")
    host = w.env.agent(["loop:pause"], "host")["id"]
    assert item["item_id"] == made["item_id"]
    assert item["recommended_by"] == host  # never the name the agent gave
    assert item["agent_text"]["author_principal_id"] == host
    assert item["agent_text"]["cost_is_claimed"] is True
    assert item["agent_text"]["claimed_cost_cents"] == 900 and item["cost_cents"] is None
    assert item["risk"] == "low"  # the claimed cost is a claim; the platform knows no cost
    assert item["agent_text"]["claimed_risk"] == "low"


def test_what_an_agent_wrote_appears_only_as_its_own_text(w):
    made = w.request(
        "zebra-id",
        headers=w.host,
        subject_kind="zebra-kind",
        subject_digest="d" * 64,
        deadline=ahead(),
        on_timeout="stop",
        cost_cents=900,
    )
    item = w.one("decision_request")
    text = item.pop("agent_text")
    assert "zebra" not in str(item)
    assert item["title"] == "Decide an owner request"
    assert item["subject"] == {"kind": "owner_decision_request", "id": made["request_id"]}
    assert item["on_timeout"] == "stop" and item["cost_cents"] is None
    assert (text["subject_kind"], text["subject_id"]) == ("zebra-kind", "zebra-id")
    assert text["claimed_subject_digest"] == "d" * 64
    assert len(item["subject_digest"]) == 64 and item["subject_digest"] != "d" * 64
    assert item["on_timeout"] == "stop" and text["on_timeout"] == "stop"


@pytest.mark.parametrize("fallback", ["approve", "expire", "zebra-approves"])
def test_a_timeout_fallback_outside_the_fixed_vocabulary_is_refused(w, fallback):
    body = {
        "subject_kind": "note", "subject_id": "one", "subject_digest": "digest-one",
        "title": "one", "question": "Proceed?", "risk": "low",
        "deadline": ahead(), "on_timeout": fallback,
    }  # fmt: skip
    response = w.call("POST", f"{w.base}/owner-decision-requests", body, headers=w.host)
    assert response.status_code == 422, response.text
    assert w.items("decision_request") == []


def test_a_timeout_fallback_needs_a_deadline(w):
    response = w.call(
        "POST",
        f"{w.base}/owner-decision-requests",
        {
            "subject_kind": "note", "subject_id": "one", "subject_digest": "digest-one",
            "title": "one", "question": "Proceed?", "risk": "low", "on_timeout": "wait",
        },
        headers=w.host,
    )  # fmt: skip
    assert response.status_code == 400, response.text
    assert "needs a deadline" in response.json()["detail"]


def test_a_request_about_a_campaign_shows_the_cap_only_when_the_campaign_exists(w):
    campaign = w.campaign("zebra", cap=10)
    about = {"subject_kind": "campaign", "cost_cents": 900, "headers": w.host}
    real = w.request(campaign["id"], deadline=ahead(), on_timeout="wait", **about)
    invented = w.request("campaign_invented", **about)
    items = {item["item_id"]: item for item in w.items("decision_request")}
    known, unknown = items[real["item_id"]], items[invented["item_id"]]
    assert known["subject"] == {"kind": "campaign", "id": campaign["id"]}
    assert known["cost_cents"] == 10 and known["agent_text"]["cost_is_claimed"] is False
    assert known["risk"] == "low"  # the cap of 10, never the claimed 900
    assert known["agent_text"]["claimed_cost_cents"] == 900
    assert known["agent_text"]["claimed_cost_exceeds_cap"] is True
    assert known["on_timeout"] == "wait"
    assert unknown["subject"]["kind"] == "owner_decision_request"
    assert unknown["cost_cents"] is None and unknown["agent_text"]["cost_is_claimed"] is True
    assert unknown["agent_text"]["claimed_cost_exceeds_cap"] is False


@pytest.mark.parametrize(
    ("cap", "claimed", "risk", "exceeds"),
    [
        (10, 5000, "low", True),
        (3000, 20, "high", False),
        (3000, None, "high", False),
        (600, 90000, "medium", True),
        (10, 10, "low", False),
    ],
)
def test_the_cap_alone_sets_the_risk_and_the_claimed_cost_stays_a_claim(
    w, cap, claimed, risk, exceeds
):
    campaign = w.campaign(cap=cap)
    w.request(
        campaign["id"], subject_kind="campaign", cost_cents=claimed, risk="critical", headers=w.host
    )
    item = w.one("decision_request")
    assert (item["risk"], item["cost_cents"]) == (risk, cap)
    assert (item["agent_text"]["server_risk"], item["agent_text"]["server_cost_cents"]) == (
        risk,
        cap,
    )
    assert item["agent_text"]["claimed_risk"] == "critical"
    assert item["agent_text"]["claimed_cost_exceeds_cap"] is exceeds


def test_the_digest_of_a_request_is_computed_from_the_stored_request(w):
    for name in ("one", "two"):
        w.request(name, subject_digest="d" * 64, headers=w.host)
    first, second = w.items("decision_request")
    assert len({first["subject_digest"], second["subject_digest"], "d" * 64}) == 3
    again = {item["item_id"]: item["subject_digest"] for item in w.items("decision_request")}
    assert again[first["item_id"]] == first["subject_digest"]


@pytest.mark.parametrize("matches", [True, False])
def test_a_claimed_digest_is_compared_with_the_named_campaign(w, matches):
    campaign = w.campaign()
    claimed = campaign["spec_digest"] if matches else "d" * 64
    w.request(campaign["id"], subject_kind="campaign", subject_digest=claimed, headers=w.host)
    item = w.one("decision_request")
    assert item["subject"] == {"kind": "campaign", "id": campaign["id"]}
    assert item["subject_digest"] not in (claimed, campaign["spec_digest"])
    assert item["agent_text"]["claimed_subject_digest"] == claimed
    assert item["agent_text"]["claimed_digest_differs_from_campaign"] is not matches


def test_a_stuck_campaign_ends_with_the_cancel_route(w):
    campaign = w.campaign("zebra")
    w.stuck(campaign)
    item = w.one("stuck_campaign")
    assert item["reasons"] == ["no_progress: look at the stage"]
    assert item["title"] == "Stuck campaign"
    assert item["agent_text"]["campaign_name"] == "zebra"
    w.post(
        f"/campaigns/{campaign['id']}/cancel",
        {"expected_revision": campaign["revision"], "reason": "stuck"},
    )
    assert w.items("stuck_campaign") == [] and w.items("campaign_approval") == []


def test_a_gate_escalation_ends_with_the_gate_route(tmp_path):
    gate = GateHarness(tmp_path)
    unmapped = gate.delegation(_rule(gate.world, gate.lock, on_pass=None))
    with pytest.raises(DelegationRefused):
        gate.decide(unmapped, rule="improves")
    owner = InboxClient(gate.world.client, gate.world.headers)
    item = owner.one("gate_decision")
    assert item["subject"] == {"kind": "campaign", "id": gate.campaign_id}
    assert "rule:improves" in item["reasons"]
    assert item["title"] == "Decide the gate of a campaign"
    assert item["agent_text"]["campaign_name"]
    owner.post(
        f"/campaigns/{gate.campaign_id}/gate-decision",
        {"expected_revision": item["revision"], "decision": "no_go", "note": "not enough"},
    )
    assert owner.items("gate_decision") == []


def test_an_authority_request_ends_with_the_grant_route(prepared):
    _, client, owner, agent, project, bounds, _ = prepared
    asked = agent_post(
        client, agent, f"/projects/{project}/agent-authority-requests", {"bounds": bounds}
    )
    inbox = InboxClient(client, owner)
    item = inbox.one("authority_request")
    assert item["item_id"] == f"authority_request:{asked['id']}"
    assert item["allowed_actions"][:2] == ["approve", "reject"]
    agent_post(
        client,
        owner,
        f"/projects/{project}/agent-authority-grants",
        {"bounds": bounds, "request_id": asked["id"]},
    )
    assert inbox.items("authority_request") == []


def test_a_research_proposal_ends_with_the_decline_route(prepared):
    _, client, owner, agent, project, _, _ = prepared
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
    inbox = InboxClient(client, owner)
    item = inbox.one("research_review")
    assert item["item_id"] == f"research_review:{proposed['id']}"
    inbox.post(
        f"/agent-research-proposals/{proposed['id']}/decline",
        {"expected_revision": 1, "expected_digest": proposed["digest"], "rationale": "not now"},
    )
    assert inbox.items("research_review") == []


def test_a_tier_approval_ends_with_the_approve_tier_route(review_world):
    created = review_world.submit(job(tier="fable")).json()
    inbox = InboxClient(review_world.client, review_world.owner)
    item = inbox.one("research_review")
    assert item["subject"] == {"kind": "review_job", "id": created["id"]}
    approved = approve_tier(review_world, created["id"], tier_grant(review_world, "vendor-fable-1"))
    assert approved.status_code == 200, approved.text
    assert inbox.items("research_review") == []


def test_an_experiment_version_ends_with_the_lock_route(w):
    created = w.post("/experiments", {"content": content()})
    item = w.one("experiment_or_module_change")
    assert item["project_id"] is None  # instance-wide: not in any project's list
    assert "steer" not in item["allowed_actions"]
    assert w.listed(f"{w.base}/inbox")["items"] == []
    version = item["subject"]["id"]
    assert version in str(created)
    w.post(
        f"/experiments/versions/{version}/lock",
        {"expected_content_digest": item["subject_digest"]},
    )
    assert w.items("experiment_or_module_change") == []


def test_a_module_change_ends_with_the_approve_route(tmp_path):
    env, client, _, human = module_world(tmp_path)
    inbox = InboxClient(client, human)
    proposal = inbox.post("/modules/tessera.synthetic/enable", {"config": env.synthetic_config})
    item = inbox.one("experiment_or_module_change")
    assert item["item_id"] == f"experiment_or_module_change:{proposal['id']}"
    inbox.post(
        f"/modules/proposals/{proposal['id']}/approve",
        {"expected_proposal_digest": proposal["proposal_digest"]},
    )
    assert inbox.items("experiment_or_module_change") == []


def _plugin(name, build_router, error=None):
    return trading_plugins.LoadedPlugin("routers", name, name, build_router, error)


def _contributor(label, proposals, prefix="security_master"):
    def build_router():
        raise AssertionError("an inbox read needs no router")

    build_router.owner_decision_source = trading_plugins.OwnerDecisionSource(
        label=label, subject_prefix=prefix, proposals=proposals, approve=None, reject=None
    )
    return _plugin(label, build_router)


def _install(monkeypatch, *plugins):
    monkeypatch.setattr(trading_plugins, "trading_enabled", lambda: True)
    monkeypatch.setattr(trading_plugins, "load_plugins", lambda group: plugins)


def _contribute(monkeypatch, *proposals):
    """A router plugin that contributes these proposals, found as an installed one is."""
    _install(monkeypatch, _contributor("security-master", lambda **_: list(proposals)))


def _proposed(ident):
    return {
        "id": ident, "kind": "policy", "status": "proposed", "digest": "d" * 64,
        "body": {"rule": "x"}, "proposed_at": "2026-01-01T00:00:00Z", "proposed_by": "someone",
    }  # fmt: skip


def _router(path="/things/{proposal_id}/approve", permission="owner"):
    """A plugin router with one decision route, and how often it was built."""
    built = []

    def build_router():
        built.append(1)
        router = APIRouter(prefix="/trading/other")
        router.add_api_route(path, lambda proposal_id: None, methods=["POST"])
        if permission is not None:
            declare_routes(router, {f"POST /trading/other{path}": permission})
        return router

    return build_router, built


def _trading(w):
    """The ids of the listed proposals, and the one entry for the plugins' source, if any."""
    listed = w.listed(kind="trading_data_decision")
    failed = listed["sources_unavailable"]
    assert [source["source"] for source in failed] in ([], ["security_master"])
    return {item["subject"]["id"] for item in listed["items"]}, failed[0] if failed else None


def test_a_trading_plugin_that_did_not_load_is_reported_beside_the_others(w, monkeypatch):
    _install(
        monkeypatch,
        _plugin("broken", None, "ImportError"),
        _contributor("healthy", lambda **_: [_proposed("proposal-1")]),
        _plugin("plain", lambda: None),
    )
    listed, failed = _trading(w)
    assert listed == {"proposal-1"}
    assert failed["detail"] == "Trading plugin broken did not load (ImportError)."


@pytest.mark.parametrize("permission", ["owner", None])
def test_a_trading_plugin_too_old_to_list_its_decisions_is_reported(w, monkeypatch, permission):
    build_router, built = _router(permission=permission)
    _install(monkeypatch, _plugin("older", build_router))
    for _ in range(3):
        listed, failed = _trading(w)
        assert listed == set() and "older has owner decisions" in failed["detail"]
    assert built == [1]  # not rebuilt for each read
    missing = w.call("POST", "/inbox/trading_data_decision:proposal-1/acknowledge", {})
    assert missing.status_code != 404 and "older has owner decisions" in missing.text
    build_router.owner_decision_source = None  # it says that it has nothing for the inbox
    assert _trading(w) == (set(), None)


@pytest.mark.parametrize("options", [{"permission": "propose"}, {"path": "/things/approve"}])
def test_a_trading_plugin_without_owner_decisions_is_not_reported(w, monkeypatch, options):
    _install(monkeypatch, _plugin("plain", _router(**options)[0]))
    assert _trading(w) == (set(), None)


def test_one_failing_trading_plugin_hides_only_its_own_proposals(w, monkeypatch):
    def fail(**_):
        raise RuntimeError("private detail")

    healthy = _contributor("healthy", lambda **_: [_proposed("proposal-1")])
    malformed = _contributor("malformed", lambda **_: [{"id": "proposal-2"}])
    _install(monkeypatch, _contributor("first", fail), malformed, healthy)
    listed, failed = _trading(w)
    assert listed == {"proposal-1"}
    assert failed["detail"] == "first: RuntimeError malformed: KeyError"
    marked = w.call("POST", "/inbox/trading_data_decision:proposal-1/acknowledge", {})
    assert marked.status_code == 200, marked.text


def test_trading_proposals_that_share_an_id_are_withheld_and_reported(w, monkeypatch):
    one = _contributor("one", lambda **_: [_proposed("shared"), _proposed("own")])
    two = _contributor("two", lambda **_: [_proposed("shared")], prefix="two")
    _install(monkeypatch, one, two)
    listed, failed = _trading(w)
    assert listed == {"own"} and "proposal_id_not_unique" in failed["detail"]
    refused = w.call("POST", "/inbox/trading_data_decision:shared/acknowledge", {})
    assert refused.status_code == 409, refused.text


def test_a_trading_data_proposal_is_listed_until_its_status_changes(w, monkeypatch):
    """The plugin's own handler is stood in for; the real one has its own package tests."""
    proposal = {
        "id": "proposal-1", "kind": "policy", "status": "proposed", "digest": "d" * 64,
        "body": {"rule": "x"}, "proposed_at": "2026-01-01T00:00:00Z", "proposed_by": "someone",
    }  # fmt: skip
    monkeypatch.setattr(trading_plugins, "trading_enabled", lambda: True)
    _contribute(monkeypatch, proposal)
    item = w.one("trading_data_decision")
    assert item["subject"] == {"kind": "security_master_policy", "id": "proposal-1"}
    proposal["status"] = "approved"
    assert w.items("trading_data_decision") == []


def test_a_trading_proposal_with_an_unknown_outcome_stays_listed_until_closed(w, monkeypatch):
    """The plugin's own handler is stood in for; the real one has its own package tests."""
    proposal = {
        "id": "proposal-1", "kind": "policy", "status": "outcome_unknown", "digest": "d" * 64,
        "body": {"rule": "x"}, "proposed_at": "2026-01-01T00:00:00Z", "proposed_by": "someone",
        "reconciliation": {"build": "stopped", "rows": 3},
    }  # fmt: skip
    monkeypatch.setattr(trading_plugins, "trading_enabled", lambda: True)
    _contribute(monkeypatch, proposal)
    item = w.one("trading_data_decision")
    assert item["decision_state"] == "outcome_unknown"
    assert item["reconciliation"] == {"build": "stopped", "rows": 3}
    assert "outcome_unknown" in item["reasons"] and item["risk"] == "high"
    assert item["allowed_actions"] == ["close"]
    for action in ("approve", "reject"):
        refused = w.decide(item, action)
        assert refused.status_code == 409, refused.text
        assert refused.json()["code"] == "action_not_allowed"
    closed = w.decide(item, "close", message="checked the review log")
    assert closed.status_code == 200, closed.text
    assert w.items("trading_data_decision") == []
    again = w.decide(item, "close")
    assert again.status_code == 409, again.text
    (row,) = w.env.query("SELECT * FROM owner_inbox_state")
    assert row["closed_by"] == w.env.human("person")["id"]
    assert row["closed_reason"] == "checked the review log"
    assert row["closed_digest"] == item["subject_digest"]


def test_a_later_unknown_outcome_of_a_closed_proposal_is_listed_again(w, monkeypatch):
    """The plugin's own handler is stood in for; the real one has its own package tests."""
    proposal = {
        "id": "proposal-1", "kind": "build", "status": "outcome_unknown", "digest": "d" * 64,
        "body": {"rule": "x"}, "proposed_at": "2026-01-01T00:00:00Z", "proposed_by": "someone",
        "reconciliation": {"attempt": 1},
    }  # fmt: skip
    monkeypatch.setattr(trading_plugins, "trading_enabled", lambda: True)
    _contribute(monkeypatch, proposal)
    first = w.one("trading_data_decision")
    w.post(f"/inbox/{first['item_id']}/snooze", {"snoozed_until": ahead(48)})
    assert w.decide(first, "close").status_code == 200
    assert w.items("trading_data_decision", include_snoozed=True) == []

    proposal["reconciliation"] = {"attempt": 2}
    item = w.one("trading_data_decision")  # the snooze of the closed outcome is over too
    assert item["state"] == "open" and item["subject_digest"] != first["subject_digest"]
    stale = w.decide(first, "close")
    assert stale.status_code == 409 and stale.json()["code"] == "item_changed"
    assert w.decide(item, "close").status_code == 200
    assert w.items("trading_data_decision") == []


def test_an_agent_cannot_flood_the_inbox_with_open_requests(w):
    limit = owner_inbox.MAX_OPEN_REQUESTS_PER_ASKER
    made = [w.request(f"flood-{n}", headers=w.host) for n in range(limit)]
    body = {
        "subject_kind": "note", "subject_id": "one-more", "subject_digest": "digest-more",
        "title": "one more", "question": "Proceed?", "risk": "low",
    }  # fmt: skip
    refused = w.call("POST", f"{w.base}/owner-decision-requests", body, headers=w.host)
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "decision_request_quota_exceeded"
    assert len(w.items("decision_request")) == limit
    # The owner deciding one frees a place.
    item = next(i for i in w.items("decision_request") if i["item_id"] == made[0]["item_id"])
    decided = w.decide(item, "approve")
    assert decided.status_code == 200, decided.text
    assert w.call(
        "POST", f"{w.base}/owner-decision-requests", body, headers=w.host
    ).status_code in (
        200,
        201,
    )


def test_a_run_quota_is_counted_per_asking_agent(w):
    limit = owner_inbox.MAX_OPEN_REQUESTS_PER_RUN
    w.env.agent(["loop:pause"], "second")
    second = {**w.bearer("second"), "X-Agent-Destination": "planner.local"}
    for n in range(limit):
        w.request(f"other-{n}", headers=second, run_id="r-1")
    w.request("mine", headers=w.host, run_id="r-1")  # another agent's requests do not count
    body = {
        "subject_kind": "note", "subject_id": "more", "subject_digest": "digest-more",
        "title": "more", "question": "Proceed?", "risk": "low", "run_id": "r-1",
    }  # fmt: skip
    refused = w.call("POST", f"{w.base}/owner-decision-requests", body, headers=second)
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "decision_request_quota_exceeded"


def test_the_owners_own_requests_are_not_limited(w):
    for n in range(owner_inbox.MAX_OPEN_REQUESTS_PER_ASKER + 2):
        w.request(f"owner-{n}")
    assert len(w.items("decision_request")) == owner_inbox.MAX_OPEN_REQUESTS_PER_ASKER + 2


# -- order, pages, counts and filters ----------------------------------------------------------


@pytest.fixture
def ranked(w):
    """Requests created in the reverse of the order in which they must be listed."""
    # Risk comes from the budget cap of the campaign a request names, never from its claim.
    caps = {"later": 600, "sooner": 600, "risky": 3000}
    plan = [
        ("newest", {"risk": "critical"}),
        ("oldest", {"risk": "critical"}),
        ("later", {"risk": "low", "deadline": ahead(5)}),
        ("sooner", {"risk": "low", "deadline": ahead(3)}),
        ("risky", {"risk": "low"}),
        ("overdue", {"risk": "critical", "deadline": ahead(1)}),
    ]
    ids = {}
    for name, over in plan:
        if name in caps:
            campaign = w.campaign(name, cap=caps[name])
            over = {**over, "subject_kind": "campaign", "subject_id": campaign["id"]}
        ids[name] = w.request(name, **over)["request_id"]
    created = {"oldest": "2026-01-01T00:00:00Z", "newest": "2026-01-02T00:00:00Z"}
    for name, stamp in created.items():
        w.env.execute(
            "UPDATE owner_decision_requests SET created_at=? WHERE request_id=?", stamp, ids[name]
        )
    w.env.execute(
        "UPDATE owner_decision_requests SET deadline='2026-01-01T00:00:00Z' WHERE request_id=?",
        ids["overdue"],
    )
    return w


ORDER = ["risky", "sooner", "later", "overdue", "oldest", "newest"]


def _names(listed):
    return [item["agent_text"]["title"] for item in listed["items"]]


def test_the_order_is_risk_then_overdue_then_deadline_then_age(ranked):
    listed = ranked.listed(kind="decision_request")
    assert _names(listed) == ORDER
    assert [item["overdue"] for item in listed["items"]] == [False] * 3 + [True] + [False] * 2
    assert _names(ranked.listed(kind="decision_request")) == ORDER


def test_a_deadline_an_agent_chose_does_not_outrank_a_higher_risk(w):
    late = w.request("late", headers=w.host, deadline=ahead(1))
    w.request("plain", headers=w.host)
    w.env.execute(
        "UPDATE owner_decision_requests SET deadline='2026-01-01T00:00:00Z' WHERE request_id=?",
        late["request_id"],
    )
    medium, high = w.campaign("medium", cap=600), w.campaign("high", cap=3000)
    items = w.items()
    assert [item["risk"] for item in items] == ["high", "medium", "low", "low"]
    assert [item["subject"]["id"] for item in items[:2]] == [high["id"], medium["id"]]
    # Within its own risk the overdue request still comes first, and it is counted as overdue.
    assert [item["agent_text"]["title"] for item in items[2:]] == ["late", "plain"]
    assert [item["overdue"] for item in items] == [False, False, True, False]
    assert w.listed()["counts"]["overdue"] == 1


def test_pages_follow_the_cursor_and_counts_cover_every_page(ranked):
    seen, cursor, pages = [], None, 0
    while True:
        query = {"kind": "decision_request", "limit": 2}
        page = ranked.listed(**query, **({"cursor": cursor} if cursor else {}))
        assert page["counts"]["total"] == 6 and page["counts"]["overdue"] == 1
        assert page["counts"]["by_kind"]["decision_request"] == 6
        assert set(page["counts"]["by_kind"]) == set(owner_inbox.KINDS)
        seen += _names(page)
        pages, cursor = pages + 1, page["next_cursor"]
        if cursor is None:
            break
    assert (seen, pages) == (ORDER, 3)


def test_a_bad_cursor_kind_or_limit_is_refused(w):
    for query in ({"cursor": "nonsense"}, {"kind": "other"}, {"limit": 0}, {"state": "closed"}):
        response = w.client.get("/inbox", params=query, headers=w.headers)
        assert 400 <= response.status_code < 500, (query, response.text)


def test_the_kind_filter_applies_to_the_list_and_the_counts(w):
    w.campaign()
    w.request()
    assert w.listed()["counts"]["total"] == 2
    only = w.listed(kind="campaign_approval")
    assert [item["kind"] for item in only["items"]] == ["campaign_approval"]
    assert only["counts"]["total"] == 1
    assert w.listed(f"{w.base}/inbox")["counts"]["total"] == 2


# -- the owner's marks -------------------------------------------------------------------------


def test_marks_change_the_owners_view_and_nothing_else(w):
    campaign = w.campaign()
    item, before = w.one("campaign_approval"), w.head()
    seen = w.post(f"/inbox/{item['item_id']}/acknowledge", None)
    assert seen["state"] == "acknowledged" and seen["acknowledged_at"]
    assert [i["state"] for i in w.items(state="acknowledged")] == ["acknowledged"]
    assert len(w.items()) == 1 and w.items(include_acknowledged=False) == []

    path = f"/inbox/{item['item_id']}/snooze"
    assert w.call("POST", path, {"snoozed_until": "2026-01-01T00:00:00Z"}).status_code >= 400
    assert w.post(path, {"snoozed_until": ahead()})["state"] == "snoozed"
    assert w.items() == [] and w.listed()["counts"]["total"] == 0
    assert len(w.items(state="snoozed")) == len(w.items(include_snoozed=True)) == 1

    w.env.execute("UPDATE owner_inbox_state SET snoozed_until='2026-01-01T00:00:00Z'")
    assert w.one("campaign_approval")["state"] == "acknowledged"  # the snooze ran out
    row = w.env.query("SELECT status, revision FROM campaigns WHERE id=?", campaign["id"])[0]
    assert tuple(row) == ("submitted", campaign["revision"])
    assert w.events_after(before) == []


def test_marks_made_before_the_item_began_to_wait_no_longer_count(w):
    w.campaign()
    path = f"/inbox/{w.one('campaign_approval')['item_id']}"
    w.post(f"{path}/snooze", {"snoozed_until": ahead(48)})
    assert w.items() == []
    # The approval lapsed after the snooze: the same item id now asks something new.
    w.env.execute(
        "UPDATE campaigns SET status='paused_delegation_lapsed', updated_at=?", ahead(0.001)
    )
    item = w.one("campaign_approval")
    assert (item["state"], item["snoozed_until"]) == ("open", None)
    assert item["title"] == "Approve campaign again"

    # A new mark counts, and does not bring the old snooze back.
    w.env.execute("UPDATE owner_inbox_state SET updated_at='2026-01-01T00:00:00Z'")
    w.env.execute("UPDATE campaigns SET updated_at='2026-01-02T00:00:00Z'")
    assert w.post(f"{path}/acknowledge", None)["state"] == "acknowledged"
    assert w.one("campaign_approval")["snoozed_until"] is None


@pytest.mark.parametrize("verb", ["snooze", "acknowledge"])
def test_a_stuck_finding_that_comes_back_outdates_the_mark(w, verb):
    campaign = w.campaign()
    w.scan(campaign, "no_progress")
    first = w.one("stuck_campaign")
    body = {"snoozed_until": ahead(48)} if verb == "snooze" else None
    w.post(f"/inbox/{first['item_id']}/{verb}", body)
    marked = "snoozed" if verb == "snooze" else "acknowledged"
    w.scan(campaign, "no_progress")  # still the same occurrence: the mark holds
    assert [i["state"] for i in w.items("stuck_campaign", include_snoozed=True)] == [marked]

    w.scan(campaign)
    assert w.items("stuck_campaign", include_snoozed=True) == []
    w.scan(campaign, "no_progress")
    item = w.one("stuck_campaign")
    assert (item["state"], item["snoozed_until"], item["acknowledged_at"]) == ("open", None, None)
    assert item["created_at"] == first["created_at"]  # it keeps its place by age

    # A mark made on the new occurrence counts again.
    w.post(f"/inbox/{item['item_id']}/{verb}", body)
    assert [i["state"] for i in w.items("stuck_campaign", include_snoozed=True)] == [marked]


def test_an_added_stuck_finding_outdates_the_snooze(w):
    campaign = w.campaign()
    w.scan(campaign, "no_progress")
    path = f"/inbox/{w.one('stuck_campaign')['item_id']}/snooze"
    w.post(path, {"snoozed_until": ahead(48)})
    assert w.items("stuck_campaign") == []
    w.scan(campaign, "no_progress", "campaign_blocked")
    item = w.one("stuck_campaign")
    assert (item["state"], item["snoozed_until"]) == ("open", None)
    assert len(item["reasons"]) == 2


@pytest.mark.parametrize("verb", ["snooze", "acknowledge"])
def test_a_new_gate_escalation_outdates_the_mark(tmp_path, verb):
    gate = GateHarness(tmp_path)
    owner = InboxClient(gate.world.client, gate.world.headers)

    def escalate():
        with pytest.raises(DelegationRefused):
            gate.decide(gate.delegation(_rule(gate.world, gate.lock, on_pass=None)))

    escalate()
    first = owner.one("gate_decision")
    body = {"snoozed_until": ahead(48)} if verb == "snooze" else None
    owner.post(f"/inbox/{first['item_id']}/{verb}", body)
    marked = "snoozed" if verb == "snooze" else "acknowledged"
    assert [i["state"] for i in owner.items("gate_decision", include_snoozed=True)] == [marked]
    escalate()
    item = owner.one("gate_decision")
    assert item["state"] == "open"
    assert item["created_at"] == first["created_at"]  # it keeps its place by age


def test_a_new_approval_escalation_outdates_the_snooze(tmp_path):
    world = DelegationWorld(tmp_path)
    store, person = world.env.plain, world.env.human()
    campaign = world.campaign(cap=10)

    def listed():
        return owner_inbox.list_inbox(store, person, kind="campaign_approval")["items"]

    (item,) = listed()
    owner_inbox.snooze_item(store, person, item["item_id"], ahead(48))
    assert listed() == []
    with pytest.raises(DelegationRefused):
        world.approve(campaign, world.create(terms=_terms(per_run=5)))
    (again,) = listed()
    assert again["state"] == "open" and len(again["reasons"]) > 1


def test_the_risk_of_a_stuck_campaign_follows_its_cap(w):
    cheap, costly = w.campaign("cheap", cap=10), w.campaign("costly", cap=3000)
    for campaign in (cheap, costly):
        w.stuck(campaign)
    risks = {item["subject"]["id"]: item["risk"] for item in w.items("stuck_campaign")}
    assert risks == {cheap["id"]: "medium", costly["id"]: "high"}


# -- failure and access ------------------------------------------------------------------------


def test_a_failing_source_is_named_and_the_others_still_list(w, monkeypatch):
    w.campaign()
    w.request()

    def fail(query, ident):
        raise RuntimeError("private detail")

    monkeypatch.setattr(
        owner_inbox,
        "SOURCES",
        tuple(
            dataclasses.replace(source, find=fail) if source.name == "campaigns" else source
            for source in owner_inbox.SOURCES
        ),
    )
    listed = w.listed()
    assert [item["kind"] for item in listed["items"]] == ["decision_request"]
    assert {
        "source": "campaigns", "code": "source_unavailable", "detail": "RuntimeError",
    } in listed["sources_unavailable"]  # fmt: skip
    assert "private detail" not in str(listed)


def test_another_tenants_item_is_not_found(w):
    w.campaign()
    item = w.one("campaign_approval")
    token = w.env.other_org_human()["token"]
    other = InboxClient(w.client, {"Authorization": f"Bearer {token}"})
    assert other.listed()["items"] == []
    assert other.call("GET", f"{w.base}/inbox").status_code == 404
    for verb, body in (("acknowledge", None), ("snooze", {"snoozed_until": ahead()})):
        assert other.call("POST", f"/inbox/{item['item_id']}/{verb}", body).status_code == 404
    assert other.decide(item, "approve").status_code == 404
    assert w.one("campaign_approval") == item


def test_an_agent_can_neither_read_nor_mark(w):
    w.campaign()
    item = w.one("campaign_approval")
    calls = [
        ("GET", "/inbox", None),
        ("GET", f"{w.base}/inbox", None),
        ("POST", f"/inbox/{item['item_id']}/acknowledge", None),
        ("POST", f"/inbox/{item['item_id']}/snooze", {"snoozed_until": ahead()}),
    ]
    for method, path, body in calls:
        assert w.call(method, path, body, headers=w.host).status_code == 403, path
    assert w.env.query("SELECT * FROM owner_inbox_state") == []
