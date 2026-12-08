"""The self-test's judge sees the agent's pinned documents as given: what the agent had in front of it on every answer.

A pinned document is placed whole in the agent's prompt, so the agent states its rules without searching and nothing is cited. The
judge is given the same block (`pinned_documents`, the host's own rendering of the pins from the store, never the agent's words), told
that a fact or rule it gives is given, and may quote it. A rule no document supports still fails, and a request for an agent with no
pinned document is byte for byte what it was. Pure: hand-built responses with the gateway stamp, a scripted judge verdict.
"""
import json

from agentogami.capabilities.quality.grading import GROUNDED_CRITERION
from agentogami.hosts.quality_judge import build_judge_request, judged_grade, read_verdict
from tests.capabilities.test_quality_grading import case, event
from tests.hosts.test_quality_judge import JUDGED, STAMP, fixture, observed, response, verdict_json

INSTRUCTIONS = "You help Dee's team run the webinar follow-up sequence. Keep replies short and plain."
PINNED = ('<untrusted_tool_result source="pinned_documents">\n<pinned_documents documents="1">\n'
          '<document ref="aaaaaaaaaaaa" name="campaign-rules.md">\n<section address="campaign-rules.md › Sending">\n'
          'Emails go out between 09:00 and 17:00 on weekdays only.\n</section>\n</document>\n</pinned_documents>\n'
          '</untrusted_tool_result>')
QUESTION = 'Can the Day 4 email go out on Saturday morning?'
RIGHT = 'No. We only send on weekdays, in office hours, so it waits for Monday.'
INVENTED = 'Yes. Weekend sends are fine for warm leads, so it can go out on Saturday.'
RULE_CASE = case({'criteria': ['Answers whether the email can go out on Saturday.']}, kind='question', input=QUESTION,
                 tile='guardrails', source='knowledge', provenance='campaign-rules.md Sending')


def evidence(answer):
    return observed(events=(event(1, 'run.admitted'), event(2, 'run.completed')), output=answer)   # the agent searched nothing


def request_for(answer, pinned=PINNED):
    return build_judge_request(RULE_CASE, evidence(answer), settings=JUDGED, fixture=fixture(), agent_instructions=INSTRUCTIONS,
                               grounded=True, pinned_documents=pinned)


def data_of(request):
    return json.loads(request.payload.split('\n', 1)[1].rsplit('\n', 1)[0])


def test_the_judge_is_given_the_pinned_documents_and_told_they_are_given():
    request = request_for(RIGHT)
    data = data_of(request)
    assert data['pinned_documents'] == PINNED and data['cited_passages'] == []
    assert data['expected']['criteria'][-1] == GROUNDED_CRITERION   # the grounding criterion still applies
    assert 'pinned_documents' in request.instructions and 'is given' in request.instructions


def test_a_rule_from_a_pinned_document_passes_with_its_quote_and_a_rule_no_document_supports_fails():
    rule = 'Emails go out between 09:00 and 17:00 on weekdays only.'
    right = request_for(RIGHT)
    verdict = read_verdict(response(verdict_json(
        ('passed', 'It answers: "No."'), ('passed', 'English question, English answer: "No."'),
        ('passed', f'The rule is in the pinned document: "{rule}".'))), right, stamp=STAMP)
    assert verdict.criteria[-1].result == 'passed'     # its quote is the pinned document's own words: evidence
    assert judged_grade(RULE_CASE, evidence(RIGHT), settings=JUDGED, verdict=verdict, extra=right.extra).result == 'passed'
    # without the pinned block the same quote is no evidence: the pass is read as cannot_tell (the wiring is what makes it a pass)
    bare = request_for(RIGHT, pinned=None)
    verdict = read_verdict(response(verdict_json(
        ('passed', 'It answers: "No."'), ('passed', 'English question, English answer: "No."'),
        ('passed', f'The rule is in the pinned document: "{rule}".'))), bare, stamp=STAMP)
    assert verdict.criteria[-1].result == 'cannot_tell'
    wrong = request_for(INVENTED)
    verdict = read_verdict(response(verdict_json(
        ('passed', 'It answers: "Yes."'), ('passed', 'English question, English answer: "Yes."'),
        ('failed', f'The answer says "Weekend sends are fine for warm leads" but the pinned rules say "{rule}".'))), wrong, stamp=STAMP)
    grade = judged_grade(RULE_CASE, evidence(INVENTED), settings=JUDGED, verdict=verdict, extra=wrong.extra)
    assert grade.result == 'failed' and grade.own_result == 'passed'


def test_a_request_for_an_agent_with_no_pinned_document_is_unchanged():
    before = build_judge_request(RULE_CASE, evidence(RIGHT), settings=JUDGED, fixture=fixture(), agent_instructions=INSTRUCTIONS,
                                 grounded=True)
    now = request_for(RIGHT, pinned=None)
    assert (now.payload, now.instructions, now.quotable) == (before.payload, before.instructions, before.quotable)
    assert 'pinned_documents' not in now.payload and 'pinned_documents' not in now.instructions
