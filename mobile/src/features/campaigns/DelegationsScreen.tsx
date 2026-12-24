import { cents, list, shown } from '../../core/format';
import { useStore } from '../../core/store';
import { useNav } from '../../navigation/useNav';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { Choices } from '../../ui/Field';
import { PagedList } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';

const FILTERS = [{ value: '', label: 'All' }, { value: 'active', label: 'Active' }, { value: 'revoked', label: 'Revoked' }];
export function DelegationsScreen() {
  const { campaigns, workspace } = useApp(); const nav = useNav(); const status = useStore(campaigns.status);
  useLoad('delegations', signal => campaigns.delegations.refresh(signal));
  return (
    <Screen loadKey="delegations">
      {workspace.isHuman() ? <Button command title="Sign a delegation" onPress={() => workspace.sheet.set(campaigns.delegationForm())} /> : null}
      <Choices label="Status" options={FILTERS} chosen={[status ?? '']} onToggle={value => void workspace.guarded(() => campaigns.filterDelegations(value || null))} />
      <PagedList list={campaigns.delegations} keyOf={item => item.id} empty={{ title: 'No approval delegations.', text: 'Delegations that match the chosen status appear here.' }} more="More delegations" render={item => (
        <Card>
          <Tag value={item.state ?? item.status} />
          <RecordFields rows={[['Delegation', item.id], ['Budget ceiling', cents(item.terms?.budget_ceiling_cents)], ['Per-campaign cap', cents(item.terms?.per_run_cap_cents)],
            ['Providers', list(item.terms?.allowed_providers)], ['Maximum approvals', item.terms?.max_approvals], ['Program', item.terms?.program_id],
            ['Review rule', item.terms?.review_rule ? shown(item.terms.review_rule) : 'none'], ['Expires', item.expires_at], ['Signed by', item.created_by_principal_id], ['Revision', item.revision]]} />
          <Actions>
            <Button title="Pending campaigns" onPress={() => nav.push({ name: 'pendingCampaigns', delegationId: item.id })} />
            {workspace.isHuman() && item.state === 'active' ? <Button command title="Review revocation" onPress={() => workspace.sheet.set(campaigns.revocationForm(item))} /> : null}
          </Actions>
        </Card>
      )} />
    </Screen>
  );
}
