// Plan terms a person approves, as text. Pure: no DOM and no imports. The plan digest covers
// the whole execution_spec, so a term that cannot be shown here must block approval.
const text = value => typeof value === 'string' && value.length > 0;
const count = value => Number.isSafeInteger(value) && value >= 0;
const flag = value => typeof value === 'boolean';
const texts = value => Array.isArray(value) && value.every(item => typeof item === 'string');
const oneOf = expected => value => value === expected;
const isObject = value => value !== null && typeof value === 'object' && !Array.isArray(value);

// Makes control characters, line breaks and bidi marks visible, so a value cannot draw a line of its own or reorder text.
const NAMED_ESCAPES = { '\n': '\\n', '\r': '\\r', '\t': '\\t' };
export const visibleText = value => String(value).replace(/[\u0000-\u001f\u007f-\u009f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]/g,
  char => NAMED_ESCAPES[char] ?? `\\u${char.charCodeAt(0).toString(16).toUpperCase().padStart(4, '0')}`);

export const KNOWN_SPEC_KEYS = new Set(['argv', 'input_snapshot_digest', 'pinned_skill_digests', 'output_paths',
  'profile', 'docker', 'sandbox', 'egress', 'public_fetch', 'build', 'network_enabled', 'max_output_bytes', 'max_scratch_bytes']);

