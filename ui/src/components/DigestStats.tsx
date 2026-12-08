import { Link } from 'react-router-dom';
import type { LiveNumbers } from '../api/generated';
import { useText } from '../i18n';
import { useNumber } from './hostPhrases';
import { useCost, useDuration, type PaysIn } from './conversationMoney';
import './DigestStats.css';

/** Studio redesign slice 12: one agent's numbers for a period as a single line, shared by Home's digest and Talk's weekly card. Every
 * value is the host's own count (`GET /api/home/digest`, or the strip's `numbers` route: the same read); `null` is "Not measured",
 * never 0, and the share of solved conversations is shown only when the host gave it (it gives none under 20 conversations). Each
 * count opens exactly its conversations. Nothing here writes or decides. */
export function digestLink(workspaceId: string, numbers: Pick<LiveNumbers, 'first_day' | 'last_day'>, outcome: string, signal?: 'unsure'): string {
  const params = new URLSearchParams({ outcome, from: numbers.first_day, to: numbers.last_day });
  if (signal) params.set('signal', signal);
  return `/workspaces/${encodeURIComponent(workspaceId)}/agent/conversations?${params}`;
}

export function DigestStats({ workspaceId, numbers, credits, paysIn, percent }: {
  workspaceId: string; numbers: LiveNumbers; credits: number | null; paysIn: PaysIn; percent: number | null;
}) {
  const t = useText();
  const num = useNumber();
  const duration = useDuration();
  const costOf = useCost();
  const cost = costOf({ credits, micro: numbers.cost_micro, currency: numbers.currency, paysIn });
  const gap = <span className="digest-gap">{t('numbers.notMeasured')}</span>;
  const count = (value: number | null | undefined, outcome: string, signal?: 'unsure') => value == null ? gap
    : <Link className="digest-value" to={digestLink(workspaceId, numbers, outcome, signal)}>{num(value)}</Link>;
  return <dl className="digest-stats">
    <div><dt>{t('digest.conversations')}</dt><dd>{count(numbers.conversations, 'all')}</dd></div>
    <div><dt>{t('digest.unhappy')}</dt><dd>{count(numbers.unhappy, 'unhappy')}</dd></div>
    {numbers.signals && numbers.unsure != null && <div><dt>{t('digest.unsure')}</dt><dd>{count(numbers.unsure, 'all', 'unsure')}</dd></div>}
    {percent != null && <div><dt>{t('conversations.strip.solved')}</dt><dd><span className="digest-plain">{t('numbers.share', { n: num(percent) })}</span></dd></div>}
    <div><dt>{t('conversations.strip.reply')}</dt><dd>{numbers.reply_p50_ms == null ? gap : <span className="digest-plain">{duration(numbers.reply_p50_ms)}</span>}</dd></div>
    <div><dt>{t('conversations.strip.cost')}</dt><dd>{cost == null ? gap : <span className="digest-plain">{cost}</span>}</dd></div>
  </dl>;
}
