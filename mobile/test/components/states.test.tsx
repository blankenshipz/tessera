import { useState } from 'react';
import type { ReactTestInstance } from 'react-test-renderer';
import { describe, expect, it, vi } from 'vitest';
import { Root } from '../../App';
import { ApiError } from '../../src/core/errors';
import type { Route } from '../../src/navigation/routes';
import { createPagedList, createRecord } from '../../src/sync/resource';
import { Banner } from '../../src/ui/Banner';
import { ConfirmSwitch } from '../../src/ui/ConfirmSwitch';
import { DataTable } from '../../src/ui/DataTable';
import { Disclosure } from '../../src/ui/Disclosure';
import { EmptyState } from '../../src/ui/EmptyState';
import { Choices, Input } from '../../src/ui/Field';
import { Loading } from '../../src/ui/Loading';
import { LoadStatus, useTrackedLoad } from '../../src/ui/LoadStatus';
import { PagedList, RecordView } from '../../src/ui/PagedList';
import { Text } from '../../src/ui/Text';
import { HUMAN, PROJECT, signedIn, type Handler, type Reply } from '../fakes';
import { render } from '../render';

type View = Awaited<ReturnType<typeof render>>;
const busy = (view: View) => view.hosts('View').filter(node => node.props.accessibilityRole === 'progressbar');
const alerts = (view: View) => view.hosts('View').filter(node => node.props.accessibilityRole === 'alert');
const row = (item: { id: string }) => <Text>{item.id}</Text>;
const down = () => new ApiError('unavailable', 'Control plane unavailable.');
const refused = () => new ApiError('forbidden', 'No access.', { status: 403 });

const ROUTES: Record<string, Reply | Handler> = { 'GET /projects': { json: { projects: [PROJECT] } }, 'GET /projects/proj1/campaigns': { json: { campaigns: [] } },
  'GET /projects/proj1/agents': { json: { agents: [] } }, 'GET /projects/proj1/agent-questions': { json: { questions: [] } } };
async function shell(routes: Record<string, Reply | Handler> = {}) {
  const made = await signedIn({ identity: HUMAN, routes: { ...ROUTES, ...routes } }); const view = await render(<Root app={made.app} />);
  return { ...made, view, go: (route: Route) => view.settle(() => made.app.dispatch({ type: 'push', route })) };
}

describe('empty state', () => {
  it('keeps the plain one-line form', async () => { const { app } = await signedIn(); const view = await render(<EmptyState text="Nothing here." />, app); expect(view.text()).toBe('Nothing here.'); expect(view.hosts('View')).toHaveLength(0); });
  it('explains and offers the next step', async () => {
    const { app } = await signedIn(); const onPress = vi.fn(); const view = await render(<EmptyState title="No plans." text="Draft one." action={{ title: 'Draft', onPress }} />, app);
    expect(view.text()).toContain('No plans.'); expect(view.text()).toContain('Draft one.'); await view.press('Draft'); expect(onPress).toHaveBeenCalledOnce();
  });
  it('leads from a project screen to the project list', async () => {
    const { app, view } = await shell(); await view.settle(() => { app.workspace.select(null); app.dispatch({ type: 'switchTab', tab: 'campaigns' }); });
    expect(view.text()).toContain('Select a project first.'); await view.press('Choose a project'); expect(app.nav.get().active).toBe('workspace'); expect(view.has('Open project Optics')).toBe(true);
  });
});

