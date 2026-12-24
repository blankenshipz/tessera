import { useEffect, useRef, useState } from 'react';
import { cents } from '../../core/format';
import { errorText } from '../../core/errors';
import { useStore } from '../../core/store';
import { useNav } from '../../navigation/useNav';
import { useApp } from '../../ui/AppContext';
import { Banner } from '../../ui/Banner';
import { Button } from '../../ui/Button';
import { ConfirmSwitch } from '../../ui/ConfirmSwitch';
import { Choices, Input } from '../../ui/Field';
import { JsonText } from '../../ui/JsonTree';
import { Loading } from '../../ui/Loading';
import { RecordFields } from '../../ui/RecordFields';
import { SheetFrame } from '../../ui/SheetFrame';
import { Text } from '../../ui/Text';
import { ACTIONS, EFFECTS, isCampaignAction, stops } from './model';

/** A decision on a fresh read. What is shown here is exactly what is sent. */
export function CampaignDecisionSheet({ campaignId, action }: { campaignId: string; action: string }) {
  const { campaigns } = useApp(); const nav = useNav();
  const review = useStore(campaigns.review);
  const [confirmed, setConfirmed] = useState(false); const [reason, setReason] = useState(''); const [delegation, setDelegation] = useState('');
  const [failure, setFailure] = useState<string | null>(null); const mounted = useRef(true);
  const read = async () => {
    setFailure(null); setConfirmed(false);
    try {
      if (!isCampaignAction(action)) throw new Error();
      await campaigns.openDecision(campaignId, action);
    } catch (error) { if (mounted.current) setFailure(errorText(error)); }
  };
  useEffect(() => {
    mounted.current = true;
    void read();
    return () => { mounted.current = false; campaigns.closeDecision(); };
    // One fresh read per opened sheet.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [campaignId, action]);

  if (!isCampaignAction(action)) return null;
  const stopping = stops(action); const current = review?.campaign.id === campaignId && review.action === action ? review : null;
  const submit = async () => {
    setFailure(null);
    try {
      await campaigns.decide({ confirmed, reason, delegation });
    } catch (error) { if (mounted.current) setFailure(errorText(error)); return; }
    nav.closeModal();
  };
  return (
    <SheetFrame title={ACTIONS[action].title} onClose={nav.closeModal}>
      {failure ? <Banner title={failure} /> : null}
      {current ? <>
        <Text>{EFFECTS[action]}</Text>
        <RecordFields rows={[['Spec digest', current.digest], ['Campaign', campaignId], ['Name', current.campaign.spec?.name], ['Revision', current.revision], ['Status', current.campaign.status],
          ['Stop reason', current.campaign.stop_reason], ['Budget cap', cents(current.campaign.budget_cap_cents)], ['Stages', current.campaign.spec?.stages?.length]]} />
        <Text variant="label">Exact spec</Text><JsonText value={current.campaign.spec} />
        {current.delegations ? <Choices label="Per-run review" options={current.delegations} chosen={[delegation]} onToggle={setDelegation} /> : null}
        {stopping ? <Input multiline label="Reason (required)" value={reason} onChange={setReason} maxLength={action === 'reject' ? 990 : 1000} /> : null}
        <ConfirmSwitch label="I reviewed the campaign with exactly this digest and revision." value={confirmed} onChange={setConfirmed} />
        <Button primary command title={ACTIONS[action].submit} disabled={!confirmed || (stopping && !reason.trim())} onPress={submit} />
      </> : failure ? null : <Loading label="Reading the current campaign" />}
      {failure ? <Button title="Read again" onPress={read} /> : null}
      <Button title="Close" onPress={nav.closeModal} />
    </SheetFrame>
  );
}
