"""One self-test, one pair of numbers: what the page shows (passed of graded, and how many were not graded) is what every fact given to the
Brain says, so its own message cannot say "9 of 12" beside a page that says "9 of 10 graded tests passed · 2 not graded"."""
import re
from types import SimpleNamespace as Row

from brain.graded import graded, said
from clients.brain.test_project_record import BUILD, REPORT, _part

CASES = ([{'result': 'passed'}] * 9 + [{'result': 'failed'}] + [{'result': 'indeterminate'}] * 2)
SAID = '9 of 10 graded tests passed'
OTHER = re.compile(r'9 of 12|passed 9|passed, 1 failed, 2 undecided')


def one(text):
    assert SAID in text and '2 not graded' in text and not OTHER.search(text), text


def test_the_rule_is_the_pages():
    assert graded({'passed': 9, 'failed': 1, 'of': 12}) == (9, 10, 2) and graded({'passed': 9, 'of': 12}) == (9, 12, 0)
    assert said({'passed': 9, 'failed': 3, 'of': 12}) == '9 of 12 passed'
    assert said({'passed': 9, 'failed': 1, 'undecided': 2, 'of': 12}, failed=True) == f'{SAID}, 1 failed, 2 not graded (undecided 2)'
    assert said({'passed': 0, 'failed': 0, 'no_result': 3, 'of': 3}, failed=True) == 'no test was graded, 3 not graded (no result 3)'


def test_every_fact_of_the_same_self_test_says_the_same_numbers():
    from agentogami.hosts.brain import _case_buckets, _earlier_report
    from agentogami.hosts.project_record import assemble
    from agentogami.hosts.quality_unchanged import refusal_text
    from brain.phases import render_facts_block, render_phase_block, evaluate
    from brain.project_files import SelfTest, render_tests
    from tests.hosts.test_brain_phases import full
    totals = _case_buckets(CASES)
    evaluation = {'evaluation_id': 'ev-1', 'phase': 'completed', 'totals': totals, 'not_passing': []}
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
    assert _in_words(None) is None and 'result' not in _in_words({'evaluation_id': 'ev-1', 'phase': 'running'})
    assert _in_words({'evaluation_id': 'e', 'passed': 9, 'failed': 1, 'of': 12})['result'] == f'{SAID}, 1 failed, 2 not graded'
