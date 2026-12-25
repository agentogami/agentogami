import type { Query, QueryClient, QueryKey } from '@tanstack/react-query';

/** The reads that are asked once more when the one on its way is in. */
const waiting = new WeakMap<Query, Promise<void>>();

/** Reads `queryKey` again because something moved on by itself (an event of the host, a test that ended), never beside a read of the same
 * thing that is still on its way: on an agent with a long history a read costs the host seconds, and a cancelled one costs it just as much.
 * That read comes in first and is followed by one more, however many changes came meanwhile. A person's own click uses
 * `invalidateQueries`, which drops the older answer and asks at once. */
export function readAgain(cache: QueryClient, queryKey: QueryKey): Promise<void> {
  return Promise.all(cache.getQueryCache().findAll({ queryKey }).map(query => {
    const again = () => cache.invalidateQueries({ queryKey: query.queryKey, exact: true }, { cancelRefetch: false });
    // The page's first read of it has only just begun: it is the newest there is
    if (query.state.fetchStatus !== 'fetching' || query.state.data === undefined) return again();
    const queued = waiting.get(query);
    if (queued) return queued;
    const next = cache.refetchQueries({ queryKey: query.queryKey, exact: true }, { cancelRefetch: false })
      .then(() => { waiting.delete(query); return again(); });
    waiting.set(query, next);
    return next;
  })).then(() => undefined);
}
