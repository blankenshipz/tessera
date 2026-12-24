import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { Root } from '../../App';
import type { Route } from '../../src/navigation/routes';
import { ErrorBoundary } from '../../src/ui/Recovery';
import { Text } from '../../src/ui/Text';
import { PROJECT, signedIn } from '../fakes';
import { render } from '../render';

const fault = vi.hoisted(() => ({ on: false }));
const SECRET = 'server detail';
function Fragile({ children }: { children?: ReactNode }) {
  if (fault.on) throw new Error(SECRET);
  return <>{children ?? <Text>Working.</Text>}</>;
}
// The throw is in a rendered component, as it is when a real screen fails.
vi.mock('../../src/navigation/screens', async load => {
  const actual = await load<typeof import('../../src/navigation/screens')>();
  return { ...actual, renderRoute: (route: Route) => (route.name === 'campaign' ? <Fragile>{actual.renderRoute(route)}</Fragile> : actual.renderRoute(route)) };
});

type View = Awaited<ReturnType<typeof render>>;
const alerts = (view: View) => view.hosts('View').filter(node => node.props.accessibilityRole === 'alert');
const live = (view: View, text: string) => alerts(view).filter(node => node.findAll(child => child.props.children === text).length > 0);
const SCREEN = 'This screen stopped because of an unexpected error. Try again, or go back and open it again.';
const APP = 'Tessera stopped because of an unexpected error. Try again. If it happens again, close the app and open it again.';

// React reports every caught render error on the console.
beforeEach(() => { vi.spyOn(console, 'error').mockImplementation(() => {}); });
afterEach(() => { fault.on = false; vi.restoreAllMocks(); });

const HEALTHY = { json: { recovery_hold: false, state: 'active' } };
async function shell() {
  const made = await signedIn({ routes: { 'GET /projects': { json: { projects: [PROJECT] } }, 'GET /projects/proj1/campaigns': { json: { campaigns: [] } } } });
  const view = await render(<Root app={made.app} />);
  return { ...made, view, open: () => view.settle(() => made.app.dispatch({ type: 'push', route: { name: 'campaign', campaignId: 'c1' } })),
    lose: async () => { made.net.routes['GET /recovery'] = { status: 503 }; await view.settle(async () => { await expect(made.app.session.refreshRecovery()).rejects.toThrow(); }); },
    restore: async () => { made.net.routes['GET /recovery'] = HEALTHY; await view.settle(() => made.app.session.refreshRecovery()); } };
}

describe('error boundary', () => {
  it.each([['screen', SCREEN], ['app', APP]] as const)('replaces a failed %s with a fixed sentence and recovers', async (scope, sentence) => {
    fault.on = true; const view = await render(<ErrorBoundary scope={scope}><Fragile /></ErrorBoundary>);
    expect(view.text()).toContain(sentence); expect(view.text()).not.toContain(SECRET);
    expect(alerts(view)).toHaveLength(1); expect(alerts(view)[0]!.props.accessibilityLiveRegion).toBe('assertive');
    const { props } = view.button('Try again'); expect(props.accessibilityRole).toBe('button'); expect(props.accessibilityHint).toBeTruthy(); expect(props.style).toMatchObject({ minHeight: 44, minWidth: 44 });
    await view.press('Try again'); expect(view.text()).toContain(sentence);
    fault.on = false; await view.press('Try again'); expect(view.text()).toBe('Working.');
  });
});

describe('a failed screen in the app', () => {
  it('keeps the header, tabs and session, and leaves with Back', async () => {
    const { app, view, open } = await shell(); fault.on = true; await open();
    expect(view.text()).toContain(SCREEN); expect(view.text()).toContain('Online'); expect(view.has('Campaigns')).toBe(true); expect(app.session.online()).toBe(true);
    await view.press('Back'); expect(view.text()).not.toContain('stopped because'); expect(view.has('Open project Optics')).toBe(true); expect(app.session.online()).toBe(true);
  });
  it('shows the screen again on retry', async () => {
    const { view, open } = await shell(); fault.on = true; await open(); fault.on = false;
    await view.press('Try again'); expect(view.text()).not.toContain('stopped because'); expect(view.has('Back')).toBe(true);
  });
  it('can be left by another tab', async () => {
    const { view, open } = await shell(); fault.on = true; await open(); await view.press('Campaigns'); expect(view.text()).not.toContain('stopped because');
  });
});

describe('back online', () => {
  it('says so for eight seconds after an outage', async () => {
    const { view, clock, lose, restore } = await shell(); await lose(); expect(view.text()).toContain('Offline —'); expect(view.text()).not.toContain('Back online.');
    await restore(); expect(view.text()).not.toContain('Offline —'); expect(live(view, 'Back online.')).toHaveLength(1); expect(live(view, 'Back online.')[0]!.props.accessibilityLiveRegion).toBe('polite');
    await view.settle(() => clock.advance(7999)); expect(view.text()).toContain('Back online.');
    await view.settle(() => clock.advance(1)); expect(view.text()).not.toContain('Back online.');
  });
  it('disappears at once when the connection is lost again, and restarts its time', async () => {
    const { view, clock, lose, restore } = await shell(); await lose(); await restore(); await view.settle(() => clock.advance(5000));
    await lose(); expect(view.text()).not.toContain('Back online.');
    await restore(); await view.settle(() => clock.advance(5000)); expect(view.text()).toContain('Back online.');
  });
  it('stays silent without an outage and leaves no timer behind', async () => {
    const { view, clock, lose, restore } = await shell(); expect(view.text()).not.toContain('Back online.'); await restore(); expect(view.text()).not.toContain('Back online.');
    await lose(); await restore(); expect(live(view, 'Back online.')).toHaveLength(1); expect(clock.pending()).toBeGreaterThan(0); await view.unmount(); expect(clock.pending()).toBe(0);
  });
});
