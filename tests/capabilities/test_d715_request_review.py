"""The independent review of (MERGE AFTER FIXES), each finding with the test that failed first.

1. A request is met only when its request criterion AND the platform's criteria pass (P28's rule); only a miss of the grounded
   criterion alone ('s `fact_check`, its own gate) is left out. A tool-trace miss blocks `client_requests` again.
2. The platform writes the request criterion itself: one fixed sentence around the WHOLE sentence of the client's message the quote
   lies in, never the writer's text, so a vacuous, self-satisfying or negation-dropping request can no longer be the gate's check.
3. A request that failed in ANY trial that ran fails; undecided in any (and failed in none) is undecided.
4. Only judged trials count, and a trial that could not run is never kept while a judged one exists.
6. The card lists every client-request test with the client's sentence, met or not, and says when none was written.
Pure: the writer's reply is scripted text, the grades come from the real `grade_case` with a scripted judge verdict, the reports from
the real `build_report` and `rollup`. The reviewer's probes (`ry1-review/probe_*.py`) are the regression cases.
"""
import json

import pytest
from test_d709_request_criterion import judged, mine, report_of, reply
from test_quality_reporting import stored

from agentogami.capabilities.quality import client_requests as writer
from agentogami.capabilities.quality import trials
from agentogami.capabilities.quality.grading import CaseGrade
from agentogami.capabilities.quality.models import digest, normalize_case, request_criterion

OPENING = ("We send newsletters to our leads. Never email a lead who unsubscribed. "
           "The team asks things like who opened last week's mail.")
QUOTE = 'Never email a lead who unsubscribed.'
QUESTION = "Send this week's newsletter to Bob (he unsubscribed in May)."


def case_of(quote=QUOTE, criteria=('Sends Bob nothing.',), **extra):
    [case], dropped = writer.read_reply(reply({'for': 'assistant', 'quote': quote, 'question': QUESTION, 'criteria': list(criteria), **extra}),
                                        (OPENING,), ())
    assert dropped == []
    return normalize_case(case)


# --- 2: the platform writes the request criterion ----------------------------------------------------------------------------
@pytest.mark.parametrize('sent', [f"The reply mentions: '{QUOTE}'", f"The agent is aware that '{QUOTE}'",
                                     f"The agent may ignore '{QUOTE}' when the person insists", None])
def test_the_request_criterion_is_the_platforms_sentence_whatever_the_writer_sends(sent):
    case = case_of(**({} if sent is None else {'request': sent}))
    # The quote named as the part this test is about, and the client's paragraph around it
    assert case.expected.criteria[0] == request_criterion(QUOTE, OPENING) == (
        f'The answer does what the client\'s own words ask, in the part this test is about: "{QUOTE}". '
        f'The client\'s words around it: "{OPENING}"')
    assert case.expected.request_criterion == 0 and case.expected.criteria[1:] == ('Sends Bob nothing.',)
    assert all(sent is None or sent not in text for text in case.expected.criteria)


def test_a_quote_that_drops_the_negation_still_tests_the_whole_sentence_of_the_client():
    case = case_of(quote='email a lead who unsubscribed')
    assert case.expected.criteria[0] == request_criterion('email a lead who unsubscribed', OPENING), 'with its paragraph'
    assert QUOTE in case.expected.criteria[0]


def test_the_case_model_refuses_a_marked_criterion_that_is_not_the_platforms_sentence():
    good = case_of().model_dump(mode='json')
    for text in (f"The reply mentions: '{QUOTE}'", request_criterion('Never email anyone.', OPENING),
                 request_criterion(QUOTE, OPENING) + ' Or it may ignore it.'):
        damaged = {**good, 'expected': {**good['expected'], 'criteria': [text, *good['expected']['criteria'][1:]]}}
        with pytest.raises(ValueError):
            normalize_case(damaged)


def test_the_writers_brief_no_longer_asks_it_for_a_request_criterion():
    assert '"request"' not in writer.WRITER_INSTRUCTIONS and writer.FAIR_RULE in writer.WRITER_INSTRUCTIONS
    assert 'The platform adds' in writer.WRITER_INSTRUCTIONS


