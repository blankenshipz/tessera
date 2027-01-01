/** The "Project at a glance" strip at the top of a project: its tiles in plain words, and the view
 * that reads and draws them. It only reads. Replies may be malformed and hold text from agents or
 * outside services, so only counts, known level and module names and times leave the summaries.
 *
 * The level, the inbox count and the modules are read elsewhere in the workspace, and so are the
 * agents while their view is open. `watch` takes those reads, so none of them is sent twice.
 */
import { autonomyRefusal, summarizeLevel, summarizePostures } from './agent-autonomy-overview.mjs';
import { LEVELS, levelName } from './inbox.mjs';
import { isMcpOwner } from './mcp-connectors.mjs';
import { attentionConnections, countText, summarizeConnections } from './mcp-hub-health.mjs';
import { moduleChoices } from './project-create.mjs';
import { createReads } from './view-tools.mjs';

/** How many connections one strip reads. */
export const GLANCE_CONNECTIONS = 200;
export const GLANCE_TEXT = {
  reading: 'Reading the project summary…',
  refreshing: 'Reading again. What is shown was read earlier.',
  refused: 'The control plane refused a read for this summary, so nothing is shown. Refresh to try again.',
  failed: 'The project summary could not be read. Refresh to retry.',
  empty: 'Nothing is set up or waiting here yet.',
  missing: 'Could not be read.',
  partial: 'Some parts could not be read and are marked. Refresh to retry.',
  sources: 'Some inbox sources could not be read.',
  connectors: 'Connections you can see on this server, not only for this project.',
};

const isCount = value => Number.isSafeInteger(value) && value >= 0;

const MODULE_IDS = ['tessera.trading', 'tessera.materials', 'tessera.robotics', 'tessera.worldsim'];
/** The domain modules of the project by name. One this client does not know is only counted. */
export function summarizeModules(reply) {
  if (!Array.isArray(reply?.modules) || !reply.modules.every(item => typeof item?.module_id === 'string')) {
    throw new Error('The control plane did not return the modules of this project.');
  }
  const used = new Map(reply.modules.map(item => [item.module_id, item]));
  const known = MODULE_IDS.filter(id => used.has(id));
  const label = id => moduleChoices({ modules: [{ module_id: id, installed: true }] })[0].label;
  return { names: known.map(label), other: used.size - known.length,
    unusable: [...used.values()].filter(item => item.installed === false || item.enabled === false).length };
}

/** The undecided inbox items of the project, as the server counts them over all pages. */
export function summarizeWaiting(page) {
  if (!isCount(page?.counts?.total)) throw new Error('The control plane did not return an inbox count.');
  return { total: page.counts.total, partial: Boolean(page.sources_unavailable?.length) };
}

/** The connections to outside services that this identity may see. */
export function summarizeConnectors(reply) {
  if (!Array.isArray(reply?.connections)) throw new Error('The control plane did not return MCP connections.');
  const { connections: list, next_offset: next } = reply;
  // A full page can be the last one. Only a reply that does not say so leaves that open.
  const more = next === undefined ? list.length >= GLANCE_CONNECTIONS : next !== null;
  const { total, active, malformed } = summarizeConnections(list);
  return { total, active, malformed, attention: attentionConnections(list).items.length, partial: more || malformed > 0 };
}

/** The tiles this identity may see. The others are neither read nor shown. */
export function glanceParts(identity) {
  const human = identity?.role === 'human';
  return ['level', 'modules', 'inbox', 'agents', 'connectors'].filter(name =>
    name === 'modules' || (name === 'connectors' ? isMcpOwner(identity) : human));
}

/** The strip after the parts named in `fresh` were read: each maps to its summary, or to null where
 * the read failed. A failed part keeps its earlier value, marked `old`. Other parts stay as they are. */
export function mergeGlance(previous, fresh, readAt) {
  const next = { ...previous };
  for (const [name, value] of Object.entries(fresh)) {
    const before = previous?.[name];
    next[name] = value ? { value, readAt, old: false } : before ? { ...before, old: true } : null;
  }
  return next;
}

