import { useEffect, useRef } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { readReview } from '../api/designerFlowClient';
import type { AgentNext } from '../api/nextClient';
import type { LiveView } from '../api/goLiveClient';
import { readAgain } from '../api/readAgain';
import { useAttemptStore } from '../store/liveAttempt';
import { RETURN_MS } from '../components/nextPace';
import { useApiAuthRevision } from './useApiAuthRevision';
import { testOpen } from './useHeaderTest';

const APART_MS = 5000;      // NET-NEW (presentation only): how often the review is asked while it and `/next` tell two things of the same test
const ALONE_BUSY_MS = 3000, ALONE_MS = 15_000;   // its own pace, only while `/next` cannot be read

/** What of `/next` the review card and the design's steps would show differently: everything of the build but the live count, which every
 * part of the page takes from `/next` itself. */
const builtFacts = (next: AgentNext) => JSON.stringify([next.key ?? null, next.built ? { ...next.built,
  self_test: next.built.self_test ? next.built.self_test.evaluation_id ?? true : null } : null]);

/** The page's one poll is `GET …/next` (StatusStrip `nextInterval`). The review card and the design's steps cost the host as much and
 * say the same facts at more length, so they are read again when `/next` says that one of those facts moved, never on a clock of their own.
 * The live view, which the live cards show, likewise: it is read again when `/next` names another live state than it does. One place does it,
 * the status line, which every page of an agent has. */
export function useReviewFollowsNext(workspaceId: string, next: AgentNext | undefined, unread: boolean) {
  const revision = useApiAuthRevision();
  const cache = useQueryClient();
  const count = next?.built?.self_test ?? null;
  const open = count !== null || next?.built?.test?.state === 'running';
  useQuery({ queryKey: ['designer-review', revision, workspaceId], retry: false, enabled: next !== undefined || unread,
    queryFn: ({ signal }) => readReview(workspaceId, signal),
    refetchInterval: current => {
      const card = current.state.data;
      if (!card) return false;
      if (!next || unread) return !card.spec || card.deliver.clicked ? false : card.gates === null || card.self_test ? ALONE_BUSY_MS : ALONE_MS;
      return testOpen(card) !== open || Boolean(card.spec) !== Boolean(next.built) ? APART_MS : false;
    } });
  const built = next ? builtFacts(next) : null, live = next?.live?.status ?? null;
  const seen = useRef<{ built: string; live: string | null } | null>(null);
  useEffect(() => {
    if (built === null) return;
    const before = seen.current;
    seen.current = { built, live };
    if (!before) return;   // the page's first read: the others were read with it
    if (before.built !== built) void readAgain(cache, ['designer-review', revision, workspaceId]);
    if (before.built !== built || before.live !== live) void readAgain(cache, ['blueprint', revision, workspaceId]);
    const cards = ['golive', revision, workspaceId];
    if (before.live !== live && live !== null && cache.getQueryData<LiveView>(cards)?.status !== live) void readAgain(cache, cards);
  }, [built, live, cache, revision, workspaceId]);
  // Go live, Start again or Stop pressed in another tab of this agent: everything that says the live state is older than the click
  const heard = useAttemptStore(state => state.heard[workspaceId]);
  useEffect(() => {
    if (heard !== undefined) for (const read of ['agent-next', 'golive', 'connect']) void readAgain(cache, [read, revision, workspaceId]);
  }, [heard]);   // eslint-disable-line react-hooks/exhaustive-deps
  // The person comes back to this page: `/next` is read once, and the rest follows it as above. A browser says a return by one event or by both.
  useEffect(() => {
    const back = () => {
      const key = ['agent-next', revision, workspaceId], read = cache.getQueryState(key);
      if (document.visibilityState !== 'visible' || !read || read.fetchStatus === 'fetching' || Date.now() - read.dataUpdatedAt <= RETURN_MS) return;
      void readAgain(cache, key);
    };
    document.addEventListener('visibilitychange', back);
    window.addEventListener('focus', back);
    return () => { document.removeEventListener('visibilitychange', back); window.removeEventListener('focus', back); };
  }, [cache, revision, workspaceId]);
}
