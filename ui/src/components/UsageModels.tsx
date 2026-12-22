import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Download } from 'lucide-react';
import { providerKeys, providersClient, type BillingMode, type UsagePeriod, type UsageSummary } from '../api/providersClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useLanguage, useText, type MessageKey } from '../i18n';
import { whole } from './billingFormat';
import { money } from './money';
import { Badge, Button } from './ui/primitives';

type Say = ReturnType<typeof useText>;
const MODE_WORDS: Record<BillingMode, MessageKey> = { managed: 'models.mode.managed', byok: 'models.mode.byok', local: 'models.mode.local' };

/** What a row cost, by how it was paid: managed runs in credits (or the estimate where the host pays in currency), runs on the person's
 * own key as "0 credits" with the provider's estimated charge muted beside it ("rate unknown" for a model without a list price), and
 * local runs as tokens only with a Local badge. The usage rows carry credits only where they were charged with the run (own-key runs
 * past the included ones); managed runs are charged by billing, so a managed row without credits says it was paid from credits. */
function Cost({ modes, credits, est, rateUnknown, paysIn, t, num, language }: { modes: BillingMode[]; credits: number; est: number | null;
  rateUnknown: boolean; paysIn: UsageSummary['pays_in']; t: Say; num: (value: number) => string; language: string }) {
  if (modes.length === 0) return <span className="usage-muted">—</span>;
  if (modes.every(mode => mode === 'local')) return <span className="usage-cost"><Badge>{t('usageModels.local')}</Badge><span className="usage-muted">{t('usageModels.localNote')}</span></span>;
  const estimate = est === null || rateUnknown ? t('usageModels.rateUnknown') : t('usageModels.estAtProvider', { amount: money(est, 'USD', language) });
  const byok = modes.includes('byok');
  const managed = modes.includes('managed');
  return <span className="usage-cost">
    {managed && paysIn === 'credits' && (credits > 0
      ? <span className="nums">{num(credits)}</span>
      : <span>{t('usageModels.managedCredits')}</span>)}
    {byok && !managed && paysIn === 'credits' && (credits > 0
      ? <span className="nums">{t('usageModels.byokOverage', { n: num(credits) })}</span>
      : <span>{t('usageModels.byokCredits')}</span>)}
    {byok && managed && paysIn === 'credits' && <span>{t('usageModels.byokCredits')}</span>}
    {(byok || (managed && paysIn !== 'credits')) && <span className="usage-muted" title={t('usageModels.estTitle')}><bdi dir="auto">{estimate}</bdi></span>}
  </span>;
}

/** Usage & Billing's provider-aware part: tokens for every mode, the cost each mode really has, the four parts (live agents, the brain
 * and its tests, knowledge embeddings, and the reranker, which the host leaves out when unused), the own-key run allowance when the
 * plan has one, and the CSV. Hidden on a host without the usage summary. */
