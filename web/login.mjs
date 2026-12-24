// Sign-in page. The token is posted once and never stored by the browser.
import {
  MAX_CREDENTIAL_HEADER_BYTES, parseControlTokenFile, parseCredentialHeader, validControlToken,
} from '/control-credential.mjs';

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

async function signIn() {
  const token = await readToken();
  let response;
  try {
    response = await fetch('/web/auth/login', { method: 'POST', credentials: 'same-origin', cache: 'no-store',
      redirect: 'error', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token }) });
  } catch { throw new Error('The Tessera web server is unavailable. Check the network and try again.'); }
  if (response.ok) { location.replace('/'); return; }
  const body = await response.json().catch(() => null);
  throw new Error(typeof body?.detail === 'string' ? body.detail : `Sign-in failed (${response.status}).`);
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
  try { await signIn(); } catch (error) { failed = true; say(error.message); } finally {
    form.reset();
    button.disabled = false;
    button.textContent = 'Sign in';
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
