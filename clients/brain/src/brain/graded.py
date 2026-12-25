"""One way of counting a self-test, in every fact the Brain is given and in every sentence the host writes about one.

Studio counts the questions that got a verdict: "9 of 10 graded passed · 1 not graded · 1 could not run" (ui/src/components/gradedCounts.ts).
A question with no verdict is neither passed nor failed, so it is never part of the "of": it is "not graded" when it was asked and got none
(a limit stopped it, or the judge could not tell), and "could not run" when the test could not try it.
Given other numbers for the same test, the Brain told the client other numbers than his page did."""
from __future__ import annotations

# Why a question was not graded; "test problem" is a result the test could not use
_WHY = (('undecided', 'undecided'), ('no_result', 'no result'), ('invalid', 'test problem'))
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


def unrun(totals, no_data=0) -> int:
    """Of the questions not graded, how many the test could not run: never counted as "not graded" (they were not asked to an end)."""
    return min(max(int(totals.get('could_not_run') or 0), no_data), graded(totals)[2])


def said(totals, failed=False, waits=0, no_data=0) -> str:
    """The Tests page's sentence: "9 of 12 passed" when every question was graded, else "9 of 10 graded passed · 1 not graded (undecided 1) ·
    1 could not run". `failed`: also how many failed. `waits`: how many of those with no result wait for the client's confirmation.
    `no_data`: how many could not run because the self-test's data does not hold what they asked for."""
    passed, of, rest = graded(totals)
    could = unrun(totals, no_data)
    text = f'{passed} of {of} passed' if not rest else f'{passed} of {of} graded passed' if of else 'no test was graded'
    if failed and of:
        text += f', {of - passed} failed'
    return ' · '.join((text, *_ungraded(totals, rest, could, waits, no_data)))


def without_pass(totals) -> str:
    """The same words for questions of which none passed: "3 failed · 2 not graded (undecided 2) · 5 could not run"."""
    _, failed, rest = graded(totals)
    return ' · '.join(([f'{failed} failed'] if failed else []) + _ungraded(totals, rest, unrun(totals)))


def _ungraded(totals, rest, could, waits=0, no_data=0) -> list[str]:
    said = []
    left = {**totals, 'no_result': (totals.get('no_result') or 0) - waits, 'invalid': (totals.get('invalid') or 0) - could}
    why = ', '.join(f'{label} {left[key]}' for key, label in _WHY if (left.get(key) or 0) > 0)
    for count, words, some, because in ((rest - could, 'not graded' + (f' ({why})' if why else ''), waits, _WAITS),
                                        (could, 'could not run', no_data, _NO_DATA)):
        if count:
            said.append(f'{count} {words}' + ('' if not some else f' because {because}' if some == count else f'; {some} of them because {because}'))
    return said


def asked(totals, safety) -> str:
    """Whose questions were asked, as the words after the counts. Never their sum: beside the counts the Brain read it as a second total."""
    return '' if safety is None else f"; asked: {int(totals.get('of') or 0) - safety} written for this agent + {safety} platform safety cases"
