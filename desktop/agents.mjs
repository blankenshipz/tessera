/** Hosted agents view: owner-only status, questions, messages, controls and log tail.
 * Agent text is untrusted data and is only ever written as text.
 */
import { cents, createFence, createReads, shown, table } from './view-tools.mjs';

const TAIL_ENTRIES = 300;
const TAIL_PAGES = 25;
const HARNESS = {
  harness_stuck: 'the loop guard stopped a stuck run',
  harness_budget: 'a loop budget ended the run',
  control_unreachable: 'the agent host could not reach the control plane',
};
const CONTROLS = {
  pause: { method: 'pauseAgent', title: 'Pause agent', submit: 'Request pause', effect: 'No new run or resume starts while the agent is paused. An open run is not stopped.' },
  resume: { method: 'resumeAgent', title: 'Resume agent', submit: 'Request resume', effect: 'Clears the pause flag so the host may start runs again. It does not clear a project kill.' },
  stop: { method: 'stopAgent', title: 'Stop open runs', submit: 'Request stop', effect: 'Asks the host to stop the runs it last reported as open. It does not pause the agent or cancel its campaigns.' },
};

/** A status field from the owner summary, else from the host's raw report, else null.
 * Older control planes omit the newer fields from the summary. */
export function agentField(agent, name) { return agent?.[name] ?? agent?.status?.[name] ?? null; }

export function harnessText(code) {
  if (!code) return 'none reported';
  return HARNESS[code] ? `${code}: ${HARNESS[code]}` : shown(code);
}

export function lastRunText(agent) {
  const last = agentField(agent, 'last_run_outcome');
  if (!last) return 'none reported';
  if (typeof last !== 'object') return shown(last);
  return [last.run_id, last.state, last.code].filter(Boolean).join(' · ') || 'none reported';
}

export function agentHarnessCode(agent) {
  return agentField(agent, 'harness_code') ?? agentField(agent, 'last_run_outcome')?.harness_code ?? null;
}

export function waitingCampaignRows(agent) {
  const waits = agentField(agent, 'waiting_campaigns');
  return (Array.isArray(waits) ? waits : []).map(item => {
    if (!item || typeof item !== 'object') return [shown(item), 'not recorded', 'not recorded', 'not recorded'];
    return [shown(item.campaign_id), shown(item.run_id), shown(item.until), moment(item.deadline_at)];
  });
}

/** Host times are epoch seconds; control-plane times are already ISO text. */
export function moment(value) {
  if (typeof value !== 'number') return shown(value);
  const date = new Date(value * 1000);
  return Number.isFinite(date.getTime()) ? date.toISOString() : 'not recorded';
}

export function agentRows(agent) {
  const spent = value => (typeof value === 'number' ? cents(value) : 'unknown');
  return [['Reported state', shown(agentField(agent, 'state'))], ['Paused', agent.paused ? 'yes' : 'no'],
    ['Project kill', agent.killed ? 'active' : 'no'], ['Last report', shown(agent.reported_at)],
    ['Host principal', shown(agent.host_principal_id)], ['Bound host', shown(agent.bound_host_principal_id)],
    ['Current run', shown(agentField(agent, 'current_run'))], ['Last run outcome', lastRunText(agent)],
    ['Harness code', harnessText(agentHarnessCode(agent))],
    ['Model spend today', spent(agentField(agent, 'model_cents_today'))], ['Compute spend today', spent(agentField(agent, 'compute_cents_today'))],
    ['Open proposals', shown(agentField(agent, 'open_proposals'))], ['Waiting questions', agentField(agent, 'waiting_questions')?.length ?? 0],
    ['Waiting campaigns', waitingCampaignRows(agent).length], ['Messages not yet read', shown(agent.messages_not_yet_read)],
    ['Watchdog', shown(agentField(agent, 'watchdog'))]];
}

/** The log route pages forward from a cursor, so a tail walks to the newest page and keeps
 * the last entries. `complete` is false when the page bound was reached first. */
