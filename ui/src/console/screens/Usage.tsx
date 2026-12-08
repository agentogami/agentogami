import { useState } from 'react';
import { Link } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { Download } from 'lucide-react';
import { useText, type MessageKey } from '../../i18n';
import { ErrorState } from '../../components/ui/primitives';
import { consoleApi, type Usage } from '../api';
import { BarChart, ShareBar, StackedBars } from '../charts';
import { zone } from '../format';
import { Fact, Figure, Nothing, PageHeader, Panel, RangePicker, Rich, Skeleton, channelKey, ranges, useCount, useFormat, useRange } from '../parts';
import { roleLabel } from './Overview';

const usageDays = { week: 7, month: 30 } as const;  // a day has one bar: the usage screen starts at a week

function Lead({ data }: { data: Usage }) {
  const t = useText();
  const f = useFormat();
  const count = useCount();
  const total = data.daily.reduce((sum, day) => sum + day.cost, 0);
  const calls = data.daily.reduce((sum, day) => sum + day.model_calls, 0);
  const forecast = <strong>{f.money(data.month.forecast, data.currency)}</strong>;
  return <p className="oc-lead">
    <Rich text={t('owner.usage.lead', { days: f.number(data.window.days) })} parts={{
      total: <strong>{f.money(total, data.currency)}</strong>, calls: count('owner.usage.callCount', calls) }} />
    {data.cache_savings > 0 && <>{' '}<Rich text={t('owner.usage.saved')} parts={{ saved: <strong>{f.money(data.cache_savings, data.currency)}</strong> }} /></>}
    {' '}{data.month.budget !== null
      ? <Rich text={t('owner.usage.forecastBudget')} parts={{ forecast, budget: f.money(data.month.budget, data.currency) }} />
      : <Rich text={t('owner.usage.forecast')} parts={{ forecast }} />}
  </p>;
}

function Tokens({ data }: { data: Usage }) {
  const t = useText();
  const f = useFormat();
  const labels = data.daily.map(day => f.day(day.day));
  const sum = (key: 'input' | 'cache_read' | 'cache_write' | 'output') => data.daily.reduce((total, day) => total + day.tokens[key], 0);
  const totals = { cache_read: sum('cache_read'), input: sum('input'), cache_write: sum('cache_write'), output: sum('output') };
  const all = Object.values(totals).reduce((a, b) => a + b, 0);
  const inputs = totals.cache_read + totals.input + totals.cache_write;
  return <Panel title={inputs ? t('owner.usage.tokensTitle', { share: f.percent(totals.cache_read / inputs) }) : t('owner.usage.tokens')}>
    <ShareBar label={t('owner.usage.tokenShare')} parts={[
      { key: 'cache_read', value: totals.cache_read, tone: 3 }, { key: 'input', value: totals.input, tone: 1 },
      { key: 'cache_write', value: totals.cache_write, tone: 4 }, { key: 'output', value: totals.output, tone: 2 }]} />
    <StackedBars labels={labels} label={t('owner.usage.tokensChart')} tick={value => f.compact(value)} integer stacks={[
      { key: 'cache_read', label: t('owner.usage.kind.cache_read'), values: data.daily.map(day => day.tokens.cache_read), tone: 3 },
      { key: 'input', label: t('owner.usage.kind.input'), values: data.daily.map(day => day.tokens.input), tone: 1 },
      { key: 'cache_write', label: t('owner.usage.kind.cache_write'), values: data.daily.map(day => day.tokens.cache_write), tone: 4 },
      { key: 'output', label: t('owner.usage.kind.output'), values: data.daily.map(day => day.tokens.output), tone: 2 }]}
      describe={index => t('owner.usage.tokensTip', { day: labels[index], count: f.compact(
        Object.values(data.daily[index].tokens).reduce((a, b) => a + b, 0)) })} />
    <p className="oc-note">{t('owner.usage.tokensTotal', { count: f.compact(all) })}</p>
  </Panel>;
}

type Tab = 'model' | 'role' | 'purpose' | 'channel';

function Breakdown({ data }: { data: Usage }) {
  const t = useText();
  const f = useFormat();
  const [tab, setTab] = useState<Tab>('model');
  const total = data.daily.reduce((sum, day) => sum + day.cost, 0) || 1;
  const rows = tab === 'model'
    ? data.by_model.map(row => ({ key: row.model ?? '', name: row.model ?? t('owner.role.tools'), calls: row.model_calls + row.embedding_calls, cost: row.cost,
      note: row.avg_ms !== null ? t('owner.usage.time', { avg: f.seconds(row.avg_ms), p95: f.seconds(row.p95_ms) }) : '', mono: true }))
    : (tab === 'role' ? data.by_role : tab === 'purpose' ? data.by_purpose : data.by_channel).map(row => ({
      key: row.key ?? 'none', calls: row.model_calls, cost: row.cost, note: '', mono: false,
      name: tab === 'role' ? roleLabel(t, row.key) : tab === 'purpose' ? t(`owner.purpose.${row.key ?? 'tool'}` as MessageKey)
        : t(channelKey(row.key ?? 'staff')) }));
  return <Panel title={t('owner.usage.breakdown')} aside={<div role="group" aria-label={t('owner.usage.breakdownBy')} className="oc-range oc-range--small">
    {(['model', 'role', 'purpose', 'channel'] as Tab[]).map(value => <button key={value} type="button" aria-pressed={tab === value}
      onClick={() => setTab(value)}>{t(`owner.usage.by.${value}` as MessageKey)}</button>)}</div>}>
    {rows.length === 0 ? <Nothing>{t('owner.usage.none')}</Nothing> : <div className="oc-table-wrap"><table className="oc-table">
      <thead><tr><th scope="col">{t(`owner.usage.by.${tab}` as MessageKey)}</th><th scope="col" className="oc-end">{t('owner.usage.calls')}</th>
        <th scope="col" className="oc-end">{t('owner.usage.cost')}</th><th scope="col" className="oc-share-col">{t('owner.usage.shareOfCost')}</th></tr></thead>
      <tbody>{rows.map(row => <tr key={row.key}>
        <td><span className={row.mono ? 'oc-mono' : undefined}>{row.name}</span>{row.note && <span className="oc-cell-note">{row.note}</span>}</td>
        <td className="oc-end oc-num">{f.number(row.calls)}</td>
        <td className="oc-end oc-num">{f.money(row.cost, data.currency)}</td>
        <td className="oc-share-col"><svg viewBox="0 0 100 6" preserveAspectRatio="none" className="oc-row-bar" role="img"
          aria-label={f.percent(row.cost / total)}><rect x="0" y="0" width="100" height="6" rx="3" className="oc-meter-track" />
          <rect x="0" y="0" width={(row.cost / total) * 100} height="6" rx="3" className="oc-meter-fill oc-meter-fill--primary" /></svg>
          <span className="oc-num oc-cell-share">{f.percent(row.cost / total)}</span></td>
      </tr>)}</tbody>
    </table></div>}
  </Panel>;
}

