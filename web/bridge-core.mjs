/** In-browser replacement for the desktop preload bridge and main-process handlers.
 * It drives the unmodified desktop ControlConnection over a same-origin transport. The real
 * bearer token stays in the web server; this page holds a session cookie it cannot read and
 * a CSRF token. No desktop imports here, so Node tests can inject every dependency.
 */
import {
  connectionFreeMethods, desktopOnlyMethods, proxiedMethods,
} from './bridge-methods.mjs';

// ControlConnection insists on an HTTPS origin and a well-formed token. Neither is real:
// `.invalid` never resolves, and the adapter strips the placeholder before any request.
export const SENTINEL_ENDPOINT = 'https://control.invalid';
const PLACEHOLDER_TOKEN = 'A'.repeat(43);
const API_PREFIX = '/web/api';
const CSRF_HEADER = 'X-Tessera-Web-CSRF';
const MAX_ARGUMENT_CHARS = 128 * 1024;
const MAX_EXPORT_BYTES = 4 * 1024 * 1024;
const SESSION_TIMEOUT_MS = 15000;
// The one 502 the proxy sends after the control plane did answer; see web_proxy.py.
const TOO_LARGE_DETAIL = 'Control response is too large.';
// Sent by web_server.py before it forwards anything, so the refused request had no effect.
const STALE_CSRF_DETAIL = 'CSRF token is missing or wrong.';
const RESOURCE_ID = /^[A-Za-z0-9_-]{1,128}$/;

const detailOf = async response => (await response.clone().json().catch(() => null))?.detail;

/** Whether a reply means that the control plane was not reached. An unreadable 502 comes from
 * another proxy in front of this server, so it counts too. Only such a proxy sends a 504. */
async function isUnreachable(response) {
  if (response.status === 504) return true;
  return response.status === 502 && await detailOf(response) !== TOO_LARGE_DETAIL;
}

/** Mark a refusal of this server's own: the control plane never saw the request. For a Trading
 * method ControlConnection then reports `sent: false`, and treats a 403 as a lost session. */
const unsent = response => Object.defineProperty(response, 'unsent', { value: true });

/** Wait for shared work, but no longer than this request may take. */
function untilAborted(promise, signal) {
  if (!signal) return promise;
  return new Promise((resolve, reject) => {
    const abort = () => reject(signal.reason);
    if (signal.aborted) abort();
    else signal.addEventListener('abort', abort, { once: true });
    promise.then(resolve, reject).finally(() => signal.removeEventListener('abort', abort));
  });
}

/** A fetch for ControlConnection that sends its requests to this server's proxy.
 * `refreshSession` renews what `csrf` returns after another tab signed in again. It resolves to
 * 'renewed', 'expired' (and has reported that itself) or 'changed' for another identity. */
export function createAdapterFetch({ fetchImpl, csrf, onUnauthorized = () => {}, refreshSession = null }) {
  return async (url, init = {}) => {
    if (typeof url !== 'string' || !url.startsWith(`${SENTINEL_ENDPOINT}/`)) throw new Error('Unexpected control request.');
    const token = csrf();
    if (!token) throw new Error('No web session.');
    const headers = Object.fromEntries(Object.entries(init.headers ?? {})
      .filter(([name]) => name.toLowerCase() !== 'authorization'));
    // Leave `mode` at its default. With `mode: 'same-origin'` the no-referrer policy makes
    // browsers send `Origin: null` on POST, which the server rightly refuses.
    const send = current => fetchImpl(API_PREFIX + url.slice(SENTINEL_ENDPOINT.length), {
      method: init.method ?? 'GET', headers: { ...headers, [CSRF_HEADER]: current }, body: init.body,
      redirect: 'error', signal: init.signal, credentials: 'same-origin', cache: 'no-store',
    });
    let response = await send(token);
    // Replay once at most, and only a body that can be sent twice.
    const replayable = init.body == null || typeof init.body === 'string';
    if (refreshSession && replayable && response.status === 403 && await detailOf(response) === STALE_CSRF_DETAIL) {
      // Another request may have renewed the token while this one was on its way.
      let outcome = 'renewed';
      if (csrf() === token) {
        try { outcome = await untilAborted(refreshSession(), init.signal); } catch (error) {
          if ((init.method ?? 'GET') === 'GET') throw error;
          // The command was refused before it was forwarded, so its outcome is known. A 503 takes
          // ControlConnection offline without the warning that the command may have been recorded.
          return unsent(new Response(null, { status: 503 }));
        }
      }
      if (outcome === 'expired') return unsent(new Response(null, { status: 401 }));
      const renewed = csrf();
      if (outcome === 'renewed' && renewed) response = await send(renewed);
    }
    if (response.status === 401) onUnauthorized();
    if (response.status === 403 && await detailOf(response) === STALE_CSRF_DETAIL) return unsent(response);
    // Fail as a direct connection would. ControlConnection then goes offline, for artifact
    // downloads too, and still says that the outcome of an interrupted command is unknown.
    if (await isUnreachable(response)) throw new Error('Control plane is unavailable.');
    return response;
  };
}

