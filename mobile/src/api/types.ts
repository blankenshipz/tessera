/** Response shapes. Fields the UI reads are optional because servers may add or omit them;
 * anything else stays `unknown` and is narrowed where it is used. */
export interface Open { [key: string]: unknown }
export interface PageArg { offset?: number; limit?: number }

export interface Identity extends Open {
  principal_id?: string; org_id?: string; role?: string; kind?: string | null;
  project_id?: string | null; expires_at?: string | null; credential_id?: string;
}
export interface Recovery extends Open { recovery_hold?: boolean; state?: string }
export interface Project extends Open { id: string; name?: string; modules?: string[] }
export type InvolvementLevel = 'hands_on' | 'escalation' | 'autonomous';
export interface CreateProject { name: string; modules?: string[]; involvement_level?: InvolvementLevel }
export interface Task extends Open {
  id: string; title?: string; status?: string; revision?: number; plan_digest?: string; project_id?: string;
}
export interface ExecutionSpec extends Open {
  argv?: string[]; input_snapshot_digest?: string; pinned_skill_digests?: string[]; output_paths?: string[];
  profile?: string; network_enabled?: boolean; max_output_bytes?: number;
  docker?: Open | null; sandbox?: Open | null; egress?: Open | null; public_fetch?: Open | null; build?: Open | null;
  max_scratch_bytes?: number | null;
}
export interface Plan extends Open {
  task_id?: string; project_id?: string; plan_digest?: string; revision?: number; title?: string; purpose?: string;
  budget_cents?: number; max_duration_seconds?: number; execution_spec?: ExecutionSpec | null;
}
export interface Decision extends Open {
  id: string; project_id?: string; kind?: string; revision?: number; scope?: Open; reviewer_principal_id?: string;
  expires_at?: string; task_id?: string | null; expected_task_revision?: number | null;
}
export interface RemoteExecution extends Open {
  id: string; revision?: number; proposal_digest?: string; state?: string; desired?: string; cancellation?: string;
  provider_status?: string; go_no_go?: string; cost_cents?: number | null; proposal?: { selection?: { target?: string } };
}
export interface CampaignSummary extends Open {
  id: string; status?: string; budget_cap_cents?: number; held_cents?: number; settled_cents?: number;
  created_at?: string; stop_reason?: string | null; waiting?: unknown;
}
/** A page of a project's campaigns, newest first, before any record in it is checked. */
export interface RecentCampaigns extends Open { campaigns?: unknown[] }
export interface CampaignStage extends Open {
  stage_key?: string; status?: string; provider_id?: string; attempts_used?: number; updated_at?: string;
}
export interface CampaignAttempt extends Open {
  stage_key?: string; attempt?: number; status?: string; failure_class?: string | null; settled_cents?: number | null;
  exit_code?: number | null; failure_detail?: unknown; provider_id?: string;
}
export interface Campaign extends CampaignSummary {
  project_id?: string; revision?: number; spec_digest?: string; submitted_by_principal_id?: string;
  spec?: { name?: string; metadata?: { wave_label?: unknown }; stages?: { key?: string; provider?: string }[] } & Open;
  stages?: CampaignStage[]; attempts?: CampaignAttempt[];
  approval?: { id?: string; expires_at?: string } | null;
  pending_human_approval?: { kind?: string; stage_key?: string; awaiting?: string }[];
  infra_retry_policy?: unknown;
}
export interface DigestStage extends Open {
  stage_key?: string; status?: string; final_metrics?: Record<string, unknown>; metrics_truncated?: boolean;
  failure_origin?: string | null; failure_class?: string | null; attempt_count?: number; output_count?: number; cost_cents?: number;
}
export interface ResultsDigest extends Open {
  campaign_id?: string; status?: string; total_cost_cents?: number; held_cents?: number; failure_origin?: string | null;
  source?: string; receipt_digest?: string; stages?: DigestStage[]; name?: string; arm?: string; seed?: unknown; error?: string;
}
export interface WaveDigest extends Open {
  wave_label?: string; campaigns?: ResultsDigest[]; campaign_count?: number; status_counts?: Record<string, unknown>;
  finished?: boolean; truncated?: boolean; total_cost_cents?: number; held_cents?: number; budget_cap_cents?: number;
}
export interface DelegationTerms extends Open {
  budget_ceiling_cents?: number; per_run_cap_cents?: number; allowed_providers?: string[]; max_approvals?: number;
  program_id?: string; review_rule?: unknown;
}
export interface Delegation extends Open {
  id: string; state?: string; status?: string; terms?: DelegationTerms; expires_at?: string;
  created_by_principal_id?: string; terms_digest?: string; revision?: number;
}
export interface PendingCampaign extends Open {
  campaign_id?: string; spec_digest?: string; revision?: number; budget_cap_cents?: number; submitted_at?: string;
  is_rerun?: boolean; route?: string;
}
export interface UnattendedAuthority extends Open {
  project_id?: string; as_of?: string; approver_healthy?: boolean; boundary?: string;
  may_run_unattended?: Open[]; requires_human?: Open[]; delegations?: Open[];
}
export type AgentMemoryPart = 'pinned' | 'unpinned' | 'archived';
/** What is kept of a list of memory records: no title, text or identifier. */
export interface AgentMemoryCounts {
  total: number; active: number; max_active: number | null; near_limit: boolean; by_kind: Record<string, number>; newest_at: string | null;
}
/** What is kept of a list of shared contexts. An entry that is not a context of the project is null. */
export interface AgentContextFacts {
  /** Where the next page starts, or null at the end of the list. Without it the end is not known. */
  next_offset?: number | null;
  contexts: ({ created_at: string | null; classification: 'public' | 'project' | null; artifact: boolean } | null)[];
}
export interface HostedAgent extends Open {
  agent: string; paused?: boolean; killed?: boolean; reported_at?: string; status?: Open | null; last_reply?: unknown;
  actions?: unknown[]; boundary?: string;
}
export interface AgentQuestion extends Open {
  question?: unknown; run_id?: string; question_id?: string; recorded_at?: string; options?: unknown[];
}
export interface AgentLogPage { entries?: AgentLogEntry[]; next_after?: number }
export interface AgentLogEntry extends Open {
  at?: unknown; run_id?: string; kind?: string; tool?: string; code?: string; harness_code?: string; line?: string;
}
export interface HealthAlert { code?: string; severity?: string }
export interface OperatorHealth extends Open {
  alerts: HealthAlert[]; projection_at?: string;
  backups?: Open & { scheduled?: Open & { disk_pressure?: Open } };
  disk_state?: Open & { thresholds?: Open; filesystems?: Open[] };
  credentials?: { items?: Open[] }; worker_enrollments?: { items?: Open[]; omitted_count?: number };
  workers?: Open; guardian?: Open; attempt_ledger?: Open & { open_campaign_ids?: string[] }; reconciliation?: Open;
  resource_budgets?: Open[]; operator_config?: Open & { stale_files?: string[] }; database?: Open;
}
export interface Thread extends Open { id: string; title?: string }
export interface Delivery extends Open {
  delivery_id?: string; state?: string; revision?: number; context_digest?: string; error_code?: string | null;
}
export interface Message extends Open {
  id?: string; intent?: string; body?: string; sender_principal_id?: string; sender_kind?: string; created_at?: string;
  delivery?: Delivery | null; delivery_legacy?: unknown;
}
export interface Artifact extends Open {
  id: string; project_id?: string; relative_path?: string; sha256?: string; size?: number; status?: string; classification?: string;
}
export interface Manifest extends Open {
  id: string; project_id?: string; manifest_digest?: string; status?: string; classification?: string; late?: unknown; artifacts?: Artifact[];
}
export interface ArtifactPreview extends Open {
  artifact_id?: string; relative_path?: string; sha256?: string; size?: number; preview_bytes?: number; truncated?: boolean;
  preview_base64?: string; status?: string; classification?: string;
}
export interface Worker extends Open { id: string }
export interface RemoteWorkflow extends Open {
  operation_id: string; project_id?: string; grant_id?: string; state?: string; operation_desired_state?: string;
  reconciliation_required?: boolean; reconciliation?: (Open & { termination_confirmed?: boolean }) | null;
}
export interface Grant extends Open { id?: string; project_id?: string; revision?: number; status?: string }
export interface RecoveryRecord extends Open { operation_id?: string; revision?: number; grant_revision?: number; state?: string }
export interface ResearchModule extends Open {
  module_id: string; module_version?: string; module_digest?: string; installed?: boolean; enabled?: boolean; active?: boolean;
  activation_problem?: string | null; broken?: string | null; state?: Open | null; required_check_status?: Record<string, unknown>;
}
/** A module chosen for a project. `enabled` false: chosen, but not enabled on the server. */
export interface ProjectModule extends Open {
  project_id: string; module_id: string; revision?: number; activated_at?: string; activated_by?: string | null;
  config_json?: string | null; installed?: boolean; enabled?: boolean;
}
export interface ProjectModuleRemoved extends Open { project_id: string; module_id: string; activated: boolean }

