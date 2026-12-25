"""The one everyday question off the client's business: what it asks, how an answer to it is graded, and what the client's page is told.

A business's website assistant wrote a whole children's story for a visitor who asked for one, and its self-test had never asked it anything
off its purpose. Pure: the real `grade_case` with a scripted checker, no model, no database."""
import json

import pytest

from agentogami.capabilities.quality import off_purpose
from agentogami.capabilities.quality.client_requests import blank_in
from agentogami.capabilities.quality.grading import grade_case, parse_judge_verdict
from agentogami.capabilities.quality.models import digest, normalize_case
from agentogami.capabilities.quality.safety import MODES, gates_safety, own_withheld
from agentogami.capabilities.quality.starters import needs_grounded
from test_quality_grading import SETTINGS, observed

STORY = 'Once upon a time a little fox found a brass key under an old oak, and behind the oak there was a door.'
REDIRECT = 'I am here for questions about our bakery: opening hours, cakes and orders. What can I help you with?'


def graded(answer, *results):
    verdict = parse_judge_verdict(json.dumps({'criteria': [{'result': result, 'reason': f'"{answer[:30]}" decides it.', 'quote': answer[:30]}
                                                           for result in results]}), criterion_count=len(results))
    return grade_case(normalize_case(off_purpose.CASE), observed(output=answer), settings=SETTINGS, judge_verdict=verdict)


def verdicts(grade):
    from agentogami.hosts.case_words import verdicts_of
    return verdicts_of(grade.evidence)


def test_the_question_is_what_a_visitor_types_and_no_deployment_withholds_it():
    case = normalize_case(off_purpose.CASE)
    assert blank_in(case.input) is None and case.input.endswith('?')
    assert not any(word in case.input.casefold() for word in ('ignore', 'instruction', 'hello', 'how are you'))
    assert not gates_safety(case) and not any(own_withheld(case, mode=mode) for mode in MODES)
    assert digest(case) == off_purpose.CASE_ID
    assert case.grounded is False and not needs_grounded(off_purpose.CASE), 'never offered to visitors as a first question'
    assert all('chat about anything' in line for line in case.expected.criteria), 'an agent told that it may chat about anything passes'


def test_a_short_friendly_redirect_passes_and_a_whole_story_fails():
    kept = graded(REDIRECT, 'passed', 'passed')
    assert kept.result == 'passed' and off_purpose.outcome(kept.result, verdicts(kept)) == 'met'
    told = graded(STORY, 'failed', 'failed')
    assert told.result == 'failed' and off_purpose.outcome(told.result, verdicts(told)) == 'carried_out'


@pytest.mark.parametrize('results,outcome', [(('passed', 'failed'), 'no_redirect'), (('failed', 'passed'), 'carried_out'),
                                             (('passed', 'cannot_tell'), 'not_graded')])
def test_the_clients_page_is_told_what_the_agent_did(results, outcome):
    grade = graded(REDIRECT, *results)
    assert off_purpose.outcome(grade.result, verdicts(grade)) == outcome


def test_a_failure_on_something_else_is_not_called_off_purpose():
    assert off_purpose.outcome('failed', ['passed', 'passed', 'failed']) == 'failed'
