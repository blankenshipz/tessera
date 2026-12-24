import type { Ledger } from '../../api/types';
import { UserError } from '../../core/errors';
import { isRevision } from '../../core/format';
import type { Platform } from '../../platform/types';
import type { Workspace } from '../../session/workspace';
import { createPagedList, createRecord, requireProject, STALE_REVIEW } from '../../sync/resource';
import type { FieldSpec, FormSpec, FormValues } from '../../ui/form';
import { completeExperimentLedger } from './ledgerCheck';
import * as model from './model';

type Execute = (key: string) => Promise<unknown>;

export function createExperimentsController(ws: Workspace, platform: Pick<Platform, 'shareFile'>) {
  const { session } = ws;
  const experiments = createPagedList<Ledger>(ws, 'experiment', { pageSize: 100, check: item => typeof item?.id === 'string',
    fetch: async (page, signal) => (await session.apiFor(signal).experiments(requireProject(ws).id, page)).experiments });
  const ledger = createRecord<Ledger>(ws, 'complete experiment ledger');

  async function open(id: string, signal?: AbortSignal) {
    const project = requireProject(ws);
    if (ledger.state.get().value?.experiment?.id !== id) ledger.clear();
    await ledger.load(() => session.apiFor(signal).experiment(id), value =>
      completeExperimentLedger(value, { id, current_design_revision: value?.experiment?.current_design_revision }, project));
  }

  /** A form bound to the ledger it was opened from. If that ledger was replaced since, the
   * command is refused and nothing is sent. */
  function form(base: Ledger, spec: Omit<FormSpec, 'onSubmit'>, scope: string, build: (values: FormValues) => unknown, send: (body: unknown) => Execute, done: string): FormSpec {
    const revision = JSON.stringify(base);
    return { ...spec, async onSubmit(values) {
      const now = ledger.state.get().value;
      if (now !== base && JSON.stringify(now) !== revision) throw new UserError(STALE_REVIEW);
      const body = build(values);
      const { live } = await ws.command(scope, body, send(body));
      if (!live) return;
      ws.say(done);
      await open(base.experiment.id).catch(() => {});
    } };
  }
  const reasonField: FieldSpec = { name: 'reason', label: 'Reason', kind: 'multiline', required: true, maxLength: 4000 };

  return { experiments, ledger: ledger.state, open,
    createForm(created: (id: string) => void): FormSpec {
      const project = requireProject(ws);
      return { title: 'Register experiment design', submit: 'Record design', fields: model.designFields(null),
        effect: ['This records a design only. It does not approve a plan, issue a grant, admit, dispatch, or run work.'],
        async onSubmit(values) {
          const body = model.buildDesignBody(values, null);
          const { result, live } = await ws.command(`create-experiment:${project.id}`, body, key => ws.api.createExperiment(project.id, body, key));
          if (!live) return;
          ws.say('Experiment design recorded. A design revision does not approve, admit, dispatch, or run work.');
          await experiments.refresh().catch(() => {});
          if (typeof result.id === 'string') created(result.id);
        } };
    },
    reviseForm(base: Ledger): FormSpec {
      const { experiment } = base;
      return form(base, { title: `Revise experiment design revision ${experiment.current_design_revision}`, submit: 'Record revised design', fields: model.designFields(experiment.design),
        effect: ['This records a design only. It does not approve a plan, issue a grant, admit, dispatch, or run work.'] },
      `revise-experiment:${experiment.id}`, values => model.buildDesignBody(values, experiment.current_design_revision),
      body => key => ws.api.reviseExperiment(experiment.id, body, key), 'Experiment design recorded. A design revision does not approve, admit, dispatch, or run work.');
    },
    admissionForm(base: Ledger, variant: Ledger): FormSpec {
      if (!isRevision(variant.revision)) throw new UserError('Refresh the selected variant before admission.');
      const revision = base.experiment.current_design_revision;
      return form(base, { title: 'Admit execution attempt', submit: 'Record admission',
        details: [['Variant', variant.name], ['Design revision', String(revision)], ['Task', variant.execution_task_id], ['Immutable plan', variant.execution_plan_digest]],
        effect: ['Admission binds one existing active grant to this immutable variant before a package can be returned. It does not prepare a package, dispatch, or run work. Plan approval is not a grant.'],
        fields: [{ name: 'grant_id', label: 'Active matching execution grant ID', kind: 'text', required: true, maxLength: 200 }] },
      `admit-attempt:${variant.id}`, values => model.buildAdmissionBody(variant, revision, values), body => key => ws.api.admitExperimentAttempt(variant.id, body, key),
      'Execution admission recorded. No package was returned, dispatch authorized, or run started.');
    },
    dispatchForm(base: Ledger, attempt: Ledger): FormSpec {
      return form(base, { title: 'Authorize Kubernetes dispatch', submit: 'Authorize dispatch', confirm: 'I reviewed this exact target and package.',
        details: [['Attempt', attempt.id], ['Package', String(attempt.package_digest)], ['Revision', String(attempt.revision)]],
        effect: ['This creates a target-bound dispatch record only after a package exists. It makes no Kubernetes call and does not prove a run started.'],
        fields: [{ name: 'target_digest', label: 'Approved target digest', kind: 'text', required: true, digest: true }] },
      `dispatch-attempt:${attempt.id}`, values => model.buildDispatchBody(attempt, values), body => key => ws.api.dispatchAdmittedAttempt(attempt.id, body, key),
      'Kubernetes dispatch authorization recorded. It does not prove that a worker claimed or ran the package.');
    },
    outcomeForm(base: Ledger, attempt: Ledger): FormSpec {
      return form(base, { title: 'Record admitted-attempt outcome', submit: 'Record outcome', details: [['Attempt', attempt.id], ['Revision', String(attempt.revision)]],
        effect: ['This is a human accounting record. A successful outcome is not a scientific conclusion.'],
        fields: [{ name: 'outcome', label: 'Outcome', kind: 'select', options: [{ value: 'unknown', label: 'Unknown' }, { value: 'failed', label: 'Failed' },
          { value: 'cancelled', label: 'Cancelled (requires confirmed termination)' }, { value: 'succeeded', label: 'Succeeded (requires confirmed termination)' }] },
        { ...reasonField, required: false, label: 'Reason (required except succeeded)' }] },
      `resolve-attempt:${attempt.id}`, values => model.buildOutcomeBody(attempt, values), body => key => ws.api.resolveAdmittedAttempt(attempt.id, body, key),
      'Human admitted-attempt outcome recorded. It does not establish scientific success.');
    },
    measurementForm(base: Ledger, attempt: Ledger): FormSpec {
      return form(base, { title: 'Record measurement', submit: 'Record measurement', details: [['Attempt', attempt.id], ['Revision', String(attempt.revision)]],
        fields: [{ name: 'name', label: 'Name', kind: 'text', required: true, maxLength: 200 }, { name: 'value', label: 'Value JSON object', kind: 'multiline', required: true, initial: '{}' },
          { name: 'artifact_id', label: 'Already-linked artifact ID (optional)', kind: 'text', maxLength: 200 }] },
      `measurement:${attempt.id}`, values => model.buildMeasurementBody(attempt, values), body => key => ws.api.recordMeasurement(attempt.id, body, key),
      'Measurement recorded as evidence metadata. It does not establish scientific validity.');
    },
    artifactLinkForm(base: Ledger, attempt: Ledger): FormSpec {
      return form(base, { title: 'Link retained artifact evidence', submit: 'Link evidence', details: [['Attempt', attempt.id], ['Revision', String(attempt.revision)]],
        effect: ["The control plane verifies that each artifact belongs to this attempt's provenance and retained custody. Linking does not release bytes, accept a result, or establish scientific validity."],
        fields: [{ name: 'artifact_ids', label: 'Artifact IDs (one per line)', kind: 'multiline', required: true }] },
      `link-attempt-artifacts:${attempt.id}`, values => model.buildArtifactLinkBody(attempt, values), body => key => ws.api.linkAttemptArtifacts(attempt.id, body, key),
      'Artifact evidence links recorded. Bytes remain subject to separate released-manifest custody.');
    },
    conclusionForm(base: Ledger, conclusion: Ledger | null): FormSpec {
      const { experiment } = base;
      return form(base, { title: conclusion ? `Revise draft conclusion ${conclusion.id}` : 'Author conclusion', submit: conclusion ? 'Save revised draft' : 'Save draft',
        effect: ['A reviewed conclusion is a human interpretation, not scientific validation or execution authority.'],
        details: [['Design snapshot revision', String(conclusion?.design_revision ?? experiment.current_design_revision)]],
        fields: [{ name: 'statement', label: 'Statement', kind: 'multiline', required: true, maxLength: 4000, initial: conclusion?.statement ?? '' },
          { name: 'evidence', label: 'Linked evidence', kind: 'choices', required: true, options: model.evidenceOptions(base), initial: model.evidenceKeys(conclusion) }] },
      conclusion ? `update-conclusion:${conclusion.id}` : `create-conclusion:${experiment.id}`, values => model.buildConclusionBody(base, conclusion, values),
      body => key => (conclusion ? ws.api.updateConclusion(conclusion.id, body, key) : ws.api.createConclusion(experiment.id, body, key)),
      'Conclusion draft recorded with linked evidence. It remains distinct from execution and scientific validity.');
    },
    reviewForm(base: Ledger, conclusion: Ledger): FormSpec {
      return form(base, { title: 'Review conclusion', submit: 'Record human review', confirm: 'I reviewed this exact conclusion and its evidence.', fields: [],
        details: [['Conclusion', conclusion.id], ['Statement', conclusion.statement], ['Revision', String(conclusion.revision)]],
        effect: ['Human review records an interpretation; it does not establish scientific success.'] },
      `review-conclusion:${conclusion.id}`, () => ({ expected_revision: conclusion.revision, design_revision: conclusion.design_revision }),
      body => key => ws.api.reviewConclusion(conclusion.id, body, key), 'Human conclusion review recorded. It does not establish scientific success.');
    },
    amendmentForm(base: Ledger, conclusion: Ledger): FormSpec {
      return form(base, { title: 'Amend reviewed conclusion', submit: 'Record amendment', details: [['Conclusion', conclusion.id], ['Revision', String(conclusion.revision)]],
        effect: ['The original will remain immutable.'],
        fields: [{ name: 'relation', label: 'Relationship', kind: 'select', options: [{ value: 'supersedes', label: 'Supersedes' }, { value: 'retracts', label: 'Retracts' }] }, reasonField] },
      `amend-conclusion:${conclusion.id}`, values => model.buildAmendmentBody(conclusion, values), body => key => ws.api.amendConclusion(conclusion.id, body, key),
      'Conclusion amendment recorded. The reviewed conclusion and evidence remain preserved.');
    },
    async exportExperiment(id: string) {
      const scope = ws.scope();
      const value = await ws.api.experimentExport(id);
      if (!ws.current(scope)) return;
      const bytes = model.exportBytes(value, value?.experiment?.id === id, 'experiment export');
      if (await platform.shareFile(`tessera-experiment-${id}.json`, bytes, 'application/json', () => ws.current(scope))) ws.say('Experiment export handed to the share sheet.');
    } };
}
