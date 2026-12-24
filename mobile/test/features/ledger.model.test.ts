import { describe, expect, it } from 'vitest';
import * as model from '../../src/features/ledger/model';
import { digest } from '../fakes';

const NOW = Date.UTC(2030, 0, 1);
const record = { id: 'r1', revision: 4 };
const cited = { source_ids: 's1\ns2', variant_ids: 'v1' };
const citedBody = { source_ids: ['s1', 's2'], variant_ids: ['v1'] };

describe('ledger command bodies', () => {
  it('registers a variant with parsed metadata', () => {
    const values = { name: 'Base', method_digest: digest(), input_digest: digest('b'), metadata: '{"seed":1}', replication_label: 'rerun', extra: 'x' };
    expect(model.buildVariantBody(values)).toEqual({ name: 'Base', method_digest: digest(), input_digest: digest('b'), metadata: { seed: 1 }, replication_label: 'rerun' });
    for (const metadata of ['', '[]', '7', '{']) expect(() => model.buildVariantBody({ ...values, metadata })).toThrow('Metadata must be a JSON object');
  });
  it('records an outcome, and requires a reason to exclude or abandon', () => {
    expect(model.buildVariantOutcomeBody(record, { status: 'completed', provenance: 'manual', reason: ' ', outcome: '{"loss":0.5}' })).toEqual({ expected_revision: 4, status: 'completed', reason: null, outcome: { loss: 0.5 }, provenance: 'manual' });
    expect(model.buildVariantOutcomeBody(record, { status: 'excluded', provenance: 'manual', reason: ' leak ', outcome: '' })).toEqual({ expected_revision: 4, status: 'excluded', reason: 'leak', outcome: null, provenance: 'manual' });
    for (const status of ['excluded', 'abandoned']) expect(() => model.buildVariantOutcomeBody(record, { status, provenance: 'manual', reason: ' ' })).toThrow('requires a reason');
    expect(() => model.buildVariantOutcomeBody(record, { status: 'registered' })).toThrow('Choose an outcome status');
  });
  it('records, assesses and corrects a source', () => {
    const values = { uri: 'https://example.test/paper', quoted_passage: 'Text', content_digest: digest(), locator: ' ' };
    const source = { uri: values.uri, quoted_passage: 'Text', content_digest: digest(), locator: null };
    expect(model.buildSourceBody(values)).toEqual(source);
    expect(model.buildAssessmentBody(record, { verdict: 'supported', reason: '' })).toEqual({ expected_revision: 4, verdict: 'supported', reason: null });
    expect(model.buildCorrectionBody(record, { ...values, locator: 'p. 3', reason: ' typo ' })).toEqual({ ...source, locator: 'p. 3', expected_revision: 4, reason: 'typo' });
    expect(() => model.buildCorrectionBody(record, { ...values, reason: ' ' })).toThrow('requires a reason');
  });
  it('proposes, reaffirms, retracts and revises a finding', () => {
    expect(model.buildFindingBody({ statement: 'It holds', ...cited })).toEqual({ statement: 'It holds', ...citedBody });
    expect(model.buildReaffirmBody(record, { reason: ' checked ' })).toEqual({ expected_revision: 4, reason: 'checked' });
    expect(model.buildRetractBody(record, { reason: ' wrong ' })).toEqual({ expected_revision: 4, reason: 'wrong' });
    const revision = { kind: 'narrow', reason: ' scope ', statement: ' It holds here ', ...cited };
    expect(model.buildFindingRevisionBody(record, revision)).toEqual({ expected_revision: 4, kind: 'narrow', reason: 'scope', statement: 'It holds here', ...citedBody });
    expect(() => model.buildReaffirmBody(record, {})).toThrow('requires a reason');
    expect(() => model.buildRetractBody(record, { reason: ' ' })).toThrow('requires a reason');
    expect(() => model.buildFindingRevisionBody(record, { ...revision, kind: 'widen' })).toThrow('Choose a revision kind');
    expect(() => model.buildFindingRevisionBody(record, { ...revision, statement: ' ' })).toThrow('requires a statement');
  });
  it('bounds citations to between 1 and 200 of each', () => {
    const ids = (count: number) => Array.from({ length: count }, (_item, index) => `s${index}`).join('\n');
    expect(model.buildFindingBody({ statement: 'x', source_ids: ids(200), variant_ids: 'v1' }).source_ids).toHaveLength(200);
    for (const change of [{ source_ids: '' }, { variant_ids: '' }, { source_ids: ids(201) }]) expect(() => model.buildFindingBody({ statement: 'x', ...cited, ...change })).toThrow('between 1 and 200');
  });
});

describe('accepting a finding', () => {
  const source = { id: 's1', verdict: 'supported', superseded_at: null }; const finding = { status: 'candidate', source_ids: ['s1'] };
  const ledger = (study: object, sources: object[] = [source], variants: object[] = []) => ({ study, sources, variants });
  it('needs supported, current sources', () => {
    const study = { mode: 'exploratory', status: 'open' };
    expect(model.findingIsAcceptable(ledger(study), finding)).toBe(true);
    for (const change of [{ verdict: 'unverified' }, { superseded_at: '2030-01-01' }, { id: 's9' }]) expect(model.findingIsAcceptable(ledger(study, [{ ...source, ...change }]), finding)).toBe(false);
    for (const change of [{ status: 'accepted' }, { source_ids: [] }]) expect(model.findingIsAcceptable(ledger(study), { ...finding, ...change })).toBe(false);
  });
  it('needs a closed and accounted confirmatory study', () => {
    expect(model.findingIsAcceptable(ledger({ mode: 'confirmatory', status: 'open' }), finding)).toBe(false);
    expect(model.findingIsAcceptable(ledger({ mode: 'confirmatory', status: 'closed' }, [source], [{ status: 'registered' }]), finding)).toBe(false);
    expect(model.findingIsAcceptable(ledger({ mode: 'confirmatory', status: 'closed' }, [source], [{ status: 'completed' }]), finding)).toBe(true);
  });
});

