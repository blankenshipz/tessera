import assert from 'node:assert/strict';
import { test } from 'node:test';
import { KNOWN_SPEC_KEYS, planTermLines, reviseExecutionSpec, visibleText } from '../plan-terms.mjs';

const sha = letter => letter.repeat(64);
const base = { argv: ['python', '-V'], input_snapshot_digest: sha('b'), pinned_skill_digests: [], output_paths: ['out.json'],
  profile: 'local-cpu', docker: null, network_enabled: false, max_output_bytes: 4096 };
const egress = { profile: 'allowlist-proxy-v1', destinations: [{ host: 'data.example.com', port: 443 }, { host: 'mirror.example.org', port: 8443 }], max_egress_bytes: 1000 };
const publicFetch = { hosts: ['files.example.com', 'cdn.example.org'], files: [
  { input: 'data', name: 'a.csv', url: 'https://files.example.com/a.csv', sha256: sha('e'), max_bytes: 70 },
  { input: 'data', name: 'b.csv', url: 'https://cdn.example.org/b.csv', sha256: sha('f'), max_bytes: 7 }], max_bytes_total: 77, cache: true };
const build = { builder_image: 'builder@sha256:1', context_input: 'ctx', dockerfile: 'Dockerfile', base_images: ['python@sha256:2'],
  repository: 'team/app', registry_host: 'registry.example.com', hosts: ['pypi.example.org'], push: true, max_transfer_bytes: 5000 };
const docker = { cpu_millicores: 500, memory_bytes: 134217728, pids_limit: 32, scratch_bytes: 1048576, target_id: 'target-a', target_digest: sha('c') };
const target = { org_id: 'org', project_id: 'p1', kubeconfig: '/etc/kube', kubeconfig_sha256: sha('1'), context: 'ctx', server: 'https://cluster.test',
  server_sha256: sha('2'), ca_sha256: sha('3'), cluster_uid: 'cluster-uid', namespace: 'sandbox-ns', namespace_uid: 'ns-uid', runtime_class: 'gvisor',
  runtime_class_uid: 'rc-uid', runtime_handler: 'runsc', controller_namespace: 'ctl-ns', controller_deployment: 'ctl', controller_uid: 'ctl-uid',
  controller_image: `ctl@sha256:${sha('4')}`, crd_uid: 'crd-uid', crd_spec_sha256: sha('5'), witness_name: 'witness', witness_uid: 'w-uid',
  witness_sha256: sha('6'), upstream_commit: 'cd0761d5001baaf293460cd382ee318744d6b249' };
const sandbox = { target, cpu_millicores: 250, memory_bytes: 67108864, storage_class: 'fast', storage_bytes: 16777216, network: 'none' };

const terms = overrides => planTermLines({ budget_cents: 120, max_duration_seconds: 300, execution_spec: { ...base, ...overrides } });
const values = (view, label) => view.lines.filter(line => line[0] === label).map(line => line[1]);
const includes = (value, expected) => { for (const item of expected) assert.ok(value.includes(item), `${item} missing from ${value}`); };
const blocks = (view, term) => { assert.ok(view.blocked?.includes(term), `${term}: ${view.blocked}`); assert.match(view.blocked, /updated client or via the control-plane API \(POST \/tasks\/\{id\}\/approve\)/); };

test('1: a plain local-cpu plan with docker null has no network and is not blocked', () => {
  assert.deepEqual(terms({}), { blocked: null, lines: [
    ['Command / package identity', 'python -V'], ['Input snapshot', sha('b')], ['Pinned skills', 'None'],
    ['Execution destination', 'local-cpu'], ['Network', 'none (no egress, no public download, no image build)'],
    ['Declared outputs', 'out.json'], ['Output restriction', 'At most 4096 bytes'], ['Scratch limit', 'profile default'],
    ['Budget / duration', '120 cents / 300 seconds']] });
});

test('2: an egress plan states every allowed destination', () => {
  const view = terms({ egress: { ...egress, sources: [{ host: 'data.example.com', license: 'CC-BY-4.0', source: 'doi:10.1/x' }] } });
  assert.deepEqual(values(view, 'Network'), ['OUTBOUND ALLOWED via allow-list proxy to data.example.com:443, mirror.example.org:8443 (at most 1000 bytes)']);
  assert.deepEqual(values(view, 'Network sources'), ['data.example.com (licence CC-BY-4.0, source doi:10.1/x)']);
  assert.doesNotMatch(JSON.stringify(view), /disabled/i); assert.equal(view.blocked, null);
});

test('3: a public_fetch plan states every file', () => {
  const view = terms({ public_fetch: publicFetch });
  assert.deepEqual(values(view, 'Network'), ['PUBLIC DOWNLOAD ALLOWED of 2 files from files.example.com, cdn.example.org (at most 77 bytes, cache on)']);
  assert.deepEqual(values(view, 'Public file'), publicFetch.files.map(file =>
    `${file.name}, ${file.url}, sha256 ${file.sha256}, at most ${file.max_bytes} bytes, input data`));
  assert.equal(view.blocked, null);
});

