import type { Campaign, CampaignSummary, Delegation, PendingCampaign, ResultsDigest, UnattendedAuthority, WaveDigest } from '../../api/types';
import { UserError } from '../../core/errors';
import { isDigest, isRevision, shown } from '../../core/format';
import type { Read } from '../../core/guards';
import { createStore } from '../../core/store';
import type { Scope, Workspace } from '../../session/workspace';
import { createPagedList, createRecord, requireProject, STALE_REVIEW } from '../../sync/resource';
import type { FormSpec } from '../../ui/form';
import { ACTIONS, campaignActions, decisionBody, delegationRequest, type CampaignAction } from './model';

const PAGE = 50;
export const WAVE_PAGE = 64;
export interface Review {
  read: Read<Scope>; campaign: Campaign; action: CampaignAction; revision: number; digest: string;
  /** Null when the action takes no per-run review statement. */
  delegations: { value: string; label: string }[] | null;
}

export function checkedCampaign(campaign: Campaign | null | undefined, id: string, projectId: string): Campaign & { revision: number; spec_digest: string } {
  if (campaign?.id !== id || campaign.project_id !== projectId || !isDigest(campaign.spec_digest) || !isRevision(campaign.revision)) {
    throw new UserError('The control plane did not return a matching campaign with a spec digest and revision.');
  }
  return campaign as Campaign & { revision: number; spec_digest: string };
}

