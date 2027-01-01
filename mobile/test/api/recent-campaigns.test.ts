import { describe, expect, it } from 'vitest';
import type { RecentCampaigns } from '../../src/api/types';
import { isRecentCampaigns } from '../../src/api/validators';
import { summarizeCampaigns } from '../../src/features/projects/readiness';
import { desktop, hasDesktop } from '../desktop';
import { PROJECT, signedIn } from '../fakes';

const ROUTE = `GET /projects/${PROJECT.id}/campaigns`; const PAGE = { offset: 0, limit: 50 };
const CAMPAIGN = { id: 'camp_1', status: 'running', budget_cap_cents: 500, held_cents: 100, settled_cents: 0, created_at: '2030-01-01T00:00:00Z', stop_reason: null };
const USABLE: [string, unknown][] = [
  ['no campaigns', { campaigns: [] }], ['a campaign', { campaigns: [CAMPAIGN] }], ['a status this app does not know', { campaigns: [{ ...CAMPAIGN, status: 'later' }] }],
  ['malformed records beside a good one', { campaigns: [null, 'x', { id: 7 }, CAMPAIGN] }], ['fields added later', { campaigns: [], next_offset: null }],
];
const UNUSABLE: [string, unknown][] = [
  ['null', null], ['nothing', undefined], ['text', 'campaigns'], ['a bare list', [CAMPAIGN]], ['no list', {}],
  ['a null list', { campaigns: null }], ['an object for a list', { campaigns: { 0: CAMPAIGN } }],
];

describe('recent campaigns', () => {
  it.each(USABLE)('accepts %s', (_name, value) => { expect(isRecentCampaigns(value)).toBe(true); });
  it.each(UNUSABLE)('refuses %s', (_name, value) => { expect(isRecentCampaigns(value)).toBe(false); });

  it('is what the readiness card can summarize', () => {
    for (const [name, value] of [...USABLE, ...UNUSABLE]) expect(summarizeCampaigns(value) !== null, name).toBe(isRecentCampaigns(value));
  });

  it.skipIf(!hasDesktop)('accepts exactly the answers that the desktop card can summarize', async () => {
    const { summarizeCampaigns: theirs } = await desktop('physical-ai-overview.mjs');
    for (const [name, value] of [...USABLE, ...UNUSABLE]) expect(isRecentCampaigns(value), name).toBe(theirs(value) !== null);
  });

  it('passes on the whole answer of one bounded read, malformed records included', async () => {
    const json = { campaigns: [CAMPAIGN, { id: 7 }] };
    const { app, net } = await signedIn({ routes: { [ROUTE]: { json } } }); net.calls.length = 0;
    const answer: RecentCampaigns = await app.session.api.recentCampaigns(PROJECT.id, PAGE);
    expect(answer).toEqual(json); expect(isRecentCampaigns(answer)).toBe(true);
    expect(net.calls.map(call => `${call.method} ${call.path}`)).toEqual([`${ROUTE}?offset=0&limit=50`]);
  });

  // The desktop card drops earlier answers on exactly these statuses, so they must stay recognizable here.
  it.each([[401, 'unauthorized'], [403, 'forbidden'], [404, 'not_found']])('keeps the status of a %i refusal', async (status, kind) => {
    const { app } = await signedIn({ routes: { [ROUTE]: { status, json: { detail: 'refused' } } } });
    await expect(app.session.api.recentCampaigns(PROJECT.id, PAGE)).rejects.toMatchObject({ kind, status });
  });
});
