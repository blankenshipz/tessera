import { useEffect, useRef, useState } from 'react';
import { errorText } from '../../core/errors';
import { useStore } from '../../core/store';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Banner } from '../../ui/Banner';
import { Button } from '../../ui/Button';
import { ConfirmSwitch } from '../../ui/ConfirmSwitch';
import { Input } from '../../ui/Field';
import { Loading } from '../../ui/Loading';
import { RecordFields } from '../../ui/RecordFields';
import { SheetFrame } from '../../ui/SheetFrame';
import { Text } from '../../ui/Text';
import { approvalRows, upstreamJson, type McpDecision } from './model';

/** A decision on one exact call, on a fresh read. The digest shown here is the one that is sent. */
export function McpToolApprovalSheet({ approvalId }: { approvalId: string }) {
  const { connectors } = useApp(); const nav = useNav();
  const review = useStore(connectors.review);
  const [confirmed, setConfirmed] = useState(false); const [reason, setReason] = useState('');
  const [failure, setFailure] = useState<string | null>(null); const mounted = useRef(true);
  const read = async () => {
    setFailure(null); setConfirmed(false);
    try { await connectors.openApproval(approvalId); } catch (error) { if (mounted.current) setFailure(errorText(error)); }
  };
  useEffect(() => {
    mounted.current = true;
    void read();
    return () => { mounted.current = false; connectors.closeApproval(); };
    // One fresh read per opened sheet.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [approvalId]);

  const current = review?.approval.approval_id === approvalId ? review.approval : null;
  const approveBlock = current && connectors.block(current, 'approve'); const denyBlock = current && connectors.block(current, 'deny');
  const submit = async (decision: McpDecision) => {
    setFailure(null);
    try { await connectors.decide(decision, { confirmed, reason }); } catch (error) { if (mounted.current) setFailure(errorText(error)); return; }
    nav.closeModal();
  };
  return (
    <SheetFrame title="Review tool call" onClose={nav.closeModal}>
      {failure ? <Banner title={failure} /> : null}
      {current ? <>
        <Text>Approval lets the agent make this exact call once. It is not proof that the call ran.</Text>
        <RecordFields rows={approvalRows(current)} />
        <Text variant="label">Arguments (redacted)</Text><Text variant="mono" selectable>{upstreamJson(current.args_preview)}</Text>
        {approveBlock ? <Banner title={approveBlock} /> : null}
        {denyBlock ? null : <Input multiline label="Reason (optional)" value={reason} onChange={setReason} maxLength={500} />}
        {approveBlock ? null : <>
          <ConfirmSwitch label="I reviewed the call with exactly this digest." value={confirmed} onChange={setConfirmed} />
          <Button primary command title="Approve this exact call" disabled={!confirmed} onPress={() => submit('approve')} />
        </>}
        {denyBlock ? null : <Button command title="Deny this call" onPress={() => submit('deny')} />}
      </> : failure ? null : <Loading label="Reading the current request" />}
      {failure ? <Button title="Read again" onPress={read} /> : null}
      <Button title="Close" onPress={nav.closeModal} />
    </SheetFrame>
  );
}
