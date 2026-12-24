// Sign-in page. The token is posted once and never stored by the browser.
import {
  MAX_CREDENTIAL_HEADER_BYTES, parseControlTokenFile, parseCredentialHeader, validControlToken,
} from '/control-credential.mjs';

const SIGN_IN_TIMEOUT_MS = 15000;
const MAX_WAIT_SECONDS = 120;

const $ = id => document.getElementById(id);
const form = $('login-form');
const tokenField = $('login-token');
const fileField = $('login-file');

function say(text) {
  // Show the alert before filling it: some screen readers miss text that was set while hidden.
  $('login-message').hidden = !text;
  $('login-message').textContent = text;
}

function applyTheme() {
  let saved = null;
  try { saved = JSON.parse(localStorage.getItem('tessera.appearance.v1')); } catch { /* storage is optional */ }
  const dark = matchMedia('(prefers-color-scheme: dark)').matches;
  document.documentElement.dataset.theme = ['light', 'dark'].includes(saved?.mode) ? saved.mode : dark ? 'dark' : 'light';
  document.documentElement.dataset.palette = ['plum', 'lagoon', 'graphite'].includes(saved?.palette) ? saved.palette : 'plum';
}

async function readToken() {
  const typed = tokenField.value.trim();
  const file = fileField.files[0];
  if (typed && file) throw new Error('Use either the token field or a file, not both.');
  if (file) {
    if (file.size > MAX_CREDENTIAL_HEADER_BYTES) throw new Error('That file is too large to be a credential.');
    const contents = await file.text();
    return file.name.endsWith('.control-token') ? parseControlTokenFile(contents) : parseCredentialHeader(contents);
  }
  if (typed.startsWith('Authorization:')) return parseCredentialHeader(typed);
  if (!validControlToken(typed)) throw new Error('Enter a control-plane token (43–4096 URL-safe characters), not a provider key.');
  return typed;
}

/** The wait a refusal asks for. A missing header or an HTTP date means no enforced wait. */
function retryAfterSeconds(response) {
  const value = response.headers.get('retry-after')?.trim() ?? '';
  return /^\d+$/.test(value) ? Math.min(Number(value), MAX_WAIT_SECONDS) : 0;
}

async function signIn() {
  const token = await readToken();
  const signal = AbortSignal.timeout(SIGN_IN_TIMEOUT_MS);
  let response;
  try {
    response = await fetch('/web/auth/login', { method: 'POST', credentials: 'same-origin', cache: 'no-store',
      redirect: 'error', signal, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token }) });
  } catch {
    // The web server waits for the control plane as long as this page waits for the web server.
    throw new Error(signal.aborted
      ? 'The Tessera web server or control plane did not answer in time. Check the network and try again.'
      : 'The Tessera web server or control plane is unavailable. Check the network and try again.');
  }
  if (response.ok) { location.replace('/'); return; }
  const body = await response.json().catch(() => null);
  // A proxy in front of this server answers in its own format. That says nothing about the credential.
  const fallback = [502, 503, 504].includes(response.status)
    ? `The Tessera web server or control plane is unavailable (${response.status}). Try again shortly.`
    : response.status === 429 ? 'Too many sign-in attempts. Wait before trying again.'
    : `Sign-in failed (${response.status}).`;
  const error = new Error(typeof body?.detail === 'string' ? body.detail : fallback);
  if (response.status === 429) error.waitSeconds = retryAfterSeconds(response);
  throw error;
}

form.addEventListener('submit', async event => {
  event.preventDefault();
  const button = $('login-submit');
  if (button.disabled) return;
  const used = fileField.files[0] && !tokenField.value.trim() ? fileField : tokenField;
  button.disabled = true;
  button.textContent = 'Signing in…';
  say('');
  let failed = false;
  let waitSeconds = 0;
  try { await signIn(); } catch (error) {
    failed = true;
    waitSeconds = error.waitSeconds ?? 0;
    say(error.message);
  } finally {
    form.reset();
    button.disabled = waitSeconds > 0;
    button.textContent = 'Sign in';
    // Announce only the end of the wait; a countdown would keep interrupting a screen reader.
    if (waitSeconds) setTimeout(() => { button.disabled = false; say('You can try signing in again now.'); }, waitSeconds * 1000);
    // The form was cleared and the disabled button lost focus, so return to the field to fill in.
    if (failed) used.focus();
  }
});

applyTheme();
if (location.hash === '#expired') say('Your session ended. Sign in again.');
// Following a link from another site withholds the Strict cookie, so a signed-in browser can
// land here. A same-origin request carries it.
fetch('/web/auth/session', { credentials: 'same-origin', cache: 'no-store' })
  .then(response => { if (response.ok) location.replace('/'); }, () => {});
