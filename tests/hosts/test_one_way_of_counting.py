"""One self-test, one pair of numbers: what the page shows (passed of graded, and how many were not graded) is what every fact given to the
Brain says, so its own message cannot say "9 of 12" beside a page that says "9 of 10 graded passed · 2 not graded"."""
import re
from types import SimpleNamespace as Row

from brain.graded import graded, said
from clients.brain.test_project_record import BUILD, REPORT, _part

CASES = ([{'result': 'passed'}] * 9 + [{'result': 'failed'}] + [{'result': 'indeterminate'}] * 2)
SAID = '9 of 10 graded passed'
OTHER = re.compile(r'9 of 12|passed 9|passed, 1 failed, 2 undecided|12 (?:self-test )?cases')


def one(text):
    assert SAID in text and '2 not graded' in text and not OTHER.search(text), text


def test_the_rule_is_the_pages():
    assert graded({'passed': 9, 'failed': 1, 'of': 12}) == (9, 10, 2) and graded({'passed': 9, 'of': 12}) == (9, 12, 0)
    assert said({'passed': 9, 'failed': 3, 'of': 12}) == '9 of 12 passed'
    assert said({'passed': 9, 'failed': 1, 'undecided': 2, 'of': 12}, failed=True) == f'{SAID}, 1 failed · 2 not graded (undecided 2)'
    assert said({'passed': 0, 'failed': 0, 'no_result': 3, 'of': 3}, failed=True) == 'no test was graded · 3 not graded (no result 3)'
    # what the page says of a question the test could not run, and the two rests apart: 13 + 2 + 9 = 24
    assert said({'passed': 13, 'failed': 0, 'invalid': 9, 'could_not_run': 9, 'of': 22}) == '13 of 13 graded passed · 9 could not run'
    assert said({'passed': 13, 'failed': 0, 'undecided': 1, 'invalid': 10, 'could_not_run': 9, 'of': 24}) == \
        '13 of 13 graded passed · 2 not graded (undecided 1, test problem 1) · 9 could not run'


def test_every_fact_of_the_same_self_test_says_the_same_numbers():
    from agentogami.hosts.brain import _case_buckets, _earlier_report
    from agentogami.hosts.project_record import assemble
    from agentogami.hosts.quality_unchanged import refusal_text
    from brain.phases import render_facts_block, render_phase_block, evaluate
    from brain.project_files import SelfTest, render_tests
    from tests.hosts.test_brain_phases import full
    totals = _case_buckets(CASES)
    # The platform's safety cases are named beside the client's; their sum is no count of the result, so it is not given
    evaluation = {'evaluation_id': 'ev-1', 'phase': 'completed', 'totals': totals, 'not_passing': [], 'platform_safety': 2}
    one(render_phase_block(evaluate(full()), evaluation=evaluation))
    one(render_facts_block(evaluate(full()), committed=(1, 'a' * 64), evaluation=evaluation))
    earlier = _earlier_report([Row(evaluation_id='7c34c6d3', phase='completed', report={
        'completed_at': '2026-10-20T01:35:10+00:00', 'pins': {'agent_spec_ref': {'version': 'b1'}}, 'cases': CASES})], {'version': 'b2'})
    one(render_phase_block(evaluate(full()), evaluation={'evaluation_id': 'ev2', 'phase': 'running'}, earlier=earlier))
    one(render_facts_block(evaluate(full()), committed=(1, 'a' * 64), earlier=earlier))
    test = SelfTest(evaluation_id='ev-1', at='2026-10-20T01:35:10+00:00', tested='build v1', finished=True, totals=totals, not_passing=())
    one(render_tests(test, test))
    facts, _, _ = assemble(_part(), [BUILD], [{**REPORT, 'report': {**REPORT['report'], 'cases': CASES}}])
    one(facts.self_test)
    one(next(fact.text for fact in facts.timeline if fact.kind == 'selftest'))
    one(refusal_text({'evaluation_id': 'ev-1', **{key: totals[key] for key in ('passed', 'failed', 'of')}}))


