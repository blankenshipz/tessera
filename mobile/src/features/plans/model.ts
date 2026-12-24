import type { Decision, ExecutionSpec, Plan, RemoteExecution, Task } from '../../api/types';
import { UserError } from '../../core/errors';
import { isDigest, isRecord, isRevision } from '../../core/format';
import type { FormSpec, FormValues } from '../../ui/form';

/** The plan must be the immutable one the task names; otherwise approval is unavailable. A
 * specification of any other shape is shown and blocks approval (planTermLines), as on the desktop. */
export function validTaskPlan(plan: Plan | null, task: Task, projectId: string): boolean {
  return !!plan && plan.task_id === task.id && plan.project_id === projectId && isDigest(plan.plan_digest) &&
    plan.plan_digest === task.plan_digest && isRevision(plan.revision) && isRevision(task.revision) &&
    plan.revision === task.revision - (task.status === 'approved' ? 1 : 0) &&
    plan.execution_spec !== undefined;
}

// Port of desktop/plan-terms.mjs: keep the key sets, checks and strings the same. The plan digest
// covers the whole execution_spec, so a term that cannot be shown here must block approval.
type Check = (value: unknown) => boolean;
type Rule = Check | Model | [Model];
interface Model { [key: string]: Rule }
const text: Check = value => typeof value === 'string' && value.length > 0;
const count: Check = value => Number.isSafeInteger(value) && (value as number) >= 0;
const flag: Check = value => typeof value === 'boolean';
const texts: Check = value => Array.isArray(value) && value.every(item => typeof item === 'string');
const oneOf = (expected: string): Check => value => value === expected;

const NAMED_ESCAPES: Record<string, string> = { '\n': '\\n', '\r': '\\r', '\t': '\\t' };
/** Makes control characters, line breaks and bidi marks visible, so a value cannot draw a line of its own or reorder text. */
export const visibleText = (value: unknown): string => String(value).replace(/[\u0000-\u001f\u007f-\u009f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]/g,
  char => NAMED_ESCAPES[char] ?? `\\u${char.charCodeAt(0).toString(16).toUpperCase().padStart(4, '0')}`);

export const KNOWN_SPEC_KEYS: ReadonlySet<string> = new Set(['argv', 'input_snapshot_digest', 'pinned_skill_digests', 'output_paths',
  'profile', 'docker', 'sandbox', 'egress', 'public_fetch', 'build', 'network_enabled', 'max_output_bytes', 'max_scratch_bytes']);

/** Closed field sets of the server's nested models. A rule is a check, a nested model, or [item model]. */
const NESTED_MODELS: Record<string, Model> = {
  egress: { profile: oneOf('allowlist-proxy-v1'), destinations: [{ host: text, port: count }], max_egress_bytes: count,
    sources: [{ host: text, license: text, source: text }] },
  public_fetch: { hosts: texts, files: [{ input: text, name: text, url: text, sha256: text, max_bytes: count }],
    max_bytes_total: count, cache: flag },
  build: { builder_image: text, context_input: text, dockerfile: text, base_images: texts, repository: text,
    registry_host: text, hosts: texts, push: flag, max_transfer_bytes: count },
  docker: { cpu_millicores: count, memory_bytes: count, pids_limit: count, scratch_bytes: count, target_id: text, target_digest: text },
  sandbox: { target: { org_id: text, project_id: text, kubeconfig: text, kubeconfig_sha256: text, context: text, server: text,
    server_sha256: text, ca_sha256: text, cluster_uid: text, namespace: text, namespace_uid: text, runtime_class: text,
    runtime_class_uid: text, runtime_handler: text, controller_namespace: text, controller_deployment: text, controller_uid: text,
    controller_image: text, crd_uid: text, crd_spec_sha256: text, witness_name: text, witness_uid: text, witness_sha256: text,
    upstream_commit: text, egress_proxy_image: text },
  cpu_millicores: count, memory_bytes: count, storage_class: text, storage_bytes: count, network: oneOf('none') },
};
const OPTIONAL_NESTED = new Set(['egress.sources', 'sandbox.target.egress_proxy_image']);
/** Terms whose cross-field rules depend on the profile. */
const PROFILE_BOUND_TERMS = ['egress', 'public_fetch', 'build', 'sandbox', 'docker', 'max_scratch_bytes'];
const FORM_UNSUPPORTED_PROFILES = ['ordinary-docker', 'agent-sandbox'];

