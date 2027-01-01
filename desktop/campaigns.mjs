/** Campaigns and approvals view. Reads and human commands go through the typed bridge
 * only; every API value is written as text. Nothing here approves on its own: a person
 * confirms the exact spec digest that was read immediately before the command.
 */
import { cents, createFence, createReads, isDigest, isRevision, shown, table } from './view-tools.mjs';

const PAGE = 50;
const WAVE_PAGE = 64;
const FINISHED = ['succeeded', 'stopped', 'failed', 'cancelled'];
const ACTIONS = {
  approve: { label: 'Review approval', title: 'Approve campaign', submit: 'Approve this exact spec' },
  reapprove: { label: 'Review re-approval', title: 'Re-approve campaign', submit: 'Re-approve this exact spec' },
  cleanup: { label: 'Review cleanup re-approval', title: 'Re-approve for cleanup', submit: 'Re-approve cleanup of this exact spec' },
  resume: { label: 'Review re-approval to resume', title: 'Re-approve blocked campaign', submit: 'Re-approve and allow spending' },
  reject: { label: 'Review rejection', title: 'Reject campaign', submit: 'Reject this campaign' },
  cancel: { label: 'Review cancellation', title: 'Cancel campaign', submit: 'Request cancellation' },
};
export const EFFECTS = {
  approve: 'Approval authorizes the control plane to run this spec and spend up to its budget cap. It is not proof that anything ran.',
  reapprove: 'The earlier approval lapsed. Re-approval lets this spec continue under the same cap. If the first approval stated unlock requirements, restate them with the CLI; this screen cannot.',
  cleanup: 'This lets the platform finish observation and cleanup of a campaign that is being cancelled. It does not start new stages.',
  resume: 'This campaign is blocked, not cancelled. Re-approval may resume it: the control plane can start its remaining stages and spend up to its budget cap. To end it instead, request cancellation.',
  reject: 'Rejection ends a campaign that was never approved. The control plane records it as a cancellation whose reason starts with “Rejected:”.',
  cancel: 'Cancellation is a request. Running attempts stay unresolved until their termination is observed; settled cost is not refunded.',
};

/** The human actions the control plane accepts for a campaign status. */
export function campaignActions(campaign) {
  const status = campaign?.status;
  if (status === 'submitted') return ['approve', 'reject'];
  if (status === 'paused_delegation_lapsed') return ['reapprove', 'cancel'];
  // A block during a cancellation only ever returns to that cancellation. Any other block,
  // such as the runner's breaker, can resume forward work once a person re-approves.
  if (status === 'blocked') return [String(campaign.stop_reason || '').startsWith('cancel:') ? 'cleanup' : 'resume', 'cancel'];
  if (status === 'cancel_requested') return ['cleanup'];
  return ['running', 'stopping'].includes(status) ? ['cancel'] : [];
}

/** One row per recorded stage, with its newest attempt and the settled cost of all of them. */
export function stageRows(detail) {
  const attempts = Array.isArray(detail?.attempts) ? detail.attempts : [];
  return (Array.isArray(detail?.stages) ? detail.stages : []).map(stage => {
    const own = attempts.filter(item => item.stage_key === stage.stage_key);
    const last = own.reduce((newest, item) => (!newest || item.attempt > newest.attempt ? item : newest), null);
    const settled = own.reduce((sum, item) => sum + (item.settled_cents ?? 0), 0);
    const declared = detail.spec?.stages?.find?.(item => item.key === stage.stage_key);
    return [stage.stage_key, stage.status, stage.provider_id ?? declared?.provider, stage.attempts_used,
      last ? `${last.attempt}: ${last.status}` : 'no attempt', last?.failure_class ?? 'none', cents(settled), stage.updated_at];
  });
}

function metricsText(metrics) {
  const entries = Object.entries(metrics ?? {});
  return entries.length ? entries.map(([name, value]) => `${name}=${value}`).join(', ') : 'none recorded';
}

