import { ChevronDown, Coins, Frown, SmilePlus, Timer, Users } from 'lucide-react';
import { useState } from 'react';
import { Link } from 'react-router-dom';
import { keepPreviousData, useQuery } from '@tanstack/react-query';
import { readNumbers, type NumbersPeriod } from '../api/conversationsClient';
import type { LiveNumbers, StudioNumbers } from '../api/generated';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { SegmentedControl } from './ui/primitives';
import { useText, type MessageKey } from '../i18n';
import { useNumber } from './hostPhrases';
import { NumbersDetail, SHARE_FROM } from './NumbersTab';
import { useCost, useDuration, useMoney } from './conversationMoney';
import { useViewMode } from '../store/viewMode';

/**  (slice 8 of the Studio redesign): the inbox's numbers strip, above the conversations. People, solved and unhappy for a period,
 * each opening exactly its conversations ('s rule, through the same `?outcome=&from=&to=` address the old Numbers tab used), with
 * the agent's own "unhappy" estimate beside the measured one, labelled and never added to it. Every number is the served agent's own
 * SQL (invariant 2); `null` is "Not measured", and no share is shown under `SHARE_FROM` conversations. The old Numbers tab's full list
 * folds under "All numbers". Nothing here writes. */

const periods: NumbersPeriod[] = ['this_week', 'last_week', 'last_30_days'];

export function linkOf(workspaceId: string, numbers: Pick<LiveNumbers, 'first_day' | 'last_day'>, outcome: string): string {
  const params = new URLSearchParams({ outcome, from: numbers.first_day, to: numbers.last_day });
  return `/workspaces/${encodeURIComponent(workspaceId)}/agent/conversations?${params}`;
}

export function ConversationsStrip({ workspaceId }: { workspaceId: string }) {
  const t = useText();
  const num = useNumber();
  const revision = useApiAuthRevision();
  const [period, setPeriod] = useState<NumbersPeriod>('this_week');
  const read = useQuery({ queryKey: ['numbers', revision, workspaceId, period], retry: false, placeholderData: keepPreviousData,
    staleTime: 0,   // read with the list under it, never older than it: a new conversation there is counted here and in the header
    queryFn: ({ signal }) => readNumbers(workspaceId, period, signal) });
  const body: StudioNumbers | undefined = read.data;
  // Only a live agent that answered has numbers: a draft, a test-only agent or an unreadable one shows no strip (the list says why).
  if (!body?.numbers) return null;
  // Re-score 2026-12-02, item 6: under 20 conversations (no shares yet) the numbers are one line, so the inbox starts on the first screen;
  // the tiles and how they are counted fold under "All numbers".
  const small = body.numbers.conversations < SHARE_FROM;
  const tiles = <Strip workspaceId={workspaceId} numbers={body.numbers} credits={body.credits ?? null} paysIn={body.pays_in ?? 'currency'} />;
  return <section className="inbox-strip" aria-label={t('conversations.strip.label')} aria-busy={read.isFetching}>
    <div className="inbox-strip-head">
      <SegmentedControl label={t('numbers.period')} value={period} onChange={setPeriod} className="inbox-strip-period"
        options={periods.map(value => ({ value, label: t(`numbers.period.${value}` as MessageKey) }))} />
      <span className="inbox-strip-days">{t('numbers.days', { from: body.first_day, to: body.last_day })}</span>
    </div>
    {small ? <p className="inbox-strip-line">{body.numbers.unhappy == null ? t('conversations.strip.lineBare', { n: num(body.numbers.conversations) })
      : t('conversations.strip.line', { n: num(body.numbers.conversations), unhappy: num(body.numbers.unhappy) })}</p> : tiles}
    {!small && <p className="inbox-strip-explain">{t('conversations.strip.explain')}</p>}
    <details className="inbox-strip-more">
      <summary><ChevronDown aria-hidden="true" strokeWidth={1.75} />{t('conversations.strip.more')}</summary>
      {small && <>{tiles}<p className="inbox-strip-explain">{t('conversations.strip.explain')}</p></>}
      <NumbersDetail workspaceId={workspaceId} numbers={body.numbers} raised={body.raised_waiting} />
    </details>
  </section>;
}