/** Nested terms after `inspectModel` found nothing malformed in them. */
interface Shown {
  egress?: { destinations: { host: string; port: number }[]; max_egress_bytes: number; sources?: { host: string; license: string; source: string }[] | null } | null;
  public_fetch?: { hosts: string[]; files: { input: string; name: string; url: string; sha256: string; max_bytes: number }[]; max_bytes_total: number; cache: boolean } | null;
  build?: { builder_image: string; context_input: string; dockerfile: string; base_images: string[]; repository: string; registry_host: string; hosts: string[]; push: boolean; max_transfer_bytes: number } | null;
  docker?: { cpu_millicores: number; memory_bytes: number; pids_limit: number; scratch_bytes: number; target_id: string; target_digest: string } | null;
  sandbox?: { target: Record<string, string | null | undefined>;
    cpu_millicores: number; memory_bytes: number; storage_class: string; storage_bytes: number; network: string } | null;
}
interface Found { unknown: string[]; malformed: string[] }
type Line = [string, string];

function inspectModel(model: Model, value: unknown, path: string, found: Found): Found {
  if (!isRecord(value)) { found.malformed.push(path); return found; }
  for (const key of Object.keys(value)) if (!Object.hasOwn(model, key)) found.unknown.push(`${path}.${key}`);
  for (const [key, rule] of Object.entries(model)) {
    const at = `${path}.${key}`; const item = value[key];
    if ((item === undefined || item === null) && OPTIONAL_NESTED.has(at)) continue;
    if (typeof rule === 'function') { if (!rule(item)) found.malformed.push(at); }
    else if (!Array.isArray(rule)) inspectModel(rule, item, at, found);
    else if (!Array.isArray(item) || !item.length) found.malformed.push(at);
    else item.forEach((entry, index) => inspectModel(rule[0], entry, `${at}[${index}]`, found));
  }
  return found;
}

/** `unknown` and `malformed` name every term that blocks approval; `shown` holds the nested terms safe to render. */
function inspectSpec(spec: unknown): Found & { shown: Shown } {
  if (!isRecord(spec)) return { unknown: [], malformed: ['execution_spec'], shown: {} };
  const unknown = Object.keys(spec).filter(key => !KNOWN_SPEC_KEYS.has(key));
  const malformed = ['argv', 'pinned_skill_digests', 'output_paths'].filter(key => !texts(spec[key]));
  // The server always sends these, so an absent one blocks like a mistyped one.
  for (const [key, valid] of [['input_snapshot_digest', text], ['profile', text], ['max_output_bytes', count]] as [string, Check][]) {
    if (!valid(spec[key])) malformed.push(key);
  }
  if (spec.max_scratch_bytes !== undefined && spec.max_scratch_bytes !== null && !count(spec.max_scratch_bytes)) malformed.push('max_scratch_bytes');
  if (spec.network_enabled !== undefined && spec.network_enabled !== false) malformed.push('network_enabled');
  const shown: Record<string, unknown> = {};
  for (const [name, model] of Object.entries(NESTED_MODELS)) {
    // The server serializes an unset docker as null and omits every other unset term.
    if (spec[name] === undefined || (name === 'docker' && spec[name] === null)) continue;
    const found = inspectModel(model, spec[name], name, { unknown: [], malformed: [] });
    unknown.push(...found.unknown); malformed.push(...found.malformed);
    shown[name] = found.malformed.length ? null : spec[name];
  }
  return { unknown, malformed, shown: shown as Shown };
}

