import type { MessageKey } from '../i18n';
import { restWords, ungradedOf, ungradedWords, type Ungraded } from './testWords';

/** A self-test's counts as a person reads them: the cases that got a verdict (passed or failed) are the graded ones; a case a limit
 * stopped before its verdict, or one with no verdict, is not graded, and never counted as an answer that did not pass. `failed` is
 * the report's own count of answers that failed (`totals.failed`, the review card's `gates.failed`, the strip's `test.failed`); an
 * older host that sends none reads as before: every case graded. `untested`: the cases the test could not run, in neither count. */
export type Graded = { passed: number; graded: number; failed: number; notGraded: number };

export function gradedCounts(passed: number, of: number, failed: number | null | undefined, untested = 0): Graded {
  if (failed === null || failed === undefined || !Number.isFinite(failed) || failed < 0) {
    return { passed, graded: of - untested, failed: Math.max(0, of - untested - passed), notGraded: 0 };
  }
  const notGraded = Math.max(0, of - untested - passed - failed);
  return { passed, graded: passed + failed, failed, notGraded };
}

/** Whether a finished test ended before it had asked or judged every question. A question that ran and got no verdict, or that the test data
 * holds nothing for, is no such stop: the test did all it could. */
export const testStopped = (gates: { incomplete?: number; incomplete_reason?: string | null } | null | undefined, test: { stopped?: boolean }): boolean =>
  Boolean(gates?.incomplete_reason) || (gates?.incomplete ?? 0) > 0 || test.stopped === true;

type Say = (key: MessageKey, vars?: Record<string, string | number>) => string;
type Num = (value: number) => string;

/** "1 not graded · 8 could not run": the questions with no verdict, each by its reason (testWords.ts `restWords`); '' when every one has one. */
export function restLine(say: Say, num: Num, notGraded: number, couldNotRun: number): string {
  return restWords(notGraded, couldNotRun).map(words => say(words.key as MessageKey, { n: num(words.vars.n) })).join(' · ');
}

/** A test's counts in one short line, wherever a list shows them (before and after, by kind, by part): "9 of 10 graded passed · 2 not
 * graded", "9 of 12 passed" when every question was graded, and only the rest when none was (never "0 of 0 passed"). */
export function gradedLine(say: Say, num: Num, totals: { passed: number; of: number; failed?: number | null; could_not_run?: number }): string {
  const untested = totals.could_not_run ?? 0;
  const { passed, graded, notGraded } = gradedCounts(totals.passed, totals.of, totals.failed, untested);
  const rest = restLine(say, num, notGraded, untested);
  if (rest === '') return say('quality.passedOf', { passed: num(passed), of: num(graded) });
  return graded === 0 ? rest : `${say('quality.passedOfRan', { passed: num(passed), graded: num(graded) })} · ${rest}`;
}

/** The review and Go live cards' sentence of a finished test, by its counts: with every case graded, the sentence as before; with
 * cases a stop left not graded and no answer that failed, that the test could not finish (there is nothing to fix yet: run the rest); with both,
 * the graded count and the rest said plainly. `state`: the card's `issues` (some gate missed) or `passed`. */
export function builtTestLine(say: Say, num: Num, state: 'issues' | 'passed', test: { passed: number; of: number; failed: number | null | undefined;
  untested: number; ungraded?: Ungraded | null; stopped: boolean }): string {
  const { passed, of, failed, untested } = test;
  // a test that graded nothing says why, in the one wording every place uses (testWords.ts)
  const why = ungradedOf({ passed, of, failed, untested, ungraded: test.ungraded });
  if (why !== null) return notRunLine(say, num, why, of);
  const counts = gradedCounts(passed, of, failed, untested);
  const rest = restLine(say, num, counts.notGraded, untested);
  if (rest === '') return say(state === 'issues' ? 'review.built.issues' : 'review.built.passed', { passed: num(passed), of: num(of) });
  // only a test that stopped early could not finish; a question it could not run or grade is said by its own reason
  if (state === 'issues' && counts.failed === 0 && untested === 0 && test.stopped) return say('review.built.notFinished', { n: num(counts.notGraded), of: num(of) });
  return say(state === 'issues' && counts.failed > 0 ? 'review.built.issuesGraded' : 'review.built.passedGraded', { passed: num(passed), graded: num(counts.graded), rest });
}

/** The Tests panel's sentence of a test none of whose cases has a result (`not_run`): why, from the host's `ungraded`; an older host's
 * card without one reads as before ("could not run"). `say` and `num` are the page's text and number formatters. */
export function notRunLine(say: (key: MessageKey, vars?: Record<string, string | number>) => string, num: (value: number) => string,
  ungraded: Ungraded | null | undefined, of: number): string {
  const words = ungradedWords(ungraded ?? 'could_not_run', of, 'card');
  return say(words.key as MessageKey, Object.fromEntries(Object.entries(words.vars).map(([name, value]) => [name, num(value)])));
}
