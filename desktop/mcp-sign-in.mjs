/** The MCP sign-in window. Main process only.
 *
 * The control plane ties a sign-in to the browser that holds a cookie from the start reply. The
 * system browser never receives that reply, so the sign-in runs in its own window instead. Its
 * session is in memory, is used for one sign-in and holds nothing but that cookie at the start.
 */
import { createHash, randomUUID } from 'node:crypto';
import { ConnectionError, validateMcpOAuthUrl } from './connection.mjs';

const CALLBACK_PATH = '/mcp-oauth/callback';
const LIFETIME_SECONDS = 600; // as long as the sign-in itself
const LOOPBACK = ['127.0.0.1', 'localhost', '[::1]'];

/** The one cookie the callback needs, for the callback's own origin. The name is derived from the
 * sign-in's `state`, so a cookie of another sign-in, or any other cookie, is never used. */
export function signInCookie(authorizationUrl, setCookies) {
  const refuse = () => { throw new ConnectionError('The control plane did not bind this sign-in to this app. Nothing was opened.'); };
  let callback; let state;
  try {
    const query = new URL(authorizationUrl).searchParams;
    if (query.getAll('state').length !== 1 || query.getAll('redirect_uri').length !== 1) return refuse();
    state = query.get('state'); callback = new URL(query.get('redirect_uri'));
  } catch { return refuse(); }
  const secure = callback.protocol === 'https:';
  if (!(secure || (callback.protocol === 'http:' && LOOPBACK.includes(callback.hostname))) || !state ||
      callback.username || callback.password || callback.search || callback.hash || callback.pathname !== CALLBACK_PATH) return refuse();
  const name = `tessera_mcp_sign_in_${createHash('sha256').update(state).digest('hex').slice(0, 16)}`;
  for (const header of setCookies) {
    const [pair] = header.split(';', 1);
    if (pair.startsWith(`${name}=`) && /^[A-Za-z0-9_-]{43}$/.test(pair.slice(name.length + 1))) {
      return { url: callback.href, name, value: pair.slice(name.length + 1), path: CALLBACK_PATH, secure, httpOnly: true, sameSite: 'lax' };
    }
  }
  return refuse();
}

/** HTTPS anywhere, because providers send people through other sign-in hosts. Plain HTTP only for
 * the loopback origins this sign-in already names: its callback and its pinned endpoint. */
function mayVisit(url, plainOrigins) {
  try {
    const target = new URL(url);
    return target.protocol === 'https:' || (target.protocol === 'http:' && plainOrigins.includes(target.origin));
  } catch { return false; }
}

/** Opens the sign-in that `started` describes, if its address is on the pinned origin. */
export async function openSignInWindow({ BrowserWindow, session, parent, current }, { started, pinnedEndpoint }) {
  const target = validateMcpOAuthUrl(started.url, pinnedEndpoint);
  const cookie = signInCookie(target, started.cookies);
  const plainOrigins = [target, cookie.url].map(url => new URL(url).origin);
  // No `persist:` prefix: the session lives in memory and shares nothing with the app's own.
  const isolated = session.fromPartition(`tessera-mcp-sign-in-${randomUUID()}`);
  isolated.setPermissionRequestHandler((_contents, _permission, callback) => callback(false));
  isolated.setPermissionCheckHandler(() => false);
  isolated.on('will-download', event => event.preventDefault());
  await isolated.cookies.set({ ...cookie, expirationDate: Math.floor(Date.now() / 1000) + LIFETIME_SECONDS });
  if (!current()) throw new ConnectionError('Connection changed.');
  const window = new BrowserWindow({ width: 560, height: 760, parent, title: 'Sign in', autoHideMenuBar: true,
    webPreferences: { session: isolated, nodeIntegration: false, contextIsolation: true, sandbox: true,
      webSecurity: true, webviewTag: false, allowRunningInsecureContent: false } });
  const contents = window.webContents;
  const guard = (event, url) => { if (!mayVisit(event.url ?? url, plainOrigins)) event.preventDefault(); };
  contents.setWindowOpenHandler(() => ({ action: 'deny' }));
  contents.on('will-navigate', guard);
  contents.on('will-redirect', guard);
  contents.on('will-attach-webview', event => event.preventDefault());
  // There is no address bar, so the title names the host and a page cannot replace it.
  window.on('page-title-updated', event => event.preventDefault());
  contents.on('did-navigate', (_event, url) => { window.setTitle(`Sign in: ${new URL(url).host}`); });
  window.on('closed', () => { void isolated.clearStorageData().catch(() => {}); });
  // A provider that cannot be reached leaves an empty window, which the person closes.
  void Promise.resolve(window.loadURL(target)).catch(() => {});
}
