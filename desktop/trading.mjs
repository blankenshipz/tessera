/** Trading workspace: overview, dry-run preview, inspection, and data proposals. It belongs to
 * the instance, not to a project. Every read stands alone, so one refusal never hides another
 * view, and every API value is written as text. The only commands are the owner's data
 * decisions; each names the exact digest on screen. Nothing here can place an order.
 */
import { createFence, createReads, isDigest, shown, table } from './view-tools.mjs';
import { ABANDONED_HEADS, CONTESTANTS_NOTE, DATA_SETUP, EXPOSURE_HEADS, EXPOSURE_NOTE, ORDER_HEALTH_NOTE, PAPER_ACTIVITY_HEADS, PAPER_ACTIVITY_NOTE, PERFORMANCE_NOTE, POLICY_HISTORY_NOTE, SECMASTER_DECISIONS, TRADING_EVIDENCE, TRADING_POSTURE, TRADING_READINESS, TRADING_SURFACES,
  secmasterProposalKind, secmasterProposalStatus, tradingContestants, tradingContestantsFailure, tradingDataProblem, tradingExposure, tradingExposureFailure, tradingFailureText, tradingIssues, tradingOrderHealth, tradingOrderHealthFailure, tradingReadiness,
  tradingPaperActivity, tradingPaperActivityFailure, tradingPerformance, tradingPerformanceFailure, tradingPolicyHistory, tradingPolicyHistoryFailure, tradingPromotionReadiness, tradingPromotionReadinessFailure, tradingRefusalText,
  tradingRiskLimits, tradingRiskLimitsFailure, tradingRiskRegime, tradingRiskRegimeFailure, tradingSetup,
  tradingTransient } from './trading-terms.mjs';

const PAGE = 25;
const MAX_ROWS = 100;
const TABS = ['overview', 'preview', 'inspection', 'data'];
const DATA_VIEWS = ['status', 'proposals', 'lookup', 'archive'];
// The module itself refuses in these states, so no other tab could answer.
const BLOCKED = ['disabled', 'not_installed', 'forbidden'];
// The module answers in these states, whether or not its setup is complete.
const ANSWERS = ['ready', 'setup'];
// The same query as the Remote Web shell, so a phone in landscape counts as narrow.
const NARROW = '(max-width: 900px), (max-width: 1000px) and (max-height: 500px)';
const RANKINGS = 'tradingInspectTournamentRankings';
const SEASONS = 'tradingInspectTournamentSeasons';
const RESOLVE = 'tradingResolveReviewItem';
const REJECT = 'tradingRejectProposal';
const GROUPS = { diagnostics: 'Diagnostics', evaluation: 'Evaluation', tournament: 'Paper tournament' };
const INSPECTIONS = Object.keys(TRADING_SURFACES).filter(method => Object.hasOwn(GROUPS, TRADING_SURFACES[method].group));
const PACKAGE_MISSING = 'The package that serves this view is not installed on this instance.';
const OLD_RECORD = ' The record below may be out of date.';
const SLOW_BUILD = 'The desktop waits up to 120 seconds and Remote Web about 15 seconds. A longer build continues on the server and its outcome then shows as unknown here: read the proposal again, and do not start another build.';

export const PREVIEW_SCENARIOS = Object.freeze({
  baseline: 'Baseline', tight_limits: 'Tight limits', high_cost: 'High cost', stale_inputs: 'Stale inputs', price_shock: 'Price shock',
});

const PACKAGES = {
  'tessera-trading': 'Core vocabulary and safety', 'tessera-trading-book': 'Book, limits and risk guard',
  'tessera-trading-descriptors': 'Name descriptors', 'tessera-trading-diagnostics': 'Timing and persistence diagnostics',
  'tessera-trading-evaluation': 'Evaluation views', 'tessera-trading-events': 'Filing events',
  'tessera-trading-execution': 'Simulated paper execution', 'tessera-trading-forecast': 'Forecast records and baselines',
  'tessera-trading-historicaldata': 'Historical data archive', 'tessera-trading-marketmodel': 'Market model (synthetic only)',
  'tessera-trading-marketstate': 'Market state', 'tessera-trading-panel': 'Point-in-time panel',
  'tessera-trading-parity': 'Training and serving parity', 'tessera-trading-policy': 'Multi-period policy',
  'tessera-trading-replay': 'Walk-forward replay', 'tessera-trading-securitymaster': 'Security master',
  'tessera-trading-shiftbench': 'Shift benchmark', 'tessera-trading-snapshot': 'As-of snapshots',
  'tessera-trading-strategy': 'Strategy and paper day', 'tessera-trading-stress': 'Stress and fault injection',
  'tessera-trading-tournament': 'Paper tournament',
};
const PACKAGE_STATES = { installed: 'Installed', source_only: 'Source only, no version', not_installed: 'Not installed' };
const KILL_SWITCH = {
  engaged: ['Engaged', 'warn'], disengaged: ['Not engaged', 'neutral'],
  not_configured: ['Not reported here', 'neutral'], unknown: ['Not known', 'bad'],
};
const SETUP_STATES = { done: ['Done', 'good'], missing: ['To do', 'warn'], unknown: ['Not known', 'neutral'], optional: ['Optional', 'neutral'] };

const isRecord = value => value !== null && typeof value === 'object' && !Array.isArray(value);
const isRows = value => Array.isArray(value) && value.length > 0 && value.every(isRecord);
const list = value => (Array.isArray(value) ? value : []);
const isCode = value => /^[a-z0-9_]+$/.test(value);

