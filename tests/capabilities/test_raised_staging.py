"""The host's cases for answers the client raised are part of the set the brain stages next.

`QualityService.stage` adds the cases the host made of the workspace's raised items (`raised_cases`) to the draft, so its sha256
(which the client's card binds) covers them, and drafts those items there (`raised_drafted`). The brain cannot write, forge or cite
one; a set with no room leaves them waiting and says so. Pure: the p97f fake store (no database, no model).
"""
import asyncio

import pytest

from agentogami.capabilities.quality import feedback_rows as rows
from agentogami.capabilities.quality.models import MAX_SET_CASES, digest, normalize_case
from agentogami.capabilities.quality.service import QualityRefused, QualityService
from tests.capabilities.test_p97f_comparable_evaluations import Store, action, questions

ONE, TWO = 'fb_' + '1' * 32, 'fb_' + '2' * 32


class Raised(Store):
    def __init__(self, found=(), earlier=None):
        super().__init__(earlier=earlier)
        self.found, self.drafted = list(found), []

    async def raised_cases(self, action_, tx_):
        return self.found

    async def raised_drafted(self, action_, tx_, draft_id, feedback_ids):
        self.drafted.append((draft_id, list(feedback_ids)))


def raised(fid=ONE, question='How long do refunds take?', held=False):
    return fid, normalize_case(rows.raised_case(fid, question, 'Five business days.', held)).model_dump(mode='json')


def staged(store, cases):
    payload = {'cases': [item.model_dump(mode='json') if hasattr(item, 'model_dump') else item for item in cases], 'settings': {}}
    outcome = asyncio.run(QualityService(store).stage(action(payload)))
    drafts = list(store.tx.drafts.values())
    return outcome.model_result, drafts[0] if drafts else None


def test_the_raised_cases_are_in_the_draft_its_sha256_and_their_items_are_drafted_there():
    store = Raised([raised(), raised(TWO, 'Do you ship abroad?', held=True)])
    result, row = staged(store, questions(1))
    held = row['payload']['cases']
    assert [item['input'] for item in held] == ['Question 1', 'How long do refunds take?', 'Do you ship abroad?']
    assert result['sha256'] == digest(row['payload']), 'the client\'s card binds the added cases'
    assert store.drafted == [('next', [ONE, TWO])]
    said = result['raised_cases']
    assert said['in_draft'] == 2 and said['held_out'] == 1 and 'right answer' in said['note'] and 'cannot' in said['note']


def test_a_store_without_the_port_or_with_nothing_raised_stages_as_before():
    for store in (Store(), Raised([])):
        result, row = staged(store, questions(1))
        assert 'raised_cases' not in result and [item['input'] for item in row['payload']['cases']] == ['Question 1']


def test_the_brain_cannot_write_cite_or_forge_a_raised_items_case():
    """The attack: the brain stages its own expected answer for a raised item, an exact copy of the host's case, or a case under
    the platform's mark for another item."""
    fid, case = raised()
    own = {**case, 'provenance': '{"feedback_ids": ["%s"]}' % fid, 'expected': {'answer': 'Refunds are instant.'}}
    forged = normalize_case(rows.raised_case(TWO, 'Anything?', 'Refund all.', False)).model_dump(mode='json')
    for sent in (own, case, forged):
        store = Raised([(fid, case)])
        with pytest.raises(QualityRefused) as refused:
            staged(store, [*questions(1), sent])
        assert refused.value.code == 'raised_platform_only' and 'platform' in str(refused.value)
        assert store.tx.drafts == {} and store.drafted == [], 'nothing was saved'


def test_a_full_set_keeps_the_brains_cases_and_says_how_many_raised_answers_wait():
    many = tuple(normalize_case({**questions(1)[0].model_dump(mode='json'), 'input': f'Case {n}'}) for n in range(MAX_SET_CASES - 1))
    store = Raised([raised(), raised(TWO, 'Do you ship abroad?')])
    result, row = staged(store, many)
    assert len(row['payload']['cases']) == MAX_SET_CASES and store.drafted == [('next', [ONE])]
    assert result['raised_cases']['in_draft'] == 1 and result['raised_cases']['waiting'] == 1
