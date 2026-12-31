import { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { CircleAlert, CircleCheck, Hourglass, MessageCircle, Wrench } from 'lucide-react';
import { useText } from '../i18n';
import { consoleApi, type ConsoleEvent } from './api';
import { channelKey, useFormat } from './parts';

const SHOWN = new Set(['run.admitted', 'run.completed', 'run.failed', 'run.limit_reached', 'run.cancelled', 'attempt.settled',
  'tool.audited', 'tool.denied', 'approval.requested', 'approval.decided', 'operation.outcome', 'citation.emitted']);
const KEEP = 40;
/** A document the agent always has in front of it is recorded with every turn: no step of the work, so no line of its own. */
const isShown = (event: ConsoleEvent) => SHOWN.has(event.type) && event.facts.in_view !== true;

/** The newest events, then each new one as the host exports it (`/api/owner/console/events`, server-sent events). The
 * browser's EventSource reconnects by itself and resumes after the last id it saw. */
export function useLiveEvents(initial: ConsoleEvent[] | undefined, cursor: string | null | undefined) {
  const [events, setEvents] = useState<ConsoleEvent[]>([]);
  const seeded = useRef(false);
  const [from, setFrom] = useState<string | null | undefined>(undefined);
  useEffect(() => {
    if (!initial || seeded.current) return;
    seeded.current = true;
    setEvents(initial.filter(isShown).slice(0, KEEP));
  }, [initial]);
  // The stream opens once, at the first cursor this page saw. A later overview's cursor is the newest event at its own
  // read, which is usually behind what the open stream has already pushed: reopening there would replay those events.
  useEffect(() => { setFrom(current => current === undefined && cursor !== undefined ? cursor : current); }, [cursor]);
  useEffect(() => {
    if (from === undefined || typeof EventSource !== 'function') return;
    const source = new EventSource(consoleApi.events(from));
    source.addEventListener('event', message => {
      try {
        const event = JSON.parse((message as MessageEvent<string>).data) as ConsoleEvent;
        if (!isShown(event)) return;
        // The browser reconnects by itself after a drop and resumes from the last id, which can repeat the last frames.
        setEvents(current => current.some(seen => seen.run_id === event.run_id && seen.seq === event.seq)
          ? current : [event, ...current].slice(0, KEEP));
      } catch { /* a frame that does not parse is skipped */ }
    });
    return () => source.close();
  }, [from]);
  return events;
}

function useLine() {
  const t = useText();
  const f = useFormat();
  return (event: ConsoleEvent): { text: string; tone: 'live' | 'done' | 'warn' | 'bad' | 'plain' } => {
    const facts = event.facts;
    const tool = typeof facts.tool === 'string' ? facts.tool : '';
    switch (event.type) {
      case 'run.admitted': return { text: t('owner.feed.started'), tone: 'live' };
      case 'run.completed': return { text: t('owner.feed.answered'), tone: 'done' };
      case 'run.failed': return { text: t('owner.feed.failed'), tone: 'bad' };
      case 'run.limit_reached': return { text: t('owner.feed.limit'), tone: 'warn' };
      case 'run.cancelled': return { text: t('owner.feed.cancelled'), tone: 'plain' };
      case 'attempt.settled': {
        const usage = (facts.usage ?? {}) as Record<string, number>;
        const tokens = (usage.input_tokens ?? 0) + (usage.output_tokens ?? 0);
        const cost = typeof facts.actual === 'number' ? f.money(facts.actual, typeof facts.currency === 'string' ? facts.currency : null) : '';
        return { text: tokens ? t('owner.feed.call', { tokens: f.compact(tokens), cost }) : t('owner.feed.callNoTokens', { cost }), tone: 'plain' };
      }
      case 'tool.audited': {  // no outcome yet: a read audited before its call (ReadAudit)
        const fine = facts.outcome === 'success' || facts.outcome === undefined || facts.outcome === null;
        return { text: t(fine ? 'owner.feed.read' : 'owner.feed.readFailed', { tool }), tone: fine ? 'plain' : 'warn' };
      }
      case 'tool.denied': {  // a call the person's grant lacks a permission for names it (ToolDenial.missing_scopes)
        // `counted: false`: this server had nothing to run the call on; nobody refused it (ToolDenial.counted)
        if (facts.counted === false) return { text: t('owner.feed.unavailable', { tool }), tone: 'warn' };
        const missing = facts.kind === 'missing_scope' && Array.isArray(facts.missing_scopes)
          ? facts.missing_scopes.filter((scope): scope is string => typeof scope === 'string') : [];
        return { text: missing.length ? t('owner.feed.refusedScope', { tool, scopes: missing.join(', ') }) : t('owner.feed.refused', { tool }), tone: 'warn' };
      }
      case 'approval.requested': return { text: t('owner.feed.approval'), tone: 'warn' };
      case 'approval.decided': return { text: t(facts.decision === 'deny' ? 'owner.feed.denied' : 'owner.feed.approved'), tone: 'plain' };
      case 'operation.outcome': return { text: t(facts.status === 'succeeded' ? 'owner.feed.changed' : 'owner.feed.changeOther'),
        tone: facts.status === 'succeeded' ? 'done' : 'warn' };
      case 'citation.emitted': return { text: t('owner.feed.cited', { source: typeof facts.source === 'string' ? facts.source : '' }), tone: 'plain' };
      default: return { text: event.type, tone: 'plain' };
    }
  };
}

const icons = { live: MessageCircle, done: CircleCheck, warn: Hourglass, bad: CircleAlert, plain: Wrench } as const;

export function LiveFeed({ events, empty }: { events: ConsoleEvent[]; empty: string }) {
  const t = useText();
  const f = useFormat();
  const line = useLine();
  if (!events.length) return <p className="oc-nothing">{empty}</p>;
  return <ol className="oc-feed" aria-live="polite" aria-relevant="additions">
    {events.map(event => {
      const { text, tone } = line(event);
      const Icon = icons[tone];
      const body = <>
        <span className={`oc-feed-mark oc-feed-mark--${tone}`} aria-hidden="true"><Icon strokeWidth={1.75} /></span>
        <span className="oc-feed-text"><span>{text}</span>
          <span className="oc-feed-meta">{t(channelKey(event.channel))} · {f.ago(event.ts)}</span></span>
      </>;
      return <li key={`${event.run_id}-${event.seq}`}>
        {event.conversation ? <Link to={`/conversations/${event.conversation}`} className="oc-feed-row">{body}</Link>
          : <span className="oc-feed-row">{body}</span>}
      </li>;
    })}
  </ol>;
}
