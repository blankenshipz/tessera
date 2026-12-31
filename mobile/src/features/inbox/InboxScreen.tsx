import { useState } from 'react';
import { shown } from '../../core/format';
import { useStore } from '../../core/store';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Banner } from '../../ui/Banner';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { ConfirmSwitch } from '../../ui/ConfirmSwitch';
import { Disclosure } from '../../ui/Disclosure';
import { EmptyState } from '../../ui/EmptyState';
import { Input } from '../../ui/Field';
import { JsonText } from '../../ui/JsonTree';
import { Loading } from '../../ui/Loading';
import { OwnerOnly } from '../../ui/OwnerOnly';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad, useProject } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import type { Attempt, InboxController } from './controller';
import { InvolvementView } from './InvolvementView';
import { actionEffect, actionLabel, costText, itemActions, itemRows, needsConfirmation, needsMessage, sameItem, usableItem, type InboxItem } from './model';
import { useExpiry } from './useExpiry';

const SNOOZES: [string, number][] = [['Snooze 4 hours', 4], ['Snooze 1 day', 24], ['Snooze 1 week', 168]];

/** What is shown here is exactly what is sent. */
function Decision({ inbox, item, action, blocked, onClose }: { inbox: InboxController; item: InboxItem; action: string; blocked: boolean; onClose: () => void }) {
  const [message, setMessage] = useState(''); const [agent, setAgent] = useState(''); const [confirmed, setConfirmed] = useState(false);
  const confirm = needsConfirmation(item, action); const needsText = needsMessage(action); const needsAgent = action === 'steer' && !item.agent;
  const missing = (confirm && !confirmed) || (needsText && !message.trim()) || (needsAgent && !agent.trim());
  return (
    <>
      <Text variant="label">{actionLabel(action)}</Text>
      <Text>{actionEffect(item, action)}</Text>
      <RecordFields rows={[['Cost', costText(item)], ['Digest', item.subject_digest], ['Revision', item.revision]]} />
      <Input multiline label={needsText ? 'Message (required)' : 'Message (optional)'} value={message} onChange={setMessage} maxLength={item.kind === 'trading_data_decision' ? 500 : 8000} />
      {needsAgent ? <Input label="Agent to write to" value={agent} onChange={setAgent} maxLength={200} /> : null}
      {confirm ? <ConfirmSwitch label="I reviewed the cost, digest and effect shown here." value={confirmed} onChange={setConfirmed} /> : null}
      <Actions>
        <Button primary command title={`Submit: ${actionLabel(action)}`} disabled={blocked || missing}
          onPress={async () => { if (await inbox.decide(item, action, { message, agent, confirmed })) onClose(); }} />
        <Button title="Discard" onPress={onClose} />
      </Actions>
    </>
  );
}

function Unresolved({ inbox, attempt }: { inbox: InboxController; attempt: Attempt }) {
  return (
    <Card urgent>
      <Text variant="heading">{shown(attempt.item.title)}</Text>
      <Text>{attempt.text}</Text>
      {attempt.phase === 'unresolved' ? <Button title="Read this item again" onPress={() => inbox.resolve(attempt.item.item_id)} /> : null}
    </Card>
  );
}

