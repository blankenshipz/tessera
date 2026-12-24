import type { Ledger } from '../../api/types';
import { UserError } from '../../core/errors';
import { isDigest, isRecord } from '../../core/format';
import { picked, type FieldSpec, type FormValues, type Option } from '../../ui/form';
import { jsonObject, optional } from '../experiments/model';

const LISTS = ['variants', 'sources', 'findings', 'corrections', 'events'];
export function completeStudyLedger(ledger: Ledger, studyId: string, projectId: string): boolean {
  return isRecord(ledger) && ledger.completeness === 'complete_in_scope_study_ledger' && (ledger.study as Ledger)?.id === studyId &&
    (ledger.study as Ledger)?.project_id === projectId && LISTS.every(key => Array.isArray(ledger[key]) && (ledger[key] as unknown[]).length <= 1000);
}
/** Acceptance needs currently supported cited sources; a confirmatory study must also be
 * closed and fully accounted for. */
export function findingIsAcceptable(ledger: Ledger, finding: Ledger): boolean {
  return ['candidate', 'needs_review'].includes(finding.status) && finding.source_ids.length > 0 &&
    finding.source_ids.every((id: string) => ledger.sources.some((source: Ledger) => source.id === id && source.verdict === 'supported' && !source.superseded_at)) &&
    (ledger.study.mode !== 'confirmatory' || (ledger.study.status === 'closed' && !hasRegisteredVariant(ledger)));
}
export const hasRegisteredVariant = (ledger: Ledger): boolean => ledger.variants.some((variant: Ledger) => variant.status === 'registered');

export const sourceOptions = (ledger: Ledger): Option[] => ledger.sources.map((item: Ledger) => ({ value: item.id, label: `${item.id} · ${item.verdict} · ${item.uri}` }));
export const variantOptions = (ledger: Ledger): Option[] => ledger.variants.map((item: Ledger) => ({ value: item.id, label: `${item.id} · ${item.status} · ${item.name}` }));

export function buildVariantBody(values: FormValues) {
  return { name: values.name, method_digest: values.method_digest, input_digest: values.input_digest,
    metadata: jsonObject(values.metadata, 'Metadata'), replication_label: values.replication_label };
}
export function buildVariantOutcomeBody(variant: Ledger, values: FormValues) {
  const status = values.status ?? ''; const reason = optional(values.reason); const raw = optional(values.outcome);
  if (!['completed', 'failed', 'excluded', 'abandoned'].includes(status)) throw new UserError('Choose an outcome status.');
  if (['excluded', 'abandoned'].includes(status) && !reason) throw new UserError('Exclusion or abandonment requires a reason.');
  return { expected_revision: variant.revision, status, reason, outcome: raw ? jsonObject(raw, 'Outcome') : null, provenance: values.provenance };
}
export function buildSourceBody(values: FormValues) {
  return { uri: values.uri, quoted_passage: values.quoted_passage, content_digest: values.content_digest, locator: optional(values.locator) };
}
function required(value: string | undefined, message: string): string {
  const text = (value ?? '').trim();
  if (!text) throw new UserError(message);
  return text;
}
function citations(values: FormValues) {
  const source_ids = picked(values, 'source_ids'); const variant_ids = picked(values, 'variant_ids');
  if (![source_ids, variant_ids].every(ids => ids.length >= 1 && ids.length <= 200)) throw new UserError('Select between 1 and 200 sources and variants.');
  return { source_ids, variant_ids };
}
export function buildAssessmentBody(source: Ledger, values: FormValues) {
  return { expected_revision: source.revision, verdict: values.verdict, reason: optional(values.reason) };
}
export function buildCorrectionBody(source: Ledger, values: FormValues) {
  return { ...buildSourceBody(values), expected_revision: source.revision, reason: required(values.reason, 'A correction requires a reason.') };
}
export function buildFindingBody(values: FormValues) { return { statement: values.statement, ...citations(values) }; }
export function buildReaffirmBody(finding: Ledger, values: FormValues) {
  return { expected_revision: finding.revision, reason: required(values.reason, 'Reaffirmation requires a reason.') };
}
export function buildRetractBody(finding: Ledger, values: FormValues) {
  return { expected_revision: finding.revision, reason: required(values.reason, 'Retraction requires a reason.') };
}
export function buildFindingRevisionBody(finding: Ledger, values: FormValues) {
  if (!['narrow', 'supersede'].includes(values.kind ?? '')) throw new UserError('Choose a revision kind.');
  return { expected_revision: finding.revision, kind: values.kind, reason: required(values.reason, 'Revision requires a reason.'),
    statement: required(values.statement, 'A revised finding requires a statement.'), ...citations(values) };
}

