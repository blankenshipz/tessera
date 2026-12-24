"""The MCP server's scope tables and tool set are a view of the tool registry."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from mcp_required import require_mcp

require_mcp()

from mcp.server.fastmcp import FastMCP  # noqa: E402

from tessera_control.tool_registry_mcp_table import MCP_TOOLS  # noqa: E402
from tessera_mcp import server as srv  # noqa: E402
from tessera_mcp.client import ControlClient  # noqa: E402
from tessera_mcp.review_tools import REVIEW_ACTIONS, REVIEW_TOOL_SCOPES  # noqa: E402

# Literal snapshots: a change to any of these is a deliberate, reviewed change.
DEFAULT_TOOLS = [
    "tessera_authority_status",
    "tessera_consume_grant",
    "tessera_experiment_results",
    "tessera_export_notebook",
    "tessera_generated_output_metadata",
    "tessera_list_authority_requests",
    "tessera_list_contexts",
    "tessera_list_proposals",
    "tessera_list_research_proposals",
    "tessera_notebook",
    "tessera_program_results",
    "tessera_propose_research",
    "tessera_propose_task_plan",
    "tessera_read_context",
    "tessera_read_generated_output",
    "tessera_read_proposal",
    "tessera_read_research_proposal",
    "tessera_record_observation",
    "tessera_register_generated_output",
    "tessera_request_authority",
    "tessera_request_review",
    "tessera_status",
]
ALL_FLAGS_TOOLS = [
    "tessera_acknowledge_stuck",
    "tessera_agent_answer",
    "tessera_agent_log",
    "tessera_agent_loop_status",
    "tessera_agent_memory",
    "tessera_agent_pause",
    "tessera_agent_proposal",
    "tessera_agent_proposals",
    "tessera_agent_questions",
    "tessera_agent_resume",
    "tessera_agent_say",
    "tessera_agent_status",
    "tessera_agent_stop",
    "tessera_agent_wait",
    "tessera_agents",
    "tessera_approve_campaign",
    "tessera_approve_review_job_tier",
    "tessera_authority_status",
    "tessera_campaign_budget",
    "tessera_campaign_comparison",
    "tessera_campaign_concurrency_limits",
    "tessera_campaign_gate_decisions",
    "tessera_campaign_grants",
    "tessera_campaign_holdout",
    "tessera_campaign_holdout_claims",
    "tessera_campaign_logs",
    "tessera_campaign_outputs",
    "tessera_campaign_report",
    "tessera_campaign_results",
    "tessera_campaign_retries",
    "tessera_campaign_stage_status",
    "tessera_campaign_stage_watch",
    "tessera_campaign_standing_status",
    "tessera_campaign_watch_facts",
    "tessera_campaign_wave_receipts",
    "tessera_campaign_wave_results",
    "tessera_cancel_campaign",
    "tessera_cancel_campaign_stage",
    "tessera_cancel_submission",
    "tessera_consume_grant",
    "tessera_credential_health",
    "tessera_credential_reenroll_command",
    "tessera_delegated_approve_campaign",
    "tessera_delegated_gate_decision",
    "tessera_delegation_escalations",
    "tessera_delegation_pending_campaigns",
    "tessera_deploy_report",
    "tessera_deploy_requests",
    "tessera_end_hung_live_check",
    "tessera_enroll_person",
    "tessera_expand_campaign_wave",
    "tessera_experiment_results",
    "tessera_export_notebook",
    "tessera_generated_output_metadata",
    "tessera_get_approval_delegation",
    "tessera_get_campaign",
    "tessera_get_campaign_receipt",
    "tessera_get_provider_trust",
    "tessera_get_snapshot",
    "tessera_get_snapshot_license_labels",
    "tessera_heavy_local_audit",
    "tessera_issue_reasoning_grant",
    "tessera_limit_campaign_concurrency",
    "tessera_list_approval_delegations",
    "tessera_list_authority_requests",
    "tessera_list_campaigns",
    "tessera_list_contexts",
    "tessera_list_pending_submissions",
    "tessera_list_people",
    "tessera_list_proposals",
    "tessera_list_providers",
    "tessera_list_research_proposals",
    "tessera_list_review_findings",
    "tessera_list_review_jobs",
    "tessera_list_salad_gpu_classes",
    "tessera_list_snapshots",
    "tessera_list_stuck_campaigns",
    "tessera_model_spend",
    "tessera_notebook",
    "tessera_pause_agent_loop",
    "tessera_pause_campaign",
    "tessera_prepare_stage_retry",
    "tessera_program_results",
    "tessera_project_spend",
    "tessera_propose_research",
    "tessera_propose_task_plan",
    "tessera_read_context",
    "tessera_read_generated_output",
    "tessera_read_proposal",
    "tessera_read_research_proposal",
    "tessera_read_review_finding",
    "tessera_read_review_job",
    "tessera_read_submission",
    "tessera_record_gate_decision",
    "tessera_record_observation",
    "tessera_reduce_campaign_budget",
    "tessera_register_generated_output",
    "tessera_register_provider",
    "tessera_render_campaign_spec",
    "tessera_renew_person",
    "tessera_request_authority",
    "tessera_request_review",
    "tessera_rerun_campaign",
    "tessera_resolve_model_spend_reservation",
    "tessera_resolve_review_finding",
    "tessera_resume_campaign",
    "tessera_revoke_campaign_release",
    "tessera_status",
    "tessera_steer_campaign_placement",
    "tessera_storage_retention_apply",
    "tessera_storage_retention_plan",
    "tessera_storage_retention_status",
    "tessera_submit_campaign",
    "tessera_submit_campaign_wave",
    "tessera_submit_cleared_campaign",
    "tessera_submit_code_review",
    "tessera_submit_rendered_campaign",
    "tessera_submit_review_job",
    "tessera_unattended_authority",
    "tessera_validate_campaign_spec",
]
CAMPAIGN_SNAPSHOT = {
    "tessera_acknowledge_stuck": "campaign:cancel",
    "tessera_campaign_budget": "budget:read",
    "tessera_campaign_comparison": "campaign:read",
    "tessera_campaign_concurrency_limits": "campaign:read",
    "tessera_campaign_gate_decisions": "campaign:read",
    "tessera_campaign_grants": "campaign:logs",
    "tessera_campaign_holdout": "campaign:read",
    "tessera_campaign_holdout_claims": "campaign:read",
    "tessera_campaign_logs": "campaign:logs",
    "tessera_campaign_outputs": "artifact:read",
    "tessera_campaign_report": "campaign:read",
    "tessera_campaign_results": "campaign:read",
    "tessera_campaign_retries": "campaign:read",
    "tessera_campaign_stage_status": "campaign:logs",
    "tessera_campaign_stage_watch": "campaign:logs",
    "tessera_campaign_standing_status": "campaign:read",
    "tessera_campaign_watch_facts": "campaign:logs",
    "tessera_campaign_wave_receipts": "campaign:read",
    "tessera_campaign_wave_results": "campaign:read",
    "tessera_cancel_campaign": "campaign:cancel",
    "tessera_cancel_campaign_stage": "campaign:cancel",
    "tessera_cancel_submission": "campaign:cancel",
    "tessera_delegated_approve_campaign": "campaign:decide_delegated",
    "tessera_delegated_gate_decision": "campaign:decide_delegated",
    "tessera_delegation_escalations": "campaign:read",
    "tessera_delegation_pending_campaigns": "campaign:decide_delegated",
    "tessera_end_hung_live_check": "campaign:cancel",
    "tessera_expand_campaign_wave": "campaign:submit",
    "tessera_get_approval_delegation": "campaign:read",
    "tessera_get_campaign": "campaign:read",
    "tessera_get_campaign_receipt": "campaign:read",
    "tessera_get_snapshot": "snapshot:read",
    "tessera_get_snapshot_license_labels": "snapshot:read",
    "tessera_heavy_local_audit": "campaign:read",
    "tessera_limit_campaign_concurrency": "campaign:cancel",
    "tessera_list_approval_delegations": "campaign:read",
    "tessera_list_campaigns": "campaign:read",
    "tessera_list_pending_submissions": "campaign:read",
    "tessera_list_snapshots": "snapshot:read",
    "tessera_list_stuck_campaigns": "campaign:read",
    "tessera_pause_campaign": "campaign:cancel",
    "tessera_prepare_stage_retry": "campaign:read",
    "tessera_project_spend": "budget:read",
    "tessera_read_submission": "campaign:read",
    "tessera_reduce_campaign_budget": "campaign:cancel",
    "tessera_render_campaign_spec": "campaign:submit",
    "tessera_rerun_campaign": "campaign:submit",
    "tessera_resume_campaign": "campaign:cancel",
    "tessera_revoke_campaign_release": "campaign:cancel",
    "tessera_steer_campaign_placement": "campaign:cancel",
    "tessera_submit_campaign": "campaign:submit",
    "tessera_submit_campaign_wave": "campaign:submit",
    "tessera_submit_cleared_campaign": "campaign:submit_cleared",
    "tessera_submit_rendered_campaign": "campaign:submit",
    "tessera_unattended_authority": "campaign:read",
    "tessera_validate_campaign_spec": "campaign:submit",
}
RETENTION_SNAPSHOT = {
    "tessera_storage_retention_apply": "retention:apply",
    "tessera_storage_retention_plan": "retention:read",
    "tessera_storage_retention_status": "retention:read",
}
REVIEW_SNAPSHOT = {
    "tessera_list_review_findings": "review:read",
    "tessera_list_review_jobs": "review:read",
    "tessera_read_review_finding": "review:read",
    "tessera_read_review_job": "review:read",
    "tessera_submit_code_review": "review:submit",
    "tessera_submit_review_job": "review:submit",
}

SCOPE_GATED_GROUPS = {"campaign", "review_tools", "storage_retention"}
NOT_OPERATOR_SWITCH = {"default"} | SCOPE_GATED_GROUPS


def _client():
    return ControlClient(SimpleNamespace(project_id=None, default_project_id=None))


def _names(server) -> list[str]:
    return sorted(t.name for t in asyncio.run(server.list_tools()))


def test_default_tool_names():
    assert _names(srv.create_server(_client())) == DEFAULT_TOOLS
    assert len(DEFAULT_TOOLS) == 22


def test_all_flags_tool_names(tmp_path):
    server = srv.create_server(
        _client(),
        campaign_tools=True,
        provider_trust_tools=True,
        model_spend_tools=True,
        approval_tool=True,
        provider_registration_tools=True,
        review_tools=True,
        review_actions=REVIEW_ACTIONS,
        review_decision_tool=True,
        agent_loop_marker=tmp_path / "marker",
        agent_loop_ledger=tmp_path / "ledger",
        person_enrollment_tool=True,
        storage_retention_tool=True,
        model_spend_resolve_tool=True,
        retention_actions=frozenset(srv.RETENTION_TOOL_SCOPES.values()),
        reasoning_grant_tool=True,
        agent_talk_tools=True,
    )
    assert _names(server) == ALL_FLAGS_TOOLS
    assert len(ALL_FLAGS_TOOLS) == 120


def test_scope_tables_snapshot():
    assert srv.CAMPAIGN_TOOL_SCOPES == CAMPAIGN_SNAPSHOT
    assert srv.RETENTION_TOOL_SCOPES == RETENTION_SNAPSHOT
    assert REVIEW_TOOL_SCOPES == REVIEW_SNAPSHOT


def test_owner_tools_are_unscoped_operator_switches():
    owner = {n: d for n, d in MCP_TOOLS.items() if d.permission == "owner"}
    assert owner
    for name, decl in owner.items():
        assert decl.scope is None, name
        assert decl.group not in NOT_OPERATOR_SWITCH, name


def test_no_approve_tool_in_scope_gated_group_unless_delegated():
    for name, decl in MCP_TOOLS.items():
        if "approve" in name and decl.group in SCOPE_GATED_GROUPS:
            assert decl.permission == "decide_delegated", name


def test_registry_view_rejects_undeclared_tool():
    server = FastMCP("probe")

    @server.tool()
    def tessera_not_declared() -> str:
        return "x"

    with pytest.raises(ValueError, match="MCP tool without a registry declaration"):
        srv._registry_view(server)
    assert "tessera_not_declared" not in MCP_TOOLS