/** The MCP sign-in address this page may navigate to, or a refusal. The host (with its port) must
 * be the one pinned when the connector was admitted. Stricter than the desktop's
 * validateMcpOAuthUrl: HTTPS only, with no loopback exception. */
export function checkedMcpOAuthUrl(url, pinnedEndpoint) {
  let target; let pinned;
  try {
    if (typeof url !== 'string' || url.length > 8192 || typeof pinnedEndpoint !== 'string' || pinnedEndpoint.length > 2048) throw new Error();
    target = new URL(url); pinned = new URL(pinnedEndpoint);
  } catch { throw new Error('Invalid MCP authorization URL.'); }
  if ([target, pinned].some(item => item.protocol !== 'https:' || item.username || item.password)) {
    throw new Error('Refused: MCP sign-in needs an HTTPS authorization URL without credentials. Nothing was opened.');
  }
  if (target.host !== pinned.host) {
    throw new Error("Refused: the authorization URL does not match this connector's pinned authorization endpoint. Nothing was opened.");
  }
  return target.href;
}

/** Build the object installed as `window.tessera`. */
export function createBridge({ ControlConnection, fetchImpl, origin, navigate, saveBlob, subtle = null }) {
  let csrf = null;
  let connecting = false;
  let selectedStudy = null;
  let exporting = false;
  let retrievingArtifact = false;

  let refreshing = null;

  const onUnauthorized = () => { csrf = null; navigate('/login#expired'); };
  const connection = new ControlConnection(createAdapterFetch({
    fetchImpl, csrf: () => csrf, onUnauthorized,
    // Requests refused together share one refresh.
    refreshSession: () => refreshing ??= renewSession().finally(() => { refreshing = null; }),
  }));

  const authRequest = async (path, init) => {
    try {
      return await fetchImpl(path, { ...init, credentials: 'same-origin', cache: 'no-store',
        redirect: 'error', signal: AbortSignal.timeout(SESSION_TIMEOUT_MS) });
    } catch { throw new Error('The Tessera web server is unavailable. Check the network, then reconnect.'); }
  };
  /** The current session's CSRF token, or null when nobody is signed in. */
  const readSession = async () => {
    const response = await authRequest('/web/auth/session', { method: 'GET' });
    if (response.status === 401) return null;
    const body = response.ok ? await response.json().catch(() => null) : null;
    if (typeof body?.csrf !== 'string' || !body.csrf) throw new Error(`The web session could not be read (${response.status}).`);
    return body.csrf;
  };
  // Always read afresh: another tab may have signed in again and replaced the session.
  const loadSession = async () => {
    csrf = null;
    csrf = await readSession();
    return csrf !== null;
  };
  /** Follow a sign-in in another tab, but only as the same identity: this page shows that
   * identity's records, and a replayed command must not be recorded under another one. */
  async function renewSession() {
    const stale = csrf;
    const fresh = await readSession();
    // Connecting or signing out here meanwhile has replaced the token already.
    if (csrf !== stale) return 'changed';
    if (fresh === null) { onUnauthorized(); return 'expired'; }
    const known = connection.status();
    if (known) {
      const response = await authRequest(`${API_PREFIX}/me`, { method: 'GET', headers: { [CSRF_HEADER]: fresh } });
      if (csrf !== stale) return 'changed';
      if (response.status === 401) { onUnauthorized(); return 'expired'; }
      if (response.status === 403) return 'changed';
      const identity = response.ok ? await response.json().catch(() => null) : null;
      if (!identity) throw new Error(`The signed-in identity could not be read (${response.status}).`);
      if (csrf !== stale) return 'changed';
      const same = identity.principal_id === known.principalId && identity.org_id === known.organizationId &&
        identity.role === known.role && (identity.kind ?? null) === known.kind &&
        (identity.project_id ?? null) === known.projectId;
      if (!same) return 'changed';
    }
    csrf = fresh;
    return 'renewed';
  }

  const status = () => {
    const state = connection.status();
    return state && { ...state, endpoint: origin };
  };

  async function exportJson({ id, current, load, valid, invalid, tooLarge, filename }) {
    if (exporting) throw new Error('An export is already in progress.');
    exporting = true;
    try {
      if (!current()) return { status: 'stale' };
      const exported = await load(id);
      if (!current()) return { status: 'stale' };
      if (!valid(exported)) throw new Error(invalid);
      const bytes = new TextEncoder().encode(`${JSON.stringify(exported)}\n`);
      if (bytes.length > MAX_EXPORT_BYTES) throw new Error(tooLarge);
      // A browser never reports a cancelled download: "saved" means handed to the browser.
      saveBlob(bytes, filename, 'application/json');
      return { status: 'saved', basename: filename };
    } finally { exporting = false; }
  }

  const handlers = {
    status,
    async connect(settings) {
      if (connecting) throw new Error('Connection selection is already in progress.');
      if (!settings || typeof settings !== 'object') throw new Error('Connection settings are required.');
      connecting = true;
      selectedStudy = null;
      connection.disconnect();
      try {
        if (!await loadSession()) { navigate('/login'); return null; }
        // The endpoint field is ignored: the server fixed its control plane at startup.
        await connection.connect({ id: connection.commandId(), name: settings.name,
          endpoint: SENTINEL_ENDPOINT, token: PLACEHOLDER_TOKEN });
        return status();
      } finally { connecting = false; }
    },
    async disconnect() {
      selectedStudy = null;
      connection.disconnect();
      if (await loadSession()) {
        const response = await authRequest('/web/auth/logout', { method: 'POST', headers: { [CSRF_HEADER]: csrf } });
        csrf = null;
        if (!response.ok && response.status !== 401) {
          throw new Error('Sign-out was not confirmed, so this session may still be active. Try again.');
        }
      }
      navigate('/login');
    },
    commandId: () => connection.commandId(),
    studySelection(studyId, selection, projectId) {
      if (!Number.isSafeInteger(selection) || selection < 0) throw new Error('Invalid study selection.');
      selectedStudy = studyId === null ? null : { id: connection.status()?.id, studyId, selection, projectId };
    },
    // Protected enrollment is desktop-only, so there is no pending native work to cancel.
    secretContext(projectId) {
      if (projectId !== null && (typeof projectId !== 'string' || !RESOURCE_ID.test(projectId))) throw new Error('Invalid project context.');
    },
    // A top-level navigation: this page is left, and the provider returns to the server's callback.
    // The pin is read from the connector record here, never taken from the caller.
    async openMcpOAuthUrl(connectorId, url) {
      const current = connection.captureOperationContext();
      const connector = await connection.getMcpConnector(connectorId);
      const target = checkedMcpOAuthUrl(url, connector?.connector_id === connectorId ? connector.oauth_authorization_endpoint : null);
      if (!current()) throw new Error('Connection changed.');
      navigate(target);
      return { opened: true };
    },
    saveStudyExport(studyId, selection) {
      const id = connection.status()?.id;
      const projectId = selectedStudy?.projectId;
      const current = () => connection.status()?.id === id && selectedStudy?.id === id &&
        selectedStudy.studyId === studyId && selectedStudy.selection === selection;
      if (current() && ![studyId, projectId].every(value => typeof value === 'string' && RESOURCE_ID.test(value))) {
        throw new Error('Select a valid study first.');
      }
      return exportJson({ id: studyId, current, load: value => connection.studyExport(value),
        valid: ledger => ledger?.completeness === 'complete_in_scope_study_ledger' &&
          ledger.study?.id === studyId && ledger.study?.project_id === projectId &&
          ['variants', 'sources', 'findings', 'corrections', 'events'].every(
            key => Array.isArray(ledger[key]) && ledger[key].length <= 1000),
        invalid: 'Control plane did not return a complete selected study ledger.',
        tooLarge: 'Study export exceeds the byte limit.', filename: `tessera-study-${studyId}.json` });
    },
    saveExperimentExport(experimentId) {
      const id = connection.status()?.id;
      if (typeof experimentId !== 'string' || !RESOURCE_ID.test(experimentId)) throw new Error('Select a valid experiment first.');
      return exportJson({ id: experimentId, current: () => connection.status()?.id === id,
        load: value => connection.experimentExport(value),
        valid: exported => Boolean(exported) && typeof exported === 'object' && !Array.isArray(exported) &&
          exported.experiment?.id === experimentId,
        invalid: 'Control plane did not return the selected experiment export.',
        tooLarge: 'Experiment export exceeds the byte limit.', filename: `tessera-experiment-${experimentId}.json` });
    },
    async saveReleasedArtifact(manifestId, artifactId) {
      if (!subtle) throw new Error('Artifact download needs HTTPS so the bytes can be verified.');
      if (retrievingArtifact) throw new Error('An artifact retrieval is already in progress.');
      retrievingArtifact = true;
      try {
        const current = connection.captureOperationContext();
        if (!current()) return { status: 'stale' };
        if (![manifestId, artifactId].every(value => typeof value === 'string' && RESOURCE_ID.test(value))) {
          throw new Error('Select a valid released artifact.');
        }
        const artifact = await connection.retrieveReleasedArtifact(manifestId, artifactId);
        if (!current()) return { status: 'stale' };
        const digest = new Uint8Array(await subtle.digest('SHA-256', artifact.content));
        const actual = Array.from(digest, byte => byte.toString(16).padStart(2, '0')).join('');
        if (!current()) return { status: 'stale' };
        if (!/^[a-f0-9]{64}$/.test(artifact.sha256 ?? '') || actual !== artifact.sha256) {
          throw new Error('Released artifact retrieval integrity check failed.');
        }
        const filename = `tessera-artifact-${artifactId}`;
        saveBlob(artifact.content, filename, 'application/octet-stream');
        return { status: 'saved', basename: filename, sha256: artifact.sha256 };
      } finally { retrievingArtifact = false; }
    },
  };
  for (const name of proxiedMethods) handlers[name] = (...args) => connection[name](...args);
  for (const [name, reason] of Object.entries(desktopOnlyMethods)) {
    handlers[name] = () => { throw new Error(reason); };
  }

  // The same gate as the desktop's IPC handler: a size cap, then the connection ID check.
  const connectionFree = new Set(connectionFreeMethods);
  let inFlight = 0;
  const api = {};
  for (const [name, handler] of Object.entries(handlers)) {
    api[name] = async (...args) => {
      if (JSON.stringify(args).length > MAX_ARGUMENT_CHARS) throw new Error('Request is too large.');
      if (!connectionFree.has(name)) connection.assertActive(args.shift());
      inFlight++;
      try { return await handler(...args); } finally { inFlight--; }
    };
  }

  // For web-shell.mjs only; the renderer keeps to the desktop contract above.
  const link = Object.freeze({
    /** Whether the page is waiting for a request of its own. */
    busy: () => inFlight > 0,
    /** One small read: 'online', 'offline', 'expired' (going to sign-in) or 'disconnected'. */
    async probe() {
      if (!csrf) return 'expired';
      try { await connection.recovery(); } catch { /* The connection state below says why. */ }
      if (!csrf) return 'expired';
      return connection.status()?.health ?? 'disconnected';
    },
  });
  return { api: Object.freeze(api), connection, link };
}
