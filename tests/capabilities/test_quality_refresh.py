"""04.99 triggers: T04.99g the weekly refresh recomputes only what the client approved as unchanged code.

Pure. Real record_cases/generate_cases output is refreshed against a new sample.
"""
import json

import pytest

from agentogami.adapters.sql import SqlResult
from agentogami.capabilities.quality import generation, triggers
from agentogami.capabilities.quality.generation import Computation, RecordQuestion
from agentogami.capabilities.quality.models import normalize_case
from agentogami.capabilities.quality.refresh import refresh_plan

COUNT = RecordQuestion(input='How many orders are in this sample?', computation=Computation(operation='count'))
TOTAL = RecordQuestion(input='What is the sample total?', computation=Computation(operation='sum', field='total'))
OLD = SqlResult(True, rows=({'id': 1, 'total': '10'}, {'id': 2, 'total': '5'}), columns=('id', 'total'))
NEW = SqlResult(True, rows=({'id': 1, 'total': '10'}, {'id': 2, 'total': '5'}, {'id': 3, 'total': '7'}),
                columns=('id', 'total'))


def approved():
    return [case.model_dump(mode='json') for case in generation.record_cases(
        OLD, source_id='read-1', tile='orders', questions=(COUNT, TOTAL))]


def written(source, text, expected=None):
    case = {'kind': 'question', 'input': text, 'expected': expected or {'answer': 'x'}, 'difficulty': 'hard',
            'source': source, 'provenance': 'approved:' + text, 'tile': 'faq', 'privacy': 'normal'}
    if source == 'feedback':  # 05.55: a feedback case cites its items and is sensitive (CaseDraft)
        case.update(provenance=json.dumps({'feedback_ids': ['fb_' + '1' * 32]}), privacy='sensitive')
    return case


def test_weekly_refresh_reuses_only_approved_answer_computation():
    cases = approved()
    plan = refresh_plan(cases, (COUNT, TOTAL), NEW, source_id='read-2', tile='orders')
    assert not plan.needs_the_client and plan.ask == () and plan.confirm == ()
    fresh = {item.previous_input: normalize_case(item.case) for item in plan.recomputed}
    # The answer comes from the NEW sample by the same closed code, never from a model.
    assert fresh[COUNT.input].expected.answer == '3' and fresh[TOTAL.input].expected.answer == '22'
    assert json.loads(fresh[COUNT.input].provenance)['sample_sha256'] != json.loads(cases[0]['provenance'])['sample_sha256']
    assert cases[0]['expected']['answer'] == '2'                       # the old case version is never edited


def test_a_changed_question_or_computation_asks_again():
    cases = approved()
    changed = RecordQuestion(input=COUNT.input, computation=Computation(operation='sum', field='total'))
    plan = refresh_plan(cases, (changed, TOTAL), NEW, source_id='read-2', tile='orders')
    assert [item.previous_input for item in plan.ask] == [COUNT.input]
    assert [item.previous_input for item in plan.recomputed] == [TOTAL.input]       # the unchanged one still reuses
    reworded = RecordQuestion(input='Count the orders.', computation=Computation(operation='count'))
    assert [item.previous_input for item in refresh_plan(cases, (reworded, TOTAL), NEW, source_id='r',
            tile='orders').ask] == [COUNT.input]
    assert refresh_plan(cases, (), NEW, source_id='r', tile='orders').recomputed == ()    # nothing approved: nothing reused


def test_changed_code_identity_asks_again(monkeypatch):
    cases = approved()
    monkeypatch.setattr('agentogami.capabilities.quality.refresh._ANSWER_CODE_SHA256', 'e' * 64)
    plan = refresh_plan(cases, (COUNT, TOTAL), NEW, source_id='r', tile='orders')
    assert plan.recomputed == () and len(plan.ask) == 2


def test_a_forged_computation_claim_is_not_reused():
    cases = approved()
    forged = dict(cases[0])
    forged['provenance'] = json.dumps({**json.loads(cases[0]['provenance']), 'computation_sha256': 'f' * 64},
                                      sort_keys=True)
    plan = refresh_plan([forged], (COUNT,), NEW, source_id='r', tile='orders')
    assert plan.recomputed == () and len(plan.ask) == 1
    garbage = dict(cases[0], provenance='not json')
    assert len(refresh_plan([garbage], (COUNT,), NEW, source_id='r', tile='orders').ask) == 1


