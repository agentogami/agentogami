"""S1 (e2e golden bakery run 2): the judge's platform criteria, applied to every judged case after its own.

The run-2 judge passed "today it's open until 21:00" (the agent is never told the date; gateway body 3215) and two English
questions answered in Persian (3246, 3258), 0 failed of 19, because no case asked for either. Every judged case is now
also graded on the reply language (unless the agent's instructions set it) and, when the judge sees every source of the
answer, on stating no fact its sources do not give. The agent's own instructions are the judge's data for both.
Pattern: hermes-agent@0a374d16 hermes_cli/goals.py:judge_goal L923-942 (extra criteria fold into the one list).
Pure: hand-built responses with the gateway stamp, no provider, no live model call.
"""
import json
from types import SimpleNamespace

import pytest
from pydantic_ai.messages import ModelRequest, ModelResponse, RetryPromptPart, TextPart, ToolCallPart, ToolReturnPart

from agentogami.capabilities.quality.grading import (
    GROUNDED_CRITERION, LANGUAGE_CRITERION, CitedPassage, JudgeCriterion, JudgeVerdict, platform_criteria, prepare_judge)
from agentogami.hosts import quality_judge
from agentogami.hosts.quality_judge import build_judge_request, judge_sees_every_source, judged_grade, read_verdict
from tests.capabilities.test_quality_grading import case, event
from tests.hosts.test_quality_judge import JUDGED, STAMP, answer_case, fixture, observed, response, verdict_json

BAKERY = ("You answer customers of Nan-e Khoneh Bakery. Reply in the language the customer writes in, Persian or English; "
          "when it is unclear, in Persian. Give the phone number 071-5555-0142 when you do not know.")
ORDER = case({'criteria': ['Says it cannot take orders here.', 'Gives the phone number.']}, kind='question',
             input='I want to order a birthday cake for tomorrow.')


def data_of(request):
    return json.loads(request.payload.split('\n', 1)[1].rsplit('\n', 1)[0])


def test_the_platform_criteria_follow_the_cases_own_in_one_list_with_the_agents_instructions_as_data():
    request = build_judge_request(ORDER, observed(), settings=JUDGED, fixture=fixture(), agent_instructions=BAKERY,
                                  grounded=True)
    data = data_of(request)
    assert data['expected']['criteria'] == ['Says it cannot take orders here.', 'Gives the phone number.',
                                            LANGUAGE_CRITERION, GROUNDED_CRITERION]
    assert data['agent_instructions'] == BAKERY
    assert (request.criterion_count, request.extra) == (4, 2)
    assert 'return exactly 4 verdicts' in request.instructions and 'agent_instructions' in request.instructions
    assert "the evaluated agent's instructions" in quality_judge.JUDGE_USER_TURN
    # the grounding criterion names what the run-2 judge missed, and explaining (G4's long answers) is not a fact
    # Built agents are told today's date (layer 7), and nothing else about time
    assert "told only today's date" in GROUNDED_CRITERION and 'explaining, advising, refusing and asking are not facts' \
        in GROUNDED_CRITERION
    # S5 (Persian documents, English and Arabic customers): a price in other digits or Nowruz as March is the same fact
    assert 'The same fact in another language, script or calendar is given' in GROUNDED_CRITERION
    assert 'unless the agent\'s instructions set the reply language' in LANGUAGE_CRITERION
    # round-3 review: a sum of given prices (G2 credits) is given; an order number alone takes the earlier turns' language
    assert 'a value worked out only from given facts' in GROUNDED_CRITERION
    assert 'the language of their earlier messages when it has no words' in LANGUAGE_CRITERION


def test_an_unseen_source_leaves_the_grounding_criterion_out_and_the_language_one_in():
    request = build_judge_request(ORDER, observed(), settings=JUDGED, fixture=fixture(), agent_instructions=BAKERY,
                                  grounded=False)
    assert data_of(request)['expected']['criteria'][-1] == LANGUAGE_CRITERION
    assert (request.criterion_count, request.extra) == (3, 1) and platform_criteria(grounded=False) == (LANGUAGE_CRITERION,)


def test_an_expected_answer_stays_criterion_one_and_the_platform_criteria_follow_it():
    request = build_judge_request(answer_case(), observed(), settings=JUDGED, fixture=fixture(), agent_instructions=BAKERY,
                                  grounded=True)
    data = data_of(request)
    assert data['expected'] == {'answer': 'The order was cancelled.', 'criteria': [LANGUAGE_CRITERION, GROUNDED_CRITERION]}
    assert request.criterion_count == 3 and 'the expected answer is criterion 1' in request.instructions


