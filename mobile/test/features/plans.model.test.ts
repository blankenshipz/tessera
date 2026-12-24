import { existsSync } from 'node:fs';
import { describe, expect, it } from 'vitest';
import type { ExecutionSpec, Plan } from '../../src/api/types';
import { buildReviseBody, carriedTermsNote, KNOWN_SPEC_KEYS, planTermLines, reviseExecutionSpec, reviseFields, visibleText } from '../../src/features/plans/model';
import { initialValues } from '../../src/ui/form';
import { desktop } from '../desktop';
import { digest as sha } from '../fakes';

// Fixtures and cases 1 to 13 mirror desktop/test/plan-terms.test.mjs.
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

const planOf = (overrides: Record<string, unknown> = {}): Plan => ({ budget_cents: 120, max_duration_seconds: 300, execution_spec: { ...base, ...overrides } as ExecutionSpec });
const terms = (overrides: Record<string, unknown> = {}) => planTermLines(planOf(overrides));
const values = (view: ReturnType<typeof planTermLines>, label: string) => view.lines.filter(line => line[0] === label).map(line => line[1]);
const blocks = (view: ReturnType<typeof planTermLines>, term: string) => { expect(view.blocked).toContain(term); expect(view.blocked).toContain('updated client or via the control-plane API (POST /tasks/{id}/approve)'); };
const refusal = (spec: Record<string, unknown>, edits: Record<string, unknown>) => { const result = reviseExecutionSpec(spec, edits); return 'refused' in result ? result.refused : null; };
const edits = { argv: base.argv, input_snapshot_digest: base.input_snapshot_digest, pinned_skill_digests: [], output_paths: base.output_paths, profile: 'local-cpu', max_output_bytes: 4096 };

