/** Why a finished self-test graded none of its answers, and the words each place says it with. The one place that chooses them: the
 * header, the Tests panel's cards, its notice, the dock, and Advanced (Checks and Tests) all ask here, so one state reads one way.
 * No imports, so the header's own decision (nextStep.ts) and its node test can use it.
 *
 * From each case's stored reason (the host's report, never the designer's words): `could_not_run` when the test world could not run
 * any of them, `stopped` when a limit or a payment stop ended cases before their verdict, `no_verdict` when the questions were answered
 * and the automatic checker could not judge them. */
export type Ungraded = 'could_not_run' | 'stopped' | 'no_verdict';

export type TestCounts = {
  passed: number | null; of: number | null;
  /** answers that failed; null or absent (an older host): every case that did not pass reads as graded, as before */
  failed?: number | null;
  /** the cases the test world could not run (the report's `untested`) */
  untested?: number | null;
  /** the cases stopped before their verdict (`totals.incomplete`) */
  stopped?: number | null;
  /** the host's own reading, when it sends one (the review card's `test.ungraded`): it wins */
  ungraded?: Ungraded | null;
};

/** Why nothing was graded, or null when the test graded at least one answer (or there is nothing to read). */
export function ungradedOf(counts: TestCounts): Ungraded | null {
  if (counts.ungraded) return counts.ungraded;
  const { passed, of, failed } = counts;
  if (of === null || of <= 0 || passed === null || failed === null || failed === undefined || passed + failed > 0) return null;
  if ((counts.untested ?? 0) >= of) return 'could_not_run';
  return (counts.stopped ?? 0) > 0 ? 'stopped' : 'no_verdict';
}

type Words = { key: string; vars: Record<string, number> };
/** `fact`: the header's short fact; `dock`: the dock's line; `card`: the Tests panel's sentence (with what can be done); `notice`: the
 * line under the conversation when the self-test has just finished. */
export type Place = 'fact' | 'dock' | 'card' | 'notice';

const KEYS: Record<Ungraded, Record<Place, string>> = {
  could_not_run: { fact: 'strip.fact.notRun', dock: 'dock.done.notRun', card: 'review.built.notRun', notice: 'studio.selfTestDoneNotRun' },
  stopped: { fact: 'strip.fact.notFinished', dock: 'dock.done.notFinished', card: 'review.built.notFinished', notice: 'studio.selfTestDoneStopped' },
  no_verdict: { fact: 'strip.fact.notJudged', dock: 'dock.done.notJudged', card: 'review.built.notJudged', notice: 'studio.selfTestDoneNotJudged' },
};

/** The words of a test that graded nothing, at `place`, for its `of` questions. */
export function ungradedWords(why: Ungraded, of: number, place: Place): Words {
  // the older sentences name the count `of` (and `n` for those not graded); the new ones `n`, so a count of one reads in the singular
  return { key: KEYS[why][place], vars: { of, n: of } };
}

/** The stops whose reason the header and the Tests panel's notice say where the person looks (the Quality tab says every one): the
 * report's `incomplete_reason`, one sentence each, the same one the Quality tab shows after "Stopped early:". */
const STOPS: Record<string, string> = { judge_refused: 'quality.stop.judge_refused' };

/** The sentence of a self-test's stop reason, or null when it has none to say here. */
export function stopWords(reason: string | null | undefined): { key: string; vars: Record<string, number> } | null {
  return reason && STOPS[reason] ? { key: STOPS[reason], vars: {} } : null;
}

/** The header's facts that say what was not graded, or why: on a phone, where the other facts wait for a wider screen, these stay,
 * so "4 of 4 graded tests passed" never reads as a clean pass without its "· 13 not graded". */
export const KEEP_ON_PHONE: ReadonlySet<string> = new Set(['strip.fact.testsGraded', 'strip.fact.notJudged', 'strip.fact.notFinished',
  'strip.fact.notRun', ...Object.values(STOPS)]);

/** The engine's own lines under "Why it was not graded" that are its internal words (capabilities/quality/grading.py,
 * hosts/quality_starter.py, capabilities/quality/reporting.py), each as one plain sentence; any other line is said as before. */
const CASE_LINES: Record<string, string> = {
  'answer or criteria requires an independent judge': 'quality.whyLine.noChecker',
  'evaluation was closed before this attempt started': 'quality.whyLine.closed',
  'scheduled case has no result': 'quality.whyLine.notAsked',
};

/** The plain sentence of one stored reason line of a case, or null when the line is not one of the engine's internal words. */
export function caseLineWords(line: string): { key: string; vars: Record<string, number> } | null {
  return CASE_LINES[line.trim()] ? { key: CASE_LINES[line.trim()], vars: {} } : null;
}
