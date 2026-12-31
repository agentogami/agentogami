import { useEffect, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import { keepPreviousData, useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { ArrowLeft, BookOpen, CircleAlert, CircleCheck, Cpu, Flag, Hourglass, Search, Tag, ThumbsDown, ThumbsUp, Wrench } from 'lucide-react';
import { useText, type MessageKey } from '../../i18n';
import { Button, ErrorState, Field } from '../../components/ui/primitives';
import { ApiError, consoleApi, staff, type ConsoleEvent, type ConversationRow, type ConversationTag, type Turn } from '../api';
import { Nothing, PageHeader, Panel, Skeleton, channelKey, useCount, useFormat } from '../parts';

const filters = ['all', 'widget', 'api', 'down', 'flag'] as const;
type Filter = typeof filters[number];
const filterQuery: Record<Filter, { channel?: string; feedback?: string }> = {
  all: {}, widget: { channel: 'widget' }, api: { channel: 'api' }, down: { feedback: 'down' }, flag: { feedback: 'flag' },
};

function useDebounced(value: string, ms = 300) {
  const [current, setCurrent] = useState(value);
  useEffect(() => { const timer = window.setTimeout(() => setCurrent(value), ms); return () => window.clearTimeout(timer); }, [value, ms]);
  return current;
}

function Row({ row, current, tags }: { row: ConversationRow; current: boolean; tags: ReadonlyArray<ConversationTag> }) {
  const t = useText();
  const f = useFormat();
  const count = useCount();
  return <Link to={`/conversations/${row.session_id}`} className="oc-conv-row" aria-current={current || undefined}>
    <span className="oc-conv-preview" dir="auto">{row.preview || t('owner.conv.noText')}</span>
    <span className="oc-conv-meta">
      <span>{t(channelKey(row.channel))}</span><span>{count('owner.conv.turns', row.turns)}</span>
      <span>{f.ago(row.last_active)}</span>
      {row.up > 0 && <span className="oc-conv-rating"><ThumbsUp aria-hidden="true" strokeWidth={1.75} />{f.number(row.up)}</span>}
      {row.down > 0 && <span className="oc-conv-rating oc-tone-danger"><ThumbsDown aria-hidden="true" strokeWidth={1.75} />{f.number(row.down)}</span>}
      {row.flag > 0 && <span className="oc-conv-rating oc-tone-warning"><Flag aria-hidden="true" strokeWidth={1.75} />{f.number(row.flag)}</span>}
      {/* the agent's own tags, from its client's list, by their names (an id no longer on the list shows as it is) */}
      {(row.tags ?? []).length > 0 && <span className="oc-conv-rating" title={t('owner.conv.tagged')}><Tag aria-hidden="true" strokeWidth={1.75} />
        <span dir="auto">{(row.tags ?? []).map(id => tags.find(tag => tag.id === id)?.label ?? id).join(', ')}</span></span>}
    </span>
  </Link>;
}

const stepIcon = { model: Cpu, tool: Wrench, wait: Hourglass, source: BookOpen, end: CircleCheck, bad: CircleAlert } as const;

function useStep() {
  const t = useText();
  const f = useFormat();
  return (event: ConsoleEvent): { kind: keyof typeof stepIcon; title: string; detail: string } | null => {
    const facts = event.facts;
    const tool = typeof facts.tool === 'string' ? facts.tool : '';
    switch (event.type) {
      case 'attempt.admitted': return null;
      case 'attempt.settled': {
        const usage = (facts.usage ?? {}) as Record<string, number>;
        if (!usage.input_tokens && !usage.output_tokens) return null;  // a child allowance or a paid tool: no model call
        return { kind: 'model', title: t('owner.step.model'), detail: t('owner.step.modelDetail', {
          input: f.compact(usage.input_tokens ?? 0), output: f.compact(usage.output_tokens ?? 0), cached: f.compact(usage.cache_read_tokens ?? 0),
          cost: typeof facts.actual === 'number' ? f.money(facts.actual, typeof facts.currency === 'string' ? facts.currency : null) : '' }) };
      }
      case 'tool.audited': return { kind: 'tool', title: t('owner.step.read', { tool }), detail: t(`owner.outcome.${String(facts.outcome ?? 'pending')}` as MessageKey) };
      case 'tool.denied': return { kind: 'bad', title: t(facts.counted === false ? 'owner.feed.unavailable' : 'owner.step.refused', { tool }),
        detail: typeof facts.reason === 'string' ? facts.reason : '' };
      case 'operation.admitted': return { kind: 'tool', title: t('owner.step.write', { tool }), detail: t('owner.step.writeStarted') };
      case 'operation.outcome': return { kind: facts.status === 'succeeded' ? 'end' : 'bad', title: t('owner.step.writeDone'),
        detail: t(`owner.write.${String(facts.status ?? 'unknown')}` as MessageKey) };
      case 'approval.requested': return { kind: 'wait', title: t('owner.step.approval'), detail: t('owner.step.approvalDetail') };
      case 'approval.decided': return { kind: 'wait', title: t(facts.decision === 'deny' ? 'owner.feed.denied' : 'owner.feed.approved'), detail: '' };
      case 'citation.emitted': return facts.in_view === true ? null : { kind: 'source', title: t('owner.step.source'), detail: typeof facts.source === 'string' ? facts.source : '' };
      case 'run.completed': return { kind: 'end', title: t('owner.step.done'), detail: '' };
      case 'run.failed': return { kind: 'bad', title: t('owner.step.failed'), detail: typeof facts.error === 'string' ? facts.error : '' };
      case 'run.limit_reached': return { kind: 'bad', title: t('owner.step.limit'), detail: typeof facts.limit_reason === 'string' ? facts.limit_reason : '' };
      default: return null;
    }
  };
}

function Timeline({ runId }: { runId: string }) {
  const t = useText();
  const f = useFormat();
  const step = useStep();
  const run = useQuery({ queryKey: ['run', runId], queryFn: () => consoleApi.run(runId) });
  if (run.isPending) return <Skeleton rows={2} />;
  if (run.isError) return <p className="oc-note">{t('owner.conv.noTimeline')}</p>;
  const steps = run.data.events.map(event => ({ event, step: step(event) })).filter(item => item.step);
  return <div className="oc-timeline-wrap">
    <div className="oc-timeline-head"><span>{t('owner.conv.steps')}</span>
      <span className="oc-num">{t('owner.conv.runCost', { calls: f.number(run.data.model_calls), cost: f.money(run.data.cost.settled, run.data.cost.currency) })}</span></div>
    <ol className="oc-timeline">{steps.map(({ event, step: s }) => {
      const Icon = stepIcon[s!.kind];
      return <li key={`${event.run_id}-${event.seq}`} className={`oc-step oc-step--${s!.kind}`}>
        <span className="oc-step-mark" aria-hidden="true"><Icon strokeWidth={1.75} /></span>
        <span className="oc-step-text"><span className="oc-step-title">{s!.title}</span>{s!.detail && <span className="oc-step-detail" dir="auto">{s!.detail}</span>}</span>
        <time className="oc-step-time" dateTime={event.ts ?? undefined}>{event.ts ? new Date(event.ts).toLocaleTimeString(f.language, { hour: '2-digit', minute: '2-digit', second: '2-digit' }) : ''}</time>
      </li>;
    })}</ol>
    {run.data.truncated && <p className="oc-note">{t('owner.conv.truncated')}</p>}
    <p className="oc-note">{t('owner.conv.fromRecords')}</p>
  </div>;
}

/** the owner flags this answer and may write the right answer; with one, the answer goes to Agentogami as a raised
 * answer in the Flags file, and the designer turns it into a test case. */
function FlagForm({ turn, handle, onDone }: { turn: Turn; handle: string; onDone: () => void }) {
  const t = useText();
  const queries = useQueryClient();
  const [right, setRight] = useState('');
  const flag = useMutation({
    mutationFn: () => consoleApi.flag(turn.run_id, right.trim() || null),
    onSuccess: () => {
      void queries.invalidateQueries({ queryKey: ['conversation', handle] });
      void queries.invalidateQueries({ queryKey: ['flags'] });
      onDone();
    },
  });
  return <form className="oc-flag-form" onSubmit={event => { event.preventDefault(); flag.mutate(); }}>
    <Field label={t('owner.flag.right')} hint={t('owner.flag.rightHint')}>{(id, hint) =>
      <textarea id={id} aria-describedby={hint} className="oc-input oc-textarea" dir="auto" rows={3} maxLength={2000}
        value={right} onChange={event => setRight(event.target.value)} />}</Field>
    {flag.isError && <p className="oc-note oc-tone-danger" role="alert">{flag.error instanceof ApiError && flag.error.status === 409
      ? t('owner.flag.notFinished') : t('owner.flag.failed')}</p>}
    <div className="oc-flag-actions">
      <Button variant="primary" type="submit" disabled={flag.isPending} aria-busy={flag.isPending || undefined}>{t('owner.flag.save')}</Button>
      <Button variant="quiet" onClick={onDone}>{t('owner.flag.cancel')}</Button>
    </div>
  </form>;
}

function ratingLabel(rating: Turn['ratings'][number]): MessageKey {
  if (rating.rating === 'flag') return rating.giver === 'staff' ? 'owner.rating.flagByYou' : 'owner.rating.flag';
  return `owner.rating.${rating.rating}` as MessageKey;
}

function TurnView({ turn, handle }: { turn: Turn; handle: string }) {
  const t = useText();
  const f = useFormat();
  const count = useCount();
  const [open, setOpen] = useState(false);
  const [flagging, setFlagging] = useState(false);
  const flagged = turn.ratings.some(rating => rating.rating === 'flag' && rating.giver === 'staff');
  return <li className="oc-turn">
    <div className="oc-bubble oc-bubble--person" dir="auto">{turn.question}</div>
    <div className="oc-bubble oc-bubble--agent" dir="auto">{turn.answer || t(`owner.turn.${turn.state}` as MessageKey)}</div>
    <div className="oc-turn-meta">
      <span>{f.when(turn.at)}</span>
      {turn.sources.length > 0 && <span>{count('owner.conv.sources', turn.sources.length)}</span>}
      {turn.ratings.map((rating, index) => <span key={index} className={rating.rating === 'up' ? 'oc-tone-success' : rating.rating === 'flag' ? 'oc-tone-warning' : 'oc-tone-danger'}>
        {t(ratingLabel(rating))}</span>)}
      <button type="button" className="oc-link-button" aria-expanded={open} onClick={() => setOpen(!open)}>
        {open ? t('owner.conv.hideSteps') : t('owner.conv.showSteps')}</button>
      {turn.state === 'done' && !flagging && <button type="button" className="oc-link-button oc-flag-link" onClick={() => setFlagging(true)}>
        <Flag aria-hidden="true" strokeWidth={1.75} />{flagged ? t('owner.flag.change') : t('owner.flag.open')}</button>}
    </div>
    {flagging && <FlagForm turn={turn} handle={handle} onDone={() => setFlagging(false)} />}
    {turn.ratings.filter(rating => rating.untrusted_comment).map((rating, index) => <blockquote key={index} className="oc-quote">
      <span className="oc-quote-label">{t('owner.conv.comment')}</span><span dir="auto">{rating.untrusted_comment}</span></blockquote>)}
    {open && <Timeline runId={turn.run_id} />}
  </li>;
}

function Detail({ handle }: { handle: string }) {
  const t = useText();
  const f = useFormat();
  const count = useCount();
  const detail = useQuery({ queryKey: ['conversation', handle], queryFn: () => staff.conversation(handle), refetchInterval: 10_000 });
  if (detail.isPending) return <Skeleton rows={3} />;
  if (detail.isError) return <ErrorState title={detail.error instanceof ApiError && detail.error.status === 404 ? t('owner.conv.gone') : t('owner.error.title')}
    description={t('owner.conv.goneBody')} />;
  const data = detail.data;
  return <div className="oc-conv-detail">
    <div className="oc-conv-detail-head">
      <Link to="/conversations" className="oc-icon-button oc-conv-back" aria-label={t('owner.conv.back')}><ArrowLeft aria-hidden="true" strokeWidth={1.75} /></Link>
      <div><h2>{t('owner.conv.with', { channel: t(channelKey(data.channel)) })}</h2>
        <p className="oc-note">{t('owner.conv.started', { when: f.when(data.started), turns: count('owner.conv.turns', data.total_turns) })}
          {data.visitor.id && ` · ${t(`owner.visitor.${data.visitor.kind}` as MessageKey)} ${data.visitor.id}`}</p></div>
    </div>
    <ol className="oc-turns">{data.turns.map(turn => <TurnView key={turn.run_id} turn={turn} handle={handle} />)}</ol>
    {data.truncated && <p className="oc-note">{t('owner.conv.older')}</p>}
  </div>;
}

export function ConversationsScreen() {
  const t = useText();
  const { handle } = useParams();
  const navigate = useNavigate();
  const [filter, setFilter] = useState<Filter>('all');
  const [text, setText] = useState('');
  const [tag, setTag] = useState('');   // one of the agent's tags, or none
  const q = useDebounced(text.trim());
  const list = useInfiniteQuery({
    queryKey: ['conversations', filter, q, tag], initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam }) => staff.conversations({ ...filterQuery[filter], q: q || undefined, tag: tag || undefined, cursor: pageParam }),
    getNextPageParam: last => last.next_cursor ?? undefined, placeholderData: keepPreviousData,
    // A refetch reloads every loaded page: once the owner has asked for older ones, the list waits for them to act.
    refetchInterval: query => (query.state.data?.pages.length ?? 1) > 1 ? false : 15_000,
  });
  const rows = list.data?.pages.flatMap(page => page.items) ?? [];
  const tagList = list.data?.pages[0]?.tag_list ?? [];
  const tagCounts = list.data?.pages[0]?.tag_counts;
  const f = useFormat();
  const newest = rows[0]?.session_id;
  useEffect(() => {
    if (!handle && newest && window.matchMedia('(min-width: 1024px)').matches) navigate(`/conversations/${newest}`, { replace: true });
  }, [handle, newest, navigate]);
  return <>
    <PageHeader title={t('owner.nav.conversations')} subtitle={t('owner.conv.subtitle')} />
    <div className="oc-conversations" data-view={handle ? 'detail' : 'list'}>
      <Panel className="oc-conv-list" label={t('owner.conv.list')}>
        <label className="oc-search"><Search aria-hidden="true" strokeWidth={1.75} />
          <input type="search" className="oc-input" placeholder={t('owner.conv.search')} aria-label={t('owner.conv.search')}
            value={text} onChange={event => setText(event.target.value)} /></label>
        <div role="group" aria-label={t('owner.conv.filter')} className="oc-chips">{filters.map(value => <button key={value} type="button"
          aria-pressed={filter === value} onClick={() => setFilter(value)}>{t(`owner.conv.filter.${value}` as MessageKey)}</button>)}</div>
        {tagList.length > 0 && <div role="group" aria-label={t('owner.conv.tags')} className="oc-chips">{tagList.map(item =>
          <button key={item.id} type="button" aria-pressed={tag === item.id} title={item.meaning || undefined}
            onClick={() => setTag(tag === item.id ? '' : item.id)}><span dir="auto">{item.label}</span>
            {tagCounts && ` ${f.number(tagCounts[item.id] ?? 0)}`}</button>)}</div>}
        {list.isPending && <Skeleton rows={4} />}
        {list.isError && <ErrorState title={t('owner.error.title')} description={t('owner.conv.unavailable')} />}
        {list.data && rows.length === 0 && <Nothing>{q || tag || filter !== 'all' ? t('owner.conv.noMatch') : t('owner.conv.none')}</Nothing>}
        <ul className="oc-conv-rows">{rows.map(row => <li key={row.session_id}><Row row={row} current={row.session_id === handle} tags={tagList} /></li>)}</ul>
        {list.hasNextPage && <Button onClick={() => void list.fetchNextPage()} disabled={list.isFetchingNextPage} aria-busy={list.isFetchingNextPage || undefined}>
          {t('owner.conv.more')}</Button>}
      </Panel>
      <Panel className="oc-conv-pane" label={t('owner.conv.detail')}>
        {handle ? <Detail handle={handle} /> : <Nothing>{t('owner.conv.pick')}</Nothing>}
      </Panel>
    </div>
  </>;
}
