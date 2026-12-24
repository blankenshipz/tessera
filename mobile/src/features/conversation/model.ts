import type { Ledger, Open } from '../../api/types';
import { UserError } from '../../core/errors';
import { isDigest, isIdentifier, isRevision, isText } from '../../core/format';

export const INTENTS = ['question', 'direction', 'status', 'evidence'].map(value => ({ value, label: value[0]!.toUpperCase() + value.slice(1) }));
export const COORDINATOR_MODES = ['Discuss', 'Draft experiment', 'Explain status', 'Review results'] as const;
export type CoordinatorMode = (typeof COORDINATOR_MODES)[number];
export interface ContextReference { kind: 'experiment' | 'task'; record_id: string; expected_revision: number }

export function toggleReference(selected: ContextReference[], reference: ContextReference): ContextReference[] {
  if (!isRevision(reference.expected_revision)) throw new UserError('This record has no usable revision. Refresh it first.');
  const rest = selected.filter(item => item.kind !== reference.kind || item.record_id !== reference.record_id);
  if (rest.length < selected.length) return rest;
  if (selected.length >= 16) throw new UserError('Select at most 16 current context records.');
  return [...selected, reference];
}

export function buildTurnBody(mode: CoordinatorMode, input: string, revision: number | null, context: ContextReference[]): Record<string, unknown> {
  const prompt = input.trim();
  if (!COORDINATOR_MODES.includes(mode) || !prompt) throw new UserError('Choose a composer mode and enter a message.');
  if (revision === null || !Number.isSafeInteger(revision) || revision < 0) throw new UserError('Refresh the coordinator workbench before requesting a turn.');
  if (mode === 'Explain status') {
    const [only] = context;
    if (context.length !== 1 || only?.kind !== 'experiment') throw new UserError('Explain status requires exactly one current experiment context.');
    return { expected_conversation_revision: revision, prompt, experiment_id: only.record_id, expected_design_revision: only.expected_revision };
  }
  return { expected_conversation_revision: revision, prompt: `[${mode}]\n${prompt}`, selected_context: context.map(reference => ({ ...reference })) };
}

/** The coordinator is usable only when every reported signal is healthy. */
export function consumerAvailable(status: Open | null): boolean {
  return !!status && status.provider_disabled === true && status.provider_enabled === false && status.availability === 'available' &&
    status.health === 'healthy' && status.freshness === 'fresh' && status.credential_status === 'active';
}

export function validCoordinatorDesign(design: Ledger): boolean {
  if (!design || !isText(design.goal) || !isText(design.success_criterion) || !isText(design.protocol) || !Array.isArray(design.variants) ||
      design.variants.length !== 2 || !['baseline', 'intervention'].every(kind => design.variants.some((variant: Ledger) => variant?.kind === kind))) return false;
  return design.variants.every((variant: Ledger) => isText(variant.name) && isDigest(variant.method_digest) && isDigest(variant.input_digest) &&
    variant.metadata && typeof variant.metadata === 'object' && !Array.isArray(variant.metadata) &&
    ((variant.execution_task_id === null && variant.execution_plan_digest === null) ||
      (isIdentifier(variant.execution_task_id) && isDigest(variant.execution_plan_digest))));
}

/** Proposals that claim any authority, or belong elsewhere, are not shown at all. */
export function safeProposal(proposal: Ledger, projectId: string): boolean {
  return proposal?.project_id === projectId && proposal.provider_disabled === true && proposal.authority_effect === 'none' &&
    proposal.execution_authorized === false && proposal.proposal_type === 'human_review_needed' && Array.isArray(proposal.status) &&
    (proposal.design === null || validCoordinatorDesign(proposal.design)) && (proposal.context_digest === undefined || isDigest(proposal.context_digest));
}

export type EntryKind = 'message' | 'proposal' | 'turn' | 'event';
export interface WorkbenchEntry { id: string; kind: EntryKind; at: string; record: Ledger }
export function mergeEntries(existing: WorkbenchEntry[], next: WorkbenchEntry[]): WorkbenchEntry[] {
  const byId = new Map([...existing, ...next].map(entry => [entry.id, entry]));
  return [...byId.values()].sort((left, right) => left.at.localeCompare(right.at) || left.id.localeCompare(right.id));
}
export function validHarnessBinding(binding: Open | null, requestedId: string, projectId: string, threadTaskId: unknown): boolean {
  return !!binding && binding.id === requestedId && binding.project_id === projectId && typeof binding.task_id === 'string' &&
    typeof binding.admitted_attempt_id === 'string' && isRevision(binding.attempt_revision) &&
    binding.adapter_profile === 'opencode-v1.18.30-context-only' && binding.provider_disabled === true &&
    (threadTaskId === null || threadTaskId === undefined || threadTaskId === binding.task_id);
}

const DELIVERY: Record<string, string> = {
  queued: 'Context queued for harness delivery',
  delivered: 'Context delivered to the harness worker — not an answer, execution, or acceptance',
  acknowledged: 'Context acknowledged by the harness — not an answer, execution, or acceptance',
  uncertain: 'Context delivery is uncertain — it will not be sent again automatically',
  failed: 'Context delivery failed',
  cancelled: 'Context delivery was cancelled in control — this does not terminate a harness session',
};
export const deliveryLabel = (state: unknown): string => DELIVERY[String(state)] ?? 'Context delivery state is unrecognized';

const EVENTS: Record<string, string> = {
  'project.created': 'Project created', 'task.created': 'Research plan drafted', 'task.approved': 'Plan approved by a human',
  'task.plan_revised': 'Plan revised; new review required',
};
export function eventLabel(event: Ledger): string {
  const state = event?.payload?.cancellation?.state;
  if (event.event_type === 'execution.grant_cancel_requested') return 'Cancellation requested — termination remains unresolved';
  if (event.event_type === 'execution.observation_reported' && state === 'confirmed_termination') return 'Cancellation termination confirmed — operational observation only';
  if (event.event_type === 'execution.observation_reported' && state === 'unresolved') return 'Cancellation unresolved or unknown — exposure retained';
  return EVENTS[event.event_type] ?? String(event.event_type);
}