describe('plan terms', () => {
  it('1: a plain local-cpu plan with docker null has no network and is not blocked', () => { const view = terms(); expect(values(view, 'Network')).toEqual(['none (no egress, no public download, no image build)']); expect(view.blocked).toBeNull(); });
  it('2: an egress plan states every allowed destination', () => {
    const view = terms({ egress: { ...egress, sources: [{ host: 'data.example.com', license: 'CC-BY-4.0', source: 'doi:10.1/x' }] } });
    expect(values(view, 'Network')).toEqual(['OUTBOUND ALLOWED via allow-list proxy to data.example.com:443, mirror.example.org:8443 (at most 1000 bytes)']);
    expect(values(view, 'Network sources')).toEqual(['data.example.com (licence CC-BY-4.0, source doi:10.1/x)']); expect(JSON.stringify(view)).not.toMatch(/disabled/i); expect(view.blocked).toBeNull();
  });
  it('3: a public_fetch plan states every file', () => {
    const view = terms({ public_fetch: publicFetch }); expect(values(view, 'Network')).toEqual(['PUBLIC DOWNLOAD ALLOWED of 2 files from files.example.com, cdn.example.org (at most 77 bytes, cache on)']);
    expect(values(view, 'Public file')).toEqual(publicFetch.files.map(file => `${file.name}, ${file.url}, sha256 ${file.sha256}, at most ${file.max_bytes} bytes, input data`)); expect(view.blocked).toBeNull();
  });
  it('4: a build plan shows its registry and push flag', () => {
    const view = terms({ egress, build }); expect(values(view, 'Image build')[0]).toContain('registry registry.example.com/team/app, push yes'); expect(view.blocked).toBeNull();
    expect(values(terms({ egress, build: { ...build, push: false } }), 'Image build')[0]).toContain('push no');
  });
  it('5: an ordinary-docker plan shows its limits and target digest', () => {
    const view = terms({ profile: 'ordinary-docker', docker }); for (const item of ['500', '134217728', '32', '1048576']) expect(values(view, 'Docker limits')[0]).toContain(item);
    expect(values(view, 'Docker target')).toEqual([`target-a, digest ${sha('c')}`]); expect(view.blocked).toBeNull();
  });
  it('6: a sandbox with egress reports outbound access although the pod network is none', () => {
    const view = terms({ profile: 'agent-sandbox', sandbox, egress }); expect(values(view, 'Network')[0]).toMatch(/^OUTBOUND ALLOWED/); expect(values(view, 'Sandbox pod network (before the egress proxy)')).toEqual(['none']);
    for (const item of ['https://cluster.test', 'sandbox-ns', 'gvisor', 'runsc', target.controller_image]) expect(values(view, 'Sandbox target')[0]).toContain(item);
    expect(view.blocked).toBeNull(); expect(terms({ profile: 'agent-sandbox', sandbox: { ...sandbox, target: { ...target, egress_proxy_image: 'proxy@sha256:1' } } }).blocked).toBeNull();
  });
  it('7: max_scratch_bytes is shown', () => { expect(values(terms({ max_scratch_bytes: 2097152 }), 'Scratch limit')).toEqual(['2097152 bytes']); });
  it('8: an unknown top-level key blocks and is named while other lines stay', () => {
    const view = terms({ gpu_access: null }); expect(view.blocked).toBe('This plan has an execution term this screen cannot show (gpu_access). Approve it from an updated client or via the control-plane API (POST /tasks/{id}/approve).');
    expect(values(view, 'Unrecognized terms')).toEqual(['gpu_access']); expect(values(view, 'Command / package identity')).toEqual(['python -V']); expect(KNOWN_SPEC_KEYS.size).toBe(13);
  });
  it('9: unknown nested keys and non-object terms block', () => {
    const view = terms({ egress: { ...egress, bypass: true } }); blocks(view, 'egress.bypass'); expect(values(view, 'Network')[0]).toMatch(/^OUTBOUND ALLOWED/);
    blocks(terms({ egress: { ...egress, destinations: [{ host: 'a.example.com', port: 1, tls: false }] } }), 'egress.destinations[0].tls');
    blocks(terms({ public_fetch: { ...publicFetch, extra: 1 } }), 'public_fetch.extra'); blocks(terms({ egress, build: { ...build, extra: 1 } }), 'build.extra');
    blocks(terms({ docker: { ...docker, privileged: true } }), 'docker.privileged'); blocks(terms({ sandbox: { ...sandbox, target: { ...target, extra: 1 } } }), 'sandbox.target.extra');
    for (const name of ['egress', 'public_fetch', 'build', 'docker', 'sandbox']) for (const value of ['all', [], false, ...(name === 'docker' ? [] : [null])]) {
      const malformed = terms({ [name]: value }); blocks(malformed, name); if (['egress', 'public_fetch', 'build'].includes(name)) expect(JSON.stringify(malformed.lines)).not.toContain('none (no egress');
    }
  });
  it('10: network_enabled other than false and wrong field types block without throwing', () => {
    for (const value of [true, null, 'false']) blocks(terms({ network_enabled: value }), 'network_enabled');
    for (const [key, value] of [['argv', 'python'], ['output_paths', {}], ['pinned_skill_digests', null], ['profile', 1], ['input_snapshot_digest', []], ['max_output_bytes', '1'], ['max_scratch_bytes', '2 MB']] as const) blocks(terms({ [key]: value }), key);
    blocks(terms({ egress: { ...egress, destinations: 'any' } }), 'egress.destinations'); blocks(terms({ profile: 'agent-sandbox', sandbox: { ...sandbox, network: 'host' } }), 'sandbox.network');
    blocks(planTermLines({ execution_spec: [] as never }), 'execution_spec');
  });
  it('11: a null specification is one unblocked line', () => { const view = planTermLines({ execution_spec: null }); expect(view.lines).toHaveLength(1); expect(view.lines[0]![1]).toContain('Not yet supplied'); expect(view.blocked).toBeNull(); });
  it('12: revising keeps every term the form does not edit', () => {
    for (const spec of [base, { ...base, egress, build, max_scratch_bytes: 2097152 }, { ...base, public_fetch: publicFetch }]) {
      expect(reviseExecutionSpec(spec as ExecutionSpec, edits)).toEqual({ spec });
      const plan: Plan = { title: 'Old', purpose: 'Why', budget_cents: 5, max_duration_seconds: 60, execution_spec: spec as ExecutionSpec };
      const form = initialValues({ title: '', submit: '', fields: reviseFields(plan), onSubmit: async () => {} });
      expect(buildReviseBody(2, { ...form, title: 'New' }, plan)).toEqual({ expected_revision: 2, title: 'New', purpose: 'Why', budget_cents: 5, max_duration_seconds: 60, execution_spec: spec });
    }
    expect(reviseExecutionSpec(null, edits)).toEqual({ spec: { ...edits, network_enabled: false } });
    expect(carriedTermsNote(planOf({ egress, max_scratch_bytes: 1 }))).toBe('These terms are carried over unchanged: egress, max_scratch_bytes.'); expect(carriedTermsNote(planOf())).toBeNull();
  });
  it('13: revising refuses profile changes with bound terms, unsupported profiles and blocked plans', () => {
    const changed = { ...edits, profile: 'kubernetes-opencode' }; expect(refusal({ ...base, egress }, changed)).toMatch(/egress.*PUT \/tasks\/\{id\}\/plan/); expect(refusal({ ...base, max_scratch_bytes: 2097152 }, changed)).toMatch(/max_scratch_bytes.*PUT \/tasks\/\{id\}\/plan/);
    expect(refusal(base, changed)).toBeNull(); expect(refusal({ ...base, profile: 'ordinary-docker', docker }, edits)).toMatch(/ordinary-docker.*PUT \/tasks\/\{id\}\/plan/);
    expect(refusal({ ...base, profile: 'agent-sandbox', sandbox }, edits)).toMatch(/agent-sandbox.*PUT \/tasks\/\{id\}\/plan/); expect(refusal({ ...base, gpu_access: 1 }, edits)).toMatch(/gpu_access.*PUT \/tasks\/\{id\}\/plan/);
  });
});

