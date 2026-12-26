import { useEffect, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { readReview } from '../api/designerFlowClient';
import { useApiAuthRevision } from './useApiAuthRevision';
import { useHeaderTest, useTestRuns } from './useHeaderTest';
import { readReportAfter } from './useSameReport';

/** How the report on the page stands to the self-test that runs (`open`) or has just ended. `before`: a newer test runs beside it; the report that was here
 * while the test ran is the one before it, and one that arrives when it ends is its own, also while the header's read still says for a
 * moment that the test runs. `reading`: the header says the test ended and the report was not read since, so the one on the page is the test
 * before's: it is read at once and marked so meanwhile (a test that made no report leaves the last one, once that read is in). */
export function useTestBefore(workspaceId: string, evaluation: string | null | undefined): { open: boolean; before: boolean; reading: boolean } {
  const revision = useApiAuthRevision();
  // the page's own read of it (useReviewFollowsNext): looked at here, never asked again
  const review = useQuery({ queryKey: ['designer-review', revision, workspaceId], enabled: false, queryFn: ({ signal }) => readReview(workspaceId, signal) });
  const open = useTestRuns(workspaceId, review.data);
  const count = useHeaderTest(workspaceId).count ?? review.data?.self_test;
  const test = useRef<string | null>(null);   // the self-test that runs, or ran last
  if (open && count?.evaluation_id) test.current = count.evaluation_id;
  const cache = useQueryClient();
  const seen = useRef<string | null>(null);   // the report on the page while a test runs ('' for none)
  const [, setReadSince] = useState(0);
  if (open && seen.current === null && evaluation !== undefined) seen.current = evaluation ?? '';
  const same = seen.current !== null && seen.current === (evaluation ?? '');
  useEffect(() => {
    if (open || seen.current === null) return;
    let left = false;
    void readReportAfter(cache, ['quality', revision, workspaceId], test.current).then(() => { if (!left) { seen.current = null; setReadSince(count => count + 1); } });
    return () => { left = true; };
  }, [open, cache, revision, workspaceId]);
  return { open, before: open && same && Boolean(evaluation), reading: !open && same };
}
