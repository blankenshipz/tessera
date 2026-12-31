import { Fragment, useRef } from 'react';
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
import { DATA_SETUP, SETUP_LABEL, tradingDataProblem, tradingIssues, tradingSetup, type DataProblem, type TradingSetup } from './setup';
import { fieldLabel, killSwitchLabel, packageState, POSTURE } from './terms';
import { TradingView } from './TradingView';

type Entry = { title: string; text: string; route: Route };
/** These use synthetic data and paper records, so they answer without market data. */
const STUDIES: Entry[] = [
  { title: 'Dry-run preview', text: 'The book workflow on a named synthetic scenario', route: { name: 'tradingPreview' } },
  { title: 'Inspection and diagnostics', text: 'Diagnostics, evaluation, stress, parity and paper seasons', route: { name: 'tradingInspect' } },
];
const MARKET_DATA: Entry[] = [
  { title: 'Security master and proposals', text: 'Read proposals here; decide them in the inbox', route: { name: 'tradingProposals' } },
  { title: 'Universe and securities', text: 'Dated listings, tickers and final returns', route: { name: 'tradingUniverse' } },
];
const ARCHIVE: Entry = { title: 'Vendor archive status', text: 'Checks the archive on the server, only when asked', route: { name: 'archiveStatus' } };

const part = (value: unknown): Open => (isRecord(value) ? value : {});
const label = (value: unknown) => fieldLabel(shown(value));

const SETUP_STATES = { done: 'Done', missing: 'To do', unknown: 'Not known', optional: 'Optional' } as const;

function SetupCard({ setup }: { setup: TradingSetup }) {
  return (
    <Card>
      <Text variant="heading">Trading setup</Text><Tag value={setup.ready ? SETUP_LABEL.ready : SETUP_LABEL.setup} /><Text>{setup.detail}</Text>
      {setup.items.map(({ key, label: name, state, value, next }) => <Fragment key={key}>
        <Text variant="label">{`${SETUP_STATES[state]} · ${name}: ${value}`}</Text>
        {next ? <Text variant="muted">{next}</Text> : null}
      </Fragment>)}
    </Card>
  );
}

/** One explanation in place of every market data view, whose reads could only be refused. */
function DataMissing({ problem }: { problem: DataProblem }) {
  const { trading } = useApp(); const { title, detail, next } = DATA_SETUP[problem];
  return <EmptyState title={title} text={`${detail} ${next}`} action={{ title: 'Check again', onPress: () => trading.detect(true) }} />;
}

function Summary({ value }: { value: Open }) {
  const killSwitch = part(value.kill_switch); const posture = part(value.posture); const live = part(value.live_execution); const vendor = part(value.vendor_data);
  const packages = records(value.packages); const installed = packages.filter(item => item.state !== 'not_installed'); const missing = packages.filter(item => item.state === 'not_installed');
  const issues = tradingIssues(value); const sources = records(vendor.sources); const failed = records(value.plugins).filter(item => item.error);
  const setup = tradingSetup(value); const plan = setup.items.find(item => item.key === 'plan')!; const problem = tradingDataProblem(value);
  // The server's own text for a switch it does not report is a server command, not a step for a phone.
  const detail = killSwitch.state === 'not_configured' ? setup.items.find(item => item.key === 'kill_switch')!.next : killSwitch.detail;
  return <>
    <Card><Text variant="heading">Kill switch</Text><Tag value={killSwitchLabel(killSwitch.state)} />
      {detail ? <Text>{shown(detail)}</Text> : null}<Text variant="muted">{POSTURE.killSwitch}</Text></Card>
    <Card><Text variant="heading">Posture</Text>
      <RecordFields rows={[['Running as', setup.dataOnly ? 'Data only, without a Trading plan' : plan.state === 'done' ? 'Paper research with a locked plan' : 'Without a usable Trading plan'],
        ['Execution', label(posture.execution)], ['Live execution', label(live.status)]]} /></Card>
    <Card><Text variant="heading">Open issues</Text><Tag value={issues.label} />
      {issues.lines.length ? issues.lines.map((line, index) => <Text key={index}>{line}</Text>) : <Text variant="muted">No issues reported.</Text>}</Card>
    <Text variant="title">Vendor data</Text>
    {problem ? <Text variant="muted">{`${DATA_SETUP[problem].title}, so there is no vendor data to show.`}</Text> : <>
      <Text variant="muted">Freshness is the age of the newest manifest file, not of its data.</Text>
      {sources.length ? <DataTable caption="Vendor data freshness" headers={['Source', 'Freshness', 'Newest manifest', 'Age in days', 'Problem']} rows={sources.map(item => {
        const freshness = part(item.freshness);
        return [item.connector_id, label(freshness.state), freshness.newest_manifest_at, fieldValue(freshness.age_days), item.problem ? label(item.problem) : 'none'];
      })} /> : <Text variant="muted">No vendor data source is known.</Text>}
    </>}
    {failed.length ? <Text variant="muted">{`Extensions that failed to load: ${failed.map(item => shown(item.name)).join(', ')}.`}</Text> : null}
    <Disclosure title={`Installed packages (${installed.length} of ${packages.length})`}>
      {installed.length ? <DataTable caption={`${installed.length} of ${packages.length} Trading packages`} headers={['Package', 'Version', 'State']}
        rows={installed.map(item => [item.name, item.version ?? 'no version', packageState(item.state) ?? item.state])} /> : <Text variant="muted">No Trading package was reported.</Text>}
      {missing.length ? <Text variant="muted">{`Not installed: ${missing.map(item => shown(item.name)).join(', ')}.`}</Text> : null}
    </Disclosure>
    <Text variant="muted">{`Observed ${shown(value.generated_at)}.`}</Text>
    <Disclosure title="Complete summary"><JsonTree value={value} /></Disclosure>
  </>;
}

