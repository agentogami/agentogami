import { useEffect } from 'react';
import { useIsFetching, useQueryClient, type Query, type QueryClient } from '@tanstack/react-query';
import { readAgain } from '../api/readAgain';
import { useApiAuthRevision } from './useApiAuthRevision';

/** The read of the report after a self-test ended, by that test: the header, the review card and every part of the page that shows the
 * result learn of the end one after another, and share this one read. */
const afterEnd = new WeakMap<Query, { evaluation: string; read: Promise<void> }>();

export function readReportAfter(cache: QueryClient, queryKey: readonly unknown[], evaluation: string | null): Promise<void> {
  const query = cache.getQueryCache().find({ queryKey });
  if (!query || evaluation === null) return readAgain(cache, queryKey);
  const asked = afterEnd.get(query);
  if (asked?.evaluation === evaluation) return asked.read;
  const read = readAgain(cache, queryKey);
  afterEnd.set(query, { evaluation, read });
  return read;
}

/** The two reads that were asked again because they named two reports, by the pair they named: once each, whoever noticed. */
const asked = new WeakMap<Query, string>();

/** The review card names the newest test's report and the Tests read brings it. When they name two (`named`, `shown`; undefined while not
 * read), one of them is older, and both are read again. Never while one of them is still on its way: a page that opens after a test ended
 * elsewhere reads both anyway, and the first answer says nothing about the second. */
export function useSameReport(workspaceId: string, named: string | null | undefined, shown: string | null | undefined) {
  const cache = useQueryClient();
  const revision = useApiAuthRevision();
  const reading = useIsFetching({ queryKey: ['quality', revision, workspaceId] }) + useIsFetching({ queryKey: ['designer-review', revision, workspaceId] }) > 0;
  useEffect(() => {
    if (!named || shown === undefined || named === shown || reading) return;
    const keys = [['quality', revision, workspaceId], ['designer-review', revision, workspaceId]];
    if (cache.isFetching({ queryKey: keys[0] }) || cache.isFetching({ queryKey: keys[1] })) return;   // another part of the page just asked
    const query = cache.getQueryCache().find({ queryKey: keys[0] }), pair = `${named}:${shown}`;
    if (!query || asked.get(query) === pair) return;
    asked.set(query, pair);
    for (const key of keys) void readAgain(cache, key);
  }, [named, shown, reading, cache, revision, workspaceId]);
}
