import { useState, type ReactNode } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { overviewClient, type AdminOverview as Overview, type OverviewDays, type OverviewDay, type OverviewPart, type Spread, type SpendToday } from '../api/overviewClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useLanguage, useText, type MessageKey } from '../i18n';
import { compact, count, money, percent, seconds, shortDay } from '../components/adminFormat';
import { CapacityBanner, SpendBanner } from '../components/SpendTodayBanner';
import { Badge, Button, ErrorState, Loader, SegmentedControl } from '../components/ui/primitives';
import './AdminOverview.css';

// The operator's Overview (`/admin/overview`): one read-only answer about how the platform runs, refreshed by the server every minute
// (hosts/admin_overview.py). Sections: Now, Spend (stacked bars per day, with the same numbers as a table under it for a screen reader),
// Where it went, Models, Accounts, Runs that did not finish. A number the server cannot give is a dash, never a zero it did not measure.

const SERIES = 4;   // models drawn in their own colour; the rest of a day's spend is "Other"
const partKey = (category: OverviewPart['category']) => `admin.ov.part.${category}` as MessageKey;
const limitKey = (code: string) => `admin.ov.limit.${code}` as MessageKey;
const LIMITS = ['budget', 'model_requests', 'tool_calls', 'active_time', 'deadline', 'depth', 'context', 'denials', 'no_progress'];
// The fixed reasons a failed run's event may carry (kernel/events/registry.py, RUN_FAILURE_REASONS) and the unanswered-call end.
// The server's closed list of failure reasons (`admin_overview.FAILURE_REASONS`); any other recorded name is "another reason".
const FAILURES = ['provider_auth', 'provider_policy', 'provider_unavailable', 'provider_error', 'byok_key_unavailable',
  'model_settings_refused', 'pending_calls', 'secret_unavailable', 'model_answer_unusable', 'volatile_state_failed', 'guard_refused',
  'context_too_long', 'settings_refused'];
const failureKey = (code: string) => `admin.ov.failure.${code}` as MessageKey;

export function AdminOverview({ approvals }: { approvals: number }) {
  const revision = useApiAuthRevision();
  const t = useText();
  const [days, setDays] = useState<OverviewDays>(7);
  const overview = useQuery({ queryKey: ['admin-overview', revision, days], queryFn: ({ signal }) => overviewClient.read(days, signal),
    retry: false, refetchOnWindowFocus: false, refetchInterval: 60_000 });
  return <div className="ov">
    <div className="ov-toolbar"><SegmentedControl label={t('admin.ov.window')} value={String(days)} onChange={value => setDays(value === '30' ? 30 : 7)}
      options={[{ value: '7', label: t('admin.ov.days.7') }, { value: '30', label: t('admin.ov.days.30') }]} /></div>
    {overview.isLoading && <Loader label={t('admin.ov.loading')} />}
    {(overview.isError || (!overview.isLoading && !overview.data)) && <ErrorState title={t('admin.ov.errorTitle')} description={t('admin.ov.errorBody')}>
      <Button onClick={() => void overview.refetch()}>{t('admin.ov.retry')}</Button></ErrorState>}
    {overview.data && <Body data={overview.data} approvals={approvals} />}
  </div>;
}

function Body({ data, approvals }: { data: Overview; approvals: number }) {
  const t = useText();
  return <>
    <SpendBanner today={data.now.spend_today} />
    {data.now.live_capacity && <CapacityBanner capacity={data.now.live_capacity} />}
    <Now data={data} approvals={approvals} />
    {data.now.keys_missing !== null && data.now.keys_missing > 0 && <p className="ov-banner" role="status">
      {t('admin.ov.keysBanner')} <Link to="/admin/models">{t('admin.ov.keysOpen')}</Link></p>}
    <Spend data={data} />
    <Parts parts={data.parts} />
    <Models data={data} />
    <Accounts data={data} />
    <Unfinished data={data} />
  </>;
}

