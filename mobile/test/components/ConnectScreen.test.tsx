import { describe, expect, it } from 'vitest';
import { ProfileEditScreen } from '../../src/features/connection/ProfileEditScreen';
import { UnlockScreen } from '../../src/features/connection/UnlockScreen';
import { harness, makeToken, ORIGIN } from '../fakes';
import { render } from '../render';

const HTTP = 'Allow unencrypted HTTP for this address';
async function open(options: Parameters<typeof harness>[0] = {}) {
  const made = harness(options); const view = await render(<ProfileEditScreen />, made.app);
  const fill = async (url = ORIGIN, token = makeToken()) => { await view.type('Connection name', 'Lab'); await view.type('Control-plane address', url); await view.press('Credential: Paste the token only'); await view.type('Token', token); };
  return { ...made, view, fill };
}
describe('adding a connection', () => {
  it('connects, stores the credential and opens the projects', async () => {
    const { app, view, fill, secure } = await open(); await fill(); expect(view.input('Token').props).toMatchObject({ secureTextEntry: true, autoCorrect: false, autoCapitalize: 'none', autoComplete: 'off', textContentType: 'none' });
    await view.press('Connect'); expect(app.session.status()!.name).toBe('Lab'); expect(app.nav.get().tabs.workspace).toEqual([{ name: 'projects' }]); expect([...secure.items.values()]).toEqual([makeToken()]);
  });
  it('empties the credential field before anything is sent', async () => {
    const { view, fill } = await open({ routes: { 'GET /me': () => new Promise(() => {}) } }); await fill(); await view.press('Connect'); expect(view.input('Token').props.value).toBe(''); expect(JSON.stringify(view.renderer.toJSON())).not.toContain(makeToken());
  });
  it('keeps the name and address after a failure and offers a diagnosis', async () => {
    const { app, view, fill, secure, net } = await open({ routes: { 'GET /me': { status: 401 }, 'GET /health/live': { json: {} } } }); await fill(); await view.press('Connect');
    expect([view.input('Connection name').props.value, view.input('Control-plane address').props.value, view.input('Token').props.value]).toEqual(['Lab', ORIGIN, '']); expect(view.text()).toContain('Reconnect with a current control-plane credential'); expect(secure.items.size).toBe(0); expect(app.session.status()).toBeNull();
    await view.press('Diagnose'); expect(view.text()).toContain('The control plane is reachable. The credential was refused'); expect(net.sent('GET /health/live')[0]!.headers).not.toHaveProperty('Authorization');
  });
  it.each([['http://control.example.test', 'HTTP is allowed only for loopback'], [`${ORIGIN}/api`, 'without a path'], ['control.example.test', 'Start the URL with https://']])('explains why %s is refused', async (url, message) => { const { view, fill, net } = await open(); await fill(url); await view.press('Connect'); expect(view.text()).toContain(message); expect(net.calls).toHaveLength(0); });
  it('refuses a header in token mode', async () => { const { view, fill, net } = await open(); await fill(ORIGIN, `Authorization: Bearer ${makeToken()}`); await view.press('Connect'); expect(view.text()).toContain('Select a private control-token file'); expect(net.calls).toHaveLength(0); });
  it('disables the HTTP switch in an HTTPS-only build, and warns where it is allowed', async () => {
    const strict = await open(); expect(strict.view.toggle(HTTP).props.disabled).toBe(true); expect(strict.view.text()).toContain('This build permits HTTPS only');
    const open_ = await open({ cleartextBuild: true }); expect(open_.view.toggle(HTTP).props.disabled).toBe(false); await open_.view.flip(HTTP, true); expect(open_.view.text()).toContain('not encrypted by the app');
  });
  it('connects from a picked header file and does nothing when the picker is cancelled', async () => {
    const { app, view, net, picked } = await open(); await view.type('Connection name', 'Lab'); await view.type('Control-plane address', ORIGIN); await view.press('Choose file and connect'); expect(net.calls).toHaveLength(0);
    picked.text = `Authorization: Bearer ${makeToken()}\n`; await view.press('Choose file and connect'); expect(app.session.status()).not.toBeNull();
  });
});
it('unlocks a stored connection', async () => { const { app, connect } = harness(); const { profileId } = await connect(); app.session.lock(); const view = await render(<UnlockScreen profileId={profileId} />, app); await view.press('Unlock'); expect(app.session.status()!.profileId).toBe(profileId); });