export function UsageModels({ period }: { period: UsagePeriod }) {
  const t = useText();
  const { language } = useLanguage();
  const num = (value: number) => whole(language, value);   // tokens are large: grouped, in the language's own digits
  const revision = useApiAuthRevision();
  const [exporting, setExporting] = useState(false);
  const [exportFailed, setExportFailed] = useState(false);
  const summary = useQuery({ queryKey: providerKeys.usage(revision, period), retry: false, staleTime: 30_000,
    queryFn: ({ signal }) => providersClient.usage(period, signal) });
  const data = summary.data;
  if (!data) return null;
  const { totals } = data;
  const empty = totals.total_tokens === 0 && totals.rerank_searches === 0 && data.providers.length === 0;
  const included = data.byok_included_runs;
  return <section className="usage-table-card usage-models" aria-labelledby="usage-models-title">
    <div className="usage-table-head">
      <div>
        <h2 id="usage-models-title">{t('usageModels.title')}</h2>
        <p>{t('usageModels.hint')}</p>
      </div>
      <Button variant="quiet" disabled={exporting || empty} aria-busy={exporting || undefined} onClick={async () => {
        setExporting(true); setExportFailed(false);
        try { await providersClient.downloadUsageCsv(period); } catch { setExportFailed(true); } finally { setExporting(false); }
      }}><Download aria-hidden="true" strokeWidth={1.75} />{t('usageModels.export')}</Button>
    </div>
    {exportFailed && <p role="alert" className="usage-models-note usage-models-error">{t('usageModels.exportFailed')}</p>}
    {empty ? <p className="usage-models-note">{t('usageModels.empty')}</p> : <>
      <dl className="usage-models-totals">
        <div><dt>{t('usageModels.tokens')}</dt><dd className="nums">{num(totals.total_tokens)}</dd></div>
        <div><dt>{t('usageModels.in')}</dt><dd className="nums">{num(totals.input_tokens)}</dd></div>
        <div><dt>{t('usageModels.cached')}</dt><dd className="nums">{num(totals.cache_read_tokens)}</dd></div>
        <div><dt>{t('usageModels.cacheWrites')}</dt><dd className="nums">{num(totals.cache_write_tokens ?? 0)}</dd></div>
        <div><dt>{t('usageModels.out')}</dt><dd className="nums">{num(totals.output_tokens)}</dd></div>
        <div><dt>{t('usageModels.cacheHit')}</dt><dd className="nums">{num(totals.cache_hit_pct)}%</dd></div>
        {totals.rerank_searches > 0 && <div><dt>{t('usageModels.searchesLabel')}</dt><dd className="nums">{num(totals.rerank_searches)}</dd></div>}
      </dl>
      {typeof included === 'number' && <div className="usage-models-meter">
        <span className="usage-models-meter-row">
          <span>{t('usageModels.byokMeter')}</span>
          <span className="nums">{t('usageModels.byokMeterValue', { used: num(totals.byok_runs_month), total: num(included) })}</span>
        </span>
        <progress className="attach-progress" value={Math.min(totals.byok_runs_month, included)} max={Math.max(included, 1)}
          aria-label={t('usageModels.byokMeter')} />
      </div>}
      <div className="usage-table-scroll">
        <table className="ui-table">
          <caption className="usage-caption">{t('usageModels.byPart')}</caption>
          <thead><tr>
            <th>{t('usageModels.col.part')}</th><th>{t('usageModels.in')}</th><th>{t('usageModels.cached')}</th>
            <th>{t('usageModels.cacheWrites')}</th><th>{t('usageModels.out')}</th><th>{t(data.pays_in === 'credits' ? 'usageModels.col.costCredits' : 'usageModels.col.cost')}</th>
          </tr></thead>
          <tbody>{data.subsystems.map(part => <tr key={part.category}>
            <td>{t(`usageModels.part.${part.category}` as MessageKey)}{part.category === 'rerank' && part.unit_count > 0
              && <span className="usage-muted"> · {t('usageModels.searches', { n: num(part.unit_count) })}</span>}</td>
            <td className="nums">{num(part.input_tokens)}</td><td className="nums">{num(part.cache_read_tokens)}</td>
            <td className="nums">{num(part.cache_write_tokens ?? 0)}</td><td className="nums">{num(part.output_tokens)}</td>
            <td><Cost modes={part.modes} credits={part.credits_billed} est={part.est_provider_cost_micros} rateUnknown={part.est_provider_cost_micros === null}
              paysIn={data.pays_in} t={t} num={num} language={language} /></td>
          </tr>)}</tbody>
        </table>
      </div>
      {data.providers.length > 0 && <div className="usage-table-scroll">
        <table className="ui-table">
          <caption className="usage-caption">{t('usageModels.byProvider')}</caption>
          <thead><tr>
            <th>{t('usageModels.col.model')}</th><th>{t('usageModels.col.mode')}</th><th>{t('usageModels.in')}</th><th>{t('usageModels.cached')}</th>
            <th>{t('usageModels.cacheWrites')}</th><th>{t('usageModels.out')}</th><th>{t(data.pays_in === 'credits' ? 'usageModels.col.costCredits' : 'usageModels.col.cost')}</th>
          </tr></thead>
          <tbody>{data.providers.map(row => <tr key={`${row.provider_id}|${row.model_id}|${row.billing_mode}`}>
            <td><span className="mono" dir="ltr">{row.model_id}</span></td>
            <td><Badge tone={row.billing_mode === 'byok' ? 'brand' : 'neutral'}>{t(row.billing_mode !== 'byok' && row.billing_mode !== 'local'
              && data.deployment_mode === 'self_hosted' ? 'models.mode.server' : MODE_WORDS[row.billing_mode] ?? 'models.mode.managed')}</Badge></td>
            <td className="nums">{num(row.input_tokens)}</td><td className="nums">{num(row.cache_read_tokens)}</td>
            <td className="nums">{num(row.cache_write_tokens ?? 0)}</td><td className="nums">{num(row.output_tokens)}</td>
            <td><Cost modes={[row.billing_mode]} credits={row.credits_billed} est={row.est_provider_cost_micros} rateUnknown={row.rate_unknown}
              paysIn={data.pays_in} t={t} num={num} language={language} /></td>
          </tr>)}</tbody>
        </table>
      </div>}
    </>}
  </section>;
}
