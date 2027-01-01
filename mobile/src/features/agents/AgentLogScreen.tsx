import { useState } from 'react';
import { useStore } from '../../core/store';
import { useApp } from '../../ui/AppContext';
import { Actions } from '../../ui/Actions';
import { Button } from '../../ui/Button';
import { ConfirmSwitch } from '../../ui/ConfirmSwitch';
import { EmptyState } from '../../ui/EmptyState';
import { Input } from '../../ui/Field';
import { LoadStatus, useTrackedLoad } from '../../ui/LoadStatus';
import { OwnerOnly } from '../../ui/OwnerOnly';
import { Screen } from '../../ui/Screen';
import { Text } from '../../ui/Text';
import { logLine, logNotes, TAIL_ENTRIES } from './model';

export function AgentLogScreen({ agent }: { agent: string }) {
  const { agents, polling, workspace } = useApp(); const log = useStore(agents.log); const [follow, setFollow] = useState(true); const [run, setRun] = useState('');
  const key = `log:${agent}`;
  const load = useTrackedLoad(key, signal => agents.loadLog(agent, { signal }), follow ? 'log' : 'none', workspace.isHuman());
  const shownLog = log?.agent === agent ? log : null;
  const readAgain = async () => {
    await agents.loadLog(agent, { fresh: true, runId: run.trim() || null });
    // Without a log, a newer read took over and reports for itself.
    if (agents.log.get()?.agent !== agent) return;
    load.clear();
    // The failure may also have stopped the timed reads; this starts them again. If it fails,
    // the tracked load shows the error, so the button does not report it too.
    if (load.error && follow) await polling.refresh(key).catch(() => {});
  };
  return (
    <Screen loadKey={key}>
      <OwnerOnly need="human">
        <Text variant="muted">{`Newest ${TAIL_ENTRIES} entries at most. Log text comes from the agent host and is not verified.`}</Text>
        <ConfirmSwitch label="Follow new entries" value={follow} onChange={setFollow} />
        <Input label="Run ID (optional)" value={run} onChange={setRun} maxLength={200} />
        <Actions>
          <Button title="Read again from the start" onPress={readAgain} />
        </Actions>
        {shownLog && !load.error ? null : <LoadStatus state={load} />}
        {shownLog && !shownLog.complete ? <Text variant="error">More entries exist than were read. Refresh to continue.</Text> : null}
        {shownLog ? logNotes(shownLog.entries).map(note => <Text key={note}>{note}</Text>) : null}
        {shownLog?.entries.map((entry, index) => <Text key={`${shownLog.cursor}:${index}`} variant="mono" selectable>{logLine(entry)}</Text>)}
        {shownLog && !shownLog.entries.length ? <EmptyState title="No log entries." text="Entries appear here when the agent host reports them." /> : null}
      </OwnerOnly>
    </Screen>
  );
}