export function createCampaignsController(ws: Workspace, now: () => number = Date.now) {
  const { session } = ws;
  const status = createStore<string | null>(null);
  const list = createPagedList<CampaignSummary>(ws, 'campaign', { pageSize: PAGE, check: item => typeof item?.id === 'string',
    fetch: async (page, signal) => (await session.apiFor(signal).campaigns(requireProject(ws).id, page)).campaigns });
  const delegations = createPagedList<Delegation>(ws, 'approval delegation', { pageSize: PAGE,
    fetch: async (page, signal) => (await session.apiFor(signal).approvalDelegations(requireProject(ws).id, { ...page, status: status.get() })).approval_delegations });
  const detail = createRecord<Campaign>(ws, 'campaign');
  const digest = createRecord<ResultsDigest>(ws, 'results digest');
  const wave = createRecord<WaveDigest>(ws, 'wave digest');
  const pending = createRecord<{ delegationId: string; state: string; campaigns: PendingCampaign[]; more: boolean }>(ws, 'delegation');
  const authority = createRecord<UnattendedAuthority>(ws, 'project’s unattended authority');
  const review = createStore<Review | null>(null);
  let draft: { fingerprint: string; body: ReturnType<typeof delegationRequest> } | null = null;
  ws.onClear(() => { review.set(null); draft = null; status.set(null); });

  const requireHuman = () => { if (!ws.isHuman()) throw new UserError('Only a person can approve, reject or cancel here.'); };

  async function open(id: string, signal?: AbortSignal) {
    if (detail.state.get().value?.id !== id) { detail.clear(); digest.clear(); }
    const project = requireProject(ws);
    await detail.load(async () => checkedCampaign(await session.apiFor(signal).campaign(id), id, project.id));
  }

  async function showWave(label: string, append = false, signal?: AbortSignal) {
    const project = requireProject(ws);
    const previous = append ? wave.state.get().value : null;
    if (wave.state.get().value?.wave_label !== label) wave.clear();
    await wave.load(async () => {
      const next = await session.apiFor(signal).campaignWaveDigest(project.id, label, { offset: previous?.campaigns?.length ?? 0, limit: WAVE_PAGE });
      return previous ? { ...next, campaigns: [...(previous.campaigns ?? []), ...(next.campaigns ?? [])] } : next;
    }, value => value.wave_label === label && Array.isArray(value.campaigns));
  }

  async function loadPending(delegationId: string, append = false, signal?: AbortSignal) {
    const previous = append ? pending.state.get().value?.campaigns ?? [] : [];
    if (pending.state.get().value?.delegationId !== delegationId) pending.clear();
    await pending.load(async () => {
      const response = await session.apiFor(signal).pendingCampaigns(delegationId, { offset: previous.length, limit: PAGE });
      if (response.delegation_id !== delegationId || !Array.isArray(response.campaigns)) throw new UserError('The control plane returned a different delegation.');
      return { delegationId, state: shown(response.state), campaigns: [...previous, ...response.campaigns], more: response.campaigns.length === PAGE };
    });
  }

  async function loadAuthority(signal?: AbortSignal) {
    const project = requireProject(ws);
    await authority.load(() => session.apiFor(signal).unattendedAuthority(project.id),
      view => view.project_id === project.id && Array.isArray(view.may_run_unattended) && Array.isArray(view.requires_human));
  }

  /** Always decide on a fresh read, never on the card that was already on screen. */
  async function openDecision(id: string, action: CampaignAction): Promise<void> {
    requireHuman();
    const project = requireProject(ws);
    const read = ws.reads.begin('decision');
    review.set(null);
    const listed = action === 'approve' || action === 'reapprove';
    const [campaign, page] = await Promise.all([ws.api.campaign(id),
      listed ? ws.api.approvalDelegations(project.id, { status: 'active', limit: 200 }) : null]);
    if (!read.live()) return;
    const checked = checkedCampaign(campaign, id, project.id);
    if (!campaignActions(checked).includes(action)) {
      detail.set(checked);
      throw new UserError(`This campaign is now ${shown(checked.status)}; the action no longer applies.`);
    }
    const mine = (page?.approval_delegations ?? []).filter(item => item.state === 'active' && item.terms?.review_rule &&
      item.created_by_principal_id === ws.identity()?.principalId);
    review.set({ read, campaign: checked, action, revision: checked.revision, digest: checked.spec_digest,
      delegations: page ? [{ value: '', label: 'State nothing (refused if a delegation of yours covers the reviews)' },
        { value: 'manual', label: 'Review each run manually' }, ...mine.map(item => ({ value: item.id, label: `Use my delegation ${item.id}` }))] : null });
  }

  /** Returns false if the workspace moved on while the command was in flight. */
  async function decide(input: { confirmed: boolean; reason?: string; delegation?: string }): Promise<boolean> {
    requireHuman();
    const reviewed = review.get();
    if (!reviewed?.read.live()) throw new UserError(STALE_REVIEW);
    const body = decisionBody(reviewed, input);
    const { id } = reviewed.campaign;
    const method = reviewed.action === 'reject' ? 'rejectCampaign' : reviewed.action === 'cancel' ? 'cancelCampaign' : 'approveCampaign';
    const { result, live } = await ws.command(`${method}:${id}`, body, key => ws.api[method](id, body, key), reviewed.read);
    if (!live) return false;
    review.set(null);
    wave.clear(); pending.clear(); digest.clear();
    ws.say(`Recorded for campaign ${id}: status ${shown(result?.status)}, revision ${shown(result?.revision)}.`);
    // The decision is recorded either way; a failed reload shows on the screens themselves.
    await Promise.allSettled([list.refresh(), open(id)]);
    return true;
  }

  function delegationForm(): FormSpec {
    draft = null;
    return { title: 'Sign an approval delegation', submit: 'Sign delegation',
      effect: ['Review, launch-plan, gate, module and experiment rules are not offered here; use the CLI or API for those.'],
      confirm: 'Campaigns inside these terms may be approved and spend money without asking me.',
      fields: [
        { name: 'ceiling', label: 'Budget ceiling (cents)', kind: 'integer', required: true, min: 1, max: 10000000 },
        { name: 'perRun', label: 'Per-campaign cap (cents)', kind: 'integer', required: true, min: 1, max: 10000000 },
        { name: 'providers', label: 'Allowed provider IDs (comma separated)', kind: 'text', required: true, maxLength: 2000 },
        { name: 'maxApprovals', label: 'Maximum approvals (optional)', kind: 'integer', min: 1, max: 1000 },
        { name: 'days', label: 'Days until expiry', kind: 'integer', required: true, min: 1, max: 30, initial: '7' },
        { name: 'program', label: 'Program ID (optional)', kind: 'text', maxLength: 200 },
      ],
      onSubmit: createDelegation };
  }

  async function createDelegation(input: Record<string, string>): Promise<void> {
    requireHuman();
    const project = requireProject(ws);
    // An unchanged form keeps its first expiry, so a retry after an uncertain reply repeats
    // the same command instead of signing a second delegation.
    const fingerprint = JSON.stringify(input);
    if (draft?.fingerprint !== fingerprint) draft = { fingerprint, body: delegationRequest(input, now()) };
    const { body } = draft;
    const { result, live } = await ws.command(`createApprovalDelegation:${project.id}`, body, key => ws.api.createApprovalDelegation(project.id, body, key));
    if (!live) return;
    draft = null;
    ws.say(`Delegation ${shown(result?.id)} was signed; it expires ${shown(result?.expires_at)}.`);
    await Promise.allSettled([delegations.refresh(), loadAuthority()]);
  }

  function revocationForm(item: Delegation): FormSpec {
    if (!isRevision(item.revision) || !isDigest(item.terms_digest)) throw new UserError('This delegation has no usable revision or terms digest.');
    const read = ws.reads.begin('revocation');
    const body = { expected_revision: item.revision };
    return { title: 'Revoke delegation', submit: 'Revoke delegation', confirm: 'Revoke this exact delegation.', fields: [],
      details: [['Delegation', item.id], ['Revision', String(item.revision)], ['Terms digest', item.terms_digest]],
      effect: ['Revocation is final. No further campaign can be approved under this delegation; campaigns already approved are not cancelled.'],
      async onSubmit() {
        requireHuman();
        if (!read.live()) throw new UserError(STALE_REVIEW);
        const { live } = await ws.command(`revokeApprovalDelegation:${item.id}`, body, key => ws.api.revokeApprovalDelegation(item.id, body, key), read);
        if (!live) return;
        pending.clear();
        ws.say(`Delegation ${item.id} was revoked.`);
        await Promise.allSettled([delegations.refresh(), loadAuthority()]);
      } };
  }

  return { list, detail: detail.state, digest: digest.state, wave: wave.state, delegations, pending: pending.state, authority: authority.state,
    review, status, open, showWave, loadPending, loadAuthority, openDecision, decide, delegationForm, revocationForm,
    closeDecision: () => { ws.reads.cancel('decision'); review.set(null); },
    showDigest: async (id: string) => { await digest.load(() => ws.api.campaignResultsDigest(id), value => value.campaign_id === id); },
    filterDelegations: async (value: string | null) => { status.set(value); delegations.clear(); await delegations.refresh(); },
    actionLabel: (action: CampaignAction) => ACTIONS[action].label };
}