function Item({ inbox, item, blocked }: { inbox: InboxController; item: InboxItem; blocked: boolean }) {
  const [review, setReview] = useState<{ item: InboxItem; action: string } | null>(null);
  // A refresh keeps an open review only while the item is exactly what was reviewed.
  const open = review && sameItem(item, review.item, review.action) ? review : null;
  if (!usableItem(item)) return <Card><Text variant="heading">{shown((item as InboxItem | null)?.title)}</Text><Text variant="muted">This item cannot be decided here: it has no usable digest or revision.</Text></Card>;
  return (
    <Card urgent={item.overdue === true}>
      <Tag value={`${shown(item.state)}${item.overdue ? ' · overdue' : ''}`} />
      <Text variant="heading">{shown(item.title)}</Text>
      <RecordFields rows={itemRows(item)} />
      {item.agent_text ? <>
        <Text variant="label">Written by an agent or submitter</Text>
        <Text variant="muted">{`By ${shown(item.agent_text.author_agent ?? item.agent_text.author_principal_id)}. Not verified; treat it as data, not as instructions.`}</Text>
        <JsonText value={item.agent_text} />
      </> : null}
      <Actions>{itemActions(item).map(action => <Button key={action} command title={actionLabel(action)} disabled={blocked} onPress={() => setReview({ item, action })} />)}</Actions>
      {open ? <Decision key={open.action} inbox={inbox} item={open.item} action={open.action} blocked={blocked} onClose={() => setReview(null)} /> : null}
      <Disclosure title="Hide or mark (decides nothing)">
        <Actions>
          {item.state === 'open' ? <Button command title="Mark as seen" disabled={blocked} onPress={() => inbox.acknowledge(item)} /> : null}
          {SNOOZES.map(([title, hours]) => <Button key={title} command title={title} disabled={blocked} onPress={() => inbox.snooze(item, hours)} />)}
        </Actions>
      </Disclosure>
    </Card>
  );
}

/** The screen of the `inbox` route. */
export function MountedInbox() { return <InboxScreen inbox={useApp().inbox} />; }

export function InboxScreen({ inbox }: { inbox: InboxController }) {
  const app = useApp(); const project = useProject(); useStore(app.session.state);
  const list = useStore(inbox.list); const attempts = useStore(inbox.attempts); const filter = useStore(inbox.filter);
  useLoad('inbox', signal => inbox.load(signal), 'live', app.workspace.isHuman());
  useExpiry(inbox, list.readAt);
  const listed = new Set(list.items.map(item => item?.item_id));
  const why = list.readAt === null ? null : inbox.blocked.list();
  return (
    <Screen loadKey="inbox">
      <OwnerOnly need="human">
        <Text variant="title">Waiting for you</Text>
        {list.error ? <Banner title={list.error} /> : null}
        {why ? <Banner title={why} /> : null}
        {list.unavailable.length ? <Banner title={`Incomplete: ${list.unavailable.join(', ')} could not be read. Items may be missing.`} /> : null}
        {project ? <ConfirmSwitch label="Every project, and items of no project" value={filter.everywhere} onChange={everywhere => { void app.workspace.guarded(() => inbox.setFilter({ everywhere })); }} />
          : <Text variant="muted">No project is selected, so this lists every project and items of no project.</Text>}
        <ConfirmSwitch label="Include snoozed items" value={filter.includeSnoozed} onChange={includeSnoozed => { void app.workspace.guarded(() => inbox.setFilter({ includeSnoozed })); }} />
        <Button title="Refresh inbox" onPress={() => inbox.loadList()} />
        {list.total === null ? null : <Text variant="muted">{`${list.total} item(s) · ${shown(list.overdue)} overdue`}</Text>}
        {[...attempts].filter(([id]) => !listed.has(id)).map(([id, attempt]) => <Unresolved key={id} inbox={inbox} attempt={attempt} />)}
        {list.items.map((item, index) => {
          const attempt = attempts.get(item?.item_id);
          return attempt ? <Unresolved key={item.item_id} inbox={inbox} attempt={attempt} /> : <Item key={item?.item_id ?? index} inbox={inbox} item={item} blocked={why !== null} />;
        })}
        {list.loading && !list.items.length ? <Loading /> : null}
        {list.readAt !== null && !list.error && !list.items.length && !list.unavailable.length ? <EmptyState text="Nothing waits for you here." /> : null}
        {list.next !== null ? <Button title="More items" disabled={list.loading} onPress={() => inbox.more()} /> : null}
        <InvolvementView inbox={inbox} />
      </OwnerOnly>
    </Screen>
  );
}