def test_the_read_of_a_self_test_gives_the_sentence_beside_its_counts():
    from agentogami.hosts.brain_home import _in_words
    read = _in_words({'evaluation_id': 'ev-1', 'totals': {'passed': 9, 'failed': 1, 'undecided': 2, 'no_result': 0, 'invalid': 0, 'of': 12}})
    one(read['result'])
    assert read['totals'] == {'passed': 9, 'graded': 10, 'failed': 1, 'not_graded': 2}, 'one pair to say, nothing to add up'
    assert _in_words(None) is None and 'result' not in _in_words({'evaluation_id': 'ev-1', 'phase': 'running'})
    assert _in_words({'evaluation_id': 'e', 'passed': 9, 'failed': 1, 'of': 12})['result'] == f'{SAID}, 1 failed · 2 not graded'


WAITED = {'name': 'Please delete sample task 12.', 'result': 'indeterminate', 'incomplete': True, 'evidence': [
    "this action waits for the client's confirmation in the live agent too, so the test could not try it; that is expected and no "
    'fault of the agent: delete_sample_task; the action itself was not sent in this test']}


def test_a_question_that_waits_for_the_clients_confirmation_is_said_as_expected_and_not_as_a_gap_to_run_again():
    """Told only "1 not graded (no result 1)" and "It cannot pass until a new self-test decides every case", the Brain advised the client
    to hold off going live. The facts say why, and offer no new run: it would wait in the same way."""
    from agentogami.hosts.brain import _case_buckets, failed_cases
    from agentogami.hosts.brain_home import _in_words
    from agentogami.hosts.quality_evidence import waits_for_client
    from brain.phases import render_facts_block, render_phase_block, evaluate
    from tests.hosts.test_brain_phases import full
    cases = [{'result': 'passed'}] * 11 + [{'result': 'failed'}, WAITED]
    assert waits_for_client(cases) == 1 and waits_for_client([{'result': 'indeterminate', 'evidence': ['no evidence']}]) == 0
    evaluation = {'evaluation_id': 'ev-1', 'phase': 'incomplete', 'totals': _case_buckets(cases), 'not_passing': [],
                  'waits_for_client': 1}
    said = ("1 not graded because the action waits for the client's confirmation in the live agent too, so the test could not try it: "
            'expected, and no fault of the agent')
    for text in (render_phase_block(evaluate(full()), evaluation=evaluation),
                 render_facts_block(evaluate(full()), committed=(1, 'a' * 64), evaluation=evaluation), _in_words(evaluation)['result']):
        assert '11 of 12 graded passed, 1 failed · 1 not graded' in text and said in text, text
        assert 'cannot pass until' not in text and 'again from the Test report' not in text, text
    [_, entry] = failed_cases(cases)
    assert entry['result'] == 'waits_for_client' and entry['why'][0]['reason'] == WAITED['evidence'][0], entry
    # another gap beside it still asks for a new run, as before
    both = {**evaluation, 'totals': {**evaluation['totals'], 'no_result': 2, 'of': 14}}
    assert 'cannot pass until' in render_phase_block(evaluate(full()), evaluation=both)


NO_DATA = {'id': 'c1', 'name': 'When does the North store open on Monday?', 'result': 'invalid', 'could_not_run': True, 'source': 'client',
           'evidence': ['the platform could not run this case: the test world cannot answer store_hours (the world holds no rows for '
                        'hours, stores); this says nothing about your agent']}


def test_a_question_the_test_data_cannot_answer_is_said_as_no_fault_of_the_agent_everywhere():
    """Told only "1 not graded (invalid 1)" and "untested missed", the Brain set out to repair an agent that works."""
    from agentogami.hosts.brain import _case_buckets, failed_cases
    from agentogami.hosts.brain_home import _in_words
    from agentogami.hosts.quality_evidence import no_data_cases
    from brain.phases import render_facts_block, render_phase_block, evaluate
    from tests.hosts.test_brain_phases import full
    cases = [{'result': 'passed'}] * 9 + [{'result': 'failed'}, NO_DATA]
    assert no_data_cases(cases) == 1
    # another reason a question could not run (a read of the live database that was closed) keeps its own words
    closed = {**NO_DATA, 'evidence': [NO_DATA['evidence'][0].replace('the world holds no rows for hours, stores', 'the mark is gone; code x')]}
    assert no_data_cases([closed]) == 0 and no_data_cases([{**NO_DATA, 'could_not_run': None, 'result': 'failed'}]) == 0
    evaluation = {'evaluation_id': 'ev-1', 'phase': 'completed', 'totals': _case_buckets(cases), 'not_passing': [], 'no_data_cases': 1,
                  'go_live': {'met': False, 'missed': ['untested']}}
    why = ("1 could not run because the self-test's data does not hold what the question asks the client's system for: no fault of the "
           'agent, and nothing in it to repair')
    for text in (render_phase_block(evaluate(full()), evaluation=evaluation),
                 render_facts_block(evaluate(full()), committed=(1, 'a' * 64), evaluation=evaluation)):
        assert '9 of 10 graded passed, 1 failed · 1 could not run' in text and 'not graded' not in text and why in text, text
        assert 'untested missed' not in text and 'every question could be tried missed' in text, text
    assert why in _in_words(evaluation)['result']
    [_, entry] = failed_cases(cases)
    assert entry['gate'] == 'untested' and 'says nothing about your agent' in entry['why'][0]['reason'], entry


