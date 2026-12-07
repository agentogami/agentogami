import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { Link } from 'react-router-dom';
import { CalendarDays } from 'lucide-react';
import { readNumbers } from '../../api/conversationsClient';
import { useApiAuthRevision } from '../../hooks/useApiAuthRevision';
import { useText } from '../../i18n';
import { DigestStats, digestLink } from '../DigestStats';
import { useNumber } from '../hostPhrases';
import { SHARE_FROM } from '../NumbersTab';
import { Button, IconTile } from '../ui/primitives';
import './cards.css';

/** Studio redesign slice 12: last week's numbers as a card in the conversation, for a live agent (plan 2.1: a platform fact, host numbers
 * only). It reads the Conversations strip's own `numbers?period=last_week` route, the read Home's digest shares, so the three never
 * disagree. It sets no gate and asks for nothing: each count opens its conversations, and "Hide for this week" folds it in this
 * browser only (the host keeps no copy). It shows only when the agent is live, was read, and had a conversation that week. A gap is
 * "Not measured" and no share is shown under `SHARE_FROM` conversations. */
export function WeeklyCard({ workspaceId }: { workspaceId: string }) {
  const t = useText();
  const num = useNumber();
  const revision = useApiAuthRevision();
  const read = useQuery({ queryKey: ['numbers', revision, workspaceId, 'last_week'], retry: false, staleTime: 60_000,
    queryFn: ({ signal }) => readNumbers(workspaceId, 'last_week', signal) });
  const body = read.data;
  const key = body ? `agentogami:weekly-card:${workspaceId}:${body.first_day}` : '';
  const [hiddenKey, setHiddenKey] = useState('');
  const hidden = key !== '' && (hiddenKey === key || stored(key));
  const numbers = body?.numbers;
  if (!body || !numbers || numbers.conversations < 1 || hidden) return null;
  const percent = numbers.solved != null && numbers.conversations >= SHARE_FROM ? Math.round((numbers.solved * 100) / numbers.conversations) : null;
  return <section className="talk-card" aria-label={t('card.weekly.label')}>
    <header><IconTile icon={CalendarDays} tone="primary" />
      <div><h3>{t('card.weekly.title')}</h3>
        <p className="talk-card-meta">{t('numbers.days', { from: body.first_day, to: body.last_day })}</p></div></header>
    <p className="talk-card-line"><span>{t('card.weekly.intro', { n: num(numbers.conversations) })}</span></p>
    <DigestStats workspaceId={workspaceId} numbers={numbers} credits={body.credits ?? null} paysIn={body.pays_in ?? 'currency'} percent={percent} />
    <div className="talk-card-actions">
      <Link className="ui-button ui-button--quiet" to={digestLink(workspaceId, numbers, 'all')}>{t('card.weekly.open')}</Link>
      <Button variant="quiet" onClick={() => { remember(key); setHiddenKey(key); }}>{t('card.weekly.hide')}</Button>
    </div>
  </section>;
}

function stored(key: string): boolean { try { return localStorage.getItem(key) === '1'; } catch { return false; } }
function remember(key: string): void { try { localStorage.setItem(key, '1'); } catch { /* this browser keeps no choice: the card shows again */ } }
