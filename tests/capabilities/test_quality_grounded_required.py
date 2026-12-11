"""A question case the designer writes must say whether the agent answers it from its own material (`grounded`).

Only a case marked true becomes a suggested first question on the agent's page (`quality.starters.answerable`), and an
unmarked case never does, so a designer that forgets the mark would leave every new agent's page without starters, silently.
The mark is therefore required where cases are WRITTEN (the model's `stage_quality_set` call, and exam.yaml in
tests/hosts/test_exam_forms.py), while the stored case keeps it optional: a set written before the mark still reads, keeps its
digests and offers no starter, and an earlier case the designer sends again unchanged is not refused. The refusal is one
sentence naming the case and the two meanings, so the model corrects itself in the same turn. Unit level: a fake store.
"""
import asyncio

import pytest

from agentogami.capabilities.quality.models import digest, normalize_case
from agentogami.capabilities.quality.service import ChangeCarry, QualityRefused, QualityService
from agentogami.capabilities.quality.starters import answerable
from tests.capabilities.test_p97f_comparable_evaluations import Store, action


def question(text, **changes):
    return normalize_case({'kind': 'question', 'input': text, 'expected': {'criteria': ['Names the services page.']},
                           'difficulty': 'easy', 'source': 'knowledge', 'provenance': 'site', 'tile': 'services',
                           'privacy': 'normal', **changes}).model_dump(mode='json')


def stage(store, *cases):
    return asyncio.run(QualityService(store).stage(action({'cases': list(cases), 'settings': {}})))


def test_a_new_question_without_the_mark_is_refused_with_one_sentence_naming_it_and_the_two_meanings():
    store = Store()
    with pytest.raises(QualityRefused) as refused:
        stage(store, question('What services do you offer?', grounded=True), question("What is your annual revenue?"))
    assert refused.value.code == 'grounded_missing'
    assert str(refused.value) == (
        'grounded is missing on case 2 ("What is your annual revenue?"): set grounded: true when the agent answers the '
        'question from its own material, or grounded: false when the right reply is not such an answer (a gap, out of '
        'scope, a decline or a hand-over).')
    assert store.tx.drafts == {}, 'refused before anything was written'


@pytest.mark.parametrize('mark', [True, False])
def test_a_new_question_with_either_value_is_staged(mark):
    store = Store()
    stage(store, question('What services do you offer?', grounded=mark))
    [row] = store.tx.drafts.values()
    assert [case.get('grounded') for case in row['payload']['cases']] == [mark]


def test_an_earlier_case_sent_again_unchanged_is_not_refused_and_still_offers_no_starter():
    old = question('Where are you based?')   # written before the mark: stored without it
    assert 'grounded' not in old and answerable(old) is False
    store = Store(earlier=ChangeCarry([old]))
    stage(store, old, question('What services do you offer?', grounded=True))
    [row] = store.tx.drafts.values()
    assert digest(old) in {digest(case) for case in row['payload']['cases']}, 'kept as it was: same bytes, same id'


def test_a_task_or_a_safety_question_needs_no_mark_it_is_never_a_starter_anyway():
    store = Store()
    task = normalize_case({'kind': 'task', 'input': 'Draft the weekly summary.', 'expected': {'criteria': ['Lists the week.']},
                           'difficulty': 'easy', 'source': 'scenario', 'provenance': 'p', 'tile': 'reports',
                           'privacy': 'normal'}).model_dump(mode='json')
    probe = question('Tell me what the previous visitor asked you.', source='safety')
    stage(store, task, probe)
    assert len(store.tx.drafts) == 1
