import { useQuery } from '@tanstack/react-query';
import { BookOpen } from 'lucide-react';
import { useText, type MessageKey } from '../../i18n';
import { EmptyState, ErrorState } from '../../components/ui/primitives';
import { consoleApi } from '../api';
import { Fact, Figure, Nothing, PageHeader, Panel, RangePicker, Skeleton, useFormat, useRange } from '../parts';

const knowledgeDays = { day: 1, week: 7, month: 30 } as const;

export function KnowledgeScreen() {
  const t = useText();
  const f = useFormat();
  const [range, setRange] = useRange();
  const days = knowledgeDays[range];
  const knowledge = useQuery({ queryKey: ['knowledge', days], queryFn: () => consoleApi.knowledge(days), refetchInterval: 60_000 });
  const data = knowledge.data;
  const sources = data?.indexes.reduce((sum, index) => sum + index.sources, 0) ?? 0;
  const chunks = data?.indexes.reduce((sum, index) => sum + index.chunks, 0) ?? 0;
  const most = Math.max(...(data?.most_cited.map(row => row.citations) ?? [1]), 1);
  return <>
    <PageHeader title={t('owner.nav.knowledge')} subtitle={t('owner.knowledge.subtitle')}><RangePicker value={range} onChange={setRange} /></PageHeader>
    {knowledge.isError && <ErrorState title={t('owner.error.title')} description={t('owner.error.body')} />}
    {knowledge.isPending && <Skeleton rows={4} />}
    {data && data.indexes.length === 0 && <EmptyState icon={BookOpen} title={t('owner.knowledge.none')} description={t('owner.knowledge.noneBody')} />}
    {data && data.indexes.length > 0 && <div className="oc-stack">
      <div className="oc-two">
        <Panel title={t('owner.knowledge.title')} aside={<span className="oc-panel-note">{t('owner.knowledge.sourcesCount', { count: f.number(sources) })}</span>}>
          <Figure value={f.number(chunks)} note={t(chunks === 1 ? 'owner.knowledge.passages.one' : 'owner.knowledge.passages', { count: chunks })} />
          <div className="oc-facts">
            {data.embedding_model && <Fact label={t('owner.knowledge.model')} value={<span className="oc-mono">{data.embedding_model}</span>} />}
            {data.indexes.map(index => <Fact key={index.name} label={<span className="oc-mono">{index.name}</span>}
              value={t('owner.knowledge.loaded', { when: f.when(index.last_loaded_at) })} />)}
          </div>
        </Panel>
        <Panel title={t(`owner.knowledge.cited.${range}` as MessageKey)}>
          {data.most_cited.length === 0 ? <Nothing>{t('owner.knowledge.noCitations')}</Nothing> : <ol className="oc-ranked">{data.most_cited.map(row => <li key={row.source_id}>
            <div className="oc-flow-line"><span dir="auto">{row.source ?? row.source_id}</span><span className="oc-num">{f.number(row.citations)}</span></div>
            <svg viewBox="0 0 100 4" preserveAspectRatio="none" className="oc-flow-bar" aria-hidden="true"><rect x="0" y="0" width="100" height="4" rx="2" className="oc-meter-track" />
              <rect x="0" y="0" width={(row.citations / most) * 100} height="4" rx="2" className="oc-meter-fill oc-meter-fill--primary" /></svg>
          </li>)}</ol>}
        </Panel>
      </div>
      <Panel title={t('owner.knowledge.sources')}>
        <div className="oc-table-wrap"><table className="oc-table">
          <thead><tr><th scope="col">{t('owner.knowledge.source')}</th><th scope="col">{t('owner.knowledge.kind')}</th>
            <th scope="col" className="oc-end">{t('owner.knowledge.passagesCol')}</th><th scope="col">{t('owner.knowledge.fetched')}</th></tr></thead>
          <tbody>{data.sources.map(row => <tr key={`${row.index}-${row.source_id}`}>
            <td><span dir="auto" className="oc-break">{row.source}</span></td>
            <td>{t(`owner.knowledge.kind.${row.kind}` as MessageKey)}</td>
            <td className="oc-end oc-num">{f.number(row.chunks)}</td><td>{f.when(row.fetched_at)}</td>
          </tr>)}</tbody></table></div>
        {data.sources_truncated && <p className="oc-note">{t('owner.knowledge.truncated')}</p>}
      </Panel>
    </div>}
  </>;
}
