import type { MessageKey } from '../i18n';
import { ungradedOf, ungradedWords, type Ungraded } from './testWords';

/** A self-test's counts as a person reads them: the cases that got a verdict (passed or failed) are the graded ones; a case a limit
 * stopped before its verdict, or one with no verdict, is not graded, and never counted as an answer that did not pass. `failed` is
 * the report's own count of answers that failed (`totals.failed`, the review card's `gates.failed`, the strip's `test.failed`); an
 * older host that sends none reads as before: every case graded. */
export type Graded = { passed: number; graded: number; failed: number; notGraded: number };

export function gradedCounts(passed: number, of: number, failed: number | null | undefined, untested = 0): Graded {
  if (failed === null || failed === undefined || !Number.isFinite(failed) || failed < 0) {
    return { passed, graded: of - untested, failed: Math.max(0, of - untested - passed), notGraded: 0 };
  }
  const notGraded = Math.max(0, of - untested - passed - failed);
  return { passed, graded: passed + failed, failed, notGraded };
}

/** A test's counts in one short line, wherever a list shows them (before and after, by kind, by part): "9 of 10 graded passed · 2 not
 * graded", "9 of 12 passed" when every question was graded, and "Not graded: 2" when none was (never "0 of 0 passed"). `untested`:
 * how many the test world could not run, said beside the count under their own words, never among the ones not graded. */
export function gradedLine(say: (key: MessageKey, vars?: Record<string, string | number>) => string, num: (value: number) => string,
  totals: { passed: number; of: number; failed?: number | null }, untested = 0): string {
  const { passed, graded, notGraded } = gradedCounts(totals.passed, totals.of, totals.failed, untested);
  const apart = untested > 0 ? say('quality.untested.count', { n: num(untested) }) : '';
  if (apart && graded === 0 && notGraded === 0) return apart;
  const counted = notGraded === 0 ? say(apart ? 'quality.passedOfRan' : 'quality.passedOf', { passed: num(passed), of: num(graded), graded: num(graded) })
    : graded === 0 ? say('quality.notGradedCount', { n: num(notGraded) })
    : say('quality.passedOfGradedNone', { passed: num(passed), graded: num(graded), n: num(notGraded) });
  return apart ? `${counted} · ${apart}` : counted;
}

/** The review and Go live cards' sentence of a finished test, by its counts: with every case graded, the sentence as before; with
 * cases not graded and no answer that failed, that the test could not finish (there is nothing to fix yet: run the rest); with both,
 * the graded count and the rest said plainly. `state`: the card's `issues` (some gate missed) or `passed`. */
export function builtTestWords(state: 'issues' | 'passed', passed: number, of: number, failed: number | null | undefined,
  ungraded: Ungraded | null = null): { key: MessageKey; vars: Record<string, number> } {
  // a test that graded nothing says why, in the one wording every place uses (testWords.ts)
  const why = ungradedOf({ passed, of, failed, ungraded });
  if (why !== null) return ungradedWords(why, of, 'card') as { key: MessageKey; vars: Record<string, number> };
  const counts = gradedCounts(passed, of, failed);
  if (counts.notGraded === 0) return { key: state === 'issues' ? 'review.built.issues' : 'review.built.passed', vars: { passed, of } };
  if (state === 'issues' && counts.failed === 0) return { key: 'review.built.notFinished', vars: { n: counts.notGraded, of } };
  return { key: state === 'issues' ? 'review.built.issuesGraded' : 'review.built.passedGraded',
    vars: { passed, graded: counts.graded, n: counts.notGraded } };
}

/** The Tests panel's sentence of a test none of whose cases has a result (`not_run`): why, from the host's `ungraded`; an older host's
 * card without one reads as before ("could not run"). `say` and `num` are the page's text and number formatters. */
export function notRunLine(say: (key: MessageKey, vars?: Record<string, string | number>) => string, num: (value: number) => string,
  ungraded: Ungraded | null | undefined, of: number): string {
  const words = ungradedWords(ungraded ?? 'could_not_run', of, 'card');
  return say(words.key as MessageKey, Object.fromEntries(Object.entries(words.vars).map(([name, value]) => [name, num(value)])));
}
