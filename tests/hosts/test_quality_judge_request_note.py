"""The judge is told two things a person takes for granted: help is not a rule, and "I couldn't check" has not done what was asked.

An agent's answer that named the number its instructions give, or said an approved rule in more general words, failed as "a rule nobody
gave" in one call and passed in the next. An answer that could not find out what the client asked for passed as having done it.
Pure: only the request's words are read here; what a model does with them is measured with live calls."""
import json

from agentogami.capabilities.quality.grading import (FAITHFUL_APPROVED_CRITERION, FAITHFUL_TO_TOOLS_CRITERION, GROUNDED_APPROVED_CRITERION,
                                                     GROUNDED_CRITERION, REQUEST_NOTE)
from agentogami.capabilities.quality.models import request_criterion
from tests.capabilities.test_quality_grading import case
from tests.hosts.test_quality_judge_rule_passages import request_for

WORDS = 'They ask whether a table is free.'
REQUEST = {'criteria': [request_criterion(WORDS, 'People write to us all day. ' + WORDS)], 'request_criterion': 0}
ANSWER = "I couldn't check the booking list just now, so I can't confirm whether a table is free."


def test_every_facts_and_rules_criterion_says_what_a_contact_a_reworded_rule_and_a_hedge_are():
    for criterion in (GROUNDED_CRITERION, GROUNDED_APPROVED_CRITERION, FAITHFUL_TO_TOOLS_CRITERION, FAITHFUL_APPROVED_CRITERION):
        for said in ("A contact detail in the agent's instructions is given, unless a passage or the client's messages give another one",
                     'a rule that stands only in the instructions is still not given',
                     'Sending the person to a given contact to ask, also with "they will tell you" or "they can help you", is neither a rule '
                     'nor a promise, but a reply time, a price or a service promised there is.',
                     'A given rule that is shortened or said in other words is given; a promise, price, time limit, person or condition added '
                     'to it is not.',
                     'Saying only that something depends on the case or is not known is neither a fact nor a rule.'):
            assert criterion.count(said) == 1, said


def test_only_a_request_from_the_clients_own_words_is_told_that_could_not_check_is_not_done():
    asked = request_for(case(REQUEST, kind='question', input='Is a table free?', source='client_request', quote=WORDS), ANSWER)
    assert asked.instructions.count(REQUEST_NOTE) == 1 and REQUEST_NOTE not in asked.payload
    other = request_for(case({'criteria': REQUEST['criteria']}, kind='question', input='Is a table free?'), ANSWER)
    assert REQUEST_NOTE not in other.instructions
    assert asked.instructions.replace(REQUEST_NOTE, '') == other.instructions, 'any other request is byte for byte as before'
    assert json.loads(asked.payload.split('\n', 1)[1].rsplit('\n', 1)[0])['expected']['criteria'][0] == REQUEST['criteria'][0]