test('4: a build plan shows its registry and push flag', () => {
  const view = terms({ egress, build });
  assert.deepEqual(values(view, 'Image build'), ['builder builder@sha256:1, base images python@sha256:2, registry registry.example.com/team/app, push yes, hosts pypi.example.org, at most 5000 bytes, context input ctx, dockerfile Dockerfile']);
  assert.match(values(terms({ egress, build: { ...build, push: false } }), 'Image build')[0], /push no/);
  assert.equal(view.blocked, null);
});

test('5: an ordinary-docker plan shows its limits and target digest', () => {
  const view = terms({ profile: 'ordinary-docker', docker });
  includes(values(view, 'Docker limits')[0], ['500', '134217728', '32', '1048576']);
  includes(values(view, 'Docker target')[0], ['target-a', sha('c')]);
  assert.equal(view.blocked, null);
});

test('6: a sandbox with egress reports outbound access although the pod network is none', () => {
  const view = terms({ profile: 'agent-sandbox', sandbox, egress });
  assert.match(values(view, 'Network')[0], /^OUTBOUND ALLOWED/);
  assert.deepEqual(values(view, 'Sandbox pod network (before the egress proxy)'), ['none']);
  includes(values(view, 'Sandbox limits')[0], ['250', '67108864', 'fast', '16777216']);
  includes(values(view, 'Sandbox target')[0], ['https://cluster.test', 'sandbox-ns', 'gvisor', 'runsc', target.controller_image]);
  assert.equal(view.blocked, null);
  const fields = Object.entries(target).map(([key, value]) => `${key}=${value}`);
  assert.deepEqual(values(view, 'Sandbox target').slice(1), fields);
  const proxied = terms({ profile: 'agent-sandbox', sandbox: { ...sandbox, target: { ...target, egress_proxy_image: 'proxy@sha256:1' } } });
  assert.equal(proxied.blocked, null);
  assert.deepEqual(values(proxied, 'Sandbox target').slice(1), [...fields, 'egress_proxy_image=proxy@sha256:1']);
});

test('7: max_scratch_bytes is shown', () => {
  assert.deepEqual(values(terms({ max_scratch_bytes: 2097152 }), 'Scratch limit'), ['2097152 bytes']);
});

test('8: an unknown top-level key blocks and is named while other lines stay', () => {
  const view = terms({ gpu_access: null });
  assert.equal(view.blocked, 'This plan has an execution term this screen cannot show (gpu_access). Approve it from an updated client or via the control-plane API (POST /tasks/{id}/approve).');
  assert.deepEqual(values(view, 'Unrecognized terms'), ['gpu_access']);
  assert.deepEqual(values(view, 'Command / package identity'), ['python -V']);
  assert.equal(KNOWN_SPEC_KEYS.size, 13);
});

