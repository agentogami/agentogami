"""One way of counting a self-test, in every fact the Brain is given and in every sentence the host writes about one.

Studio counts the questions that got a verdict: "9 of 10 graded tests passed, 2 not graded" (ui/src/components/gradedCounts.ts). A
question with no verdict (a limit stopped it, or the judge could not tell) is neither passed nor failed, so it is never part of the "of".
Given other numbers for the same test, the Brain told the client other numbers than his page did."""
from __future__ import annotations

_WHY = (('undecided', 'undecided'), ('no_result', 'no result'), ('invalid', 'invalid'))


def graded(totals) -> tuple[int, int, int]:
    """(passed, graded, not graded) of a self-test's counts: `passed`, `failed` and `of` (all its questions). Counts from before `failed`
    was kept read as before: every question graded."""
    passed, of, failed = int(totals.get('passed') or 0), int(totals.get('of') or 0), totals.get('failed')
    if failed is None:
        return passed, of, 0
    return passed, passed + int(failed), max(0, of - passed - int(failed))


def said(totals, failed=False) -> str:
    """"9 of 12 passed" when every question was graded, else "9 of 10 graded tests passed, 2 not graded (undecided 2)", with why when the
    counts say it. `failed`: also how many failed."""
    passed, of, rest = graded(totals)
    text = f'{passed} of {of} passed' if not rest else f'{passed} of {of} graded tests passed' if of else 'no test was graded'
    if failed and of:
        text += f', {of - passed} failed'
    if rest:
        why = ', '.join(f'{label} {totals[key]}' for key, label in _WHY if totals.get(key))
        text += f', {rest} not graded' + (f' ({why})' if why else '')
    return text