export function digestRows(digest) {
  return (Array.isArray(digest?.stages) ? digest.stages : []).map(stage => [stage.stage_key, stage.status,
    metricsText(stage.final_metrics) + (stage.metrics_truncated ? ' (truncated)' : ''),
    stage.failure_origin ? `${stage.failure_origin} (${stage.failure_class ?? 'no class'})` : 'none',
    stage.attempt_count, stage.output_count, cents(stage.cost_cents)]);
}

/** The exact command body for a reviewed campaign. Throws unless the person confirmed. */
export function decisionBody(review, { confirmed, reason = '', delegation = '' }) {
  if (!confirmed) throw new Error('Confirm the displayed spec digest first.');
  if (['reject', 'cancel'].includes(review.action)) {
    if (!reason.trim()) throw new Error('Give a reason.');
    return { expected_revision: review.revision, reason: reason.trim() };
  }
  const body = { expected_revision: review.revision, expected_spec_digest: review.digest };
  if (delegation === 'manual') body.no_review_delegation = true;
  else if (delegation) body.review_delegation_id = delegation;
  return body;
}

/** A delegation request from text inputs; `now` is fixed by the caller so a retry can be exact. */
export function delegationRequest(input, now) {
  const whole = (value, name, max) => {
    const number = Number(value);
    if (!String(value).trim() || !Number.isSafeInteger(number) || number < 1 || number > max) {
      throw new Error(`${name} must be a whole number from 1 to ${max}.`);
    }
    return number;
  };
  const terms = { budget_ceiling_cents: whole(input.ceiling, 'Budget ceiling', 10000000),
    per_run_cap_cents: whole(input.perRun, 'Per-campaign cap', 10000000),
    allowed_providers: [...new Set(String(input.providers).split(/[\s,]+/).filter(Boolean))] };
  if (terms.per_run_cap_cents > terms.budget_ceiling_cents) throw new Error('The per-campaign cap cannot exceed the budget ceiling.');
  if (!terms.allowed_providers.length || terms.allowed_providers.length > 16) throw new Error('List 1 to 16 provider IDs.');
  if (String(input.maxApprovals ?? '').trim()) terms.max_approvals = whole(input.maxApprovals, 'Maximum approvals', 1000);
  if (String(input.program ?? '').trim()) terms.program_id = String(input.program).trim();
  const days = whole(input.days, 'Days until expiry', 30);
  return { terms, expires_at: new Date(now + days * 86400000).toISOString() };
}

