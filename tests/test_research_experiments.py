"""Plan and gate experiments as governed Research objects (ADR 0194)."""

from __future__ import annotations

import json
import sqlite3

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from synthetic_module_fixture import install_synthetic
from test_approval_delegations import later, terms

from tessera_control.api import create_app
from tessera_control.approval_trust import DESKTOP_OWNER_LABEL
from tessera_control.delegation_rules import approval_count, evaluate_experiment_rule, terms_digest
from tessera_control.delegation_terms import DelegationTerms
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.research_experiments import (
    ExperimentBindingRefused,
    check_experiment_binding,
    validate_experiment_content,
)
from tessera_control.research_modules import reset_modules
from tessera_control.store import LOCAL_ORG_ID, _connect, canonical_digest, utc_now

TERMS_DIGEST_WITHOUT_RULES = "8552e5dbf08477a71dce30d0364519bf21c078840e0b6bdc8549fbaf26b48b73"


@pytest.fixture(autouse=True)
def _clean_modules(monkeypatch):
    reset_modules()
    reset_metric_categories()
    install_synthetic(monkeypatch)
    yield
    reset_modules()
    reset_metric_categories()


def content(**overrides):
    value = {
        "kind": "plan",
        "title": "Does the new ranking beat the baseline?",
        "question": "Does variant B raise the daily hit rate over baseline A?",
        "universe": "All eligible sessions in the evaluation pool.",
        "dates": {
            "start": "2026-12-01",
            "end": "2026-12-31",
            "test_dates": ["2026-12-01", "2026-12-02"],
            "look_dates": ["2026-12-15", "2026-12-31"],
        },
        "comparison": "B against A on the same days only.",
        "statistic": "Daily hit rate difference, B minus A.",
        "test": "One-sided paired t-test over days, alpha 0.05.",
        "mid_test_event_rules": "An outage longer than an hour voids the day for both arms.",
        "void_day_rules": "A void day is dropped from both arms; never imputed.",
        "evidence_class": "confirmatory",
        "what_a_pass_would_not_show": "That B helps outside this pool or period.",
        "metric_categories": ["calibration"],
    }
    value.update(overrides)
    return value


def _world(tmp_path):
    env = Env(tmp_path)
    client = TestClient(create_app(env.state), raise_server_exceptions=False)
    owner_header = (env.state / "owner.header").read_text().strip().split(": ", 1)
    owner = {owner_header[0]: owner_header[1], "X-Tessera-Automation": DESKTOP_OWNER_LABEL}
    human = {"Authorization": "Bearer synthetic-human-token-" + "x" * 30}
    env.human()
    return env, client, owner, human


def _post(client, path, body, headers, key):
    return client.post(path, headers=headers | {"Idempotency-Key": key}, json=body)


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


def _lock(client, version, headers, key):
    return _post(
        client,
        f"/experiments/versions/{version['id']}/lock",
        {"expected_content_digest": version["content_digest"]},
        headers,
        key,
    )


def _created(client, headers, key, **overrides):
    created = _post(client, "/experiments", {"content": content(**overrides)}, headers, key)
    assert created.status_code == 201, created.text
    return created.json()


def _connection(env):
    return _connect(env.state / "tessera.sqlite3")


# -- content -------------------------------------------------------------------------------


def test_content_digest_is_canonical_and_order_independent():
    first, digest = validate_experiment_content(content())
    reordered = dict(reversed(list(content().items())))
    _, again = validate_experiment_content(reordered)
    assert digest == again == canonical_digest(first)
    assert "kill_rule" not in first and first["extensions"] == {}


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"dates": {"start": "2026-12-31", "end": "2026-12-01"}}, "start"),
        (
            {"dates": {"start": "2026-12-01", "end": "2026-12-31", "look_dates": ["2027-01-02"]}},
            "within",
        ),
        ({"dates": {"start": "2026-02-30", "end": "2026-12-31"}}, "real day"),
        ({"metric_categories": ["synthetic.rank_ic"]}, "category"),
        ({"extensions": {"nobody": {}}}, "no registered or installed module owns"),
        ({"unknown_field": 1}, "Extra"),
        ({"what_a_pass_would_not_show": ""}, "what_a_pass_would_not_show"),
    ],
)
def test_content_is_validated(override, message):
    with pytest.raises(ValueError, match=message):
        validate_experiment_content(content(**override))


# -- terms -----------------------------------------------------------------------------------


def test_terms_digest_is_unchanged_without_optional_rules():
    bare = DelegationTerms(
        budget_ceiling_cents=1000, per_run_cap_cents=500, allowed_providers=["local"]
    )
    assert "experiment_rule" not in bare.model_dump(mode="json")
    assert terms_digest(bare) == TERMS_DIGEST_WITHOUT_RULES


def test_evaluate_experiment_rule_fails_closed():
    bare = DelegationTerms(
        budget_ceiling_cents=1000, per_run_cap_cents=500, allowed_providers=["local"]
    )
    assert evaluate_experiment_rule(bare, "gate", False) == ["no_experiment_rule"]
    covered = bare.model_copy(update={"experiment_rule": {"kinds": ["gate"]}})
    covered = DelegationTerms.model_validate(covered.model_dump(mode="json"))
    assert evaluate_experiment_rule(covered, "gate", False) == []
    assert evaluate_experiment_rule(covered, "plan", False) == ["experiment_kind_not_allowed"]
    assert evaluate_experiment_rule(covered, "gate", True) == ["experiment_amendment_not_allowed"]


# -- lifecycle -------------------------------------------------------------------------------


