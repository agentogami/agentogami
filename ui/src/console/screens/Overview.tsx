import { Link } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { ArrowUpRight, CircleAlert, Hourglass, ShieldCheck, ThumbsDown, ThumbsUp, TriangleAlert, Wallet } from 'lucide-react';
import { useText, type MessageKey } from '../../i18n';
import { ErrorState } from '../../components/ui/primitives';
import { consoleApi, type Overview as OverviewData } from '../api';
import { AreaChart, BarChart, Histogram, Meter } from '../charts';
import { LiveFeed, useLiveEvents } from '../feed';
import { zone } from '../format';
import { Fact, Figure, PageHeader, Panel, RangePicker, Rich, Skeleton, ThemeButton, channelKey, ranges, useCount, useFormat, useRange } from '../parts';
import { useAgent } from '../Shell';

function useOverview() {
  const [range] = useRange();
  const tz = zone();
  const hours = ranges[range].hours, days = ranges[range].days;
  const overview = useQuery({ queryKey: ['overview', hours, tz], queryFn: () => consoleApi.overview(hours, tz), refetchInterval: 15_000 });
  const usage = useQuery({ queryKey: ['usage', days, tz], queryFn: () => consoleApi.usage(days, tz), refetchInterval: 60_000 });
  const tools = useQuery({ queryKey: ['tools', days], queryFn: () => consoleApi.tools(days), refetchInterval: 60_000 });
  return { range, overview, usage, tools };
}

function Summary({ data }: { data: OverviewData }) {
  const t = useText();
  const f = useFormat();
  const count = useCount();
  const [range] = useRange();
  const done = data.runs.by_status.completed ?? 0;
  const budget = data.budget;
  const waiting = data.needs_you.approvals_waiting;
  return <p className="oc-lead">
    <Rich text={t(`owner.overview.lead.${range}` as MessageKey)} parts={{
      conversations: <strong>{count('owner.overview.conversations', data.conversations.total)}</strong>,
      share: <strong>{f.percent(data.runs.total ? done / data.runs.total : 0)}</strong>,
      turns: count('owner.overview.turns', data.runs.total) }} />
    {data.people !== undefined && data.people > 0 && <>{' '}<Rich text={t('owner.overview.people')} parts={{
      people: <strong>{count('owner.overview.peopleCount', data.people)}</strong> }} /></>}
    {' '}<Rich text={t('owner.overview.spent')} parts={{ spent: <strong>{f.money(data.cost.settled, data.cost.currency)}</strong> }} />
    {range === 'day' && budget && <>{' '}<Rich text={t('owner.overview.today')} parts={{
      share: <strong>{f.percent((budget.settled + budget.held) / Math.max(budget.allowance, 1))}</strong>,
      budget: f.money(budget.allowance, budget.currency) }} /></>}
    {waiting > 0 && <>{' '}<Rich text={t('owner.overview.waiting')} parts={{
      approvals: <Link to="/tools">{count('owner.overview.approvals', waiting)}</Link> }} /></>}
  </p>;
}

function Activity({ data }: { data: OverviewData }) {
  const t = useText();
  const f = useFormat();
  const [range] = useRange();
  const labels = data.activity.map(bucket => f.bucket(bucket.start, data.window.unit));
  return <Panel className="oc-hero" label={t('owner.overview.activity')}>
    <div className="oc-hero-head">
      <span className={data.serving ? 'oc-live is-live' : 'oc-live'}>{data.serving && <span className="live-dot" aria-hidden="true" />}
        {data.serving ? t('owner.agent.live') : t('owner.agent.down')}</span>
      <span className="oc-hero-caption">{t(`owner.range.caption.${range}` as MessageKey)}</span>
    </div>
    <Summary data={data} />
    <div className="oc-hero-chart">
      <span className="oc-chart-title">{t(data.window.unit === 'hour' ? 'owner.overview.perHour' : 'owner.overview.perDay')}</span>
      <AreaChart values={data.activity.map(bucket => bucket.runs)} labels={labels} integer tick={value => f.number(value)}
        label={t('owner.overview.chartLabel', { count: f.number(data.runs.total) })}
        describe={(value, label) => t('owner.overview.tip', { count: f.number(value), when: label })} />
    </div>
  </Panel>;
}

