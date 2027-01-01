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
import { EXPOSURE_HEADS, EXPOSURE_NOTE, tradingExposure } from './exposure';
import { fieldValue, records } from './model';
import { ABANDONED_HEADS, ORDER_HEALTH_NOTE, tradingOrderHealth } from './order_health';
import { DATA_SETUP, SETUP_LABEL, tradingDataProblem, tradingIssues, tradingSetup, type DataProblem, type TradingSetup } from './setup';
import { PAPER_ACTIVITY_HEADS, PAPER_ACTIVITY_NOTE, tradingPaperActivity } from './paper_activity';
import { CONTESTANTS_NOTE, tradingContestants } from './contestants';
import { PERFORMANCE_NOTE, tradingPerformance } from './performance';
import { POLICY_HISTORY_NOTE, tradingPolicyHistory } from './policy_history';
import { tradingPromotionReadiness } from './promotion';
import { tradingRiskRegime } from './risk';
import { tradingRiskLimits } from './risk_limits';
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
  return <EmptyState title={title} text={`${detail} ${next}`} action={{ title: 'Check again', onPress: () => trading.overview(true) }} />;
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

function RiskRegime({ value }: { value: Open }) {
  const view = tradingRiskRegime(value);
  if (!view) return null;
  return (
    <Card>
      <Text variant="heading">Risk & regime guardrails</Text><RecordFields rows={view.guardrailRows} />
      <Text variant="heading">Latest paper run</Text>
      {view.paperMessage ? <Text variant="muted">{view.paperMessage}</Text> : <RecordFields rows={view.paperRows} />}
      {view.paperNotes.map(note => <Text key={note} variant="muted">{note}</Text>)}
    </Card>
  );
}

function Promotion({ value }: { value: Open }) {
  const view = tradingPromotionReadiness(value);
  if (!view) return null;
  return (
    <Card>
      <Text variant="heading">Promotion readiness</Text><Tag value={view.status} />
      {view.reasons.map((reason, index) => <Text key={index}>{reason}</Text>)}
      <RecordFields rows={view.postureRows} />
      <Text variant="heading">Latest paper season</Text>
      {view.seasonMessage ? <Text variant="muted">{view.seasonMessage}</Text> : <RecordFields rows={view.seasonRows} />}
      {view.contestants.map(({ title, rows }, index) => <Disclosure key={index} title={title}><RecordFields rows={rows} /></Disclosure>)}
      {view.notes.map(note => <Text key={note} variant="muted">{note}</Text>)}
    </Card>
  );
}

function PaperActivity({ value }: { value: Open }) {
  const view = tradingPaperActivity(value);
  if (!view) return null;
  return (
    <Card>
      <Text variant="heading">Recent paper activity</Text><Text variant="muted">{PAPER_ACTIVITY_NOTE}</Text>
      {view.seasonMessage ? <Text variant="muted">{view.seasonMessage}</Text> : <>
        <RecordFields rows={view.seasonRows} />
        {view.activity.length ? <DataTable caption="Latest records" headers={PAPER_ACTIVITY_HEADS.activity} rows={view.activity} /> : <Text variant="muted">No activity is recorded in this season.</Text>}
        {view.sessions.length ? <DataTable caption="Latest sessions" headers={PAPER_ACTIVITY_HEADS.sessions} rows={view.sessions} /> : <Text variant="muted">No session has a record yet.</Text>}
      </>}
      {view.notes.map(note => <Text key={note} variant="muted">{note}</Text>)}
    </Card>
  );
}

function RiskLimits({ value }: { value: Open }) {
  const view = tradingRiskLimits(value);
  if (!view) return null;
  return (
    <Card>
      <Text variant="heading">Risk & guardrails</Text><RecordFields rows={view.rows} />
      <Text variant="heading">Notices</Text>
      {view.notices.length ? view.notices.map(({ label, lines }) => <Fragment key={label}>
        <Text variant="label">{label}</Text>{lines.map((line, index) => <Text key={index}>{line}</Text>)}
      </Fragment>) : <Text variant="muted">None</Text>}
    </Card>
  );
}

function PolicyHistory({ value }: { value: Open }) {
  const view = tradingPolicyHistory(value);
  if (!view) return null;
  return (
    <Card>
      <Text variant="heading">Policy & change history</Text><Text variant="muted">{POLICY_HISTORY_NOTE}</Text><RecordFields rows={view.rows} />
      <Text variant="heading">Recent changes</Text>
      {view.message ? <Text variant="muted">{view.message}</Text> : <DataTable caption="Newest first" headers={view.heads} rows={view.changes} />}
      {view.notes.map(note => <Text key={note} variant="muted">{note}</Text>)}
    </Card>
  );
}

function Exposure({ value }: { value: Open }) {
  const view = tradingExposure(value);
  if (!view) return null;
  return (
    <Card>
      <Text variant="heading">Paper positions & exposure</Text><Tag value="Paper only" /><Text variant="muted">{EXPOSURE_NOTE}</Text><RecordFields rows={view.rows} />
      {view.message ? <Text variant="muted">{view.message}</Text> : null}
      {view.books.map(({ title, message, rows, positions, notes }, index) => <Disclosure key={index} title={title} open={view.books.length === 1}>
        {message ? <Text variant="muted">{message}</Text> : null}
        {rows.length ? <RecordFields rows={rows} /> : null}
        {positions.length ? <DataTable caption="Open paper positions, largest first" headers={EXPOSURE_HEADS} rows={positions} /> : null}
        {notes.map(note => <Text key={note} variant="muted">{note}</Text>)}
      </Disclosure>)}
      {view.notes.map(note => <Text key={note} variant="muted">{note}</Text>)}
    </Card>
  );
}

