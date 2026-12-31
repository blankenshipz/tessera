import type { ReactNode } from 'react';
import type { Open } from '../../api/types';
import { isRecord, shown } from '../../core/format';
import type { Store } from '../../core/store';
import type { RecordState } from '../../sync/resource';
import { Actions } from '../../ui/Actions';
import { Button } from '../../ui/Button';
import { DataTable } from '../../ui/DataTable';
import { Disclosure } from '../../ui/Disclosure';
import { JsonTree } from '../../ui/JsonTree';
import { RecordView } from '../../ui/PagedList';
import { RecordFields } from '../../ui/RecordFields';
import { Text } from '../../ui/Text';
import type { SurfaceView } from './controller';
import { flatFields, pageView, records, studyProblem, tableOf } from './model';

export function RowsTable({ caption, rows, empty }: { caption: string; rows: Open[]; empty: string }) {
  if (!rows.length) return <Text variant="muted">{empty}</Text>;
  return <DataTable caption={caption} {...tableOf(rows)} />;
}

function Pager({ label, page, go }: { label: string; page: unknown; go: (offset: number) => unknown }) {
  const view = pageView(page);
  if (!view) return null;
  return <>
    <Text variant="muted">{view.text}</Text>
    {view.previous !== null || view.next !== null ? <Actions>
      <Button title={`Previous page: ${label}`} disabled={view.previous === null} onPress={() => go(view.previous!)} />
      <Button title={`Next page: ${label}`} disabled={view.next === null} onPress={() => go(view.next!)} />
    </Actions> : null}
  </>;
}

/** One preview or inspection answer: its note, report, rows and pages. An answer without a
 * result says why. `report` replaces the plain list of report fields. */
export function StudyView({ store, label, go, report, children }: {
  store: Store<RecordState<SurfaceView>>; label: string; go: (offset: number, of: string) => unknown;
  report?: (value: Open) => ReactNode; children?: ((value: Open) => ReactNode) | undefined;
}) {
  return (
    <RecordView onDemand store={store} render={({ of, data }) => {
      const problem = studyProblem(data);
      if (problem) return <Text>{problem}</Text>;
      return <>
        {data.note ? <Text variant="muted">{shown(data.note)}</Text> : null}
        {isRecord(data.report) ? report ? report(data.report) : <RecordFields rows={flatFields(data.report)} /> : null}
        <RowsTable caption={label} rows={records(data.items)} empty="Nothing is recorded on this page." />
        {children?.(data)}
        <Pager label={label} page={data.page} go={offset => go(offset, of)} />
        <Disclosure title={`Complete record: ${label}`}><JsonTree value={data} /></Disclosure>
      </>;
    }} />
  );
}