const TITLES = { level: 'Involvement level', modules: 'Domain modules', inbox: 'Open escalations', agents: 'Hosted agents', connectors: 'External connectors' };
/** Where a tile leads. The others are not buttons. */
const TARGETS = { inbox: 'Inbox & involvement', agents: 'Hosted agents', connectors: 'MCP Connectors' };
const VIEWS = {
  level: ({ configured, effective }) => ({ value: LEVELS.includes(effective) ? levelName(effective) : 'Not recognized',
    notes: [LEVELS.includes(effective) && LEVELS.indexOf(configured) > LEVELS.indexOf(effective) && `Set to ${levelName(configured)}, but lowered.`] }),
  modules: ({ names, other, unusable }) => ({ value: [...names, other && `${other} other`].filter(Boolean).join(', ') || 'None', attention: unusable > 0,
    notes: [unusable > 0 && `${unusable} cannot be used on this server now.`] }),
  inbox: ({ total, partial }) => ({ value: total ? `${countText(total, partial)} waiting` : partial ? 'None found' : 'Nothing waiting', attention: total > 0,
    notes: [partial && GLANCE_TEXT.sources] }),
  agents: ({ total, running, waiting, stale, partial }) => ({ value: total || partial ? `${countText(running, partial)} running of ${countText(total, partial)}` : 'None', attention: waiting > 0,
    notes: [waiting > 0 && `${countText(waiting, partial)} waiting on an unknown outcome.`, stale > 0 && `${countText(stale, partial)} not reporting lately.`] }),
  connectors: ({ total, active, attention, partial }) => ({ attention: attention > 0,
    value: total || partial ? [`${countText(active, partial)} active`, attention > 0 && `${countText(attention, partial)} ${attention === 1 ? 'needs' : 'need'} attention`].filter(Boolean).join(' · ') : 'None',
    notes: [GLANCE_TEXT.connectors] }),
};
const shownTime = value => new Date(value).toLocaleString();

/** What the strip says, as plain text: `{ status, tiles }`. `names` are the parts this identity sees. */
export function glanceView(parts, names, { formatTime = shownTime } = {}) {
  const found = names.map(name => parts?.[name] ?? null);
  if (found.every(part => !part)) return { status: GLANCE_TEXT.failed, tiles: [] };
  const tiles = names.map((name, index) => {
    const part = found[index]; const base = { name, title: TITLES[name], target: TARGETS[name] ?? null };
    if (!part) return { ...base, value: 'Not known', note: GLANCE_TEXT.missing, attention: true };
    const { value, attention = false, notes } = VIEWS[name](part.value);
    return { ...base, value, attention: attention || part.old,
      note: [part.old && `Read at ${formatTime(part.readAt)}; may be out of date.`, ...notes].filter(Boolean).join(' ') };
  });
  if (found.some(part => !part || part.old)) return { status: GLANCE_TEXT.partial, tiles };
  const nothing = found.every((part, index) => names[index] === 'level' || (names[index] === 'modules' ? !part.value.names.length && !part.value.other
    : !part.value.total && !part.value.partial));
  // Parts can be read again one by one, so the oldest time is the one that holds for all of them.
  const readAt = found.map(part => part.readAt).sort()[0];
  return { status: `${nothing ? `${GLANCE_TEXT.empty} ` : ''}Read at ${formatTime(readAt)}.`, tiles };
}

/** The strip in the workspace. `openTarget(name)` opens the view of a tile, and `ended(started)` hears
 * of a failed read made here, because a refusal can end the desktop connection. */
