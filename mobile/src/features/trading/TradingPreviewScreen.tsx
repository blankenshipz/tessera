import { useState } from 'react';
import type { Open } from '../../api/types';
import { isRecord, shown } from '../../core/format';
import { useStore } from '../../core/store';
import { useApp } from '../../ui/AppContext';
import { Card } from '../../ui/Card';
import { Choices } from '../../ui/Field';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { fieldValue, flatFields, records } from './model';
import { RowsTable, StudyView } from './StudyView';
import { DEFAULT_SCENARIO, PAGE, PREVIEW_SCENARIOS, scenarioLabel } from './terms';

const part = (value: unknown): Open => (isRecord(value) ? value : {});

function PreviewReport({ report }: { report: Open }) {
  const readiness = part(report.readiness);
  return <>
    <Card><Text variant="heading">{`${scenarioLabel(shown(report.scenario))} scenario`}</Text>
      {report.summary ? <Text>{shown(report.summary)}</Text> : null}
      <RecordFields rows={[['Session', report.session], ['Orders placed', fieldValue(report.orders_placed)]]} /></Card>
    <Card><Text variant="heading">Risk</Text><RecordFields rows={flatFields(part(report.risk))} /></Card>
    <Card><Text variant="heading">Turnover and cost</Text><RecordFields rows={flatFields(part(report.turnover_cost))} /></Card>
    <RowsTable caption="Limits that applied" rows={records(report.constraints)} empty="No limit applied." />
    <Card><Text variant="heading">Season readiness</Text><Text>{shown(readiness.reason)}</Text>
      <RowsTable caption="Readiness checks" rows={records(readiness.checks)} empty="No check was reported." /></Card>
  </>;
}

/** Loaded when opened or when a scenario is chosen, and never by a timer. */
export function TradingPreviewScreen() {
  const { trading } = useApp(); const { preview } = trading.surfaces; const { value } = useStore(preview);
  const [scenario, setScenario] = useState(value?.of ?? DEFAULT_SCENARIO); const key = `tradingPreview:${scenario}`;
  useLoad(key, () => trading.preview(scenario));
  // The server names its scenarios; before it answers, the usual ones are offered.
  const named = Array.isArray(value?.data.scenarios) ? value.data.scenarios.filter((name): name is string => typeof name === 'string' && /^[a-z0-9_]{1,64}$/.test(name)) : [];
  const names = [...new Set([...(named.length ? named : Object.keys(PREVIEW_SCENARIOS)), scenario])];
  return (
    <Screen loadKey={key}>
      <Tag value="Synthetic data" />
      <Text variant="muted">Target weights, risk, turnover and cost for a named synthetic scenario. It is a dry run: it makes no order and stores nothing.</Text>
      <Choices label="Scenario" options={names.map(name => ({ value: name, label: scenarioLabel(name) }))} chosen={[scenario]} onToggle={setScenario} />
      <StudyView store={preview} label="Target weights by name" go={(offset, of) => trading.preview(of, PAGE, offset)} report={report => <PreviewReport report={report} />} />
    </Screen>
  );
}