describe('program review body', () => {
  const review = (id: string, action: string, head = false) => ({ id, is_proposal_head: head, scope: { outcome: 'outcome_0', action } });
  const program = { study_id: 'st1', project_id: 'proj1', basis_digest: digest(), basis: {}, condition_catalog: { outcome_0: ['control', 'noise'], outcome_1: ['other'] },
    reviews: [review('p1', 'plan', true), review('p2', 'plan'), review('u1', 'source_use'), review('u2', 'source_use')] };
  const envelope = { project_id: 'proj1', task_id: null, expires_at: '2030-01-01T01:00:00.000Z', priority: 50 };
  const scope = { type: 'research_program', version: 1, study_id: 'st1', outcome: 'outcome_0', basis_digest: digest(), reason: 'why' };
  const BRIEF = ['objective', 'hypothesis', 'success_gate', 'failure_gate', 'stop_gate', 'target_domain', 'provenance_policy',
    'dataset_recommendation', 'representation_recommendation', 'split_recommendation', 'metric_recommendation', 'uncertainty'];
  const brief = Object.fromEntries(BRIEF.map(name => [name, `${name} text`]));
  const base = { outcome: 'outcome_0', reason: ' why ' };
  const plan = { ...base, action: 'plan', ...brief, resources: 'one laptop', plan_sources: 's1\ns2', budget_cents: '0', max_wall_seconds: '60', max_gpu_hours: '0.5', target: 'local_cpu', missing_prerequisites: ' data \n\n review ',
    'condition:control': 'selected', 'rationale:control': 'needed', 'variants:control': 'v1', 'condition:noise': 'deferred', 'rationale:noise': 'later', 'variants:noise': '' };

  it('builds a plan that supersedes the proposal head', () => {
    expect(model.buildProgramBody(program, plan, NOW)).toEqual({ ...envelope, kind: 'direction', scope: { ...scope, action: 'plan', supersedes_id: 'p1',
      brief: { ...brief, data_source_ids: ['s1', 's2'], compute: { budget_cents: 0, max_wall_seconds: 60, max_gpu_hours: 0.5, target: 'local_cpu', resources: 'one laptop' }, missing_prerequisites: ['data', 'review'] },
      conditions: { control: { disposition: 'selected', rationale: 'needed', variant_ids: ['v1'] }, noise: { disposition: 'deferred', rationale: 'later', variant_ids: [] } } } });
  });
  it.each([{ objective: ' ' }, { resources: '' }, { plan_sources: '' }, { budget_cents: '-1' }, { budget_cents: '1.5' }, { max_wall_seconds: '0' }, { max_gpu_hours: 'x' }])('refuses a plan with %j', change => {
    expect(() => model.buildProgramBody(program, { ...plan, ...change }, NOW)).toThrow('Complete every scientific-brief field');
  });
  it.each([{ 'rationale:control': '' }, { 'variants:control': '' }, { 'variants:noise': 'v1' }, { 'condition:noise': 'maybe' }])('refuses a condition with %j', change => {
    expect(() => model.buildProgramBody(program, { ...plan, ...change }, NOW)).toThrow('needs a rationale');
  });
  it('asks for source use as an access decision that supersedes the latest review', () => {
    const values = { ...base, action: 'source_use', use_sources: 's1', intended_use: ' training ' };
    expect(model.buildProgramBody(program, values, NOW)).toEqual({ ...envelope, kind: 'access', scope: { ...scope, action: 'source_use', supersedes_id: 'u2', source_ids: ['s1'], intended_use: 'training' } });
    for (const change of [{ use_sources: '' }, { intended_use: ' ' }]) expect(() => model.buildProgramBody(program, { ...values, ...change }, NOW)).toThrow('Select the registered sources');
  });
  it('requires finding evidence to go, and not to stop', () => {
    const values = { ...base, action: 'go_no_go', recommendation: 'go', finding_ids: 'f1' };
    expect(model.buildProgramBody(program, values, NOW)).toEqual({ ...envelope, kind: 'direction', scope: { ...scope, action: 'go_no_go', supersedes_id: null, recommendation: 'go', finding_ids: ['f1'] } });
    expect(() => model.buildProgramBody(program, { ...values, finding_ids: '' }, NOW)).toThrow('go requires');
    expect(model.buildProgramBody(program, { ...values, recommendation: 'no_go', finding_ids: '' }, NOW).scope).toMatchObject({ recommendation: 'no_go', finding_ids: [] });
  });
  it.each([{ outcome: 'outcome_2' }, { action: 'dispatch' }, { reason: ' ' }])('refuses %j', change => {
    expect(() => model.buildProgramBody(program, { ...plan, ...change }, NOW)).toThrow('Choose an outcome and action');
  });
});
