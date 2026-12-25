"""One way of counting a self-test, in every fact the Brain is given and in every sentence the host writes about one.

Studio counts the questions that got a verdict: "9 of 10 graded tests passed, 2 not graded" (ui/src/components/gradedCounts.ts). A
question with no verdict (a limit stopped it, or the judge could not tell) is neither passed nor failed, so it is never part of the "of".
Given other numbers for the same test, the Brain told the client other numbers than his page did."""
from __future__ import annotations

# The Tests page's words: "could not run" (the test world could not run the case) and "test problem" (any other result it could not use)
_WHY = (('undecided', 'undecided'), ('no_result', 'no result'), ('could_not_run', 'could not run'), ('invalid', 'test problem'))
# A question whose action asks before it is sent, live as in the test: no fault, and a new run would wait in the same way
_WAITS = ("the action waits for the client's confirmation in the live agent too, so the test could not try it: expected, and no fault "
          'of the agent')
# A question whose lookup the self-test's data cannot answer: the agent's own reads of the client's system are not in question
_NO_DATA = ("the self-test's data does not hold what the question asks the client's system for: no fault of the agent, and nothing in it "
            'to repair')


def graded(totals) -> tuple[int, int, int]:
    """(passed, graded, not graded) of a self-test's counts: `passed`, `failed` and `of` (all its questions). Counts from before `failed`
    was kept read as before: every question graded."""
    passed, of, failed = int(totals.get('passed') or 0), int(totals.get('of') or 0), totals.get('failed')
    if failed is None:
        return passed, of, 0
    return passed, passed + int(failed), max(0, of - passed - int(failed))


def said(totals, failed=False, waits=0, no_data=0) -> str:
    """"9 of 12 passed" when every question was graded, else "9 of 10 graded tests passed, 2 not graded (undecided 2)", with why when the
    counts say it. `failed`: also how many failed. `waits`: how many of those with no result wait for the client's confirmation.
    `no_data`: how many of the invalid ones asked for what the self-test's data does not hold."""
    passed, of, rest = graded(totals)
    text = f'{passed} of {of} passed' if not rest else f'{passed} of {of} graded tests passed' if of else 'no test was graded'
    if failed and of:
        text += f', {of - passed} failed'
    if rest:
        left = {**totals, 'no_result': (totals.get('no_result') or 0) - waits,
                'invalid': (totals.get('invalid') or 0) - no_data}
        # `could_not_run` counts some of the invalid ones (those the test data cannot answer are among them, and said below)
        could = min(max((totals.get('could_not_run') or 0) - no_data, 0), left['invalid'])
        left.update(could_not_run=could, invalid=left['invalid'] - could)
        why = ', '.join(f'{label} {left[key]}' for key, label in _WHY if left.get(key))
        text += f', {rest} not graded' + (f' ({why})' if why else '')
        for count, words in ((waits, _WAITS), (no_data, _NO_DATA)):
            if count:
                text += f' because {words}' if count == rest else f'; {count} of them because {words}'
    return text


def asked(totals, safety) -> str:
    """Whose questions were asked, as the words after the counts. Never their sum: beside the counts the Brain read it as a second total."""
    return '' if safety is None else f"; asked: {int(totals.get('of') or 0) - safety} written for this agent + {safety} platform safety cases"