export function UsageScreen() {
  const t = useText();
  const f = useFormat();
  const count = useCount();
  const [chosen, setRange] = useRange();
  const range = chosen === 'day' ? 'week' : chosen;
  const days = usageDays[range];
  const tz = zone();
  const usage = useQuery({ queryKey: ['usage', days, tz], queryFn: () => consoleApi.usage(days, tz), refetchInterval: 60_000 });
  // The same key the shell's overview uses (the owner's chosen range), so this screen adds no second aggregate; the
  // budget row it reads is today's whatever the window is.
  const hours = ranges[chosen].hours;
  const overview = useQuery({ queryKey: ['overview', hours, tz], queryFn: () => consoleApi.overview(hours, tz) });
  const data = usage.data;
  const budget = overview.data?.budget ?? null;
  return <>
    <PageHeader title={t('owner.nav.usage')} subtitle={t('owner.usage.subtitle')}>
      <RangePicker value={range} onChange={setRange} choices={['week', 'month']} />
      <a className="ui-button ui-button--secondary oc-download" href={consoleApi.usageCsv(days, tz)} download>
        <Download aria-hidden="true" strokeWidth={1.75} />{t('owner.usage.csv')}</a>
    </PageHeader>
    {usage.isError && <ErrorState title={t('owner.error.title')} description={t('owner.error.body')} />}
    {usage.isPending && <Skeleton rows={5} />}
    {data && <div className="oc-stack">
      <Panel className="oc-hero" label={t('owner.usage.title')}>
        <Lead data={data} />
        <span className="oc-chart-title">{t('owner.usage.perDay')}</span>
        <BarChart values={data.daily.map(day => day.cost)} labels={data.daily.map(day => f.day(day.day))} label={t('owner.usage.perDayLabel')}
          tick={value => f.money(value, data.currency)} floor={10_000}
          limit={budget?.allowance ?? null} limitLabel={budget ? t('owner.spend.limit', { budget: f.money(budget.allowance, budget.currency) }) : undefined}
          describe={(value, label) => `${label}: ${f.money(value, data.currency)}`} />
        {data.other_currencies.length > 0 && <p className="oc-note">{t('owner.spend.otherCurrencies', { list: data.other_currencies.join(', ') })}</p>}
      </Panel>
      <div className="oc-two">
        <Tokens data={data} />
        <Panel title={t('owner.usage.month')}>
          <Figure value={f.money(data.month.cost, data.currency)} note={t('owner.usage.monthSince', { day: f.day(data.month.start) })} />
          <div className="oc-facts">
            <Fact label={t('owner.usage.forecastLabel')} value={f.money(data.month.forecast, data.currency)} />
            {data.month.budget !== null && <Fact label={t('owner.usage.monthBudget')} value={f.money(data.month.budget, data.currency)} />}
            <Fact label={t('owner.spend.saved')} value={f.money(data.cache_savings, data.currency)} />
          </div>
        </Panel>
      </div>
      <Breakdown data={data} />
      <Panel title={t('owner.usage.costliest')} aside={<span className="oc-panel-note">{t('owner.usage.costliestNote')}</span>}>
        {data.costliest_conversations.length === 0 ? <Nothing>{t('owner.usage.none')}</Nothing>
          : <ol className="oc-list">{data.costliest_conversations.map((row, index) => <li key={`${row.conversation}-${index}`}>
            {row.conversation ? <Link to={`/conversations/${row.conversation}`} className="oc-list-row">
              <span>{t('owner.usage.conversation', { channel: t(channelKey(row.channel)), turns: count('owner.conv.turns', row.runs) })}</span>
              <span className="oc-list-meta">{f.when(row.last_active)}</span><span className="oc-num oc-list-value">{f.money(row.cost, data.currency)}</span></Link>
              : <span className="oc-list-row"><span>{t('owner.usage.staffSessions')}</span><span className="oc-list-meta">{f.when(row.last_active)}</span>
                <span className="oc-num oc-list-value">{f.money(row.cost, data.currency)}</span></span>}
          </li>)}</ol>}
      </Panel>
    </div>}
  </>;
}

