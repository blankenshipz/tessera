import { useRef } from 'react';
import type { Open } from '../../api/types';
import { isRecord, shown } from '../../core/format';
import type { Route } from '../../navigation/routes';
import { useNav } from '../../navigation/useNav';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { DataTable } from '../../ui/DataTable';
import { Disclosure } from '../../ui/Disclosure';
import { EmptyState } from '../../ui/EmptyState';
import { JsonTree } from '../../ui/JsonTree';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { TRADING_LABEL, TRADING_TEXT, type TradingStatus } from './detect';
import { fieldValue, records } from './model';
import { fieldLabel, killSwitchLabel, packageState, POSTURE } from './terms';
import { TradingView } from './TradingView';

const ENTRIES: { title: string; text: string; route: Route }[] = [
  { title: 'Dry-run preview', text: 'The book workflow on a named synthetic scenario', route: { name: 'tradingPreview' } },
  { title: 'Inspection and diagnostics', text: 'Diagnostics, evaluation, stress, parity and paper seasons', route: { name: 'tradingInspect' } },
  { title: 'Security master and proposals', text: 'Proposals, read here and decided elsewhere', route: { name: 'tradingProposals' } },
  { title: 'Universe and securities', text: 'Dated listings, tickers and final returns', route: { name: 'tradingUniverse' } },
];
const ARCHIVE = { title: 'Vendor archive status', text: 'Checks the archive on the server, only when asked', route: { name: 'archiveStatus' } as Route };

const part = (value: unknown): Open => (isRecord(value) ? value : {});
const label = (value: unknown) => fieldLabel(shown(value));

function Summary({ value }: { value: Open }) {
  const killSwitch = part(value.kill_switch); const posture = part(value.posture); const live = part(value.live_execution); const vendor = part(value.vendor_data);
  const packages = records(value.packages); const installed = packages.filter(item => item.state !== 'not_installed'); const missing = packages.filter(item => item.state === 'not_installed');
  const issues = records(value.issues); const sources = records(vendor.sources); const failed = records(value.plugins).filter(item => item.error);
  return <>
    <Card><Text variant="heading">Kill switch</Text><Tag value={killSwitchLabel(killSwitch.state)} />
      {killSwitch.detail ? <Text>{shown(killSwitch.detail)}</Text> : null}<Text variant="muted">{POSTURE.killSwitch}</Text></Card>
    <Card><Text variant="heading">Posture</Text>
      <RecordFields rows={[['Execution', label(posture.execution)], ['Live execution', label(live.status)], ['Mode', label(value.mode)], ['Trading plan', label(posture.plan)]]} /></Card>
    <Card><Text variant="heading">Open issues</Text>
      {issues.length ? issues.map((item, index) => <Text key={index}>{`${label(item.severity)}: ${label(item.code)} (${shown(item.subject)})`}</Text>) : <Text variant="muted">No issues reported.</Text>}</Card>
    <Text variant="title">Installed packages</Text>
    {installed.length ? <DataTable caption={`${installed.length} of ${packages.length} Trading packages`} headers={['Package', 'Version', 'State']}
      rows={installed.map(item => [item.name, item.version ?? 'no version', packageState(item.state) ?? item.state])} /> : <Text variant="muted">No Trading package was reported.</Text>}
    {missing.length ? <Text variant="muted">{`Not installed: ${missing.map(item => shown(item.name)).join(', ')}.`}</Text> : null}
    {failed.length ? <Text variant="muted">{`Extensions that failed to load: ${failed.map(item => shown(item.name)).join(', ')}.`}</Text> : null}
    <Text variant="title">Vendor data</Text>
    <Text variant="muted">{`Configuration: ${label(vendor.config)}. Freshness is the age of the newest manifest file, not of its data.`}</Text>
    {sources.length ? <DataTable caption="Vendor data freshness" headers={['Source', 'Freshness', 'Newest manifest', 'Age in days', 'Problem']} rows={sources.map(item => {
      const freshness = part(item.freshness);
      return [item.connector_id, label(freshness.state), freshness.newest_manifest_at, fieldValue(freshness.age_days), item.problem ? label(item.problem) : 'none'];
    })} /> : <Text variant="muted">No vendor data source is known.</Text>}
    <Text variant="muted">{`Observed ${shown(value.generated_at)}.`}</Text>
    <Disclosure title="Complete summary"><JsonTree value={value} /></Disclosure>
  </>;
}

function Overview({ summaryProblem, status, statusProblem }: TradingStatus) {
  const { trading } = useApp();
  return <>
    <RecordView onDemand store={trading.surfaces.summary} idle={summaryProblem ?? 'The Trading summary has not been read.'} render={view => <Summary value={view.data} />} />
    <Button title="Refresh summary" onPress={() => trading.summary()} />
    <Text variant="title">Security master</Text>
    {status ? <Disclosure title="Security master status"><JsonTree value={status} /></Disclosure> : <Text variant="muted">{statusProblem}</Text>}
    <Actions>
      <Button title="Audit" onPress={() => trading.audit()} />
      <Button title="Review queue" onPress={() => trading.review()} />
      <Button title="Policies" onPress={() => trading.policies()} />
    </Actions>
    <TradingView prefixes={['audit', 'review', 'policies']} />
  </>;
}

export function TradingScreen() {
  const { trading } = useApp(); const nav = useNav();
  // The first load uses this session's cached answer; pull-to-refresh asks again.
  const asked = useRef(false);
  useLoad('trading', async signal => { const again = asked.current; asked.current = true; await trading.detect(again, signal); });
  const entry = ({ title, text, route }: typeof ARCHIVE) => <Card key={title} label={title} onPress={() => nav.push(route)}><Text variant="heading">{title}</Text><Text variant="muted">{text}</Text></Card>;
  return (
    <Screen loadKey="trading">
      <Card><Actions>{POSTURE.badges.map(badge => <Tag key={badge} value={badge} />)}</Actions>
        <Text>{POSTURE.summary}</Text><Text variant="muted">{POSTURE.readOnly}</Text></Card>
      <RecordView store={trading.status} render={found => {
        const { state, code, module } = found;
        return <>
          {state === 'available' ? <Card><Tag value={TRADING_LABEL[state]} /><Text>{TRADING_TEXT[state]}</Text></Card>
            : <EmptyState title={TRADING_LABEL[state]} text={`${TRADING_TEXT[state]}${code ? ` Code: ${code}` : ''}`} action={{ title: 'Check again', onPress: () => trading.detect(true) }} />}
          {state === 'available' ? ENTRIES.map(entry) : null}
          {state === 'available' || state === 'not_configured' ? entry(ARCHIVE) : null}
          {state === 'available' ? <Overview {...found} /> : null}
          {module ? <Disclosure title="Module record"><RecordFields rows={[['Module version', module.module_version], ['Installed', module.installed ? 'yes' : 'no'], ['Enabled', module.enabled ? 'yes' : 'no'],
            ['Active', module.active ? 'yes' : 'no'], ['Activation problem', module.activation_problem]]} /></Disclosure> : null}
        </>;
      }} />
    </Screen>
  );
}