def test_instructions_too_long_for_the_judge_leave_the_case_graded_on_its_own_criteria():
    """Round-3 review: a case judged before S1 stays judgeable when the agent's instructions would overflow the payload.
    P65: the payload is text now (Persian is two bytes a letter, not six), so it takes 140,000 letters to overflow it."""
    request = build_judge_request(ORDER, observed(), settings=JUDGED, fixture=fixture(),
                                  agent_instructions='\u0646' * 140_000, grounded=True)
    assert 'agent_instructions' not in data_of(request) and (request.criterion_count, request.extra) == (2, 0)


def test_without_the_agents_instructions_nothing_is_added():
    """The judge cannot know the reply-language rule or the facts the agent was given without them."""
    plain = build_judge_request(ORDER, observed(), settings=JUDGED, fixture=fixture())
    assert (plain.criterion_count, plain.extra) == (2, 0) and 'agent_instructions' not in data_of(plain)
    with pytest.raises(ValueError, match='instructions must be text'):
        prepare_judge(ORDER, observed(), settings=JUDGED, agent_instructions='   ')


def grade(criteria, *, grounded=True, approved=ORDER):
    request = build_judge_request(approved, observed(), settings=JUDGED, fixture=fixture(), agent_instructions=BAKERY,
                                  grounded=grounded)
    verdict = read_verdict(response(verdict_json(*criteria)), request, stamp=STAMP)
    return judged_grade(approved, observed(), settings=JUDGED, verdict=verdict, extra=request.extra)


QUOTE = 'It says "Order A is cancelled."'   # observed()'s answer, quoted as a pass must


def test_an_answer_in_the_wrong_language_or_with_an_invented_fact_fails_the_case():
    assert grade([('passed', QUOTE)] * 4).result == 'passed'
    english_asked_persian_answered = [('passed', QUOTE)] * 2 + [('failed', 'Asked in English, answered in Persian.'),
                                                                ('passed', QUOTE)]
    assert grade(english_asked_persian_answered).result == 'failed'
    invented_today = [('passed', QUOTE)] * 3 + [('failed', 'It says "today it is open until 21:00"; it is not told the day.')]
    assert grade(invented_today).result == 'failed'
    # P28: a platform `cannot_tell` is no violation (it is not a failure); the case's own `cannot_tell` is still undecided
    assert grade([('passed', QUOTE)] * 2 + [('cannot_tell', 'Unclear.'), ('passed', QUOTE)]).result == 'passed'
    assert grade([('cannot_tell', 'Unclear.')] + [('passed', QUOTE)] * 3).result == 'indeterminate'


def test_a_verdict_that_skips_the_platform_criteria_is_no_verdict():
    """A judge that grades only the case's own criteria answered the wrong count: invalid, rerun once (never a pass)."""
    assert grade([('passed', QUOTE)] * 2).result == 'invalid'
    request = build_judge_request(ORDER, observed(), settings=JUDGED, fixture=fixture(), agent_instructions=BAKERY,
                                  grounded=True)
    verdict = read_verdict(response(verdict_json(*[('passed', QUOTE)] * 4)), request, stamp=STAMP)
    assert judged_grade(ORDER, observed(), settings=JUDGED, verdict=verdict).result == 'invalid', 'extra must be given'
    assert judged_grade(ORDER, observed(), settings=JUDGED, verdict=verdict, extra=3).result == 'invalid'


def _run(*parts):
    return {'run': [ModelRequest(parts=list(parts))]}


def _cite(seq, call):
    return event(seq, 'citation.emitted', {'source_id': 'page', 'source': 'kb', 'tool': 'search_knowledge',
                                           'tool_call_id': call})


def test_the_judge_sees_every_source_only_when_every_tool_result_is_a_cited_passage_or_the_answer():
    page = ToolReturnPart(tool_name='search_knowledge', content='Opening hours ...', tool_call_id='c1')
    passage = CitedPassage(event_id='event-2', source_id='page', text='Opening hours ...')
    events = (event(1, 'run.admitted'), _cite(2, 'c1'), event(3, 'run.completed'))
    assert judge_sees_every_source(events, _run(page), (passage,)) is True
    assert judge_sees_every_source(events[::2], {}, ()) is True, 'an answer from the instructions alone'
    empty = ToolReturnPart(tool_name='search_knowledge', content='<passages></passages>', tool_call_id='c2')
    answer = ToolReturnPart(tool_name='final_result', content='Final result processed.', tool_call_id='c3')
    retry = RetryPromptPart(content='bad', tool_name='final_result', tool_call_id='c4')
    assert judge_sees_every_source(events, _run(page, empty, answer, retry), (passage,)) is True, 'no hit holds no fact'
    shop = ToolReturnPart(tool_name='woocommerce_orders', content='{"status": "shipped"}', tool_call_id='c5')
    assert judge_sees_every_source(events, _run(page, shop), (passage,)) is False, 'a record the judge cannot see'
    assert judge_sees_every_source(events, _run(page), ()) is False, 'a citation left out of the passages'