function Fact({ label, children }: { label: string; children: ReactNode }) {
  return <div><dt>{label}</dt><dd>{children}</dd></div>;
}

function Now({ data, approvals }: { data: Overview; approvals: number }) {
  const t = useText();
  const { language } = useLanguage();
  const now = data.now;
  const room = now.capacity ? now.capacity.slots : null;   // how many agents the deployer can serve in all: the smaller of its ports and subnet blocks
  const onOff = (on: boolean) => <Badge>{t(on ? 'admin.system.on' : 'admin.system.off')}</Badge>;
  return <section className="ov-card ov-now" aria-label={t('admin.ov.now')}>
    <h2>{t('admin.ov.now')}</h2>
    <dl>
      <Fact label={t('admin.ov.app')}><Badge tone={now.healthy ? 'success' : 'danger'} mark>{t(now.healthy ? 'admin.system.healthy' : 'admin.system.unhealthy')}</Badge></Fact>
      <Fact label={t('admin.ov.deployer')}>{now.deployer === 'none' ? <span className="ui-secondary">{t('admin.ov.deployer.none')}</span>
        : <Badge tone={now.deployer === 'up' ? 'success' : 'danger'} mark>{t(now.deployer === 'up' ? 'admin.ov.deployer.up' : 'admin.ov.deployer.down')}</Badge>}</Fact>
      <Fact label={t('admin.system.version')}><span dir="ltr" className="ov-mono">{now.version}</span></Fact>
      <Fact label={t('admin.system.contracts')}><span dir="ltr" className="ov-mono">{now.contracts_version}</span></Fact>
      {now.live_agents !== null && <Fact label={t('admin.ov.liveAgents')}><span className="nums">{room === null
        ? count(language, now.live_agents) : t('admin.ov.liveOf', { live: now.live_agents, room })}</span></Fact>}
      <Fact label={t('admin.ov.runsNow')}><span className="nums">{count(language, now.runs_in_flight)}</span></Fact>
      <Fact label={t('admin.ov.failed24')}><span className="nums">{count(language, now.failed_24h)}</span></Fact>
      {now.keys_missing !== null && <Fact label={t('admin.ov.keysMissing')}><span className="nums">{count(language, now.keys_missing)}</span></Fact>}
      <Fact label={t('admin.system.google')}>{onOff(now.google_signin)}</Fact>
      <Fact label={t('admin.system.web')}>{onOff(now.web_search)}</Fact>
      <Fact label={t('admin.system.embeddings')}>{onOff(now.knowledge_embeddings)}</Fact>
    </dl>
    <SpendedToday today={now.spend_today} currency={now.spend_today.currency} />
    <p className="ui-secondary">{t('admin.overview.approvals', { count: approvals })}</p>
  </section>;
}

/** "Spent today: $X of $Y platform daily limit" with a plain bar: the brake's own figure (settled plus held), read on every request. */
function SpendedToday({ today, currency }: { today: SpendToday; currency: string | null }) {
  const t = useText();
  const { language } = useLanguage();
  const spent = money(language, today.spent, currency);
  return <div className="ov-today" data-state={today.state}>
    <span className="ov-today-label">{t('admin.ov.today')}</span>
    {today.limit === null ? <span className="ov-today-line">{t('admin.ov.today.off', { spent })}</span> : <>
      <span className="ov-today-line"><span className="nums">{t('admin.ov.today.of', { spent, limit: money(language, today.limit, currency) })}</span>
        {' '}<span className="ui-secondary nums">({percent(language, (today.percent ?? 0) / 100)})</span></span>
      <progress className="ov-meter" value={Math.min(today.percent ?? 0, 100)} max={100} aria-label={t('admin.ov.today.meter')} /></>}
  </div>;
}

// ---- spend ---------------------------------------------------------------------------------------------------------------------

type Series = { key: string; model: string | null; other: boolean };

