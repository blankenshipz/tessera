/** Web-only page furniture around the unmodified desktop renderer: automatic connection,
 * recovery after an outage, connection messages, sign-out, desktop-only notes, the mobile top bar and drawer, and
 * table labels. It reads the renderer's DOM. Its only control-plane call is the recovery check.
 */
// The same query as mobile.css.
const NARROW = '(max-width: 900px), (max-width: 1000px) and (max-height: 500px)';
const FOCUSABLE = 'button, a, input, select, textarea, summary';
const DRAWER_CLOSERS = '#projects button, #workspace-navigation button, #server-navigation button, .sidebar-tools button';

/** Copy each column heading onto its cells, so CSS can stack a row as a labelled card.
 * Explicit roles keep the table semantics that `display: block` would otherwise remove. */
export function labelTable(table) {
  const headings = [...table.querySelectorAll('th')].map(cell => cell.textContent);
  table.setAttribute('role', 'table');
  for (const row of table.querySelectorAll('tr')) row.setAttribute('role', 'row');
  for (const cell of table.querySelectorAll('th')) cell.setAttribute('role', 'columnheader');
  for (const row of table.querySelectorAll('tbody tr')) {
    [...row.children].forEach((cell, index) => {
      cell.setAttribute('role', 'cell');
      cell.dataset.label = headings[index] ?? '';
    });
  }
}

/** `connecting` lasts until the renderer first writes a connection status. */
export function connectionPhase(text) {
  if (text.trim() === 'Not connected') return 'disconnected';
  return text.split('\n').at(-1) === 'online' ? 'online' : 'offline';
}

const FIRST_RETRY_MS = 5000;
const MAX_RETRY_MS = 30000;
// How often a check that someone asked for looks whether the page's own request has ended.
const BUSY_RETRY_MS = 500;
// A connection that drops again within this time keeps its longer delay.
const STABLE_MS = 60000;
const BACK_ONLINE_MS = 8000;
const UNKNOWN_OUTCOME = 'A command was interrupted and may have been recorded. Check its history before sending it again.';

/** Checks an offline connection with one small request at a time until `probe` reports a change.
 * `recovered` then acts on it. `failed` hears of each check that found no change. */
export function createRetry({ probe, busy, hidden, recovered, failed = () => {}, timers = globalThis, now = Date.now }) {
  let active = false;
  let checking = false;
  let asked = false; // Someone is waiting for a check that has not been answered yet.
  let pending = null;
  let timer = null;
  let delay = FIRST_RETRY_MS;
  let endedAt = -Infinity;
  const cancel = () => { if (timer !== null) timers.clearTimeout(timer); timer = null; };
  const schedule = () => {
    cancel();
    if (active && !checking && !hidden()) timer = timers.setTimeout(check, asked ? BUSY_RETRY_MS : delay);
  };
  const end = () => { cancel(); if (active) endedAt = now(); active = asked = false; };
  async function check() {
    cancel();
    if (checking) { await pending; return; }
    if (!active || hidden()) return;
    // The page's own request will report the state, and must not be disturbed.
    if (busy()) { schedule(); return; }
    checking = true;
    pending = (async () => { try { return await probe(); } catch { return 'offline'; } })();
    const result = await pending;
    checking = false;
    if (!active) return;
    delay = Math.min(delay * 2, MAX_RETRY_MS);
    if (result === 'offline') { asked = false; schedule(); failed(); return; }
    if (busy() || hidden()) { schedule(); return; }
    // End first: if acting on the result fails, the renderer reports offline and starts again.
    end();
    recovered(result);
  }
  return {
    start() {
      if (active) return;
      if (now() - endedAt >= STABLE_MS) delay = FIRST_RETRY_MS;
      active = true;
      schedule();
    },
    stop: end,
    /** The network or the tab came back: check now instead of waiting. */
    wake: check,
    /** Someone asked: check now, or as soon as the page's own request ends, and start again from
     * the shortest delay. `failed`, `recovered` or a change of connection answers it. */
    checkNow() {
      if (!active) return undefined;
      delay = FIRST_RETRY_MS;
      asked = true;
      return check();
    },
    /** The tab was hidden: wait for `wake`. */
    pause: cancel,
  };
}