export async function readTail(fetchPage, after = 0, { pages = TAIL_PAGES, keep = TAIL_ENTRIES } = {}) {
  let entries = []; let cursor = after;
  for (let page = 0; page < pages; page++) {
    const response = await fetchPage(cursor);
    if (!response) return null;
    if (!Array.isArray(response.entries) || !Number.isSafeInteger(response.next_after) || response.next_after < cursor) {
      throw new Error('The control plane did not return a usable agent log page.');
    }
    entries = [...entries, ...response.entries].slice(-keep);
    if (response.next_after === cursor) return { entries, cursor, complete: true };
    cursor = response.next_after;
  }
  return { entries, cursor, complete: false };
}

export function logLine(entry) {
  return [moment(entry.at), entry.run_id, entry.kind, entry.tool, entry.code && `[${entry.code}]`,
    entry.harness_code && `[${entry.harness_code}]`, entry.line].filter(Boolean).join(' ');
}

export function createAgentsView(tools) {
  const { api, $, element, recordFields, disclosure, guarded, command, notice, canMutate, scope, current, identity } = tools;
  const isOwner = () => identity()?.role === 'human';
  const fence = createFence(() => canMutate() && isOwner());
  const reads = createReads({ scope, current });
  let selected = null; let control = null; let tail = null;
  // Completed sends per project, agent and text. The count is part of the command scope, so a
  // failed send retries under its key while a completed one never lends its key to a later
  // identical message, even when the reply arrived after the agent or project changed.
  const said = new Map();

  const muted = text => element('p', text, 'muted');
  const act = (group, label, handler, mutation = true) => {
    const button = element('button', label); button.type = 'button';
    button.addEventListener('click', () => guarded(() => (mutation ? fence.run(button, handler) : handler())));
    return mutation ? fence.add(group, button) : button;
  };

  async function loadAgents() {
    const read = reads.begin('agents');
    const response = await api.hostedAgents(read.connectionId, read.project.id);
    if (!read.live()) return;
    if (!Array.isArray(response?.agents)) throw new Error('The control plane did not return hosted agents.');
    $('agent-list').replaceChildren();
    for (const agent of response.agents) {
      const card = element('article', undefined, 'card');
      const code = agentHarnessCode(agent);
      card.append(element('span', agent.killed ? 'project killed' : agent.paused ? 'paused' : shown(agentField(agent, 'state')), 'tag'),
        element('h3', shown(agent.agent)), muted(`Last report ${shown(agent.reported_at)}`));
      // Older control planes omit this from the list; the opened agent still shows it.
      if (agentField(agent, 'last_run_outcome')) card.append(element('p', `Last run: ${lastRunText(agent)}`));
      if (code) card.append(element('p', `Harness: ${harnessText(code)}`));
      card.append(act('agents', 'Open agent', () => open(agent.agent), false));
      $('agent-list').append(card);
    }
    if (!response.agents.length) $('agent-list').append(muted('No hosted agent has reported or been addressed in this project.'));
  }

  async function open(name) {
    const read = reads.begin('agent');
    if (selected !== name) { reads.begin('log'); tail = null; $('agent-log').replaceChildren(); $('agent-log-status').textContent = ''; $('agent-say-text').value = ''; $('agent-log-run').value = ''; }
    selected = name; $('agent-panel').hidden = false;
    let agent;
    try { agent = await api.hostedAgent(read.connectionId, read.project.id, name); } catch (error) {
      if (!read.live()) return;
      $('agent-detail').replaceChildren(muted('Could not load this agent. Refresh to retry.'));
      throw error;
    }
    if (!read.live()) return;
    if (agent?.agent !== name) throw new Error('The control plane returned a different agent.');
    renderAgent(agent);
  }

  function renderAgent(agent) {
    fence.reset('agent');
    $('agent-title').textContent = agent.agent;
    const waits = waitingCampaignRows(agent);
    const controls = element('div', undefined, 'decision-actions');
    for (const verb of [agent.paused ? 'resume' : 'pause', 'stop']) controls.append(act('agent', CONTROLS[verb].title, async () => openControl(agent.agent, verb)));
    $('agent-detail').replaceChildren(recordFields(agentRows(agent)), controls);
    if (waits.length) $('agent-detail').append(table(element, 'Waiting for campaigns', ['Campaign', 'Run', 'Until', 'Deadline'], waits));
    if (agent.last_reply) $('agent-detail').append(element('h4', 'Last reply'), element('p', shown(agent.last_reply), 'agent-text'));
    if (Array.isArray(agent.actions) && agent.actions.length) {
      const list = element('ul'); for (const line of agent.actions) list.append(element('li', shown(line)));
      $('agent-detail').append(disclosure('Actions the host reported', list));
    }
    $('agent-detail').append(disclosure('Full reported status', element('pre', JSON.stringify(agent.status ?? null, null, 2))), muted(shown(agent.boundary)));
  }

  async function loadQuestions() {
    const read = reads.begin('questions');
    const response = await api.agentQuestions(read.connectionId, read.project.id);
    if (!read.live()) return;
    if (!Array.isArray(response?.questions)) throw new Error('The control plane did not return agent questions.');
    fence.reset('questions'); $('agent-questions').replaceChildren();
    for (const item of response.questions) {
      const card = element('article', undefined, 'card');
      const label = element('label', 'Your answer'); const input = element('textarea');
      input.rows = 3; input.maxLength = 8000; label.append(input);
      card.append(element('p', shown(item.question), 'agent-text'), muted(`Run ${shown(item.run_id)} · question ${shown(item.question_id)} · asked ${shown(item.recorded_at)}`));
      for (const option of Array.isArray(item.options) ? item.options : []) {
        const choose = element('button', `Use: ${shown(option)}`); choose.type = 'button';
        choose.addEventListener('click', () => { input.value = String(option); }); card.append(choose);
      }
      card.append(label, act('questions', 'Record answer', () => answer(item, input, read)));
      $('agent-questions').append(card);
    }
    if (!response.questions.length) $('agent-questions').append(muted('No open questions.'));
  }

  async function answer(item, input, read) {
    const text = input.value.trim();
    if (!text) throw new Error('Write an answer first.');
    const body = { answer: text };
    await command(`answerAgentQuestion:${read.project.id}:${item.run_id}:${item.question_id}`, body,
      (id, key) => api.answerAgentQuestion(id, read.project.id, item.run_id, item.question_id, body, key), read.live);
    if (!current(read)) return;
    await loadQuestions();
    if (current(read)) notice('Answer recorded. It is information for the agent, not an approval.');
  }

  async function say() {
    const started = scope(); const name = selected; const text = $('agent-say-text').value.trim();
    if (!name) throw new Error('Open an agent first.');
    if (!text) throw new Error('Write a message first.');
    const body = { text }; const live = () => current(started) && selected === name;
    const message = JSON.stringify([started.project.id, name, text]); const count = said.get(message) ?? 0;
    const result = await command(`sayToAgent:${started.project.id}:${name}:${count}`, body, async (id, key) => {
      const reply = await api.sayToAgent(id, started.project.id, name, body, key);
      said.set(message, count + 1);
      return reply;
    }, live);
    if (!live()) return;
    $('agent-say-text').value = ''; await open(name);
    if (live()) notice(`Message ${shown(result?.message_id)} recorded for ${name}. It grants and approves nothing.`);
  }

  function openControl(name, verb) {
    control = { ...reads.begin('control'), name, verb };
    $('agent-control-heading').textContent = `${CONTROLS[verb].title}: ${name}`;
    $('agent-control-effect').textContent = CONTROLS[verb].effect;
    $('agent-control-submit').textContent = CONTROLS[verb].submit;
    $('agent-control-reason').value = ''; fence.apply(); $('agent-control-dialog').showModal();
  }

  async function submitControl() {
    const request = control; const reason = $('agent-control-reason').value.trim();
    if (!request?.live()) throw new Error('This request is no longer current. Open it again.');
    if (!reason) throw new Error('Give a reason.');
    const body = { reason }; const { method } = CONTROLS[request.verb];
    const result = await command(`${method}:${request.project.id}:${request.name}`, body,
      (id, key) => api[method](id, request.project.id, request.name, body, key), request.live);
    if (!request.live()) return;
    control = null; $('agent-control-dialog').close();
    await Promise.all([loadAgents(), open(request.name)]);
    const runs = request.verb === 'stop' ? ` Stop requested for ${result?.runs_stop_requested?.length ?? 0} open run(s).` : '';
    if (current(request)) notice(`The ${request.verb} request for ${request.name} is recorded.${runs} The host's next report shows whether it acted.`);
  }

  async function loadLog(fresh = true) {
    const name = selected; const read = reads.begin('log');
    if (!name) throw new Error('Open an agent first.');
    if (fresh) { tail = null; $('agent-log').replaceChildren(); }
    const runId = tail ? tail.runId : $('agent-log-run').value.trim() || null;
    $('agent-log-status').textContent = 'Reading the log…';
    let next;
    try {
      next = await readTail(async after => {
        const page = await api.agentLog(read.connectionId, read.project.id, name, { after, runId, limit: 200 });
        return read.live() ? page : null;
      }, tail?.cursor ?? 0);
    } catch (error) {
      if (read.live()) $('agent-log-status').textContent = 'Could not read the log. Refresh to retry.';
      throw error;
    }
    if (!next || !read.live()) return;
    tail = { runId, cursor: next.cursor, entries: [...(tail?.entries ?? []), ...next.entries].slice(-TAIL_ENTRIES) };
    $('agent-log').replaceChildren(...tail.entries.map(entry => element('div', logLine(entry))));
    $('agent-log').scrollTop = $('agent-log').scrollHeight ?? 0;
    const count = tail.entries.length ? `Showing the last ${tail.entries.length} entries read (at most ${TAIL_ENTRIES}).` : 'No log entries.';
    $('agent-log-status').textContent = `${count} ${next.complete ? 'This is the end of the reported log.' : 'More entries remain; load newer entries to continue.'}`;
    $('agent-log-newer').hidden = false;
  }

  fence.add('panel', $('agent-say-submit')); fence.add('panel', $('agent-control-submit'));
  $('agent-say-form').addEventListener('submit', event => { event.preventDefault(); guarded(() => fence.run($('agent-say-submit'), say)); });
  $('agent-control-form').addEventListener('submit', event => { event.preventDefault(); guarded(() => fence.run($('agent-control-submit'), submitControl)); });
  $('agent-log-form').addEventListener('submit', event => { event.preventDefault(); guarded(() => loadLog()); });
  $('agent-log-newer').addEventListener('click', () => guarded(() => loadLog(!tail)));

  return {
    async load() {
      // These routes refuse every non-owner, and a refusal ends the desktop connection.
      $('agents-owner-only').hidden = isOwner(); $('agents-content').hidden = !isOwner();
      if (!isOwner()) return;
      const results = await Promise.allSettled([loadAgents(), loadQuestions(), ...(selected ? [open(selected)] : [])]);
      const failed = results.find(result => result.status === 'rejected');
      if (failed) throw failed.reason;
    },
    clear({ keepSelection = false } = {}) {
      reads.cancel(); control = tail = null;
      if (!keepSelection) selected = null;
      fence.reset('agent'); fence.reset('questions');
      for (const id of ['agent-list', 'agent-questions', 'agent-detail', 'agent-log']) $(id).replaceChildren();
      for (const id of ['agent-say-form', 'agent-log-form', 'agent-control-form']) $(id).reset();
      $('agent-control-dialog').close(); $('agent-log-status').textContent = '';
      $('agent-panel').hidden = !selected; $('agent-log-newer').hidden = true;
    },
    availability: fence.apply,
  };
}
