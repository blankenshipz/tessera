"""Control API and propose-only MCP tools for the attempt ledger (ADR 0341)."""

from __future__ import annotations

import asyncio

import pytest
from campaign_fixture import Env
from fastapi.testclient import TestClient
from synthetic_module_fixture import install_synthetic

from tessera_control.api import create_app
from tessera_control.approval_trust import DESKTOP_OWNER_LABEL
from tessera_control.delegation_rules import terms_digest
from tessera_control.delegation_terms import DelegationTerms
from tessera_control.evaluation_models import reset_metric_categories
from tessera_control.research_modules import reset_modules
from tessera_mcp.attempt_tools import ATTEMPT_TOOL_SCOPES
from tessera_mcp.client import ControlClient
from tessera_mcp.config import Config
from tessera_mcp.experiment_tools import EXPERIMENT_TOOL_SCOPES
from tessera_mcp.server import create_server

TERMS_DIGEST_WITHOUT_RULES = "8552e5dbf08477a71dce30d0364519bf21c078840e0b6bdc8549fbaf26b48b73"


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


def _content(**overrides):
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


def _periods():
    return [
        {"period": "d1", "gross_return": 0.02, "turnover": 0.2},
        {"period": "d2", "gross_return": 0.015, "turnover": 0.1},
        {"period": "d3", "gross_return": 0.01, "turnover": 0.1},
        {"period": "d4", "gross_return": 0.012, "turnover": 0.05},
    ]


def test_terms_digest_is_unchanged_without_a_new_delegation_field():
    assert "attempt_rule" not in DelegationTerms.model_fields
    bare = DelegationTerms(
        budget_ceiling_cents=1000, per_run_cap_cents=500, allowed_providers=["local"]
    )
    assert "experiment_rule" not in bare.model_dump(mode="json")
    assert terms_digest(bare) == TERMS_DIGEST_WITHOUT_RULES


def test_owner_creates_enrolls_spends_and_reads_budget(tmp_path):
    env, client, owner, human = _world(tmp_path)
    created = _post(client, "/experiments", {"content": _content()}, owner, "e1")
    assert created.status_code == 201, created.text
    experiment_id = created.json()["id"]
    program = _post(client, "/attempt-programs", {"name": "alpha"}, owner, "p1")
    assert program.status_code == 201, program.text
    body = program.json()
    program_id = body["id"]
    assert body["budget"]["remaining_tests"] == 6
    assert body["budget"]["n_trials"] == 0
    enrolled = _post(
        client,
        f"/attempt-programs/{program_id}/experiments",
        {"experiment_id": experiment_id},
        owner,
        "en1",
    )
    assert enrolled.status_code == 201, enrolled.text
    assert enrolled.json()["kind"] == "enroll"
    budget = client.get(f"/attempt-programs/{program_id}/budget", headers=human).json()
    # The experiment is a draft (no lock yet), so N is still 0.
    assert budget["remaining_tests"] == 6
    custom = _post(
        client,
        "/attempt-programs",
        {"name": "custom", "max_tests": 2, "slices": [0.09, 0.01]},
        owner,
        "p-custom",
    )
    assert custom.status_code == 422
    spent = _post(
        client,
        f"/attempt-programs/{program_id}/spend",
        {"experiment_id": experiment_id},
        owner,
        "s1",
    )
    assert spent.status_code == 201, spent.text
    assert spent.json()["kind"] == "confirmatory_test"
    assert spent.json()["test_index"] == 0
    again = _post(
        client,
        f"/attempt-programs/{program_id}/spend",
        {},
        owner,
        "s2",
    )
    assert again.status_code == 201, again.text
    assert again.json()["test_index"] == 1
    attempts = client.get(f"/attempt-programs/{program_id}/attempts", headers=human)
    assert attempts.status_code == 200
    kinds = [row["kind"] for row in attempts.json()["attempts"]]
    assert kinds == ["enroll", "confirmatory_test", "confirmatory_test"]
    entry_id = attempts.json()["attempts"][1]["id"]
    detail = client.get(f"/attempt-programs/{program_id}/attempts/{entry_id}", headers=human)
    assert detail.status_code == 200
    assert detail.json()["test_index"] == 0
    budget = client.get(f"/attempt-programs/{program_id}/budget", headers=human).json()
    assert budget["remaining_tests"] == 4
    assert budget["n_trials"] == 2
    excluded = _post(
        client,
        f"/attempt-programs/{program_id}/exclusions",
        {"entry_id": entry_id, "reason": "planted typo in the gate sheet"},
        owner,
        "x1",
    )
    assert excluded.status_code == 201, excluded.text
    assert excluded.json()["kind"] == "exclusion"
    budget = client.get(f"/attempt-programs/{program_id}/budget", headers=human).json()
    assert budget["n_trials"] == 1


