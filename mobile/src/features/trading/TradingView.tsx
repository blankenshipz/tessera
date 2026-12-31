import { useStore } from '../../core/store';
import { useApp } from '../../ui/AppContext';
import { JsonTree } from '../../ui/JsonTree';
import { RecordView } from '../../ui/PagedList';

/** The shared result area. It shows a record, or why there is none, only where it was asked for. */
export function TradingView({ prefixes }: { prefixes: string[] }) {
  const { trading } = useApp(); const asked = useStore(trading.asked);
  if (asked === null || !prefixes.some(prefix => asked.startsWith(prefix))) return null;
  return <RecordView onDemand store={trading.view} render={view => <JsonTree value={view.data} />} />;
}
