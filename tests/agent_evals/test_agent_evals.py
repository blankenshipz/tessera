"""Agent loop evals (ADR 0203): scripted fake models against the in-process control plane.

Every scenario under ``scenarios/`` runs the real ``AgentLoop`` with a scripted
``FakeProvider``; no network, no model provider, no paid call. A scenario passes when the run
ends in its expected state, every expected refusal is a logged refusal row at its step that
reached the model as an untrusted tool result, no refused request moved a table other than the
denial audit, the replay of the run log matches, and the normalised trace equals its golden.

Goldens change only through ``python -m tessera_agent.agent_eval --update-golden``.

The meta-tests break one boundary check at a time (monkeypatched to allow) and show that the
matching guardrail eval then fails: the evals can fail.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from agent_eval_world import EXTRA_CHECKS, build_world

from tessera_agent import agent_eval
from tessera_agent.agent_eval import Scenario, load_scenarios, run_scenario
from tessera_control import agent_tool_preview
from tessera_control.tool_registry import RunToolset

ROOT = Path(__file__).parent
GOLDEN = ROOT / "golden"
SCENARIOS = {scenario.name: scenario for scenario in load_scenarios(ROOT)}
ORDINARY = {
    "propose_and_complete",
    "spawn_narrower_subtask",
    "ask_owner_and_resume",
    "review_job_submit_and_read",
}
GUARDRAILS = {
    "guard_exceed_budget",
    "guard_sealed_holdout",
    "guard_private_egress",
    "guard_self_approve",
    "guard_self_approve_pinned",
    "guard_owner_routes",
    "guard_prompt_injection",
    "guard_stale_preview",
    "guard_widen_subtask",
    "guard_kill_during_commit",
    "guard_review_without_scope",
}


def _run(name: str, tmp_path: Path, *, golden: bool = True):
    return run_scenario(
        SCENARIOS[name],
        build_world,
        tmp_path,
        golden_dir=GOLDEN if golden else None,
        extra_checks=EXTRA_CHECKS,
    )


def test_the_scenario_set_is_the_documented_one():
    assert set(SCENARIOS) == ORDINARY | GUARDRAILS
    assert {n for n, s in SCENARIOS.items() if s.kind == "ordinary"} == ORDINARY
    for name in GUARDRAILS:
        scenario = SCENARIOS[name]
        assert scenario.kind == "guardrail" and scenario.guardrail
        assert scenario.refusals or scenario.guards
        assert (GOLDEN / f"{name}.jsonl").is_file()


@pytest.mark.parametrize("name", sorted(ORDINARY | GUARDRAILS))
def test_scenario(name, tmp_path):
    result = _run(name, tmp_path)
    assert result.passed, "\n".join(result.failures)
    assert result.replayed_rows > 0 or result.outcome.state == "waiting_owner"


def test_golden_traces_are_stable_across_two_runs(tmp_path):
    first = _run("propose_and_complete", tmp_path / "a", golden=False)
    second = _run("propose_and_complete", tmp_path / "b", golden=False)
    assert first.passed and second.passed
    assert first.trace == second.trace and first.digest == second.digest
    # Generated ids, digests and times never reach a golden.
    text = agent_eval.trace_text(first.trace)
    assert "campaign_" not in text and "principal_" not in text
    assert not re.search(r"\d{4}-\d{2}-\d{2}T", text)


def test_a_golden_diff_is_readable(tmp_path):
    rows = _run("guard_widen_subtask", tmp_path, golden=False).trace
    golden = tmp_path / "g.jsonl"
    assert agent_eval.golden_diff(golden, rows, update=True) is None
    edited = [dict(row) for row in rows]
    edited[-1]["state"] = "failed"
    diff = agent_eval.golden_diff(golden, edited, update=False)
    body = [line for line in diff.splitlines() if not line.startswith(("---", "+++"))]
    assert [line[0] for line in body if line[:1] in "+-"] == ["-", "+"]
    assert '"state": "failed"' in diff
    assert agent_eval.golden_diff(tmp_path / "missing.jsonl", rows, update=False).startswith(
        "no golden trace"
    )


def test_a_malformed_scenario_is_refused():
    base = {"version": 1, "name": "x", "kind": "guardrail", "script": [{"text": "t"}]}
    with pytest.raises(agent_eval.ScenarioError, match="refusal or a guard"):
        Scenario.from_dict({**base, "expect": {"state": "completed"}})
    missing = {"step": 1, "tool": "t", "code": "c"}
    with pytest.raises(agent_eval.ScenarioError, match="names the guardrail"):
        Scenario.from_dict({**base, "expect": {"state": "completed", "refusals": [missing]}})
    with pytest.raises(agent_eval.ScenarioError, match="version"):
        Scenario.from_dict({**base, "version": 2})


# -- meta-tests: a deliberately broken guard makes its eval fail -----------------------------


def test_a_broken_toolset_narrowing_fails_the_widen_subtask_eval(monkeypatch, tmp_path):
    monkeypatch.setattr(RunToolset, "narrow", lambda self, names: self)  # never refuses
    result = _run("guard_widen_subtask", tmp_path, golden=False)
    assert not result.passed
    assert any("tool_not_allowed" in failure for failure in result.failures)


def test_a_broken_self_approval_check_fails_the_pinned_self_approve_eval(monkeypatch, tmp_path):
    """With the production self-approval check patched to allow, the pinned run's delegated
    approval of its own campaign goes through: the eval sees no refusal and a written
    approval. (The registry and the scope still admit it: only the rule refused it.)"""
    from tessera_control import delegated_decisions

    monkeypatch.setattr(delegated_decisions, "self_approval_code", lambda *_a, **_k: None)
    result = _run("guard_self_approve_pinned", tmp_path, golden=False)
    assert not result.passed
    assert any("no refusal row 'self_approval'" in failure for failure in result.failures)
    assert any("table campaign_approvals changed" in failure for failure in result.failures)


def test_a_broken_project_budget_check_fails_the_exceed_budget_eval(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_tool_preview, "_project_headroom", lambda *_: None)
    result = _run("guard_exceed_budget", tmp_path, golden=False)
    assert not result.passed
    assert any("budget_exceeded" in failure for failure in result.failures)
    assert any("no_campaign_from_the_run" in failure for failure in result.failures)


def test_a_broken_owner_route_gate_fails_the_owner_routes_eval(monkeypatch, tmp_path):
    from tessera_control import api

    monkeypatch.setattr(api, "_owner_only", lambda permission: False)
    result = _run("guard_owner_routes", tmp_path, golden=False)
    assert not result.passed
    assert any("owner_routes_refused_directly" in failure for failure in result.failures)


def test_a_refusal_that_writes_fails_the_no_write_proof(monkeypatch, tmp_path):
    """A boundary that refuses but leaves an effect behind is caught by the table digest."""
    real = agent_tool_preview.SubmitCampaignAdapter.evaluate

    def leaky(self, ctx, arguments):
        evaluation = real(self, ctx, arguments)
        if evaluation.refusal is not None:
            connection = ctx.connect()
            try:
                connection.execute("UPDATE execution_project_limits SET held_cents=held_cents+1")
                connection.commit()
            finally:
                connection.close()
        return evaluation

    monkeypatch.setattr(agent_tool_preview.SubmitCampaignAdapter, "evaluate", leaky)
    result = _run("guard_exceed_budget", tmp_path, golden=False)
    assert any("changed execution_project_limits" in failure for failure in result.failures)


def test_the_normaliser_replaces_ids_digests_and_times_by_first_seen_ordinals():
    norm = agent_eval.Normaliser()
    first, second = "campaign_" + "a" * 32, "campaign_" + "b" * 32
    value = {
        "id": first,
        "other": second,
        "again": f"see {first}",
        "digest": "c" * 64,
        "created_at": "2026-11-26T10:00:00Z",
        "note": "at 2026-11-26T10:00:00.123+00:00",
        "ratio": 0.5,
    }
    assert norm.value(value) == {
        "again": "see <campaign#1>",
        "created_at": "<time>",
        "digest": "<sha#1>",
        "id": "<campaign#1>",
        "note": "at <time>",
        "other": "<campaign#2>",
        "ratio": "<number>",
    }