def test_draft_then_owner_lock_then_amendment_needs_a_reason(tmp_path):
    env, client, owner, human = _world(tmp_path)
    experiment = _created(client, human, "c1")
    version = experiment["version"]
    assert version["status"] == "proposed" and version["version"] == 1
    listed = client.get("/experiments?type=plan", headers=human).json()["experiments"]
    assert [item["state"] for item in listed] == ["draft"]
    locked = _lock(client, version, owner, "l1")
    assert locked.status_code == 200, locked.text
    assert locked.json()["status"] == "locked"
    detail = client.get(f"/experiments/{experiment['id']}", headers=human).json()
    assert detail["state"] == "locked" and detail["current_version"] == 1
    assert detail["current_content_digest"] == version["content_digest"]
    assert detail["attempts"] == 1

    changed = content(test="Two-sided paired t-test over days, alpha 0.05.")
    no_reason = _post(
        client,
        f"/experiments/{experiment['id']}/versions",
        {"content": changed},
        human,
        "a0",
    )
    assert no_reason.status_code == 400
    same = _post(
        client,
        f"/experiments/{experiment['id']}/versions",
        {"content": content(), "reason": "nothing changed here at all"},
        human,
        "a1",
    )
    assert same.status_code == 409
    amended = _post(
        client,
        f"/experiments/{experiment['id']}/versions",
        {
            "content": changed,
            "reason": "the effect could go either way",
            "expected_current_version": 1,
        },
        human,
        "a2",
    )
    assert amended.status_code == 201, amended.text
    v2 = amended.json()
    assert v2["version"] == 2 and v2["amends_version"] == 1
    assert v2["reason"] == "the effect could go either way"
    one_pending = _post(
        client,
        f"/experiments/{experiment['id']}/versions",
        {"content": content(test="x" * 20), "reason": "another change, too soon"},
        human,
        "a3",
    )
    assert one_pending.status_code == 409
    # Until v2 locks, v1 is still current.
    assert (
        client.get(f"/experiments/{experiment['id']}", headers=human).json()["current_version"] == 1
    )
    assert _lock(client, v2, owner, "l2").status_code == 200
    detail = client.get(f"/experiments/{experiment['id']}", headers=human).json()
    assert detail["current_version"] == 2 and detail["attempts"] == 2
    assert [v["status"] for v in detail["versions"]] == ["locked", "locked"]

    events = [
        row[0]
        for row in _connection(env).execute(
            "SELECT event_type FROM operator_audit_events "
            "WHERE event_type LIKE 'research_experiment.%' ORDER BY cursor"
        )
    ]
    assert events == [
        "research_experiment.proposed",
        "research_experiment.locked",
        "research_experiment.proposed",
        "research_experiment.locked",
    ]


def test_versions_are_append_only_once_decided(tmp_path):
    env, client, owner, human = _world(tmp_path)
    experiment = _created(client, human, "c1")
    _lock(client, experiment["version"], owner, "l1")
    connection = _connection(env)
    try:
        for sql in (
            "UPDATE experiment_definition_versions SET content_json='{}'",
            "UPDATE experiment_definition_versions SET status='proposed', decided_at=NULL",
            "DELETE FROM experiment_definition_versions",
            "UPDATE experiment_definitions SET title='x'",
            "DELETE FROM experiment_definitions",
        ):
            with pytest.raises(sqlite3.DatabaseError, match="append-only|kept once decided"):
                connection.execute(sql)
    finally:
        connection.close()


def test_a_wrong_digest_or_stale_decision_is_refused(tmp_path):
    env, client, owner, human = _world(tmp_path)
    experiment = _created(client, human, "c1")
    wrong = _post(
        client,
        f"/experiments/versions/{experiment['version']['id']}/lock",
        {"expected_content_digest": "0" * 64},
        owner,
        "w",
    )
    assert wrong.status_code == 409
    assert _lock(client, experiment["version"], owner, "l1").status_code == 200
    again = _lock(client, experiment["version"], owner, "l1-again")
    assert again.status_code == 409


def test_rejected_draft_can_be_redrafted_without_a_reason(tmp_path):
    env, client, owner, human = _world(tmp_path)
    experiment = _created(client, human, "c1")
    rejected = _post(
        client,
        f"/experiments/versions/{experiment['version']['id']}/reject",
        {"expected_content_digest": experiment["version"]["content_digest"], "rationale": "vague"},
        owner,
        "r1",
    )
    assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
    redraft = _post(
        client,
        f"/experiments/{experiment['id']}/versions",
        {"content": content(title="Sharper")},
        human,
        "d2",
    )
    assert redraft.status_code == 201, redraft.text
    assert redraft.json()["amends_version"] is None
    detail = client.get(f"/experiments/{experiment['id']}", headers=human).json()
    assert detail["state"] == "draft" and detail["attempts"] == 0
    assert detail["latest_title"] == "Sharper"


def test_kind_cannot_change(tmp_path):
    env, client, owner, human = _world(tmp_path)
    experiment = _created(client, human, "c1")
    _lock(client, experiment["version"], owner, "l1")
    changed = _post(
        client,
        f"/experiments/{experiment['id']}/versions",
        {"content": content(kind="gate"), "reason": "it is really a gate experiment"},
        human,
        "k",
    )
    assert changed.status_code == 400


# -- governance ------------------------------------------------------------------------------


def test_an_agent_can_propose_but_cannot_lock(tmp_path):
    env, client, owner, human = _world(tmp_path)
    agent = _agent(env, ["experiments:propose", "experiments:read"], "proposer")
    experiment = _created(client, agent, "ag-1")
    assert _lock(client, experiment["version"], agent, "ag-l").status_code == 403
    assert client.get("/experiments?type=plan", headers=agent).status_code == 200
    script = {**owner, "X-Tessera-Automation": "nightly-script"}
    assert _lock(client, experiment["version"], script, "sc-l").status_code == 403
    assert _lock(client, experiment["version"], human, "hu-l").status_code == 200


def test_module_scopes_do_not_reach_experiments(tmp_path):
    env, client, owner, human = _world(tmp_path)
    agent = _agent(env, ["modules:propose", "modules:read"], "moduler")
    assert _post(client, "/experiments", {"content": content()}, agent, "m").status_code == 403
    assert client.get("/experiments?type=plan", headers=agent).status_code == 403


def test_another_organization_cannot_read_or_decide(tmp_path):
    env, client, owner, human = _world(tmp_path)
    env._other_org_owner()
    other = {
        "Authorization": "Bearer synthetic-other-org-owner-token-" + "x" * 30,
        "X-Tessera-Automation": DESKTOP_OWNER_LABEL,
    }
    experiment = _created(client, human, "c1")
    assert client.get("/experiments?type=plan", headers=other).status_code == 403
    assert _post(client, "/experiments", {"content": content()}, other, "o").status_code == 403
    assert _lock(client, experiment["version"], other, "o-l").status_code == 403


def _delegated(client, version, delegation_id, headers, key, decision="locked"):
    return _post(
        client,
        f"/experiments/versions/{version['id']}/delegated-decision",
        {
            "delegation_id": delegation_id,
            "decision": decision,
            "expected_content_digest": version["content_digest"],
        },
        headers,
        key,
    )


