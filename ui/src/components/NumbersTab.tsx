import { useLayoutEffect, useRef } from 'react';
import { Link } from 'react-router-dom';
import type { Outcome } from '../api/conversationsClient';
import type { LiveNumbers } from '../api/generated';
import { useText, type MessageKey } from '../i18n';
import { useNumber } from './hostPhrases';
import './NumbersTab.css';

/**  (pilot_client plan items 3.4 and 3.6): a live agent's numbers for this week, last week or the last 30 days. Three rules make them
 * honest, and this screen only shows what the host sends: a gap is not a zero (`null` is "Not measured"), every number comes from the
 * served agent's own SQL over what ran, and every count is a link to the Conversations tab filtered to exactly those conversations.
 * No chart library: a count, its share where one makes sense, and one plain bar. The agent's own estimate is labelled as that. */

/** no share under this many conversations (the plan's honesty rule, pilot_client doc 09): a count only. */
export const SHARE_FROM = 20;

type Key = 'conversations' | 'answered' | 'handed_off' | 'not_picked_up' | 'failed' | 'unfinished' | 'resolved' | 'said_no'
  | 'unconfirmed' | 'thumbs_up' | 'thumbs_down' | 'unsure';
type RowSpec = { key: Key; outcome: Outcome; feedback?: 'up' | 'down'; signal?: 'unsure'; of?: 'conversations' | 'asked' };
const groups: { title: string; rows: RowSpec[] }[] = [
  { title: 'outcomes', rows: [
    { key: 'answered', outcome: 'answered', of: 'conversations' }, { key: 'handed_off', outcome: 'handed_off', of: 'conversations' },
    { key: 'not_picked_up', outcome: 'not_picked_up', of: 'conversations' }, { key: 'failed', outcome: 'failed', of: 'conversations' },
    { key: 'unfinished', outcome: 'unfinished', of: 'conversations' }] },
  { title: 'checkin', rows: [
    { key: 'resolved', outcome: 'resolved', of: 'asked' }, { key: 'said_no', outcome: 'said_no', of: 'asked' },
    { key: 'unconfirmed', outcome: 'unconfirmed', of: 'asked' }] },
  { title: 'feedback', rows: [
    { key: 'thumbs_up', outcome: 'all', feedback: 'up', of: 'conversations' }, { key: 'thumbs_down', outcome: 'all', feedback: 'down', of: 'conversations' }] },
  { title: 'estimate', rows: [{ key: 'unsure', outcome: 'all', signal: 'unsure', of: 'conversations' }] },
];

/** the full list of numbers, folded under the Conversations inbox's strip ("All numbers"); the Numbers tab itself is gone (its
 * address opens Conversations). */
export function NumbersDetail({ workspaceId, numbers, raised }: { workspaceId: string; numbers: LiveNumbers; raised: number }) {
  const t = useText();
  return <div className="numbers-tab">
    <Numbers workspaceId={workspaceId} numbers={numbers} />
    <Raised workspaceId={workspaceId} count={raised} />
    <p className="numbers-explain">{t('numbers.explain')}</p>
  </div>;
}

function Numbers({ workspaceId, numbers }: { workspaceId: string; numbers: LiveNumbers }) {
  const t = useText();
  const number = useNumber();
  const list = (spec: Pick<RowSpec, 'outcome' | 'feedback' | 'signal'>) => {
    const params = new URLSearchParams({ outcome: spec.outcome, from: numbers.first_day, to: numbers.last_day });
    if (spec.feedback) params.set('feedback', spec.feedback);
    if (spec.signal) params.set('signal', spec.signal);
    return `/workspaces/${encodeURIComponent(workspaceId)}/agent/conversations?${params}`;
  };
  const value = (key: Key): number | null => (numbers[key] ?? null) as number | null;
  const total = numbers.conversations;
  return <>
    <dl className="numbers-head">
      <div><dt>{t('numbers.row.conversations')}</dt>
        <dd><Link to={list({ outcome: 'all' })} className="numbers-count">{number(total)}</Link></dd></div>
      <div><dt>{t('numbers.firstWord')}</dt>
        <dd>{numbers.first_word_p50_ms == null ? <span className="numbers-gap">{t('numbers.notMeasured')}</span>
          : <><Link to={list({ outcome: 'all' })} className="numbers-count">{t('numbers.seconds', { n: number(Math.round(numbers.first_word_p50_ms / 100) / 10) })}</Link>
            <span className="numbers-share">{t('numbers.overCalls', { n: number(numbers.first_word_calls ?? 0) })}</span></>}</dd></div>
    </dl>
    {total === 0 && <p role="status" className="numbers-note">{t('numbers.none')}</p>}
    {groups.map(group => <section key={group.title} className="numbers-group" aria-labelledby={`numbers-${group.title}`}>
      <h3 id={`numbers-${group.title}`}>{t(`numbers.group.${group.title}` as MessageKey)}</h3>
      {group.title === 'checkin' && numbers.asked != null && <p className="numbers-sub">{t('numbers.asked', { n: number(numbers.asked) })}</p>}
      {group.title === 'estimate' && <p className="numbers-sub">{t('numbers.estimateNote')}</p>}
      <ul className="numbers-rows">{group.rows.map(spec => {
        const count = value(spec.key);
        const whole = spec.of === 'asked' ? numbers.asked ?? null : total;
        const share = count != null && whole && whole >= SHARE_FROM ? Math.round((count / whole) * 100) : null;
        return <li key={spec.key} className="numbers-row">
          <span className="numbers-label">{t(`numbers.row.${spec.key}` as MessageKey)}</span>
          {count == null ? <span className="numbers-gap">{t('numbers.notMeasured')}</span>
            : <span className="numbers-value"><Link to={list(spec)} className="numbers-count"
                aria-label={t('numbers.open', { n: number(count), what: t(`numbers.row.${spec.key}` as MessageKey) })}>{number(count)}</Link>
              {share != null && <span className="numbers-share">{t('numbers.share', { n: number(share) })}</span>}</span>}
          {share != null && <Bar share={share} />}
        </li>;
      })}</ul>
    </section>)}
  </>;
}

/** One plain bar of a share (the width is a custom property, as `TestRunBar` sets its parts). */
function Bar({ share }: { share: number }) {
  const bar = useRef<HTMLSpanElement>(null);
  useLayoutEffect(() => { bar.current?.style.setProperty('--share', `${Math.max(0, Math.min(100, share))}%`); }, [share]);
  return <span ref={bar} className="numbers-bar" aria-hidden="true"><span /></span>;
}

/** the answers the client raised for review whose case is in no draft yet. A count of now, not of the period. */
function Raised({ workspaceId, count }: { workspaceId: string; count: number }) {
  const t = useText();
  const number = useNumber();
  return <section className="numbers-group" aria-labelledby="numbers-raised">
    <h3 id="numbers-raised">{t('numbers.group.raised')}</h3>
    <ul className="numbers-rows"><li className="numbers-row">
      <span className="numbers-label">{t('numbers.row.raised')}</span>
      <span className="numbers-value"><Link to={`/workspaces/${encodeURIComponent(workspaceId)}/agent/quality`} className="numbers-count">{number(count)}</Link></span>
    </li></ul>
  </section>;
}
