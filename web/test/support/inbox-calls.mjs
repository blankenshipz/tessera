// One valid call of every owner inbox and involvement bridge method, with every query argument given.
const item = 'agent_question:p1~run:1~q.1';
const query = { kind: 'agent_question', includeSnoozed: true, cursor: `${'YWJj'.repeat(60)}YQ==`, limit: 50 };
export const INBOX_CALLS = [
  ['ownerInbox', [null, query], 'GET'],
  ['ownerInbox', ['project_1', query], 'GET'],
  ['decideInboxItem', [item, { action: 'answer', subject_digest: 'd'.repeat(64), expected_revision: 1, message: 'yes' }, 'key-1'], 'POST'],
  ['acknowledgeInboxItem', [item, 'key-1'], 'POST'],
  ['snoozeInboxItem', [item, { snoozed_until: '2027-01-01T00:00:00.000Z' }, 'key-1'], 'POST'],
  ['involvement', ['project_1', { campaignId: 'camp_1', agent: 'chem' }], 'GET'],
  ['setInvolvement', ['project_1', { level: 'escalation', reason: 'why', scope_kind: 'project', expected_revision: 0 }, 'key-1'], 'POST'],
];