function Spend({ data, byRole, saved, currency }: { data: OverviewData; byRole: { key: string | null; cost: number }[]; saved: number; currency: string | null }) {
  const t = useText();
  const f = useFormat();
  const [range] = useRange();
  const budget = data.budget;
  const used = budget ? (budget.settled + budget.held) / Math.max(budget.allowance, 1) : 0;
  return <Panel title={t('owner.spend.title')} aside={<Link to="/usage" className="oc-panel-link">{t('owner.link.usage')}</Link>}>
    <Figure value={f.money(data.cost.settled, data.cost.currency)} note={data.cost.held ? t('owner.spend.held', { amount: f.money(data.cost.held, data.cost.currency) }) : undefined} />
    {range === 'day' && budget && <div className="oc-budget">
      <Meter value={budget.settled + budget.held} max={budget.allowance} tone={used >= 0.9 ? 'danger' : used >= 0.75 ? 'warning' : 'primary'}
        label={t('owner.spend.meter', { share: f.percent(used) })} />
      <div className="oc-budget-note"><span>{t('owner.spend.ofDay', { share: f.percent(used), budget: f.money(budget.allowance, budget.currency) })}</span>
        <span>{t('owner.spend.resets')}</span></div>
    </div>}
    {range !== 'day' && <BarChart values={data.activity.map(bucket => bucket.cost)} labels={data.activity.map(bucket => f.bucket(bucket.start, data.window.unit))}
      label={t('owner.spend.bars')} height={110} tick={value => f.money(value, data.cost.currency)} floor={10_000}
      limit={budget && data.window.unit === 'day' ? budget.allowance : null}
      limitLabel={budget ? t('owner.spend.limit', { budget: f.money(budget.allowance, budget.currency) }) : undefined}
      describe={(value, label) => `${label}: ${f.money(value, data.cost.currency)}`} />}
    <div className="oc-facts">
      {byRole.filter(row => row.cost > 0).slice(0, 4).map(row => <Fact key={row.key ?? 'other'} label={roleLabel(t, row.key)} value={f.money(row.cost, currency)} />)}
      {saved > 0 && <Fact label={t('owner.spend.saved')} value={f.money(saved, currency)} />}
      {data.cost.allocated_to_children > 0 && <Fact label={t('owner.spend.children')}
        value={f.money(data.cost.allocated_to_children, data.cost.currency)} />}
    </div>
    {data.cost.other_currencies.length > 0 && <p className="oc-note">{t('owner.spend.otherCurrencies', { list: data.cost.other_currencies.join(', ') })}</p>}
  </Panel>;
}

export function roleLabel(t: ReturnType<typeof useText>, role: string | null): string {
  if (role === 'main') return t('owner.role.main');
  if (role === 'summarizer') return t('owner.role.summarizer');
  if (role === 'judge') return t('owner.role.judge');
  if (role === 'embedding') return t('owner.role.embedding');
  if (role === null) return t('owner.role.tools');
  return role;
}

function Calls({ data }: { data: OverviewData }) {
  const t = useText();
  const f = useFormat();
  const tokens = data.tokens;
  const input = tokens.input + tokens.cache_read + tokens.cache_write;
  const cached = input ? tokens.cache_read / input : 0;
  const perConversation = data.conversations.total ? data.model_calls.total / data.conversations.total : 0;
  const latency = data.latency;
  return <Panel title={t('owner.calls.title')} aside={<Link to="/models" className="oc-panel-link">{t('owner.link.models')}</Link>}>
    <Figure value={f.number(data.model_calls.total)} note={data.conversations.total ? t('owner.calls.perConversation', { count: f.number(perConversation, 1) }) : undefined} />
    {data.model_calls.total > 0 && <div className="oc-latency">
      <span className="oc-chart-title">{t('owner.calls.howLong')}</span>
      <Histogram bins={latency.bins} p50={latency.p50_ms} p95={latency.p95_ms}
        label={t('owner.calls.histogram', { p50: f.seconds(latency.p50_ms), p95: f.seconds(latency.p95_ms) })}
        marks={{ p50: t('owner.calls.p50', { time: f.seconds(latency.p50_ms) }), p95: t('owner.calls.p95', { time: f.seconds(latency.p95_ms) }),
          axis: [f.seconds(0, true), f.seconds((latency.bins.length / 2) * 1000, true),
            t('owner.calls.slower', { time: f.seconds((latency.bins.length - 1) * 1000, true) })] }} />
    </div>}
    <div className="oc-facts">
      <Fact label={t('owner.calls.retries')} value={f.number((data.model_calls.by_purpose.retry ?? 0) + (data.model_calls.by_purpose.output_retry ?? 0))} />
      <Fact label={t('owner.calls.backup')} value={f.number(data.model_calls.by_purpose.fallback ?? 0)} />
      <Fact label={t('owner.calls.tokens', { share: f.percent(cached) })} value={f.compact(input + tokens.output)} />
      {data.embedding_calls > 0 && <Fact label={t('owner.calls.searches')} value={f.number(data.embedding_calls)} />}
    </div>
  </Panel>;
}

