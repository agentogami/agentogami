import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useEffect, useRef, useState } from 'react';
import { ApiFixError } from '../api/client';
import { readReview } from '../api/designerFlowClient';
import type { RunningWork } from '../api/generated';
import { readAgain } from '../api/readAgain';
import { readImprovement, readWeekly, readWeeklyAlerts, switchWeekly } from '../api/improvementClient';
import { randomKey } from '../chat/api';
import { useApiAuthRevision } from '../hooks/useApiAuthRevision';
import { useTestRuns } from '../hooks/useHeaderTest';
import { pressWaits, useSelfTestPress } from '../store/selfTestPress';
import { useQualityView } from './SelfTestState';
import { VersionCard } from './VersionCard';
import { money } from './money';
import { Badge, Button } from './ui/primitives';
import { useLanguage, useText, type MessageKey } from '../i18n';
import './SpecReviewCard.css';
import '../chat/bidi.css';

/** 04.99: the Improve control, the versions waiting for you, and the weekly check's alerts. What each trigger would do comes
 * from the host's stored facts; the button hands the designer a fixed request and never improves anything itself. A version is
 * tried, approved or declined only by the person, on its own card. */
const results = ['failed', 'indeterminate', 'invalid'];
/** The host's fixed reasons of the Improve decision (agentogami/capabilities/quality/triggers.py), in the page's language; any other
 * reason is shown as the host wrote it. */
const reasons = new Map<string, MessageKey>([
  ['The latest self-test ran on the current test set, so this agent can be improved now.', 'quality.improve.reason.ready'],
  ['The test questions changed after this version was last tested. Test it again before an improvement.', 'quality.improve.reason.baseline'],
  ['This version has not been tested yet.', 'quality.improve.reason.untested'],
  ['The self-test of this version has finished, but not every question got a grade, so there is no full result to improve from yet. You can still tell the Brain what to change.', 'quality.improve.reason.partGraded'],
  ['An improvement is already running.', 'quality.improve.reason.running'],
  ['There is no built agent to improve yet.', 'quality.improve.reason.noBuild'],
  ['There is no approved test set yet.', 'quality.improve.reason.noSet'],
  ['A self-test is already running.', 'quality.improve.reason.selfTest'],
  ['The latest self-test graded none of its answers, so there is nothing to improve from yet. Run the self-test again.', 'quality.improve.reason.nothingGraded'],
]);

/** NET-NEW (presentation only): how often the panel reads again while it shows running work. The work the platform does right after a self-test
 * (it looks into what failed) is no turn of the conversation and moves nothing `GET …/next` says, so only this read tells when it has ended. */
const WORK_MS = 10_000;

/** NET-NEW (presentation only): how long "Start improving" waits after a self-test ends. The platform's own look into the failed questions
 * starts a moment after the test is over, and a read made in that moment says that nothing runs. */
const SETTLE_MS = 3_000;

/** Each kind of running work by its own name: what the platform does by itself is never called a round that somebody started. */
const WORK_WORDS = { improvement: 'improvement', self_test: 'selfTest', diagnosis: 'diagnosis', test_questions: 'testQuestions' } as const satisfies Record<RunningWork['kind'], string>;

/** What the engine recorded as running (`ImprovementState.running`), as one sentence with when it started, in the page's language. */
function runningSentence(t: ReturnType<typeof useText>, language: string, running: RunningWork): string {
  const key = `quality.improve.running.${WORK_WORDS[running.kind]}` as const;
  const date = running.started_at ? new Date(running.started_at) : null;
  if (date === null || Number.isNaN(date.getTime())) return t(`${key}NoTime`);
  const when = date.toLocaleString(language === 'en' ? undefined : language);
  return t(key, { when });
}