export function createCampaignsView(tools) {
  const { api, $, element, recordFields, disclosure, guarded, command, notice, canMutate, scope, current, identity } = tools;
  const isHuman = () => identity()?.role === 'human';
  const fence = createFence(() => canMutate() && isHuman());
  const reads = createReads({ scope, current });
  let offset = 0; let delegationOffset = 0; let selected = null;
  let review = null; let revocation = null; let draft = null;

  const muted = text => element('p', text, 'muted');
  const act = (group, label, handler, mutation = true) => {
    const button = element('button', label); button.type = 'button';
    button.addEventListener('click', () => guarded(handler));
    return mutation ? fence.add(group, button) : button;
  };
  const checked = (campaign, id, project) => {
    if (campaign?.id !== id || campaign.project_id !== project.id || !isDigest(campaign.spec_digest) || !isRevision(campaign.revision)) {
      throw new Error('The control plane did not return a matching campaign with a spec digest and revision.');
    }
    return campaign;
  };

  async function loadList(append = false) {
    const read = reads.begin('list');
    if (!append) offset = 0;
    const response = await api.campaigns(read.connectionId, read.project.id, { offset, limit: PAGE });
    if (!read.live()) return;
    if (!Array.isArray(response?.campaigns)) throw new Error('The control plane did not return a campaign list.');
    if (!append) $('campaign-list').replaceChildren();
    for (const campaign of response.campaigns) {
      const card = element('article', undefined, 'card');
      card.append(element('span', shown(campaign.status), 'tag'), element('h3', shown(campaign.id)),
        element('p', `Cap ${cents(campaign.budget_cap_cents)} · held ${cents(campaign.held_cents)} · settled ${cents(campaign.settled_cents)}`),
        muted(`Submitted ${shown(campaign.created_at)}`));
      if (campaign.stop_reason) card.append(element('p', `Stop reason: ${campaign.stop_reason}`));
      if (campaign.waiting) card.append(element('p', `Waiting: ${shown(campaign.waiting)}`));
      card.append(act('list', 'Open campaign', () => open(campaign.id), false));
      $('campaign-list').append(card);
    }
    offset += response.campaigns.length;
    $('campaigns-more').hidden = response.campaigns.length < PAGE;
    if (!offset) $('campaign-list').append(muted('No campaigns are recorded in this project. Submitted campaigns appear here for review. This app does not submit them.'));
  }

  async function open(id) {
    const read = reads.begin('detail');
    selected = id; reads.begin('digest'); $('campaign-digest').replaceChildren();
    $('campaign-detail').replaceChildren(muted('Loading campaign…'));
    let campaign;
    try { campaign = checked(await api.campaign(read.connectionId, id), id, read.project); } catch (error) {
      if (!read.live()) return;
      $('campaign-detail').replaceChildren(muted('Could not load this campaign. Refresh to retry.'));
      throw error;
    }
    if (read.live()) renderDetail(campaign);
  }

  function renderDetail(campaign) {
    fence.reset('detail');
    const box = $('campaign-detail');
    box.replaceChildren(element('h3', shown(campaign.spec?.name ?? campaign.id)), recordFields([
      ['Campaign', campaign.id], ['Status', shown(campaign.status)], ['Revision', campaign.revision],
      ['Spec digest', campaign.spec_digest], ['Budget cap', cents(campaign.budget_cap_cents)],
      ['Held / settled', `${cents(campaign.held_cents)} / ${cents(campaign.settled_cents)}`],
      ['Submitted by', shown(campaign.submitted_by_principal_id)], ['Stop reason', shown(campaign.stop_reason)],
      ['Active approval', campaign.approval ? `${campaign.approval.id} · expires ${shown(campaign.approval.expires_at)}` : 'none']]));
    const actions = element('div', undefined, 'decision-actions');
    for (const action of campaignActions(campaign)) actions.append(act('detail', ACTIONS[action].label, () => openDecision(campaign.id, action)));
    if (!FINISHED.includes(campaign.status) && !isHuman()) box.append(muted('Only a person can approve, reject or cancel here.'));
    const views = element('div', undefined, 'view-switch');
    views.append(act('detail', 'Show results digest', () => showDigest(campaign.id), false));
    const wave = campaign.spec?.metadata?.wave_label;
    if (typeof wave === 'string') views.append(act('detail', `Show wave ${wave}`, () => showWave(wave), false));
    box.append(actions, views);
    const waiting = campaign.pending_human_approval ?? [];
    if (waiting.length) {
      const list = element('ul');
      for (const item of waiting) list.append(element('li', [item.kind, item.stage_key, item.awaiting].filter(Boolean).join(' · ')));
      box.append(element('h4', 'Waiting for a person'), list);
    }
    const rows = stageRows(campaign);
    box.append(rows.length ? table(element, 'Stages', ['Stage', 'Status', 'Provider', 'Attempts used', 'Newest attempt', 'Failure class', 'Settled', 'Updated'], rows)
      : muted('No stages are recorded.'),
    disclosure('Retry policy', element('pre', JSON.stringify(campaign.infra_retry_policy ?? [], null, 2))),
    disclosure('Exact campaign spec', element('pre', JSON.stringify(campaign.spec ?? null, null, 2))));
  }

  const digestTable = digest => table(element, 'Results by stage',
    ['Stage', 'Status', 'Final metrics', 'Failure origin', 'Attempts', 'Outputs', 'Cost'], digestRows(digest));

  async function showDigest(id) {
    const read = reads.begin('digest');
    const digest = await api.campaignResultsDigest(read.connectionId, id);
    if (!read.live() || selected !== id) return;
    if (digest?.campaign_id !== id) throw new Error('The control plane returned a different results digest.');
    $('campaign-digest').replaceChildren(element('h3', 'Results digest'),
      element('p', `${shown(digest.status)} · settled ${cents(digest.total_cost_cents)} · held ${cents(digest.held_cents)} · failure origin ${digest.failure_origin ?? 'none'}`),
      muted(digest.source === 'receipt' ? `Read from the verified receipt ${shown(digest.receipt_digest)}.` : 'Read from recorded stage state; there is no verified receipt.'),
      digestTable(digest), muted('Reported metrics are not a scientific verdict.'));
  }

  async function showWave(label, from = 0) {
    const read = reads.begin('wave');
    const wave = await api.campaignWaveDigest(read.connectionId, read.project.id, label, { offset: from, limit: WAVE_PAGE });
    if (!read.live()) return;
    if (wave?.wave_label !== label || !Array.isArray(wave.campaigns)) throw new Error('The control plane returned a different wave digest.');
    $('campaign-wave-label').value = label;
    const box = $('campaign-wave-digest');
    if (from === 0) {
      box.replaceChildren(element('h3', `Wave ${label}`), recordFields([
        ['Campaigns', wave.campaign_count], ['By status', metricsText(wave.status_counts)], ['Finished', wave.finished ? 'yes' : 'no'],
        ['Settled / held / caps', `${cents(wave.total_cost_cents)} / ${cents(wave.held_cents)} / ${cents(wave.budget_cap_cents)}`]]));
    }
    for (const digest of wave.campaigns) {
      const heading = [digest.name, digest.campaign_id, digest.arm && `arm ${digest.arm}`,
        digest.seed !== undefined && `seed ${digest.seed}`, digest.status].filter(Boolean).join(' · ');
      box.append(disclosure(heading, digest.error ? element('p', `No results: ${digest.error}`) : digestTable(digest),
        act('wave', 'Open campaign', () => open(digest.campaign_id), false)));
    }
    if (wave.truncated && wave.campaigns.length) {
      const more = act('wave', 'More campaigns in this wave', async () => { await showWave(label, from + wave.campaigns.length); more.hidden = true; }, false);
      box.append(more);
    }
  }

  async function openDecision(id, action) {
    const read = reads.begin('decision');
    review = null;
    // Always decide on a fresh read, never on the card that was already on screen.
    const [campaign, listed] = await Promise.all([api.campaign(read.connectionId, id),
      ['approve', 'reapprove'].includes(action) ? api.approvalDelegations(read.connectionId, read.project.id, { status: 'active', limit: 200 }) : null]);
    if (!read.live()) return;
    checked(campaign, id, read.project);
    if (!campaignActions(campaign).includes(action)) {
      renderDetail(campaign);
      throw new Error(`This campaign is now ${campaign.status}; the action no longer applies.`);
    }
    review = { ...read, id, action, revision: campaign.revision, digest: campaign.spec_digest };
    $('campaign-decision-heading').textContent = ACTIONS[action].title;
    $('campaign-decision-digest').textContent = campaign.spec_digest;
    $('campaign-decision-detail').replaceChildren(recordFields([['Campaign', campaign.id], ['Name', shown(campaign.spec?.name)],
      ['Revision', campaign.revision], ['Status', campaign.status], ['Stop reason', shown(campaign.stop_reason)], ['Budget cap', cents(campaign.budget_cap_cents)],
      ['Stages', shown((campaign.stages ?? []).length)]]), element('p', EFFECTS[action]),
    disclosure('Exact campaign spec', element('pre', JSON.stringify(campaign.spec ?? null, null, 2))));
    $('campaign-decision-confirm').checked = false; $('campaign-decision-reason').value = '';
    const stops = ['reject', 'cancel'].includes(action);
    $('campaign-decision-reason-field').hidden = !stops; $('campaign-decision-reason').required = stops;
    $('campaign-decision-delegation-field').hidden = !listed;
    const choices = [['', 'State nothing (refused if a delegation of yours covers the reviews)'], ['manual', 'Review each run manually'],
      ...(listed?.approval_delegations ?? []).filter(item => item.state === 'active' && item.terms?.review_rule &&
        item.created_by_principal_id === identity()?.principalId).map(item => [item.id, `Use my delegation ${item.id}`])];
    $('campaign-decision-delegation').replaceChildren(...choices.map(([value, label]) => {
      const option = element('option', label); option.value = value; return option;
    }));
    $('campaign-decision-delegation').value = '';
    $('campaign-decision-submit').textContent = ACTIONS[action].submit;
    fence.apply(); $('campaign-decision-dialog').showModal();
  }

  async function decide() {
    const reviewed = review;
    if (!reviewed?.live()) throw new Error('This review is no longer current. Open it again.');
    const body = decisionBody(reviewed, { confirmed: $('campaign-decision-confirm').checked,
      reason: $('campaign-decision-reason').value, delegation: $('campaign-decision-delegation').value });
    const method = { reject: 'rejectCampaign', cancel: 'cancelCampaign' }[reviewed.action] ?? 'approveCampaign';
    const result = await command(`${method}:${reviewed.id}`, body, (id, key) => api[method](id, reviewed.id, body, key), reviewed.live);
    if (!reviewed.live()) return;
    review = null; $('campaign-decision-dialog').close();
    // These were read before the decision and would now show an old status.
    reads.begin('wave'); reads.begin('pending');
    $('campaign-wave-digest').replaceChildren(); $('delegation-pending').replaceChildren();
    await Promise.all([loadList(), open(reviewed.id)]);
    if (current(reviewed)) notice(`Recorded for campaign ${reviewed.id}: status ${shown(result?.status)}, revision ${shown(result?.revision)}.`);
  }

  async function loadDelegations(append = false) {
    const read = reads.begin('delegations');
    if (!append) delegationOffset = 0;
    const status = $('delegation-status').value || null;
    const response = await api.approvalDelegations(read.connectionId, read.project.id, { status, offset: delegationOffset, limit: PAGE });
    if (!read.live()) return;
    if (!Array.isArray(response?.approval_delegations)) throw new Error('The control plane did not return approval delegations.');
    if (!append) { fence.reset('delegations'); $('delegation-list').replaceChildren(); }
    for (const item of response.approval_delegations) {
      const terms = item.terms ?? {};
      const card = element('article', undefined, 'card');
      card.append(element('span', shown(item.state), 'tag'), element('h3', shown(item.id)), recordFields([
        ['Budget ceiling', cents(terms.budget_ceiling_cents)], ['Per-campaign cap', cents(terms.per_run_cap_cents)],
        ['Providers', (terms.allowed_providers ?? []).join(', ')], ['Maximum approvals', terms.max_approvals ?? 'no count limit'],
        ['Expires', shown(item.expires_at)], ['Signed by', shown(item.created_by_principal_id)], ['Terms digest', shown(item.terms_digest)]]),
      disclosure('Exact terms', element('pre', JSON.stringify(terms, null, 2))));
      if (item.state === 'active' && isHuman()) card.append(act('delegations', 'Pending campaigns', () => loadPending(item.id), false));
      if (item.status === 'active') card.append(act('delegations', 'Review revocation', async () => openRevocation(item)));
      $('delegation-list').append(card);
    }
    delegationOffset += response.approval_delegations.length;
    $('delegations-more').hidden = response.approval_delegations.length < PAGE;
    if (!delegationOffset) $('delegation-list').append(muted('No approval delegations match.'));
  }

  async function loadPending(id, from = 0) {
    const read = reads.begin('pending');
    const response = await api.pendingCampaigns(read.connectionId, id, { offset: from, limit: PAGE });
    if (!read.live()) return;
    if (response?.delegation_id !== id || !Array.isArray(response.campaigns)) throw new Error('The control plane returned a different delegation.');
    const box = $('delegation-pending');
    if (from === 0) box.replaceChildren(element('h3', `Waiting for a first approval · ${id}`), muted(`Delegation state: ${shown(response.state)}. Listing a campaign here does not approve it.`));
    if (from === 0 && !response.campaigns.length) box.append(muted('No campaigns are waiting.'));
    for (const item of response.campaigns) {
      const card = element('article', undefined, 'card');
      card.append(element('h3', shown(item.campaign_id)), recordFields([['Spec digest', shown(item.spec_digest)], ['Revision', shown(item.revision)],
        ['Budget cap', cents(item.budget_cap_cents)], ['Submitted', shown(item.submitted_at)], ['Re-run', item.is_rerun ? 'yes' : 'no'], ['Route', shown(item.route)]]),
      act('pending', 'Open campaign', () => open(item.campaign_id), false));
      box.append(card);
    }
    if (response.campaigns.length === PAGE) {
      const more = act('pending', 'More waiting campaigns', async () => { await loadPending(id, from + PAGE); more.hidden = true; }, false);
      box.append(more);
    }
  }

  async function loadAuthority() {
    const read = reads.begin('authority');
    const view = await api.unattendedAuthority(read.connectionId, read.project.id);
    if (!read.live()) return;
    if (view?.project_id !== read.project.id || !Array.isArray(view.may_run_unattended) || !Array.isArray(view.requires_human)) {
      throw new Error('The control plane did not return this project’s unattended authority.');
    }
    const box = $('unattended-authority');
    box.replaceChildren(muted(`As of ${shown(view.as_of)} · approver healthy: ${view.approver_healthy ? 'yes' : 'no'}`));
    box.append(view.may_run_unattended.length ? table(element, 'May run without a person',
      ['Delegation', 'Expires', 'Per-campaign cap', 'Remaining', 'Providers', 'Exact specs only', 'Re-runs'],
      view.may_run_unattended.map(item => [item.delegation_id, item.expires_at, cents(item.per_campaign_cap_cents), cents(item.remaining_cents),
        (item.allowed_providers ?? []).join(', '), item.exact_specs_only ? 'yes' : 'no', item.reruns ? 'yes' : 'no'])) : muted('Nothing may run without a person now.'));
    const blocked = (view.delegations ?? []).filter(item => item.effective === false);
    for (const item of blocked) box.append(element('p', `${item.id} cannot approve now: ${(item.blocked_by ?? []).join(', ')}`));
    const list = element('ul');
    for (const item of view.requires_human) list.append(element('li', shown(item.detail ?? item.code)));
    box.append(element('h4', 'Needs a person'), list,
      disclosure('Agents, approvers and recent delegated decisions', element('pre', JSON.stringify({ agents: view.agents, approvers: view.approvers, delegated_approvals: view.delegated_approvals }, null, 2))),
      muted(shown(view.boundary)));
  }

  function openRevocation(item) {
    if (!isRevision(item.revision) || !isDigest(item.terms_digest)) throw new Error('This delegation has no usable revision or terms digest.');
    revocation = { ...reads.begin('revocation'), id: item.id, revision: item.revision };
    $('delegation-revoke-detail').replaceChildren(recordFields([['Delegation', item.id], ['Revision', item.revision], ['Terms digest', item.terms_digest]]),
      element('p', 'Revocation is final. No further campaign can be approved under this delegation; campaigns already approved are not cancelled.'));
    $('delegation-revoke-confirm').checked = false; fence.apply(); $('delegation-revoke-dialog').showModal();
  }

  async function revoke() {
    const reviewed = revocation;
    if (!reviewed?.live()) throw new Error('This review is no longer current. Open it again.');
    if (!$('delegation-revoke-confirm').checked) throw new Error('Confirm the revocation first.');
    const body = { expected_revision: reviewed.revision };
    await command(`revokeApprovalDelegation:${reviewed.id}`, body, (id, key) => api.revokeApprovalDelegation(id, reviewed.id, body, key), reviewed.live);
    if (!reviewed.live()) return;
    revocation = null; $('delegation-revoke-dialog').close(); $('delegation-pending').replaceChildren();
    await Promise.all([loadDelegations(), loadAuthority()]);
    if (current(reviewed)) notice(`Delegation ${reviewed.id} was revoked.`);
  }

  async function createDelegation() {
    const started = scope();
    const input = { ceiling: $('delegation-ceiling').value, perRun: $('delegation-per-run').value, providers: $('delegation-providers').value,
      maxApprovals: $('delegation-max-approvals').value, program: $('delegation-program').value, days: $('delegation-days').value };
    if (!$('delegation-confirm').checked) throw new Error('Confirm that these terms let campaigns be approved without you.');
    // An unchanged form keeps its first expiry, so a retry after an uncertain reply
    // repeats the same command instead of signing a second delegation.
    const fingerprint = JSON.stringify(input);
    if (draft?.fingerprint !== fingerprint) draft = { fingerprint, body: delegationRequest(input, Date.now()) };
    const body = draft.body;
    const result = await command(`createApprovalDelegation:${started.project.id}`, body,
      (id, key) => api.createApprovalDelegation(id, started.project.id, body, key), () => current(started));
    if (!current(started)) return;
    draft = null; $('delegation-dialog').close(); $('delegation-form').reset();
    await Promise.all([loadDelegations(), loadAuthority()]);
    if (current(started)) notice(`Delegation ${shown(result?.id)} was signed; it expires ${shown(result?.expires_at)}.`);
  }

  const submit = (form, button, work) => {
    fence.add('dialogs', $(button));
    $(form).addEventListener('submit', event => { event.preventDefault(); guarded(() => fence.run($(button), work)); });
  };
  submit('campaign-decision-form', 'campaign-decision-submit', decide);
  submit('delegation-form', 'delegation-submit', createDelegation);
  submit('delegation-revoke-form', 'delegation-revoke-submit', revoke);
  fence.add('dialogs', $('delegation-new'));
  $('delegation-new').addEventListener('click', () => { draft = null; $('delegation-form').reset(); $('delegation-dialog').showModal(); });
  $('campaigns-more').addEventListener('click', () => guarded(() => loadList(true)));
  $('delegations-more').addEventListener('click', () => guarded(() => loadDelegations(true)));
  $('delegation-status').addEventListener('change', () => guarded(() => loadDelegations()));
  $('campaign-wave-form').addEventListener('submit', event => {
    event.preventDefault(); guarded(() => showWave($('campaign-wave-label').value.trim()));
  });

  return {
    async load() {
      const results = await Promise.allSettled([loadList(), loadDelegations(), loadAuthority(), ...(selected ? [open(selected)] : [])]);
      const failed = results.find(result => result.status === 'rejected');
      if (failed) throw failed.reason;
    },
    /** Show this campaign of the current project when the view loads next. */
    select(id) { selected = id; },
    clear({ keepSelection = false } = {}) {
      reads.cancel(); review = revocation = draft = null;
      if (!keepSelection) selected = null;
      for (const group of ['detail', 'delegations']) fence.reset(group);
      for (const id of ['campaign-list', 'campaign-detail', 'campaign-digest', 'campaign-wave-digest', 'delegation-list', 'delegation-pending', 'unattended-authority']) $(id).replaceChildren();
      for (const id of ['campaign-decision', 'delegation', 'delegation-revoke']) { $(`${id}-form`).reset(); $(`${id}-dialog`).close(); }
      $('campaign-wave-form').reset(); $('campaigns-more').hidden = $('delegations-more').hidden = true;
    },
    availability: fence.apply,
  };
}