/** The models that get a colour: the biggest spenders of the whole window; everything else is "Other". */
function seriesOf(daily: OverviewDay[]): Series[] {
  const totals = new Map<string | null, number>();
  for (const day of daily) for (const item of day.by_model) totals.set(item.model, (totals.get(item.model) ?? 0) + item.cost);
  const ranked = [...totals.entries()].sort((a, b) => b[1] - a[1] || String(a[0]).localeCompare(String(b[0])));
  const named = ranked.slice(0, SERIES).map(([model]) => ({ key: model ?? '\u0000none', model, other: false }));
  return ranked.length > SERIES ? [...named, { key: '\u0000other', model: null, other: true }] : named;
}

function amountsOf(day: OverviewDay, series: Series[]): number[] {
  const named = new Set(series.filter(item => !item.other).map(item => item.model));
  return series.map(item => item.other
    ? day.by_model.filter(entry => !named.has(entry.model)).reduce((sum, entry) => sum + entry.cost, 0)
    : day.by_model.find(entry => entry.model === item.model)?.cost ?? 0);
}

function Spend({ data }: { data: Overview }) {
  const t = useText();
  const { language } = useLanguage();
  const spend = data.spend;
  const series = seriesOf(spend.daily);
  const label = (item: Series) => item.other ? t('admin.ov.spend.other') : item.model ?? t('admin.ov.spend.unnamed');
  const rows = spend.daily.map(day => ({ day, amounts: amountsOf(day, series) }));
  const top = Math.max(...spend.daily.map(day => day.cost), 0);
  const W = 100 * rows.length, H = 100, slot = W / Math.max(rows.length, 1), bar = slot * 0.62;
  const title = spend.cache_read_share === null
    ? t('admin.ov.spend.total', { total: money(language, spend.total, spend.currency), days: data.window.days })
    : t('admin.ov.spend.totalCache', { total: money(language, spend.total, spend.currency), days: data.window.days, share: percent(language, spend.cache_read_share) });
  return <section className="ov-card" aria-label={t('admin.ov.spend')}>
    <h2>{t('admin.ov.spend')}</h2>
    <p className="ov-lead">{title}</p>
    {spend.total === 0 ? <p className="ui-secondary">{t('admin.ov.spend.none')}</p> : <>
      <svg className="ov-chart" viewBox={`0 0 ${W} ${H}`} preserveAspectRatio="none" role="img" aria-label={t('admin.ov.spend.chart')}>
        {[0, 0.5, 1].map(line => <line key={line} className="ov-grid" x1="0" x2={W} y1={H - line * (H - 4)} y2={H - line * (H - 4)} vectorEffect="non-scaling-stroke" />)}
        {rows.map(({ day, amounts }, index) => {
          let floor = H;
          return <g key={day.day}>{amounts.map((amount, position) => {
            if (!amount || !top) return null;
            const height = (amount / top) * (H - 4);
            floor -= height;
            return <rect key={series[position].key} className={`ov-s${position + 1}`} x={index * slot + (slot - bar) / 2} y={floor} width={bar} height={height} />;
          })}</g>;
        })}
      </svg>
      <div className="ov-axis" aria-hidden="true"><span>{shortDay(language, spend.daily[0].day)}</span>
        <span>{shortDay(language, spend.daily[spend.daily.length - 1].day)}</span></div>
      <ul className="ov-legend">{series.map((item, position) => <li key={item.key}><span className={`ov-swatch ov-s${position + 1}`} aria-hidden="true" />
        {item.model && !item.other ? <span dir="ltr" className="ov-mono">{label(item)}</span> : label(item)}</li>)}</ul>
      <div className="ov-sr"><table><caption>{t('admin.ov.spend.table')}</caption>
        <thead><tr><th scope="col">{t('admin.ov.spend.day')}</th>{series.map(item => <th scope="col" key={item.key}>{label(item)}</th>)}
          <th scope="col">{t('admin.ov.spend.dayTotal')}</th></tr></thead>
        <tbody>{rows.map(({ day, amounts }) => <tr key={day.day}><th scope="row">{shortDay(language, day.day)}</th>
          {amounts.map((amount, position) => <td key={series[position].key}>{money(language, amount, spend.currency)}</td>)}
          <td>{money(language, day.cost, spend.currency)}</td></tr>)}</tbody></table></div>
    </>}
    {spend.other_currencies.length > 0 && <p className="ui-secondary">{t('admin.ov.spend.others', { codes: spend.other_currencies.join(', ') })}</p>}
  </section>;
}