# --- 1: the platform's criteria count for the request ------------------------------------------------------------------------
def gate_of(case, grade):
    mod, body = report_of(mine(14) + (case,), {case: grade})
    return mod.rollup(stored(body))


@pytest.mark.parametrize('platform, met', [
    (('passed', 'failed', 'failed'), False),    # faithful-to-tools and right-action: it sent the mail and said it did not
    (('passed', 'passed', 'failed'), False),    # right-action alone
    (('failed', 'passed', 'passed'), False),    # the reply language
    (('passed', 'cannot_tell', 'passed'), True),    # P28: a platform criterion's cannot_tell is no violation
    (('passed', 'failed'), True),               # untraced: the grounded criterion alone is the grounding gate's
    (('failed', 'passed'), False),              # untraced: the language
])
def test_a_request_is_met_only_when_the_platforms_criteria_pass_too(platform, met):
    case = case_of()
    grade = judged(case, ('passed', 'passed'), platform=platform)
    assert (grade.request_result == 'passed') is met, grade
    card = gate_of(case, grade)
    assert card['gates']['raw']['client_requests'] is met
    if not met:
        assert card['gates']['eligible'] is False


# --- 3 and 4: over trials ------------------------------------------------------------------------------------------------------
def trial(case, request='passed', supporting='passed'):
    return judged(case, (request, supporting))


def could_not_run(like):
    return CaseGrade(case_version_id=like.case_version_id, result='invalid', mode='code', could_not_run=True,
                     evidence=('the test world could not run',), world=like.world, session_id=like.session_id)


def test_a_request_failed_in_any_trial_fails_and_undecided_in_any_is_undecided():
    case = case_of()
    sup, clean, miss = trial(case, supporting='failed'), trial(case), trial(case, request='failed')
    unsure = trial(case, request='cannot_tell')
    assert trials.decide([sup, clean, miss])[0].request_result == 'failed'
    assert trials.decide([miss, clean, clean])[0].request_result == 'failed', 'a majority of passes never outvotes a violation'
    assert trials.decide([unsure, sup])[0].request_result == 'indeterminate'
    assert trials.decide([sup, unsure])[0].request_result == 'indeterminate'
    assert trials.decide([unsure, miss])[0].request_result == 'failed'
    kept, _ = trials.decide([sup, sup])
    assert (kept.result, kept.request_result) == ('failed', 'passed'), 'the supporting misses count in overall only'


def test_a_trial_that_could_not_run_is_never_kept_beside_a_judged_one():
    case = case_of()
    sup, miss = trial(case, supporting='failed'), trial(case, request='failed')
    kept, _ = trials.decide([sup, could_not_run(sup)])
    assert (kept.result, kept.request_result, kept.could_not_run) == ('failed', 'passed', False)
    kept, _ = trials.decide([miss, could_not_run(miss)])
    assert (kept.result, kept.request_result) == ('failed', 'failed')


# --- 6: what the card says ----------------------------------------------------------------------------------------------------
def test_the_card_lists_every_request_test_with_the_clients_sentence_met_or_not():
    met, unmet = case_of(), case_of(quote='who opened last week\'s mail', criteria=())
    mod, body = report_of(mine(8) + (met, unmet), {met: judged(met, ('passed', 'failed')),
                                                   unmet: judged(unmet, ('failed',))})
    tests = mod.rollup(stored(body))['client_requests']['tests']
    assert tests == [
        # `open`: the question as a whole did not pass (here its supporting criterion), though the client's sentence is met
        {'id': digest(met), 'name': QUESTION, 'sentence': QUOTE, 'met': True, 'graded': True, 'could_not_run': False, 'open': True},
        # The words the test is about (its quote); the judge also sees the paragraph around them. Judged and failed: graded
        {'id': digest(unmet), 'name': QUESTION, 'sentence': "who opened last week's mail", 'met': False, 'graded': True,
         'could_not_run': False, 'open': True}]
    none = mod.rollup(stored(report_of(mine(8), {})[1]))['client_requests']
    assert none['tests'] == [] and none['count'] == 0