function Strip({ workspaceId, numbers, credits, paysIn }: { workspaceId: string; numbers: LiveNumbers; credits: number | null; paysIn: 'credits' | 'currency' }) {
  const t = useText();
  const num = useNumber();
  const costOf = useCost();
  const money = useMoney();
  const duration = useDuration();
  const { advanced } = useViewMode();
  // what the period cost the client (credits, or the provider's currency without billing); the provider's own cost is for Advanced
  const cost = costOf({ credits, micro: numbers.cost_micro, currency: numbers.currency, paysIn });
  const provider = advanced && paysIn === 'credits' && numbers.cost_micro != null && numbers.currency ? money(numbers.cost_micro, numbers.currency) : null;
  const total = numbers.conversations;
  const share = (count: number | null | undefined) => count != null && total >= SHARE_FROM ? Math.round((count / total) * 100) : null;
  const gap = <span className="inbox-stat-gap">{t('numbers.notMeasured')}</span>;
  const count = (value: number | null | undefined, outcome: string, label: string) => value == null ? gap
    : <Link className="inbox-stat-value" to={linkOf(workspaceId, numbers, outcome)}
      aria-label={t('numbers.open', { n: num(value), what: label })}>{num(value)}</Link>;
  const solvedShare = share(numbers.solved);
  return <dl className="inbox-stats">
    <div className="inbox-stat">
      <dt><Users aria-hidden="true" strokeWidth={1.75} />{t('conversations.strip.people')}</dt>
      <dd>{count(numbers.people, 'all', t('conversations.strip.people'))}
        <span className="inbox-stat-sub">{t('conversations.strip.conversations', { n: num(total) })}</span></dd>
    </div>
    <div className="inbox-stat" data-tone="success">
      <dt><SmilePlus aria-hidden="true" strokeWidth={1.75} />{t('conversations.strip.solved')}</dt>
      <dd>{count(numbers.solved, 'solved', t('conversations.strip.solved'))}
        {solvedShare != null && <span className="inbox-stat-sub">{t('numbers.share', { n: num(solvedShare) })}</span>}</dd>
    </div>
    <div className="inbox-stat" data-tone="warning">
      <dt><Frown aria-hidden="true" strokeWidth={1.75} />{t('conversations.strip.unhappy')}</dt>
      <dd>{count(numbers.unhappy, 'unhappy', t('conversations.strip.unhappy'))}
        {/* the agent's own estimate: beside the measured number, labelled, never added to it */}
        {!numbers.signals ? <span className="inbox-stat-sub inbox-stat-estimate">{t('conversations.strip.guessNone')}</span>
          : numbers.negative != null && <span className="inbox-stat-sub inbox-stat-estimate">{t('conversations.strip.guess', { n: num(numbers.negative) })}</span>}</dd>
    </div>
    <div className="inbox-stat">
      <dt><Timer aria-hidden="true" strokeWidth={1.75} />{t('conversations.strip.reply')}</dt>
      <dd>{numbers.reply_p50_ms == null ? gap : <span className="inbox-stat-value inbox-stat-plain">{duration(numbers.reply_p50_ms)}</span>}
        {numbers.reply_p50_ms != null && <span className="inbox-stat-sub">{t('conversations.strip.replies', { n: num(numbers.replies ?? 0) })}</span>}</dd>
    </div>
    <div className="inbox-stat">
      <dt><Coins aria-hidden="true" strokeWidth={1.75} />{t('conversations.strip.cost')}</dt>
      <dd>{cost == null ? gap : paysIn === 'credits' && credits != null
        ? <><span className="inbox-stat-value inbox-stat-plain">{num(credits)}</span><span className="inbox-stat-sub">{t('conversations.strip.creditsUnit')}</span></>
        : <span className="inbox-stat-value inbox-stat-plain">{cost}</span>}
        {provider && <span className="inbox-stat-sub">{t('conversations.strip.provider', { cost: provider })}</span>}</dd>
    </div>
  </dl>;
}
