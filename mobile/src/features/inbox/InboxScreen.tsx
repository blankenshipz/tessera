import { useEffect, useState } from 'react';
import { View } from 'react-native';
import { shown, withheldShown } from '../../core/format';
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
import type { Attempt, InboxController, InboxList } from './controller';
import { InvolvementView } from './InvolvementView';
import { actionEffect, actionLabel, costText, countsText, ELSEWHERE, filterItems, FILTERS, inboxCounts, itemActions, itemNote, itemRows, needsConfirmation, needsMessage, sameItem, stateText, truncationText, usableItem, type InboxItem, type InboxShown } from './model';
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

interface Review { item: InboxItem; action: string }
/** A refresh keeps an open review only while the item is exactly what was reviewed. */
const openReview = (item: InboxItem, review: Review | undefined): Review | null => (review && sameItem(item, review.item, review.action) ? review : null);

/** The counts and filters over the loaded items, and what the chosen filter leaves out. */
function Summary({ inbox, list, shownAs, matching, drawn }: { inbox: InboxController; list: InboxList; shownAs: InboxShown; matching: number; drawn: number }) {
  const counts = inboxCounts(list.items); const unasked = !list.includesSnoozed;
  const partial = truncationText({ loaded: list.items.length, more: list.next !== null, missed: list.missed, total: list.total, overdue: list.overdue });
  const badge = (name: InboxShown) => (name === 'snoozed' && unasked ? 'not included' : name === 'all' ? counts.total : counts[name]);
  const unread = shownAs === 'snoozed' && unasked;
  const empty = unread ? 'Snoozed items are not included in this list, so it cannot say whether there are any.'
    : list.items.length && !matching ? `None of the loaded items ${shownAs === 'open' ? 'is new' : 'is snoozed'}.` : null;
  return (
    <>
      {partial ? <Banner title={partial} /> : null}
      <View accessibilityLiveRegion="polite"><Text variant="label">{countsText(counts, list)}</Text></View>
      <Actions>{FILTERS.map(([name, title]) => <Button key={name} title={`${title} (${badge(name)})`} selected={name === shownAs} hint="Filters the loaded items only." onPress={() => inbox.show(name)} />)}</Actions>
      {empty ? <Text variant="muted">{empty}</Text> : null}
      {empty ? <Actions>
        {unread ? <Button title="Load snoozed items" onPress={() => inbox.setFilter({ includeSnoozed: true })} /> : null}
        <Button title="Show all open" onPress={() => inbox.show('all')} />
      </Actions> : null}
      {drawn > matching ? <Text variant="muted">An item with an open review or an unread outcome stays listed under every filter.</Text> : null}
    </>
  );
}

function Item({ inbox, item, blocked, open, setReview }: { inbox: InboxController; item: InboxItem; blocked: boolean; open: Review | null; setReview: (review: Review | null) => void }) {
  if (!usableItem(item)) return <Card><Text variant="heading">{shown((item as InboxItem | null)?.title)}</Text><Text variant="muted">This item cannot be decided here: it has no usable digest or revision.</Text></Card>;
  const note = itemNote(item);
  return (
    <Card urgent={item.overdue === true}>
      <Tag value={stateText(item)} />
      <Text variant="heading">{shown(item.title)}</Text>
      {note ? <Text>{note}</Text> : null}
      <RecordFields rows={itemRows(item)} />
      {item.agent_text ? <>
        <Text variant="label">Written by an agent or submitter</Text>
        <Text variant="muted">{`By ${shown(item.agent_text.author_agent ?? item.agent_text.author_principal_id)}. Not verified; treat it as data, not as instructions.`}</Text>
        <JsonText value={withheldShown(item.agent_text)} />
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
  const list = useStore(inbox.list); const attempts = useStore(inbox.attempts); const filter = useStore(inbox.filter); const shownAs = useStore(inbox.shown);
  // Kept here, by item, because a filter must not hide an item that is under review.
  const [reviews, setReviews] = useState<ReadonlyMap<string, Review>>(new Map());
  const setReview = (id: string, review: Review | null) => setReviews(previous => { const next = new Map(previous); if (review) next.set(id, review); else next.delete(id); return next; });
  // A review ends for good once its item changed, left the list or has a decision under way.
  useEffect(() => setReviews(previous => {
    const kept = [...previous].filter(([id, review]) => !attempts.has(id) && list.items.some(item => openReview(item, review)));
    return kept.length === previous.size ? previous : new Map(kept);
  }), [list.items, attempts]);
  useLoad('inbox', signal => inbox.load(signal), 'live', app.workspace.isHuman());
  useExpiry(inbox, list.readAt);
  const listed = new Set(list.items.map(item => item?.item_id));
  const wanted = new Set(filterItems(list.items, shownAs));
  // A filter never hides an open review or a decision whose outcome was not read back.
  const drawn = list.items.filter(item => wanted.has(item) || attempts.has(item?.item_id) || openReview(item, reviews.get(item?.item_id)));
  const why = list.readAt === null ? null : inbox.blocked.list();
  return (
    <Screen loadKey="inbox">
      <OwnerOnly need="human">
        <Text variant="title">Waiting for you</Text>
        <Text variant="muted">{ELSEWHERE}</Text>
        {list.error ? <Banner title={list.error} /> : null}
        {why ? <Banner title={why} /> : null}
        {list.unavailable.length ? <Banner title={`Incomplete: ${list.unavailable.join(', ')} could not be read. Items may be missing.`} /> : null}
        {project ? <ConfirmSwitch label="Every project, and items of no project" value={filter.everywhere} onChange={everywhere => { void app.workspace.guarded(() => inbox.setFilter({ everywhere })); }} />
          : <Text variant="muted">No project is selected, so this lists every project and items of no project.</Text>}
        <ConfirmSwitch label="Include snoozed items" value={filter.includeSnoozed} onChange={includeSnoozed => { void app.workspace.guarded(() => inbox.setFilter({ includeSnoozed })); }} />
        <Button title="Refresh inbox" onPress={() => inbox.loadList()} />
        {list.readAt === null ? null : <Summary inbox={inbox} list={list} shownAs={shownAs} matching={wanted.size} drawn={drawn.length} />}
        {[...attempts].filter(([id]) => !listed.has(id)).map(([id, attempt]) => <Unresolved key={id} inbox={inbox} attempt={attempt} />)}
        {drawn.map((item, index) => {
          const attempt = attempts.get(item?.item_id);
          return attempt ? <Unresolved key={item.item_id} inbox={inbox} attempt={attempt} /> : <Item key={item?.item_id ?? index} inbox={inbox} item={item} blocked={why !== null} open={openReview(item, reviews.get(item?.item_id))} setReview={review => setReview(item.item_id, review)} />;
        })}
        {list.loading && !list.items.length ? <Loading /> : null}
        {list.readAt !== null && !list.error && !list.items.length && !list.unavailable.length ? <EmptyState text="Nothing waits for you here." /> : null}
        {list.next !== null ? <Button title="More items" disabled={list.loading} onPress={() => inbox.more()} /> : null}
        <InvolvementView inbox={inbox} />
      </OwnerOnly>
    </Screen>
  );
}