// Outcome 0/1 program review ---------------------------------------------------------------
export function validProgram(program: Ledger, studyId: string, projectId: string): boolean {
  return !!program && program.study_id === studyId && program.project_id === projectId && isDigest(program.basis_digest) &&
    Array.isArray(program.reviews) && isRecord(program.condition_catalog) && isRecord(program.basis);
}
const BRIEF: [string, string][] = [['objective', 'Objective'], ['hypothesis', 'Hypothesis'], ['success_gate', 'Success gate'],
  ['failure_gate', 'Failure / inconclusive gate'], ['stop_gate', 'Stop gate'], ['target_domain', 'Target domain'], ['provenance_policy', 'Provenance policy'],
  ['resources', 'Declared resources'], ['dataset_recommendation', 'Dataset recommendation'], ['representation_recommendation', 'Representation recommendation'],
  ['split_recommendation', 'Split / leakage recommendation'], ['metric_recommendation', 'Metric / calibration recommendation'], ['uncertainty', 'Uncertainty']];

export function programFields(program: Ledger): FieldSpec[] {
  const isPlan = (values: FormValues) => values.action === 'plan';
  const sources: Option[] = (program.basis.sources ?? []).map((item: Ledger) => ({ value: item.id, label: `${item.id} · ${item.verdict} · ${item.uri}` }));
  const variants: Option[] = (program.basis.variants ?? []).map((item: Ledger) => ({ value: item.id, label: `${item.id} · ${item.status} · ${item.name}` }));
  const findings: Option[] = (program.basis.findings ?? []).map((item: Ledger) => ({ value: item.id, label: `${item.id} · ${item.status}` }));
  return [
    { name: 'outcome', label: 'Outcome', kind: 'select', options: [{ value: 'outcome_0', label: 'Outcome 0' }, { value: 'outcome_1', label: 'Outcome 1' }] },
    { name: 'action', label: 'Review action', kind: 'select', options: [{ value: 'plan', label: 'Plan' }, { value: 'source_use', label: 'Source use' }, { value: 'go_no_go', label: 'Go / no-go' }] },
    { name: 'reason', label: 'Proposal reason', kind: 'multiline', required: true, maxLength: 4000 },
    ...BRIEF.map(([name, label]): FieldSpec => ({ name, label, kind: 'multiline', required: true, maxLength: 4000, visible: isPlan })),
    { name: 'plan_sources', label: 'Data sources for this plan', kind: 'choices', required: true, options: sources, visible: isPlan },
    { name: 'budget_cents', label: 'Declared budget cents', kind: 'integer', required: true, min: 0, initial: '0', visible: isPlan },
    { name: 'max_wall_seconds', label: 'Maximum wall seconds', kind: 'integer', required: true, min: 1, initial: '60', visible: isPlan },
    { name: 'max_gpu_hours', label: 'Maximum GPU hours', kind: 'number', required: true, min: 0, initial: '0', visible: isPlan },
    { name: 'target', label: 'Planning target', kind: 'select', visible: isPlan, options: [{ value: 'local_cpu', label: 'Local CPU' },
      { value: 'configured_remote', label: 'Configured remote' }, { value: 'salad_gpu_future', label: 'Salad GPU (planning only)' }] },
    { name: 'missing_prerequisites', label: 'Missing prerequisites (one per line)', kind: 'multiline', maxLength: 4000, visible: isPlan },
    ...Object.entries(program.condition_catalog as Record<string, string[]>).flatMap(([outcome, keys]) => keys.flatMap((key): FieldSpec[] => {
      const visible = (values: FormValues) => isPlan(values) && values.outcome === outcome;
      return [
        { name: `condition:${key}`, label: `${key}: disposition`, kind: 'select', options: [{ value: 'selected', label: 'Selected' }, { value: 'deferred', label: 'Deferred' }], visible },
        { name: `rationale:${key}`, label: `${key}: rationale`, kind: 'multiline', required: true, visible },
        { name: `variants:${key}`, label: `${key}: registered variants`, kind: 'choices', options: variants, visible },
      ];
    })),
    { name: 'use_sources', label: 'Sources requiring human use review', kind: 'choices', required: true, options: sources, visible: values => values.action === 'source_use' },
    { name: 'intended_use', label: 'Intended use', kind: 'multiline', required: true, maxLength: 4000, visible: values => values.action === 'source_use' },
    { name: 'recommendation', label: 'Recommendation', kind: 'select', options: [{ value: 'go', label: 'Go' }, { value: 'no_go', label: 'No-go' }], visible: values => values.action === 'go_no_go' },
    { name: 'finding_ids', label: 'Finding evidence for go', kind: 'choices', options: findings, visible: values => values.action === 'go_no_go' },
  ];
}

