"""Setting an involvement level, what it leaves to the owner, and renewing a delegation.

The level only ever narrows: each test that shows a decision allowed also has the delegation that
covers it. Synthetic fixtures only; the real app and stores.
"""

from __future__ import annotations

import itertools
import secrets

import pytest
import test_research_experiments as experiments
import test_research_module_governance as modules
from test_approval_delegations import RULE, later, terms
from test_delegated_decisions import GateHarness, _expire, _terms
from test_delegation_rules import _rule
from test_involvement_resolution import Levels
from test_owner_bound_review_delegation import Direct

from tessera_control import involvement, research_experiment_commands
from tessera_control.approval_delegations import ApprovalDelegationCommands
from tessera_control.delegated_decisions import DelegationRefused
from tessera_control.delegation_guidance import known_codes
from tessera_control.involvement import LEVELS, set_involvement
from tessera_control.store import (
    Conflict,
    Forbidden,
    Store,
    StoreError,
    _connect,
    canonical_digest,
    utc_now,
)
from tessera_control.unattended_authority import ALWAYS_HUMAN

_clean_modules = experiments._clean_modules  # autouse: the synthetic research module
LEVEL_NAMES = tuple(LEVELS)
ESCALATED = "involvement_hands_on"


def set_level(state, actor, project_id, level, kind="project", scope_id=None, **extra):
    """Set a level through the command itself, as the route does."""
    body = {"level": level, "scope_kind": kind, "scope_id": scope_id, "reason": "test", **extra}
    status, content = set_involvement(
        Store(state), actor, project_id, secrets.token_hex(8), canonical_digest(body), body
    )
    assert status == 201
    return content


class Involved(Levels):
    def put(self, level, kind="project", scope_id=None, *, who="person", key=None, **extra):
        headers = {
            "Authorization": f"Bearer synthetic-{who}-token-" + "x" * 30,
            "Idempotency-Key": key or secrets.token_hex(8),
        }
        if who != "person":
            headers["X-Agent-Destination"] = "planner.local"
        body = {"level": level, "scope_kind": kind, "reason": "test", **extra}
        if scope_id is not None:
            body["scope_id"] = scope_id
        return self.client.post(f"/projects/{self.project}/involvement", json=body, headers=headers)

    def level(self, *args, **kwargs):
        response = self.put(*args, **kwargs)
        assert response.status_code == 201, response.text
        return response.json()

    def refused(self, campaign, delegation, actor=None):
        with pytest.raises(DelegationRefused) as caught:
            self.approve(campaign, delegation, actor)
        assert caught.value.escalation_recorded is True
        status = self.env.query("SELECT status FROM campaigns WHERE id=?", campaign["id"])
        assert status[0][0] == "submitted"
        return caught.value.reasons

    def post(self, path, body, who="person"):
        headers = {
            "Authorization": f"Bearer synthetic-{who}-token-" + "x" * 30,
            "Idempotency-Key": secrets.token_hex(8),
            **({} if who == "person" else {"X-Agent-Destination": "planner.local"}),
        }
        return self.client.post(path, json=body, headers=headers)

    def report(self, agent, who="host"):
        path = f"/projects/{self.project}/agents/{agent}/reports"
        assert self.post(path, {"status": {"state": "running"}}, who).status_code == 201


@pytest.fixture
def w(tmp_path):
    return Involved(tmp_path)


# -- setting a level ----------------------------------------------------------------------------


def test_the_effective_level_is_the_lowest_of_every_combination(w):
    w.create()
    campaign = w.campaign()["id"]
    for project, own, agent in itertools.product(LEVEL_NAMES, repeat=3):
        w.level(project)
        w.level(own, "campaign", campaign)
        w.level(agent, "agent", "chem")
        found = w.read(campaign_id=campaign, agent="chem")
        assert found["effective_level"] == min((project, own, agent), key=LEVELS.get)
        assert w.read()["effective_level"] == project
        assert w.read(agent="other")["effective_level"] == project


