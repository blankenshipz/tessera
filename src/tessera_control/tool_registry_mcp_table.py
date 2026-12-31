"""Declared MCP tools of the platform registry (ADR 0201): route, scope, group, permission.

Generated once from the MCP registrations and reviewed by hand; a test keeps it equal to what
create_server registers.
"""

from __future__ import annotations

from typing import NamedTuple


class McpToolDecl(NamedTuple):
    group: str  # which create_server switch registers it
    scope: str | None  # the enrolled action scope that gates it today, or None
    method: str  # HTTP method of the PRIMARY route it reaches, or "LOCAL"
    path: str  # FastAPI path template as served, or "local:<module>.<function>"
    permission: str  # "read" | "propose" | "decide_delegated" | "owner"


# Notes carried over from the scope tables these declarations replace:
# - ADR 0055 steering: validation is a dry-run submit; the other steering tools only reduce
#   authority (budget, concurrency, placement, release). ADR 0124 rendering submits ordinarily.
# - ADR 0069: a server-side re-run is an ordinary submission; a person approves its digest.
# - ADR 0143: a person records a submission's approval; the agent only consumes or cancels it.
#   No tool creates, approves or widens one.
# - ADR 0122: a person creates and revokes approval delegations; no tool creates, edits, signs
#   or revokes one. The agent reads them and decides only inside a delegation's written rule.
# - budget:read alone never turns the campaign tools on (see CAMPAIGN_ACTIONS in the server).
MCP_TOOLS: dict[str, McpToolDecl] = {
    "tessera_acknowledge_stuck": McpToolDecl(
        "campaign",
        "campaign:cancel",
        "POST",
        "/projects/{project_id}/campaign-stuck/{finding_id}/acknowledge",
        "propose",
    ),
    # ADR 0256: the owner's talk surface for live agents (--agent-talk-tools, a person's own
    # credential); every route is owner-only, so no agent credential reaches them.
    "tessera_agents": McpToolDecl(
        "agent_talk_tool", None, "GET", "/projects/{project_id}/agents", "owner"
    ),
    "tessera_agent_status": McpToolDecl(
        "agent_talk_tool", None, "GET", "/projects/{project_id}/agents/{agent}", "owner"
    ),
    # The status route read on an interval, for a bounded time.
    "tessera_agent_wait": McpToolDecl(
        "agent_talk_tool", None, "GET", "/projects/{project_id}/agents/{agent}", "owner"
    ),
    "tessera_agent_say": McpToolDecl(
        "agent_talk_tool", None, "POST", "/projects/{project_id}/agents/{agent}/messages", "owner"
    ),
    "tessera_agent_answer": McpToolDecl(
        "agent_talk_tool",
        None,
        "POST",
        "/projects/{project_id}/agent-runs/{run_id}/questions/{question_id}/answer",
        "owner",
    ),
    "tessera_agent_log": McpToolDecl(
        "agent_talk_tool", None, "GET", "/projects/{project_id}/agents/{agent}/log", "owner"
    ),
    # What the agents' hosts mirrored of their memory and notes.
    "tessera_agent_memory": McpToolDecl(
        "agent_talk_tool", None, "GET", "/projects/{project_id}/agent-memory", "owner"
    ),
    "tessera_agent_proposals": McpToolDecl(
        "agent_talk_tool", None, "GET", "/projects/{project_id}/agent-experiment-proposals", "owner"
    ),
    "tessera_agent_proposal": McpToolDecl(
        "agent_talk_tool",
        None,
        "GET",
        "/projects/{project_id}/agent-experiment-proposals/{proposal_id}",
        "owner",
    ),
    "tessera_agent_questions": McpToolDecl(
        "agent_talk_tool", None, "GET", "/projects/{project_id}/agent-questions", "owner"
    ),
    "tessera_agent_pause": McpToolDecl(
        "agent_talk_tool", None, "POST", "/projects/{project_id}/agents/{agent}/pause", "owner"
    ),
    "tessera_agent_resume": McpToolDecl(
        "agent_talk_tool", None, "POST", "/projects/{project_id}/agents/{agent}/resume", "owner"
    ),
    "tessera_agent_stop": McpToolDecl(
        "agent_talk_tool", None, "POST", "/projects/{project_id}/agents/{agent}/stop", "owner"
    ),
    "tessera_agent_loop_status": McpToolDecl(
        "agent_loop",
        None,
        "LOCAL",
        "local:tessera_mcp.agent_loop_tools.tessera_agent_loop_status",
        "read",
    ),  # reads local marker and ledger
    "tessera_approve_campaign": McpToolDecl(
        "approval_tool", None, "POST", "/campaigns/{campaign_id}/approve", "owner"
    ),
    "tessera_approve_review_job_tier": McpToolDecl(
        "review_decision_tool", None, "POST", "/review-jobs/{job_id}/approve-tier", "owner"
    ),
    "tessera_authority_status": McpToolDecl(
        "default", "authority:consume", "GET", "/agent-authority-grants/{grant_id}", "read"
    ),
    "tessera_campaign_budget": McpToolDecl(
        "campaign", "budget:read", "GET", "/campaigns/{campaign_id}/budget", "read"
    ),
    "tessera_campaign_comparison": McpToolDecl(
        "campaign", "campaign:read", "GET", "/campaigns/{campaign_id}/comparison", "read"
    ),
    "tessera_campaign_concurrency_limits": McpToolDecl(
        "campaign",
        "campaign:read",
        "GET",
        "/campaigns/{campaign_id}/concurrency-limits",
        "read",
    ),  # ADR 0254: every concurrency layer, the binding one, what is in flight
    "tessera_campaign_gate_decisions": McpToolDecl(
        "campaign", "campaign:read", "GET", "/campaigns/{campaign_id}/gate-decisions", "read"
    ),
    "tessera_campaign_grants": McpToolDecl(
        "campaign", "campaign:logs", "GET", "/campaigns/{campaign_id}/grants", "read"
    ),
    "tessera_campaign_holdout": McpToolDecl(
        "campaign", "campaign:read", "GET", "/campaigns/{campaign_id}/holdout", "read"
    ),
    "tessera_campaign_holdout_claims": McpToolDecl(
        "campaign", "campaign:read", "GET", "/projects/{project_id}/holdout-claims", "read"
    ),
    "tessera_campaign_logs": McpToolDecl(
        "campaign", "campaign:logs", "GET", "/campaigns/{campaign_id}/logs", "read"
    ),
    "tessera_campaign_outputs": McpToolDecl(
        "campaign", "artifact:read", "GET", "/campaigns/{campaign_id}/outputs", "read"
    ),
    "tessera_campaign_report": McpToolDecl(
        "campaign", "campaign:read", "GET", "/campaigns/{campaign_id}/report", "read"
    ),  # also has a project-window report variant
    "tessera_campaign_results": McpToolDecl(
        "campaign", "campaign:read", "GET", "/campaigns/{campaign_id}/results-digest", "read"
    ),  # compact per-stage metrics, failure origin and cost
    "tessera_campaign_retries": McpToolDecl(
        "campaign", "campaign:read", "GET", "/campaigns/{campaign_id}/retries", "read"
    ),
    "tessera_campaign_stage_status": McpToolDecl(
        "campaign", "campaign:logs", "GET", "/campaigns/{campaign_id}/stage-status", "read"
    ),
    "tessera_campaign_watch_facts": McpToolDecl(
        "campaign", "campaign:logs", "GET", "/campaigns/{campaign_id}/watch-facts", "read"
    ),
    "tessera_campaign_stage_watch": McpToolDecl(
        "campaign", "campaign:logs", "GET", "/campaigns/{campaign_id}/stage-watch", "read"
    ),
    "tessera_campaign_standing_status": McpToolDecl(
        "campaign", "campaign:read", "GET", "/projects/{project_id}/agent-standing-status", "read"
    ),
    "tessera_campaign_wave_receipts": McpToolDecl(
        "campaign", "campaign:read", "GET", "/campaigns/{campaign_id}/receipt", "read"
    ),  # also reads campaign and gate decisions
    "tessera_campaign_wave_results": McpToolDecl(
        "campaign",
        "campaign:read",
        "GET",
        "/projects/{project_id}/campaign-waves/{wave_label}/results-digest",
        "read",
    ),  # the same digest for every campaign sharing a wave label
    "tessera_cancel_campaign": McpToolDecl(
        "campaign", "campaign:cancel", "POST", "/campaigns/{campaign_id}/cancel", "propose"
    ),
    "tessera_cancel_campaign_stage": McpToolDecl(
        "campaign",
        "campaign:cancel",
        "POST",
        "/campaigns/{campaign_id}/stages/{stage_key}/cancel",
        "propose",
    ),
    "tessera_end_hung_live_check": McpToolDecl(
        "campaign",
        "campaign:cancel",
        "POST",
        "/campaigns/{campaign_id}/stages/{stage_key}/end-hung-live-check",
        "propose",
    ),
    "tessera_cancel_submission": McpToolDecl(
        "campaign",
        "campaign:cancel",
        "POST",
        "/submission-approvals/{approval_id}/cancel",
        "propose",
    ),
    "tessera_consume_grant": McpToolDecl(
        "default",
        "authority:consume",
        "POST",
        "/agent-authority-grants/{grant_id}/consume",
        "propose",
    ),
    "tessera_credential_health": McpToolDecl(
        "provider_trust_tools", "provider_trust:read", "GET", "/credential-health", "read"
    ),
    "tessera_credential_reenroll_command": McpToolDecl(
        "provider_trust_tools", "provider_trust:read", "GET", "/credential-health", "read"
    ),  # local guidance built from the health read
    "tessera_delegated_approve_campaign": McpToolDecl(
        "campaign",
        "campaign:decide_delegated",
        "POST",
        "/campaigns/{campaign_id}/delegated-approval",
        "decide_delegated",
    ),
    "tessera_delegated_gate_decision": McpToolDecl(
        "campaign",
        "campaign:decide_delegated",
        "POST",
        "/campaigns/{campaign_id}/delegated-gate-decision",
        "decide_delegated",
    ),
    # ADR 0353: the approver's work list and the one read of what may run without a person.
    "tessera_delegation_pending_campaigns": McpToolDecl(
        "campaign",
        "campaign:decide_delegated",
        "GET",
        "/approval-delegations/{delegation_id}/pending-campaigns",
        "read",
    ),
    "tessera_unattended_authority": McpToolDecl(
        "campaign", "campaign:read", "GET", "/projects/{project_id}/unattended-authority", "read"
    ),
    "tessera_delegation_escalations": McpToolDecl(
        "campaign", "campaign:read", "GET", "/projects/{project_id}/delegation-escalations", "read"
    ),
    "tessera_deploy_report": McpToolDecl(
        "provider_registration_tools", None, "GET", "/admin/deploy-check", "read"
    ),
    "tessera_deploy_requests": McpToolDecl(
        "provider_registration_tools", None, "GET", "/admin/deploy-requests", "read"
    ),
    "tessera_enroll_person": McpToolDecl(
        "person_enrollment_tool", None, "POST", "/people", "owner"
    ),
    "tessera_experiment_results": McpToolDecl(
        "default",
        "results:read",
        "GET",
        "/projects/{project_id}/agent-results/experiments/{experiment_id}",
        "read",
    ),
    "tessera_export_notebook": McpToolDecl(
        "default", "notebook:read", "GET", "/projects/{project_id}/agent-notebook/export", "read"
    ),
    "tessera_generated_output_metadata": McpToolDecl(
        "default", "context:read", "GET", "/generated-outputs/{output_id}/metadata", "read"
    ),
    "tessera_get_approval_delegation": McpToolDecl(
        "campaign", "campaign:read", "GET", "/approval-delegations/{delegation_id}", "read"
    ),  # also reads its decisions
    "tessera_get_campaign": McpToolDecl(
        "campaign", "campaign:read", "GET", "/campaigns/{campaign_id}", "read"
    ),
    "tessera_get_campaign_receipt": McpToolDecl(
        "campaign", "campaign:read", "GET", "/campaigns/{campaign_id}/receipt", "read"
    ),
    "tessera_expand_campaign_wave": McpToolDecl(
        "campaign",
        "campaign:submit",
        "POST",
        "/projects/{project_id}/campaign-waves/expand",
        "read",
    ),  # dry run, stores nothing
    "tessera_get_provider_trust": McpToolDecl(
        "provider_trust_tools", "provider_trust:read", "GET", "/admin/provider-trust", "read"
    ),
    "tessera_get_snapshot": McpToolDecl(
        "campaign",
        "snapshot:read",
        "GET",
        "/projects/{project_id}/agent-snapshots/{snapshot_id}",
        "read",
    ),
    "tessera_get_snapshot_license_labels": McpToolDecl(
        "campaign",
        "snapshot:read",
        "GET",
        "/projects/{project_id}/snapshots/{snapshot_id}/license-labels",
        "read",
    ),
    "tessera_heavy_local_audit": McpToolDecl(
        "campaign",
        "campaign:read",
        "GET",
        "/projects/{project_id}/campaign-stuck/heavy-local-audit",
        "read",
    ),
    "tessera_issue_reasoning_grant": McpToolDecl(
        "reasoning_grant_tool",
        None,
        "POST",
        "/projects/{project_id}/agent-authority-grants",
        "owner",
    ),
    "tessera_limit_campaign_concurrency": McpToolDecl(
        "campaign",
        "campaign:cancel",
        "POST",
        "/campaigns/{campaign_id}/concurrency-limit",
        "propose",
    ),  # ADR 0254/0281: lower; a person raises limits (an agent's raise is refused)
    "tessera_list_approval_delegations": McpToolDecl(
        "campaign", "campaign:read", "GET", "/projects/{project_id}/approval-delegations", "read"
    ),
    "tessera_list_authority_requests": McpToolDecl(
        "default",
        "authority:request",
        "GET",
        "/projects/{project_id}/agent-authority-requests",
        "read",
    ),
    "tessera_list_campaigns": McpToolDecl(
        "campaign", "campaign:read", "GET", "/projects/{project_id}/campaigns", "read"
    ),
    "tessera_list_contexts": McpToolDecl(
        "default", "context:read", "GET", "/projects/{project_id}/agent-contexts", "read"
    ),
    "tessera_list_pending_submissions": McpToolDecl(
        "campaign", "campaign:read", "GET", "/projects/{project_id}/submission-approvals", "read"
    ),
    "tessera_list_people": McpToolDecl(
        "person_enrollment_tool", None, "GET", "/people", "owner"
    ),  # owner credential only, though a read
    "tessera_list_proposals": McpToolDecl(
        "default", "proposal:read", "GET", "/projects/{project_id}/agent-proposals", "read"
    ),
    "tessera_list_providers": McpToolDecl(
        "provider_registration_tools", None, "GET", "/admin/campaign-providers", "read"
    ),
    "tessera_list_research_proposals": McpToolDecl(
        "default", "proposal:read", "GET", "/projects/{project_id}/agent-workflow-proposals", "read"
    ),
    "tessera_list_review_findings": McpToolDecl(
        "review_tools", "review:read", "GET", "/projects/{project_id}/review-findings", "read"
    ),
    "tessera_list_review_jobs": McpToolDecl(
        "review_tools", "review:read", "GET", "/projects/{project_id}/review-jobs", "read"
    ),
    "tessera_list_salad_gpu_classes": McpToolDecl(
        "provider_trust_tools",
        "provider_trust:read",
        "GET",
        "/admin/campaign-providers/salad-gpu-classes",
        "read",
    ),
    "tessera_list_snapshots": McpToolDecl(
        "campaign", "snapshot:read", "GET", "/projects/{project_id}/agent-snapshots", "read"
    ),
    "tessera_list_stuck_campaigns": McpToolDecl(
        "campaign", "campaign:read", "GET", "/projects/{project_id}/campaign-stuck", "propose"
    ),  # scan=True records a detection (POST scan)
    "tessera_model_spend": McpToolDecl(
        "model_spend_tools", "model_spend:read", "GET", "/model-spend", "read"
    ),
    "tessera_notebook": McpToolDecl(
        "default", "notebook:read", "GET", "/projects/{project_id}/agent-notebook", "read"
    ),
    "tessera_pause_agent_loop": McpToolDecl(
        "agent_loop", None, "POST", "/projects/{project_id}/agent-loop/pause", "propose"
    ),  # pause-only, needs loop:pause at the API; not gated at registration
    "tessera_pause_campaign": McpToolDecl(
        "campaign", "campaign:cancel", "POST", "/campaigns/{campaign_id}/pause", "propose"
    ),
    "tessera_prepare_stage_retry": McpToolDecl(
        "campaign", "campaign:read", "GET", "/campaigns/{campaign_id}/outputs", "read"
    ),  # builds a retry spec locally; also reads the campaign
    "tessera_program_results": McpToolDecl(
        "default",
        "results:read",
        "GET",
        "/projects/{project_id}/agent-results/studies/{study_id}",
        "read",
    ),
    "tessera_project_spend": McpToolDecl(
        "campaign", "budget:read", "GET", "/projects/{project_id}/agent-spend", "read"
    ),
    "tessera_propose_research": McpToolDecl(
        "default",
        "proposal:create",
        "POST",
        "/projects/{project_id}/agent-workflow-proposals",
        "propose",
    ),
    "tessera_propose_task_plan": McpToolDecl(
        "default", "proposal:create", "POST", "/projects/{project_id}/agent-proposals", "propose"
    ),
    "tessera_read_context": McpToolDecl(
        "default", "context:read", "GET", "/agent-contexts/{context_id}", "read"
    ),
    "tessera_read_generated_output": McpToolDecl(
        "default", "context:read", "GET", "/generated-outputs/{output_id}", "read"
    ),
    "tessera_read_proposal": McpToolDecl(
        "default", "proposal:read", "GET", "/agent-proposals/{proposal_id}", "read"
    ),
    "tessera_read_research_proposal": McpToolDecl(
        "default", "proposal:read", "GET", "/agent-research-proposals/{proposal_id}", "read"
    ),
    "tessera_read_review_finding": McpToolDecl(
        "review_tools", "review:read", "GET", "/review-findings/{finding_id}", "read"
    ),
    "tessera_read_review_job": McpToolDecl(
        "review_tools", "review:read", "GET", "/review-jobs/{job_id}", "read"
    ),
    "tessera_read_submission": McpToolDecl(
        "campaign", "campaign:read", "GET", "/submission-approvals/{approval_id}", "read"
    ),
    "tessera_record_gate_decision": McpToolDecl(
        "approval_tool", None, "POST", "/campaigns/{campaign_id}/gate-decision", "owner"
    ),
    "tessera_record_observation": McpToolDecl(
        "default",
        "observation:create",
        "POST",
        "/projects/{project_id}/agent-observations",
        "propose",
    ),
    "tessera_reduce_campaign_budget": McpToolDecl(
        "campaign",
        "campaign:cancel",
        "POST",
        "/campaigns/{campaign_id}/budget-reduction",
        "propose",
    ),  # reduce-only
    "tessera_register_generated_output": McpToolDecl(
        "default",
        "provenance:append",
        "POST",
        "/projects/{project_id}/generated-outputs",
        "propose",
    ),  # harness also requires context:read
    "tessera_register_provider": McpToolDecl(
        "provider_registration_tools", None, "POST", "/admin/campaign-providers", "owner"
    ),
    "tessera_render_campaign_spec": McpToolDecl(
        "campaign",
        "campaign:submit",
        "POST",
        "/projects/{project_id}/campaign-specs/validate",
        "read",
    ),  # renders locally, then a dry-run validate
    "tessera_renew_person": McpToolDecl(
        "person_enrollment_tool", None, "POST", "/people/{principal_id}/renew", "owner"
    ),
    "tessera_request_authority": McpToolDecl(
        "default",
        "authority:request",
        "POST",
        "/projects/{project_id}/agent-authority-requests",
        "propose",
    ),
    "tessera_request_review": McpToolDecl(
        "default",
        "review:request",
        "POST",
        "/projects/{project_id}/agent-review-requests",
        "propose",
    ),
    "tessera_rerun_campaign": McpToolDecl(
        "campaign", "campaign:submit", "POST", "/campaigns/{campaign_id}/rerun", "propose"
    ),
    "tessera_resolve_model_spend_reservation": McpToolDecl(
        "model_spend_resolve_tool",
        None,
        "POST",
        "/model-spend/reservations/{call_id}/resolution",
        "owner",
    ),
    "tessera_resolve_review_finding": McpToolDecl(
        "review_decision_tool", None, "POST", "/review-findings/{finding_id}/resolve", "owner"
    ),
    "tessera_resume_campaign": McpToolDecl(
        "campaign", "campaign:cancel", "POST", "/campaigns/{campaign_id}/resume", "propose"
    ),  # undoes a pause; scope is campaign:cancel
    "tessera_revoke_campaign_release": McpToolDecl(
        "campaign",
        "campaign:cancel",
        "POST",
        "/campaigns/{campaign_id}/releases/{release_id}/revoke",
        "propose",
    ),  # reduces authority
    "tessera_status": McpToolDecl("default", None, "GET", "/external-agent/status", "read"),
    "tessera_steer_campaign_placement": McpToolDecl(
        "campaign",
        "campaign:cancel",
        "POST",
        "/campaigns/{campaign_id}/placement-steering",
        "propose",
    ),  # filters candidates only
    "tessera_storage_retention_apply": McpToolDecl(
        "storage_retention", "retention:apply", "POST", "/storage-retention/apply", "propose"
    ),  # an agent scope reaches it today, so not owner; deletes only under the operator's
    # policy and is never loop-callable
    "tessera_storage_retention_plan": McpToolDecl(
        "storage_retention", "retention:read", "POST", "/storage-retention/plan", "propose"
    ),  # dry run that records a plan receipt
    "tessera_storage_retention_status": McpToolDecl(
        "storage_retention", "retention:read", "GET", "/storage-retention/status", "read"
    ),
    "tessera_submit_campaign": McpToolDecl(
        "campaign", "campaign:submit", "POST", "/projects/{project_id}/campaigns", "propose"
    ),
    "tessera_submit_campaign_wave": McpToolDecl(
        "campaign", "campaign:submit", "POST", "/projects/{project_id}/campaign-waves", "propose"
    ),  # ordinary submissions in one transaction; not loop-callable (see LOOP_CALLABLE_TOOLS)
    "tessera_submit_cleared_campaign": McpToolDecl(
        "campaign",
        "campaign:submit_cleared",
        "POST",
        "/submission-approvals/{approval_id}/submit",
        "propose",
    ),  # consumes a person's recorded approval
    "tessera_submit_code_review": McpToolDecl(
        "review_tools", "review:submit", "POST", "/projects/{project_id}/code-reviews", "propose"
    ),
    "tessera_submit_rendered_campaign": McpToolDecl(
        "campaign", "campaign:submit", "POST", "/projects/{project_id}/campaigns", "propose"
    ),
    "tessera_submit_review_job": McpToolDecl(
        "review_tools", "review:submit", "POST", "/projects/{project_id}/review-jobs", "propose"
    ),
    "tessera_validate_campaign_spec": McpToolDecl(
        "campaign",
        "campaign:submit",
        "POST",
        "/projects/{project_id}/campaign-specs/validate",
        "read",
    ),  # dry run, stores nothing
    # Research modules, experiments, the attempt ledger, gate reads and research data (ADRs
    # 0192, 0194, 0199, 0341), declared at the merge from the research tool manifest
    # (``tessera_mcp.tool_manifest``): each tool's scope is the one its registration already
    # checks, and its permission is its route's in the route access table. Installed module
    # tool sets declare their own tools (``module_plugins.installed_mcp_declarations``). The
    # licence revoke tool is an owner switch (``--licence-policy-revoke-tool``) run with the
    # owner's credential.
    "tessera_attempt_budget": McpToolDecl(
        "experiment_tools",
        "experiments:read",
        "GET",
        "/attempt-programs/{program_id}/budget",
        "read",
    ),
    "tessera_attempt_enroll_propose": McpToolDecl(
        "experiment_tools",
        "experiments:propose",
        "POST",
        "/attempt-programs/{program_id}/enrollment-proposals",
        "propose",
    ),
    "tessera_attempt_enrollment_proposal_get": McpToolDecl(
        "experiment_tools",
        "experiments:read",
        "GET",
        "/attempt-programs/{program_id}/enrollment-proposals/{proposal_id}",
        "read",
    ),
    "tessera_attempt_enrollment_proposals_list": McpToolDecl(
        "experiment_tools",
        "experiments:read",
        "GET",
        "/attempt-programs/{program_id}/enrollment-proposals",
        "read",
    ),
    "tessera_attempt_program_status": McpToolDecl(
        "experiment_tools", "experiments:read", "GET", "/attempt-programs/{program_id}", "read"
    ),
    "tessera_attempt_programs_list": McpToolDecl(
        "experiment_tools", "experiments:read", "GET", "/attempt-programs", "read"
    ),
    "tessera_attempt_score_compute": McpToolDecl(
        "experiment_tools",
        "experiments:read",
        "POST",
        "/attempt-programs/{program_id}/scores/compute",
        "read",
    ),
    "tessera_attempt_score_computes_list": McpToolDecl(
        "experiment_tools",
        "experiments:read",
        "GET",
        "/attempt-programs/{program_id}/score-computes",
        "read",
    ),
    "tessera_attempt_score_propose": McpToolDecl(
        "experiment_tools",
        "experiments:propose",
        "POST",
        "/attempt-programs/{program_id}/scores",
        "propose",
    ),
    "tessera_attempt_score_status": McpToolDecl(
        "experiment_tools",
        "experiments:read",
        "GET",
        "/attempt-programs/{program_id}/scores/{score_id}",
        "read",
    ),
    "tessera_attempt_scores_list": McpToolDecl(
        "experiment_tools",
        "experiments:read",
        "GET",
        "/attempt-programs/{program_id}/scores",
        "read",
    ),
    "tessera_attempt_split_binding": McpToolDecl(
        "experiment_tools",
        "experiments:read",
        "GET",
        "/gate-evidence/experiment-attempts/{attempt_id}/split-binding",
        "read",
    ),
    "tessera_attempt_status": McpToolDecl(
        "experiment_tools",
        "experiments:read",
        "GET",
        "/attempt-programs/{program_id}/attempts/{entry_id}",
        "read",
    ),
    "tessera_attempts_list": McpToolDecl(
        "experiment_tools",
        "experiments:read",
        "GET",
        "/attempt-programs/{program_id}/attempts",
        "read",
    ),
    "tessera_data_availability_check": McpToolDecl(
        "data_tools", "data:read", "POST", "/data/availability-check", "read"
    ),
    "tessera_data_connectors": McpToolDecl(
        "data_tools", "data:read", "GET", "/data/connectors", "read"
    ),
    "tessera_data_cut_availability": McpToolDecl(
        "data_tools", "data:read", "GET", "/data/cuts/{request_id}/availability", "read"
    ),
    "tessera_data_cut_export": McpToolDecl(
        "data_tools", "data:read", "GET", "/data/cuts/{request_id}/export", "read"
    ),
    "tessera_data_journal": McpToolDecl(
        "data_tools", "data:read", "GET", "/data/journal/{connector_id}", "read"
    ),
    "tessera_data_licence_policies": McpToolDecl(
        "data_tools", "data:read", "GET", "/data/licence-policies", "read"
    ),
    "tessera_data_licence_policy": McpToolDecl(
        "data_tools", "data:read", "GET", "/data/licence-policies/{policy_id}", "read"
    ),
    "tessera_data_propose_cut": McpToolDecl(
        "data_tools", "data:propose", "POST", "/data/cuts", "propose"
    ),
    "tessera_data_propose_fold_cuts": McpToolDecl(
        "data_tools", "data:propose", "POST", "/data/fold-cuts", "propose"
    ),
    "tessera_data_plan_fold_cuts": McpToolDecl(
        "data_tools", "data:read", "POST", "/data/fold-cuts/plan", "read"
    ),
    "tessera_data_fold_cuts": McpToolDecl(
        "data_tools", "data:read", "GET", "/data/fold-cuts/{plan_digest}", "read"
    ),
    "tessera_data_sealed_windows": McpToolDecl(
        "data_tools", "data:read", "GET", "/data/sealed-windows", "read"
    ),
    "tessera_data_propose_ingest": McpToolDecl(
        "data_tools", "data:propose", "POST", "/data/ingests", "propose"
    ),
    "tessera_data_propose_licence_policy": McpToolDecl(
        "data_tools", "data:propose", "POST", "/data/licence-policies", "propose"
    ),
    "tessera_data_request": McpToolDecl(
        "data_tools", "data:read", "GET", "/data/requests/{request_id}", "read"
    ),
    "tessera_data_requests": McpToolDecl(
        "data_tools", "data:read", "GET", "/data/requests", "read"
    ),
    "tessera_data_snapshot_availability": McpToolDecl(
        "data_tools", "data:read", "GET", "/data/snapshots/{snapshot_id}/availability", "read"
    ),
    "tessera_data_storage": McpToolDecl("data_tools", "data:read", "GET", "/data/storage", "read"),
    "tessera_data_verify_log": McpToolDecl(
        "data_tools", "data:read", "GET", "/data/logs/{connector_id}/verify", "read"
    ),
    "tessera_data_withdraw": McpToolDecl(
        "data_tools", "data:propose", "POST", "/data/requests/{request_id}/withdraw", "propose"
    ),
    "tessera_data_withdraw_licence_policy": McpToolDecl(
        "data_tools",
        "data:propose",
        "POST",
        "/data/licence-policies/{policy_id}/withdraw",
        "propose",
    ),
    "tessera_experiment_binding_check": McpToolDecl(
        "experiment_tools",
        "experiments:read",
        "POST",
        "/experiment-definitions/bindings/check",
        "read",
    ),
    "tessera_experiment_delegated_decision": McpToolDecl(
        "experiment_tools",
        "experiments:decide_delegated",
        "POST",
        "/experiments/versions/{version_id}/delegated-decision",
        "decide_delegated",
    ),
    "tessera_experiment_judge": McpToolDecl(
        "experiment_tools",
        "experiments:read",
        "POST",
        "/experiments/{experiment_id}/judge",
        "read",
    ),
    "tessera_experiment_lock_commit": McpToolDecl(
        "experiment_tools",
        "experiments:propose",
        "POST",
        "/experiments/versions/{version_id}/lock-commit",
        "propose",
    ),
    "tessera_experiment_lock_preview": McpToolDecl(
        "experiment_tools",
        "experiments:read",
        "GET",
        "/experiments/versions/{version_id}/lock-preview",
        "read",
    ),
    "tessera_experiment_propose": McpToolDecl(
        "experiment_tools", "experiments:propose", "POST", "/experiments", "propose"
    ),
    "tessera_experiment_propose_version": McpToolDecl(
        "experiment_tools",
        "experiments:propose",
        "POST",
        "/experiments/{experiment_id}/versions",
        "propose",
    ),
    "tessera_experiment_schema": McpToolDecl(
        "experiment_tools", "experiments:read", "GET", "/experiment-schema", "read"
    ),
    "tessera_experiment_status": McpToolDecl(
        "experiment_tools", "experiments:read", "GET", "/experiments/{experiment_id}", "read"
    ),
    "tessera_experiment_validate": McpToolDecl(
        "experiment_tools", "experiments:read", "POST", "/experiments/validate", "read"
    ),
    "tessera_experiment_version_get": McpToolDecl(
        "experiment_tools", "experiments:read", "GET", "/experiments/versions/{version_id}", "read"
    ),
    "tessera_experiment_version_withdraw": McpToolDecl(
        "experiment_tools",
        "experiments:propose",
        "POST",
        "/experiments/versions/{version_id}/withdraw",
        "propose",
    ),
    "tessera_experiments_list": McpToolDecl(
        "experiment_tools", "experiments:read", "GET", "/experiments", "read"
    ),
    "tessera_module_delegated_decision": McpToolDecl(
        "module_tools",
        "modules:decide_delegated",
        "POST",
        "/modules/proposals/{proposal_id}/delegated-decision",
        "decide_delegated",
    ),
    "tessera_module_proposal_get": McpToolDecl(
        "module_tools", "modules:read", "GET", "/modules/proposals/{proposal_id}", "read"
    ),
    "tessera_module_proposal_withdraw": McpToolDecl(
        "module_tools",
        "modules:propose",
        "POST",
        "/modules/proposals/{proposal_id}/withdraw",
        "propose",
    ),
    "tessera_module_proposals_list": McpToolDecl(
        "module_tools", "modules:read", "GET", "/modules/proposals", "read"
    ),
    "tessera_module_propose_configure": McpToolDecl(
        "module_tools", "modules:propose", "POST", "/modules/{module_id}/configure", "propose"
    ),
    "tessera_module_propose_disable": McpToolDecl(
        "module_tools", "modules:propose", "POST", "/modules/{module_id}/disable", "propose"
    ),
    "tessera_module_propose_enable": McpToolDecl(
        "module_tools", "modules:propose", "POST", "/modules/{module_id}/enable", "propose"
    ),
    "tessera_module_status": McpToolDecl(
        "module_tools", "modules:read", "GET", "/modules/{module_id}", "read"
    ),
    "tessera_modules_list": McpToolDecl("module_tools", "modules:read", "GET", "/modules", "read"),
    # Durable memory, context search and structured questions, for the credential that hosts an
    # agent. The owner's own controls (owner-edit, pin, delete, decide) have no tool here.
    "memory_search": McpToolDecl(
        "memory_tools", "loop:pause", "GET", "/projects/{project_id}/memory-records", "read"
    ),
    "memory_read": McpToolDecl(
        "memory_tools",
        "loop:pause",
        "GET",
        "/projects/{project_id}/memory-records/{memory_id}",
        "read",
    ),
    "memory_write": McpToolDecl(
        "memory_tools", "loop:pause", "POST", "/projects/{project_id}/memory-records", "propose"
    ),
    "memory_archive": McpToolDecl(
        "memory_tools",
        "loop:pause",
        "POST",
        "/projects/{project_id}/memory-records/{memory_id}/archive",
        "propose",
    ),
    "context_search": McpToolDecl(
        "memory_tools", "loop:pause", "GET", "/projects/{project_id}/context-search", "read"
    ),
    "request_decision": McpToolDecl(
        "memory_tools",
        "loop:pause",
        "POST",
        "/projects/{project_id}/owner-decision-requests",
        "propose",
    ),
    "tessera_plan_seals": McpToolDecl(
        "experiment_tools", "experiments:read", "GET", "/projects/{project_id}/plan-seals", "read"
    ),
    "tessera_revoke_licence_policy": McpToolDecl(
        "licence_policy_revoke_tool",
        None,
        "POST",
        "/data/licence-policies/{policy_id}/revoke",
        "owner",
    ),
    "tessera_split_lock": McpToolDecl(
        "experiment_tools",
        "experiments:read",
        "GET",
        "/gate-evidence/split-locks/{lock_id}",
        "read",
    ),
}