function QualityCard({ data }: { data: OverviewData }) {
  const t = useText();
  const f = useFormat();
  const count = useCount();
  const rated = data.ratings.up + data.ratings.down;
  return <Panel title={t('owner.quality.title')} aside={<Link to="/quality" className="oc-panel-link">{t('owner.quality.link')}</Link>}>
    <Figure value={rated ? f.percent(data.ratings.up / rated) : '—'} note={rated ? count('owner.quality.helpful', rated) : t('owner.quality.noRatings')} />
    {rated > 0 && <Meter value={data.ratings.up} max={rated} label={t('owner.quality.meter', { share: f.percent(data.ratings.up / rated) })} />}
    <div className="oc-facts">
      <Fact label={<><ThumbsUp aria-hidden="true" strokeWidth={1.75} />{t('owner.quality.up')}</>} value={f.number(data.ratings.up)} />
      <Fact label={<><ThumbsDown aria-hidden="true" strokeWidth={1.75} />{t('owner.quality.down')}</>} value={f.number(data.ratings.down)} />
      <Fact label={t('owner.quality.flagged')} value={f.number(data.ratings.flag)} />
    </div>
  </Panel>;
}

function Flow({ data, models, tools }: { data: OverviewData; models: { model: string | null; model_calls: number; embedding_calls: number }[];
  tools: { tool: string; calls: number; effect: string | null }[] }) {
  const t = useText();
  const f = useFormat();
  const count = useCount();
  const [range] = useRange();
  const channels = (['widget', 'api', 'staff'] as const).map(channel => ({ channel, count: data.conversations.by_channel[channel] ?? 0 }));
  const most = Math.max(...channels.map(row => row.count), 1);
  const toolMost = Math.max(...tools.map(row => row.calls), 1);
  return <Panel title={t(`owner.flow.title.${range}` as MessageKey)} aside={<span className="oc-panel-note">{t('owner.flow.note')}</span>}>
    <div className="oc-flow">
      <div className="oc-flow-col">
        <span className="oc-flow-label">{t('owner.flow.from')}</span>
        {channels.map(row => <div key={row.channel} className="oc-flow-item">
          <div className="oc-flow-line"><span>{t(channelKey(row.channel))}</span><span className="oc-num">{f.number(row.count)}</span></div>
          <svg viewBox="0 0 100 4" preserveAspectRatio="none" className="oc-flow-bar" aria-hidden="true">
            <rect x="0" y="0" width="100" height="4" rx="2" className="oc-meter-track" />
            <rect x="0" y="0" width={(row.count / most) * 100} height="4" rx="2" className="oc-meter-fill oc-meter-fill--primary" /></svg>
        </div>)}
      </div>
      <div className="oc-flow-center">
        <span className="oc-flow-figure">{f.number(data.conversations.total)}</span>
        <span className="oc-flow-label">{count('owner.flow.conversations', data.runs.total)}</span>
        {data.people !== undefined && <span className="oc-flow-people"><span className="oc-num">{f.number(data.people)}</span>
          {' '}{count('owner.flow.people', data.people)}</span>}
      </div>
      <div className="oc-flow-col">
        <span className="oc-flow-label">{t('owner.flow.models')}</span>
        {models.filter(row => row.model).slice(0, 3).map(row => <div key={row.model} className="oc-flow-line">
          <span className="oc-mono">{row.model}</span><span className="oc-num">{count('owner.flow.calls', row.model_calls + row.embedding_calls)}</span></div>)}
        <span className="oc-flow-label oc-flow-label--gap">{t('owner.flow.tools')}</span>
        {tools.length === 0 && <span className="oc-note">{t('owner.flow.noTools')}</span>}
        {tools.slice(0, 5).map(row => <div key={row.tool} className="oc-flow-item">
          <div className="oc-flow-line"><span className="oc-mono">{row.tool}</span><span className="oc-num">{f.number(row.calls)}</span></div>
          <svg viewBox="0 0 100 4" preserveAspectRatio="none" className="oc-flow-bar" aria-hidden="true">
            <rect x="0" y="0" width="100" height="4" rx="2" className="oc-meter-track" />
            <rect x="0" y="0" width={(row.calls / toolMost) * 100} height="4" rx="2" className="oc-meter-fill oc-meter-fill--quiet" /></svg>
        </div>)}
      </div>
    </div>
  </Panel>;
}