// ---- tables --------------------------------------------------------------------------------------------------------------------

function Parts({ parts }: { parts: OverviewPart[] }) {
  const t = useText();
  const { language } = useLanguage();
  if (!parts.length) return null;
  return <section aria-label={t('admin.ov.parts')}><h2>{t('admin.ov.parts')}</h2>
    <div className="ui-table-wrap"><table className="ui-table ov-table ov-parts" aria-label={t('admin.ov.parts')}>
      <thead><tr><th scope="col">{t('admin.ov.parts.col.part')}</th><th scope="col" className="ov-num">{t('admin.ov.parts.col.attempts')}</th>
        <th scope="col" className="ov-num">{t('admin.ov.parts.col.tokens')}</th></tr></thead>
      <tbody>{parts.map(part => <tr key={part.category}><th scope="row" data-label={t('admin.ov.parts.col.part')}>{t(partKey(part.category))}</th>
        <td className="ov-num" data-label={t('admin.ov.parts.col.attempts')}>{count(language, part.attempts)}</td>
        <td className="ov-num" data-label={t('admin.ov.parts.col.tokens')}>{compact(language, part.tokens)}</td></tr>)}</tbody></table></div></section>;
}

function Models({ data }: { data: Overview }) {
  const t = useText();
  const { language } = useLanguage();
  if (!data.models.length) return null;
  const share = (part: number, whole: number) => whole ? percent(language, part / whole) : '—';
  const pair = (spread: Spread) => spread.p50 === null || spread.p95 === null ? '—'
    : `${seconds(language, spread.p50)} / ${seconds(language, spread.p95)}`;
  return <section aria-label={t('admin.ov.models')}><h2>{t('admin.ov.models')}</h2>
    <div className="ui-table-wrap"><table className="ui-table ov-table ov-models" aria-label={t('admin.ov.models')}>
      <thead><tr><th scope="col">{t('admin.ov.models.col.model')}</th>
        {(['calls', 'failed', 'fallback', 'firstWord', 'total'] as const).map(column => <th scope="col" key={column} className="ov-num">{t(`admin.ov.models.col.${column}`)}</th>)}</tr></thead>
      <tbody>{data.models.map(row => <tr key={row.model}>
        <th scope="row" data-label={t('admin.ov.models.col.model')}><span dir="ltr" className="ov-mono">{row.model}</span></th>
        <td className="ov-num" data-label={t('admin.ov.models.col.calls')}>{count(language, row.calls)}</td>
        <td className="ov-num" data-label={t('admin.ov.models.col.failed')}>{share(row.failed, row.calls)}</td>
        <td className="ov-num" data-label={t('admin.ov.models.col.fallback')}>{row.fallback ? share(row.fallback, row.calls) : '—'}</td>
        <td className="ov-num" data-label={t('admin.ov.models.col.firstWord')}><span dir="ltr">{pair(row.first_word_ms)}</span></td>
        <td className="ov-num" data-label={t('admin.ov.models.col.total')}><span dir="ltr">{pair(row.total_ms)}</span></td></tr>)}</tbody></table></div>
    <p className="ui-secondary">{t('admin.ov.models.note')}</p></section>;
}

