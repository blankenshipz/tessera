import type { Ledger } from '../../api/types';
import { list, shown } from '../../core/format';
import { Actions } from '../../ui/Actions';
import { useApp } from '../../ui/AppContext';
import { Button } from '../../ui/Button';
import { Card } from '../../ui/Card';
import { Disclosure } from '../../ui/Disclosure';
import { JsonTree } from '../../ui/JsonTree';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Screen, useLoad } from '../../ui/Screen';
import { Tag } from '../../ui/Tag';
import { Text } from '../../ui/Text';
import { findingIsAcceptable, hasRegisteredVariant } from './model';

export function StudyScreen({ studyId }: { studyId: string }) {
  const { ledger, workspace } = useApp(); const key = `study:${studyId}`; const sheet = workspace.sheet.set; const human = workspace.isHuman();
  useLoad(key, signal => ledger.open(studyId, signal));
  return (
    <Screen loadKey={key}>
      <RecordView store={ledger.ledger} render={value => {
        const { study } = value; const open = study.status === 'open';
        return <>
          <Text variant="title">{shown(study.purpose)}</Text><Tag value={study.status} />
          <RecordFields rows={[['Study', study.id], ['Mode', study.mode], ['Revision', study.revision], ['Protocol', study.protocol]]} />
          <Actions>
            {open ? <><Button command title="Register variant" onPress={() => sheet(ledger.variantForm(value))} />
              <Button command title="Propose finding" onPress={() => sheet(ledger.findingForm(value))} /></> : null}
            <Button command title="Add source" onPress={() => sheet(ledger.sourceForm(value))} />
            {open ? <Button command title="Close study" disabled={hasRegisteredVariant(value)} onPress={() => sheet(ledger.closeForm(value))} /> : null}
            <Button title="Export study ledger" onPress={() => ledger.exportStudy(studyId)} />
          </Actions>
          <Text variant="title">{`Variants (${value.variants.length})`}</Text>
          {value.variants.map((item: Ledger) => <Card key={item.id}>
            <Text variant="heading">{item.name}</Text><Tag value={item.status} />
            <RecordFields rows={[['Variant', item.id], ['Revision', item.revision], ['Method digest', item.method_digest], ['Input digest', item.input_digest], ['Replication', item.replication_label],
              ['Reason', item.reason], ['Outcome', item.outcome], ['Provenance', item.provenance]]} />
            {open && item.status === 'registered' ? <Button command title="Record outcome" onPress={() => sheet(ledger.outcomeForm(value, item))} /> : null}
          </Card>)}
          <Text variant="title">{`Sources (${value.sources.length})`}</Text>
          {value.sources.map((item: Ledger) => <Card key={item.id}>
            <Text variant="heading">{item.uri}</Text><Tag value={item.superseded_at ? `${item.verdict} · superseded` : item.verdict} />
            <Text selectable>{shown(item.quoted_passage)}</Text>
            <RecordFields rows={[['Source', item.id], ['Revision', item.revision], ['Locator', item.locator], ['Content digest', item.content_digest], ['Assessment reason', item.assessment_reason]]} />
            {item.superseded_at ? null : <Actions>
              {human ? <Button command title="Assess source" onPress={() => sheet(ledger.assessForm(value, item))} /> : null}
              <Button command title="Correct source" onPress={() => sheet(ledger.correctForm(value, item))} />
            </Actions>}
          </Card>)}
          <Text variant="title">{`Findings (${value.findings.length})`}</Text>
          {value.findings.map((item: Ledger) => <Card key={item.id}>
            <Text>{item.statement}</Text><Tag value={item.status} />
            <RecordFields rows={[['Finding', item.id], ['Revision', item.revision], ['Sources', list(item.source_ids)], ['Variants', list(item.variant_ids)]]} />
            {['candidate', 'needs_review'].includes(item.status) && !findingIsAcceptable(value, item) ? <Text variant="muted">Acceptance needs currently supported cited sources. Confirmatory studies must also be closed and fully accounted for.</Text> : null}
            {human ? <Actions>
              {['candidate', 'needs_review'].includes(item.status) ? <Button command title={item.status === 'needs_review' ? 'Review reaffirmation' : 'Review acceptance'} disabled={!findingIsAcceptable(value, item)}
                onPress={() => sheet(ledger.acceptForm(value, item))} /> : null}
              {['candidate', 'accepted', 'needs_review'].includes(item.status) ? <><Button command title="Revise finding" onPress={() => sheet(ledger.reviseForm(value, item))} />
                <Button command title="Retract finding" onPress={() => sheet(ledger.retractForm(value, item))} /></> : null}
            </Actions> : null}
          </Card>)}
          <Text variant="title">Program review</Text>
          <RecordView store={ledger.program} render={program => <>
            <RecordFields rows={[['Evidence basis', program.basis_digest], ['Reviews', program.reviews.length]]} />
            {human ? <Button command title="Author program review" onPress={() => sheet(ledger.programForm(program))} /> : null}
            <Disclosure title="Review history"><JsonTree value={program.reviews} /></Disclosure>
          </>} />
          <Disclosure title={`Corrections (${value.corrections.length})`}><JsonTree value={value.corrections} /></Disclosure>
          <Disclosure title={`Events (${value.events.length})`}><JsonTree value={value.events} /></Disclosure>
        </>;
      }} />
    </Screen>
  );
}
