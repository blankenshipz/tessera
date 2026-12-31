import { describe, expect, it } from 'vitest';
import { McpToolApprovalSheet } from '../../src/features/connectors/McpToolApprovalSheet';
import { approval, APPROVALS, DECIDE, SOON, withConnectors } from '../connectors';
import { digest, type Handler, type Reply } from '../fakes';
import { render } from '../render';

const CONFIRM = 'I reviewed the call with exactly this digest.'; const APPROVE = 'Approve this exact call'; const DENY = 'Deny this call';
async function open(change: Record<string, unknown> = {}, routes: Record<string, Reply | Handler> = {}) {
  const made = await withConnectors({ [APPROVALS]: { json: { approvals: [approval(change)] } }, ...routes });
  made.app.dispatch({ type: 'openModal', modal: { name: 'mcpToolApproval', approvalId: 'appr_1' } });
  return { ...made, view: await render(<McpToolApprovalSheet approvalId="appr_1" />, made.app) };
}
describe('McpToolApprovalSheet', () => {
  it('shows who acts, as whom, with what and until when', async () => {
    const { view } = await open(); for (const text of ['Connector\nExample chat', 'Tool\nmcp_chat_post', 'Acting agent\nhost1', 'Acts as\nPersonal: Ada', 'Effect class\nwrite_external', 'ext_untrusted, ext_private:link_2', digest('d'), `Expires\n${SOON}`, '"channel": "lab"', '"token": "[redacted]"', 'It is not proof that the call ran.']) expect(view.text()).toContain(text);
  });
  it('stays disabled until confirmed, then approves what was shown and closes', async () => { const { app, net, view } = await open(); expect(view.button(APPROVE).props.disabled).toBe(true); await view.flip(CONFIRM, true); await view.press(APPROVE); expect(net.sent(DECIDE).map(call => call.body)).toEqual([{ decision: 'approve', expected_args_sha256: digest('d') }]); expect(app.nav.get().modal).toBeNull(); });
  it('denies with an optional reason', async () => { const { app, net, view } = await open(); await view.type('Reason (optional)', 'wrong channel'); await view.press(DENY); expect(net.sent(DECIDE).map(call => call.body)).toEqual([{ decision: 'deny', expected_args_sha256: digest('d'), reason: 'wrong channel' }]); expect(app.nav.get().modal).toBeNull(); });
  it.each([[{ expires_at: '2029-12-31T00:00:00Z' }, 'has expired', false], [{ required_approver_id: 'person1' }, 'Only person1 may decide', false], [{ args_sha256: null }, 'no recorded digest', false], [{ args_preview: null }, 'nothing to approve', true]])('offers no approval for %j', async (change, text, deny) => { const { view } = await open(change); expect(view.text()).toContain(text); expect(view.has(APPROVE)).toBe(false); expect(view.has(DENY)).toBe(deny); });
  it('shows hostile text literally', async () => { const { view } = await open({ connector_name: '<b>Bank</b>\u202e', args_preview: { note: 'a\u200bb' } }); expect(view.text()).toContain('<b>Bank</b>\\u202E'); expect(view.text()).toContain('a\\u{200B}b'); });
  it('stays open after an unknown outcome and says so', async () => { const { app, view } = await open({}, { [DECIDE]: () => { throw new Error('lost'); } }); await view.flip(CONFIRM, true); await view.press(APPROVE); expect(view.text()).toContain('Command outcome is unknown'); expect(app.nav.get().modal).not.toBeNull(); });
  it('offers no command when the request cannot be read', async () => { const { view } = await open({}, { [APPROVALS]: { status: 404 } }); expect(view.has(APPROVE)).toBe(false); expect(view.has(DENY)).toBe(false); expect(view.has('Read again')).toBe(true); });
  it('drops the review when closed', async () => { const { app, view } = await open(); expect(app.connectors.review.get()).not.toBeNull(); await view.unmount(); expect(app.connectors.review.get()).toBeNull(); });
});