describe('faithful display', () => {
  const FAKE = 'Network: none (no egress, no public download, no image build)';
  const UNSAFE = /[\u0000-\u001f\u007f-\u009f\u061c\u200e\u200f\u2028-\u202e\u2066-\u2069]/;
  it('escapes every control, line-separator and bidi character', () => {
    expect(visibleText('a\n\r\t\u0000\u001b\u007f\u0085\u2028\u2029\u202a\u202e\u2066\u2069b')).toBe('a\\n\\r\\t\\u0000\\u001B\\u007F\\u0085\\u2028\\u2029\\u202A\\u202E\\u2066\\u2069b');
    expect(visibleText('café 数据 plain')).toBe('café 数据 plain');
  });
  it('an argv item cannot draw a network line', () => {
    const view = terms({ argv: ['x\n' + FAKE], egress }); expect(values(view, 'Command / package identity')).toEqual(['x\\n' + FAKE]);
    expect(values(view, 'Network')).toHaveLength(1); expect(view.blocked).toBeNull();
  });
  it('escapes strings in every term and in blocked and refused reasons', () => {
    const bad = 'v\n\u202e\u2028';
    const poison = (value: unknown): unknown => typeof value === 'string' && value !== 'none' && value !== 'allowlist-proxy-v1' ? value + bad : Array.isArray(value) ? value.map(poison)
      : value && typeof value === 'object' ? Object.fromEntries(Object.entries(value).map(([key, item]) => [key, poison(item)])) : value;
    const sources = [{ host: 'h', license: 'l', source: 's' }];
    const all = { ...base, pinned_skill_digests: ['s'], egress: { ...egress, sources }, public_fetch: publicFetch, build, docker, sandbox };
    const view = planTermLines({ execution_spec: poison(all) as ExecutionSpec }); expect(view.blocked).toBeNull();
    for (const [label, value] of view.lines) expect(label + value).not.toMatch(UNSAFE);
    const odd = { ['x' + bad]: 1 }; expect(terms(odd).blocked).toContain('xv\\n\\u202E\\u2028'); expect(terms(odd).blocked).not.toMatch(UNSAFE);
    expect(refusal({ ...base, ...odd }, edits)).not.toMatch(UNSAFE); expect(JSON.stringify(values(terms(odd), 'Unrecognized terms'))).toContain('u202E');
  });
  it('shows every sandbox target field, and the proxy image only when present', () => {
    const shownFields = (value: Record<string, string>) => values(terms({ profile: 'agent-sandbox', sandbox: { ...sandbox, target: value } }), 'Sandbox target').slice(1);
    expect(shownFields(target)).toEqual(Object.entries(target).map(([key, value]) => `${key}=${value}`));
    expect(shownFields({ ...target, egress_proxy_image: 'proxy@sha256:1' })).toContain('egress_proxy_image=proxy@sha256:1');
  });
  it.each(['argv', 'input_snapshot_digest', 'pinned_skill_digests', 'output_paths', 'profile', 'max_output_bytes'])('blocks a specification without %s', key => {
    const { [key]: _gone, ...spec } = base as Record<string, unknown>; const view = planTermLines({ execution_spec: spec as ExecutionSpec });
    blocks(view, key); expect(view.lines.filter(line => line[1] === 'Cannot be shown')).toHaveLength(1); expect(refusal(spec, edits)).toContain(key);
  });
  it('never claims there is no network when a term cannot be read', () => {
    for (const overrides of [{ gpu_access: 1 }, { network_enabled: true }, { docker: 'all' }, { sandbox: null }]) expect(values(terms(overrides), 'Network')).toEqual(['network terms cannot be shown']);
    for (const name of ['egress', 'public_fetch']) expect(values(terms({ [name]: 'all' }), 'Network')).toEqual([`${name} terms are present but cannot be shown`]);
    expect(values(terms({ build: 'all' }), 'Image build')).toEqual(['build terms are present but cannot be shown']);
  });
});

