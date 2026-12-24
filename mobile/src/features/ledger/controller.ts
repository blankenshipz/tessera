import type { Ledger } from '../../api/types';
import { isKind, UserError } from '../../core/errors';
import type { Platform } from '../../platform/types';
import type { Workspace } from '../../session/workspace';
import { createPagedList, createRecord, requireProject, STALE_REVIEW } from '../../sync/resource';
import type { FieldSpec, FormSpec, FormValues } from '../../ui/form';
import { exportBytes } from '../experiments/model';
import * as model from './model';

const SOURCE_FIELDS: FieldSpec[] = [
  { name: 'uri', label: 'URI', kind: 'text', required: true, maxLength: 2000 },
  { name: 'quoted_passage', label: 'Quoted passage', kind: 'multiline', required: true, maxLength: 4000 },
  { name: 'content_digest', label: 'Content digest', kind: 'text', required: true, digest: true },
  { name: 'locator', label: 'Locator (optional)', kind: 'text', maxLength: 1000 },
];
const reason = (label = 'Reason', required = true): FieldSpec => ({ name: 'reason', label, kind: 'multiline', required, maxLength: 4000 });

export function createLedgerController(ws: Workspace, platform: Pick<Platform, 'shareFile'>, now: () => number = Date.now) {
  const { session } = ws;
  const studies = createPagedList<Ledger>(ws, 'study', { pageSize: 100, check: item => typeof item?.id === 'string',
    fetch: async (page, signal) => (await session.apiFor(signal).studies(requireProject(ws).id, page)).studies });
  const ledger = createRecord<Ledger>(ws, 'complete study ledger');
  const program = createRecord<Ledger>(ws, 'complete program-review context');

  async function open(id: string, signal?: AbortSignal) {
    const project = requireProject(ws); const api = session.apiFor(signal);
    if (ledger.state.get().value?.study?.id !== id) { ledger.clear(); program.clear(); }
    await ledger.load(() => api.study(id), value => model.completeStudyLedger(value, id, project.id));
    // Shown separately: its absence must not hide the study.
    await program.load(() => api.programContext(id), value => model.validProgram(value, id, project.id)).catch(error => {
      if (isKind(error, 'unauthorized')) throw error;
    });
  }

  function form(base: Ledger, spec: Omit<FormSpec, 'onSubmit'>, scope: string, build: (values: FormValues) => unknown, send: (body: unknown, key: string) => Promise<unknown>, done: string): FormSpec {
    return { ...spec, async onSubmit(values) {
      const current = ledger.state.get().value;
      if (current !== base && JSON.stringify(current) !== JSON.stringify(base)) throw new UserError(STALE_REVIEW);
      const body = build(values);
      const { live } = await ws.command(scope, body, key => send(body, key));
      if (!live) return;
      ws.say(done);
      await open(base.study.id).catch(() => {});
    } };
  }
  const describe = (finding: Ledger): [string, string][] => [['Finding', finding.id], ['Statement', finding.statement], ['Revision', String(finding.revision)],
    ['Source IDs', finding.source_ids.join(', ') || 'none'], ['Variant IDs', finding.variant_ids.join(', ') || 'none']];
  const requireOpen = (base: Ledger) => { if (base.study.status !== 'open') throw new UserError('Select an open study first.'); };
  const citationFields = (base: Ledger): FieldSpec[] => [
    { name: 'source_ids', label: 'Sources', kind: 'choices', required: true, options: model.sourceOptions(base) },
    { name: 'variant_ids', label: 'Variants', kind: 'choices', required: true, options: model.variantOptions(base) }];

  return { studies, ledger: ledger.state, program: program.state, open,
    createForm(created: (id: string) => void): FormSpec {
      const project = requireProject(ws);
      return { title: 'New study', submit: 'Create study', fields: [{ name: 'purpose', label: 'Purpose', kind: 'multiline', required: true, maxLength: 4000 },
        { name: 'protocol', label: 'Protocol', kind: 'multiline', required: true, maxLength: 4000 },
        { name: 'mode', label: 'Mode', kind: 'select', options: [{ value: 'exploratory', label: 'Exploratory' }, { value: 'confirmatory', label: 'Confirmatory' }] }],
      async onSubmit(values) {
        const body = { purpose: values.purpose, protocol: values.protocol, mode: values.mode };
        const { result, live } = await ws.command(`study:${project.id}`, body, key => ws.api.createStudy(project.id, body, key));
        if (!live) return;
        ws.say('Study recorded.');
        await studies.refresh().catch(() => {});
        if (typeof result.id === 'string') created(result.id);
      } };
    },
    variantForm(base: Ledger): FormSpec {
      requireOpen(base);
      return form(base, { title: 'Register variant', submit: 'Register variant', fields: [{ name: 'name', label: 'Name', kind: 'text', required: true, maxLength: 200 },
        { name: 'method_digest', label: 'Method digest', kind: 'text', required: true, digest: true }, { name: 'input_digest', label: 'Input digest', kind: 'text', required: true, digest: true },
        { name: 'replication_label', label: 'Replication label', kind: 'select', options: [{ value: 'unavailable', label: 'Unavailable' }, { value: 'same_pipeline', label: 'Same pipeline' }, { value: 'rerun', label: 'Rerun' }] },
        { name: 'metadata', label: 'Metadata JSON', kind: 'multiline', required: true, initial: '{}' }] },
      `variant:${base.study.id}`, model.buildVariantBody, (body, key) => ws.api.registerVariant(base.study.id, body, key), 'Variant registered.');
    },
    outcomeForm(base: Ledger, variant: Ledger): FormSpec {
      requireOpen(base);
      return form(base, { title: 'Record variant outcome', submit: 'Record outcome', details: [['Variant', variant.name], ['Revision', String(variant.revision)]],
        effect: ['These records are human assertions; no execution receipt is created.'],
        fields: [{ name: 'status', label: 'Status', kind: 'select', options: ['completed', 'failed', 'excluded', 'abandoned'].map(value => ({ value, label: value })) },
          reason('Reason (required for excluded or abandoned)', false),
          { name: 'provenance', label: 'Provenance', kind: 'select', options: [{ value: 'manual', label: 'Manual' }, { value: 'imported_unverified', label: 'Imported, unverified' }] },
          { name: 'outcome', label: 'Outcome JSON', kind: 'multiline', initial: '{}' }] },
      `outcome:${variant.id}`, values => model.buildVariantOutcomeBody(variant, values), (body, key) => ws.api.recordVariant(variant.id, body, key), 'Variant outcome recorded as a human assertion.');
    },
    closeForm(base: Ledger): FormSpec {
      if (base.study.status !== 'open' || model.hasRegisteredVariant(base)) throw new UserError('Account for every registered variant before closing the study.');
      return form(base, { title: 'Close study', submit: 'Close study', fields: [], confirm: 'Close this exact study revision.', details: [['Study', base.study.id], ['Revision', String(base.study.revision)]],
        effect: ['Closing records the study as complete. All registered variants must be accounted for before it can close.'] },
      `close-study:${base.study.id}`, () => ({ expected_revision: base.study.revision }), (body, key) => ws.api.closeStudy(base.study.id, body, key), 'Study closed.');
    },
    sourceForm: (base: Ledger): FormSpec => form(base, { title: 'Add source', submit: 'Record source', fields: SOURCE_FIELDS }, `source:${base.study.id}`,
      model.buildSourceBody, (body, key) => ws.api.createSource(base.study.id, body, key), 'Source recorded. It is not assessed yet.'),
    assessForm: (base: Ledger, source: Ledger): FormSpec => form(base, { title: 'Assess source', submit: 'Record assessment',
      details: [['Source', source.id], ['Revision', String(source.revision)], ['URI', source.uri], ['Passage', source.quoted_passage]],
      fields: [{ name: 'verdict', label: 'Verdict', kind: 'select', options: ['supported', 'unsupported', 'unverified'].map(value => ({ value, label: value })) }, reason('Reason', false)] },
    `assessment:${source.id}`, values => model.buildAssessmentBody(source, values), (body, key) => ws.api.assessSource(source.id, body, key), 'Source assessment recorded.'),
    correctForm: (base: Ledger, source: Ledger): FormSpec => form(base, { title: 'Correct source', submit: 'Record correction',
      details: [['Original source', source.id], ['Revision', String(source.revision)], ['URI', source.uri], ['Passage', source.quoted_passage]], fields: [...SOURCE_FIELDS, reason()] },
    `correction:${source.id}`, values => model.buildCorrectionBody(source, values), (body, key) => ws.api.correctSource(source.id, body, key), 'Source correction recorded. The original remains in the ledger.'),
    findingForm(base: Ledger): FormSpec {
      requireOpen(base);
      return form(base, { title: 'Propose finding', submit: 'Propose finding', fields: [{ name: 'statement', label: 'Statement', kind: 'multiline', required: true, maxLength: 4000 }, ...citationFields(base)] },
        `finding:${base.study.id}`, model.buildFindingBody, (body, key) => ws.api.createFinding(base.study.id, body, key), 'Finding proposed. It still needs human review.');
    },
    acceptForm(base: Ledger, finding: Ledger): FormSpec {
      if (!model.findingIsAcceptable(base, finding)) throw new UserError('Review the cited sources and study accounting first.');
      const reaffirm = finding.status === 'needs_review'; const title = reaffirm ? 'Reaffirm this finding' : 'Accept this finding';
      const cited = finding.source_ids.map((id: string): [string, string] => {
        const source = base.sources.find((item: Ledger) => item.id === id);
        return [`Source ${id}`, `${source.verdict} · revision ${source.revision} · ${source.uri}\n${source.quoted_passage}\n${source.assessment_reason || 'No assessment rationale recorded.'}`];
      });
      return form(base, { title, submit: title, confirm: 'I reviewed this finding and its cited sources.', details: [...describe(finding), ...cited], fields: reaffirm ? [reason('Reason for reaffirmation')] : [] },
        `finding-accept:${finding.id}`, values => (reaffirm ? model.buildReaffirmBody(finding, values) : { expected_revision: finding.revision }),
        (body, key) => (reaffirm ? ws.api.reaffirmFinding(finding.id, body, key) : ws.api.acceptFinding(finding.id, body, key)), reaffirm ? 'Finding reaffirmed.' : 'Finding accepted by a human reviewer.');
    },
    retractForm: (base: Ledger, finding: Ledger): FormSpec => form(base, { title: 'Retract finding', submit: 'Record retraction', details: describe(finding), fields: [reason('Reason for retraction')] },
      `finding-retract:${finding.id}`, values => model.buildRetractBody(finding, values), (body, key) => ws.api.retractFinding(finding.id, body, key), 'Finding retraction recorded. The original remains in the ledger.'),
    reviseForm: (base: Ledger, finding: Ledger): FormSpec => form(base, { title: 'Revise finding', submit: 'Record revision', details: describe(finding),
      fields: [{ name: 'kind', label: 'Revision kind', kind: 'select', options: [{ value: 'narrow', label: 'Narrow this finding' }, { value: 'supersede', label: 'Supersede this finding' }] },
        { name: 'statement', label: 'New statement', kind: 'multiline', required: true, maxLength: 4000 }, reason('Reason for revision'), ...citationFields(base)] },
    `finding-revise:${finding.id}`, values => model.buildFindingRevisionBody(finding, values), (body, key) => ws.api.reviseFinding(finding.id, body, key), 'Finding revision recorded.'),

    programForm(context: Ledger): FormSpec {
      // Fixed at the first submit of each distinct form, so a retry repeats the same request.
      let draft: { fingerprint: string; body: Record<string, unknown> } | null = null;
      return { title: 'Outcome 0/1 program review', submit: 'Request human review', fields: model.programFields(context),
        details: [['Study', context.study_id], ['Evidence basis', context.basis_digest]],
        effect: ['This creates a review request with the displayed immutable evidence basis. It does not generate a plan, release data bytes, reserve compute, grant authority, dispatch work, or establish scientific validity.'],
        async onSubmit(values) {
          if (program.state.get().value?.basis_digest !== context.basis_digest) throw new UserError('Program evidence changed or the selected study is no longer current. Reopen program review.');
          const fingerprint = JSON.stringify(values);
          if (draft?.fingerprint !== fingerprint) draft = { fingerprint, body: model.buildProgramBody(context, values, now()) };
          const { body } = draft;
          try {
            const { live } = await ws.command(`program-review:${context.study_id}:${values.outcome}:${values.action}`, body, key => ws.api.createDecision(body, key));
            if (!live) return;
          } catch (error) {
            if (isKind(error, 'conflict')) throw new UserError('Program evidence or proposal lineage is stale. Reinspect and author a complete replacement.');
            throw error;
          }
          ws.say('Program review request recorded for human review. It grants no data release, execution, or scientific conclusion.');
          await open(context.study_id).catch(() => {});
        } };
    },
    async exportStudy(id: string) {
      const project = requireProject(ws); const scope = ws.scope();
      const value = await ws.api.studyExport(id);
      if (!ws.current(scope)) return;
      const bytes = exportBytes(value, model.completeStudyLedger(value, id, project.id), 'complete study ledger');
      if (await platform.shareFile(`tessera-study-${id}.json`, bytes, 'application/json', () => ws.current(scope))) ws.say('Study ledger handed to the share sheet.');
    } };
}