/** `uncertain`: a term this screen cannot read might grant network access, so "none" would be a guess. */
function networkLines({ egress, public_fetch: fetch, build }: Shown, uncertain: boolean): Line[] {
  const lines: Line[] = [];
  if (egress) {
    lines.push(['Network', `OUTBOUND ALLOWED via allow-list proxy to ${egress.destinations.map(item => `${item.host}:${item.port}`).join(', ')} (at most ${egress.max_egress_bytes} bytes)`]);
    if (egress.sources) lines.push(['Network sources', egress.sources.map(item => `${item.host} (licence ${item.license}, source ${item.source})`).join(', ')]);
  } else if (egress === null) lines.push(['Network', 'egress terms are present but cannot be shown']);
  if (fetch) {
    lines.push(['Network', `PUBLIC DOWNLOAD ALLOWED of ${fetch.files.length} files from ${fetch.hosts.join(', ')} (at most ${fetch.max_bytes_total} bytes, cache ${fetch.cache ? 'on' : 'off'})`]);
    for (const file of fetch.files) lines.push(['Public file', `${file.name}, ${file.url}, sha256 ${file.sha256}, at most ${file.max_bytes} bytes, input ${file.input}`]);
  } else if (fetch === null) lines.push(['Network', 'public_fetch terms are present but cannot be shown']);
  if (build) {
    lines.push(['Image build', `builder ${build.builder_image}, base images ${build.base_images.join(', ')}, registry ${build.registry_host}/${build.repository}, ` +
      `push ${build.push ? 'yes' : 'no'}, hosts ${build.hosts.join(', ')}, at most ${build.max_transfer_bytes} bytes, ` +
      `context input ${build.context_input}, dockerfile ${build.dockerfile}`]);
  } else if (build === null) lines.push(['Image build', 'build terms are present but cannot be shown']);
  if (lines.length) return lines;
  return [['Network', uncertain ? 'network terms cannot be shown' : 'none (no egress, no public download, no image build)']];
}

function destinationLines({ docker, sandbox }: Shown): Line[] {
  const lines: Line[] = [];
  if (docker) {
    lines.push(['Docker limits', `CPU ${docker.cpu_millicores} millicores, memory ${docker.memory_bytes} bytes, at most ${docker.pids_limit} processes, scratch ${docker.scratch_bytes} bytes`],
      ['Docker target', `${docker.target_id}, digest ${docker.target_digest}`]);
  } else if (docker === null) lines.push(['Docker', 'docker terms are present but cannot be shown']);
  if (sandbox) {
    const { target } = sandbox;
    lines.push(['Sandbox limits', `CPU ${sandbox.cpu_millicores} millicores, memory ${sandbox.memory_bytes} bytes, storage ${sandbox.storage_bytes} bytes (class ${sandbox.storage_class})`],
      ['Sandbox target', `cluster ${target.server}, namespace ${target.namespace}, runtime class ${target.runtime_class} (handler ${target.runtime_handler}), controller image ${target.controller_image}`],
      // One line per field, so no value can pass for another field.
      ...Object.keys(NESTED_MODELS.sandbox!.target as Model).filter(key => target[key] !== undefined && target[key] !== null).map((key): Line => ['Sandbox target', `${key}=${target[key]}`]),
      ['Sandbox pod network (before the egress proxy)', sandbox.network]);
  } else if (sandbox === null) lines.push(['Sandbox', 'sandbox terms are present but cannot be shown']);
  return lines;
}