describe('parity with desktop', () => {
  const head = (profile: string) => [['Command / package identity', 'python -V'], ['Input snapshot', sha('b')], ['Pinned skills', 'None'], ['Execution destination', profile]];
  const tail = [['Declared outputs', 'out.json'], ['Output restriction', 'At most 4096 bytes'], ['Scratch limit', 'profile default'], ['Budget / duration', '120 cents / 300 seconds']];
  const OUTBOUND = ['Network', 'OUTBOUND ALLOWED via allow-list proxy to data.example.com:443, mirror.example.org:8443 (at most 1000 bytes)'];
  const PLANS: [string, Record<string, unknown>, string[][]][] = [
    ['plain', {}, [...head('local-cpu'), ['Network', 'none (no egress, no public download, no image build)'], ...tail]],
    ['egress', { egress }, [...head('local-cpu'), OUTBOUND, ...tail]],
    ['public fetch', { public_fetch: publicFetch }, [...head('local-cpu'), ['Network', 'PUBLIC DOWNLOAD ALLOWED of 2 files from files.example.com, cdn.example.org (at most 77 bytes, cache on)'],
      ['Public file', `a.csv, https://files.example.com/a.csv, sha256 ${sha('e')}, at most 70 bytes, input data`], ['Public file', `b.csv, https://cdn.example.org/b.csv, sha256 ${sha('f')}, at most 7 bytes, input data`], ...tail]],
    ['image build', { egress, build }, [...head('local-cpu'), OUTBOUND,
      ['Image build', 'builder builder@sha256:1, base images python@sha256:2, registry registry.example.com/team/app, push yes, hosts pypi.example.org, at most 5000 bytes, context input ctx, dockerfile Dockerfile'], ...tail]],
    ['sandbox with egress', { profile: 'agent-sandbox', sandbox, egress }, [...head('agent-sandbox'), ['Sandbox limits', 'CPU 250 millicores, memory 67108864 bytes, storage 16777216 bytes (class fast)'],
      ['Sandbox target', `cluster https://cluster.test, namespace sandbox-ns, runtime class gvisor (handler runsc), controller image ctl@sha256:${sha('4')}`],
      ...[
        'org_id=org', 'project_id=p1', 'kubeconfig=/etc/kube', `kubeconfig_sha256=${sha('1')}`,
        'context=ctx', 'server=https://cluster.test', `server_sha256=${sha('2')}`, `ca_sha256=${sha('3')}`,
        'cluster_uid=cluster-uid', 'namespace=sandbox-ns', 'namespace_uid=ns-uid', 'runtime_class=gvisor',
        'runtime_class_uid=rc-uid', 'runtime_handler=runsc', 'controller_namespace=ctl-ns', 'controller_deployment=ctl',
        'controller_uid=ctl-uid', `controller_image=ctl@sha256:${sha('4')}`, 'crd_uid=crd-uid', `crd_spec_sha256=${sha('5')}`,
        'witness_name=witness', 'witness_uid=w-uid', `witness_sha256=${sha('6')}`, 'upstream_commit=cd0761d5001baaf293460cd382ee318744d6b249',
      ].map(value => ['Sandbox target', value]),
      ['Sandbox pod network (before the egress proxy)', 'none'], OUTBOUND, ...tail]],
  ];
  it.each(PLANS)('shows the agreed lines for the %s plan', (_name, overrides, lines) => { expect(terms(overrides)).toEqual({ lines, blocked: null }); });
  // The fixtures above always enforce parity; this extra comparison runs once desktop/plan-terms.mjs is in the same checkout.
  it.skipIf(!existsSync(new URL('../../../desktop/plan-terms.mjs', import.meta.url)))('gives the same answers as the desktop module', async () => {
    const other = await desktop('plan-terms.mjs'); expect([...KNOWN_SPEC_KEYS].sort()).toEqual([...other.KNOWN_SPEC_KEYS].sort());
    const odd = [{ profile: 'ordinary-docker', docker }, { max_scratch_bytes: 2097152 }, { gpu_access: 1 }, { egress: { ...egress, bypass: true } }, { egress: 'all' }, { build: null }, { network_enabled: true }, { argv: 'python' },
      { argv: undefined }, { profile: undefined }, { docker: 'all' }, { sandbox: null }, { argv: ['x\n\u202e'] }, { 'a\nb': 1 }, { egress: { ...egress, sources: [{ host: 'h', license: 'l', source: 's\n' }] } }];
    for (const overrides of [...PLANS.map(([, value]) => value), ...odd]) {
      const plan = planOf(overrides); expect(planTermLines(plan)).toEqual(other.planTermLines(plan));
      for (const profile of ['local-cpu', 'kubernetes-opencode']) expect(reviseExecutionSpec(plan.execution_spec!, { ...edits, profile })).toEqual(other.reviseExecutionSpec(plan.execution_spec, { ...edits, profile }));
    }
  });
});