/** A field name as a label. Identifiers, such as a connector's, are left as they are. */
export function fieldLabel(key) {
  if (!isCode(key)) return key;
  const text = key.replaceAll('_', ' ');
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export function fieldValue(value) {
  if (typeof value === 'boolean') return value ? 'yes' : 'no';
  if (typeof value === 'number' && !Number.isInteger(value)) return String(Number(value.toPrecision(6)));
  if (Array.isArray(value) && !value.some(item => item !== null && typeof item === 'object')) return value.map(fieldValue).join(', ') || 'none';
  return shown(value);
}

/** [label, text] pairs, with the names of up to three levels joined. */
export function flatFields(record, prefix = '', depth = 0) {
  return Object.entries(record).flatMap(([key, value]) => {
    const label = prefix ? `${prefix} · ${fieldLabel(key).toLowerCase()}` : fieldLabel(key);
    return isRecord(value) && Object.keys(value).length && depth < 2 ? flatFields(value, label, depth + 1) : [[label, fieldValue(value)]];
  });
}

/** The parts of a list that a client-side page shows, in the shape of a server page. */
export function localPage(rows, offset, limit = PAGE) {
  const end = offset + limit;
  return { rows: rows.slice(offset, end), page: { total: rows.length, limit, offset, next_offset: end < rows.length ? end : null } };
}

/** A resolution's values from text inputs, without the ones left empty. */
export function resolutionValues(input) {
  const values = {};
  for (const [name, raw] of Object.entries(input)) {
    const text = String(raw ?? '').trim();
    if (!text) continue;
    if (['cash_per_share', 'exchange_ratio', 'final_price', 'distribution_ratio'].includes(name)) {
      const number = Number(text); const positive = name.endsWith('_ratio');
      if (!Number.isFinite(number) || number < 0 || (positive && number === 0)) {
        throw new Error(`${fieldLabel(name)} must be a number ${positive ? 'above 0' : 'of at least 0'}.`);
      }
      values[name] = number;
    } else values[name] = name === 'accepted' ? text === 'true' : text;
  }
  if (!Object.keys(values).length) throw new Error('Give at least one resolved value.');
  return values;
}

export function createTradingView(tools) {
  const { api, $, element, recordFields, disclosure, guarded, command, notice, canMutate, scope, current, identity } = tools;
  // The control plane decides who the owner is; this only avoids offering a sure refusal.
  const isPerson = () => identity()?.role === 'human';
  const fence = createFence(() => canMutate() && isPerson());
  const readFence = createFence(() => true);
  const reads = createReads({ scope, current });
  const bodies = new Map(); // Inspection method -> the region its answer is written to.
  const inspected = new Map(); // Inspection method -> the offset last read.
  const visited = new Set();
  let readiness = 'unknown'; let tab = 'overview'; let dataView = 'status';
  let projectScoped = false; // Opened from a project, where the server's shared market data is not offered.
  let scenario = 'baseline'; let previewOffset = 0; let season = null; let kind = '';
  let proposalId = null; let decision = null;
  let dataProblem = null; // Why no market data read can answer, or null.
  let packageList = null; // The shown package list, so a refresh keeps it open or closed.

  // Kept across summaries, because each is a read of its own.
  const riskRegion = element('div'); const promotionRegion = element('div'); const activityRegion = element('div'); const limitsRegion = element('div');
  const changesRegion = element('div'); const exposureRegion = element('div'); const ordersRegion = element('div'); const performanceRegion = element('div'); const contestantsRegion = element('div');
  const lastShown = new Map(); // Region -> the nodes of its last usable answer, where a transient failure keeps them.

  const muted = text => element('p', text, 'muted');
  const refused = text => { const node = element('p', text, 'trading-refusal'); node.setAttribute('role', 'status'); return node; };
  const tag = (text, tone = 'neutral') => { const node = element('span', text, 'tag'); node.dataset.tone = tone; return node; };
  const wire = (button, work) => { button.addEventListener('click', () => guarded(() => readFence.run(button, work))); return button; };
  const reader = (label, work) => { const button = element('button', label); button.type = 'button'; return wire(button, work); };
  const json = (label, value) => {
    const node = element('pre', JSON.stringify(value, null, 2), 'trading-json');
    node.tabIndex = 0; node.setAttribute('role', 'region'); node.setAttribute('aria-label', label);
    return node;
  };
  const raw = value => disclosure('Complete record', json('Complete record', value));

  function rowsTable(caption, rows) {
    const flat = rows.slice(0, MAX_ROWS).map(row => new Map(flatFields(row)));
    const heads = [...new Set(flat.flatMap(row => [...row.keys()]))];
    const nodes = [table(element, caption, heads, flat.map(row => heads.map(head => row.get(head) ?? 'not recorded')))];
    if (rows.length > MAX_ROWS) nodes.push(muted(`Showing the first ${MAX_ROWS} of ${rows.length}. The complete record has them all.`));
    return nodes;
  }

  /** Fields for what is single, and one table for each list or group of records. */
  function describe(record, omit = []) {
    const fields = []; const tables = [];
    for (const [key, value] of Object.entries(record)) {
      if (omit.includes(key)) continue;
      if (isRows(value)) tables.push(...rowsTable(fieldLabel(key), value));
      else if (isRecord(value) && isRows(Object.values(value))) {
        tables.push(...rowsTable(fieldLabel(key), Object.entries(value).map(([name, row]) => ({ name, ...row }))));
      } else fields.push(...flatFields({ [key]: value }));
    }
    return [...(fields.length ? [recordFields(fields)] : []), ...tables];
  }

  function pager(page, region, go) {
    const { total, limit, offset, next_offset: next } = page ?? {};
    if (![total, limit, offset].every(Number.isSafeInteger)) return [];
    const step = (label, to) => {
      const button = reader(label, async () => {
        await go(to);
        // The button was replaced with the page, so keep the keyboard in this region.
        region.tabIndex = -1; region.focus?.();
      });
      button.disabled = to === null;
      return button;
    };
    const row = element('div', undefined, 'trading-pager');
    row.append(step('Previous page', offset > 0 ? Math.max(0, offset - limit) : null),
      element('span', offset < total ? `Showing ${offset + 1}–${Math.min(offset + limit, total)} of ${total}` : total ? `No rows here; ${total} in all` : 'No rows'),
      step('Next page', Number.isSafeInteger(next) ? next : null));
    return [row];
  }

  const failure = (result, options) => (result?.status === 404 && result.code == null && ANSWERS.includes(readiness) ?
    PACKAGE_MISSING : tradingFailureText(result, options));
  /** A lost session has to reach the shell, which then clears everything. Any other refusal is
   * an ordinary answer and leaves the connection alone. */
  function requireSession(result) {
    if (result?.status === 401 || (result?.status === 403 && result.sent === false)) throw new Error(tradingRefusalText('unauthorized'));
  }

  /** One read into one region. Resolves to its value, or null when refused or superseded. With
   * `keep`, a failure that may pass leaves the last answer in place, marked as possibly old. */
  async function show(name, region, request, render, explain = failure, { keep = false } = {}) {
    const read = reads.begin(name); const old = lastShown.get(region) ?? [];
    if (!old.length) region.replaceChildren(muted('Reading…'));
    region.setAttribute('aria-busy', 'true');
    const finish = (...nodes) => { region.setAttribute('aria-busy', 'false'); region.replaceChildren(...nodes); };
    let result;
    try { result = await request(read.connectionId); } catch (error) {
      if (!read.live()) return null;
      finish(refused(`The request was not completed.${old.length ? OLD_RECORD : ''}`), ...old);
      throw error;
    }
    if (!read.live()) return null;
    if (result?.ok !== true) {
      if (old.length && tradingTransient(result)) { finish(refused(explain(result) + OLD_RECORD), ...old); return null; }
      lastShown.delete(region);
      // Every market data read is refused for this same reason, so it is said once for all of them.
      if (Object.hasOwn(DATA_SETUP, result?.code ?? '')) { finish(); setDataProblem(result.code); return null; }
      finish(refused(explain(result))); requireSession(result); return null;
    }
    if (!isRecord(result.value)) { finish(refused('The control plane did not return a usable record.')); return null; }
    const nodes = render(result.value); if (keep) lastShown.set(region, nodes);
    finish(...nodes);
    return result.value;
  }

  /** Every read is tried; only then is a failure that is not a refusal reported. */
  async function together(...work) {
    const failed = (await Promise.allSettled(work)).find(result => result.status === 'rejected');
    if (failed) throw failed.reason;
  }

  // -- shell of the workspace ---------------------------------------------------------------

  /** One explanation in place of every market data view, whose reads and forms could only be refused. */
  function setDataProblem(code) {
    if (code === dataProblem) return;
    dataProblem = code; const region = $('trading-data-setup');
    if (code) {
      for (const name of DATA_VIEWS) visited.delete(`data:${name}`);
      const { title, detail, next } = DATA_SETUP[code]; const text = element('p', detail); text.setAttribute('role', 'status');
      const card = element('article', undefined, 'card');
      card.append(element('h3', title), text, element('p', next), muted('The preview and most inspection views use synthetic data, so they work without it.'),
        reader('Check again', recheckData));
      region.replaceChildren(card);
    } else region.replaceChildren();
    renderTabs();
  }

  async function recheckData() {
    await loadSummary();
    if (BLOCKED.includes(readiness)) return;
    // Without a summary, only the reads themselves can say whether market data is set up now.
    if (!ANSWERS.includes(readiness)) setDataProblem(null);
    await together(...loadDiagnostics(), loadTab());
    // The button went away with the explanation, so keep the keyboard in this workspace.
    if (!dataProblem) { const heading = $('trading-data-heading'); heading.tabIndex = -1; heading.focus?.(); }
  }

  function renderTabs() {
    const blocked = BLOCKED.includes(readiness);
    if (blocked || (projectScoped && tab === 'data')) tab = 'overview';
    $('trading-tab-data').hidden = projectScoped;
    $('trading-tabs').hidden = blocked;
    for (const name of TABS) {
      $(`trading-tab-${name}`).setAttribute('aria-pressed', String(name === tab));
      $(`trading-panel-${name}`).hidden = name !== tab;
    }
    $('trading-data-setup').hidden = !dataProblem; $('trading-data-views').hidden = Boolean(dataProblem);
    for (const name of DATA_VIEWS) {
      $(`trading-data-${name}`).setAttribute('aria-pressed', String(name === dataView));
      $(`trading-data-panel-${name}`).hidden = name !== dataView || Boolean(dataProblem);
    }
  }

  function setReadiness(state, detail = TRADING_READINESS[state].detail) {
    readiness = state;
    const { label, tone } = TRADING_READINESS[state];
    $('trading-readiness').dataset.tone = tone;
    $('trading-readiness').replaceChildren(tag(label, tone), element('span', detail));
    renderTabs();
  }

  async function loadTab() {
    if (tab === 'data' && dataProblem) return;
    visited.add(tab === 'data' ? `data:${dataView}` : tab);
    if (tab === 'preview') await loadPreview(previewOffset);
    if (tab === 'inspection') for (const [method, offset] of [...inspected]) await loadSurface(method, offset);
    if (tab === 'data' && dataView === 'status') await loadStatus();
    if (tab === 'data' && dataView === 'proposals') await together(loadProposals(), ...(proposalId ? [openProposal(proposalId)] : []));
  }
  async function openTab() {
    renderTabs();
    if (!visited.has(tab === 'data' ? `data:${dataView}` : tab)) await loadTab();
  }

  // -- overview -----------------------------------------------------------------------------

  /** The state itself is said once, in the readiness line above every tab. */
  function setupCard(setup) {
    const card = element('article', undefined, 'card trading-setup'); const items = element('ul');
    for (const { label: name, state, value: found, next } of setup.items) {
      const item = element('li'); item.append(tag(...SETUP_STATES[state]), element('strong', `${name}: ${found}`));
      if (next) item.append(muted(next));
      items.append(item);
    }
    card.append(element('h3', 'Trading setup'), items);
    return card;
  }

  function vendorNodes(value) {
    const heading = element('h3', 'Vendor data'); const sources = list(value.vendor_data?.sources).filter(isRecord);
    const problem = tradingDataProblem(value);
    if (problem) {
      return [heading, muted(`${DATA_SETUP[problem].title}, so there is no vendor data to show.`),
        ...(sources.length ? [muted(`Sources that can be set up: ${sources.map(item => shown(item.connector_id)).join(', ')}.`)] : [])];
    }
    return [heading, muted('Freshness is the age of the newest manifest file, not of its data. No data file is opened.'),
      sources.length ? table(element, 'Vendor data freshness', ['Source', 'Freshness', 'Newest manifest', 'Age in days', 'Custody', 'Problem'],
        sources.map(item => [item.connector_id, fieldLabel(shown(item.freshness?.state)), item.freshness?.newest_manifest_at, item.freshness?.age_days,
          fieldLabel(shown(item.custody_tier)), item.problem ? fieldLabel(shown(item.problem)) : 'none'])) : muted('No vendor data source is known.')];
  }

  /** Last on the page and closed on a narrow screen, where each package takes a card of its own. */
  function packageNodes(value) {
    const packages = list(value.packages).filter(isRecord);
    const installed = packages.filter(item => item.state !== 'not_installed');
    const missing = packages.filter(item => item.state === 'not_installed');
    const name = item => (Object.hasOwn(PACKAGES, item.name) ? PACKAGES[item.name] : shown(item.name));
    const open = packageList ? packageList.open : !globalThis.matchMedia?.(NARROW).matches;
    packageList = disclosure(`Installed packages (${installed.length} of ${packages.length})`,
      installed.length ? table(element, `${installed.length} of ${packages.length} Trading packages`, ['Provides', 'Package', 'Version', 'State'],
        installed.map(item => [name(item), item.name, item.version ?? 'no version', PACKAGE_STATES[item.state] ?? shown(item.state)])) : muted('No Trading package was reported.'),
      ...(missing.length ? [muted(`Not installed: ${missing.map(name).join(', ')}.`)] : []));
    packageList.open = open;
    return [element('h3', 'Packages'), packageList];
  }

  function summaryNodes(value) {
    const card = (title, ...nodes) => { const node = element('article', undefined, 'card'); node.append(element('h3', title), ...nodes); return node; };
    const setup = tradingSetup(value); const part = key => setup.items.find(item => item.key === key);
    const switchState = value.kill_switch ?? {};
    const [switchLabel, switchTone] = Object.hasOwn(KILL_SWITCH, switchState.state ?? '') ? KILL_SWITCH[switchState.state] : KILL_SWITCH.unknown;
    const top = element('div', undefined, 'cards');
    const issues = tradingIssues(value); const lines = element('ul');
    for (const line of issues.lines) lines.append(element('li', line));
    top.append(
      card('Kill switch', tag(switchLabel, switchTone), element('p', switchState.state === 'not_configured' ? part('kill_switch').next : shown(switchState.detail)),
        muted('It governs simulated paper actions only. There is no broker connection and there are no live orders to stop.')),
      card('Posture', recordFields([['Running as', setup.dataOnly ? 'Data only, without a Trading plan' : part('plan').state === 'done' ? 'Paper research with a locked plan' : 'Without a usable Trading plan'],
        ['Execution', fieldLabel(shown(value.posture?.execution))], ['Live execution', fieldLabel(shown(value.live_execution?.status))]]), muted(shown(value.live_execution?.reason))),
      card('Open issues', tag(issues.label, issues.tone), issues.lines.length ? lines : muted('No issues reported.')));
    const failed = list(value.plugins).filter(item => item?.error);
    return [setupCard(setup), top, riskRegion, promotionRegion, activityRegion, limitsRegion, changesRegion, exposureRegion, ordersRegion, performanceRegion, contestantsRegion, ...vendorNodes(value),
      ...(failed.length ? rowsTable('Extensions that failed to load', failed) : []), ...packageNodes(value), raw(value)];
  }

  async function loadSummary() {
    const read = reads.begin('summary'); const status = $('trading-overview-status');
    status.textContent = 'Reading the Trading summary; anything below may be stale.';
    let result;
    try { result = await api.tradingSummary(read.connectionId); } catch (error) {
      if (!read.live()) return;
      status.textContent = 'Could not read the Trading summary. Anything below may be stale.'; setReadiness('unknown');
      settleKept(null);
      throw error;
    }
    if (!read.live()) return;
    const usable = result?.ok !== true || isRecord(result.value);
    const state = usable ? tradingReadiness(result) : 'unknown';
    // A refusal that says nothing certain about the module still has its own fixed text.
    setReadiness(state, state === 'setup' ? tradingSetup(result.value).detail : state === 'unknown' && usable ? tradingFailureText(result) ?? undefined : undefined);
    if (ANSWERS.includes(state)) {
      setDataProblem(tradingDataProblem(result.value));
      $('trading-summary').replaceChildren(...summaryNodes(result.value));
      status.textContent = `Observed ${shown(result.value.generated_at)}.`;
      return;
    }
    if (BLOCKED.includes(state)) { clearAnswers(); status.textContent = 'There is nothing to show while Trading is not available to this account.'; }
    else { status.textContent = 'Could not read the Trading summary. Anything below may be stale.'; settleKept(usable ? result : { ok: false, status: 200, unusable: true }); }
    requireSession(result);
  }

  function riskNodes(value) {
    const view = tradingRiskRegime(value);
    if (!view) return [refused('Risk and regime guardrails are unavailable. The control plane did not return a usable record.')];
    const card = element('article', undefined, 'card trading-risk');
    card.append(element('h3', 'Risk & regime guardrails'), recordFields(view.guardrailRows), element('h4', 'Latest paper run'),
      ...(view.paperMessage ? [muted(view.paperMessage)] : [recordFields(view.paperRows), ...view.paperNotes.map(muted)]));
    return [card];
  }
  const loadRisk = () => show('risk', riskRegion, id => api.tradingRiskRegime(id), riskNodes, tradingRiskRegimeFailure);

  function promotionNodes(value) {
    const view = tradingPromotionReadiness(value); const card = element('article', undefined, 'card trading-promotion');
    const reasons = element('ul'); for (const reason of view.reasons) reasons.append(element('li', reason));
    card.append(element('h3', 'Promotion readiness'), tag(view.status, view.tone), ...(view.reasons.length ? [reasons] : []), recordFields(view.postureRows),
      element('h4', 'Latest paper season'), ...(view.seasonMessage ? [muted(view.seasonMessage)] : [recordFields(view.seasonRows)]),
      ...view.contestants.map(({ title, rows }) => disclosure(title, recordFields(rows))), ...view.notes.map(muted));
    return [card];
  }
  function activityNodes(value) {
    const view = tradingPaperActivity(value); const card = element('article', undefined, 'card trading-activity');
    const rows = (title, heads, found, none) => (found.length ? table(element, title, heads, found) : muted(none));
    card.append(element('h3', 'Recent paper activity'), muted(PAPER_ACTIVITY_NOTE), ...(view.seasonMessage ? [muted(view.seasonMessage)] : [recordFields(view.seasonRows),
      rows('Latest records', PAPER_ACTIVITY_HEADS.activity, view.activity, 'No activity is recorded in this season.'),
      rows('Latest sessions', PAPER_ACTIVITY_HEADS.sessions, view.sessions, 'No session has a record yet.')]), ...view.notes.map(muted));
    return [card];
  }
  function limitsNodes(value) {
    const view = tradingRiskLimits(value); const card = element('article', undefined, 'card trading-limits');
    const group = ({ label, lines }) => { const items = element('ul'); for (const line of lines) items.append(element('li', line)); return [element('h5', label), items]; };
    card.append(element('h3', 'Risk & guardrails'), recordFields(view.rows), element('h4', 'Notices'), ...(view.notices.length ? view.notices.flatMap(group) : [muted('None')]));
    return [card];
  }
  function changesNodes(value) {
    const view = tradingPolicyHistory(value); const card = element('article', undefined, 'card trading-changes');
    card.append(element('h3', 'Policy & change history'), muted(POLICY_HISTORY_NOTE), recordFields(view.rows), element('h4', 'Recent changes'),
      view.message ? muted(view.message) : table(element, 'Newest first', view.heads, view.changes), ...view.notes.map(muted));
    return [card];
  }
  function exposureNodes(value) {
    const view = tradingExposure(value); const card = element('article', undefined, 'card trading-exposure');
    const books = view.books.map(({ title, message, rows, positions, notes }) => {
      const node = disclosure(title, ...(message ? [muted(message)] : []), ...(rows.length ? [recordFields(rows)] : []),
        ...(positions.length ? [table(element, 'Open paper positions, largest first', EXPOSURE_HEADS, positions)] : []), ...notes.map(muted));
      node.open = view.books.length === 1; return node;
    });
    card.append(element('h3', 'Paper positions & exposure'), tag('Paper only'), muted(EXPOSURE_NOTE), recordFields(view.rows),
      ...(view.message ? [muted(view.message)] : []), ...books, ...view.notes.map(muted));
    return [card];
  }
  function ordersNodes(value) {
    const view = tradingOrderHealth(value); const card = element('article', undefined, 'card trading-orders');
    const contestants = view.contestants.map(({ title, message, rows, abandoned, notes }) => {
      const node = disclosure(title, ...(message ? [muted(message)] : []), ...(rows.length ? [recordFields(rows)] : []),
        ...(abandoned.length ? [table(element, 'Recent abandoned days, newest first', ABANDONED_HEADS, abandoned)] : []), ...notes.map(muted));
      node.open = view.contestants.length === 1; return node;
    });
    card.append(element('h3', 'Paper order & execution health'), tag('Paper only'), muted(ORDER_HEALTH_NOTE), recordFields(view.rows),
      ...(view.message ? [muted(view.message)] : []), ...contestants, ...view.notes.map(muted));
    return [card];
  }
  function performanceNodes(value) {
    const view = tradingPerformance(value); const card = element('article', undefined, 'card trading-performance');
    const contestants = view.contestants.map(({ title, message, rows, notes }) => {
      const node = disclosure(title, ...(message ? [muted(message)] : []), ...(rows.length ? [recordFields(rows)] : []), ...notes.map(muted));
      node.open = view.contestants.length === 1; return node;
    });
    card.append(element('h3', 'Paper performance & drawdown'), tag('Paper only'), muted(PERFORMANCE_NOTE), recordFields(view.rows),
      ...(view.message ? [muted(view.message)] : []), ...contestants, ...view.notes.map(muted));
    return [card];
  }
  function contestantsNodes(value) {
    const view = tradingContestants(value); const card = element('article', undefined, 'card trading-contestants');
    const reasonList = reasons => { if (!reasons.length) return []; const items = element('ul'); for (const reason of reasons) items.append(element('li', reason)); return [items]; };
    const contestants = view.contestants.map(({ title, message, rows, reasons, notes }) => {
      const node = disclosure(title, ...(message ? [muted(message)] : []), recordFields(rows), ...reasonList(reasons), ...notes.map(muted));
      node.open = view.contestants.length === 1; return node;
    });
    card.append(element('h3', 'Paper contestants & promotion readiness'), tag('Paper only'), muted(CONTESTANTS_NOTE), recordFields(view.rows), muted(view.summary), ...reasonList(view.reasons),
      ...(view.message ? [muted(view.message)] : []), ...contestants, ...view.notes.map(muted));
    return [card];
  }
  /** An answer that its card cannot use is a definite failure. */
  const usableBy = (view, request) => async id => {
    const result = await request(id);
    return result?.ok === true && !view(result.value) ? { ok: false, status: 200, code: null, unusable: true } : result;
  };
  const loadPromotion = () => show('promotion', promotionRegion, usableBy(tradingPromotionReadiness, id => api.tradingPromotionReadiness(id)),
    promotionNodes, tradingPromotionReadinessFailure, { keep: true });
  const loadActivity = () => show('activity', activityRegion, usableBy(tradingPaperActivity, id => api.tradingPaperActivity(id)),
    activityNodes, tradingPaperActivityFailure, { keep: true });
  const loadLimits = () => show('limits', limitsRegion, usableBy(tradingRiskLimits, id => api.tradingRiskLimits(id)),
    limitsNodes, tradingRiskLimitsFailure, { keep: true });
  const loadChanges = () => show('changes', changesRegion, usableBy(tradingPolicyHistory, id => api.tradingPolicyHistory(id)),
    changesNodes, tradingPolicyHistoryFailure, { keep: true });
  const loadExposure = () => show('exposure', exposureRegion, usableBy(tradingExposure, id => api.tradingExposure(id)),
    exposureNodes, tradingExposureFailure, { keep: true });
  const loadOrders = () => show('orders', ordersRegion, usableBy(tradingOrderHealth, id => api.tradingExecutionHealth(id)),
    ordersNodes, tradingOrderHealthFailure, { keep: true });
  const loadPerformance = () => show('performance', performanceRegion, usableBy(tradingPerformance, id => api.tradingPerformance(id)),
    performanceNodes, tradingPerformanceFailure, { keep: true });
  const loadContestants = () => show('contestants', contestantsRegion, usableBy(tradingContestants, id => api.tradingContestants(id)),
    contestantsNodes, tradingContestantsFailure, { keep: true });
  /** The summary failed, so the kept cards are not read again. A failure that may pass marks each
   * as old; any other replaces it. `result` is null when the request was not completed. */
  function settleKept(result) {
    for (const [name, region, explain] of [['promotion', promotionRegion, tradingPromotionReadinessFailure], ['activity', activityRegion, tradingPaperActivityFailure],
      ['limits', limitsRegion, tradingRiskLimitsFailure], ['changes', changesRegion, tradingPolicyHistoryFailure], ['exposure', exposureRegion, tradingExposureFailure],
      ['orders', ordersRegion, tradingOrderHealthFailure], ['performance', performanceRegion, tradingPerformanceFailure],
      ['contestants', contestantsRegion, tradingContestantsFailure]]) {
      const old = lastShown.get(region);
      if (!old) continue;
      if (!result || tradingTransient(result)) {
        region.replaceChildren(refused((result ? explain(result) : 'The request was not completed.') + OLD_RECORD), ...old); continue;
      }
      reads.begin(name); lastShown.delete(region); // An answer still on its way is not shown either.
      region.setAttribute('aria-busy', 'false'); region.replaceChildren(refused(explain(result)));
    }
  }
  /** Only once the module answers. Each has its own card, so none hides another. */
  const loadDiagnostics = () => (ANSWERS.includes(readiness) ? [loadRisk(), loadPromotion(), loadActivity(), loadLimits(), loadChanges(), loadExposure(), loadOrders(), loadPerformance(), loadContestants()] : []);

  /** The summary first: it says whether the module answers at all. */
  async function loadOverview() {
    await loadSummary();
    await together(...loadDiagnostics());
  }

  // -- studies: preview and inspection ------------------------------------------------------

  function stateText(value) {
    const texts = {
      not_installed: `The package ${shown(value.missing_package ?? value.package)} is not installed on this instance.`,
      not_configured: tradingRefusalText('data_not_configured'), config_invalid: tradingRefusalText('data_config_invalid'),
      season_not_found: 'That season is not recorded on this instance.',
      refused: `The paper record was refused${value.problem ? ` (${shown(value.problem)})` : ''}. It is not shown.`,
    };
    return Object.hasOwn(texts, value.state ?? '') ? texts[value.state] : 'This view reported an unrecognised state.';
  }

  function renderScenarios(names) {
    const known = [...new Set([...names.filter(name => typeof name === 'string' && isCode(name)), scenario])];
    $('trading-scenario').replaceChildren(...known.map(name => {
      const option = element('option', Object.hasOwn(PREVIEW_SCENARIOS, name) ? PREVIEW_SCENARIOS[name] : fieldLabel(name));
      option.value = name; return option;
    }));
    $('trading-scenario').value = scenario;
  }

  function previewNodes(value) {
    if (list(value.scenarios).length) renderScenarios(value.scenarios);
    if (value.state !== 'ok' || !isRecord(value.report)) return [refused(stateText(value))];
    const { risk, turnover_cost: cost, constraints, readiness: entry, ...report } = value.report;
    const columns = element('div', undefined, 'columns');
    const part = (title, record) => { const node = element('div'); node.append(element('h4', title), ...describe(isRecord(record) ? record : {})); return node; };
    columns.append(part('Risk', risk), part('Turnover and cost', cost));
    return [element('h3', `${Object.hasOwn(PREVIEW_SCENARIOS, scenario) ? PREVIEW_SCENARIOS[scenario] : fieldLabel(scenario)} scenario`),
      element('p', shown(report.summary)), muted(shown(value.note)), ...describe(report, ['summary']), columns,
      ...(isRows(constraints) ? rowsTable('Limits that applied', constraints) : [muted('No limit applied.')]),
      element('h4', 'Season readiness'), element('p', shown(entry?.reason)), ...(isRows(entry?.checks) ? rowsTable('Readiness checks', entry.checks) : []),
      ...(isRows(value.items) ? rowsTable('Target weights by name', value.items) : [muted('No names on this page.')]),
      ...pager(value.page, $('trading-preview-result'), loadPreview), raw(value)];
  }

  async function loadPreview(offset = 0) {
    previewOffset = offset; const query = { scenario, offset, limit: PAGE };
    await show('preview', $('trading-preview-result'), id => api.tradingPreview(id, query), previewNodes);
  }

  function studyNodes(method, value) {
    if (value.state !== 'ok') return [refused(stateText(value))];
    const nodes = [muted(shown(value.note)), ...(isRecord(value.report) ? describe(value.report) : []),
      ...(isRows(value.items) ? rowsTable(TRADING_SURFACES[method].label, value.items) : [muted('Nothing is recorded on this page.')])];
    if (method === SEASONS && isRows(value.items)) {
      const choices = element('div', undefined, 'decision-actions trading-choices');
      for (const item of value.items) choices.append(reader(`Show rankings: ${shown(item.season_id)}`, () => { season = item.season_id; return loadSurface(RANKINGS); }));
      nodes.push(choices);
    }
    return [...nodes, ...pager(value.page, bodies.get(method), offset => loadSurface(method, offset)), raw(value)];
  }

  async function loadSurface(method, offset = 0) {
    inspected.set(method, offset); const page = { offset, limit: PAGE };
    // Without its season, a rankings answer could be read as another season's.
    const chosen = season; const heading = method === RANKINGS ? [element('p', `Season ${shown(chosen)}`)] : [];
    await show(method, bodies.get(method), id => (method === RANKINGS ? api[method](id, chosen, page) : api[method](id, page)),
      value => [...heading, ...studyNodes(method, value)]);
  }

  /** One at a time: the control plane computes one study at a time, so asking for all at once
   * would only make the last ones time out. */
  async function loadAllSurfaces() {
    const run = reads.begin('all-surfaces');
    for (const method of INSPECTIONS) {
      if (!run.live()) return;
      if (method !== RANKINGS) await loadSurface(method);
    }
  }

  function buildSurfaces() {
    for (const [group, title] of Object.entries(GROUPS)) {
      const section = element('div', undefined, 'cards compact');
      for (const method of INSPECTIONS.filter(name => TRADING_SURFACES[name].group === group)) {
        const surface = TRADING_SURFACES[method]; const evidence = TRADING_EVIDENCE[surface.evidence];
        const card = element('article', undefined, 'card trading-surface'); const body = element('div');
        bodies.set(method, body);
        card.append(tag(evidence.label, evidence.tone), element('h4', surface.label), muted(surface.description));
        if (method === RANKINGS) card.append(muted('Load Paper seasons, then choose a season.'));
        else card.append(reader(`Load ${surface.label}`, () => loadSurface(method)));
        card.append(body); section.append(card);
      }
      $('trading-surfaces').append(element('h3', title), section);
    }
  }

  // -- data: status, audit, policies and review ---------------------------------------------

  const experimental = value => (value.experimental_note ? [muted(shown(value.experimental_note))] : []);
  const BOOKKEEPING = ['cursor', 'experimental', 'experimental_note'];
  const recordNodes = value => [...experimental(value), ...describe(value, BOOKKEEPING), raw(value)];
  const openButton = id => reader(`Open proposal ${shown(id)}`, async () => {
    if (projectScoped) return;
    tab = 'data'; dataView = 'proposals'; proposalId = id; visited.delete('data:proposals'); await openTab();
  });

  function policyNodes(value) {
    const rows = [...list(value.builtin).map(item => ['Built in', item?.policy_ref]), ...list(value.approved).map(item => ['Approved', item?.policy_ref])];
    const waiting = list(value.proposed).filter(isRecord);
    return [...experimental(value), recordFields([['Current approved policy', fieldValue(value.current_ref)], ['Built-in default', fieldValue(value.default_ref)]]),
      ...(rows.length ? [table(element, 'Final-return policies', ['Source', 'Policy reference'], rows)] : []),
      ...(waiting.length ? waiting.map(item => openButton(item.id)) : [muted('No policy is waiting for the owner.')]), raw(value)];
  }

  /** A queue read as of an earlier time may list items that are already resolved, and a decision
   * always applies to the current record, so only the current queue offers one. */
  function reviewNodes(value, asOf, offset = 0) {
    const region = $('trading-review'); const items = list(value.items).filter(isRecord);
    fence.reset('review');
    const { rows, page } = localPage(items, offset); const cards = element('div', undefined, 'cards');
    for (const item of rows) {
      const card = element('article', undefined, 'card');
      card.append(element('h4', `${fieldLabel(shown(item.kind))} · ${shown(item.symbol ?? item.security_id)}`),
        recordFields([['Date', shown(item.date)], ['Item', shown(item.item_id)], ['Security', shown(item.security_id)],
          ['Confidence', shown(item.confidence)], ['Notes', fieldValue(list(item.notes))]]), disclosure('Evidence', json('Evidence', item)));
      if (isPerson() && !asOf) {
        const label = SECMASTER_DECISIONS[RESOLVE].label;
        card.append(decide('review', label, () => openDecision({ method: RESOLVE, target: item.item_id, digest: null,
          facts: [['Item', shown(item.item_id)], ['Event', `${fieldLabel(shown(item.kind))} on ${shown(item.date)}`], ['Security', shown(item.security_id)]], content: item })));
      }
      cards.append(card);
    }
    return [...experimental(value), element('p', `${items.length} item(s) need review.`),
      ...(asOf ? [muted(`This is the queue as known at ${asOf}. To resolve an item, clear the time and refresh to read the current queue.`)] : []), ...(rows.length ? [cards] : []),
      ...(items.length > PAGE ? pager(page, region, async to => region.replaceChildren(...reviewNodes(value, asOf, to))) : []), raw(value)];
  }

  async function loadStatus() {
    const asOf = $('trading-status-as-of').value.trim() || null;
    fence.reset('review');
    await together(
      show('data-status', $('trading-data-status-result'), id => api.tradingSecmasterStatus(id), recordNodes),
      show('audit', $('trading-audit'), id => api.tradingSecmasterAudit(id, asOf), recordNodes),
      show('policies', $('trading-policies'), id => api.tradingSecmasterPolicies(id), policyNodes),
      show('review', $('trading-review'), id => api.tradingSecmasterReview(id, asOf), value => reviewNodes(value, asOf)));
  }

  // -- data: proposals and decisions --------------------------------------------------------

  function proposalListNodes(value, offset = 0) {
    const region = $('trading-proposals'); const items = list(value.proposals).filter(isRecord).reverse();
    const { rows, page } = localPage(items, offset);
    const cards = rows.map(item => {
      const card = element('article', undefined, 'card'); const status = secmasterProposalStatus(item.status);
      card.append(tag(status.label, status.tone), element('h4', secmasterProposalKind(item.kind)),
        muted(`${shown(item.id)} · proposed ${shown(item.proposed_at)} by ${shown(item.proposed_by)}`), reader('Open proposal', () => openProposal(item.id)));
      return card;
    });
    return [...(cards.length ? cards : [muted('No proposals of this kind.')]),
      ...(items.length > PAGE ? pager(page, region, async to => region.replaceChildren(...proposalListNodes(value, to))) : [])];
  }

  async function loadProposals() {
    await show('proposals', $('trading-proposals'), id => api.tradingSecmasterProposals(id, kind || null), value => proposalListNodes(value));
  }

  function decide(group, label, open) {
    const button = element('button', label); button.type = 'button';
    button.addEventListener('click', () => guarded(async () => open()));
    return fence.add(group, button);
  }

  function proposalNodes(item) {
    const status = secmasterProposalStatus(item.status); const title = secmasterProposalKind(item.kind);
    const facts = [['Proposal', shown(item.id)], ['Kind', title], ['Digest', shown(item.digest)]];
    const nodes = [tag(status.label, status.tone), element('h3', title), recordFields([...facts, ['Proposed by', shown(item.proposed_by)], ['Proposed at', shown(item.proposed_at)],
      ['Rationale', shown(item.rationale)], ...(item.decided_at ? [['Decided by', shown(item.decided_by)], ['Decided at', shown(item.decided_at)]] : [])]),
    element('h4', 'Proposed content'), json('Proposed content', item.body ?? null)];
    if (item.result != null) nodes.push(element('h4', 'Result'), ...describe({ result: item.result }));
    if (isRecord(item.reconciliation)) nodes.push(element('h4', 'Reconciliation'), refused(tradingRefusalText('outcome_unknown')), ...describe(item.reconciliation));
    if (item.status !== 'proposed') return [...nodes, raw(item)];
    const method = Object.keys(SECMASTER_DECISIONS).find(name => SECMASTER_DECISIONS[name].kind !== null && SECMASTER_DECISIONS[name].kind === item.kind);
    if (!isPerson()) nodes.push(muted('Only the instance owner can decide this proposal.'));
    else if (!isDigest(item.digest)) nodes.push(refused('The proposal has no usable digest, so it cannot be decided here.'));
    else {
      const actions = element('div', undefined, 'decision-actions');
      for (const name of [method, REJECT].filter(Boolean)) {
        actions.append(decide('proposal', SECMASTER_DECISIONS[name].label, () => openDecision({ method: name, target: item.id, digest: item.digest, facts, content: item.body ?? null })));
      }
      nodes.push(actions);
    }
    return [...nodes, raw(item)];
  }

  async function openProposal(id) {
    proposalId = id; fence.reset('proposal');
    await show('proposal', $('trading-proposal'), connection => api.tradingSecmasterProposal(connection, id),
      item => (item.id === id ? proposalNodes(item) : [refused('The control plane returned a different proposal.')]));
  }

  function openDecision({ method, target, digest, facts, content }) {
    const terms = SECMASTER_DECISIONS[method]; const direct = method === RESOLVE;
    decision = { ...reads.begin('decision'), method, target, digest };
    $('trading-decision-form').reset();
    $('trading-decision-heading').textContent = terms.label;
    $('trading-decision-effect').textContent = method === 'tradingRunBuild' ? `${terms.detail} ${SLOW_BUILD}` : terms.detail;
    $('trading-decision-detail').replaceChildren(recordFields(facts), json('Content under decision', content));
    $('trading-decision-confirm-text').textContent = digest ? `I reviewed exactly the content with digest ${digest}.` : `I reviewed exactly the evidence of item ${target}.`;
    $('trading-resolution-fields').hidden = !direct;
    $('trading-decision-rationale').required = direct; $('trading-decision-rationale').value = '';
    $('trading-decision-confirm').checked = false;
    $('trading-decision-submit').textContent = terms.label;
    fence.apply(); $('trading-decision-dialog').showModal();
  }

  function decisionBody(request) {
    if (!$('trading-decision-confirm').checked) throw new Error('Confirm that you reviewed the content first.');
    const rationale = $('trading-decision-rationale').value.trim();
    if (request.method !== RESOLVE) return { expected_digest: request.digest, ...(rationale ? { rationale } : {}) };
    if (!rationale) throw new Error('Give a rationale.');
    return { values: resolutionValues(Object.fromEntries(['reason', 'consideration', 'cash_per_share', 'exchange_ratio', 'acquirer_security', 'final_price', 'distribution_ratio', 'accepted']
      .map(name => [name, $(`trading-resolution-${name.replaceAll('_', '-')}`).value]))), rationale };
  }

  function outcomeText(method, value) {
    if (method === 'tradingRunBuild') return value?.status === 'succeeded' ? 'The build succeeded and the security master was rebuilt.' : `The build ended with status “${shown(value?.status)}”. Read the proposal's result.`;
    if (method === 'tradingApprovePolicy') return 'The policy is approved.';
    return method === REJECT ? 'The proposal is rejected.' : 'The resolution is recorded. It takes effect from now.';
  }

  async function submitDecision() {
    const request = decision;
    if (!request?.live()) throw new Error('This decision is no longer current. Open it again.');
    const { method, target } = request; const body = decisionBody(request);
    const refusal = result => { requireSession(result); return new Error(failure(result, { command: true })); };
    // `command` makes a fresh random identifier for each decision and keeps it while the call
    // throws. So sending the same unanswered or refused decision again never records it twice.
    // A conflict means the identifier itself is spent, so that answer is returned instead.
    const result = await command(`${method}:${target}`, body, async (id, key) => {
      const reply = await api[method](id, target, body, key);
      if (reply?.ok !== true && !['idempotency_conflict', 'idempotency_key_reused'].includes(reply?.code)) throw refusal(reply);
      return reply;
    }, () => current(request));
    if (!current(request)) return;
    if (result.ok !== true) throw refusal(result);
    if (decision === request) { decision = null; $('trading-decision-dialog').close(); }
    if (method === RESOLVE) await loadStatus();
    else { visited.delete('data:status'); await together(loadProposals(), openProposal(target)); }
    if (current(request)) notice(outcomeText(method, result.value));
  }

  // -- data: lookup and archive -------------------------------------------------------------

  const field = id => $(id).value.trim();
  const optional = id => field(id) || null;

  function universeNodes(value, offset = 0) {
    const region = $('trading-universe'); const rows = list(value.securities).filter(isRecord); const part = localPage(rows, offset);
    return [...experimental(value), element('p', `${rows.length} securities were listed on ${shown(value.on)}.`),
      ...(part.rows.length ? rowsTable('Listed securities', part.rows) : []),
      ...(rows.length > PAGE ? pager(part.page, region, async to => region.replaceChildren(...universeNodes(value, to))) : [])];
  }

  function resolveNodes(value) {
    const matches = list(value.matches).filter(isRecord);
    if (!matches.length) return [...experimental(value), muted(`No security held ${shown(value.ticker)} on ${shown(value.on)}.`)];
    const choices = element('div', undefined, 'decision-actions trading-choices');
    for (const item of matches) choices.append(reader(`Read ${shown(item.security_id)}`, () => { $('trading-security-id').value = item.security_id; return loadSecurity(); }));
    return [...experimental(value), ...(value.ambiguous ? [refused('More than one security matches. Check each before using it.')] : []),
      table(element, 'Matches', ['Security', 'Name', 'Exchange', 'Listed from', 'Listed until', 'Status'],
        matches.map(item => [item.security_id, item.name, item.exchange, item.listing?.start, item.listing?.end, item.status])), choices, raw(value)];
  }

  async function loadUniverse() {
    const on = field('trading-universe-on'); const asOf = optional('trading-universe-as-of');
    await show('universe', $('trading-universe'), id => api.tradingSecmasterUniverse(id, on, asOf), value => universeNodes(value));
  }
  async function loadResolve() {
    const ticker = field('trading-resolve-ticker'); const on = field('trading-resolve-on'); const asOf = optional('trading-resolve-as-of');
    await show('resolve', $('trading-resolve'), id => api.tradingSecmasterResolve(id, ticker, on, asOf), resolveNodes);
  }
  async function loadSecurity() {
    const security = field('trading-security-id'); const asOf = optional('trading-security-as-of');
    await show('security', $('trading-security'), id => api.tradingSecmasterSecurity(id, security, asOf), recordNodes);
  }
  async function loadFinalReturn() {
    const security = field('trading-security-id');
    const query = { asOf: optional('trading-security-as-of'), policyRef: optional('trading-policy-ref'), planPinDigest: optional('trading-plan-pin') };
    await show('final-return', $('trading-final-return'), id => api.tradingSecmasterFinalReturn(id, security, query), recordNodes);
  }
  async function loadArchive() {
    await show('archive', $('trading-archive'), id => api.tradingArchiveStatus(id), value => [
      tag(value.state === 'ok' ? 'Archive matches its manifests' : value.state === 'mismatch' ? 'Mismatch found' : 'Unrecognised state', value.state === 'ok' ? 'good' : 'bad'),
      ...describe(value, ['state']), raw(value)]);
  }

  // -- clearing -----------------------------------------------------------------------------

  /** Everything the control plane answered, except the summary's own status line. */
  function clearAnswers() {
    reads.cancel(); decision = null; visited.clear(); setDataProblem(null); fence.reset('review'); fence.reset('proposal');
    const regions = ['trading-summary', 'trading-preview-result', 'trading-data-status-result', 'trading-audit', 'trading-policies', 'trading-review',
      'trading-proposals', 'trading-proposal', 'trading-universe', 'trading-resolve', 'trading-security', 'trading-final-return', 'trading-archive', 'trading-decision-detail'].map($).concat(riskRegion, promotionRegion, activityRegion, limitsRegion, changesRegion, exposureRegion, ordersRegion, performanceRegion, contestantsRegion);
    lastShown.clear();
    for (const region of [...regions, ...bodies.values()]) { region.replaceChildren(); region.setAttribute('aria-busy', 'false'); }
    $('trading-decision-confirm-text').textContent = '';
    $('trading-decision-form').reset(); $('trading-decision-dialog').close();
  }

  // -- wiring -------------------------------------------------------------------------------

  $('trading-posture').replaceChildren(...TRADING_POSTURE.badges.map(badge => tag(badge.label, badge.tone)));
  $('trading-posture-summary').textContent = TRADING_POSTURE.summary;
  buildSurfaces(); renderScenarios(Object.keys(PREVIEW_SCENARIOS)); renderTabs();
  for (const name of TABS) $(`trading-tab-${name}`).addEventListener('click', () => {
    if (name === 'data' && projectScoped) return;
    tab = name; guarded(openTab);
  });
  for (const name of DATA_VIEWS) $(`trading-data-${name}`).addEventListener('click', () => { dataView = name; guarded(openTab); });
  wire($('trading-overview-refresh'), loadOverview); wire($('trading-preview-refresh'), () => loadPreview(previewOffset));
  wire($('trading-surfaces-all'), loadAllSurfaces);
  wire($('trading-proposals-refresh'), () => together(loadProposals(), ...(proposalId ? [openProposal(proposalId)] : [])));
  wire($('trading-final-return-read'), loadFinalReturn); wire($('trading-archive-check'), loadArchive);
  $('trading-scenario').addEventListener('change', () => { scenario = $('trading-scenario').value; guarded(() => loadPreview(0)); });
  $('trading-proposal-kind').addEventListener('change', () => { kind = $('trading-proposal-kind').value; guarded(loadProposals); });
  for (const [form, work] of [['trading-status-form', loadStatus], ['trading-universe-form', loadUniverse], ['trading-resolve-form', loadResolve], ['trading-security-form', loadSecurity]]) {
    $(form).addEventListener('submit', event => { event.preventDefault(); guarded(work); });
  }
  fence.add('panel', $('trading-decision-submit'));
  $('trading-decision-form').addEventListener('submit', event => { event.preventDefault(); guarded(() => fence.run($('trading-decision-submit'), submitDecision)); });

  return {
    /** Makes the shared market data the open tab. The caller then loads the view. */
    selectData() { if (projectScoped) return; tab = 'data'; if (!BLOCKED.includes(readiness)) renderTabs(); },
    /** Whether the view is a project's. The shared market data belongs to the server, so a project
     * neither shows its tab nor keeps it open. */
    scopeToProject(scoped) { if (scoped !== projectScoped) { projectScoped = scoped; renderTabs(); } },
    /** Reads the summary, then the guardrails and the open tab. Nothing polls. */
    async load() {
      await loadSummary();
      await together(...loadDiagnostics(), ...(!BLOCKED.includes(readiness) && tab !== 'overview' ? [loadTab()] : []));
    },
    clear({ keepSelection = false } = {}) {
      clearAnswers();
      if (!keepSelection) {
        tab = 'overview'; dataView = 'status'; scenario = 'baseline'; kind = ''; season = proposalId = packageList = null; previewOffset = 0; inspected.clear();
        for (const id of ['trading-status-form', 'trading-universe-form', 'trading-resolve-form', 'trading-security-form']) $(id).reset();
        renderScenarios(Object.keys(PREVIEW_SCENARIOS)); $('trading-proposal-kind').value = '';
      }
      $('trading-overview-status').textContent = '';
      setReadiness('unknown');
    },
    availability: fence.apply,
  };
}
