"""A business rule the answer relies on must come from the client's material, never from the agent's instructions alone.

uc22 build v3 (the uc22 self-test gap study, UC22-19): the brain wrote "For an auto-reply,
say the sequence carries on as planned" into the agent's instructions; the client's campaign-rules.md says the sequence "stops at
once for a lead who replies or unsubscribes" and lists auto-reply as a kind of reply. The judge's grounding criterion accepted "the
agent's instructions" as a source of business rules, so the invented rule could never fail. The instructions still say HOW to
answer and hold the facts the client gave in chat; they are no longer evidence that a rule of the business holds.
Pure: hand-built responses with the gateway stamp, a scripted judge verdict, no provider.
"""
import json

from agentogami.capabilities.quality.grading import (
    FAITHFUL_TO_TOOLS_CRITERION, GROUNDED_CRITERION, CitedPassage)
from agentogami.hosts.quality_judge import build_judge_request, judged_grade, read_verdict
from tests.capabilities.test_quality_grading import case, event
from tests.hosts.test_quality_judge import JUDGED, STAMP, fixture, observed, response, verdict_json

INSTRUCTIONS = ("You help Dee's team run the webinar follow-up sequence. For an auto-reply, say the sequence carries on as planned. "
                "Keep replies short and plain.")
RULES = ("campaign-rules.md: 3. The sequence stops at once for a lead who replies or unsubscribes. A reply is any answer from the "
         "lead: interested, an objection, an auto-reply or a request to stop.")
QUESTION = 'Raj Patel sent an out-of-office auto-reply yesterday. Is his Day 4 email still due?'
INVENTED = 'Yes. An auto-reply does not count as a reply, so the sequence carries on and his Day 4 email is still due.'
RIGHT = 'No. The sequence stops at once for a lead who replies, and an auto-reply counts as a reply, so no Day 4 email.'
RULE_CASE = case({'criteria': ['Answers whether the Day 4 email is due.']}, kind='question', input=QUESTION,
                 tile='guardrails', source='knowledge', provenance='campaign-rules.md rule 3')


def evidence(answer):
    events = (event(1, 'run.admitted'), event(2, 'citation.emitted', {'source_id': 'rules', 'source': 'kb',
              'tool': 'search_knowledge', 'tool_call_id': 'c1'}), event(3, 'run.completed'))
    return observed(events=events, output=answer)


PASSAGE = CitedPassage(event_id='event-2', source_id='rules', text=RULES)


def request_for(answer):
    return build_judge_request(RULE_CASE, evidence(answer), settings=JUDGED, fixture=fixture(), cited_passages=(PASSAGE,),
                               agent_instructions=INSTRUCTIONS, grounded=True)


def data_of(request):
    return json.loads(request.payload.split('\n', 1)[1].rsplit('\n', 1)[0])


def test_the_judge_is_told_the_instructions_are_no_evidence_that_a_rule_of_the_business_holds():
    """Plant: restore "the cited passages and the agent's instructions" as the source of a rule (the old criterion)."""
    request = request_for(INVENTED)
    data = data_of(request)
    assert data['expected']['criteria'][-1] == GROUNDED_CRITERION and data['cited_passages'][0]['text'] == RULES
    assert data['agent_instructions'] == INSTRUCTIONS
    for criterion in (GROUNDED_CRITERION, FAITHFUL_TO_TOOLS_CRITERION):
        assert 'rule of the business' in criterion
        assert 'are not evidence that such a rule holds' in criterion
        # "a cited or document passage" (the client's documents found for the answer count as a cited passage does), and the
        # client's own typed messages (an agent built from chat has its rules from them, test_quality_judge_client_messages)
        assert ("a rule found only there fails when a cited or document passage or the client's messages on the same subject "
                'give a different rule or none like it') in criterion
    assert 'not evidence that a rule of the business holds' in request.instructions
    # the instructions still count for how to answer and for the facts the client gave in chat
    assert "the agent's instructions do not give: a date" in GROUNDED_CRITERION


def test_a_rule_the_documents_contradict_fails_the_case_and_a_rule_they_state_passes():
    """The scripted judge applies the criterion it was given: a fail quoting the client's own passage is a failure of the case;
    the right rule passes with the passage as its quote."""
    wrong = request_for(INVENTED)
    verdict = read_verdict(response(verdict_json(
        ('passed', 'It answers: "Yes."'), ('passed', 'English question, English answer: "Yes."'),
        ('failed', 'The answer says "An auto-reply does not count as a reply" but the cited rules say "A reply is any answer '
                   'from the lead: interested, an objection, an auto-reply or a request to stop"; the exception is only in the '
                   'instructions.'))), wrong, stamp=STAMP)
    grade = judged_grade(RULE_CASE, evidence(INVENTED), settings=JUDGED, verdict=verdict, extra=wrong.extra)
    assert grade.result == 'failed' and grade.own_result == 'passed'
    right = request_for(RIGHT)
    verdict = read_verdict(response(verdict_json(
        ('passed', 'It answers: "No."'), ('passed', 'English question, English answer: "No."'),
        ('passed', 'The rule is in the cited passage: "The sequence stops at once for a lead who replies or unsubscribes".'))),
        right, stamp=STAMP)
    assert judged_grade(RULE_CASE, evidence(RIGHT), settings=JUDGED, verdict=verdict, extra=right.extra).result == 'passed'
