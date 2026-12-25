import { useQuery } from '@tanstack/react-query';
import { readQuality } from '../api/qualityClient';
import type { QualitySelfTest, QualityView } from '../api/generated';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useText } from '../i18n';
import { withParts } from './ui/withParts';
import '../chat/bidi.css';
import './SelfTestState.css';

const UNEXPECTED_STOP = 'the platform met an unexpected problem while running the test; this says nothing about your agent';
/** The host's fixed sentences for a test that did not start (hosts/promised_test.py PLAIN), each said in the person's language. */
const NO_QUESTIONS = 'there are no approved test questions for this agent yet';
const NO_DATA = 'there is no approved test data for this agent yet';

/** P13: an open self-test the host could not start, or could not continue, with the guard's own reason, in plain words:
 * "The self-test has not started: <reason>" or "The self-test stopped: <reason>", and "(still retrying)" while the host
 * retries. The reason is the host's text, shown as written. Nothing is shown when there is no such test. */
export function SelfTestState({ selfTest }: { selfTest: QualitySelfTest | null | undefined }) {
  const t = useText();
  if (!selfTest) return null;
  const sentence = t(selfTest.state === 'not_started' ? 'selftest.notStarted' : 'selftest.stopped');
  const text = selfTest.retrying ? t('selftest.withRetry', { text: sentence }) : sentence;
  // The host's sentence for a drive that failed on an unexpected error (hosts/quality_scan.py UNEXPECTED_STOP; never a class name)
  // is said in the person's language; any other reason is the host's own fixed sentence, shown as written
  const reason = selfTest.reason === UNEXPECTED_STOP ? t('selftest.unexpected') : selfTest.reason === NO_QUESTIONS ? t('selftest.noQuestions')
    : selfTest.reason === NO_DATA ? t('selftest.noData') : selfTest.reason;
  return <p role="status" className="selftest-state" data-state={selfTest.state}>
    {withParts(text, { reason: <span dir="auto" translate="no" className="bidi-auto">{reason}</span> })}</p>;
}

/** The Quality read both the Quality tab and the design page use (one cache entry). While a self-test is being retried it is
 * read again every 10 s, so the words follow the host; while the platform is about to start one, or a turn about it, every 5 s. */
export function useQualityView(workspaceId: string, enabled = true) {
  const revision = useApiAuthRevision();
  return useQuery<QualityView>({ queryKey: ['quality', revision, workspaceId], retry: false, enabled,
    refetchInterval: query => query.state.data?.self_test_due ? 5_000 : query.state.data?.self_test?.retrying ? 10_000 : false,
    queryFn: ({ signal }) => readQuality(workspaceId, signal) });
}
