import type { ResultsDigest } from '../../api/types';
import { cents } from '../../core/format';
import { DataTable } from '../../ui/DataTable';
import { RecordFields } from '../../ui/RecordFields';
import { DIGEST_HEADERS, digestRows } from './model';

export function DigestView({ digest }: { digest: ResultsDigest }) {
  return <>
    <RecordFields rows={[['Status', digest.status], ['Total cost', cents(digest.total_cost_cents)], ['Held', cents(digest.held_cents)],
      ['Failure origin', digest.failure_origin], ['Source', digest.source], ['Receipt digest', digest.receipt_digest]]} />
    <DataTable caption="Results by stage" headers={DIGEST_HEADERS} rows={digestRows(digest)} />
  </>;
}
