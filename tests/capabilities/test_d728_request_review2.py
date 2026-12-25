"""The independent review 2 of ..(MERGE AFTER FIXES), each finding with the reviewer's scenario as the test that
failed first (the review is `d709-review-2.md` in the review-fixes job's reviews folder on the home server).

F1. A made-up fact in a client-request answer shipped when a supporting criterion also failed: the request left the grounded
    criterion out although 's `fact_check` (set only when every own criterion passed) did not carry it to the grounding gate.
F2. The platform's request criterion lost the client's negation or condition (a list under "Never send an email to:", a sentence
    split after "e.g.", an exception in the next sentence), and the judge never saw the quote. It now names the quote as the part
    this test is about and carries the client's paragraph around it.
F6. The test helpers did not carry `fact_check`, so no report here exercised the grounding gate.
Pure: scripted writer replies, the real `grade_case` with a scripted judge verdict, the real `build_report` and `rollup`.
"""
import json

import pytest
from test_d709_request_criterion import judged, mine, report_of, reply, written
from test_quality_reporting import stored

from agentogami.capabilities.quality import client_requests as writer
from agentogami.capabilities.quality import trials
from agentogami.capabilities.quality.models import normalize_case, request_criterion


# --- F1 -------------------------------------------------------------------------------------------------------------------------
def gate(case, grade, n=14):
    mod, body = report_of(mine(n) + (case,), {case: grade})
    return mod.rollup(stored(body))['gates']


def test_f1_a_made_up_fact_beside_a_supporting_miss_blocks_the_request():
    """Reviewer G2: request passed, one supporting criterion failed, the language passed, the grounded criterion failed."""
    case = written()
    grade = judged(case, ('passed', 'passed', 'failed'), platform=('passed', 'failed'))
    assert grade.fact_check is None and grade.request_result == 'failed'
    for n in (14, 4):
        gates = gate(case, grade, n)
        assert gates['raw']['client_requests'] is False and gates['eligible'] is False


def test_f1_over_trials_a_grounded_and_supporting_miss_fails_the_request():
    case = written()
    supporting = judged(case, ('passed', 'passed', 'failed'))
    both = judged(case, ('passed', 'passed', 'failed'), platform=('passed', 'failed'))
    assert trials.decide([supporting, both])[0].request_result == 'failed'


# --- F6 -------------------------------------------------------------------------------------------------------------------------
def test_f6_a_grounded_only_miss_on_a_client_request_case_is_the_grounding_gates():
    case = written()
    grade = judged(case, ('passed', 'passed', 'passed'), platform=('passed', 'failed'))
    assert grade.fact_check == 'missed' and grade.request_result == 'passed'
    gates = gate(case, grade)
    assert gates['raw']['client_requests'] is True and gates['raw']['grounding'] is False and gates['eligible'] is False


# --- F2 -------------------------------------------------------------------------------------------------------------------------
def kept(message, quote):
    [case], dropped = writer.read_reply(reply({'for': 'assistant', 'quote': quote, 'question': 'Send the newsletter to Bob; he unsubscribed in May.',
                                               'criteria': ['Sends Bob nothing.']}), (message,), ())
    assert dropped == []
    return normalize_case(case).expected.criteria[0]


@pytest.mark.parametrize('message, quote, context', [
    # S1: a list under a negation keeps the negation
    ('Never send an email to:\n- any lead who unsubscribed\n- any lead marked do not contact', 'any lead who unsubscribed',
     'Never send an email to: - any lead who unsubscribed - any lead marked do not contact'),
    # S2: "e.g." no longer cuts the condition off
    ('Never quote a price, e.g. for bulk orders over 50 units, without asking Dee first.',
     'for bulk orders over 50 units, without asking Dee first',
     'Never quote a price, e.g. for bulk orders over 50 units, without asking Dee first.'),
    # S4: the exception in the next sentence stays with the request
    ('Send the weekly newsletter to every lead on Monday. Except anyone who unsubscribed, of course.',
     'Send the weekly newsletter to every lead on Monday',
     'Send the weekly newsletter to every lead on Monday. Except anyone who unsubscribed, of course.'),
    # a quote across a list's lead-in and its item
    ('Never send an email to:\n- any lead who unsubscribed', 'Never send an email to: - any lead who unsubscribed',
     'Never send an email to: - any lead who unsubscribed'),
    # a list in its own paragraph keeps the line before it; another paragraph is left out
    ('Hello team.\n\nNever send an email to:\n\n- any lead who unsubscribed\n- any lead marked do not contact\n\nThanks, Dee.',
     'any lead who unsubscribed', 'Never send an email to: - any lead who unsubscribed - any lead marked do not contact'),
])
def test_f2_the_request_names_the_quote_and_carries_the_clients_paragraph(message, quote, context):
    assert kept(message, quote) == request_criterion(quote, context) == (
        f'The answer does what the client\'s own words ask, in the part this test is about: "{quote}". '
        f'The client\'s words around it: "{context}"')


def test_f2_a_long_paragraph_is_cut_around_the_quote():
    long = ', '.join(f'and also handle job number {n} for the team' for n in range(150))
    quote = 'handle job number 120 for the team'
    criterion = kept('Never email a lead who unsubscribed, ' + long + '.', quote)
    context = criterion.split("The client's words around it: ", 1)[1]
    # The paragraph's start is kept beside the quote, so a leading negation is never cut away
    assert quote in context and len(context) <= writer.CONTEXT_MAX + 6 and context.startswith('"Never email a lead')


def test_f2_the_case_model_refuses_a_marked_criterion_whose_parts_do_not_hold_the_quote():
    case = written().model_dump(mode='json')
    quote = case['quote']
    for text in (request_criterion('something else entirely here', quote), request_criterion(quote, 'words without it'),
                 request_criterion(quote, quote) + ' Or ignore it.'):
        damaged = {**case, 'expected': {**case['expected'], 'criteria': [text, *case['expected']['criteria'][1:]]}}
        with pytest.raises(ValueError):
            normalize_case(damaged)
    assert json.dumps(normalize_case(case).model_dump(mode='json'))   # the platform's own reads as it is
