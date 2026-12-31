import { describe, expect, expectTypeOf, it } from 'vitest';
import { hasTokenRun } from '../../src/core/redact';
import { canPop, initialNav, navReducer, topRoute, type NavAction, type NavState } from '../../src/navigation/navReducer';
import { TABS, TITLES, type ModalRoute, type Route } from '../../src/navigation/routes';

const run = (actions: NavAction[], from = initialNav('signedIn')): NavState => actions.reduce(navReducer, from);
const plan: Route = { name: 'plan', taskId: 't1' }; const modal: ModalRoute = { name: 'campaignDecision', campaignId: 'c1', action: 'approve' };
describe('navReducer', () => {
  it('pushes, replaces and pops within the active tab', () => {
    const state = run([{ type: 'push', route: { name: 'plans' } }, { type: 'push', route: plan }]); expect(topRoute(state)).toEqual(plan); expect(state.tabs.campaigns).toHaveLength(1);
    expect(run([{ type: 'replace', route: { name: 'hub' } }], state).tabs.workspace.map(route => route.name)).toEqual(['projects', 'plans', 'hub']);
    const back = run([{ type: 'pop' }, { type: 'pop' }, { type: 'pop' }], state); expect(back.tabs.workspace).toEqual([{ name: 'projects' }]); expect(canPop(back)).toBe(false);
  });
  it('keeps each stack across tabs and returns to the root on a second tap', () => {
    const state = run([{ type: 'push', route: plan }, { type: 'switchTab', tab: 'campaigns' }, { type: 'switchTab', tab: 'workspace' }]); expect(topRoute(state)).toEqual(plan); expect(topRoute(run([{ type: 'switchTab', tab: 'workspace' }], state))).toEqual({ name: 'projects' });
  });
  it('opens a record in another tab above that tab’s root', () => { expect(run([{ type: 'openTab', tab: 'campaigns', route: { name: 'campaign', campaignId: 'c1' } }])).toMatchObject({ active: 'campaigns', tabs: { campaigns: [{ name: 'campaigns' }, { name: 'campaign', campaignId: 'c1' }] } }); });
  it('closes a modal before leaving the screen under it', () => {
    const open = run([{ type: 'push', route: plan }, { type: 'openModal', modal }]); expect(canPop(open)).toBe(true); const once = run([{ type: 'pop' }], open); expect(once.modal).toBeNull(); expect(topRoute(once)).toEqual(plan);
    expect(run([{ type: 'closeModal' }], open).modal).toBeNull(); expect(run([{ type: 'switchTab', tab: 'more' }], open).modal).toBeNull();
  });
  it('drops other tabs’ records and any modal on a project change', () => {
    const state = run([{ type: 'openTab', tab: 'campaigns', route: { name: 'campaign', campaignId: 'c1' } }, { type: 'switchTab', tab: 'workspace' }, { type: 'push', route: { name: 'hub' } }, { type: 'openModal', modal }, { type: 'projectChanged' }]);
    expect(state).toMatchObject({ active: 'workspace', modal: null }); expect(state.tabs.campaigns).toHaveLength(1); expect(topRoute(state)).toEqual({ name: 'hub' });
  });
  it('resets everything', () => { const busy = run([{ type: 'push', route: plan }, { type: 'switchTab', tab: 'more' }, { type: 'openModal', modal }]); for (const to of ['signedIn', 'signedOut'] as const) expect(run([{ type: 'reset', to }], busy)).toEqual(initialNav(to)); expect(topRoute(initialNav())).toEqual({ name: 'profiles' }); });
});
describe('routes', () => {
  it('carry text identifiers only', () => {
    type Values<T> = T extends unknown ? T[keyof T] : never; type Keys<T> = T extends unknown ? keyof T : never;
    expectTypeOf<Values<Route | ModalRoute>>().toExtend<string | undefined>();
    expectTypeOf<Keys<Route | ModalRoute>>().toEqualTypeOf<'name' | 'profileId' | 'experimentId' | 'campaignId' | 'manifestId' | 'artifactId' | 'taskId' | 'studyId' | 'threadId' | 'operationId' | 'grantId' | 'label' | 'delegationId' | 'agent' | 'securityId' | 'action' | 'connectorId' | 'approvalId'>();
    expect(hasTokenRun(JSON.stringify([initialNav('signedIn'), initialNav(), TITLES]))).toBe(false);
  });
  it('puts the inbox among the tabs and adds none for connectors', () => { expect(TABS.map(tab => tab.id)).toEqual(['workspace', 'inbox', 'campaigns', 'agents', 'more']); expect(topRoute(run([{ type: 'switchTab', tab: 'inbox' }]))).toEqual({ name: 'inbox' }); });
  it('gives every tab a titled root', () => { for (const tab of TABS) expect(TITLES[tab.root.name]).toBeTruthy(); });
});
