import { useStore } from '../../core/store';
import { useApp } from '../../ui/AppContext';
import { JsonTree } from '../../ui/JsonTree';
import { RecordView } from '../../ui/PagedList';

/** The shared result area. It shows a record only on the screen that asked for it. */
export function TradingView({ prefix }: { prefix: string }) {
  const { trading } = useApp(); const { value } = useStore(trading.view);
  if (value && !value.key.startsWith(prefix)) return null;
  return <RecordView onDemand store={trading.view} render={view => <JsonTree value={view.data} />} />;
}