export function createProjectGlance({ api, $, element, scope, current, identity, openTarget, ended = () => {}, now = () => new Date().toISOString() }) {
  const reads = createReads({ scope, current });
  // What is shown, or null. `pass` is the read of every part that is still open: it is applied as a
  // whole once each part has answered, so one that is replaced or cancelled changes nothing.
  let parts = null; let pass = null; let refused = false;
  const nodes = new Map(); let drawn = '';

  function tileNode({ name, target }) {
    const box = element(target ? 'button' : 'div', undefined, 'glance-tile');
    const lines = { title: element('span', '', 'glance-title'), value: element('strong', ''), note: element('span', '', 'glance-note') };
    box.append(...Object.values(lines));
    if (target) { box.type = 'button'; box.addEventListener('click', () => openTarget(name)); }
    const item = element('li'); item.append(box);
    return { item, box, lines };
  }
  function draw(tiles) {
    for (const tile of tiles) {
      if (!nodes.has(tile.name)) nodes.set(tile.name, tileNode(tile));
      const { box, lines } = nodes.get(tile.name);
      for (const [key, node] of Object.entries(lines)) node.textContent = tile[key];
      lines.note.hidden = !tile.note; box.dataset.attention = String(tile.attention);
      if (tile.target) box.setAttribute('aria-label', [`${tile.title}: ${tile.value}.`, tile.note, `Open ${tile.target}.`].filter(Boolean).join(' '));
    }
    // The nodes stay in place while only their text changes, so a refresh never takes the focus away.
    const names = tiles.map(tile => tile.name).join(' ');
    if (names !== drawn) { drawn = names; $('project-glance-tiles').replaceChildren(...tiles.map(tile => nodes.get(tile.name).item)); }
  }
  function show() {
    const view = parts ? glanceView(parts, glanceParts(identity())) : { status: '', tiles: [] };
    draw(view.tiles);
    const status = refused ? GLANCE_TEXT.refused : pass ? (view.tiles.length ? GLANCE_TEXT.refreshing : GLANCE_TEXT.reading) : view.status;
    if ($('project-glance-status').textContent !== status) $('project-glance-status').textContent = status;
  }

  const SUMMARIES = { level: summarizeLevel, modules: summarizeModules, inbox: summarizeWaiting, agents: reply => summarizePostures(reply), connectors: summarizeConnectors };
  function answered(name, value) {
    if (!pass) { parts = mergeGlance(parts, { [name]: value }, now()); show(); return; }
    pass.fresh[name] = value ?? pass.fresh[name] ?? null; pass.waiting.delete(name);
    readOwnerParts();
    if (pass.waiting.size) return;
    const { fresh } = pass; pass = null;
    parts = mergeGlance(parts, fresh, now()); show();
  }
  /** Follow one read of a part, sent here or elsewhere. Only the newest one of each part counts, and only
   * while its project and connection are open. Resolves to whether it failed. */
  async function watch(name, pending) {
    const read = reads.begin(name); let value = null; let failure = null;
    try { value = SUMMARIES[name](await pending, read.project?.id); } catch (error) { failure = error ?? new Error('The read failed.'); }
    if (!read.project || !read.live() || refused || !glanceParts(identity()).includes(name)) return Boolean(failure);
    if (failure && autonomyRefusal(failure)) { reads.cancel(); refused = true; parts = pass = null; show(); } else answered(name, value);
    return Boolean(failure);
  }
  /** The agents and the connections, once per pass. A refusal of these routes ends the desktop connection,
   * so they wait until the inbox or the level, which need the same access but survive a refusal, was read.
   * When neither could be read, they are not asked for and count as not read. */
  function readOwnerParts() {
    if (pass.asked) return;
    const { fresh, waiting } = pass;
    if (!fresh.level && !fresh.inbox) {
      if (waiting.has('level') || waiting.has('inbox')) return;
      for (const name of ['agents', 'connectors']) if (waiting.delete(name)) fresh[name] = null;
      return;
    }
    pass.asked = true; const started = scope();
    const own = async (name, send) => { if (await watch(name, Promise.resolve().then(send))) await ended(started); };
    if (waiting.has('agents') && !pass.agentsElsewhere) void own('agents', () => api.hostedAgents(started.connectionId, started.project.id));
    if (waiting.has('connectors')) void own('connectors', () => api.listMcpConnections(started.connectionId, { offset: 0, limit: GLANCE_CONNECTIONS }));
  }

  return {
    watch,
    /** Start reading every part for the project that was just selected, before its other reads start.
     * `agentsElsewhere`: the open agents view reads the agents, and passes them to `watch`. */
    begin({ agentsElsewhere = false } = {}) {
      refused = false; pass = { fresh: {}, waiting: new Set(glanceParts(identity())), asked: false, agentsElsewhere };
      $('project-glance').hidden = false; show();
    },
    /** For a Refresh that may fail before it reads the project again. The function it returns marks what
     * is shown as read earlier, unless it was read again or replaced meanwhile. */
    marker() {
      const started = scope(); const shownThen = parts;
      return () => {
        if (!shownThen || shownThen !== parts || !current(started)) return;
        parts = mergeGlance(parts, Object.fromEntries(glanceParts(identity()).map(name => [name, null]))); show();
      };
    },
    clear({ keepSelection = false } = {}) {
      reads.cancel(); pass = null;
      if (keepSelection) return;
      parts = null; refused = false; $('project-glance').hidden = true; show();
    },
    availability() {},
  };
}