export interface PlanTerms { lines: Line[]; blocked: string | null }
/** Every term the plan digest covers, as [label, text]; `blocked` says why it cannot be approved here. */
export function planTermLines(plan: Plan): PlanTerms {
  const spec: unknown = plan.execution_spec;
  if (spec === null) return { lines: [['Execution specification', 'Not yet supplied. Revise this proposal to declare command, inputs, outputs and limits before execution.']], blocked: null };
  const { unknown, malformed, shown } = inspectSpec(spec);
  const lines: Line[] = [];
  const uncertain = unknown.length > 0 || malformed.some(term => /^(network_enabled|docker|sandbox)\b/.test(term));
  if (isRecord(spec)) {
    const show = (key: string, render: (value: string) => string = value => value) =>
      malformed.includes(key) ? 'Cannot be shown' : render(String(spec[key]));
    const joined = (key: string, separator: string, empty = '') => (malformed.includes(key) ? 'Cannot be shown' : (spec[key] as string[]).join(separator) || empty);
    lines.push(
      ['Command / package identity', joined('argv', ' ')],
      ['Input snapshot', show('input_snapshot_digest')],
      ['Pinned skills', joined('pinned_skill_digests', ', ', 'None')],
      ['Execution destination', show('profile')],
      ...destinationLines(shown), ...networkLines(shown, uncertain),
      ['Declared outputs', joined('output_paths', ', ', 'No output paths')],
      ['Output restriction', show('max_output_bytes', value => `At most ${value} bytes`)],
      ['Scratch limit', spec.max_scratch_bytes === undefined || spec.max_scratch_bytes === null ? 'profile default' : show('max_scratch_bytes', value => `${value} bytes`)],
    );
  }
  lines.push(['Budget / duration', `${plan.budget_cents} cents / ${plan.max_duration_seconds} seconds`]);
  if (unknown.length) lines.push(['Unrecognized terms', unknown.join(', ')]);
  const terms = [...unknown, ...malformed];
  return { lines: lines.map(([label, value]): Line => [label, visibleText(value)]), blocked: terms.length
    ? `This plan has an execution term this screen cannot show (${visibleText(terms.join(', '))}). Approve it from an updated client or via the control-plane API (POST /tasks/{id}/approve).` : null };
}

const boundTerms = (spec: ExecutionSpec) => PROFILE_BOUND_TERMS.filter(key => spec[key] !== undefined && spec[key] !== null);
/** Overlays the edited form fields on the existing spec, so a term the form does not offer is never dropped. */
export function reviseExecutionSpec(existing: ExecutionSpec | null, edits: Record<string, unknown>): { spec: Record<string, unknown> } | { refused: string } {
  if (existing !== null) {
    const { unknown, malformed } = inspectSpec(existing);
    const terms = [...unknown, ...malformed];
    if (terms.length) return { refused: `This plan has an execution term this screen cannot show (${visibleText(terms.join(', '))}). Revise it from an updated client or via the control-plane API (PUT /tasks/{id}/plan).` };
    if (FORM_UNSUPPORTED_PROFILES.includes(existing.profile ?? '')) return { refused: `This form does not offer the ${existing.profile} profile. Revise this plan via the control-plane API (PUT /tasks/{id}/plan).` };
    const bound = boundTerms(existing);
    if (bound.length && edits.profile !== existing.profile) {
      return { refused: `The execution profile cannot be changed here while the plan carries ${bound.join(', ')}. Revise this plan via the control-plane API (PUT /tasks/{id}/plan).` };
    }
  }
  return { spec: { ...existing, ...edits, network_enabled: false } };
}
/** Why no edit in the revise form could be accepted, or null. */
export function reviseRefusal(plan: Plan): string | null {
  const spec = plan.execution_spec ?? null;
  const result = reviseExecutionSpec(spec, { profile: spec?.profile });
  return 'refused' in result ? result.refused : null;
}
export function carriedTermsNote(plan: Plan): string | null {
  const bound = plan.execution_spec ? boundTerms(plan.execution_spec) : [];
  return bound.length ? visibleText(`These terms are carried over unchanged: ${bound.join(', ')}.`) : null;
}

export function buildTaskBody(values: FormValues): Record<string, unknown> {
  return { title: values.title, purpose: values.purpose, budget_cents: Math.round(Number(values.budget) * 100), max_duration_seconds: Number(values.duration) };
}
function jsonArray(values: FormValues, name: string): unknown[] {
  let value: unknown;
  try { value = JSON.parse(values[name] ?? ''); } catch { throw new UserError(`${name} must be a JSON array.`); }
  if (!Array.isArray(value)) throw new UserError(`${name} must be a JSON array.`);
  return value;
}
export function buildReviseBody(revision: number, values: FormValues, existingPlan: Plan): Record<string, unknown> {
  const result = reviseExecutionSpec(existingPlan.execution_spec ?? null, { argv: jsonArray(values, 'argv'), input_snapshot_digest: values.input_snapshot_digest,
    pinned_skill_digests: jsonArray(values, 'pinned_skill_digests'), output_paths: jsonArray(values, 'output_paths'), profile: values.profile,
    max_output_bytes: Number(values.max_output_bytes) });
  if ('refused' in result) throw new UserError(result.refused);
  return { expected_revision: revision, title: values.title, purpose: values.purpose,
    budget_cents: Number(values.budget_cents), max_duration_seconds: Number(values.max_duration_seconds), execution_spec: result.spec };
}