export function buildProgramBody(program: Ledger, values: FormValues, now: number): Record<string, unknown> {
  const text = (name: string) => (values[name] ?? '').trim();
  const outcome = text('outcome'); const action = text('action'); const reason = text('reason');
  if (!['outcome_0', 'outcome_1'].includes(outcome) || !['plan', 'source_use', 'go_no_go'].includes(action) || !reason) {
    throw new UserError('Choose an outcome and action, and provide a proposal reason.');
  }
  const lane = program.reviews.filter((review: Ledger) => review.scope?.outcome === outcome && review.scope?.action === action);
  const head = lane.find((review: Ledger) => review.is_proposal_head) ?? lane.at(-1);
  const scope: Record<string, unknown> = { type: 'research_program', version: 1, study_id: program.study_id, outcome, action,
    basis_digest: program.basis_digest, supersedes_id: head?.id ?? null, reason };
  if (action === 'plan') {
    const sourceIds = picked(values, 'plan_sources');
    const budget = Number(text('budget_cents')); const wall = Number(text('max_wall_seconds')); const gpu = Number(text('max_gpu_hours'));
    if (BRIEF.some(([name]) => !text(name)) || !sourceIds.length || !Number.isSafeInteger(budget) || budget < 0 || !Number.isSafeInteger(wall) || wall < 1 || !Number.isFinite(gpu) || gpu < 0) {
      throw new UserError('Complete every scientific-brief field, select registered data sources, and provide valid declared compute limits.');
    }
    const conditions: Record<string, unknown> = {};
    for (const key of program.condition_catalog[outcome] ?? []) {
      const disposition = text(`condition:${key}`); const rationale = text(`rationale:${key}`); const variantIds = picked(values, `variants:${key}`);
      if (!rationale || !['selected', 'deferred'].includes(disposition) || (disposition === 'selected') !== variantIds.length > 0) {
        throw new UserError(`Condition ${key} needs a rationale and selected conditions need registered variants while deferred conditions need none.`);
      }
      conditions[key] = { disposition, rationale, variant_ids: variantIds };
    }
    const { resources: _resources, ...brief } = Object.fromEntries(BRIEF.map(([name]) => [name, text(name)]));
    scope.brief = { ...brief, data_source_ids: sourceIds,
      compute: { budget_cents: budget, max_wall_seconds: wall, max_gpu_hours: gpu, target: text('target'), resources: text('resources') },
      missing_prerequisites: text('missing_prerequisites').split('\n').map(line => line.trim()).filter(Boolean) };
    scope.conditions = conditions;
  } else if (action === 'source_use') {
    const sourceIds = picked(values, 'use_sources');
    if (!sourceIds.length || !text('intended_use')) throw new UserError('Select the registered sources and state the intended use.');
    scope.source_ids = sourceIds; scope.intended_use = text('intended_use');
  } else {
    const recommendation = text('recommendation'); const findingIds = picked(values, 'finding_ids');
    if (!['go', 'no_go'].includes(recommendation) || (recommendation === 'go' && !findingIds.length)) {
      throw new UserError('Choose go or no-go; go requires selected human-reviewed finding evidence.');
    }
    scope.recommendation = recommendation; scope.finding_ids = findingIds;
  }
  return { project_id: program.project_id, task_id: null, kind: action === 'source_use' ? 'access' : 'direction', scope,
    expires_at: new Date(now + 60 * 60 * 1000).toISOString(), priority: 50 };
}
