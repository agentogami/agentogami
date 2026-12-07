import { useQuery } from '@tanstack/react-query';
import { ApiFixError, retryTransportOnce } from '../api/client';
import { readBlueprint } from '../api/blueprintClient';
import { readSampleWorld } from '../api/improvementClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { Badge, Button, Card } from './ui/primitives';
import { useText } from '../i18n';
import './SpecReviewCard.css';
import '../chat/bidi.css';

/** 05.25: "Try on sample data", before any real connection exists. It shows the made-up shop the trial will use, in the
 * platform's own words, and asks the designer to run the built agent on it: the designer stages exactly this world for the
 * client's approval and tests the agent on it. Nothing here touches a real system or starts a run by itself.
 * The drafted request is the message `try.sample.request` (English and Persian); the person reads it and presses Send. */
export function TrySampleData({ workspaceId, onAsk }: { workspaceId: string; onAsk: (text: string) => void }) {
  const t = useText();
  const revision = useApiAuthRevision();
  const query = useQuery({ queryKey: ['sample-world', revision, workspaceId], retry: false,
    queryFn: ({ signal }) => readSampleWorld(workspaceId, signal) });
  // M-low (e2e lane B): the made-up shop is for an agent that is meant to use data and has no verified connection yet (05.25).
  // An FAQ agent has no connection need, so it must not be shown an orders table. The blueprint's Connections tile, the
  // same engine record the Design tab reads (same cache key), says whether a connection was asked for. Until it is known,
  // or when it cannot be read, nothing is drawn.
  const blueprint = useQuery({ queryKey: ['blueprint', revision, workspaceId], retry: retryTransportOnce,
    queryFn: ({ signal }) => readBlueprint(workspaceId, signal) });
  const connections = blueprint.data?.tiles.find(tile => tile.key === 'connections')?.state;
  if (connections !== 'drafted' && connections !== 'needs_you') return null;
  if (query.isError && query.error instanceof ApiFixError && [403, 404].includes(query.error.status)) return null;
  if (query.isError) return <Card className="spec-review" aria-label="Try on sample data">
    <p role="alert">{t('try.sample.unreadable')}</p><Button onClick={() => void query.refetch()}>{t('try.sample.retry')}</Button></Card>;
  const world = query.data;
  if (!world) return null;
  return <Card className="spec-review" aria-label="Try on sample data">
    <h3>{t('try.sample.title')}</h3>
    <p>{t('try.sample.intro')}</p>
    {world.tables.map(table => <div key={table.name} className="spec-review-table-wrap"><table aria-label={`Sample ${table.name}`}>
      <caption><span dir="auto" className="bidi-auto">{table.name}</span> <Badge>{t('try.sample.madeUp')}</Badge></caption>
      <thead><tr>{table.columns.map(column => <th key={column} dir="auto" className="bidi-auto">{column}</th>)}</tr></thead>
      <tbody>{table.rows.map((row, index) => <tr key={index}>{table.columns.map(column =>
        <td key={column} dir="auto" className="bidi-auto"><span className="spec-review-label" aria-hidden="true">{column}</span>{String(row[column] ?? '')}</td>)}</tr>)}</tbody></table></div>)}
    {!world.built && <p role="status">{t('try.sample.buildFirst')}</p>}
    <div className="spec-review-actions"><Button disabled={!world.built} onClick={() => onAsk(t('try.sample.request'))}>
      {t('try.sample.title')}</Button></div>
  </Card>;
}