def test_a_case_whose_question_text_or_stated_code_differs_from_its_approved_computation_asks_again():
    cases = approved()
    reworded = dict(cases[0], input='A different question entirely?')
    stated = dict(cases[0], provenance=json.dumps({**json.loads(cases[0]['provenance']),
                                                   'computation_code_sha256': 'e' * 64}, sort_keys=True))
    for odd in (reworded, stated):
        plan = refresh_plan([odd], (COUNT,), NEW, source_id='r', tile='orders')
        assert plan.recomputed == () and len(plan.ask) == 1


def test_model_written_expectations_are_confirmed_again_and_client_cases_are_carried():
    cases = [written('knowledge', 'Where do you ship?'), written('scenario', 'Scenario one.'),
             written('synthetic', 'Made up.'), written('client', 'The client wrote this.'),
             written('feedback', 'A client-confirmed comment.')]
    plan = refresh_plan(cases, (), NEW, source_id='r', tile='orders')
    assert [item.previous_input for item in plan.confirm] == ['Where do you ship?', 'Scenario one.', 'Made up.']
    assert plan.carried == ('The client wrote this.', 'A client-confirmed comment.')
    assert plan.needs_the_client and plan.recomputed == ()


def test_generated_set_provenance_wrapper_is_read_too():
    """generate_cases wraps the record provenance (source_provenance); a refresh of a generated set still reuses."""
    import asyncio

    async def resolve(action, source):
        return approved()
    request = generation.GenerationRequest(workspace_id='w', draft_id='d', expected_revision=None,
        sources=(generation.SourceRef(kind='sql', source_id='read-1', sha256='a' * 64, tile='orders'),), tiles=('orders',))
    payload = asyncio.run(generation.generate_cases(None, request, resolve=resolve))
    real = [case for case in payload['cases'] if case['source'] == 'real_data']
    plan = refresh_plan(real, (COUNT, TOTAL), NEW, source_id='read-2', tile='orders')
    assert len(plan.recomputed) == 2 and plan.ask == ()


# --- triggers ---------------------------------------------------------------------------------------

def facts(**changes):
    return triggers.TriggerFacts(**{'has_committed_build': True, 'current_set_sha256': 'a' * 64,
        'baseline_set_sha256': 'a' * 64, **changes})


@pytest.mark.parametrize('kind,changes,action', [
    ('improve', {}, 'start_improvement'),
    ('improve', {'improvement_running': True}, 'nothing'),
    ('improve', {'baseline_set_sha256': 'b' * 64}, 'evaluate_baseline'),
    ('improve', {'baseline_set_sha256': None}, 'evaluate_baseline'),
    ('improve', {'has_committed_build': False}, 'nothing'),
    ('improve', {'current_set_sha256': None}, 'nothing'),
    ('new_set_version', {}, 'nothing'),
    ('new_set_version', {'baseline_set_sha256': 'b' * 64}, 'evaluate_baseline'),
    ('weekly', {}, 'nothing'),
    ('weekly', {'weekly_schedule_approved': True}, 'run_weekly_check'),
    ('weekly', {'weekly_schedule_approved': True, 'has_committed_build': False}, 'nothing'),
])
def test_triggers_say_what_to_do_and_never_retarget_a_running_improvement(kind, changes, action):
    assert triggers.decide(kind, facts(**changes)).action == action


def test_only_new_failures_are_alerted():
    card = {'failures': [{'id': '1' * 64, 'name': 'Old failure', 'result': 'failed', 'tile': 'orders'},
                         {'id': '2' * 64, 'name': 'New failure', 'result': 'indeterminate', 'tile': 'orders'}]}
    assert [item.name for item in triggers.new_failures(card, {'Old failure'})] == ['New failure']
    assert triggers.new_failures(card, {'Old failure', 'New failure'}) == ()