def test_a_setting_is_an_append_only_revision_with_its_event(w):
    w.create()
    first = w.level("autonomous", reason="overnight sweep")
    assert (first["setting"]["revision"], first["previous_level"]) == (1, None)
    assert first["setting"]["reason"] == "overnight sweep"
    assert first["involvement"]["effective_level"] == "autonomous"
    second = w.level("hands_on")
    assert (second["setting"]["revision"], second["previous_level"]) == (2, "autonomous")
    assert second["involvement"]["effective_level"] == "hands_on"
    rows = w.env.query("SELECT * FROM involvement_settings ORDER BY revision")
    assert [row["level"] for row in rows] == ["autonomous", "hands_on"]
    assert {(row["set_by"], row["set_by_kind"]) for row in rows} == {
        (w.env.human("person")["id"], "human")
    }
    events = [event["payload"] for event in w.env.events("project.involvement_set")]
    assert [(e["level"], e["previous_level"]) for e in events] == [
        ("autonomous", None), ("hands_on", "autonomous"),
    ]  # fmt: skip
    assert {e["decision_class"] for e in events} == {"human_session"}


def test_a_repeated_key_and_a_stale_revision_change_nothing(w):
    assert w.put("escalation", key="same").json() == w.put("escalation", key="same").json()
    assert w.put("autonomous", key="same").status_code == 409
    assert w.put("autonomous", expected_revision=0).status_code == 409
    assert len(w.env.query("SELECT * FROM involvement_settings")) == 1
    assert w.put("autonomous", expected_revision=1).status_code == 201


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"level": "fully_automatic"}, 422),
        ({"level": "autonomous", "reason": " "}, 422),
        ({"level": "autonomous", "granted": True}, 422),
        ({"level": "autonomous", "kind": "campaign"}, 400),
        ({"level": "autonomous", "kind": "agent", "scope_id": "Not A Name"}, 400),
        ({"level": "autonomous", "kind": "project", "scope_id": "project_other"}, 400),
        ({"level": "autonomous", "kind": "campaign", "scope_id": "campaign_missing"}, 404),
    ],
)
def test_an_invalid_setting_is_refused(w, body, status):
    assert w.put(**body).status_code == status
    assert w.env.query("SELECT * FROM involvement_settings") == []


def test_another_tenant_cannot_set_a_level(w):
    token = w.env.other_org_human()["token"]
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": "other"}
    body = {"level": "autonomous", "reason": "test"}
    path = f"/projects/{w.project}/involvement"
    assert w.client.post(path, json=body, headers=headers).status_code == 404


@pytest.mark.parametrize("level", LEVEL_NAMES)
def test_only_the_owners_session_sets_a_level(w, level):
    w.level("escalation")
    actor = w.env.agent(["campaign:decide_delegated", "campaign:read", "loop:pause"], "decider")
    refused = w.put(level, who="decider")
    assert (refused.status_code, refused.json()["code"]) == (403, "owner_route_denied")
    # The command refuses on its own too, behind the route table.
    for caller in (actor, w.env.agent(None, "plain"), w.env.worker):
        with pytest.raises(Forbidden):
            set_level(w.env.state, caller, w.project, level)
    assert len(w.env.query("SELECT * FROM involvement_settings")) == 1
    assert w.read()["effective_level"] == "hands_on"  # no delegation was signed
    assert {"involvement_change", "delegation_change"} <= {code for code, _ in ALWAYS_HUMAN}


def test_an_actor_marked_as_delegated_cannot_set_a_level(w):
    connection = _connect(w.env.state / "tessera.sqlite3")
    try:
        person = Store._live_principal(connection, w.env.human("person"))
        involvement._require_owner_session(connection, person)
        for marker in ("owner_delegation", "campaign_delegated"):
            with pytest.raises(Forbidden):
                involvement._require_owner_session(connection, {**person, marker: {"id": "x"}})
    finally:
        connection.close()


# -- campaign approvals and gates ---------------------------------------------------------------