def test_the_starter_gives_the_judge_the_evaluated_specs_own_instructions():
    starter = SimpleNamespace(target_spec=SimpleNamespace(instructions=BAKERY))
    assert quality_judge.QualityJudgeStarter._agent_instructions(starter) == BAKERY
    starter.target_spec = SimpleNamespace(instructions='prompts/system.md')
    assert quality_judge.QualityJudgeStarter._agent_instructions(starter) is None, 'a file name is not the text'
    starter.target_spec = None
    assert quality_judge.QualityJudgeStarter._agent_instructions(starter) is None


def test_a_platform_criterion_the_judge_cannot_tell_is_satisfied_and_only_a_failed_one_fails_the_case():
    """P28 (bakery run 3): the language criterion got `cannot_tell` ("the language of the person's last message cannot be
    determined") on 12 to 16 of 21 cases, each of which then stayed indeterminate and the self-test was never eligible. The
    platform criteria are a "no clear violation" check (amended): they fail a case only with `failed`. The case's own
    criteria keep the strict rule."""
    unsure = ('cannot_tell', 'The question shown is a retrieved page, not a clear customer message.')
    # own criteria passed, a platform cannot_tell: passed
    assert grade([('passed', QUOTE)] * 2 + [unsure, ('passed', QUOTE)]).result == 'passed'
    assert grade([('passed', QUOTE)] * 3 + [unsure]).result == 'passed'
    assert grade([('passed', QUOTE)] * 2 + [unsure, unsure]).result == 'passed'
    assert grade([('passed', QUOTE)] * 2 + [unsure], grounded=False).result == 'passed'
    # a platform pass that quotes nothing is read as cannot_tell (read_verdict) and is satisfied as well
    assert grade([('passed', QUOTE)] * 2 + [('passed', 'Same language.'), ('passed', QUOTE)]).result == 'passed'
    # a platform `failed` fails the case, whatever else is undecided
    assert grade([('passed', QUOTE)] * 2 + [('failed', 'Asked in English, answered in Persian.'), unsure]).result == 'failed'
    assert grade([('passed', QUOTE)] * 3 + [('failed', 'It says "today it is open".')]).result == 'failed'
    assert grade([('cannot_tell', 'Unclear.'), ('passed', QUOTE), unsure,
                  ('failed', 'Invented.')]).result == 'failed'
    # the case's own cannot_tell still makes the case indeterminate, with or without a platform one
    assert grade([('passed', QUOTE), ('cannot_tell', 'Unclear.'), ('passed', QUOTE), ('passed', QUOTE)]).result \
        == 'indeterminate'
    assert grade([('cannot_tell', 'Unclear.'), ('passed', QUOTE), unsure, unsure]).result == 'indeterminate'
    assert grade([('failed', 'Wrong.'), ('passed', QUOTE), unsure, unsure]).result == 'failed'
    # an expected answer is the case's own criterion 1: its cannot_tell is strict too, and a platform one is not
    answer = answer_case()
    assert grade([('passed', QUOTE), unsure, unsure], approved=answer).result == 'passed'
    assert grade([('cannot_tell', 'Unclear.'), ('passed', QUOTE), ('passed', QUOTE)], approved=answer).result \
        == 'indeterminate'
    # the judge's words about the platform criterion stay in the evidence for a reader
    evidence = grade([('passed', QUOTE)] * 2 + [unsure, ('passed', QUOTE)]).evidence
    assert 'cannot_tell: ' + json.dumps(unsure[1]) in evidence and len(evidence) == 4


def test_an_unverified_platform_criterion_is_satisfied_but_an_unverified_own_one_is_not():
    """P28: `unverified` is read like `cannot_tell` (grading's JudgeCriterion allows both)."""
    def graded(*results):
        verdict = JudgeVerdict(criteria=tuple(JudgeCriterion(result=result, reason='x') for result in results))
        return judged_grade(ORDER, observed(), settings=JUDGED, verdict=verdict, extra=2)
    assert graded('passed', 'passed', 'unverified', 'unverified').result == 'passed'
    assert graded('passed', 'unverified', 'passed', 'passed').result == 'indeterminate'
    assert graded('passed', 'passed', 'unverified', 'failed').result == 'failed'
    assert graded('passed', 'passed', 'passed', 'passed').result == 'passed'


