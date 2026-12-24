import { useApp } from '../../ui/AppContext';
import { Disclosure } from '../../ui/Disclosure';
import { JsonTree } from '../../ui/JsonTree';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';

export function GrantScreen({ grantId }: { grantId: string }) {
  const { operations } = useApp(); const key = `grant:${grantId}`;
  useLoad(key, signal => operations.openGrant(grantId, signal));
  return (
    <Screen loadKey={key}>
      <RecordView store={operations.grant} render={grant => <>
        <RecordFields rows={[['Grant', grant.id], ['Status', grant.status], ['Revision', grant.revision]]} />
        <Disclosure open title="Complete grant record"><JsonTree value={grant} /></Disclosure>
      </>} />
    </Screen>
  );
}