@pytest.mark.parametrize("level", [None, *LEVEL_NAMES])
def test_a_delegated_approval_at_each_level(w, level):
    delegation, campaign = w.create(), w.campaign()
    if level is not None:
        w.level(level)
    if level == "hands_on":
        assert w.refused(campaign, delegation) == [ESCALATED]
        (row,) = w.decisions(delegation["id"])
        assert (row["outcome"], row["reason"]) == ("escalated", ESCALATED)
    else:
        assert w.approve(campaign, delegation)[0] == 200


@pytest.mark.parametrize("level", ["escalation", "autonomous"])
def test_a_level_grants_nothing_the_terms_do_not_cover(w, level):
    w.level(level)
    delegation = w.create(terms=_terms(per_run=5))
    assert w.refused(w.campaign(cap=10), delegation) == ["per_run_cap_exceeded"]


@pytest.mark.parametrize("how", ["expired", "revoked"])
def test_autonomous_without_a_valid_delegation_waits_for_the_owner_and_says_why(w, how):
    w.level("autonomous")
    delegation, campaign = w.create(), w.campaign()
    _expire(w, delegation) if how == "expired" else w.revoke(delegation)
    found = w.read(campaign_id=campaign["id"])
    assert (found["configured_level"], found["effective_level"]) == ("autonomous", "hands_on")
    assert found["downgrades"] == ["no_valid_delegation"]
    assert w.refused(campaign, delegation) == [f"delegation_{how}", "no_valid_delegation"]
    path = f"/projects/{w.project}/delegation-escalations"
    headers = {"Authorization": "Bearer synthetic-person-token-" + "x" * 30}
    (asked,) = w.client.get(path, headers=headers).json()["escalations"]
    assert asked["campaign_id"] == campaign["id"] and "no_valid_delegation" in asked["reasons"]


def test_autonomous_with_no_delegation_at_all_is_hands_on(w):
    w.level("autonomous")
    found = w.read()
    assert (found["effective_level"], found["downgrades"]) == ("hands_on", ["no_valid_delegation"])
    campaign = w.campaign()
    response = w.post(
        f"/campaigns/{campaign['id']}/delegated-approval",
        {
            "delegation_id": "deleg_missing",
            "expected_revision": campaign["revision"],
            "expected_spec_digest": campaign["spec_digest"],
        },
    )
    assert response.status_code == 404


def test_a_changed_signer_credential_and_a_used_up_budget_are_named(w):
    w.level("autonomous")
    changed = w.create()
    w.rewrite(changed, "created_credential_id", w.env.owner["credential_id"])
    assert w.refused(w.campaign(), changed) == ["creator_credential_changed"]
    spent = w.create(terms=_terms(ceiling=10, per_run=10))
    assert w.approve(w.campaign(cap=10), spent)[0] == 200
    assert w.refused(w.campaign(cap=10, name="next"), spent) == [
        "ceiling_exceeded", "delegation_budget_reached",
    ]  # fmt: skip


def test_an_unreadable_level_or_policy_leaves_the_decision_to_the_owner(w):
    delegation = w.create()
    w.set("fully_automatic")  # stored by a version this one does not know
    assert w.refused(w.campaign(), delegation) == ["involvement_unknown"]
    w.env.execute("DROP TABLE involvement_settings")
    assert w.refused(w.campaign(name="next"), delegation) == ["involvement_unknown"]


def test_lowering_the_level_refuses_the_next_decision_and_stops_no_approved_work(w):
    delegation = w.create()
    w.level("autonomous")
    running = w.campaign()
    assert w.approve(running, delegation)[0] == 200
    w.level("hands_on")
    waiting = w.campaign(name="next")
    assert w.refused(waiting, delegation) == [ESCALATED]
    row = w.env.query("SELECT status FROM campaigns WHERE id=?", running["id"])[0]
    assert row["status"] == "running"
    assert w.env.query("SELECT status FROM campaign_approvals")[0]["status"] == "active"
    w.level("escalation")  # and raising it again counts for the decision after that
    assert w.approve(waiting, delegation)[0] == 200


