import { useQuery } from '@tanstack/react-query';
import { readReview } from '../api/designerFlowClient';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useText } from '../i18n';
import { useHeaderTest } from '../hooks/useHeaderTest';
import { useQualityView } from './SelfTestState';
import './RunActivity.css';

// NET-NEW (presentation only): how often the conversation asks again while a self-test runs. The review card already polls the
// same read (3 s untested, 15 s otherwise); this keeps a re-test of a tested build moving too.
const EVERY_MS = 5000;

/** Owner request 2026-10-21 (live timeline; product-ux.md 05.13,  "Testing your agent: 12 of 40"). The self-test starts only
 * after the designer's turn has completed (hosts/quality_starter.py require_source_completed), so it is not a step of that turn:
 * it is its own row at the end of the design conversation. The count is the review card's `self_test` (journal facts the host reads,
 * hosts/quality_progress.py), the same cache entry the review card reads, never the designer's words. Nothing shows without it.
 * It is not a live region: the count moves every few seconds and would talk over the conversation. */
export function SelfTestProgress({ workspaceId, finished = [] }: { workspaceId: string;
  /** the self-tests whose result line the conversation shows: this row's test among them is over, and the row goes with it */
  finished?: readonly string[] }) {
  const revision = useApiAuthRevision();
  const t = useText();
  const query = useQuery({ queryKey: ['designer-review', revision, workspaceId], retry: false,
    queryFn: ({ signal }) => readReview(workspaceId, signal),
    refetchInterval: current => current.state.data?.self_test ? EVERY_MS : false });
  // The review card's own P13 line ("The self-test stopped: ...") reads the same Quality view: when it says the test stopped (or never
  // started) nothing drives the job any more, so no count is shown beside it. Same cache entry as SpecReviewCard's.
  const quality = useQualityView(workspaceId, query.data?.spec != null);
  // the header's own number, so the two never disagree; the review card's only until the header has read one
  const header = useHeaderTest(workspaceId);
  const run = header.known ? header.count : query.data?.self_test;
  if (!run || quality.data?.self_test || (run.evaluation_id && finished.includes(run.evaluation_id))) return null;
  return <div className="run-activity selftest-progress" data-mode="working">
    <p className="run-activity-now"><span className="run-now-mark" aria-hidden="true" />
      {/* every question was asked, and answers wait for the checker: the count would stand still for minutes, so the phase is named */}
      <span>{run.done === run.total || run.checking ? t('selftest.checking') : t('selftest.running', { done: run.done, total: run.total })}</span></p>
    <progress className="selftest-bar" aria-label={t('selftest.runningName')} value={run.done} max={run.total} />
  </div>;
}
