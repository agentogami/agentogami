import { useEffect, useRef } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { readAutopilot, readReview, testOf } from '../api/designerFlowClient';
import { readAgain } from '../api/readAgain';
import { useQualityView } from '../components/SelfTestState';
import { useApiAuthRevision } from './useApiAuthRevision';
import { readReportAfter } from './useSameReport';

const EVERY_MS = 5000;   // the same pace as the live count (SelfTestProgress)
/** The host will start a turn of the Brain by itself: the autopilot's wake, or the report of a finished self-test. */
export const turnIsDue = (wake: string | null | undefined) => wake === 'pending' || wake === 'report';

/** The host's own word on the newest self-test's wake (one cache entry). It is read again only while a turn is due. */
export function useSelfTestWake(workspaceId: string, evaluation: string | null, enabled = true) {
  const revision = useApiAuthRevision();
  return useQuery({ queryKey: ['designer-autopilot', revision, workspaceId, evaluation], retry: false, enabled,
    queryFn: ({ signal }) => readAutopilot(workspaceId, signal),
    refetchInterval: current => turnIsDue(current.state.data?.wake) ? EVERY_MS : false });
}

/** The turn the platform starts when a self-test ends reaches the open page through here, whatever else the page shows: no request of the
 * person's announces it. When the test this page saw running ends, the report is read, then whether a turn is due. While one is, the
 * conversation is read again at the live count's pace, and once more after the host says it is not: the host clears its mark only after it
 * has started the turn, so that last read finds it, and the page then follows it (Studio's turn on screen). */
export function useSelfTestEnd(workspaceId: string) {
  const revision = useApiAuthRevision();
  const cache = useQueryClient();
  const review = useQuery({ queryKey: ['designer-review', revision, workspaceId], retry: false,
    queryFn: ({ signal }) => readReview(workspaceId, signal) });
  const quality = useQualityView(workspaceId, review.data?.spec != null);
  const evaluation = quality.data?.report?.evaluation_id ?? null;
  const wake = useSelfTestWake(workspaceId, evaluation, evaluation !== null);
  const running = Boolean(review.data?.self_test);
  const wasRunning = useRef<{ evaluation: string | null } | null>(null);
  if (running) wasRunning.current = { evaluation: review.data?.self_test?.evaluation_id ?? null };
  useEffect(() => {
    if (!running && wasRunning.current) { const { evaluation: ended } = wasRunning.current; wasRunning.current = null; void readReportAfter(cache, ['quality', revision, workspaceId], ended); }   // the count ended: read the report now
  }, [running]);   // eslint-disable-line react-hooks/exhaustive-deps
  const before = useRef<string | null | undefined>(undefined);   // the report the page had: undefined until its first read
  const waiting = useRef(false);
  const known = quality.data !== undefined;
  useEffect(() => {
    if (!known) return;
    if (before.current !== undefined && before.current !== evaluation) waiting.current = true;   // a self-test ended while the page was open
    before.current = evaluation;
  }, [known, evaluation]);
  const due = turnIsDue(wake.data?.wake), readAt = wake.data ? wake.dataUpdatedAt : 0;
  useEffect(() => {
    if (!readAt || (!due && !waiting.current)) return;
    waiting.current = due;
    // a repeated read joins one that is still on its way; the last one must be newer than the turn's start
    void cache.invalidateQueries({ queryKey: ['designer-history', revision, workspaceId] }, { cancelRefetch: !due });
  }, [readAt, due, cache, revision, workspaceId]);
  // The self-test the build card promised, or the Brain's turn on why it did not start: the platform starts either by itself. While one is
  // due, and once more when it is not any more, the conversation and the live count are read again.
  // The review card says it as well (`test.due`), and it is read again after a build: a page whose Tests read is from before the build would
  // otherwise learn of the test only when it is over.
  const reviewDue = review.data !== undefined && testOf(review.data).due === true;
  const starts = reviewDue || quality.data?.self_test_due === true, qualityAt = quality.dataUpdatedAt;
  const started = useRef(false), read = useRef(false);
  const settled = !review.isPending && !quality.isLoading;
  useEffect(() => {
    if (!settled) return;
    const opened = !read.current;   // what the page opened with was read together: nothing of it is asked again
    read.current = true;
    if (opened) { started.current = starts; return; }
    if (!starts && !started.current) return;
    started.current = starts;
    for (const key of ['designer-history', 'designer-review']) void readAgain(cache, [key, revision, workspaceId]);
  }, [settled, qualityAt, starts, cache, revision, workspaceId]);
  const says = quality.data?.self_test_due === true;
  useEffect(() => { if (reviewDue && settled && !says) void readAgain(cache, ['quality', revision, workspaceId]); }, [reviewDue, settled]);   // eslint-disable-line react-hooks/exhaustive-deps
  // the test runs now, however the page learned of it: the line of its start is in the conversation
  const ran = useRef<boolean | undefined>(undefined);   // undefined until the first read: a test already running then is in the conversation read with it
  const reviewed = review.data !== undefined;
  useEffect(() => {
    if (!reviewed) return;
    if (running && ran.current === false) void readAgain(cache, ['designer-history', revision, workspaceId]);
    ran.current = running;
  }, [reviewed, running, cache, revision, workspaceId]);
}