def test_a_campaign_setting_holds_only_that_campaign_back(w):
    delegation, held, other = w.create(), w.campaign(), w.campaign(name="other")
    w.level("autonomous")
    w.level("hands_on", "campaign", held["id"])
    assert w.refused(held, delegation) == [ESCALATED]
    assert w.approve(other, delegation)[0] == 200


def test_an_agent_setting_follows_the_agent_whose_work_it_is_and_the_one_deciding(w):
    delegation = w.create()
    host = w.env.agent(["loop:pause", "campaign:submit", "campaign:read"], "host")
    decider = w.env.agent(["campaign:decide_delegated", "loop:pause", "campaign:read"], "decider")
    submitted = [
        w.env.submit(actor=host, spec=w.env.spec(budget_cap_cents=10, name=name))
        for name in ("one", "two")
    ]
    # A name nobody holds yet may be any agent that has not said which one it is.
    w.level("hands_on", "agent", "chem")
    assert w.refused(submitted[0], delegation, decider) == [ESCALATED]
    w.report("other", "decider")
    w.report("chem")
    assert w.refused(submitted[1], delegation, decider) == [ESCALATED]
    assert w.approve(w.campaign(name="mine"), delegation, decider)[0] == 200
    w.level("autonomous", "agent", "chem")
    w.level("hands_on", "agent", "other")
    assert w.refused(submitted[0], delegation, decider) == [ESCALATED]
    w.level("autonomous", "agent", "other")
    assert w.approve(submitted[0], delegation, decider)[0] == 200


@pytest.mark.parametrize("level", LEVEL_NAMES)
def test_a_delegated_gate_decision_at_each_level(tmp_path, level):
    gate = GateHarness(tmp_path)
    delegation = gate.delegation(_rule(gate.world, gate.lock))
    set_level(gate.world.state, gate.world.owner, gate.world.project["id"], level)
    if level == "hands_on":
        with pytest.raises(DelegationRefused) as caught:
            gate.decide(delegation)
        assert caught.value.reasons == [ESCALATED]
    else:
        assert gate.decide(delegation)[1]["decision"] == "go"


# -- run-time reviews ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", LEVEL_NAMES)
def test_a_delegated_review_reads_the_level_when_the_stage_stops(tmp_path, level):
    world = Direct(tmp_path)
    delegation = world.delegate()
    world.approve_direct(review_delegation_id=delegation["id"])
    set_level(world.env.state, world.human, world.env.project["id"], level)
    world.start()
    if level == "hands_on":
        world.tick_until(lambda: world.events("campaign.stage_awaiting_human") != [])
        assert ESCALATED in world.declined()
        assert world.row("SELECT 1 FROM campaign_review_preapproval_uses") is None
    else:
        world.tick_until_phase("awaiting_lease")
        assert world.declined() == []


# -- experiment locks and amendments, module changes --------------------------------------------


@pytest.mark.parametrize("signed", [True, False])
@pytest.mark.parametrize("level", [None, *LEVEL_NAMES])
def test_first_locks_and_amendments_at_each_level(tmp_path, level, signed):
    env, client, _, human = experiments._world(tmp_path)
    rule = {"kinds": ["plan"], "amendments": signed}
    record = experiments._delegation(env, "d", experiment_rule=rule)
    decider = experiments._agent(env, ["experiments:decide_delegated"], "decider")
    if level is not None:
        set_level(env.state, env.human(), env.project["id"], level)
    created = experiments._created(client, human, "c1")

    def lock(version, key):
        answer = experiments._delegated(client, version, record["id"], decider, key)
        return [] if answer.status_code == 200 else answer.json()["reasons"]

    first = lock(created["version"], "first")
    assert first == ([ESCALATED] if level == "hands_on" else [])
    if first:  # the owner locks it, so that there is something to amend
        assert experiments._lock(client, created["version"], human, "own").status_code == 200
    amendment = experiments._post(
        client,
        f"/experiments/{created['id']}/versions",
        {"content": experiments.content(title="Revised"), "reason": "tightened the wording"},
        human,
        "v2",
    ).json()
    expected = {
        None: set(),
        "hands_on": {ESCALATED},
        "escalation": {"involvement_amendment_needs_owner"},
        "autonomous": set(),
    }[level]
    # The level never stands in for the signed rule.
    expected |= set() if signed else {"experiment_amendment_not_allowed"}
    assert set(lock(amendment, "amend")) == expected