// Closed field sets of the server's nested models. A rule is a check, a nested model, or [item model].
const NESTED_MODELS = {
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
// Terms whose cross-field rules depend on the profile.
const PROFILE_BOUND_TERMS = ['egress', 'public_fetch', 'build', 'sandbox', 'docker', 'max_scratch_bytes'];
const FORM_UNSUPPORTED_PROFILES = ['ordinary-docker', 'agent-sandbox'];

function inspectModel(model, value, path, found) {
  if (!isObject(value)) { found.malformed.push(path); return found; }
  for (const key of Object.keys(value)) if (!Object.hasOwn(model, key)) found.unknown.push(`${path}.${key}`);
  for (const [key, rule] of Object.entries(model)) {
    const at = `${path}.${key}`; const item = value[key];
    if (item == null && OPTIONAL_NESTED.has(at)) continue;
    if (typeof rule === 'function') { if (!rule(item)) found.malformed.push(at); }
    else if (!Array.isArray(rule)) inspectModel(rule, item, at, found);
    else if (!Array.isArray(item) || !item.length) found.malformed.push(at);
    else item.forEach((entry, index) => inspectModel(rule[0], entry, `${at}[${index}]`, found));
  }
  return found;
}

// unknown and malformed name every term that blocks approval; shown holds the nested terms safe to render.
function inspectSpec(spec) {
  if (!isObject(spec)) return { unknown: [], malformed: ['execution_spec'], shown: {} };
  const unknown = Object.keys(spec).filter(key => !KNOWN_SPEC_KEYS.has(key));
  const malformed = ['argv', 'pinned_skill_digests', 'output_paths'].filter(key => !texts(spec[key]));
  // The server always sends these, so an absent one blocks like a mistyped one.
  for (const [key, valid] of [['input_snapshot_digest', text], ['profile', text], ['max_output_bytes', count]]) {
    if (!valid(spec[key])) malformed.push(key);
  }
  if (spec.max_scratch_bytes != null && !count(spec.max_scratch_bytes)) malformed.push('max_scratch_bytes');
  if (spec.network_enabled !== undefined && spec.network_enabled !== false) malformed.push('network_enabled');
  const shown = {};
  for (const [name, model] of Object.entries(NESTED_MODELS)) {
    // The server serializes an unset docker as null and omits every other unset term.
    if (spec[name] === undefined || (name === 'docker' && spec[name] === null)) continue;
    const found = inspectModel(model, spec[name], name, { unknown: [], malformed: [] });
    unknown.push(...found.unknown); malformed.push(...found.malformed);
    shown[name] = found.malformed.length ? null : spec[name];
  }
  return { unknown, malformed, shown };
}

// uncertain: a term this screen cannot read might grant network access, so "none" would be a guess.
function networkLines({ egress, public_fetch: fetch, build }, uncertain) {
  const lines = [];
  if (egress) {
    lines.push(['Network', `OUTBOUND ALLOWED via allow-list proxy to ${egress.destinations.map(item => `${item.host}:${item.port}`).join(', ')} ` +
      `(at most ${egress.max_egress_bytes} bytes)`]);
    if (egress.sources) lines.push(['Network sources', egress.sources.map(item => `${item.host} (licence ${item.license}, source ${item.source})`).join(', ')]);
  } else if (egress === null) lines.push(['Network', 'egress terms are present but cannot be shown']);
  if (fetch) {
    lines.push(['Network', `PUBLIC DOWNLOAD ALLOWED of ${fetch.files.length} files from ${fetch.hosts.join(', ')} ` +
      `(at most ${fetch.max_bytes_total} bytes, cache ${fetch.cache ? 'on' : 'off'})`]);
    for (const file of fetch.files) {
      lines.push(['Public file', `${file.name}, ${file.url}, sha256 ${file.sha256}, at most ${file.max_bytes} bytes, input ${file.input}`]);
    }
  } else if (fetch === null) lines.push(['Network', 'public_fetch terms are present but cannot be shown']);
  if (build) {
    lines.push(['Image build', `builder ${build.builder_image}, base images ${build.base_images.join(', ')}, ` +
      `registry ${build.registry_host}/${build.repository}, push ${build.push ? 'yes' : 'no'}, hosts ${build.hosts.join(', ')}, ` +
      `at most ${build.max_transfer_bytes} bytes, context input ${build.context_input}, dockerfile ${build.dockerfile}`]);
  } else if (build === null) lines.push(['Image build', 'build terms are present but cannot be shown']);
  if (lines.length) return lines;
  return [['Network', uncertain ? 'network terms cannot be shown' : 'none (no egress, no public download, no image build)']];
}

function destinationLines({ docker, sandbox }) {
  const lines = [];
  if (docker) {
    lines.push(['Docker limits', `CPU ${docker.cpu_millicores} millicores, memory ${docker.memory_bytes} bytes, ` +
      `at most ${docker.pids_limit} processes, scratch ${docker.scratch_bytes} bytes`],
    ['Docker target', `${docker.target_id}, digest ${docker.target_digest}`]);
  } else if (docker === null) lines.push(['Docker', 'docker terms are present but cannot be shown']);
  if (sandbox) {
    const { target } = sandbox;
    lines.push(['Sandbox limits', `CPU ${sandbox.cpu_millicores} millicores, memory ${sandbox.memory_bytes} bytes, ` +
      `storage ${sandbox.storage_bytes} bytes (class ${sandbox.storage_class})`],
    ['Sandbox target', `cluster ${target.server}, namespace ${target.namespace}, runtime class ${target.runtime_class} ` +
      `(handler ${target.runtime_handler}), controller image ${target.controller_image}`],
    // One line per field, so no value can pass for another field.
    ...Object.keys(NESTED_MODELS.sandbox.target).filter(key => target[key] != null).map(key => ['Sandbox target', `${key}=${target[key]}`]),
    ['Sandbox pod network (before the egress proxy)', sandbox.network]);
  } else if (sandbox === null) lines.push(['Sandbox', 'sandbox terms are present but cannot be shown']);
  return lines;
}

export function planTermLines(plan) {
  const spec = plan.execution_spec;
  if (spec === null) {
    return { lines: [['Execution specification', 'Not yet supplied. Revise this proposal to declare command, inputs, outputs and limits before execution.']], blocked: null };
  }
  const { unknown, malformed, shown } = inspectSpec(spec);
  const lines = [];
  const uncertain = unknown.length > 0 || malformed.some(term => /^(network_enabled|docker|sandbox)\b/.test(term));
  if (isObject(spec)) {
    const show = (key, render) => malformed.includes(key) ? 'Cannot be shown' : render(spec[key]);
    lines.push(
      ['Command / package identity', show('argv', value => value.join(' '))],
      ['Input snapshot', show('input_snapshot_digest', value => value)],
      ['Pinned skills', show('pinned_skill_digests', value => value.join(', ') || 'None')],
      ['Execution destination', show('profile', value => value)],
      ...destinationLines(shown), ...networkLines(shown, uncertain),
      ['Declared outputs', show('output_paths', value => value.join(', ') || 'No output paths')],
      ['Output restriction', show('max_output_bytes', value => `At most ${value} bytes`)],
      ['Scratch limit', spec.max_scratch_bytes == null ? 'profile default' : show('max_scratch_bytes', value => `${value} bytes`)],
    );
  }
  lines.push(['Budget / duration', `${plan.budget_cents} cents / ${plan.max_duration_seconds} seconds`]);
  if (unknown.length) lines.push(['Unrecognized terms', unknown.join(', ')]);
  const terms = [...unknown, ...malformed];
  return { lines: lines.map(([label, value]) => [label, visibleText(value)]), blocked: terms.length ?
    `This plan has an execution term this screen cannot show (${visibleText(terms.join(', '))}). Approve it from an updated client or via the control-plane API (POST /tasks/{id}/approve).` : null };
}

// Overlays the edited form fields on the existing spec, so a term the form does not offer is never dropped.
export function reviseExecutionSpec(existingSpec, edits) {
  if (existingSpec !== null) {
    const { unknown, malformed } = inspectSpec(existingSpec);
    const terms = [...unknown, ...malformed];
    if (terms.length) {
      return { refused: `This plan has an execution term this screen cannot show (${visibleText(terms.join(', '))}). Revise it from an updated client or via the control-plane API (PUT /tasks/{id}/plan).` };
    }
    if (FORM_UNSUPPORTED_PROFILES.includes(existingSpec.profile)) {
      return { refused: `This form does not offer the ${existingSpec.profile} profile. Revise this plan via the control-plane API (PUT /tasks/{id}/plan).` };
    }
    const bound = PROFILE_BOUND_TERMS.filter(key => existingSpec[key] != null);
    if (bound.length && edits.profile !== existingSpec.profile) {
      return { refused: `The execution profile cannot be changed here while the plan carries ${bound.join(', ')}. Revise this plan via the control-plane API (PUT /tasks/{id}/plan).` };
    }
  }
  return { spec: { ...existingSpec, ...edits, network_enabled: false } };
}
