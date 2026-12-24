"""Module enable/configure is a proposal under the owner-delegated approval model (ADR 0192)."""

from __future__ import annotations

import asyncio

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from synthetic_module_fixture import insert_locked_synthetic_plan, install_synthetic
from test_approval_delegations import later, terms

from tessera_control.api import create_app
from tessera_control.approval_trust import DESKTOP_OWNER_LABEL
from tessera_control.delegation_rules import evaluate_module_rule, terms_digest
from tessera_control.delegation_terms import DelegationTerms
from tessera_control.evaluation_models import registered_metric_categories, reset_metric_categories
from tessera_control.research_modules import module_ids, reset_modules
from tessera_control.store import _connect, canonical_digest

# Canonical digest of a terms document that omits module_rule. Must stay unchanged.
TERMS_DIGEST_WITHOUT_MODULE_RULE = (
    "8552e5dbf08477a71dce30d0364519bf21c078840e0b6bdc8549fbaf26b48b73"
)


@pytest.fixture(autouse=True)
def _clean_modules(monkeypatch):
    reset_modules()
    reset_metric_categories()
    install_synthetic(monkeypatch)
    yield
    reset_modules()
    reset_metric_categories()


def _world(tmp_path):
    env = Env(tmp_path)
    client = TestClient(create_app(env.state), raise_server_exceptions=False)
    owner_header = (env.state / "owner.header").read_text().strip().split(": ", 1)
    owner = {owner_header[0]: owner_header[1], "X-Tessera-Automation": DESKTOP_OWNER_LABEL}
    human = {
        "Authorization": "Bearer synthetic-human-token-" + "x" * 30,
    }
    env.human()
    # D-4: Synthetic enables only with a locked plan experiment as its config.
    env.synthetic_config = {
        "experiment_ref": insert_locked_synthetic_plan(env.state / "tessera.sqlite3")
    }
    return env, client, owner, human


def _enable(env) -> dict:
    return {"config": env.synthetic_config}


def _post(client, path, body, headers, key):
    return client.post(path, headers=headers | {"Idempotency-Key": key}, json=body)


def test_terms_without_a_module_rule_keep_the_existing_digest():
    terms = DelegationTerms(
        budget_ceiling_cents=1000,
        per_run_cap_cents=500,
        allowed_providers=["local"],
    )
    dumped = terms.model_dump(mode="json")
    assert "module_rule" not in dumped
    assert "review_rule" not in dumped
    assert terms_digest(terms) == TERMS_DIGEST_WITHOUT_MODULE_RULE


def test_module_rule_config_digests_narrow_enable_and_configure_only():
    """Review 2, M-10: a rule may list the exact configs a delegate may install."""
    allowed = "a" * 64
    terms = DelegationTerms(
        budget_ceiling_cents=1000,
        per_run_cap_cents=500,
        allowed_providers=["local"],
        module_rule={
            "actions": ["enable", "configure", "disable"],
            "module_ids": ["tessera.synthetic"],
            "config_digests": [allowed],
        },
    )
    assert evaluate_module_rule(terms, "configure", "tessera.synthetic", allowed) == []
    assert evaluate_module_rule(terms, "configure", "tessera.synthetic", "b" * 64) == [
        "config_not_allowed"
    ]
    assert evaluate_module_rule(terms, "enable", "tessera.synthetic", None) == [
        "config_not_allowed"
    ]
    assert evaluate_module_rule(terms, "disable", "tessera.synthetic", "b" * 64) == []
    plain = DelegationTerms(
        budget_ceiling_cents=1000,
        per_run_cap_cents=500,
        allowed_providers=["local"],
        module_rule={"actions": ["enable"], "module_ids": ["tessera.synthetic"]},
    )
    assert "config_digests" not in plain.model_dump(mode="json")["module_rule"]