@pytest.mark.parametrize("delegated", [True, False])
@pytest.mark.parametrize("level", [None, *LEVEL_NAMES])
def test_an_agents_two_step_lock_at_each_level(tmp_path, level, delegated):
    """This lock names no delegation, yet no person decides it: the level holds here too."""
    env, client, _, human = experiments._world(tmp_path)
    if delegated:
        experiments._delegation(env, "d", experiment_rule={"kinds": ["plan"]})
    author = experiments._agent(env, ["experiments:propose", "experiments:read"], "author")
    peer = experiments._agent(env, ["experiments:propose", "experiments:read"], "peer")
    if level is not None:
        set_level(env.state, env.human(), env.project["id"], level)

    def lock(version, key):
        base = f"/experiments/versions/{version['id']}"
        preview = client.get(f"{base}/lock-preview", headers=peer).json()
        body = {
            "preview_digest": preview["preview_digest"],
            "expected_content_digest": version["content_digest"],
        }
        answer = experiments._post(client, f"{base}/lock-commit", body, peer, key)
        assert answer.status_code in (200, 409), answer.text
        return [] if answer.status_code == 200 else answer.json()["reasons"]

    created = experiments._created(client, author, "c1")
    blocked = [] if delegated or level is None else ["no_valid_delegation"]
    blocked = [ESCALATED] if level == "hands_on" else blocked
    assert lock(created["version"], "first") == blocked
    if blocked:
        assert experiments._lock(client, created["version"], human, "own").status_code == 200
    amendment = experiments._post(
        client,
        f"/experiments/{created['id']}/versions",
        {"content": experiments.content(title="Revised"), "reason": "tightened the wording"},
        author,
        "v2",
    ).json()
    extra = ["involvement_amendment_needs_owner"] if level == "escalation" else []
    assert sorted(lock(amendment, "amend")) == sorted(extra + blocked)


@pytest.mark.parametrize("level", LEVEL_NAMES)
def test_a_delegated_module_change_at_each_level(tmp_path, level):
    env, client, _, human = modules._world(tmp_path)
    record = modules._delegation(env, "d", module_rule=modules.ENABLE_RULE)
    decider = modules._agent(env, ["modules:decide_delegated"], "decider")
    set_level(env.state, env.human(), env.project["id"], level)
    proposal = modules._post(
        client,
        "/modules/tessera.synthetic/enable",
        modules._enable(env),
        human,
        "p1",
    )
    assert proposal.status_code == 201, proposal.text
    answer = modules._delegated(client, proposal.json(), record["id"], decider, "decide")
    if level == "hands_on":
        assert (answer.status_code, answer.json()["reasons"]) == (409, [ESCALATED])
    else:
        assert answer.status_code == 200, answer.text


def _elsewhere(env, **rules):
    """A delegation of a second project, whose level is as high as it goes."""
    other = "project_elsewhere"
    env.execute(
        "INSERT INTO projects (id, org_id, name, created_at) VALUES (?, ?, 'elsewhere', ?)",
        other,
        env.project["org_id"],
        utc_now(),
    )
    body = {"terms": terms(**rules), "expires_at": later()}
    status, record = ApprovalDelegationCommands(env.state).create_approval_delegation(
        env.human(), other, secrets.token_hex(8), canonical_digest(body), body
    )
    assert status == 201
    set_level(env.state, env.human(), other, "autonomous")
    return record