function OrderHealth({ value }: { value: Open }) {
  const view = tradingOrderHealth(value);
  if (!view) return null;
  return (
    <Card>
      <Text variant="heading">Paper order & execution health</Text><Tag value="Paper only" /><Text variant="muted">{ORDER_HEALTH_NOTE}</Text><RecordFields rows={view.rows} />
      {view.message ? <Text variant="muted">{view.message}</Text> : null}
      {view.contestants.map(({ title, message, rows, abandoned, notes }, index) => <Disclosure key={index} title={title} open={view.contestants.length === 1}>
        {message ? <Text variant="muted">{message}</Text> : null}
        {rows.length ? <RecordFields rows={rows} /> : null}
        {abandoned.length ? <DataTable caption="Recent abandoned days, newest first" headers={ABANDONED_HEADS} rows={abandoned} /> : null}
        {notes.map(note => <Text key={note} variant="muted">{note}</Text>)}
      </Disclosure>)}
      {view.notes.map(note => <Text key={note} variant="muted">{note}</Text>)}
    </Card>
  );
}

function Performance({ value }: { value: Open }) {
  const view = tradingPerformance(value);
  if (!view) return null;
  return (
    <Card>
      <Text variant="heading">Paper performance & drawdown</Text><Tag value="Paper only" /><Text variant="muted">{PERFORMANCE_NOTE}</Text><RecordFields rows={view.rows} />
      {view.message ? <Text variant="muted">{view.message}</Text> : null}
      {view.contestants.map(({ title, message, rows, notes }, index) => <Disclosure key={index} title={title} open={view.contestants.length === 1}>
        {message ? <Text variant="muted">{message}</Text> : null}
        {rows.length ? <RecordFields rows={rows} /> : null}
        {notes.map(note => <Text key={note} variant="muted">{note}</Text>)}
      </Disclosure>)}
      {view.notes.map(note => <Text key={note} variant="muted">{note}</Text>)}
    </Card>
  );
}

function Contestants({ value }: { value: Open }) {
  const view = tradingContestants(value);
  if (!view) return null;
  return (
    <Card>
      <Text variant="heading">Paper contestants & promotion readiness</Text><Tag value="Paper only" /><Text variant="muted">{CONTESTANTS_NOTE}</Text><RecordFields rows={view.rows} />
      <Text variant="muted">{view.summary}</Text>
      {view.reasons.map((reason, index) => <Text key={index}>{reason}</Text>)}
      {view.message ? <Text variant="muted">{view.message}</Text> : null}
      {view.contestants.map(({ title, message, rows, reasons, notes }, index) => <Disclosure key={index} title={title} open={view.contestants.length === 1}>
        {message ? <Text variant="muted">{message}</Text> : null}
        <RecordFields rows={rows} />
        {reasons.map((reason, at) => <Text key={at}>{reason}</Text>)}
        {notes.map(note => <Text key={note} variant="muted">{note}</Text>)}
      </Disclosure>)}
      {view.notes.map(note => <Text key={note} variant="muted">{note}</Text>)}
    </Card>
  );
}

/** The cards that stay through an outage. */
function KeptRecords() {
  const { trading } = useApp();
  return <>
    <RecordView onDemand store={trading.promotion} render={value => <Promotion value={value} />} />
    <RecordView onDemand store={trading.paperActivity} render={value => <PaperActivity value={value} />} />
    <RecordView onDemand store={trading.riskLimits} render={value => <RiskLimits value={value} />} />
    <RecordView onDemand store={trading.policyHistory} render={value => <PolicyHistory value={value} />} />
    <RecordView onDemand store={trading.exposure} render={value => <Exposure value={value} />} />
    <RecordView onDemand store={trading.orderHealth} render={value => <OrderHealth value={value} />} />
    <RecordView onDemand store={trading.performance} render={value => <Performance value={value} />} />
    <RecordView onDemand store={trading.contestants} render={value => <Contestants value={value} />} />
  </>;
}

function Overview({ summaryProblem, status, statusProblem, dataProblem }: TradingStatus) {
  const { trading } = useApp();
  return <>
    <RecordView onDemand store={trading.surfaces.summary} idle={summaryProblem ?? 'The Trading summary has not been read.'} render={view => <Summary value={view.data} />} />
    <RecordView onDemand store={trading.riskRegime} render={value => <RiskRegime value={value} />} />
    <KeptRecords />
    <Button title="Refresh summary" onPress={() => trading.overview(true)} />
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
  useLoad('trading', async signal => { const again = asked.current; asked.current = true; await trading.overview(again, signal); });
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
            : answers ? null : <EmptyState title={TRADING_LABEL[state]} text={`${TRADING_TEXT[state]}${state === 'unavailable' && code ? ` Code: ${code}` : ''}`} action={{ title: 'Check again', onPress: () => trading.overview(true) }} />}
          {answers && !dataProblem ? MARKET_DATA.map(entry) : null}
          {(answers || state === 'not_configured') && !dataProblem ? entry(ARCHIVE) : null}
          {/* Without an answer, only what was kept through an outage is left to show. */}
          {answers ? <Overview {...found} /> : <KeptRecords />}
          {module ? <Disclosure title="Module record"><RecordFields rows={[['Module version', module.module_version], ['Installed', module.installed ? 'yes' : 'no'], ['Enabled', module.enabled ? 'yes' : 'no'],
            ['Active', module.active ? 'yes' : 'no'], ['Activation problem', module.activation_problem]]} /></Disclosure> : null}
        </>;
      }} />
    </Screen>
  );
}