def test_delegated_lock_needs_a_experiment_rule_and_escalates_once(tmp_path):
    env, client, owner, human = _world(tmp_path)
    record = _delegation(env, "d-none")
    decider = _agent(env, ["experiments:decide_delegated"], "decider")
    experiment = _created(client, human, "c1")
    for key in ("e1", "e2"):
        refused = _delegated(client, experiment["version"], record["id"], decider, key)
        assert refused.status_code == 409, refused.text
        assert refused.json()["reasons"] == ["no_experiment_rule"]
    rows = list(
        _connection(env).execute(
            "SELECT outcome, reason FROM experiment_definition_delegated_decisions"
        )
    )
    assert [tuple(row) for row in rows] == [("escalated", "no_experiment_rule")]
    assert client.get(f"/experiments/{experiment['id']}", headers=human).json()["state"] == "draft"


def test_delegated_lock_under_a_experiment_rule_is_ledgered_and_counted(tmp_path):
    env, client, owner, human = _world(tmp_path)
    record = _delegation(env, "d-ok", experiment_rule={"kinds": ["plan"]}, max_approvals=1)
    decider = _agent(env, ["experiments:decide_delegated"], "decider")
    experiment = _created(client, human, "c1")
    decided = _delegated(client, experiment["version"], record["id"], decider, "ok")
    assert decided.status_code == 200, decided.text
    assert decided.json()["status"] == "locked"
    assert decided.json()["delegation_id"] == record["id"]
    connection = _connection(env)
    try:
        assert approval_count(connection, record["id"]) == 1
    finally:
        connection.close()
    v2 = _post(
        client,
        f"/experiments/{experiment['id']}/versions",
        {"content": content(title="Revised"), "reason": "tightened the wording"},
        human,
        "v2",
    ).json()
    refused = _delegated(client, v2, record["id"], decider, "no")
    assert refused.status_code == 409
    assert set(refused.json()["reasons"]) == {
        "experiment_amendment_not_allowed",
        "max_approvals_reached",
    }


def test_no_self_approval_on_the_delegated_path(tmp_path):
    env, client, owner, human = _world(tmp_path)
    record = _delegation(env, "d-self", experiment_rule={"kinds": ["plan", "gate"]})
    both = _agent(env, ["experiments:propose", "experiments:decide_delegated"], "both")
    experiment = _created(client, both, "c1")
    refused = _delegated(client, experiment["version"], record["id"], both, "s")
    assert refused.status_code == 409
    assert "self_approval" in refused.json()["reasons"]


# -- binding checks --------------------------------------------------------------------------


def test_binding_states(tmp_path):
    env, client, owner, human = _world(tmp_path)
    experiment = _created(client, human, "c1")
    v1 = experiment["version"]
    connection = _connection(env)

    def code(experiment_id, digest, **kw):
        try:
            check_experiment_binding(connection, experiment_id, digest, **kw)
        except ExperimentBindingRefused as error:
            return error.code
        return None

    try:
        assert code("rexp_" + "0" * 32, v1["content_digest"]) == "experiment_missing"
        assert code(experiment["id"], "1" * 64) == "experiment_missing"
        assert code(experiment["id"], v1["content_digest"]) == "experiment_not_locked"
        _lock(client, v1, owner, "l1")
        assert code(experiment["id"], v1["content_digest"]) is None
        assert (
            code(experiment["id"], v1["content_digest"], kind="gate") == "experiment_kind_mismatch"
        )
        v2 = _post(
            client,
            f"/experiments/{experiment['id']}/versions",
            {"content": content(title="Revised"), "reason": "tightened the wording"},
            human,
            "v2",
        ).json()
        assert code(experiment["id"], v1["content_digest"]) is None  # v2 not locked yet
        _lock(client, v2, owner, "l2")
        assert code(experiment["id"], v1["content_digest"]) == "experiment_superseded"
        assert code(experiment["id"], v1["content_digest"], allow_superseded=True) is None
        assert code(experiment["id"], v2["content_digest"]) is None
    finally:
        connection.close()


# -- module extension and the Synthetic experiment ref ---------------------------------------------


def _synthetic_experiment(**changes):
    from synthetic_module_fixture import synthetic

    return synthetic().example_experiment() | {
        "status": "LOCKED",
        "status_note": "Synthetic test experiment.",
        "embargo_sessions": 9,
        **changes,
    }


def test_an_extension_needs_its_module_active_and_validates_against_it(monkeypatch):
    from synthetic_module_fixture import synthetic

    from tessera_control import research_modules
    from tessera_control.research_modules import register_module

    monkeypatch.setattr(research_modules, "_entry_points", lambda group: [])
    with pytest.raises(ValueError, match="no registered or installed module owns"):
        validate_experiment_content(content(extensions={"synthetic": _synthetic_experiment()}))
    register_module(synthetic())
    value, _ = validate_experiment_content(
        content(
            extensions={"synthetic": _synthetic_experiment()},
            metric_categories=["calibration", "synthetic.rank_ic"],
        )
    )
    assert value["extensions"]["synthetic"]["embargo_sessions"] == 9
    with pytest.raises(ValueError):
        validate_experiment_content(content(extensions={"synthetic": {"embargo_sessions": 1}}))


def test_an_extension_validates_against_an_installed_module_that_is_not_enabled(monkeypatch):
    """Bootstrap (ADR 0194): a plan's extension validates against an installed, loadable
    module before it is enabled, so the plan can be locked first. Validation only: nothing is
    registered or enabled. An absent or broken package still refuses."""
    from importlib.metadata import EntryPoint

    from tessera_control import research_modules

    plan = content(extensions={"synthetic": _synthetic_experiment()})
    broken = EntryPoint(
        name="synthetic", value="tessera_no_such_module_xyz", group="tessera.research_modules"
    )
    monkeypatch.setattr(research_modules, "_entry_points", lambda group: [broken])
    with pytest.raises(ValueError, match="no registered or installed module owns"):
        validate_experiment_content(plan)
    research_modules._DISCOVERY.clear()
    monkeypatch.setattr(research_modules, "_entry_points", lambda group: [])
    with pytest.raises(ValueError, match="no registered or installed module owns"):
        validate_experiment_content(plan)

    install_synthetic(monkeypatch)
    value, _ = validate_experiment_content(plan)
    assert value["extensions"]["synthetic"]["embargo_sessions"] == 9
    assert research_modules.module_ids() == ()
    with pytest.raises(ValueError, match="embargo_sessions"):
        validate_experiment_content(content(extensions={"synthetic": {"embargo_sessions": 1}}))
    assert research_modules.module_ids() == ()