def _hold_back(env, scope):
    """The deciding agent's own project, or its own agent setting there, is ``hands_on``."""
    if scope == "agent":
        set_level(env.state, env.human(), env.project["id"], "autonomous")
        set_level(env.state, env.human(), env.project["id"], "hands_on", "agent", "chemist")
    else:
        set_level(env.state, env.human(), env.project["id"], "hands_on")


@pytest.mark.parametrize("path", ["delegated", "two_step"])
@pytest.mark.parametrize("scope", ["project", "agent"])
def test_another_projects_delegation_does_not_lock_an_experiment(
    tmp_path, monkeypatch, scope, path
):
    env, client, _, human = experiments._world(tmp_path)
    rule = {"experiment_rule": {"kinds": ["plan"]}}
    own, other = experiments._delegation(env, "own", **rule), _elsewhere(env, **rule)
    scopes = ["experiments:propose", "experiments:read", "experiments:decide_delegated"]
    decider = experiments._agent(env, scopes, "decider")
    _hold_back(env, scope)
    version = experiments._created(client, human, "c1")["version"]
    if path == "two_step":  # only a lock that stops campaigns names a delegation here
        monkeypatch.setattr(
            research_experiment_commands, "_lock_impact", lambda connection, version: ([], 2)
        )

    def lock(record):
        if path == "delegated":
            return experiments._delegated(client, version, record["id"], decider, record["id"])
        base = f"/experiments/versions/{version['id']}"
        body = {
            "preview_digest": client.get(f"{base}/lock-preview", headers=decider).json()[
                "preview_digest"
            ],
            "expected_content_digest": version["content_digest"],
            "delegation_id": record["id"],
        }
        return experiments._post(client, f"{base}/lock-commit", body, decider, record["id"])

    assert lock(other).status_code == 404
    # Nothing is written to the other project's records either.
    assert env.query("SELECT 1 FROM experiment_definition_delegated_decisions") == []
    refused = lock(own)
    assert refused.status_code == 409 and ESCALATED in refused.json()["reasons"]


@pytest.mark.parametrize("scope", ["project", "agent"])
def test_another_projects_delegation_does_not_change_a_module(tmp_path, scope):
    env, client, _, human = modules._world(tmp_path)
    rule = {"module_rule": modules.ENABLE_RULE}
    own, other = modules._delegation(env, "own", **rule), _elsewhere(env, **rule)
    decider = modules._agent(env, ["modules:decide_delegated"], "decider")
    _hold_back(env, scope)
    proposal = modules._post(
        client, "/modules/tessera.synthetic/enable", modules._enable(env), human, "p1"
    ).json()
    refused = modules._delegated(client, proposal, other["id"], decider, "other")
    assert refused.status_code == 404
    assert env.query("SELECT 1 FROM research_module_delegated_decisions") == []
    held = modules._delegated(client, proposal, own["id"], decider, "own")
    assert (held.status_code, held.json()["reasons"]) == (409, [ESCALATED])


# -- what the owner is shown --------------------------------------------------------------------


def test_the_authority_view_names_the_level_that_blocks_a_delegation(w):
    w.create()
    path = f"/projects/{w.project}/unattended-authority"
    headers = {"Authorization": "Bearer synthetic-person-token-" + "x" * 30}
    (shown,) = w.client.get(path, headers=headers).json()["delegations"]
    assert (shown["effective"], shown["blocked_by"]) == (True, [])
    w.level("hands_on")
    (shown,) = w.client.get(path, headers=headers).json()["delegations"]
    assert (shown["effective"], shown["blocked_by"]) == (False, [ESCALATED])


def test_every_level_reason_has_guidance():
    codes = {
        value
        for name, value in vars(involvement).items()
        if name.isupper()
        and isinstance(value, str)
        and name not in {"HANDS_ON", "ESCALATION", "AUTONOMOUS", "BOUNDARY", "SET_EVENT"}
        and not name.startswith("_")
        and value.isidentifier()
    } - {involvement.HOST_EVENT}
    assert len(codes - {"owner_delegation", "campaign_delegated"}) == 6
    assert codes - {"owner_delegation", "campaign_delegated"} <= set(known_codes())