const PAGE_FAILED = 'Something went wrong on this page. Records on the control plane are not affected. Reload the page to continue.';
const DEVICE_OFFLINE = 'This device is offline. What is on the screen may be out of date.';
const clockTime = ms => new Date(ms).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

/** The last resort when the shell cannot be installed: it relies on nothing but the page body. */
export function showInstallFailure(document, window) {
  const box = document.createElement('div');
  box.id = 'web-install-error';
  const message = document.createElement('p');
  message.setAttribute('role', 'alert');
  message.textContent = PAGE_FAILED;
  const reload = document.createElement('button');
  reload.type = 'button';
  reload.textContent = 'Reload page';
  reload.addEventListener('click', () => window.location.reload());
  box.append(message, reload);
  document.body.append(box);
}

export function installShell({ document, window, api, link, matchMedia, MutationObserver, Event, timers = globalThis, now,
  formatTime = clockTime }) {
  const root = document.documentElement;
  const $ = id => document.getElementById(id);
  const make = (tag, { id, text, className } = {}) => {
    const node = document.createElement(tag);
    if (id) node.id = id;
    if (text) node.textContent = text;
    if (className) node.className = className;
    if (tag === 'button') node.type = 'button';
    return node;
  };
  const watch = (node, update) => {
    new MutationObserver(update).observe(node, { childList: true, characterData: true, subtree: true });
    update();
  };

  const aside = document.querySelector('aside');
  const main = $('main-content');
  const connectionStatus = $('connection-status');

  // Connection: the server chose the control plane, so there is nothing to select here.
  for (const id of ['connection-open', 'local-control-start']) $(id).dataset.webHidden = 'true';
  $('disconnect').textContent = 'Sign out';

  const panel = make('section', { id: 'web-session', className: 'card' });
  panel.setAttribute('aria-label', 'Connection');
  const reconnect = make('button', { id: 'web-reconnect', text: 'Reconnect' });
  const signOut = make('button', { id: 'web-signout', text: 'Sign out' });
  const panelStatus = make('p', { id: 'web-session-status', text: 'Not connected to the control plane.' });
  panelStatus.setAttribute('role', 'status'); // A failed sign-out is reported here.
  panel.append(panelStatus, reconnect, signOut);
  panel.hidden = true;
  // Always present and never hidden, so that a screen reader announces changes to its text.
  const banner = make('p', { id: 'web-connection-message' });
  banner.setAttribute('role', 'status');
  // Outside the status, so that its label is never read out as part of a message.
  const retryNow = make('button', { id: 'web-retry', text: 'Retry now' });
  retryNow.setAttribute('aria-describedby', banner.id);
  retryNow.hidden = true;
  // Advisory only: a device can report a network that does not reach the control plane.
  const network = make('p', { id: 'web-network' });
  network.setAttribute('role', 'status');
  // Not announced: the banner already reports the outage.
  const stale = make('p', { id: 'web-stale', className: 'muted' });
  stale.hidden = true;
  const failure = make('section', { id: 'web-error' });
  failure.setAttribute('role', 'alert');
  failure.hidden = true;
  const reloadPage = make('button', { id: 'web-error-reload', text: 'Reload page' });
  const dismissFailure = make('button', { id: 'web-error-dismiss', text: 'Dismiss' });
  failure.append(make('p', { text: PAGE_FAILED }), reloadPage, dismissFailure);
  $('notice').after(panel, banner, retryNow, network, stale, failure);

  // An unexpected error can leave a half-drawn page. Its own text is never shown, because it may
  // hold server data.
  reloadPage.addEventListener('click', () => window.location.reload());
  dismissFailure.addEventListener('click', () => { failure.hidden = true; main.focus({ preventScroll: true }); });
  window.addEventListener('error', event => {
    if (event.error?.name !== 'AbortError') failure.hidden = false;
  });
  window.addEventListener('unhandledrejection', event => {
    // While the page is not online, the banner already explains why a request failed.
    if (event.reason?.name !== 'AbortError' && root.dataset.webConnection === 'online') failure.hidden = false;
  });

  // Mobile top bar and drawer.
  aside.id = 'web-sidebar';
  const menu = make('button', { id: 'web-menu', text: 'Menu' });
  menu.setAttribute('aria-controls', aside.id);
  menu.setAttribute('aria-haspopup', 'dialog');
  const title = make('div', { id: 'web-title' });
  const project = make('strong', { id: 'web-title-project' });
  const view = make('span', { id: 'web-title-view' });
  title.append(project, view);
  // The inbox entry of the sidebar is out of sight while the drawer is closed.
  const inbox = make('button', { id: 'web-inbox' });
  const inboxCount = make('span', { id: 'web-inbox-count' });
  inbox.append(make('span', { text: 'Inbox' }), inboxCount);
  inbox.hidden = true;
  const badge = make('span', { id: 'web-status' });
  const topbar = make('div', { id: 'web-topbar' });
  topbar.setAttribute('role', 'banner');
  topbar.append(menu, title, inbox, badge);
  const scrim = make('div', { id: 'web-scrim' });
  aside.before(topbar, scrim);
  // The open drawer is modal, so it needs its own way out for touch screen readers.
  const closeMenu = make('button', { id: 'web-menu-close', text: 'Close menu' });
  aside.prepend(closeMenu);

  const isOpen = () => root.dataset.drawer === 'open';
  const setDrawer = (open, { restoreFocus = true } = {}) => {
    const changed = isOpen() !== open;
    root.dataset.drawer = open ? 'open' : 'closed';
    menu.setAttribute('aria-expanded', String(open));
    main.inert = open;
    // Only the open drawer is a dialog; otherwise the sidebar stays a landmark.
    if (open) { aside.setAttribute('role', 'dialog'); aside.setAttribute('aria-modal', 'true'); }
    else { aside.removeAttribute('role'); aside.removeAttribute('aria-modal'); }
    if (!changed) return;
    if (open) aside.focus();
    else if (restoreFocus) menu.focus();
  };
  const keepFocusInDrawer = event => {
    const stops = [...aside.querySelectorAll(FOCUSABLE)].filter(node => !node.disabled && node.getClientRects().length);
    const current = document.activeElement;
    const edge = event.shiftKey ? stops[0] : stops.at(-1);
    const inside = current !== aside && aside.contains(current);
    // From the drawer itself, Tab already moves to its first control.
    if (inside ? current !== edge : current === aside && !event.shiftKey) return;
    event.preventDefault();
    (event.shiftKey ? stops.at(-1) : stops[0]).focus();
  };
  aside.tabIndex = -1;
  setDrawer(false);
  menu.addEventListener('click', () => setDrawer(!isOpen()));
  scrim.addEventListener('click', () => setDrawer(false));
  closeMenu.addEventListener('click', () => setDrawer(false));
  aside.addEventListener('click', event => {
    if (isOpen() && event.target.closest(DRAWER_CLOSERS)) setDrawer(false);
  });
  document.addEventListener('keydown', event => {
    // An open dialog owns Escape and Tab.
    if (!isOpen() || document.querySelector('dialog[open]')) return;
    if (event.key === 'Escape') setDrawer(false);
    if (event.key === 'Tab') keepFocusInDrawer(event);
  });
  // Rotating or widening to the two-column layout must not leave the workspace inert.
  matchMedia(NARROW).addEventListener('change', event => {
    if (!event.matches) setDrawer(false, { restoreFocus: false });
  });

  inbox.addEventListener('click', () => {
    setDrawer(false, { restoreFocus: false });
    $('view-inbox').click();
    main.focus({ preventScroll: true });
  });
  // The renderer keeps the count, such as "3 waiting", and leaves it empty when there is none.
  watch($('inbox-badge'), () => {
    const waiting = $('inbox-badge').textContent.trim();
    [inboxCount.textContent] = waiting.split(' ');
    inboxCount.hidden = !waiting;
    inbox.setAttribute('aria-label', waiting ? `Inbox, ${waiting}` : 'Inbox');
  });
  watch($('project-title'), () => { project.textContent = project.title = $('project-title').textContent; });
  watch($('workspace-view-title'), () => { view.textContent = view.title = $('workspace-view-title').textContent; });

  // Recovery. Refresh reloads the page's records but also clears its forms, so it runs by itself
  // only when there is nothing to lose. Loading further projects is the renderer's smallest
  // action that updates its connection state, and it leaves everything else alone.
  let outcomeUnknown = false;
  let keptPage = false;
  let automatic = false;
  let wasOffline = false;
  let backOnline = null; // The timer that ends the "Back online." message.
  const openDialog = () => [...document.querySelectorAll('dialog[open]')].at(-1);
  // An open dialog covers the banner, and the renderer clears the dialog's own message.
  const dialogWarning = make('p', { className: 'dialog-notice', text: UNKNOWN_OUTCOME });
  dialogWarning.setAttribute('role', 'alert');
  const warnInDialog = dialog => {
    if (dialogWarning.parentNode === dialog) return;
    dialog.prepend(dialogWarning);
    dialog.addEventListener('close', () => dialogWarning.remove(), { once: true });
  };
  // Without a `selected` attribute, a list starts at its first enabled option.
  const selectChanged = ({ options, selectedIndex }) => {
    const all = [...options];
    const marked = all.findLastIndex(option => option.defaultSelected);
    return selectedIndex !== (marked >= 0 ? marked : all.findIndex(option => !option.disabled));
  };
  // Refresh leaves these filters alone. The administration page is kept while it is open,
  // and closing it discards its forms.
  const hasDraft = () => [...main.querySelectorAll('textarea, input, select')]
    .filter(field => !['delegation-status', 'trading-scenario', 'trading-proposal-kind', 'inbox-scope', 'inbox-snoozed', 'inbox-level-of', 'inbox-level-id'].includes(field.id) && !$('admin-workspace').contains(field))
    .some(field => field.options ? selectChanged(field)
      // The value of a checkbox is what a form would send ("on"), not whether it is checked.
      : ['checkbox', 'radio'].includes(field.type) ? field.checked !== field.defaultChecked
      : field.value !== field.defaultValue);
  const recovered = result => {
    reloading = true;
    if (result === 'expired') return; // The bridge is already going to the sign-in page.
    if (result === 'disconnected') { $('projects-more').click(); return; }
    const dialog = openDialog();
    if (outcomeUnknown && dialog) warnInDialog(dialog);
    // Refresh is disabled when the outage interrupted connecting.
    if ($('refresh').disabled) { connect(); return; }
    keptPage = Boolean(dialog) || !$('admin-workspace').hidden || hasDraft();
    automatic = true;
    $(keptPage ? 'projects-more' : 'refresh').click();
    automatic = false;
  };
  const retry = createRetry({ probe: () => link.probe(), busy: () => link.busy(),
    hidden: () => document.hidden, recovered, timers, now,
    failed: () => { endChecking(); showMessage(root.dataset.webConnection); } });
  // The renderer replaces its message on the next action, even one that is refused while offline.
  // So note an unknown outcome when it appears, not at recovery.
  watch($('notice'), () => {
    if (/outcome(?: is)? unknown/i.test($('notice').textContent)
      && connectionPhase(connectionStatus.textContent) === 'offline') outcomeUnknown = true;
  });
  const onlineMessage = () => [
    outcomeUnknown && UNKNOWN_OUTCOME,
    keptPage && 'Back online. This page was not reloaded, to keep your open work. Refresh when you are done.',
  ].filter(Boolean).join(' ') || (backOnline !== null ? 'Back online.' : '');
  let checkingNow = false; // Only a check someone asked for is worth announcing.
  let reloading = false; // A check succeeded, and the renderer has yet to report the connection.
  const endChecking = () => {
    checkingNow = reloading = false;
    retryNow.setAttribute('aria-disabled', 'false');
  };
  const showMessage = phase => {
    const message = phase === 'online' ? onlineMessage()
      : phase === 'connecting' ? 'Connecting to the control plane…'
      : phase !== 'offline' ? ''
      : checkingNow ? 'Checking the control plane now…'
      : 'Control plane unreachable or not ready. Retrying automatically…';
    // Rewriting the same text could announce it again.
    if (banner.textContent !== message) banner.textContent = message;
  };
  retryNow.addEventListener('click', () => {
    if (checkingNow) return undefined;
    checkingNow = true;
    // Not `disabled`, which would drop keyboard focus.
    retryNow.setAttribute('aria-disabled', 'true');
    showMessage(root.dataset.webConnection);
    return retry.checkNow();
  });
  const endBackOnline = () => { if (backOnline !== null) timers.clearTimeout(backOnline); backOnline = null; };
  $('refresh').addEventListener('click', () => {
    if (automatic) return;
    keptPage = false;
    // While offline this may fail, so the warning has not been acted on yet.
    if (root.dataset.webConnection !== 'online') return;
    outcomeUnknown = false;
    endBackOnline();
    showMessage('online');
  });
  const showNetwork = offline => {
    network.textContent = offline ? DEVICE_OFFLINE : '';
    if (offline) root.dataset.webNetwork = 'offline'; else delete root.dataset.webNetwork;
  };
  showNetwork(window.navigator?.onLine === false);
  window.addEventListener('offline', () => showNetwork(true));
  window.addEventListener('online', () => { showNetwork(false); return retry.wake(); });
  document.addEventListener('visibilitychange', () => { if (document.hidden) retry.pause(); else retry.wake(); });

  let lastOnlineAt = null;
  const showPhase = phase => {
    // The renderer repeats its old status while a reload is still running. Only an offline status
    // with nothing left in flight means that the reload failed.
    if (phase !== 'offline' || (reloading && !link.busy())) endChecking();
    root.dataset.webConnection = phase;
    badge.dataset.health = phase === 'online' ? 'online' : 'offline';
    badge.textContent = { connecting: 'Connecting…', online: 'Online', offline: 'Offline', disconnected: 'Not connected' }[phase];
    if (phase === 'online') lastOnlineAt = (now ?? Date.now)();
    stale.hidden = phase !== 'offline' || lastOnlineAt === null;
    if (!stale.hidden) stale.textContent = `Showing what was loaded by ${formatTime(lastOnlineAt)}. It may be out of date.`;
    // Hiding a focused button would send a keyboard user back to the top of the page.
    const signedIn = phase === 'online' || phase === 'offline';
    if (!signedIn && document.activeElement === inbox) main.focus({ preventScroll: true });
    inbox.hidden = !signedIn;
    if (phase !== 'disconnected' && panel.contains(document.activeElement)) main.focus({ preventScroll: true });
    panel.hidden = phase !== 'disconnected';
    if (phase !== 'offline' && document.activeElement === retryNow) main.focus({ preventScroll: true });
    retryNow.hidden = phase !== 'offline';
    $('projects').setAttribute('aria-busy', String(phase === 'connecting'));
    if (phase === 'online' && wasOffline) {
      backOnline = timers.setTimeout(() => { backOnline = null; showMessage(root.dataset.webConnection); }, BACK_ONLINE_MS);
    } else if (phase !== 'online') endBackOnline();
    // Connecting again is how an outage during sign-in ends.
    wasOffline = phase === 'offline' || (phase === 'connecting' && wasOffline);
    showMessage(phase);
    if (phase === 'offline') retry.start(); else retry.stop();
  };
  new MutationObserver(() => showPhase(connectionPhase(connectionStatus.textContent)))
    .observe(connectionStatus, { childList: true, characterData: true, subtree: true });

  const connect = () => {
    showPhase('connecting');
    $('connection-form').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }));
  };
  reconnect.addEventListener('click', connect);
  signOut.addEventListener('click', async () => {
    signOut.disabled = true;
    try { await api.disconnect(); } catch (error) { panelStatus.textContent = error.message; } finally { signOut.disabled = false; }
  });

  // Say why the desktop's native-only controls do nothing here.
  $('namespace-setup').after(make('p', { className: 'muted',
    text: 'Desktop-only: namespace setup needs the native kubeconfig picker in the Tessera desktop app.' }));
  $('admin-issuance-status').after(make('p', { className: 'muted',
    text: 'Desktop-only: credentials are never issued to a browser. Use the Tessera desktop app or the CLI.' }));

  const labelTables = node => {
    if (typeof node.querySelectorAll !== 'function') return;
    if (node.matches('table.data-table')) labelTable(node);
    node.querySelectorAll('table.data-table').forEach(labelTable);
  };
  new MutationObserver(records => {
    for (const record of records) record.addedNodes.forEach(labelTables);
  }).observe(document.body, { childList: true, subtree: true });
  labelTables(document.body);

  connect();
  return { setDrawer };
}

if (typeof window !== 'undefined' && window.tessera) {
  try {
    installShell({ document, window, api: window.tessera, link: window.tesseraWebLink, matchMedia: query => window.matchMedia(query), MutationObserver, Event });
  } catch (error) {
    console.error(error);
    showInstallFailure(document, window);
  }
}