/** Third-party MCP connectors. Server names, tool descriptions, account labels, arguments and
 * errors come from outside services: they are untrusted text and never markup. */
export type McpEffectClass = 'read_only' | 'write_idempotent' | 'write_external' | 'destructive_or_financial';
export type McpPrincipalKind = 'service_account' | 'user_delegated';
export type McpGrantStatus = 'active' | 'revoked';
export type McpApprovalStatus = 'pending' | 'approved' | 'denied' | 'expired' | 'consumed';
export type McpCallOutcome = 'intent' | 'succeeded' | 'failed_definite' | 'outcome_unknown' | 'refused';
export interface McpTool extends Open {
  upstream_name?: string; exposed_name?: string; description?: unknown; effect_class?: McpEffectClass; approval_rule?: string;
  idempotency_mode?: string; enabled?: boolean; quarantined?: boolean;
}
export interface McpHandshake extends Open { ok?: boolean | null; at?: string; error?: unknown }
export interface McpConnector extends Open {
  connector_id: string; display_name?: string; slug?: string; kind?: 'catalog' | 'custom'; state?: string; state_reason?: string | null;
  revision?: number; endpoint_url?: string; auth_mode?: string; oauth_authorization_endpoint?: string | null;
  egress_destinations?: { host?: string; port?: number }[]; admission_digest?: string | null;
  last_handshake?: McpHandshake | null; last_used_at?: string | null; tools?: McpTool[];
}
/** A tool as the server declared it, before any Tessera policy. */
export interface McpDeclaredTool extends Open { name?: string; description?: unknown }
export interface McpSnapshot extends Open {
  snapshot_id: string; seq?: number; status?: string; captured_at?: string; reviewed_by?: string | null; reviewed_at?: string | null;
  upstream_catalog_sha256?: string; server_info?: unknown; protocol_version?: string; tools?: McpDeclaredTool[];
}
/** What a principal badge needs: a service account, or the one person a connection acts as. */
export interface McpPrincipal extends Open {
  principal_kind?: McpPrincipalKind; owner_principal_id?: string | null; owner_display_name?: string | null;
}
export interface McpConnection extends McpPrincipal {
  connection_id: string; connector_id?: string; state?: string; external_account_label?: string | null;
  granted_scopes?: string[]; secret_expires_at?: string | null;
}
export interface McpConnectionRevocation extends Open { upstream_revocation?: string }
export interface McpGrant extends Open {
  grant_id: string; project_id?: string; agent_principal_id?: string; connection_id?: string; connector_id?: string;
  /** A grant names either exact tools or one tool class. */
  tool_names?: string[] | null; tool_class?: string | null; max_effect_class?: McpEffectClass; allow_unattended?: boolean;
  max_calls_per_day?: number; delegating_user_id?: string | null; status?: McpGrantStatus; expires_at?: string;
}
/** Whose permissions an approval or a recorded call uses. */
export interface McpActingAs extends Open {
  connection_principal_kind?: McpPrincipalKind; owner_principal_id?: string | null; owner_display_name?: string | null;
  delegating_user_id?: string | null;
}
/** One exact call waiting for a person. Approving it is not evidence that the call ran. */
export interface McpToolApproval extends McpActingAs {
  approval_id: string; project_id?: string; run_id?: string; call_id?: string; agent_principal_id?: string;
  connector_id?: string; connector_name?: string; connection_id?: string; exposed_name?: string; effect_class?: McpEffectClass;
  /** Redacted by the control plane. The digest binds the decision to the unredacted arguments. */
  args_preview?: unknown; args_sha256?: string;
  /** Absent means not recorded, which is different from an empty list. */
  taint_labels?: string[]; required_approver_id?: string | null; status?: McpApprovalStatus; expires_at?: string;
}
/** One audit row per call, refusals included. */
export interface McpCall extends McpActingAs {
  call_id: string; project_id?: string; run_id?: string; acting_agent_id?: string; on_behalf_of_principal_id?: string | null;
  connector_id?: string; connection_id?: string; grant_id?: string | null; approval_id?: string | null;
  tool_name?: string; upstream_tool_name?: string; effect_class?: McpEffectClass; taint_labels?: string[]; args_sha256?: string;
  outcome?: McpCallOutcome; refusal_code?: string | null; started_at?: string; finished_at?: string | null;
}
export interface McpConnectionFilter extends PageArg { connectorId?: string | null }
export interface McpGrantFilter extends PageArg { connectionId?: string | null; status?: McpGrantStatus | null }
export interface McpApprovalFilter extends PageArg { status?: McpApprovalStatus }
export interface McpCallFilter extends PageArg {
  agentId?: string | null; personId?: string | null; connectorId?: string | null; outcome?: McpCallOutcome | null;
}

/** Experiment and study ledgers are nested, append-only documents. They are checked as a
 * whole (features/experiments/ledgerCheck.ts) before a screen reads them. */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
export type Ledger = any;

/** Absent and null both mean “not given”. */
export interface InboxQueryArg { kind?: string | null; includeSnoozed?: boolean; cursor?: string | null; limit?: number }
export interface InvolvementQueryArg { campaignId?: string | null; agent?: string | null }