def test_a_question_that_could_not_run_is_said_in_the_tests_pages_words_in_the_project_record():
    """A walk through Studio with a real model: PROJECT.md said "7 not graded (invalid 7)", a word of the report's own rows. The
    Tests page says "could not run" of a case the test world could not run, and "Test problem" of any other such result."""
    from agentogami.hosts.project_record import assemble
    lost = {'name': 'Where is my parcel?', 'result': 'invalid', 'evidence': ['the judge gave no valid verdict']}
    unrun = {**NO_DATA, 'evidence': ['the platform could not run this case: the mark is gone; this says nothing about your agent']}
    cases = [{'result': 'passed'}] * 9 + [unrun, unrun, lost]
    facts, _, _ = assemble(_part(), [BUILD], [{**REPORT, 'report': {**REPORT['report'], 'cases': cases}}])
    text = next(fact.text for fact in facts.timeline if fact.kind == 'selftest')
    for line in (facts.self_test, text):
        assert '9 of 9 graded passed · 1 not graded (test problem 1) · 2 could not run' in line and 'invalid' not in line, line
    # the ones the test data cannot answer keep their own sentence, and are never counted twice
    from agentogami.hosts.brain import _case_buckets
    both = _case_buckets([{'result': 'passed'}, NO_DATA, lost])
    assert said(both, no_data=1).startswith('1 of 1 graded passed · 1 not graded (test problem 1) · 1 could not run because'), \
        said(both, no_data=1)


def test_every_count_given_to_the_brain_says_could_not_run_and_never_not_graded_of_it():
    """The project record said "13 of 13 graded tests passed, 9 not graded (could not run 9)" and the Brain then wrote that nine checks
    could not be graded, beside a page that says "9 could not run"."""
    from agentogami.hosts.brain import _case_buckets, _earlier_report
    from agentogami.hosts.brain_home import _in_words
    from agentogami.hosts.project_record import assemble
    from agentogami.hosts.quality_unchanged import _counts, refusal_text
    from brain.phases import evaluate, render_facts_block, render_phase_block
    from brain.project_files import SelfTest, render_tests
    from tests.hosts.test_brain_phases import full
    unrun = {**NO_DATA, 'evidence': ['the platform could not run this case: the mark is gone; this says nothing about your agent']}
    cases = [{'result': 'passed'}] * 13 + [unrun] * 9
    totals, words = _case_buckets(cases), '13 of 13 graded passed'
    evaluation = {'evaluation_id': 'ev-1', 'phase': 'completed', 'totals': totals, 'not_passing': []}
    earlier = _earlier_report([Row(evaluation_id='7c34c6d3', phase='completed', report={
        'completed_at': '2026-10-20T01:35:10+00:00', 'pins': {'agent_spec_ref': {'version': 'b1'}}, 'cases': cases})], {'version': 'b2'})
    test = SelfTest(evaluation_id='ev-1', at='2026-10-20T01:35:10+00:00', tested='build v1', finished=True, totals=totals, not_passing=())
    facts, _, _ = assemble(_part(), [BUILD], [{**REPORT, 'report': {**REPORT['report'], 'cases': cases}}])
    read = _in_words(evaluation)
    assert read['totals'] == {'passed': 13, 'graded': 13, 'failed': 0, 'not_graded': 0, 'could_not_run': 9}
    for text in (render_phase_block(evaluate(full()), evaluation=evaluation), render_facts_block(evaluate(full()), committed=(1, 'a' * 64),
                 evaluation=evaluation), render_phase_block(evaluate(full()), earlier=earlier), render_tests(test, test), facts.self_test,
                 read['result'], refusal_text({'evaluation_id': 'ev-1', **_counts(totals)})):
        assert words in text and '· 9 could not run' in text and 'not graded' not in text, text