export const TASK_FIELDS: FormSpec['fields'] = [
  { name: 'title', label: 'Title', kind: 'text', required: true, maxLength: 200 },
  { name: 'purpose', label: 'Purpose', kind: 'multiline', required: true, maxLength: 4000 },
  { name: 'budget', label: 'Recorded budget (whole units)', kind: 'number', required: true, min: 0, max: 1000000, initial: '0' },
  { name: 'duration', label: 'Duration limit (seconds)', kind: 'integer', required: true, min: 1, max: 86400, initial: '120' },
];
export function reviseFields(plan: Plan): FormSpec['fields'] {
  const spec = plan.execution_spec;
  return [
    { name: 'title', label: 'Title', kind: 'text', required: true, maxLength: 200, initial: plan.title ?? '' },
    { name: 'purpose', label: 'Purpose', kind: 'multiline', required: true, maxLength: 4000, initial: plan.purpose ?? '' },
    { name: 'budget_cents', label: 'Budget cents', kind: 'integer', required: true, min: 0, initial: String(plan.budget_cents ?? 0) },
    { name: 'max_duration_seconds', label: 'Duration seconds', kind: 'integer', required: true, min: 1, max: 86400, initial: String(plan.max_duration_seconds ?? 120) },
    { name: 'argv', label: 'Command argv JSON array', kind: 'multiline', required: true, initial: JSON.stringify(spec?.argv ?? []) },
    { name: 'input_snapshot_digest', label: 'Immutable input snapshot digest', kind: 'text', required: true, digest: true, initial: spec?.input_snapshot_digest ?? '' },
    { name: 'pinned_skill_digests', label: 'Pinned skill digests JSON array', kind: 'multiline', required: true, initial: JSON.stringify(spec?.pinned_skill_digests ?? []) },
    { name: 'output_paths', label: 'Declared output paths JSON array', kind: 'multiline', required: true, initial: JSON.stringify(spec?.output_paths ?? []) },
    { name: 'profile', label: 'Execution profile', kind: 'select', initial: spec?.profile ?? 'kubernetes-opencode',
      options: [{ value: 'local-cpu', label: 'Local CPU' }, { value: 'kubernetes-opencode', label: 'Kubernetes OpenCode' }] },
    { name: 'max_output_bytes', label: 'Maximum output bytes', kind: 'integer', required: true, min: 1, max: 16777216, initial: String(spec?.max_output_bytes ?? 1) },
  ];
}

export type RemoteChoice = 'approve' | 'start' | 'pause' | 'cancel';
export function remoteChoices(route: RemoteExecution): { choice: RemoteChoice; label: string }[] {
  const all: [RemoteChoice, string, boolean][] = [
    ['approve', 'Review and approve exact remote proposal', route.state === 'proposed'],
    ['start', 'Queue reviewed remote work (offline only)', route.state === 'reviewed'],
    ['pause', 'Pause: request remote stop/hold', route.desired !== 'stop'],
    ['cancel', 'Request remote cancellation', route.desired !== 'stop'],
  ];
  return all.filter(([, , allowed]) => allowed).map(([choice, label]) => ({ choice, label }));
}

export const isResearchReview = (decision: Decision) => decision.scope?.type === 'research_program';
export function buildDecisionBody(decision: Decision, choice: 'approve' | 'reject', rationale: string): Record<string, unknown> {
  const text = rationale.trim();
  if (!isRevision(decision.revision)) throw new UserError('This decision has no usable revision. Refresh before resolving it.');
  if (isResearchReview(decision) && !text) throw new UserError('A research-program review requires a human rationale.');
  return { decision_id: decision.id, expected_revision: decision.revision, decision: choice, ...(text ? { rationale: text } : {}) };
}