def test_synthetic_reads_its_experiment_from_a_locked_experiment_ref(tmp_path):
    from synthetic_module_fixture import synthetic

    from tessera_control.research_experiments import experiment_resolver
    from tessera_control.research_modules import register_module

    module = synthetic()
    register_module(module)
    env, client, owner, human = _world(tmp_path)
    experiment = _created(client, human, "t1", extensions={"synthetic": _synthetic_experiment()})
    v1 = experiment["version"]
    resolve = experiment_resolver(env.state / "tessera.sqlite3")
    config = {"experiment_ref": f"{experiment['id']}@{v1['content_digest']}"}
    with pytest.raises(ExperimentBindingRefused, match="experiment_not_locked"):
        module.load_experiment(config, resolve=resolve)
    with pytest.raises(ValueError, match="needs an experiment resolver"):
        module.load_experiment(config)
    _lock(client, v1, owner, "t1-l")
    assert module.load_experiment(config, resolve=resolve)["embargo_sessions"] == 9
    assert module.split_policy(config, resolve=resolve)["embargo_sessions"] == 9
    v2 = _post(
        client,
        f"/experiments/{experiment['id']}/versions",
        {
            "content": content(
                extensions={"synthetic": _synthetic_experiment(embargo_sessions=11)}
            ),
            "reason": "a longer embargo after review",
        },
        human,
        "t2",
    ).json()
    _lock(client, v2, owner, "t2-l")
    with pytest.raises(ExperimentBindingRefused, match="experiment_superseded"):
        module.load_experiment(config, resolve=resolve)
    newer = {"experiment_ref": f"{experiment['id']}@{v2['content_digest']}"}
    assert module.load_experiment(newer, resolve=resolve)["embargo_sessions"] == 11
    with pytest.raises(ValueError):
        # D-4: a file path or hash is no longer a config option; only the locked ref is.
        module.SyntheticModuleConfig.model_validate(newer | {"experiment_sha256": "0" * 64})


def test_an_example_synthetic_experiment_cannot_be_referenced(tmp_path):
    from synthetic_module_fixture import synthetic

    from tessera_control.research_experiments import experiment_resolver
    from tessera_control.research_modules import register_module

    module = synthetic()
    register_module(module)
    env, client, owner, human = _world(tmp_path)
    experiment = _created(
        client, human, "x1", extensions={"synthetic": module.example_experiment()}
    )
    _lock(client, experiment["version"], owner, "x1-l")
    config = {"experiment_ref": f"{experiment['id']}@{experiment['version']['content_digest']}"}
    resolve = experiment_resolver(env.state / "tessera.sqlite3")
    with pytest.raises(ValueError, match="EXAMPLE"):
        module.load_experiment(config, resolve=resolve)


def test_mcp_registers_experiment_propose_tools_and_no_lock_tool():
    import asyncio

    from tessera_mcp.client import ControlClient
    from tessera_mcp.config import Config
    from tessera_mcp.experiment_tools import EXPERIMENT_TOOL_SCOPES
    from tessera_mcp.server import create_server

    none = ControlClient(Config("http://127.0.0.1:1", "token", "p", "d"))
    default = {t.name for t in asyncio.run(create_server(none).list_tools())}
    ours = frozenset(EXPERIMENT_TOOL_SCOPES)
    assert not {name for name in default if name in ours}
    names = {
        t.name
        for t in asyncio.run(
            create_server(
                none, experiment_actions=frozenset(EXPERIMENT_TOOL_SCOPES.values())
            ).list_tools()
        )
    }
    assert set(EXPERIMENT_TOOL_SCOPES) <= names
    experiments = {name for name in names if name in ours}
    assert experiments == set(EXPERIMENT_TOOL_SCOPES)  # no lock, reject or approve tool
    read_only = {
        t.name
        for t in asyncio.run(
            create_server(none, experiment_actions=frozenset({"experiments:read"})).list_tools()
        )
        if t.name in ours
    }
    assert read_only == {
        "tessera_experiments_list",
        "tessera_experiment_status",
        "tessera_experiment_version_get",
        "tessera_experiment_judge",
        "tessera_experiment_binding_check",
        "tessera_experiment_lock_preview",
    }


# -- unified surface -------------------------------------------------------------------------


def test_default_experiment_list_matches_todays_project_list(tmp_path):
    env, client, owner, human = _world(tmp_path)
    project_id = env.project["id"]
    today = client.get(f"/projects/{project_id}/experiments", headers=human)
    defaulted = client.get(f"/projects/{project_id}/experiments?type=run", headers=human)
    unified = client.get(f"/experiments?project_id={project_id}", headers=human)
    typed = client.get(f"/experiments?type=run&project_id={project_id}", headers=human)
    assert (
        today.status_code
        == defaulted.status_code
        == unified.status_code
        == typed.status_code
        == 200
    )
    assert today.json() == defaulted.json() == unified.json() == typed.json()
    assert today.json() == {"experiments": []}

    experiment = _created(client, human, "p1")
    still = client.get(f"/projects/{project_id}/experiments", headers=human)
    assert still.json() == {"experiments": []}
    plans = client.get("/experiments?type=plan", headers=human).json()["experiments"]
    assert [item["id"] for item in plans] == [experiment["id"]]
    assert plans[0]["type"] == plans[0]["kind"] == "plan"
    alias = client.get("/experiment-definitions", headers=human).json()["experiments"]
    assert [item["id"] for item in alias] == [experiment["id"]]
    # A run-default list still ignores plans.
    assert client.get(f"/experiments?project_id={project_id}", headers=human).json() == {
        "experiments": []
    }
    missing = client.get("/experiments", headers=human)
    assert missing.status_code == 400


def test_plan_and_gate_routes_live_under_experiments_and_keep_the_alias(tmp_path):
    env, client, owner, human = _world(tmp_path)
    created = _post(client, "/experiments", {"content": content()}, human, "c1")
    assert created.status_code == 201
    experiment = created.json()
    detail = client.get(f"/experiments/{experiment['id']}", headers=human).json()
    alias = client.get(f"/experiment-definitions/{experiment['id']}", headers=human).json()
    assert detail["type"] == "plan" and detail["state"] == "draft"
    assert alias == detail
    locked = _lock(client, experiment["version"], owner, "l1")
    assert locked.status_code == 200
    # The compatibility alias still locks.
    v2 = _post(
        client,
        f"/experiment-definitions/{experiment['id']}/versions",
        {"content": content(title="Revised"), "reason": "tightened the wording"},
        human,
        "v2",
    )
    assert v2.status_code == 201
    alias_lock = _post(
        client,
        f"/experiment-definitions/versions/{v2.json()['id']}/lock",
        {"expected_content_digest": v2.json()["content_digest"]},
        owner,
        "l2",
    )
    assert alias_lock.status_code == 200
    # The first version is already locked, so a later delegated call is refused as stale.
    # (Owner-locked versions are covered; the delegated tests below cover the happy path.)