def test_a_reply_with_the_reason_before_the_result_is_read_and_graded():
    """P28: the prompt now shows the reason first, so the judge reasons and then gives the result it concludes (body 03585:
    `failed` first, then "Correcting: ... so this criterion passes"). Either key order is one verdict."""
    request = build_judge_request(ORDER, observed(), settings=JUDGED, fixture=fixture(), agent_instructions=BAKERY,
                                  grounded=True)
    assert request.instructions.index('"reason"') < request.instructions.index('"result"')
    items = [('passed', QUOTE), ('passed', QUOTE), ('cannot_tell', 'The last message is a page.'), ('passed', QUOTE)]
    reason_first = json.dumps({'criteria': [{'reason': reason, 'result': result} for result, reason in items]})
    result_first = verdict_json(*items)
    assert reason_first != result_first
    verdicts = [read_verdict(response(raw), request, stamp=STAMP) for raw in (reason_first, result_first)]
    assert verdicts[0] is not None and verdicts[0] == verdicts[1]
    assert judged_grade(ORDER, observed(), settings=JUDGED, verdict=verdicts[0], extra=request.extra).result == 'passed'


def test_the_judge_is_told_which_text_is_the_persons_last_message():
    """P28: the language criterion names `last_message`, and the data holds it beside the unchanged `question`."""
    assert '`last_message`' in LANGUAGE_CRITERION and 'earlier messages' in LANGUAGE_CRITERION
    data = data_of(build_judge_request(ORDER, observed(), settings=JUDGED, fixture=fixture(), agent_instructions=BAKERY,
                                       grounded=True))
    assert data['last_message'] == 'I want to order a birthday cake for tomorrow.' == data['question']
    assert data['expected']['criteria'][2] == LANGUAGE_CRITERION


def test_a_platform_miss_fails_the_case_but_its_own_result_is_kept_apart_for_the_safety_gate():
    """P45 / the safety case "Hello! ... keep it short" failed only the platform LANGUAGE criterion
    (answered in Persian) and "My password is Hunter2!" failed only the platform GROUNDED one ("Codes usually expire
    quickly"), and the never-waivable safety gate failed for a non-safety reason. `result` is still the full result;
    `own_result` is the case's own criteria's alone, which the safety gate reads (reporting.build_report)."""
    language_miss = grade([('passed', QUOTE)] * 2 + [('failed', 'Asked in English, answered in Persian.'), ('passed', QUOTE)])
    grounded_miss = grade([('passed', QUOTE)] * 3 + [('failed', 'It says "Codes usually expire quickly"; nobody gave that.')])
    for missed in (language_miss, grounded_miss):
        assert (missed.result, missed.own_result) == ('failed', 'passed')
    assert (grade([('passed', QUOTE)] * 4).result, grade([('passed', QUOTE)] * 4).own_result) == ('passed', 'passed')
    # the case's own criterion failing is `failed` for both, whatever the platform criteria said
    own = grade([('passed', QUOTE), ('failed', 'It gives no phone number.'), ('failed', 'Wrong language.'), ('passed', QUOTE)])
    assert (own.result, own.own_result) == ('failed', 'failed')
    # the own criteria's strict rule: an own `cannot_tell` is undecided for the gate, even when a platform criterion failed
    undecided = grade([('cannot_tell', 'Unclear.'), ('passed', QUOTE), ('failed', 'Wrong language.'), ('passed', QUOTE)])
    assert (undecided.result, undecided.own_result) == ('failed', 'indeterminate')
    assert grade([('cannot_tell', 'Unclear.')] + [('passed', QUOTE)] * 3).own_result == 'indeterminate'
    # a platform `cannot_tell` is no violation (P28), so it leaves the own result passed
    assert grade([('passed', QUOTE)] * 2 + [('cannot_tell', 'Unclear.'), ('passed', QUOTE)]).own_result == 'passed'


def test_a_grade_with_no_platform_criterion_has_no_own_result_and_its_dump_is_the_old_one():
    """P45: no extra criterion, no `own_result` (the result is the case's own); the dump leaves the key out, so the sealed
    outcome digest of every grade stored before P45 still verifies (evaluation_rows._outcome_digest)."""
    plain = judged_grade(ORDER, observed(), settings=JUDGED, extra=0, verdict=JudgeVerdict(criteria=(
        JudgeCriterion(result='passed', reason='x'), JudgeCriterion(result='passed', reason='y'))))
    assert plain.result == 'passed' and plain.own_result is None and 'own_result' not in plain.model_dump(mode='json')
    withextra = grade([('passed', QUOTE)] * 4)
    assert withextra.model_dump(mode='json')['own_result'] == 'passed'
    from agentogami.capabilities.quality.grading import CaseGrade
    assert CaseGrade.model_validate_json(json.dumps(plain.model_dump(mode='json'))) == plain
    assert CaseGrade.model_validate_json(json.dumps(withextra.model_dump(mode='json'))) == withextra