test('9: unknown nested keys and non-object terms block', () => {
  const view = terms({ egress: { ...egress, bypass: true } });
  blocks(view, 'egress.bypass'); assert.match(values(view, 'Network')[0], /^OUTBOUND ALLOWED/);
  blocks(terms({ egress: { ...egress, destinations: [{ host: 'a.example.com', port: 1, tls: false }] } }), 'egress.destinations[0].tls');
  blocks(terms({ public_fetch: { ...publicFetch, extra: 1 } }), 'public_fetch.extra');
  blocks(terms({ egress, build: { ...build, extra: 1 } }), 'build.extra');
  blocks(terms({ docker: { ...docker, privileged: true } }), 'docker.privileged');
  blocks(terms({ sandbox: { ...sandbox, target: { ...target, extra: 1 } } }), 'sandbox.target.extra');
  for (const name of ['egress', 'public_fetch', 'build', 'docker', 'sandbox']) {
    for (const value of ['all', [], false, ...(name === 'docker' ? [] : [null])]) {
      const malformed = terms({ [name]: value }); blocks(malformed, name);
      if (['egress', 'public_fetch', 'build'].includes(name)) assert.doesNotMatch(JSON.stringify(malformed.lines), /none \(no egress/);
    }
  }
});

test('10: network_enabled other than false and wrong field types block without throwing', () => {
  for (const value of [true, null, 'false']) blocks(terms({ network_enabled: value }), 'network_enabled');
  for (const [key, value] of [['argv', 'python'], ['output_paths', {}], ['pinned_skill_digests', null], ['profile', 1],
    ['input_snapshot_digest', []], ['max_output_bytes', '1'], ['max_scratch_bytes', '2 MB']]) blocks(terms({ [key]: value }), key);
  blocks(terms({ egress: { ...egress, destinations: 'any' } }), 'egress.destinations');
  blocks(terms({ profile: 'agent-sandbox', sandbox: { ...sandbox, network: 'host' } }), 'sandbox.network');
  blocks(planTermLines({ execution_spec: [] }), 'execution_spec');
});

test('11: a null specification is one unblocked line', () => {
  const view = planTermLines({ execution_spec: null });
  assert.equal(view.lines.length, 1); assert.match(view.lines[0][1], /Not yet supplied/); assert.equal(view.blocked, null);
});

const edits = { argv: base.argv, input_snapshot_digest: base.input_snapshot_digest, pinned_skill_digests: [], output_paths: base.output_paths,
  profile: 'local-cpu', max_output_bytes: 4096 };

test('12: revising keeps every term the form does not edit', () => {
  for (const spec of [base, { ...base, egress, build, max_scratch_bytes: 2097152 }, { ...base, public_fetch: publicFetch }]) {
    assert.deepEqual(reviseExecutionSpec(spec, edits), { spec });
  }
  assert.deepEqual(reviseExecutionSpec({ ...base, egress }, { ...edits, argv: ['x'] }).spec, { ...base, egress, argv: ['x'] });
  assert.deepEqual(reviseExecutionSpec(null, edits).spec, { ...edits, network_enabled: false });
});

test('13: revising refuses profile changes with bound terms, unsupported profiles and blocked plans', () => {
  const changed = { ...edits, profile: 'kubernetes-opencode' };
  assert.match(reviseExecutionSpec({ ...base, egress }, changed).refused, /egress.*PUT \/tasks\/\{id\}\/plan/);
  assert.match(reviseExecutionSpec({ ...base, max_scratch_bytes: 2097152 }, changed).refused, /max_scratch_bytes.*PUT \/tasks\/\{id\}\/plan/);
  assert.equal(reviseExecutionSpec(base, changed).spec.profile, 'kubernetes-opencode');
  assert.match(reviseExecutionSpec({ ...base, profile: 'ordinary-docker', docker }, edits).refused, /ordinary-docker.*PUT \/tasks\/\{id\}\/plan/);
  assert.match(reviseExecutionSpec({ ...base, profile: 'agent-sandbox', sandbox }, edits).refused, /agent-sandbox.*PUT \/tasks\/\{id\}\/plan/);
  assert.match(reviseExecutionSpec({ ...base, gpu_access: 1 }, edits).refused, /gpu_access.*PUT \/tasks\/\{id\}\/plan/);
});

test('14: no value can draw its own line or reorder text', () => {
  const fake = 'x\nNetwork: none (no egress, no public download, no image build)';
  const view = terms({ argv: [fake, '\r\t\0\u001b\u007f\u0085\u2028\u2029\u202e\u2066\u2069\u200f'], egress });
  assert.deepEqual(values(view, 'Command / package identity'), [
    'x\\nNetwork: none (no egress, no public download, no image build) \\r\\t\\u0000\\u001B\\u007F\\u0085\\u2028\\u2029\\u202E\\u2066\\u2069\\u200F']);
  assert.match(values(view, 'Network')[0], /^OUTBOUND ALLOWED/); assert.equal(view.blocked, null);
  const hostile = 'a\n\u202eb'; const key = `gpu${hostile}`;
  const all = [
    terms({ output_paths: [hostile], input_snapshot_digest: hostile, pinned_skill_digests: [hostile], profile: hostile, [key]: 1 }),
    terms({ egress: { ...egress, destinations: [{ host: hostile, port: 1 }], sources: [{ host: hostile, license: hostile, source: hostile }] },
      build: { ...build, dockerfile: hostile, context_input: hostile } }),
    terms({ public_fetch: { ...publicFetch, files: [{ ...publicFetch.files[0], name: hostile, input: hostile }] } }),
    terms({ docker: { ...docker, target_id: hostile }, sandbox: { ...sandbox, target: { ...target, context: hostile } } }),
  ];
  for (const { lines, blocked } of all) for (const shown of [...lines.flat(), blocked ?? '']) assert.doesNotMatch(shown, /[\n\u202e]/);
  blocks(all[0], 'gpua\\n\\u202Eb');
  assert.doesNotMatch(reviseExecutionSpec({ ...base, [key]: 1 }, base).refused, /[\n\u202e]/);
  assert.equal(visibleText('plain é 漢字 text'), 'plain é 漢字 text');
});

test('15: a missing required field blocks approval and revision', () => {
  for (const key of ['argv', 'input_snapshot_digest', 'pinned_skill_digests', 'output_paths', 'profile', 'max_output_bytes']) {
    const spec = { ...base }; delete spec[key];
    blocks(planTermLines({ budget_cents: 1, max_duration_seconds: 1, execution_spec: spec }), key);
    assert.match(reviseExecutionSpec(spec, base).refused, new RegExp(key));
  }
});

test('16: a plan whose network terms cannot be read never claims to have none', () => {
  for (const extra of [{ network_enabled: true }, { network_v2: 'open' }, { docker: { ...docker, network: 'host' } },
    { sandbox: { ...sandbox, network: 'host' } }]) {
    const view = terms(extra); assert.notEqual(view.blocked, null);
    assert.deepEqual(values(view, 'Network'), ['network terms cannot be shown']);
  }
});