def test_mcp_list_tool_accepts_an_optional_type():
    import asyncio

    from tessera_mcp.client import ControlClient
    from tessera_mcp.config import Config
    from tessera_mcp.experiment_tools import EXPERIMENT_TOOL_SCOPES
    from tessera_mcp.server import create_server

    none = ControlClient(Config("http://127.0.0.1:1", "token", "p", "d"))
    tools = {
        t.name: t
        for t in asyncio.run(
            create_server(
                none, experiment_actions=frozenset(EXPERIMENT_TOOL_SCOPES.values())
            ).list_tools()
        )
    }
    schema = tools["tessera_experiments_list"].inputSchema
    assert "type" in schema["properties"]
    assert "type" not in schema.get("required", [])
    # Existing results tool stays registered and unchanged (no type parameter).
    results = tools["tessera_experiment_results"].inputSchema
    assert "experiment_id" in results["properties"]
    assert "type" not in results.get("properties", {})


# -- H-4 / D-4: Synthetic is enabled only on the current locked plan; a superseding lock stops it --


def test_synthetic_needs_the_current_locked_plan_and_a_superseding_lock_deactivates_it(tmp_path):
    from synthetic_module_fixture import insert_locked_synthetic_plan

    from tessera_control.research_modules import module_ids

    env, client, owner, human = _world(tmp_path)
    database = env.state / "tessera.sqlite3"
    bare = _post(client, "/modules/tessera.synthetic/enable", {}, human, "h4-0")
    assert bare.status_code == 400, bare.text  # no experiment_ref: no EXAMPLE fallback
    missing = {"experiment_ref": "rexp_" + "0" * 32 + "@" + "0" * 64}
    refused = _post(client, "/modules/tessera.synthetic/enable", {"config": missing}, human, "h4-1")
    assert refused.status_code == 409
    assert "module_config_refused: config_refused:experiment_missing" in refused.text
    seed = {"experiment_ref": insert_locked_synthetic_plan(database)}
    enable = _post(client, "/modules/tessera.synthetic/enable", {"config": seed}, human, "h4-2")
    assert enable.status_code == 201, enable.text
    approved = _post(
        client,
        f"/modules/proposals/{enable.json()['id']}/approve",
        {"expected_proposal_digest": enable.json()["proposal_digest"]},
        owner,
        "h4-3",
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["active"] is True and "tessera.synthetic" in module_ids()
    # A governed plan with a synthetic extension, locked by the owner, becomes the config.
    plan = _created(client, human, "h4-4", extensions={"synthetic": _synthetic_experiment()})
    assert _lock(client, plan["version"], owner, "h4-5").status_code == 200
    ref = {"experiment_ref": f"{plan['id']}@{plan['version']['content_digest']}"}
    configure = _post(
        client, "/modules/tessera.synthetic/configure", {"config": ref}, human, "h4-6"
    )
    assert configure.status_code == 201, configure.text
    assert (
        _post(
            client,
            f"/modules/proposals/{configure.json()['id']}/approve",
            {"expected_proposal_digest": configure.json()["proposal_digest"]},
            owner,
            "h4-7",
        ).status_code
        == 200
    )
    # Locking an amendment supersedes the configured plan: the module deactivates at once.
    amended = _post(
        client,
        f"/experiments/{plan['id']}/versions",
        {
            "content": content(
                extensions={"synthetic": _synthetic_experiment(embargo_sessions=12)}
            ),
            "reason": "a longer embargo after review",
        },
        human,
        "h4-8",
    ).json()
    locked = _lock(client, amended, owner, "h4-9")
    assert locked.status_code == 200, locked.text
    assert {
        "module_id": "tessera.synthetic",
        "active": False,
        "activation_problem": "config_refused:experiment_superseded",
    } in locked.json()["modules"]
    assert "tessera.synthetic" not in module_ids()
    listed = client.get("/modules/tessera.synthetic", headers=human).json()
    assert listed["enabled"] is True and listed["active"] is False
    assert listed["activation_problem"] == "config_refused:experiment_superseded"
    assert listed["required_check_status"]["lookahead_reidentification"] == "verifiable"
    # Linkage verifies kill_rule from bound plans; platform patch 1 verifies split locks.
    assert listed["required_check_status"]["kill_rule"] == "verifiable"
    assert listed["required_check_status"]["purged_walk_forward"] == "verifiable"


# -- review 2, M-14 / D-6: an experiment with a module extension is owner-only to read --------


def test_an_experiment_with_a_module_extension_is_owner_only(tmp_path):
    from synthetic_module_fixture import synthetic

    from tessera_control.research_modules import register_module

    register_module(synthetic())
    env, client, owner, human = _world(tmp_path)
    plain = _created(client, human, "d6-1")
    private = _created(client, human, "d6-2", extensions={"synthetic": _synthetic_experiment()})
    reader = _agent(env, ["experiments:read"], "d6reader")
    listed = client.get("/experiments", params={"type": "plan"}, headers=reader).json()
    ids = {item["id"] for item in listed["experiments"]}
    assert plain["id"] in ids and private["id"] not in ids
    assert client.get(f"/experiments/{private['id']}", headers=reader).status_code == 404
    assert client.get(f"/experiments/{plain['id']}", headers=reader).status_code == 200
    # The owner (and the creator) still read it.
    assert client.get(f"/experiments/{private['id']}", headers=owner).status_code == 200
    assert client.get(f"/experiments/{private['id']}", headers=human).status_code == 200


def _session_below(env, parent_id, name):
    """A live human session stored directly below ``parent_id`` (no route issues every shape)."""
    from tessera_control import smoke_credentials

    token = f"synthetic-{name}-token-" + "x" * 30
    connection = _connection(env)
    try:
        root = connection.execute(
            """SELECT p.id, p.org_id FROM credentials c JOIN principals p ON p.id=c.principal_id
            WHERE c.kind='local_owner' AND c.parent_id IS NULL"""
        ).fetchone()
        credential_id = smoke_credentials._insert_credential(
            connection,
            {"id": root["id"], "org_id": root["org_id"], "credential_id": parent_id},
            kind="human_session",
            project_id=env.project["id"],
            token=token,
            expires_at=later(1 / 24),
            created_at=utc_now(),
        )
        connection.commit()
    finally:
        connection.close()
    return credential_id, {"Authorization": f"Bearer {token}"}


def test_a_smoke_approver_does_not_read_a_private_experiment_as_the_owner(tmp_path):
    from synthetic_module_fixture import synthetic

    from tessera_control import smoke_credentials
    from tessera_control.research_modules import register_module

    register_module(synthetic())
    env, client, owner, human = _world(tmp_path)
    plain = _created(client, human, "sa-1")
    private = _created(client, human, "sa-2", extensions={"synthetic": _synthetic_experiment()})
    assert _lock(client, private["version"], owner, "sa-lock").status_code == 200
    grant = smoke_credentials.issue(env.state, env.project["id"], "smoke.local")
    approver_id = env.query("SELECT approver_credential_id AS id FROM smoke_credential_grants")[0][
        "id"
    ]
    root_id = env.query(
        "SELECT id FROM credentials WHERE kind='local_owner' AND parent_id IS NULL"
    )[0]["id"]
    approver = {"Authorization": f"Bearer {grant['approver_token']}"}
    child_id, child = _session_below(env, approver_id, "child")
    _grandchild_id, grandchild = _session_below(env, child_id, "grandchild")
    _session_id, session = _session_below(env, root_id, "session")
    version = f"/experiments/versions/{private['version']['id']}"

    def sees(headers):
        lists = [
            client.get(path, headers=headers, params={"type": "plan"})
            for path in ("/experiments", "/experiment-definitions")
        ]
        assert [answer.status_code for answer in lists] == [200, 200]
        ids = [{item["id"] for item in answer.json()["experiments"]} for answer in lists]
        assert all(plain["id"] in found for found in ids)
        codes = {
            client.get(path, headers=headers).status_code
            for path in (
                version,
                f"/experiments/{private['id']}",
                f"/experiment-definitions/{private['id']}",
            )
        }
        return [private["id"] in found for found in ids], codes

    for headers in (approver, child, grandchild):
        assert sees(headers) == ([False, False], {404})
    # The owner, the owner's own project-bound session and the creator still read it.
    for headers in (owner, session, human):
        assert sees(headers) == ([True, True], {200})

    # A creator that is not the owner reads its own experiment; the approver does not.
    creator = _agent(env, ["experiments:propose", "experiments:read"], "sacreator")
    own = _created(client, creator, "sa-3", extensions={"synthetic": _synthetic_experiment()})
    for headers, code in ((creator, 200), (owner, 200), (approver, 404), (child, 404)):
        assert client.get(f"/experiments/{own['id']}", headers=headers).status_code == code


def test_the_owner_read_predicate_fails_closed_on_the_parent_chain(tmp_path, monkeypatch):
    from tessera_control import research_module_commands, smoke_credentials
    from tessera_control.research_module_commands import owner_reader

    env, _client, _owner, _human = _world(tmp_path)
    smoke_credentials.issue(env.state, env.project["id"], "smoke.local")
    connection = _connection(env)
    connection.execute("PRAGMA foreign_keys=OFF")
    try:
        root = connection.execute(
            "SELECT id, principal_id FROM credentials WHERE kind='local_owner'"
        ).fetchone()
        approver = connection.execute(
            "SELECT approver_credential_id FROM smoke_credential_grants"
        ).fetchone()[0]
        first, _ = _session_below(env, root["id"], "first")
        second, _ = _session_below(env, first, "second")

        def reads(credential_id):
            live = {"role": "human", "kind": "human_session", "org_id": LOCAL_ORG_ID}
            return owner_reader(connection, live | {"credential_id": credential_id})

        assert reads(first) and reads(second)
        assert not reads(approver) and not reads(None) and not reads("credential_missing")
        # An ended grant does not turn the approver into the owner.
        connection.execute("UPDATE smoke_credential_grants SET revoked_at=?", (utc_now(),))
        assert not reads(approver)
        connection.execute("UPDATE credentials SET parent_id=? WHERE id=?", (second, first))
        assert not reads(first) and not reads(second)
        # Also by the approver walk alone.
        monkeypatch.setattr(research_module_commands, "_owner_rooted", lambda *_args: True)
        for credential_id in (first, second, approver, None, "credential_missing"):
            assert not reads(credential_id)

        def broken(_connection, _actor):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(smoke_credentials, "approver_grant", broken)
        with pytest.raises(sqlite3.OperationalError):
            reads(root["id"])
    finally:
        connection.close()


# -- review 2, M-4 / M-5: withdraw a pending version; read one version ------------------------


def test_a_proposer_withdraws_a_pending_version_and_proposes_again(tmp_path):
    env, client, owner, human = _world(tmp_path)
    proposer = _agent(env, ["experiments:propose", "experiments:read"], "xw")
    created = _created(client, proposer, "xw-1")
    version = created["version"]
    read = client.get(f"/experiments/versions/{version['id']}", headers=proposer)
    assert read.status_code == 200 and read.json()["status"] == "proposed"
    body = {"expected_content_digest": version["content_digest"], "reason": "typo in question"}
    closed = _post(
        client, f"/experiments/versions/{version['id']}/withdraw", body, proposer, "xw-2"
    )
    assert closed.status_code == 200, closed.text
    assert closed.json()["status"] == "rejected" and closed.json()["approval_class"] == "withdrawn"
    again = _post(
        client,
        f"/experiments/{created['id']}/versions",
        {"content": content(question="Does variant B raise the hit rate over A?")},
        proposer,
        "xw-3",
    )
    assert again.status_code == 201, again.text
    assert again.json()["version"] == 2


def test_mcp_experiment_tools_read_a_version_and_withdraw():
    import asyncio

    from tessera_mcp.client import ControlClient
    from tessera_mcp.config import Config
    from tessera_mcp.server import create_server

    none = ControlClient(Config("http://127.0.0.1:1", "token", "p", "d"))
    names = {
        t.name
        for t in asyncio.run(
            create_server(
                none, experiment_actions=frozenset({"experiments:read", "experiments:propose"})
            ).list_tools()
        )
    }
    assert {"tessera_experiment_version_get", "tessera_experiment_version_withdraw"} <= names
    two_step = {"tessera_experiment_lock_preview", "tessera_experiment_lock_commit"}
    assert two_step <= names  # preview (read) and commit under its digest (propose)
    # No lock/reject tool (owner-only). tessera_split_lock is a read of a gate split lock,
    # not a lock decision; it is the only name allowed past this check.
    reads = {"tessera_split_lock"}
    assert not {name for name in names - two_step - reads if "lock" in name or "reject" in name}


# -- review 2, H-6 / D-7: the owner CLI reads and decides on the headless server ---------------


def _cli(client, argv, capsys):
    from tessera_control.agent_research_review import LocalTransport
    from tessera_control.cli import parser
    from tessera_control.research_owner_cli import run_research_owner

    class Through(LocalTransport):
        def __call__(self, method, path, body=None, key=None):
            response = client.request(method, path, headers=self.request_headers(key), json=body)
            return response.status_code, response.json()

    code = run_research_owner(parser().parse_args(argv), transport_factory=Through)
    return code, json.loads(capsys.readouterr().out)


def test_owner_cli_lists_reads_locks_and_approves(tmp_path, capsys):
    from synthetic_module_fixture import insert_locked_synthetic_plan

    env, client, owner, human = _world(tmp_path)
    header = ["--owner-header", str(env.state / "owner.header")]
    created = _created(client, human, "cli-1")
    version = created["version"]
    code, listed = _cli(client, ["experiments", "list", *header], capsys)
    assert code == 0 and created["id"] in {item["id"] for item in listed["experiments"]}
    code, shown = _cli(client, ["experiments", "show", created["id"], *header], capsys)
    assert code == 0 and shown["pending_version"]["id"] == version["id"]
    code, stale = _cli(
        client,
        ["experiments", "lock", version["id"], "--expected-content-digest", "0" * 64, *header],
        capsys,
    )
    assert code == 1 and stale["status"] == 409
    assert stale["body"]["detail"].startswith("experiment_digest_stale")
    code, locked = _cli(
        client,
        [
            "experiments",
            "lock",
            version["id"],
            "--expected-content-digest",
            version["content_digest"],
            *header,
        ],
        capsys,
    )
    assert code == 0, locked
    assert locked["status"] == "locked"
    assert locked["approval_class"] == "owner_automation_labelled"
    # Module approvals (H-6) through the same CLI.
    config = {"experiment_ref": insert_locked_synthetic_plan(env.state / "tessera.sqlite3")}
    proposal = _post(
        client, "/modules/tessera.synthetic/enable", {"config": config}, human, "cli-2"
    ).json()
    code, read = _cli(client, ["modules", "proposal", proposal["id"], *header], capsys)
    assert code == 0 and read["impact"]["stops_campaigns"] == 0
    code, approved = _cli(
        client,
        [
            "modules",
            "approve",
            proposal["id"],
            "--expected-proposal-digest",
            proposal["proposal_digest"],
            *header,
        ],
        capsys,
    )
    assert code == 0, approved
    assert approved["status"] == "approved" and approved["active"] is True


def test_the_owner_cli_label_is_only_for_the_root_owner(tmp_path):
    env, client, owner, human = _world(tmp_path)
    created = _created(client, human, "cli-3")
    agent = _agent(env, ["experiments:propose"], "cliagent")
    labelled = {**agent, "X-Tessera-Automation": "tessera-cli:experiments-lock"}
    refused = _lock(client, created["version"], labelled, "cli-4")
    assert refused.status_code == 403


# -- machine-readable bars (review 2, H-5) --------------------------------------------------


def test_bars_are_optional_and_belong_to_their_kind():
    _, bare = validate_experiment_content(content())
    stored, _ = validate_experiment_content(content(criteria=None, kill_conditions=None))
    assert "criteria" not in stored and "kill_conditions" not in stored
    assert canonical_digest(stored) == bare  # no churn for content without bars
    with pytest.raises(ValueError, match="criteria belong to a gate"):
        validate_experiment_content(
            content(criteria=[{"metric": "hit_rate", "comparison": "ge", "threshold": 0.5}])
        )
    with pytest.raises(ValueError, match="kill_conditions belong to a plan"):
        validate_experiment_content(
            content(
                kind="gate",
                kill_conditions=[{"metric": "hit_rate", "comparison": "le", "threshold": 0}],
            )
        )
    gate, _ = validate_experiment_content(
        content(
            kind="gate",
            criteria=[{"metric": "hit_rate", "comparison": "ge", "threshold": 0.5}],
        )
    )
    assert gate["criteria"] == [{"metric": "hit_rate", "comparison": "ge", "threshold": 0.5}]


def test_judge_names_the_locked_version_and_evaluates_its_bars(tmp_path):
    env, client, owner, _ = _world(tmp_path)
    reader = _agent(env, ["experiments:read"], "judge")
    gate = _created(
        client,
        owner,
        "judge-gate",
        kind="gate",
        criteria=[
            {"metric": "hit_rate", "comparison": "ge", "threshold": 0.55},
            {
                "metric": "lift",
                "comparison": "gt",
                "threshold": 0,
                "stage_key": "score",
                "minimum_samples": 100,
            },
        ],
    )
    path = f"/experiment-definitions/{gate['id']}/judge"
    draft = client.post(path, headers=reader, json={"metrics": {"hit_rate": 0.6}})
    assert draft.status_code == 409 and draft.json()["detail"].startswith("experiment_not_locked")
    assert _lock(client, gate["version"], owner, "judge-lock").status_code == 200

    def judge(metrics, headers=reader):
        response = client.post(path, headers=headers, json={"metrics": metrics})
        assert response.status_code == 200, response.text
        return response.json()

    passed = judge({"hit_rate": 0.6, "score:lift": {"value": 0.1, "samples": 200}})
    assert passed["outcome"] == "pass" and passed["version"] == 1 and passed["current"] is True
    assert passed["content_digest"] == gate["version"]["content_digest"]
    assert (
        judge({"hit_rate": 0.5, "score:lift": {"value": 0.1, "samples": 200}})["outcome"] == "fail"
    )
    few = judge({"hit_rate": 0.6, "lift": {"value": 0.1, "samples": 5}})
    assert few["outcome"] == "incomplete"
    assert [item["status"] for item in few["results"]] == ["holds", "too_few_samples"]
    assert judge({"hit_rate": 0.6})["outcome"] == "incomplete"

    plan = _created(
        client,
        owner,
        "judge-plan",
        kill_conditions=[{"metric": "synthetic.net_sharpe", "comparison": "le", "threshold": 0}],
    )
    assert _lock(client, plan["version"], owner, "judge-plan-lock").status_code == 200
    plan_path = f"/experiment-definitions/{plan['id']}/judge"
    killed = client.post(
        plan_path, headers=reader, json={"metrics": {"synthetic.net_sharpe": -0.2}}
    )
    assert killed.json()["outcome"] == "killed"
    alive = client.post(plan_path, headers=reader, json={"metrics": {"synthetic.net_sharpe": 0.8}})
    assert alive.json()["outcome"] == "continue"
    text_only = _created(client, owner, "judge-text")
    assert _lock(client, text_only["version"], owner, "judge-text-lock").status_code == 200
    plain = client.post(
        f"/experiment-definitions/{text_only['id']}/judge",
        headers=reader,
        json={"metrics": {"x": 1}},
    )
    assert plain.json()["outcome"] == "not_machine_readable"
    bad = client.post(path, headers=reader, json={"metrics": {"x": "high"}})
    assert bad.status_code == 422
    missing = client.post(path, headers=reader, json={"metrics": {}, "version": 9})
    assert missing.status_code == 404


# -- review 2 on the linkage branch (M-10, D-3, H-7, M-5, D-4) ------------------------------


def test_experiment_rule_scopes_are_optional_and_checked():
    bare = DelegationTerms(
        budget_ceiling_cents=1000, per_run_cap_cents=500, allowed_providers=["local"]
    )
    scoped = bare.model_copy(update={"experiment_rule": {"kinds": ["plan"]}})
    dumped = DelegationTerms.model_validate(scoped.model_dump(mode="json")).model_dump(mode="json")
    assert dumped["experiment_rule"] == {"kinds": ["plan"], "amendments": False}
    terms = DelegationTerms.model_validate(
        {
            **bare.model_dump(mode="json"),
            "experiment_rule": {
                "kinds": ["plan"],
                "experiment_ids": ["rexp_" + "a" * 32],
                "namespaces": ["synthetic"],
            },
        }
    )
    assert evaluate_experiment_rule(terms, "plan", False, experiment_id="rexp_" + "a" * 32) == []
    assert evaluate_experiment_rule(terms, "plan", False, experiment_id="rexp_" + "b" * 32) == [
        "experiment_not_allowed"
    ]
    assert evaluate_experiment_rule(
        terms, "plan", False, experiment_id="rexp_" + "a" * 32, namespaces=("other",)
    ) == ["experiment_namespace_not_allowed"]


def test_delegated_amendment_of_a_bound_plan_escalates(tmp_path, monkeypatch):
    from tessera_control import research_experiment_commands as commands

    env, client, owner, human = _world(tmp_path)
    record = _delegation(env, "d-in-use", experiment_rule={"kinds": ["plan"], "amendments": True})
    decider = _agent(env, ["experiments:decide_delegated"], "decider")
    experiment = _created(client, human, "c1")
    assert _lock(client, experiment["version"], owner, "l1").status_code == 200
    v2 = _post(
        client,
        f"/experiments/{experiment['id']}/versions",
        {"content": content(title="Revised"), "reason": "tightened the wording"},
        human,
        "v2",
    ).json()
    monkeypatch.setattr(commands, "_bound_by_campaign", lambda connection, eid: True)
    refused = _delegated(client, v2, record["id"], decider, "in-use")
    assert refused.status_code == 409
    assert refused.json()["reasons"] == ["experiment_in_use"]
    monkeypatch.setattr(commands, "_bound_by_campaign", lambda connection, eid: False)
    monkeypatch.setattr(commands, "_lock_impact", lambda connection, version: ([], 2))
    stopping = _delegated(client, v2, record["id"], decider, "stops")
    assert stopping.status_code == 409
    assert stopping.json()["reasons"] == ["stops_pinned_campaigns"]
    # Both escalations reach the owner's list (H-7) and the delegation detail.
    escalations = client.get(
        f"/projects/{env.project['id']}/delegation-escalations", headers=human
    ).json()["escalations"]
    mine = [item for item in escalations if item["subject_kind"] == "experiment"]
    assert {tuple(item["reasons"]) for item in mine} == {
        ("experiment_in_use",),
        ("stops_pinned_campaigns",),
    }
    assert all(item["subject_id"] == v2["id"] for item in mine)
    detail = client.get(f"/approval-delegations/{record['id']}", headers=human).json()
    assert len(detail["experiment_decisions"]) == 2
    # Once the owner locks the version, the owner is no longer asked.
    monkeypatch.setattr(commands, "_lock_impact", lambda connection, version: ([], 0))
    assert _lock(client, v2, owner, "l2").status_code == 200
    settled = client.get(f"/projects/{env.project['id']}/delegation-escalations", headers=human)
    assert settled.json() == {"escalations": []}


def test_binding_check_is_a_dry_run(tmp_path):
    env, client, owner, human = _world(tmp_path)
    reader = _agent(env, ["experiments:read"], "reader")
    experiment = _created(client, human, "c1")
    v1 = experiment["version"]
    binding = {"experiment_id": experiment["id"], "content_digest": v1["content_digest"]}

    def check(*bindings):
        response = client.post(
            "/experiment-definitions/bindings/check",
            headers=reader,
            json={"experiments": list(bindings)},
        )
        assert response.status_code == 200, response.text
        return response.json()

    draft = check({**binding, "role": "plan"})
    assert draft["ok"] is False and draft["results"][0]["code"] == "experiment_not_locked"
    assert _lock(client, v1, owner, "l1").status_code == 200
    assert check({**binding, "role": "plan"})["ok"] is True
    assert check({**binding, "role": "gate"})["results"][0]["code"] == "experiment_kind_mismatch"
    v2 = _post(
        client,
        f"/experiments/{experiment['id']}/versions",
        {"content": content(title="Revised"), "reason": "tightened the wording"},
        human,
        "v2",
    ).json()
    assert _lock(client, v2, owner, "l2").status_code == 200
    old = check({**binding, "role": "plan"})["results"][0]
    assert old["code"] == "experiment_superseded"
    allowed = check({**binding, "role": "plan", "on_superseded": "allow"})["results"][0]
    assert allowed["ok"] is True and allowed["superseded"] is True
    assert allowed["delegated_approval_escalates"] is True
    missing = check({**binding, "experiment_id": "rexp_" + "0" * 32, "role": "plan"})
    assert missing["results"][0]["code"] == "experiment_missing"
    summary = client.get(f"/experiments/{experiment['id']}", headers=human).json()
    assert (summary["locks"], summary["campaign_runs"], summary["attempts"]) == (2, 0, 2)