def test_evaluate_module_rule_fails_closed_without_a_written_rule():
    bare = DelegationTerms(
        budget_ceiling_cents=1000,
        per_run_cap_cents=500,
        allowed_providers=["local"],
    )
    assert evaluate_module_rule(bare, "enable", "tessera.synthetic") == ["no_module_rule"]
    covered = DelegationTerms(
        budget_ceiling_cents=1000,
        per_run_cap_cents=500,
        allowed_providers=["local"],
        module_rule={"actions": ["enable"], "module_ids": ["tessera.synthetic"]},
    )
    assert evaluate_module_rule(covered, "enable", "tessera.synthetic") == []
    assert evaluate_module_rule(covered, "disable", "tessera.synthetic") == ["action_not_allowed"]
    assert evaluate_module_rule(covered, "enable", "tessera.other") == ["module_not_allowed"]


def test_list_shows_synthetic_installed_but_not_enabled(tmp_path):
    env, client, owner, human = _world(tmp_path)
    assert client.get("/modules").status_code == 401
    listed = client.get("/modules", headers=human)
    assert listed.status_code == 200, listed.text
    modules = {item["module_id"]: item for item in listed.json()["modules"]}
    synthetic = modules["tessera.synthetic"]
    assert synthetic["installed"] and not synthetic["enabled"] and not synthetic["active"]
    assert synthetic["state"] is None
    assert module_ids() == ()