export function ImprovementPanel({ workspaceId, onAsk }: { workspaceId: string; onAsk: (text: string) => void }) {
  const t = useText();
  const { language } = useLanguage();
  // the weekly check's money as money in the person's language ("$24.47", Persian digits in Persian), never "USD 24.47"
  const cash = (micro: number, currency: string) => money(micro, currency, language === 'en' ? undefined : language);
  const revision = useApiAuthRevision();
  const cache = useQueryClient();
  const key = ['improvement', revision, workspaceId] as const;
  const alerts = useQuery({ queryKey: ['improvement-alerts', revision, workspaceId], retry: false,
    queryFn: ({ signal }) => readWeeklyAlerts(workspaceId, signal) });
  const [asked, setAsked] = useState(false);
  // the self-test the build card promised is about to start by itself: said here, and nothing else is offered meanwhile
  const starting = useQualityView(workspaceId).data?.self_test_due === true;
  // While a self-test runs the host refuses an improvement, and the read above may be from before it: the button waits from the person's
  // press on, as "Run the self-test again" does (the same press and the same review read; store/selfTestPress.ts).
  const review = useQuery({ queryKey: ['designer-review', revision, workspaceId], retry: false,
    queryFn: ({ signal }) => readReview(workspaceId, signal) });
  const pressed = useSelfTestPress(workspaceId);
  const waits = pressWaits(pressed, review.dataUpdatedAt);
  const testing = useTestRuns(workspaceId, review.data);
  // a self-test's own end is said by `testing` below, so nothing is asked on a clock while one runs
  const state = useQuery({ queryKey: key, retry: false, queryFn: ({ signal }) => readImprovement(workspaceId, signal),
    refetchInterval: current => current.state.data?.running && !testing ? WORK_MS : false });
  const wasTesting = useRef(false);
  useEffect(() => {
    if (wasTesting.current && !testing) void readAgain(cache, ['improvement', revision, workspaceId]);
    wasTesting.current = testing;
  }, [testing, cache, revision, workspaceId]);
  // set in the same render in which the test is first seen over, so nothing can be pressed in between
  const [tested, setTested] = useState(testing);
  const [settling, setSettling] = useState(false);
  if (tested !== testing) { setTested(testing); if (!testing) setSettling(true); }
  useEffect(() => {
    if (!settling) return;
    const timer = window.setTimeout(() => { void readAgain(cache, ['improvement', revision, workspaceId]).then(() => setSettling(false)); }, SETTLE_MS);
    return () => window.clearTimeout(timer);
  }, [settling, cache, revision, workspaceId]);
  const weeklyKey = ['quality-weekly', revision, workspaceId] as const;
  const weekly = useQuery({ queryKey: weeklyKey, retry: false, queryFn: ({ signal }) => readWeekly(workspaceId, signal) });
  const [switching, setSwitching] = useState(false);
  const [switchFailed, setSwitchFailed] = useState(false);
  const toggle = async (on: boolean) => {
    setSwitching(true); setSwitchFailed(false);
    try { await switchWeekly(workspaceId, on, `weekly-${on ? 'on' : 'off'}-${randomKey()}`, weekly.data?.offer ?? null); }
    catch { setSwitchFailed(true); }
    finally { setSwitching(false); void cache.invalidateQueries({ queryKey: weeklyKey }); void cache.invalidateQueries({ queryKey: key }); }
  };
  if (state.isError && state.error instanceof ApiFixError && [403, 404].includes(state.error.status)) return null;
  if (state.isError && state.error instanceof DOMException) return null;
  if (state.isError) return <section className="spec-review quality-section" aria-label="Improve your agent">
    <p role="alert">{t('quality.improve.error')}</p><Button onClick={() => void state.refetch()}>{t('quality.retry')}</Button></section>;
  const data = state.data;
  if (!data) return null;
  const decision = data.improve;
  const reasonKey = reasons.get(decision.reason);
  // A start the engine recorded as running is the panel's sentence, with its start time, and nothing can be started meanwhile.
  const running = data.running ?? null;
  // a built agent that was never tested has no approved test set yet: the designer writes it and runs the first self-test, so the panel
  // says and offers what the Go live card does for it (one sentence, "Test my agent first"), never a "Start improving" that cannot start
  const untested = decision.action === 'nothing' && reasonKey === 'quality.improve.reason.noSet';
  const testFirst = decision.action === 'evaluate_baseline' || untested;
  const reason = running ? runningSentence(t, language, running) : waits !== null ? null   // the pressed button's own place says that the test starts
    : testing ? t('quality.improve.reason.selfTest') : starting ? t('quality.improve.reason.starting') : untested ? t('review.built.untestedAsk')
    // the read is from while the test ran, or from the moment before the platform's own look into it
    : settling && (reasonKey === 'quality.improve.reason.ready' || reasonKey === 'quality.improve.reason.selfTest') ? null : reasonKey ? t(reasonKey) : decision.reason;
  const runningNote = running || testing ? reason : waits !== null ? t('quality.rerun.starting') : null;   // while a self-test holds the build's testing budget the host refuses a round too
  const candidates = data.candidates ?? [];
  const label = testFirst ? t('quality.improve.testFirst') : t('quality.improve.start');
  const ask = () => { setAsked(true); onAsk(testFirst ? t('quality.improve.baselineRequest') : t('quality.improve.request'));
    void cache.invalidateQueries({ queryKey: key }); };
  return <section className="spec-review quality-section" aria-label="Improve your agent">
    <h3>{t('quality.improve.title')}</h3>
    {reason && <p role="status" dir="auto" className="bidi-auto">{reason}</p>}
    <div className="spec-review-actions">
      <Button disabled={running !== null || waits !== null || testing || settling || starting || !(testFirst || decision.action === 'start_improvement') || asked} onClick={ask}>{label}</Button>
    </div>
    <p>{data.weekly_scheduled ? t('quality.improve.weekly') : t('quality.improve.noWeekly')}</p>
    {/* the offer is one weekly run of the approved set (at most the card's cap); with no approved set nothing is sized */}
    {weekly.data && (weekly.data.on || weekly.data.offer) && <div className="spec-review-actions">
      <Button disabled={switching} onClick={() => void toggle(!weekly.data.on)}>{weekly.data.on ? t('quality.improve.weeklyOff')
        : t('quality.improve.weeklyOn', { amount: cash(weekly.data.offer?.amount ?? 0, weekly.data.offer?.currency ?? '') })}</Button>
    </div>}
    {weekly.data && !weekly.data.on && weekly.data.card_cap && !weekly.data.offer && <p>{t('quality.improve.weeklyNoSet')}</p>}
    {/* what one weekly run usually costs, beside the cap the button or the switch shows */}
    {weekly.data?.usual && (weekly.data.on ? weekly.data.cap : weekly.data.offer) && <p>{t('quality.improve.weeklyUsual', {
      usual: cash(weekly.data.usual.amount, weekly.data.usual.currency),
      cap: cash((weekly.data.on ? weekly.data.cap : weekly.data.offer)?.amount ?? 0, weekly.data.usual.currency) })}</p>}
    {switchFailed && <p role="alert">{t('quality.improve.weeklyError')}</p>}
    {candidates.length > 0 && <section aria-label="Versions made for you">
      <h4>{t('quality.improve.versionsMade')}</h4>
      {candidates.map((item, index) => data.baseline_evaluation_id && <VersionCard key={item.candidate_id}
        workspaceId={workspaceId} task={item.task} candidateId={item.candidate_id} baseline={data.baseline_evaluation_id}
        running={runningNote} onRefused={() => void cache.invalidateQueries({ queryKey: key })}
        label={`Version ${String.fromCharCode(65 + index)}`}
        title={t('quality.version.letter', { letter: String.fromCharCode(65 + index) })} />)}
    </section>}
    {(alerts.data ?? []).length > 0 && <section aria-label="Weekly check alerts">
      <h4>{t('quality.improve.alerts')}</h4>
      <ul>{(alerts.data ?? []).map(alert => <li key={alert.evaluation_id}>{alert.new_failures.map(item =>
        <span key={item.id}><span dir="auto" className="bidi-auto">{item.name}</span> <Badge mark tone="warning">{language !== 'en' && results.includes(item.result)
          ? t(`quality.result.${item.result}` as MessageKey) : item.result}</Badge> </span>)}</li>)}</ul>
    </section>}
  </section>;
}