describe('list and record states', () => {
  it('announces loading as one busy element', async () => {
    const { app } = await signedIn(); const view = await render(<Loading label="Reading" />, app);
    expect(busy(view)).toHaveLength(1); expect(busy(view)[0]!.props).toMatchObject({ accessible: true, accessibilityLabel: 'Reading', accessibilityState: { busy: true } });
  });
  it('moves a list from loading to a failure, a retry and an empty result', async () => {
    const { app } = await signedIn(); let answer!: { resolve: (items: { id: string }[]) => void; reject: (error: unknown) => void };
    const list = createPagedList<{ id: string }>(app.workspace, 'thing', { pageSize: 10, fetch: () => new Promise((resolve, reject) => { answer = { resolve, reject }; }) });
    const view = await render(<PagedList list={list} render={row} keyOf={item => item.id} empty={{ title: 'No things.', text: 'Add one.' }} />, app);
    let work!: Promise<unknown>; await view.settle(() => { work = list.refresh().catch(() => {}); }); expect(busy(view)).toHaveLength(1); expect(view.text()).not.toContain('No things.');
    await view.settle(() => { answer.reject(down()); return work; }); expect(busy(view)).toHaveLength(0); expect(alerts(view)).toHaveLength(1); expect(view.text()).not.toContain('No things.');
    expect(view.button('Try again').props).toMatchObject({ accessibilityRole: 'button', accessibilityHint: 'Loads this information again.' });
    await view.press('Try again'); expect(view.button('Try again').props.accessibilityState.busy).toBe(true);
    await view.settle(() => answer.resolve([])); expect(alerts(view)).toHaveLength(0); expect(view.text()).toContain('No things.'); expect(view.text()).toContain('Add one.');
  });
  it('keeps stale rows beside the retry', async () => {
    const { app } = await signedIn(); const fetch = vi.fn<() => Promise<unknown>>().mockResolvedValueOnce([{ id: 'one' }]).mockRejectedValueOnce(down()).mockResolvedValue([{ id: 'two' }]);
    const list = createPagedList<{ id: string }>(app.workspace, 'thing', { pageSize: 10, fetch }); const view = await render(<PagedList list={list} render={row} keyOf={item => item.id} empty="None." />, app);
    await view.settle(() => list.refresh()); await view.settle(() => list.refresh().catch(() => {})); expect(view.text()).toContain('one'); expect(view.text()).toContain('may be out of date');
    await view.press('Try again'); expect(view.text()).toContain('two'); expect(view.has('Try again')).toBe(false);
  });
  it('offers no retry when the answer would be the same', async () => {
    const { app } = await signedIn(); const record = createRecord<{ id: string }>(app.workspace, 'thing'); const view = await render(<RecordView store={record.state} render={row} />, app);
    await view.settle(() => record.load(async () => { throw refused(); }).catch(() => {})); expect(view.text()).toContain('No access.'); expect(view.has('Try again')).toBe(false);
  });
  it('repeats exactly the read that a button started', async () => {
    const { app } = await signedIn(); const record = createRecord<{ id: string }>(app.workspace, 'thing'); const view = await render(<RecordView onDemand store={record.state} render={row} />, app);
    const fetch = vi.fn<() => Promise<{ id: string }>>().mockRejectedValueOnce(down()).mockResolvedValue({ id: 'one' });
    await view.settle(() => record.load(fetch).catch(() => {})); await view.press('Try again'); expect(fetch).toHaveBeenCalledTimes(2); expect(view.text()).toContain('one');
  });
});

describe('screens recover', () => {
  it('reloads a failed campaign list and its polling', async () => {
    const { net, view, app } = await shell({ 'GET /projects/proj1/campaigns': { status: 404 } }); await view.settle(() => app.dispatch({ type: 'switchTab', tab: 'campaigns' })); expect(view.has('Try again')).toBe(true);
    net.routes['GET /projects/proj1/campaigns'] = { json: { campaigns: [] } }; await view.press('Try again'); expect(view.text()).toContain('No campaigns in this project.'); expect(view.has('Try again')).toBe(false);
  });
  it.each<[string, Route]>([['plan', { name: 'plan', taskId: 't1' }], ['thread', { name: 'thread', threadId: 'h1' }], ['agent log', { name: 'agentLog', agent: 'scout' }]])('shows a %s whose first read fails instead of a blank page', async (_name, route) => {
    const { net, view, go } = await shell(); await go(route); expect(alerts(view).length).toBeGreaterThan(0); expect(view.has('Try again')).toBe(true); expect(busy(view)).toHaveLength(0);
    const before = net.calls.length; await view.press('Try again'); expect(net.calls.length).toBeGreaterThan(before); expect(net.calls.every(call => call.method === 'GET')).toBe(true);
  });
});

describe('tracked loads', () => {
  const LOG = 'GET /projects/proj1/agents/scout/log';
  it('drops an old failure once the log is read from the start', async () => {
    const { net, view, go } = await shell({ [LOG]: { status: 404 } }); await go({ name: 'agentLog', agent: 'scout' }); expect(view.has('Try again')).toBe(true);
    await view.press('Read again from the start'); expect(view.has('Try again')).toBe(true);
    net.routes[LOG] = { json: { entries: [], next_after: 0 } }; await view.press('Read again from the start');
    expect(view.text()).toContain('No log entries.'); expect(view.has('Try again')).toBe(false);
  });
  it('reports once when restarting the timed reads fails', async () => {
    let reads = 0;
    const { app, view, go } = await shell({ [LOG]: () => (++reads === 2 ? { json: { entries: [], next_after: 0 } } : { status: 404 }) });
    await go({ name: 'agentLog', agent: 'scout' }); await view.press('Read again from the start');
    expect(reads).toBe(3); expect(view.has('Try again')).toBe(true); expect(alerts(view)).toHaveLength(1); expect(app.workspace.notice.get()).toBeNull();
  });
  it('starts over when its interval changes', async () => {
    const { app } = await signedIn(); let fail = true; let show!: (every: 'none' | 'log') => void;
    const load = () => (fail ? Promise.reject(down()) : new Promise(() => {}));
    function Probe() { const [every, set] = useState<'none' | 'log'>('log'); show = set; return <LoadStatus state={useTrackedLoad('a', load, every)} />; }
    const view = await render(<Probe />, app); expect(alerts(view)).toHaveLength(1);
    fail = false; await view.settle(() => show('none')); expect(alerts(view)).toHaveLength(0); expect(busy(view)).toHaveLength(1);
  });
  it('starts over when its key changes or it is turned off and on', async () => {
    const { app } = await signedIn(); let fail = true;
    const load = () => (fail ? Promise.reject(down()) : new Promise(() => {}));
    let show!: (next: { id: string; on: boolean }) => void;
    function Probe() { const [now, set] = useState({ id: 'a', on: true }); show = set; return <LoadStatus state={useTrackedLoad(now.id, load, 'none', now.on)} />; }
    const view = await render(<Probe />, app); expect(alerts(view)).toHaveLength(1);
    await view.settle(() => show({ id: 'a', on: false })); expect(alerts(view)).toHaveLength(0); expect(busy(view)).toHaveLength(0);
    await view.settle(() => show({ id: 'a', on: true })); expect(alerts(view)).toHaveLength(1);
    fail = false; await view.settle(() => show({ id: 'b', on: true })); expect(alerts(view)).toHaveLength(0); expect(busy(view)).toHaveLength(1);
  });
});

