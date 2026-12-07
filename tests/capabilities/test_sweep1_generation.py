"""Bug-class sweep 1, P64/P67: one bad entry of a source no longer ends the whole generation, and what a draft could not hold
is said, not dropped.

G6 run 1 (P64): one bad item aborted the whole batch. In propose_cases it was worse than a refusal: an exception out of a
WRITE tool is an uncertain outcome, so the brain read "Tool outcome unavailable" and the run went to reconciliation. Here:
an uploaded file with one entry that is not a case keeps the others and names the bad one by place; more than 100 entries
are counted; cases past the 50-case target are counted (P67: "drops silently"); a source with nothing valid, or any source
that cannot be read, still fails closed and now as a named refusal that wrote nothing."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from agentogami.capabilities.quality.generation import (GeneratedPayload, GenerationRequest, MAX_CASES, MAX_LEFT_OUT, SourceRef,
    generate_cases)
from agentogami.capabilities.quality.generation_sources import SourceCases, knowledge_cases, upload_cases
from agentogami.capabilities.quality.service import QualityRefused
from agentogami.contracts import OutcomeKind, ToolOutcome

GOOD = {'kind': 'question', 'input': 'What is the returns policy?', 'expected': {'answer': 'Fourteen days'},
        'difficulty': 'easy', 'source': 'client', 'provenance': 'upload', 'tile': 'returns', 'privacy': 'normal'}


def _entry(number):
    return {**GOOD, 'input': f'Question {number}?'}


def test_an_upload_with_one_bad_entry_keeps_the_others_and_names_the_bad_one_by_place():
    cases = upload_cases([_entry(1), {'kind': 'question'}, _entry(3)], source_id='attachment-1')
    assert isinstance(cases, SourceCases) and len(cases) == 2
    assert [case.input for case in cases] == ['Question 1?', 'Question 3?']
    assert cases.skipped == ('entry 2 is not a valid test case',)
    assert all(case.source == 'client' for case in cases)
    # the same entries as a plain valid upload: no notes
    assert upload_cases([_entry(1)], source_id='attachment-1').skipped == ()


def test_an_upload_of_more_than_100_entries_keeps_100_and_counts_the_rest():
    cases = upload_cases([_entry(n) for n in range(130)], source_id='attachment-1')
    assert len(cases) == 100 and cases.skipped == ('30 entries after the first 100 were left out',)


def test_a_source_with_nothing_valid_still_fails_closed():
    with pytest.raises(ValueError, match='invalid quality case'):
        upload_cases([{'kind': 'question'}, 'not an entry'], source_id='attachment-1')
    with pytest.raises(ValueError, match='invalid quality source result'):
        upload_cases({'not': 'a list'}, source_id='attachment-1')
    assert len(upload_cases([], source_id='attachment-1')) == 0


def test_a_knowledge_passage_that_cannot_be_a_case_is_skipped_by_place_and_never_by_its_text():
    good = {'question': 'When can I return it?', 'passage': 'Returns within 14 days.', 'citation': 'https://shop.test/returns'}
    cases = knowledge_cases([good, {'question': 'x', 'passage': 'SECRET-PASSAGE-TEXT'}], source_id='ingest-1', tile='returns')
    assert len(cases) == 1 and cases.skipped == ('passage 2 cannot be made into a test case',)
    assert 'SECRET-PASSAGE-TEXT' not in json.dumps(cases.skipped)
    with pytest.raises(ValueError, match='invalid quality knowledge source'):
        knowledge_cases([{'question': 'x'}], source_id='ingest-1', tile='returns')


def _request(*sources, tiles=('returns',)):
    return GenerationRequest(workspace_id='w', draft_id='d', expected_revision=0, sources=sources, tiles=tiles)


UPLOAD = SourceRef(kind='upload', source_id='attachment-1', sha256='b' * 64)


def test_generation_carries_what_the_sources_left_out_and_what_the_ceiling_cut():
    async def resolve(action, source):
        return SourceCases([_case(n) for n in range(60)], ['entry 61 is not a valid test case'])
    payload = asyncio.run(generate_cases(None, _request(UPLOAD), resolve=resolve))
    assert isinstance(payload, GeneratedPayload) and isinstance(payload, dict)
    assert set(payload) == {'cases', 'settings'}, 'the notes are not part of the draft'
    assert len(payload['cases']) == MAX_CASES
    assert payload.left_out == ('attachment-1: entry 61 is not a valid test case',
                                f'10 more cases from the sources were left out: a draft holds at most {MAX_CASES} cases')
    json.dumps(payload)          # still the plain bytes the pin compares


def _case(number):
    return upload_cases([_entry(number)], source_id='attachment-1')[0].model_dump(mode='json')


def test_a_plain_source_list_and_a_small_upload_say_nothing_extra():
    async def plain(action, source):
        return [_case(1), _case(2)]
    payload = asyncio.run(generate_cases(None, _request(UPLOAD), resolve=plain))
    assert payload.left_out == () and len(payload['cases']) == 12      # 2 cases + the 10-axis checklist, never padded


def test_a_long_list_of_notes_is_cut_with_its_count():
    async def resolve(action, source):
        return SourceCases([_case(1)], [f'entry {n} is not a valid test case' for n in range(40)])
    payload = asyncio.run(generate_cases(None, _request(UPLOAD), resolve=resolve))
    assert len(payload.left_out) == MAX_LEFT_OUT + 1 and payload.left_out[-1] == f'and {40 - MAX_LEFT_OUT} more'


# the host's answer ------------------------------------------------------------------------------------------------------
def _host(proposal, monkeypatch):
    from agentogami.hosts.quality import _BoundQuality
    monkeypatch.setattr(_BoundQuality, 'live', lambda self, action: SimpleNamespace(deps=SimpleNamespace(identity=object())))
    return _BoundQuality(host=None, registry=None, spec_ref=None, generation=SimpleNamespace(proposal=proposal))


def _action():
    args = {'workspace_id': 'w', 'draft_id': 'd', 'expected_revision': None, 'sources': [], 'tiles': ['returns']}
    return SimpleNamespace(prepared=SimpleNamespace(args=args))


class _Service:
    def __init__(self):
        self.staged = []

    async def stage(self, action, *, kind, payload):
        self.staged.append(payload)
        receipt = {'workspace_id': 'w', 'draft_id': 'd', 'revision': 0, 'sha256': 'a' * 64, 'state': 'draft'}
        return ToolOutcome.success(receipt=receipt, model_result=receipt)


def _proposing(payload):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def proposal(action, request, *, identity, verify):
        yield payload
    return proposal


def test_the_tool_answer_lists_what_was_left_out_and_the_stored_receipt_is_unchanged(monkeypatch):
    payload = GeneratedPayload(cases=[], settings={})
    payload.left_out = ('attachment-1: entry 2 is not a valid test case',)
    service = _Service()
    outcome = asyncio.run(_host(_proposing(payload), monkeypatch).propose(_action(), service))
    assert outcome.kind is OutcomeKind.SUCCESS and service.staged == [payload]
    assert outcome.model_result['left_out'] == ['attachment-1: entry 2 is not a valid test case']
    assert 'left_out' not in outcome.receipt, 'the stored receipt is what a lost reply replays'
    clean = asyncio.run(_host(_proposing(GeneratedPayload(cases=[], settings={})), monkeypatch).propose(_action(), _Service()))
    assert 'left_out' not in clean.model_result


def test_a_source_that_cannot_be_read_is_a_named_refusal_that_wrote_nothing(monkeypatch):
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def refusing(action, request, *, identity, verify):
        raise ValueError('invalid quality source result')
        yield
    service = _Service()
    with pytest.raises(QualityRefused) as refused:
        asyncio.run(_host(refusing, monkeypatch).propose(_action(), service))
    assert 'invalid quality source result' in str(refused.value) and 'nothing was saved' in str(refused.value)
    assert service.staged == [], 'the draft was never staged'

    @asynccontextmanager
    async def leaking(action, request, *, identity, verify):
        raise ValueError('/srv/private/path/file.csv: PASSWORD=hunter2')
        yield
    with pytest.raises(QualityRefused) as refused:
        asyncio.run(_host(leaking, monkeypatch).propose(_action(), service))
    assert 'hunter2' not in str(refused.value) and 'a source could not be turned into test cases' in str(refused.value)


def test_the_refusal_reaches_the_brain_as_a_no_effect_failure_not_an_uncertain_write():
    from agentogami.capabilities.quality.generation_tools import make_generation_tool

    class Service:
        async def propose(self, action):
            raise QualityRefused('propose_cases was refused, nothing was saved: invalid quality case. Fix it.')
    binding = make_generation_tool(Service(), idempotency_window_s=60)
    outcome = asyncio.run(binding.fn(object(), object()))
    assert outcome.kind is OutcomeKind.NO_EFFECT_FAILURE and 'nothing was saved' in outcome.model_result