# -- renewing a delegation ----------------------------------------------------------------------


def _renew(w, record, who="person", **over):
    body = {"expected_revision": record["revision"], "expires_at": later(29.9), **over}
    return w.post(f"/approval-delegations/{record['id']}/renew", body, who)


@pytest.mark.parametrize("expired", [False, True])
def test_renewal_signs_a_new_delegation_with_the_same_terms(w, expired):
    gates = [{"name": "primary", "bound_outcome": RULE}]
    record = w.create(terms={**_terms(), "gate_rules": gates})
    if expired:
        _expire(w, record)
    before = w.row(record["id"])
    response = _renew(w, record)
    assert response.status_code == 201, response.text
    renewed = response.json()
    assert renewed["id"] != record["id"] and renewed["renewed_from"] == record["id"]
    assert renewed["terms"] == record["terms"]
    assert renewed["terms_digest"] == record["terms_digest"]
    assert (renewed["state"], renewed["revision"]) == ("active", 1)
    signer = w.env.human("person")
    assert renewed["created_by_principal_id"] == signer["id"] != record["created_by_principal_id"]
    assert renewed["created_credential_id"] == signer["credential_id"]
    assert w.row(record["id"]) == before  # the old record is left exactly as it was
    event = w.env.events("campaign.delegation_created")[-1]["payload"]
    assert (event["delegation_id"], event["renewed_from"]) == (renewed["id"], record["id"])
    assert w.approve(w.campaign(), renewed)[0] == 200


def test_renewal_brings_an_expired_level_back(w):
    w.level("autonomous")
    record = w.create()
    _expire(w, record)
    assert w.read()["effective_level"] == "hands_on"
    assert _renew(w, record).status_code == 201
    assert w.read()["effective_level"] == "autonomous"


@pytest.mark.parametrize("days", [30.1, 60, -1])
def test_renewal_keeps_the_thirty_day_limit(w, days):
    record = w.create()
    response = _renew(w, record, expires_at=later(days))
    assert response.status_code == 400 and "within 30 days" in response.text
    assert len(w.env.query("SELECT id FROM approval_delegations")) == 1


def test_a_revoked_changed_or_unreadable_delegation_is_not_renewed(w):
    record = w.create()
    assert _renew(w, record, expected_revision=2).status_code == 409
    assert _renew(w, record, terms=_terms(ceiling=999)).status_code == 422  # terms never change
    w.revoke(record)
    assert _renew(w, record, expected_revision=2).status_code == 409
    damaged = w.create()
    w.rewrite(damaged, "terms_digest", "0" * 64)
    assert _renew(w, damaged).status_code == 409
    assert len(w.env.query("SELECT id FROM approval_delegations")) == 2


def test_only_the_owner_renews(w):
    record = w.create()
    scopes = ["campaign:decide_delegated", "campaign:read"]
    decider = w.env.agent(scopes, "decider")
    refused = _renew(w, record, "decider")
    assert (refused.status_code, refused.json()["code"]) == (403, "owner_route_denied")
    body = {"expected_revision": 1, "expires_at": later()}
    store = ApprovalDelegationCommands(w.env.state)
    for caller in (decider, w.env.agent(None, "plain"), w.env.worker):
        with pytest.raises(Forbidden):
            store.renew_approval_delegation(
                caller, record["id"], secrets.token_hex(8), canonical_digest(body), body
            )
    token = w.env.other_org_human()["token"]
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": "other"}
    path = f"/approval-delegations/{record['id']}/renew"
    assert w.client.post(path, json=body, headers=headers).status_code == 404
    assert len(w.env.query("SELECT id FROM approval_delegations")) == 1


def test_invalid_requests_to_the_commands_are_store_errors(w):
    with pytest.raises(StoreError, match="level"):
        set_level(w.env.state, w.env.human(), w.project, "all")
    with pytest.raises(Conflict, match="revision"):
        set_level(w.env.state, w.env.human(), w.project, "hands_on", expected_revision=4)