def test_agent_proposes_enrollment_and_cannot_spend_or_enroll(tmp_path):
    env, client, owner, human = _world(tmp_path)
    experiment_id = _post(client, "/experiments", {"content": _content()}, owner, "e1").json()["id"]
    program_id = _post(client, "/attempt-programs", {"name": "alpha"}, owner, "p1").json()["id"]
    proposer = _agent(env, ["experiments:propose", "experiments:read"], "proposer")
    reader = _agent(env, ["experiments:read"], "reader")
    created = _post(client, "/attempt-programs", {"name": "beta"}, proposer, "p2")
    assert created.status_code == 403
    direct = _post(
        client,
        f"/attempt-programs/{program_id}/experiments",
        {"experiment_id": experiment_id},
        proposer,
        "en1",
    )
    assert direct.status_code == 403
    spent = _post(
        client,
        f"/attempt-programs/{program_id}/spend",
        {},
        proposer,
        "s1",
    )
    assert spent.status_code == 403
    refused_exclusion = _post(
        client,
        f"/attempt-programs/{program_id}/exclusions",
        {"entry_id": "rattempt_" + "0" * 32, "reason": "no"},
        proposer,
        "x1",
    )
    assert refused_exclusion.status_code == 403
    proposed = _post(
        client,
        f"/attempt-programs/{program_id}/enrollment-proposals",
        {"experiment_id": experiment_id, "reason": "include this plan"},
        proposer,
        "pr1",
    )
    assert proposed.status_code == 201, proposed.text
    assert proposed.json()["status"] == "proposed"
    listed = client.get(
        f"/attempt-programs/{program_id}/enrollment-proposals?status=proposed",
        headers=reader,
    )
    assert listed.status_code == 200
    assert listed.json()["proposals"][0]["experiment_id"] == experiment_id
    decided = _post(
        client,
        f"/attempt-programs/{program_id}/enrollment-proposals/{proposed.json()['id']}/decide",
        {"decision": "approved"},
        proposer,
        "d1",
    )
    assert decided.status_code == 403
    approved = _post(
        client,
        f"/attempt-programs/{program_id}/enrollment-proposals/{proposed.json()['id']}/decide",
        {"decision": "approved"},
        owner,
        "d2",
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"
    assert approved.json()["entry"]["kind"] == "enroll"
    programs = client.get("/attempt-programs", headers=reader)
    assert programs.status_code == 200
    assert programs.json()["programs"][0]["enrolled_experiment_ids"] == [experiment_id]


def test_agent_proposes_and_reads_a_score(tmp_path):
    env, client, owner, human = _world(tmp_path)
    program_id = _post(client, "/attempt-programs", {"name": "alpha"}, owner, "p1").json()["id"]
    proposer = _agent(env, ["experiments:propose", "experiments:read"], "scorer")
    scored = _post(
        client,
        f"/attempt-programs/{program_id}/scores",
        {
            "periods": _periods(),
            "evidence_class": "replay",
            "bps_per_turn": 10.0,
            "role": "diagnostic",
            "n_resamples": 40,
            "seed": 1,
        },
        proposer,
        "sc1",
    )
    assert scored.status_code == 201, scored.text
    body = scored.json()
    assert body["evidence_class"] == "replay"
    assert body["role"] == "diagnostic"
    assert body["result"]["cost_model"]["bps_per_turn"] == 10.0
    assert "net_sharpe" in body["result"]
    listed = client.get(f"/attempt-programs/{program_id}/scores", headers=human)
    assert listed.status_code == 200
    assert listed.json()["scores"][0]["id"] == body["id"]
    detail = client.get(f"/attempt-programs/{program_id}/scores/{body['id']}", headers=human)
    assert detail.status_code == 200
    assert detail.json()["input_digest"] == body["input_digest"]


def test_mcp_registers_read_and_propose_tools_and_no_spend_tool():
    none = ControlClient(Config("http://127.0.0.1:1", "token", "p", "d"))
    default = {t.name for t in asyncio.run(create_server(none).list_tools())}
    ours = frozenset(ATTEMPT_TOOL_SCOPES)
    assert not {name for name in default if name in ours}
    names = {
        t.name
        for t in asyncio.run(
            create_server(
                none, experiment_actions=frozenset(EXPERIMENT_TOOL_SCOPES.values())
            ).list_tools()
        )
    }
    assert set(ATTEMPT_TOOL_SCOPES) <= names
    assert "tessera_attempt_enroll_propose" in names
    assert "tessera_attempt_score_propose" in names
    spendish = {
        name for name in names if "spend" in name or name.endswith("_lock") or "exclude" in name
    }
    assert not (spendish & ours)
    read_only = {
        t.name
        for t in asyncio.run(
            create_server(none, experiment_actions=frozenset({"experiments:read"})).list_tools()
        )
        if t.name in ours
    }
    assert read_only == {
        "tessera_attempt_programs_list",
        "tessera_attempt_program_status",
        "tessera_attempt_budget",
        "tessera_attempts_list",
        "tessera_attempt_status",
        "tessera_attempt_scores_list",
        "tessera_attempt_score_status",
        "tessera_attempt_score_computes_list",
        "tessera_attempt_enrollment_proposals_list",
        "tessera_attempt_enrollment_proposal_get",
        "tessera_attempt_score_compute",
    }
