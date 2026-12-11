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

/** The review and Go live cards' sentence of a finished test, by its counts: with every case graded, the sentence as before; with
 * cases not graded and no answer that failed, that the test could not finish (there is nothing to fix yet: run the rest); with both,
 * the graded count and the rest said plainly. `state`: the card's `issues` (some gate missed) or `passed`. */
export function builtTestWords(state: 'issues' | 'passed', passed: number, of: number, failed: number | null | undefined):
  { key: 'review.built.issues' | 'review.built.issuesGraded' | 'review.built.notFinished' | 'review.built.passed' | 'review.built.passedGraded';
    vars: Record<string, number> } {
  const counts = gradedCounts(passed, of, failed);
  if (counts.notGraded === 0) return { key: state === 'issues' ? 'review.built.issues' : 'review.built.passed', vars: { passed, of } };
  if (state === 'issues' && counts.failed === 0) return { key: 'review.built.notFinished', vars: { n: counts.notGraded, of } };
  return { key: state === 'issues' ? 'review.built.issuesGraded' : 'review.built.passedGraded',
    vars: { passed, graded: counts.graded, n: counts.notGraded } };
}
