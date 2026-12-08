"""The platform's client-request cases are part of every set the brain stages, and the brain cannot write, edit or drop one.

`QualityService.stage` adds the cases the host recorded for the workspace (`client_request_cases`, the independent writer's) to
the draft, so its sha256 (which the approval binds) covers them; a case the brain sends with that mark is refused, a change cannot
name one in `removes` (only the client's own retire card drops one), and a full set refuses rather than leave one out. Each guard is
tested by its attack. Pure: the store is the p97f fake (no database, no model).
"""
import asyncio

import pytest

from agentogami.capabilities.quality.models import MAX_SET_CASES, digest, normalize_case
from agentogami.capabilities.quality.service import ChangeCarry, QualityRefused, QualityService
from tests.capabilities.test_p97f_comparable_evaluations import Store, action, questions

QUOTE = 'writes a personal first email for each person'


def platform_case(question='Please write the first email for Priya Shah at Brightwell.', quote=QUOTE):
    return normalize_case({'kind': 'question', 'input': question, 'expected': {'criteria': ['Gives the email itself.']},
                           'difficulty': 'medium', 'source': 'client_request', 'quote': quote,
                           'provenance': "the client's own words", 'tile': 'purpose', 'privacy': 'normal'}).model_dump(mode='json')


class Writer(Store):
    """The p97f store with the host's recorded client-request cases (and the writer's note in words)."""
    def __init__(self, recorded=(), note=None, earlier=None):
        super().__init__(earlier=earlier)
        self.recorded, self.note = list(recorded), note

    async def client_request_cases(self, action_, tx_):
        return self.recorded, self.note


def staged(store, cases, removes=None):
    payload = {'cases': [item.model_dump(mode='json') if hasattr(item, 'model_dump') else item for item in cases],
               'settings': {}, **({'removes': removes} if removes else {})}
    outcome = asyncio.run(QualityService(store).stage(action(payload)))
    rows = list(store.tx.drafts.values())
    return outcome.model_result, rows[0] if rows else None


def test_the_recorded_client_request_cases_are_in_the_draft_and_its_sha256():
    case = platform_case()
    result, row = staged(Writer([case]), questions(1, 2))
    held = row['payload']['cases']
    assert [item['input'] for item in held] == ['Question 1', 'Question 2', case['input']]
    assert held[2] == case and result['sha256'] == digest(row['payload']), 'the approval of the draft covers the added case'
    added = result['client_request_cases']
    assert added['in_draft'] == 1 and "the client's own words" in added['note'] and 'cannot' in added['note']


def test_the_writers_note_reaches_the_brain_when_it_added_nothing():
    note = 'The case writer did not run: the testing budget on the build card cannot hold it.'
    result, row = staged(Writer([], note=note), questions(1))
    assert result['client_request_cases'] == {'in_draft': 0, 'note': note}
    assert [item['input'] for item in row['payload']['cases']] == ['Question 1']


def test_a_store_without_the_port_stages_as_it_always_did():
    result, row = staged(Store(), questions(1))
    assert 'client_request_cases' not in result and [item['input'] for item in row['payload']['cases']] == ['Question 1']


def test_the_brain_cannot_write_a_client_request_case_not_even_an_exact_copy():
    """The attack: the brain stages its own case under the platform's mark, a forged quote, or a copy of the real one."""
    store = Writer([platform_case()])
    for sent in (platform_case('Is batch 1 approved yet?', quote='I approve every batch before anything goes out'),
                 platform_case()):
        with pytest.raises(QualityRefused) as refused:
            staged(store, [*questions(1), sent])
        assert refused.value.code == 'client_request_platform_only' and 'platform' in str(refused.value)
        assert store.tx.drafts == {}, 'nothing was saved'


def test_a_change_cannot_remove_a_client_request_case_by_id_or_question():
    case = platform_case()
    current = ChangeCarry([case, *[item.model_dump(mode='json') for item in questions(1)]])
    for named in (digest(case), case['input']):
        store = Writer([case], earlier=current)
        with pytest.raises(QualityRefused) as refused:
            staged(store, questions(2), removes=[named])
        assert refused.value.code == 'client_request_kept' and 'transition_quality_case' in str(refused.value)
        assert store.tx.drafts == {}


def test_a_carried_client_request_case_stays_in_a_change_even_when_nothing_is_recorded_now():
    case = platform_case()
    current = ChangeCarry([case, *[item.model_dump(mode='json') for item in questions(1)]])
    result, row = staged(Writer([], earlier=current), questions(2))
    assert case in row['payload']['cases'] and result['client_request_cases']['in_draft'] == 1


def test_a_full_set_is_refused_rather_than_leave_a_client_request_case_out():
    many = tuple(normalize_case({**questions(1)[0].model_dump(mode='json'), 'input': f'Case {n}'}) for n in range(MAX_SET_CASES))
    store = Writer([platform_case()])
    with pytest.raises(QualityRefused) as refused:
        staged(store, many)
    assert refused.value.code == 'client_request_room' and store.tx.drafts == {}
    result, row = staged(Writer([platform_case()]), many[:MAX_SET_CASES - 1])
    assert len(row['payload']['cases']) == MAX_SET_CASES and result['client_request_cases']['in_draft'] == 1
