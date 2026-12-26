"""Live check 2026-11-24 (Stack 1): the review card's "Not ready: ..." lines are sentences the host writes, and a Persian page showed
them in English. Every fixed sentence the host can put there is a row of Studio's phrase table (ui/src/components/hostPhrases.ts), which
has its Persian message; a sentence added here without a row fails this test, not the page."""
import pathlib

from agentogami.hosts import brain_designer

TABLE = (pathlib.Path(__file__).resolve().parents[2] / 'ui/src/components/hostPhrases.ts').read_text(encoding='utf-8')


def _in_table(sentence: str) -> bool:
    # the table writes a sentence in single or double quotes, and an apostrophe of a single-quoted one escaped
    return any(f'{quote}{sentence.replace(chr(39), chr(92) + chr(39)) if quote == chr(39) else sentence}{quote}' in TABLE for quote in ("'", '"'))


def test_every_gate_sentence_the_host_writes_has_a_row_in_the_phrase_table():
    sentences = [*brain_designer._FAILING.values(), brain_designer._SAFETY_UNJUDGED, brain_designer._NOT_GRADED, 'not tested yet', 'Accept the carried test results']
    assert [text for text in sentences if not _in_table(text)] == []


class _Report:
    """The phase report as `_can_approve` reads it: the entry check."""
    def __init__(self, entered, why):
        self._entered, self._why = entered, tuple(why)

    def can_enter(self, phase):
        return self._entered, self._why


def _gates(**missed):
    names = brain_designer.GATES
    raw = {name: name not in missed for name in names}
    failing = [brain_designer._FAILING[name] for name in names if name in missed]
    return type('Gates', (), {'eligible': False, 'gates': raw, 'failing': failing})()


def test_d780_the_approval_blockers_are_the_earlier_steps_only_never_a_gate_line():
    """The test's gates are a report on the card (`gates.failing`), never a reason the approval waits."""
    assert brain_designer.DesignerFlow._can_approve(_Report(True, []), _gates(safety=1, easy=1, regressions=1)) == (True, [])
    blockers = brain_designer.DesignerFlow._can_approve(_Report(False, ['The design changed after it was built']), _gates(easy=1))
    assert blockers == (False, ['The design changed after it was built'])
