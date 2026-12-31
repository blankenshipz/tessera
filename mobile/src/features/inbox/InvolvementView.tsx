import { useEffect, useState } from 'react';
import { useStore } from '../../core/store';
import { useApp } from '../../ui/AppContext';
import { Banner } from '../../ui/Banner';
import { Button } from '../../ui/Button';
import { ConfirmSwitch } from '../../ui/ConfirmSwitch';
import { DataTable } from '../../ui/DataTable';
import { Choices, Input } from '../../ui/Field';
import { Loading } from '../../ui/Loading';
import { RecordFields } from '../../ui/RecordFields';
import { useProject } from '../../ui/Screen';
import { Text } from '../../ui/Text';
import type { InboxController } from './controller';
import { involvementRows, LEVELS, levelText, raisesLevel, scopeSetting, type ScopeKind } from './model';
import { useExpiry } from './useExpiry';

const KINDS: { value: ScopeKind; label: string }[] = [{ value: 'project', label: 'The project' }, { value: 'campaign', label: 'One campaign' }, { value: 'agent', label: 'One agent' }];

/** The level of one scope. What is set is always the scope and revision on screen. */
export function InvolvementView({ inbox }: { inbox: InboxController }) {
  const project = useProject(); const state = useStore(inbox.level); useStore(useApp().session.state);
  const [kind, setKind] = useState<ScopeKind>(state.target.kind); const [id, setId] = useState(state.target.id);
  const [level, setLevel] = useState<string>('hands_on'); const [reason, setReason] = useState(''); const [confirmed, setConfirmed] = useState(false);
  const { view, target } = state;
  useExpiry(inbox, state.readAt);
  // A confirmation belongs to the scope and level it was given for.
  useEffect(() => { setConfirmed(false); }, [target.kind, target.id, level]);
  if (!project) return <Text variant="muted">Select a project to see its involvement level.</Text>;
  const why = state.readAt === null ? null : inbox.blocked.level(); const raises = view !== null && raisesLevel(scopeSetting(view, target), level);
  const submit = async () => { if (await inbox.setLevel({ level, reason, confirmed })) { setReason(''); setConfirmed(false); } };
  return (
    <>
      <Text variant="title">Involvement level</Text>
      <Choices label="Level of" options={KINDS} chosen={[kind]} onToggle={value => setKind(value as ScopeKind)} />
      {kind === 'project' ? null : <Input label={kind === 'campaign' ? 'Campaign ID' : 'Agent name'} value={id} onChange={setId} maxLength={200} />}
      <Button title="Show level" disabled={kind !== 'project' && !id.trim()} onPress={() => inbox.loadLevel({ kind, id })} />
      {state.error ? <Banner title={state.error} /> : null}
      {why && !state.error ? <Banner title={why} /> : null}
      {state.loading && !view ? <Loading /> : null}
      {view ? <>
        <Text variant="heading">{target.kind === 'project' ? 'Level of the project' : `Level of ${target.kind} ${target.id}`}</Text>
        <RecordFields rows={involvementRows(view)} />
        {view.scopes.length ? <DataTable caption="Settings that apply; the lowest wins" headers={['Scope', 'ID', 'Level', 'Revision', 'Set by', 'Reason', 'Set at']}
          rows={view.scopes.map(item => [item.scope_kind, item.scope_id, item.level, item.revision, item.set_by, item.reason, item.created_at])} /> : null}
        <Text variant="muted">A level grants nothing. Delegation terms, caps, self-approval rules, holds and stops apply at every level.</Text>
        <Choices label="New level" options={LEVELS.map(value => ({ value, label: levelText(value) }))} chosen={[level]} onToggle={setLevel} />
        <Input label="Reason" value={reason} onChange={setReason} maxLength={500} />
        {raises ? <ConfirmSwitch label="I understand that a higher level lets a signed delegation decide without me." value={confirmed} onChange={setConfirmed} /> : null}
        <Button command title="Set this level" disabled={state.readAt === null || why !== null || !reason.trim() || (raises && !confirmed)} onPress={submit} />
      </> : null}
    </>
  );
}
