import type { Ledger } from '../../api/types';
import { UserError } from '../../core/errors';
import { isIdentifier, isRecord } from '../../core/format';
import { picked, type FieldSpec, type FormValues, type Option } from '../../ui/form';

export const EXPORT_LIMIT = 4 * 1024 * 1024;

export function jsonObject(text: string | undefined, name: string): Record<string, unknown> {
  let value: unknown;
  try { value = JSON.parse(text ?? ''); } catch { throw new UserError(`${name} must be a JSON object.`); }
  if (!isRecord(value)) throw new UserError(`${name} must be a JSON object.`);
  return value;
}
export const optional = (text: string | undefined): string | null => (text ?? '').trim() || null;

const KINDS = ['baseline', 'intervention'] as const;
export function designFields(design: Ledger | null): FieldSpec[] {
  const large = (name: string, label: string): FieldSpec => ({ name, label, kind: 'multiline', required: true, maxLength: 4000, initial: design?.[name] ?? '' });
  return [large('goal', 'Goal'), large('success_criterion', 'Success criterion'), large('protocol', 'Protocol'),
    ...KINDS.flatMap((kind): FieldSpec[] => {
      const variant = design?.variants?.find((item: Ledger) => item.kind === kind);
      const title = kind === 'baseline' ? 'Baseline' : 'Intervention';
      return [
        { name: `${kind}_name`, label: `${title} name`, kind: 'text', required: true, maxLength: 200, initial: variant?.name ?? '' },
        { name: `${kind}_method_digest`, label: `${title} method digest`, kind: 'text', required: true, digest: true, initial: variant?.method_digest ?? '' },
        { name: `${kind}_input_digest`, label: `${title} input digest`, kind: 'text', required: true, digest: true, initial: variant?.input_digest ?? '' },
        { name: `${kind}_metadata`, label: `${title} metadata JSON`, kind: 'multiline', required: true, initial: JSON.stringify(variant?.metadata ?? {}) },
        { name: `${kind}_task_id`, label: `${title} approved task ID (optional)`, kind: 'text', maxLength: 200, initial: variant?.execution_task_id ?? '' },
        { name: `${kind}_plan_digest`, label: `${title} matching plan digest`, kind: 'text', digest: true, initial: variant?.execution_plan_digest ?? '' },
      ];
    })];
}
export function buildDesignBody(values: FormValues, expectedRevision: number | null): Record<string, unknown> {
  const variants = KINDS.map(kind => {
    const metadata = jsonObject(values[`${kind}_metadata`], `${kind} metadata`);
    const taskId = optional(values[`${kind}_task_id`]); const planDigest = optional(values[`${kind}_plan_digest`]);
    if ((taskId === null) !== (planDigest === null)) throw new UserError(`${kind} execution task and immutable plan digest must be supplied together.`);
    return { kind, name: values[`${kind}_name`], method_digest: values[`${kind}_method_digest`], input_digest: values[`${kind}_input_digest`],
      metadata, execution_task_id: taskId, execution_plan_digest: planDigest };
  });
  return { ...(expectedRevision === null ? {} : { expected_revision: expectedRevision }),
    goal: values.goal, success_criterion: values.success_criterion, protocol: values.protocol, variants };
}
export function buildAdmissionBody(variant: Ledger, designRevision: number, values: FormValues) {
  return { expected_variant_revision: variant.revision, expected_design_revision: designRevision, grant_id: (values.grant_id ?? '').trim() };
}
export function buildDispatchBody(attempt: Ledger, values: FormValues) {
  return { expected_revision: attempt.revision, target_digest: (values.target_digest ?? '').trim(), profile_version: 'development-minikube-opencode-v1' };
}
export function buildOutcomeBody(attempt: Ledger, values: FormValues) {
  const reason = optional(values.reason);
  if (values.outcome !== 'succeeded' && !reason) throw new UserError('Unknown, failed, and cancelled outcomes require a reason.');
  return { expected_revision: attempt.revision, outcome: values.outcome, reason };
}
export function buildMeasurementBody(attempt: Ledger, values: FormValues) {
  return { expected_revision: attempt.revision, name: values.name, value: jsonObject(values.value, 'Measurement value'), artifact_id: optional(values.artifact_id) };
}
export function buildArtifactLinkBody(attempt: Ledger, values: FormValues) {
  const ids = (values.artifact_ids ?? '').split(/[\s,]+/).filter(Boolean);
  if (!ids.length || ids.some(id => !isIdentifier(id)) || new Set(ids).size !== ids.length) throw new UserError('Provide one or more unique artifact IDs.');
  return { expected_revision: attempt.revision, artifact_ids: ids };
}

/** Evidence is chosen from records already linked to an attempt; the key is `attempt:kind:id`. */
export function evidenceOptions(ledger: Ledger): Option[] {
  return [...ledger.attempts, ...ledger.admitted_attempts].flatMap((attempt: Ledger) => [
    ...ledger.artifact_links.filter((item: Ledger) => item.attempt_id === attempt.id)
      .map((item: Ledger) => ({ value: `${attempt.id}:artifact:${item.artifact_id}`, label: `Attempt ${attempt.id} · artifact ${item.artifact_id}` })),
    ...ledger.measurements.filter((item: Ledger) => item.attempt_id === attempt.id)
      .map((item: Ledger) => ({ value: `${attempt.id}:measurement:${item.id}`, label: `Attempt ${attempt.id} · measurement ${item.id}: ${item.name}` })),
  ]);
}
export const evidenceKeys = (conclusion: Ledger | null): string => (conclusion?.evidence ?? [])
  .map((item: Ledger) => (item.artifact_id ? `${item.attempt_id}:artifact:${item.artifact_id}` : `${item.attempt_id}:measurement:${item.measurement_id}`)).join('\n');
export function buildConclusionBody(ledger: Ledger, conclusion: Ledger | null, values: FormValues) {
  const citations = new Map<string, { attempt_id: string; artifact_ids: string[]; measurement_ids: string[] }>();
  for (const key of picked(values, 'evidence')) {
    const [attempt = '', kind, id = ''] = key.split(':');
    const citation = citations.get(attempt) ?? { attempt_id: attempt, artifact_ids: [], measurement_ids: [] };
    (kind === 'artifact' ? citation.artifact_ids : citation.measurement_ids).push(id);
    citations.set(attempt, citation);
  }
  if (!citations.size) throw new UserError('Select linked artifact or measurement evidence for the conclusion.');
  return { statement: values.statement, evidence: [...citations.values()],
    design_revision: conclusion?.design_revision ?? ledger.experiment.current_design_revision,
    ...(conclusion ? { expected_revision: conclusion.revision } : {}) };
}
export function buildAmendmentBody(conclusion: Ledger, values: FormValues) {
  return { expected_revision: conclusion.lineage_revision, expected_design_revision: conclusion.design_revision, relation: values.relation, reason: values.reason };
}

/** Serialize an export after checking it is the selected record and within the size cap. */
export function exportBytes(value: unknown, matches: boolean, what: string): Uint8Array {
  if (!isRecord(value) || !matches) throw new UserError(`Control plane did not return the selected ${what}.`);
  const bytes = new TextEncoder().encode(`${JSON.stringify(value)}\n`);
  if (bytes.byteLength > EXPORT_LIMIT) throw new UserError(`The ${what} exceeds the byte limit.`);
  return bytes;
}
