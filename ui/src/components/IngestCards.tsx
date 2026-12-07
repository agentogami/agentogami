import type { IngestJob } from '../api/knowledgeCardsClient';
import { Badge, Card } from './ui/primitives';
import { useLanguage, useText } from '../i18n';
import { useNumber } from './hostPhrases';
import { money } from './money';
import { useViewMode } from '../store/viewMode';
import { skipColumns, skipReasonKey } from './knowledgeSkipReasons';
import '../chat/bidi.css';

/** One line per distinct sentence (a CSV's missing columns are part of its line); the engine's codes behind it are kept for Advanced. */
function skippedReasons(items: IngestJob['pages_skipped']) {
  const lines = new Map<string, { key: ReturnType<typeof skipReasonKey>; columns: string; codes: Set<string> }>();
  for (const item of items) {
    const code = typeof item.reason === 'string' ? item.reason : '';
    const key = skipReasonKey(code), columns = skipColumns(item);
    const line = lines.get(`${key}\n${columns}`) ?? { key, columns, codes: new Set<string>() };
    line.codes.add(code);
    lines.set(`${key}\n${columns}`, line);
  }
  return [...lines.entries()].map(([id, line]) => ({ id, ...line, codes: [...line.codes] }));
}

const states: ReadonlyArray<IngestJob['state']> = ['selected', 'running', 'complete', 'partial', 'failed', 'unresolved'];
const tone = (state: IngestJob['state']) => state === 'complete' ? 'success' : state === 'failed' || state === 'unresolved' ? 'danger'
  : state === 'partial' ? 'warning' : 'neutral';

/** 05.38 / what each reading of the client's pages or documents did. Every number is the engine's ingest result
 * (pages read, pages skipped with a reason, the cost the gateway settled); the designer's words never appear here, and a
 * reading counts as done only when its state says so. Skipped sources show a fixed reason, never page text. */
export function IngestCards({ jobs }: { jobs: ReadonlyArray<IngestJob> }) {
  const t = useText();
  const num = useNumber();
  const { language } = useLanguage();
  const { advanced } = useViewMode();
  if (jobs.length === 0) return null;
  return <Card aria-label="Knowledge read so far" className="knowledge-card">
    <h3>{t('knowledge.job.title')}</h3>
    <ul>{jobs.map(job => <li key={job.job_id}>
      <Badge mark tone={tone(job.state)}>{states.includes(job.state) ? t(`knowledge.state.${job.state}`) : job.state}</Badge> {t(job.pages_read === 1 ? 'knowledge.job.pages.one' : 'knowledge.job.pages.other', { n: num(job.pages_read) })}
      {job.pages_skipped.length > 0 && <> · {t('knowledge.job.skipped', { n: num(job.pages_skipped.length) })}</>}
      {/* pages sent to the browser service (WaterCrawl), a paid call each, outside the cost below: shown in every view. */}
      {typeof job.cost.rendered_pages === 'number' && job.cost.rendered_pages > 0 && <> · {t('knowledge.job.rendered', { n: num(job.cost.rendered_pages) })}</>}
      {/* U4: what a reading cost (to six decimals) is for the owner and operator (Advanced). */}
      {!advanced ? null : job.cost.usage_complete === true && job.cost.amount !== null ? <> · {t('knowledge.job.cost', { amount: typeof job.cost.amount === 'number'
        ? money(job.cost.amount, String(job.cost.currency ?? ''), language === 'en' ? undefined : language) : String(job.cost.amount) })}</> : <> · {t('knowledge.job.costPending')}</>}
      {/* P70: each skip reason in plain words; the engine's code shows only in Advanced view, beside its sentence. */}
      {job.pages_skipped.length > 0 && <ul aria-label="Why some were skipped" className="knowledge-skips">{skippedReasons(job.pages_skipped).map(item =>
        <li key={item.id} dir="auto" className="bidi-auto">{t(item.key, { columns: item.columns })}
          {advanced && <> <code translate="no" dir="ltr">({item.codes.join(', ')})</code></>}</li>)}</ul>}
    </li>)}</ul>
  </Card>;
}