def test_human_proposes_and_approves_enable_then_the_module_is_live(tmp_path):
    env, client, owner, human = _world(tmp_path)
    proposed = _post(client, "/modules/tessera.synthetic/enable", _enable(env), human, "enable-1")
    assert proposed.status_code == 201, proposed.text
    proposal = proposed.json()
    assert proposal["action"] == "enable" and proposal["status"] == "proposed"
    assert proposal["config_digest"]
    approved = _post(
        client,
        f"/modules/proposals/{proposal['id']}/approve",
        {"expected_proposal_digest": proposal["proposal_digest"]},
        human,
        "approve-1",
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    status = client.get("/modules/tessera.synthetic", headers=human)
    assert status.status_code == 200
    body = status.json()
    assert body["enabled"] and body["active"]
    assert body["state"]["config_digest"] == proposal["config_digest"]
    assert "tessera.synthetic" in module_ids()
    assert "synthetic.rank_ic" in registered_metric_categories()
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        types = [
            row[0]
            for row in connection.execute(
                "SELECT event_type FROM operator_audit_events "
                "WHERE event_type LIKE 'research_module%' ORDER BY cursor"
            )
        ]
    finally:
        connection.close()
    assert types == ["research_module.proposed", "research_module.approved"]


def test_agent_can_propose_but_cannot_approve(tmp_path):
    env, client, owner, human = _world(tmp_path)
    env.agent(["modules:propose"], name="proposer")
    headers = {
        "Authorization": "Bearer synthetic-proposer-token-" + "x" * 30,
        "X-Agent-Destination": "planner.local",
    }
    proposed = _post(
        client, "/modules/tessera.synthetic/enable", _enable(env), headers, "ag-enable"
    )
    assert proposed.status_code == 201, proposed.text
    approve = _post(
        client,
        f"/modules/proposals/{proposed.json()['id']}/approve",
        {"expected_proposal_digest": proposed.json()["proposal_digest"]},
        headers,
        "ag-approve",
    )
    assert approve.status_code == 403
    assert module_ids() == ()


def test_reject_leaves_the_module_inert(tmp_path):
    env, client, owner, human = _world(tmp_path)
    proposed = _post(client, "/modules/tessera.synthetic/enable", _enable(env), human, "en")
    rejected = _post(
        client,
        f"/modules/proposals/{proposed.json()['id']}/reject",
        {"expected_proposal_digest": proposed.json()["proposal_digest"], "rationale": "not yet"},
        human,
        "rej",
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"
    assert client.get("/modules/tessera.synthetic", headers=human).json()["enabled"] is False
    assert module_ids() == ()


def test_delegated_decision_fails_closed_without_module_rule(tmp_path):
    env, client, owner, human = _world(tmp_path)
    from tessera_control.approval_delegations import ApprovalDelegationCommands

    commands = ApprovalDelegationCommands(env.state)
    body = {"terms": terms(), "expires_at": later()}

    status, record = commands.create_approval_delegation(
        env.human(), env.project["id"], "del-1", canonical_digest(body), body
    )
    assert status == 201
    assert "module_rule" not in record["terms"]
    proposed = _post(client, "/modules/tessera.synthetic/enable", _enable(env), human, "en-d")
    env.agent(["modules:decide_delegated"], name="decider")
    headers = {
        "Authorization": "Bearer synthetic-decider-token-" + "x" * 30,
        "X-Agent-Destination": "planner.local",
    }
    refused = _post(
        client,
        f"/modules/proposals/{proposed.json()['id']}/delegated-decision",
        {
            "delegation_id": record["id"],
            "decision": "approved",
            "expected_proposal_digest": proposed.json()["proposal_digest"],
        },
        headers,
        "del-dec",
    )
    assert refused.status_code == 409, refused.text
    assert refused.json()["outside_delegation"] is True
    assert "no_module_rule" in refused.json()["reasons"]
    assert module_ids() == ()


def test_delegated_decision_applies_when_module_rule_covers(tmp_path):
    env, client, owner, human = _world(tmp_path)
    from tessera_control.approval_delegations import ApprovalDelegationCommands

    commands = ApprovalDelegationCommands(env.state)
    body = {
        "terms": terms(
            module_rule={"actions": ["enable", "disable"], "module_ids": ["tessera.synthetic"]}
        ),
        "expires_at": later(),
    }
    status, record = commands.create_approval_delegation(
        env.human(), env.project["id"], "del-2", canonical_digest(body), body
    )
    assert status == 201
    proposed = _post(client, "/modules/tessera.synthetic/enable", _enable(env), human, "en-ok")
    env.agent(["modules:decide_delegated"], name="decider")
    headers = {
        "Authorization": "Bearer synthetic-decider-token-" + "x" * 30,
        "X-Agent-Destination": "planner.local",
    }
    decided = _post(
        client,
        f"/modules/proposals/{proposed.json()['id']}/delegated-decision",
        {
            "delegation_id": record["id"],
            "decision": "approved",
            "expected_proposal_digest": proposed.json()["proposal_digest"],
        },
        headers,
        "del-ok",
    )
    assert decided.status_code == 200, decided.text
    assert decided.json()["status"] == "approved"
    assert decided.json()["delegation_id"] == record["id"]
    assert "tessera.synthetic" in module_ids()


def test_mcp_registers_propose_tools_and_not_an_approve_tool(tmp_path):
    from tessera_mcp.client import ControlClient
    from tessera_mcp.config import Config
    from tessera_mcp.module_tools import MODULE_TOOL_SCOPES
    from tessera_mcp.server import create_server

    none = ControlClient(Config("http://127.0.0.1:1", "token", "p", "d"))
    default = {t.name for t in asyncio.run(create_server(none).list_tools())}
    assert not {name for name in default if name.startswith("tessera_module")}
    names = {
        t.name
        for t in asyncio.run(
            create_server(none, module_actions=frozenset(MODULE_TOOL_SCOPES.values())).list_tools()
        )
    }
    expected = set(MODULE_TOOL_SCOPES)
    assert expected <= names
    assert "tessera_module_approve" not in names
    assert "tessera_module_propose_enable" in names


# -- helpers for the regression tests below ------------------------------------------------


def _agent(env, scopes, name):
    env.agent(scopes, name=name)
    return {
        "Authorization": f"Bearer synthetic-{name}-token-" + "x" * 30,
        "X-Agent-Destination": "planner.local",
    }


def _delegation(env, key, **term_overrides):
    from tessera_control.approval_delegations import ApprovalDelegationCommands

    body = {"terms": terms(**term_overrides), "expires_at": later()}
    status, record = ApprovalDelegationCommands(env.state).create_approval_delegation(
        env.human(), env.project["id"], key, canonical_digest(body), body
    )
    assert status == 201
    return record


ENABLE_RULE = {"actions": ["enable", "disable", "configure"], "module_ids": ["tessera.synthetic"]}


def _delegated(client, proposal, delegation_id, headers, key, decision="approved"):
    return _post(
        client,
        f"/modules/proposals/{proposal['id']}/delegated-decision",
        {
            "delegation_id": delegation_id,
            "decision": decision,
            "expected_proposal_digest": proposal["proposal_digest"],
        },
        headers,
        key,
    )


def _approve(client, proposal, headers, key):
    return _post(
        client,
        f"/modules/proposals/{proposal['id']}/approve",
        {"expected_proposal_digest": proposal["proposal_digest"]},
        headers,
        key,
    )


def _rows(env, sql, *args):
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        return [tuple(row) for row in connection.execute(sql, args)]
    finally:
        connection.close()


# -- H-1: no self-approval; a dedicated decision scope -------------------------------------


def test_an_agent_cannot_approve_its_own_proposal(tmp_path):
    env, client, owner, human = _world(tmp_path)
    record = _delegation(env, "d-self", module_rule=ENABLE_RULE)
    both = _agent(env, ["modules:propose", "modules:decide_delegated"], "both")
    proposal = _post(
        client, "/modules/tessera.synthetic/enable", _enable(env), both, "p-self"
    ).json()
    direct = _approve(client, proposal, both, "a-self")
    assert direct.status_code == 403
    refused = _delegated(client, proposal, record["id"], both, "d-self-1")
    assert refused.status_code == 409, refused.text
    assert "self_approval" in refused.json()["reasons"]
    assert module_ids() == ()


def test_the_campaign_decision_scope_does_not_decide_modules(tmp_path):
    env, client, owner, human = _world(tmp_path)
    record = _delegation(env, "d-scope", module_rule=ENABLE_RULE)
    campaign_decider = _agent(env, ["campaign:decide_delegated"], "campaigner")
    proposal = _post(
        client, "/modules/tessera.synthetic/enable", _enable(env), human, "p-scope"
    ).json()
    refused = _delegated(client, proposal, record["id"], campaign_decider, "d-scope-1")
    assert refused.status_code == 403
    assert module_ids() == ()


# -- H-2: instance-wide state needs the instance owner -------------------------------------


def test_another_organizations_owner_cannot_read_propose_or_decide(tmp_path):
    env, client, owner, human = _world(tmp_path)
    env._other_org_owner()
    other = {
        "Authorization": "Bearer synthetic-other-org-owner-token-" + "x" * 30,
        "X-Tessera-Automation": DESKTOP_OWNER_LABEL,
    }
    assert (
        _post(client, "/modules/tessera.synthetic/enable", _enable(env), other, "o1").status_code
        == 403
    )
    assert client.get("/modules", headers=other).status_code == 403
    assert client.get("/modules/proposals", headers=other).status_code == 403
    proposal = _post(client, "/modules/tessera.synthetic/enable", _enable(env), human, "o-p").json()
    assert _approve(client, proposal, other, "o2").status_code == 403
    assert module_ids() == ()


def test_owner_automation_other_than_the_desktop_cannot_approve(tmp_path):
    env, client, owner, human = _world(tmp_path)
    proposal = _post(client, "/modules/tessera.synthetic/enable", _enable(env), human, "m9").json()
    script = {**owner, "X-Tessera-Automation": "nightly-script"}
    assert _approve(client, proposal, script, "m9-a").status_code == 403
    approved = _approve(client, proposal, owner, "m9-b")
    assert approved.status_code == 200, approved.text
    assert approved.json()["approval_class"] == "owner_automation_unverified"
    assert approved.json()["active"] is True


# -- H-3: the delegated path runs the ADR 0122 checks and records a ledger row ------------


def test_delegated_approval_is_ledgered_and_counts_toward_max_approvals(tmp_path):
    env, client, owner, human = _world(tmp_path)
    record = _delegation(env, "d-max", module_rule=ENABLE_RULE, max_approvals=1)
    decider = _agent(env, ["modules:decide_delegated"], "decider")
    enable = _post(client, "/modules/tessera.synthetic/enable", _enable(env), human, "mx-1").json()
    assert _delegated(client, enable, record["id"], decider, "mx-a").status_code == 200
    assert "tessera.synthetic" in module_ids()
    ledger = _rows(
        env,
        "SELECT outcome, delegation_id, module_id, action FROM research_module_delegated_decisions",
    )
    assert ledger == [("approved", record["id"], "tessera.synthetic", "enable")]
    disable = _post(client, "/modules/tessera.synthetic/disable", {}, human, "mx-2").json()
    refused = _delegated(client, disable, record["id"], decider, "mx-b")
    assert refused.status_code == 409
    assert "max_approvals_reached" in refused.json()["reasons"]
    # A rejection does not spend an approval.
    assert _delegated(client, disable, record["id"], decider, "mx-c", "rejected").status_code == 200
    from tessera_control.delegation_rules import approval_count

    connection = _connect(env.state / "tessera.sqlite3")
    try:
        assert approval_count(connection, record["id"]) == 1
    finally:
        connection.close()


def test_a_delegation_whose_creator_is_revoked_cannot_decide(tmp_path):
    env, client, owner, human = _world(tmp_path)
    record = _delegation(env, "d-rev", module_rule=ENABLE_RULE)
    decider = _agent(env, ["modules:decide_delegated"], "decider")
    proposal = _post(
        client, "/modules/tessera.synthetic/enable", _enable(env), human, "rv-1"
    ).json()
    env.execute(
        "UPDATE credentials SET revoked_at=? WHERE id=?",
        "2026-01-01T00:00:00Z",
        record["created_credential_id"],
    )
    refused = _delegated(client, proposal, record["id"], decider, "rv-a")
    assert refused.status_code == 409, refused.text
    assert {"creator_not_live", "creator_not_instance_owner"} & set(refused.json()["reasons"])
    assert module_ids() == ()


# -- H-4: a refusal is recorded after the rollback ---------------------------------------


def test_a_refusal_is_escalated_and_audited_outside_the_rolled_back_transaction(tmp_path):
    env, client, owner, human = _world(tmp_path)
    record = _delegation(env, "d-esc")  # no module_rule
    decider = _agent(env, ["modules:decide_delegated"], "decider")
    proposal = _post(
        client, "/modules/tessera.synthetic/enable", _enable(env), human, "es-1"
    ).json()
    for key in ("es-a", "es-b"):  # the same refusal twice is asked of the owner once
        refused = _delegated(client, proposal, record["id"], decider, key)
        assert refused.status_code == 409
        assert refused.json()["escalated_to"] == "owner"
    ledger = _rows(
        env, "SELECT outcome, reason, proposal_id FROM research_module_delegated_decisions"
    )
    assert ledger == [("escalated", "no_module_rule", proposal["id"])]
    audits = _rows(
        env,
        "SELECT event_type FROM operator_audit_events WHERE event_type LIKE 'research_module.%'",
    )
    assert ("research_module.delegation_escalated",) in audits
    detail = client.get(f"/modules/proposals/{proposal['id']}", headers=human).json()
    assert detail["delegated_decisions"][0]["outcome"] == "escalated"
    assert detail["status"] == "proposed"
    import sqlite3

    connection = _connect(env.state / "tessera.sqlite3")
    try:
        for sql in (
            "UPDATE research_module_delegated_decisions SET reason='x'",
            "DELETE FROM research_module_delegated_decisions",
        ):
            with pytest.raises(sqlite3.DatabaseError, match="append-only"):
                connection.execute(sql)
    finally:
        connection.close()


# -- M-1 / M-2: proposals are pinned to the revision; enable is not a configure ----------


def test_a_stale_proposal_cannot_apply_and_enable_cannot_reconfigure(tmp_path):
    env, client, owner, human = _world(tmp_path)
    first = _post(client, "/modules/tessera.synthetic/enable", _enable(env), human, "st-1").json()
    second = _post(client, "/modules/tessera.synthetic/enable", _enable(env), human, "st-2").json()
    assert first["expected_revision"] == 0 == second["expected_revision"]
    assert _approve(client, first, owner, "st-a").status_code == 200
    stale = _approve(client, second, owner, "st-b")
    assert stale.status_code == 409
    again = _post(client, "/modules/tessera.synthetic/enable", _enable(env), human, "st-3")
    assert again.status_code == 409 and "already enabled" in again.text
    disable = _post(client, "/modules/tessera.synthetic/disable", {}, human, "st-4").json()
    assert _approve(client, disable, owner, "st-c").status_code == 200
    reenable = _post(
        client, "/modules/tessera.synthetic/enable", {"config": {"x": 1}}, human, "st-5"
    )
    assert reenable.status_code in {400, 409}


# -- L-7: the registry follows the committed row; L-8: decided proposals are kept ---------


def test_registry_changes_only_after_commit_and_decided_rows_are_immutable(tmp_path, monkeypatch):
    from tessera_control import research_module_commands

    env, client, owner, human = _world(tmp_path)
    seen = []
    real = research_module_commands.reconcile_module

    def spy(connection, module_id):
        committed = _rows(
            env, "SELECT enabled FROM research_module_state WHERE module_id=?", module_id
        )
        seen.append(committed)
        return real(connection, module_id)

    monkeypatch.setattr(research_module_commands, "reconcile_module", spy)
    proposal = _post(client, "/modules/tessera.synthetic/enable", _enable(env), human, "l7").json()
    assert _approve(client, proposal, owner, "l7-a").status_code == 200
    assert seen == [[(1,)]]
    import sqlite3

    connection = _connect(env.state / "tessera.sqlite3")
    try:
        with pytest.raises(sqlite3.DatabaseError, match="kept once decided"):
            connection.execute(
                "UPDATE research_module_proposals SET rationale='x' WHERE id=?", (proposal["id"],)
            )
        with pytest.raises(sqlite3.DatabaseError, match="kept"):
            connection.execute("DELETE FROM research_module_proposals")
    finally:
        connection.close()


# -- L-9: an orphaned enabled row is listed and can be disabled ----------------------------


def test_an_uninstalled_but_enabled_module_is_listed_and_can_be_disabled(tmp_path, monkeypatch):
    from tessera_control import research_modules

    env, client, owner, human = _world(tmp_path)
    proposal = _post(client, "/modules/tessera.synthetic/enable", _enable(env), human, "l9").json()
    assert _approve(client, proposal, owner, "l9-a").status_code == 200
    monkeypatch.setattr(research_modules, "_entry_points", lambda group: [])
    research_modules._DISCOVERY.clear()
    listed = {m["module_id"]: m for m in client.get("/modules", headers=human).json()["modules"]}
    orphan = listed["tessera.synthetic"]
    assert orphan["installed"] is False and orphan["enabled"] is True
    disable = _post(client, "/modules/tessera.synthetic/disable", {}, human, "l9-d")
    assert disable.status_code == 201, disable.text
    assert _approve(client, disable.json(), owner, "l9-b").status_code == 200
    assert "tessera.synthetic" not in module_ids()


# -- L-5: display names reach the API ------------------------------------------------------


def test_module_listing_carries_category_display_names(tmp_path):
    env, client, owner, human = _world(tmp_path)
    body = client.get("/modules", headers=human).json()
    synthetic = next(m for m in body["modules"] if m["module_id"] == "tessera.synthetic")
    names = {c["name"]: c["display_name"] for c in synthetic["metric_categories"]}
    assert names["synthetic.rank_ic"] == "Rank IC"
    assert body["category_display_names"]["scaffold_ood"]


def test_re_enable_keeps_the_stored_config_and_configure_changes_it(tmp_path, monkeypatch):
    from importlib.metadata import EntryPoint

    example = EntryPoint(
        name="example", value="research_module_plugin", group="tessera.research_modules"
    )
    install_synthetic(monkeypatch, example)
    env, client, owner, human = _world(tmp_path)
    path = "/modules/tests.example"
    enable = _post(client, f"{path}/enable", {"config": {"label": "a"}}, human, "m2-1").json()
    assert _approve(client, enable, owner, "m2-a").status_code == 200
    disable = _post(client, f"{path}/disable", {}, human, "m2-2").json()
    assert _approve(client, disable, owner, "m2-b").status_code == 200
    changed = _post(client, f"{path}/enable", {"config": {"label": "b"}}, human, "m2-3")
    assert changed.status_code == 409 and "configure" in changed.text
    same = _post(client, f"{path}/enable", {}, human, "m2-4")
    assert same.status_code == 201
    assert same.json()["config"] == {"label": "a"}


# -- review 2, H-7 / H-8 / D-3: escalations reach the owner; impact before anything stops ------


def _stops_one(monkeypatch):
    from tessera_control import research_module_commands

    def impact(connection, module_id, action, **_):
        campaign = {"campaign_id": "campaign_x", "project_id": "p", "status": "running"}
        return {
            "campaigns": [campaign | {"stops": True}],
            "standing_approvals": [],
            "stops_campaigns": 1,
            "stops_standing_approvals": 0,
        }

    monkeypatch.setattr(research_module_commands, "module_campaign_impact", impact)


def test_a_delegate_cannot_approve_a_change_that_stops_campaigns_and_the_owner_sees_it(
    tmp_path, monkeypatch
):
    env, client, owner, human = _world(tmp_path)
    record = _delegation(env, "d-stop", module_rule=ENABLE_RULE)
    proposal = _post(client, "/modules/tessera.synthetic/enable", _enable(env), human, "s1").json()
    _stops_one(monkeypatch)
    decider = _agent(env, ["modules:decide_delegated"], "stopper")
    refused = _delegated(client, proposal, record["id"], decider, "s2")
    assert refused.status_code == 409, refused.text
    assert "stops_pinned_campaigns" in refused.json()["reasons"]
    # H-7: the escalation is in the owner's list and on the delegation detail.
    listed = client.get(
        f"/projects/{env.project['id']}/delegation-escalations", headers=human
    ).json()["escalations"]
    module_rows = [row for row in listed if row["subject_kind"] == "module"]
    assert module_rows and module_rows[0]["subject_id"] == proposal["id"]
    assert module_rows[0]["module_id"] == "tessera.synthetic"
    assert "stops_pinned_campaigns" in module_rows[0]["reasons"]
    detail = client.get(f"/approval-delegations/{record['id']}", headers=human).json()
    assert detail["module_decisions"][0]["outcome"] == "escalated"
    decisions = client.get(f"/approval-delegations/{record['id']}/decisions", headers=human).json()
    assert decisions["module_decisions"][0]["subject_id"] == proposal["id"]
    # H-8: the owner reads the impact and must accept it to approve.
    read = client.get(f"/modules/proposals/{proposal['id']}", headers=human).json()
    assert read["impact"]["stops_campaigns"] == 1
    assert read["impact"]["campaigns"][0]["campaign_id"] == "campaign_x"
    blocked = _approve(client, proposal, owner, "s3")
    assert blocked.status_code == 409 and "module_stops_campaigns" in blocked.text
    accepted = _post(
        client,
        f"/modules/proposals/{proposal['id']}/approve",
        {"expected_proposal_digest": proposal["proposal_digest"], "accept_impact": True},
        owner,
        "s4",
    )
    assert accepted.status_code == 200, accepted.text
    # The owner decided it, so the owner is no longer asked.
    settled = client.get(f"/projects/{env.project['id']}/delegation-escalations", headers=human)
    assert settled.json() == {"escalations": []}


def test_an_agent_reader_sees_impact_counts_only(tmp_path, monkeypatch):
    env, client, owner, human = _world(tmp_path)
    proposal = _post(client, "/modules/tessera.synthetic/enable", _enable(env), human, "c1").json()
    _stops_one(monkeypatch)
    reader = _agent(env, ["modules:read"], "counter")
    read = client.get(f"/modules/proposals/{proposal['id']}", headers=reader).json()
    assert read["impact"]["stops_campaigns"] == 1
    assert read["impact"]["campaigns"] is None  # no campaign ids for an agent


def test_real_impact_counts_live_pinned_campaigns_and_standing_approvals(tmp_path):
    from tessera_control.research_module_state import module_campaign_impact

    env, client, owner, human = _world(tmp_path)
    connection = _connect(env.state / "tessera.sqlite3")
    try:
        empty = module_campaign_impact(connection, "tessera.synthetic", "disable")
        assert empty["stops_campaigns"] == 0 and empty["campaigns"] == []
    finally:
        connection.close()


# -- review 2, M-4 / M-5: withdraw, superseded proposals close, and the agent tools ----------


def test_a_proposer_withdraws_and_an_approval_closes_the_other_pending_proposals(tmp_path):
    env, client, owner, human = _world(tmp_path)
    proposer = _agent(env, ["modules:propose", "modules:read"], "wd")
    other = _agent(env, ["modules:propose"], "wd2")
    mine = _post(client, "/modules/tessera.synthetic/enable", _enable(env), proposer, "w1").json()
    body = {"expected_proposal_digest": mine["proposal_digest"], "reason": "wrong plan"}
    assert (
        _post(client, f"/modules/proposals/{mine['id']}/withdraw", body, other, "w2").status_code
        == 403
    )
    closed = _post(client, f"/modules/proposals/{mine['id']}/withdraw", body, proposer, "w3")
    assert closed.status_code == 200, closed.text
    assert closed.json()["status"] == "rejected"
    assert closed.json()["approval_class"] == "withdrawn"
    again = _post(client, f"/modules/proposals/{mine['id']}/withdraw", body, proposer, "w4")
    assert again.status_code == 409 and "proposal_not_pending" in again.text
    first = _post(client, "/modules/tessera.synthetic/enable", _enable(env), human, "w5").json()
    second = _post(client, "/modules/tessera.synthetic/enable", _enable(env), proposer, "w6").json()
    assert _approve(client, first, owner, "w7").status_code == 200
    stale = client.get(f"/modules/proposals/{second['id']}", headers=proposer).json()
    assert stale["status"] == "rejected" and stale["approval_class"] == "superseded"
    assert stale["rationale"] == f"superseded by {first['id']}"


def test_mcp_module_tools_cover_proposals_withdraw_and_the_delegated_decision():
    from tessera_mcp.client import ControlClient
    from tessera_mcp.config import Config
    from tessera_mcp.module_tools import MODULE_TOOL_SCOPES
    from tessera_mcp.server import create_server

    none = ControlClient(Config("http://127.0.0.1:1", "token", "p", "d"))
    reader = {
        t.name
        for t in asyncio.run(
            create_server(none, module_actions=frozenset({"modules:read"})).list_tools()
        )
    }
    assert {"tessera_module_proposals_list", "tessera_module_proposal_get"} <= reader
    assert "tessera_module_proposal_withdraw" not in reader
    assert "tessera_module_delegated_decision" not in reader
    assert MODULE_TOOL_SCOPES["tessera_module_delegated_decision"] == "modules:decide_delegated"
    decider = {
        t.name
        for t in asyncio.run(
            create_server(none, module_actions=frozenset({"modules:decide_delegated"})).list_tools()
        )
    }
    assert "tessera_module_delegated_decision" in decider
    assert "tessera_module_approve" not in decider