function Overview({ summaryProblem, status, statusProblem, dataProblem }: TradingStatus) {
  const { trading } = useApp();
  return <>
    <RecordView onDemand store={trading.surfaces.summary} idle={summaryProblem ?? 'The Trading summary has not been read.'} render={view => <Summary value={view.data} />} />
    <Button title="Refresh summary" onPress={() => trading.detect(true)} />
    {dataProblem ? null : <SecurityMaster status={status} problem={statusProblem} />}
  </>;
}

function SecurityMaster({ status, problem }: { status: Open | null; problem: string | null }) {
  const { trading } = useApp();
  return <>
    <Text variant="title">Security master</Text>
    {status ? <Disclosure title="Security master status"><JsonTree value={status} /></Disclosure> : <Text variant="muted">{problem}</Text>}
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
  const entry = ({ title, text, route }: Entry) => <Card key={title} label={title} onPress={() => nav.push(route)}><Text variant="heading">{title}</Text><Text variant="muted">{text}</Text></Card>;
  return (
    <Screen loadKey="trading">
      <Card><Actions>{POSTURE.badges.map(badge => <Tag key={badge} value={badge} />)}</Actions>
        <Text>{POSTURE.summary}</Text><Text variant="muted">{POSTURE.readOnly}</Text></Card>
      <RecordView store={trading.status} render={found => {
        const { state, code, module, dataProblem } = found; const answers = state === 'available';
        return <>
          {answers ? <SetupCard setup={tradingSetup(found.summary)} /> : null}
          {answers ? STUDIES.map(entry) : null}
          {dataProblem ? <DataMissing problem={dataProblem} />
            : answers ? null : <EmptyState title={TRADING_LABEL[state]} text={`${TRADING_TEXT[state]}${state === 'unavailable' && code ? ` Code: ${code}` : ''}`} action={{ title: 'Check again', onPress: () => trading.detect(true) }} />}
          {answers && !dataProblem ? MARKET_DATA.map(entry) : null}
          {(answers || state === 'not_configured') && !dataProblem ? entry(ARCHIVE) : null}
          {answers ? <Overview {...found} /> : null}
          {module ? <Disclosure title="Module record"><RecordFields rows={[['Module version', module.module_version], ['Installed', module.installed ? 'yes' : 'no'], ['Enabled', module.enabled ? 'yes' : 'no'],
            ['Active', module.active ? 'yes' : 'no'], ['Activation problem', module.activation_problem]]} /></Disclosure> : null}
        </>;
      }} />
    </Screen>
  );
}