function NeedsYou({ data }: { data: OverviewData }) {
  const t = useText();
  const f = useFormat();
  const count = useCount();
  const budget = data.budget;
  const used = budget ? (budget.settled + budget.held) / Math.max(budget.allowance, 1) : 0;
  const items = [
    data.needs_you.approvals_waiting > 0 && { icon: Hourglass, tone: 'warn', title: count('owner.needs.approvals', data.needs_you.approvals_waiting),
      meta: t('owner.needs.approvalsMeta'), to: '/tools', action: t('owner.needs.review') },
    data.needs_you.approvals_expired > 0 && { icon: Hourglass, tone: 'bad', title: count('owner.needs.expired', data.needs_you.approvals_expired),
      meta: t('owner.needs.expiredMeta'), to: '/tools', action: t('owner.needs.review') },
    data.needs_you.unknown_writes > 0 && { icon: TriangleAlert, tone: 'bad', title: count('owner.needs.unknown', data.needs_you.unknown_writes),
      meta: t('owner.needs.unknownMeta'), to: '/tools', action: t('owner.needs.check') },
    data.needs_you.failed_runs > 0 && { icon: CircleAlert, tone: 'bad', title: count('owner.needs.failed', data.needs_you.failed_runs),
      meta: t('owner.needs.failedMeta'), to: '/conversations', action: t('owner.needs.open') },
    data.needs_you.limit_reached_runs > 0 && { icon: Wallet, tone: 'warn', title: count('owner.needs.limit', data.needs_you.limit_reached_runs),
      meta: t('owner.needs.limitMeta'), to: '/usage', action: t('owner.needs.see') },
    budget && used >= 0.75 && { icon: Wallet, tone: 'warn', title: t('owner.needs.budget', { share: f.percent(used) }),
      meta: t('owner.needs.budgetMeta'), to: '/usage', action: t('owner.needs.see') },
  ].filter(Boolean) as { icon: typeof Hourglass; tone: string; title: string; meta: string; to: string; action: string }[];
  return <Panel title={t('owner.needs.title')} aside={items.length > 0 ? <span className="ui-badge ui-badge--warning">{items.length}</span> : undefined}>
    {items.length === 0 ? <p className="oc-calm"><ShieldCheck aria-hidden="true" strokeWidth={1.75} />{t('owner.needs.none')}</p>
      : <ul className="oc-needs">{items.map(item => <li key={item.title} className={`oc-need oc-need--${item.tone}`}>
        <item.icon aria-hidden="true" strokeWidth={1.75} />
        <div><span className="oc-need-title">{item.title}</span><span className="oc-need-meta">{item.meta}</span>
          <Link to={item.to} className="oc-panel-link">{item.action}</Link></div>
      </li>)}</ul>}
  </Panel>;
}

export function Overview() {
  const t = useText();
  const { range, overview, usage, tools } = useOverview();
  const [, setRange] = useRange();
  const { name, system } = useAgent();
  const events = useLiveEvents(overview.data?.recent_events, overview.data ? overview.data.events_cursor : undefined);
  const f = useFormat();
  const since = system?.started_at ? t('owner.overview.since', { when: f.when(system.started_at) }) : '';
  return <>
    <PageHeader title={t('owner.nav.overview')} subtitle={<><bdi>{name}</bdi>{name && since && ' · '}{since}</>}>
      <RangePicker value={range} onChange={setRange} />
      <ThemeButton />
      <a href="/chat" target="_blank" rel="noopener" className="ui-button ui-button--primary oc-open-chat">
        {t('owner.overview.openChat')}<ArrowUpRight aria-hidden="true" strokeWidth={1.75} /></a>
    </PageHeader>
    {overview.isError && <ErrorState title={t('owner.error.title')} description={t('owner.error.body')} />}
    {overview.isPending && <div className="oc-overview"><div className="oc-overview-main"><Skeleton rows={6} /></div><div className="oc-overview-aside"><Skeleton rows={4} /></div></div>}
    {overview.data && <div className="oc-overview">
      <div className="oc-overview-main">
        <Activity data={overview.data} />
        <div className="oc-cards">
          <Spend data={overview.data} byRole={usage.data?.by_role ?? []} saved={usage.data?.cache_savings ?? 0} currency={usage.data?.currency ?? overview.data.cost.currency} />
          <Calls data={overview.data} />
          <QualityCard data={overview.data} />
        </div>
        <Flow data={overview.data} models={usage.data?.by_model ?? []} tools={tools.data?.tools ?? []} />
      </div>
      <aside className="oc-overview-aside" aria-label={t('owner.overview.now')}>
        <NeedsYou data={overview.data} />
        <Panel title={t('owner.live.title')} aside={<Link to="/conversations" className="oc-panel-link">{t('owner.live.all')}</Link>}>
          <LiveFeed events={events} empty={t('owner.live.empty')} />
        </Panel>
      </aside>
    </div>}
  </>;
}