describe('accessibility', () => {
  const height = (node: ReactTestInstance) => node.props.style?.minHeight ?? 0;
  it('gives small controls a full touch target', async () => {
    const { app, view, go } = await shell(); await go({ name: 'campaigns' } as Route); await view.settle(() => app.workspace.say('Saved.'));
    for (const label of ['Back', 'Dismiss message']) { expect(height(view.button(label))).toBeGreaterThanOrEqual(44); expect(view.button(label).props.style.minWidth).toBeGreaterThanOrEqual(44); }
    for (const node of view.hosts('Pressable')) { expect(node.props.accessibilityRole).toBeTruthy(); expect(node.props.accessibilityLabel).toBeTruthy(); if (!node.props.style.padding) expect(height(node)).toBeGreaterThanOrEqual(44); }
  });
  it('sizes and labels a retry and a disclosure', async () => {
    const { app } = await signedIn(); const view = await render(<><Banner title="Failed." onRetry={() => {}} /><Disclosure title="Record">{null}</Disclosure></>, app);
    for (const label of ['Try again', 'Record']) expect(height(view.button(label))).toBeGreaterThanOrEqual(44); expect(view.button('Record').props.accessibilityState).toEqual({ expanded: false });
  });
  it('speaks each field label once', async () => {
    const { app } = await signedIn(); const view = await render(<><Input label="Name" value="" onChange={() => {}} help="Short." error="Required." /><ConfirmSwitch label="Sure" value={false} onChange={() => {}} />
      <Choices label="Kind" options={[{ value: 'a', label: 'A' }]} chosen={['a']} onToggle={() => {}} /></>, app);
    expect(view.toggle('Sure').props.accessibilityRole).toBe('switch'); expect(view.button('Kind: A').props).toMatchObject({ accessibilityRole: 'radio', accessibilityState: { checked: true } });
    const hidden = view.hosts('View').filter(node => node.props.accessibilityElementsHidden && node.props.importantForAccessibility === 'no-hide-descendants');
    const texts = hidden.flatMap(node => node.findAll(child => (child.type as unknown) === 'Text').map(child => child.children.join('')));
    expect(texts).toEqual(['Name', 'Sure']);
  });
  it('keeps field help and errors reachable without hints, and only once', async () => {
    const { app } = await signedIn(); const view = await render(<><Input label="Name" value="" onChange={() => {}} help="Short." error="Required." />
      <Choices label="Kind" options={[]} chosen={[]} onToggle={() => {}} error="Choose one." /></>, app);
    expect(view.input('Name').props.accessibilityHint).toBeUndefined(); expect(view.input('Name').props.accessibilityLabel).toBe('Name');
    for (const text of ['Short.', 'Required.', 'Choose one.']) {
      const shown = view.hosts('Text').filter(node => node.children.join('') === text); expect(shown).toHaveLength(1);
      const around: ReactTestInstance[] = []; for (let node: ReactTestInstance | null = shown[0]!; node; node = node.parent) around.push(node);
      expect(around.some(node => node.props?.accessibilityElementsHidden || node.props?.importantForAccessibility === 'no-hide-descendants')).toBe(false);
      expect(around.some(node => node.props?.accessibilityLiveRegion === 'polite')).toBe(text !== 'Short.');
    }
  });
  it('marks titles as headings and reads table rows with their columns', async () => {
    const { app } = await signedIn(); const view = await render(<><Text variant="title">Title</Text><DataTable caption="Stages" headers={['Stage', 'Status']} rows={[['train', 'done']]} /></>, app);
    expect(view.hosts('Text').filter(node => node.props.accessibilityRole === 'header')).toHaveLength(1); expect(view.hosts('View').some(node => node.props.accessible && node.props.accessibilityLabel === 'Stage: train, Status: done')).toBe(true);
  });
});
