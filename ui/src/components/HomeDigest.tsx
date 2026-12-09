import { useState } from 'react';
import { Link } from 'react-router-dom';
import { useQuery } from '@tanstack/react-query';
import { homeClient } from '../api/homeClient';
import type { DigestAgent } from '../api/generated';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useText } from '../i18n';
import { useNumber } from './hostPhrases';
import { DigestStats } from './DigestStats';
import { Button } from './ui/primitives';
import './HomeDigest.css';

const SHOWN_DIGEST = 4;

/** Studio redesign slice 12: Home's digest. One read (`GET /api/home/digest`) gives the numbers of every live agent for this week, the
 * same ones the Conversations strip shows; at most six are read, a slow one says "Not measured right now" and the rest open on their own
 * page. Every owner reads it, staff or not. A caller the host refuses (403), a host without the route or any failure shows
 * nothing: the digest is a convenience, never a wall in front of the box. Nothing here writes. */
export function HomeDigest() {
  const t = useText();
  const num = useNumber();
  const revision = useApiAuthRevision();
  const [showAll, setShowAll] = useState(false);
  const read = useQuery({ queryKey: ['home-digest', revision], retry: false, staleTime: 30_000,
    queryFn: ({ signal }) => homeClient.digest('this_week', signal) });
  if (read.isError) return null;
  if (read.isLoading) return <section className="home-digest" aria-label={t('digest.label')} aria-busy="true"><div className="home-digest-skeleton" /></section>;
  const body = read.data;
  if (!body || !Array.isArray(body.agents) || body.agents.length === 0) return null;   // a host that answers something else shows nothing
  // Re-score 2026-12-02, item 4: an agent with no conversations this week is one short line ("No conversations yet"), not a block of gaps
  // (a gap is never a zero, and an empty week is not a gap); the note on how things are counted shows only beside real numbers.
  const counted = body.agents.some(agent => agent.state === 'measured' && agent.numbers && !quietWeek(agent));
  const rank = (agent: DigestAgent) => agent.state === 'measured' && !quietWeek(agent) ? 0 : agent.state === 'measured' ? 1 : agent.state === 'not_measured' ? 2 : 3;
  const ordered = [...body.agents].sort((a, b) => rank(a) - rank(b));
  const collapsible = ordered.length > SHOWN_DIGEST;
  // When an account has many live agents (> 4) and none had conversations this week, keep the digest folded to one calm header line until opened.
  const collapsedQuiet = collapsible && !counted && !showAll;
  const visible = showAll ? ordered : ordered.slice(0, SHOWN_DIGEST);
  return <section className="home-digest" aria-label={t('digest.label')} data-collapsed={collapsedQuiet || undefined}>
    <div className="home-digest-head"><h2>{t('digest.title')}</h2>
      <span className="home-digest-days">{t('numbers.days', { from: body.first_day, to: body.last_day })}</span>
      {collapsible && <Button variant="quiet" aria-expanded={showAll} onClick={() => setShowAll(!showAll)}>
        {showAll ? t('home.showFewer') : t('home.seeAll', { n: ordered.length })}</Button>}</div>
    {!collapsedQuiet && <>
      <ul className="home-digest-list">{visible.map(agent => <li key={agent.workspace_id} className="home-digest-row" data-quiet={quietWeek(agent) || undefined}>
        <Link className="home-digest-name" to={`/workspaces/${encodeURIComponent(agent.workspace_id)}/agent/conversations`}><bdi dir="auto">{agent.name}</bdi></Link>
        <Line agent={agent} body={body} />
      </li>)}</ul>
      {(body.left_out ?? 0) > 0 && <p className="home-digest-more">{t('digest.leftOut', { n: num(body.left_out ?? 0) })}</p>}
      {counted && <p className="home-digest-note">{t('digest.note')}</p>}
    </>}
  </section>;
}

/** A live agent the host measured with no conversation this week: its numbers would all be gaps. */
const quietWeek = (agent: DigestAgent) => agent.state === 'measured' && agent.numbers?.conversations === 0;

function Line({ agent, body }: { agent: DigestAgent; body: { pays_in?: 'credits' | 'currency' } }) {
  const t = useText();
  if (quietWeek(agent)) return <p className="home-digest-gap">{t('digest.none')}</p>;
  if (agent.state === 'measured' && agent.numbers) {
    return <DigestStats workspaceId={agent.workspace_id} numbers={agent.numbers} credits={agent.credits ?? null}
      paysIn={body.pays_in ?? 'currency'} percent={agent.solved_percent ?? null} />;
  }
  return <p className="home-digest-gap">{t(agent.state === 'on_open' ? 'digest.onOpen' : 'digest.notMeasured')}</p>;
}