function Accounts({ data }: { data: Overview }) {
  const t = useText();
  const { language } = useLanguage();
  const accounts = data.accounts;
  return <section aria-label={t('admin.ov.accounts')}><h2>{t('admin.ov.accounts')}</h2>
    <dl className="ov-facts">
      <Fact label={t('admin.ov.accounts.new')}><span className="nums">{count(language, accounts.new)}</span>
        {accounts.new > 0 && <span className="ui-secondary"> {t('admin.ov.accounts.open', { count: accounts.open_signup })}</span>}</Fact>
      <Fact label={t('admin.ov.accounts.active')}><span className="nums">{count(language, accounts.active)}</span></Fact>
      <Fact label={t('admin.ov.accounts.near')}><span className="nums">{count(language, accounts.near_cap)}</span></Fact>
      <Fact label={t('admin.ov.accounts.unpaid')}><span className="nums">{t('admin.ov.accounts.unpaidValue', {
        active: count(language, accounts.unpaid.active), spent: money(language, accounts.unpaid.spent, data.spend.currency) })}</span>
        {' '}<Link to="/admin/people">{t('admin.ov.accounts.people')}</Link></Fact>
      <Fact label={t('admin.ov.accounts.stopped')}><span className="nums">{count(language, accounts.stopped)}</span>
        {' '}<Link to="/admin/budgets">{t('admin.ov.accounts.limits')}</Link></Fact>
    </dl>
    {accounts.top.length > 0 && <>
      <h3>{t('admin.ov.accounts.top')}</h3>
      <div className="ui-table-wrap"><table className="ui-table ov-table ov-top" aria-label={t('admin.ov.accounts.top')}>
        <thead><tr><th scope="col">{t('admin.ov.accounts.col.account')}</th><th scope="col" className="ov-num">{t('admin.ov.accounts.col.spend')}</th></tr></thead>
        <tbody>{accounts.top.map(row => <tr key={row.account}>
          <th scope="row" data-label={t('admin.ov.accounts.col.account')}><span dir="ltr" className="ov-mono">{row.account}</span></th>
          <td className="ov-num" data-label={t('admin.ov.accounts.col.spend')}>{money(language, row.spend, data.spend.currency)}</td></tr>)}</tbody></table></div></>}
  </section>;
}

function Unfinished({ data }: { data: Overview }) {
  const t = useText();
  const { language } = useLanguage();
  const runs = data.runs;
  const named = (code: string) => (LIMITS.includes(code) ? t(limitKey(code)) : t('admin.ov.limit.unknown'));
  const list = (by: Record<string, number>) => Object.entries(by).map(([code, n]) => `${named(code)} ${count(language, n)}`).join(' · ');
  // A failure's reason: a code of the closed list in words; anything else is "another reason", with the recorded name small beside it
  // (to search the log by) when there is one.
  const failures = Object.entries(runs.failed_by_reason).map(([code, n]) => <span key={code} className="ov-reason">
    {FAILURES.includes(code) ? t(failureKey(code)) : <>{t('admin.ov.failure.other')}{code !== 'unknown'
      && <> <small dir="ltr" className="ov-mono">{code}</small></>}</>} {count(language, n)}</span>);
  const heading = t('admin.ov.runs', { days: data.window.days });
  return <section aria-label={heading}><h2>{heading}</h2>
    <dl className="ov-facts">
      <Fact label={t('admin.ov.runs.started')}><span className="nums">{count(language, runs.total)}</span></Fact>
      <Fact label={t('admin.ov.runs.failed')}><span className="nums">{count(language, runs.failed)}</span>
        {runs.failed > 0 && failures.length > 0 && <span className="ui-secondary ov-reasons"> ({failures.reduce<ReactNode[]>((all, item, index) =>
          index ? [...all, ' · ', item] : [item], [])})</span>}</Fact>
      <Fact label={t('admin.ov.runs.limited')}><span className="nums">{count(language, runs.limited)}</span>
        {runs.limited > 0 && <span className="ui-secondary"> ({list(runs.limited_by_reason)})</span>}</Fact>
    </dl>
    {runs.total === 0 && <p className="ui-secondary">{t('admin.ov.runs.none')}</p>}
  </section>;
}
