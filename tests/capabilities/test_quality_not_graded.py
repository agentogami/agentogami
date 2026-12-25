"""A self-test case that was never graded is reported as not graded: never "the check could not tell" and never "not met".

Production, 2026-12-11: a website visitor assistant's first self-test read "2 of 11 test questions passed, 8 could not be graded".
Every test written from the client's own words then said "The check could not tell whether the agent's answer passed it", and the
summary under it listed the same four as "not met". None of them had been judged: each case's run (or its judge's run) had been
stopped by a spending limit (`limit_reached`, reason `budget`) before there was an answer or a verdict, and the live agent answered
the same questions correctly. "Not graded" (no verdict exists), "could not tell" (the judge looked and could not decide) and "not
met" (the answer failed) are three different results, in the list, in the summary and in the counts the score bar draws.

Pure: the grades come from the real `grade_case` (a scripted judge verdict where one is judged), the reports from the real
`build_report` and `rollup`, the card's view from the host's `gate_summary`.
"""
import json

from test_d709_request_criterion import QUOTE, judged, mine, written
from test_quality_grading import SETTINGS, event, observed
from test_quality_reporting import evaluation, reports, stored, with_grade

from agentogami.capabilities.quality.grading import grade_case
from agentogami.capabilities.quality.models import digest, make_manifest

GRADE_FIELDS = ('result', 'own_result', 'mode', 'evidence', 'request_result', 'fact_check', 'platform_quote', 'incomplete',
                'could_not_run')


def card_of(changes):
    """The read-side card (`rollup`) of a report of nine ordinary cases and the client-request cases in `changes`."""
    mod = reports()
    cases = mine(9) + tuple(changes)
    manifest = make_manifest(cases, settings={})
    current = evaluation(manifest, tuple(cases) + tuple(item.case for item in manifest.safety))
    for item, grade in changes.items():
        current = with_grade(current, item, **{key: getattr(grade, key) for key in GRADE_FIELDS})
    body = mod.build_report(manifest, cases, current)
    return mod.rollup(stored(body), quotes={digest(item): QUOTE for item in changes})


def stopped_on_budget(case):
    """The case's run, stopped by a spending limit before the agent answered."""
    run = observed(events=(event(1, 'run.admitted'), event(2, 'run.limit_reached', {'limit_reason': 'budget'})),
                   status='limit_reached', limit_reason='budget')
    return grade_case(case, run, settings=SETTINGS)


def test_a_run_stopped_by_a_spending_limit_says_which_limit():
    grade = stopped_on_budget(written())
    assert (grade.result, grade.incomplete) == ('indeterminate', True)
    assert grade.evidence == ('run stopped before completing (limit_reached: budget)',)


def test_a_request_case_whose_run_was_stopped_is_not_graded_neither_undecided_nor_unmet():
    case = written()
    card = card_of({case: stopped_on_budget(case)})
    [listed] = card['client_requests']['cases']
    assert listed['outcome'] == 'not_graded', 'the check never saw an answer: it could not "tell" anything'
    [test] = card['client_requests']['tests']
    assert (test['met'], test['graded']) == (False, False), 'not met is said only of an answer that failed'


def test_a_request_case_whose_judge_run_was_stopped_is_not_graded():
    case = written()
    grade = judged(case, ('passed', 'passed', 'passed')).model_copy(update={
        'result': 'indeterminate', 'own_result': None, 'request_result': None, 'incomplete': True,
        'evidence': ('judge run ended limit_reached without a verdict',)})
    card = card_of({case: grade})
    assert card['client_requests']['cases'][0]['outcome'] == 'not_graded'
    assert card['client_requests']['tests'][0]['graded'] is False


def test_an_answer_that_invents_a_fact_still_fails_the_request_and_is_not_met():
    """The attack: an agent that states a price neither the client nor the knowledge gave is still `not met`; the not-graded
    outcome never softens a real failure."""
    case = written()
    verdict = judged(case, ('failed', 'passed', 'passed'))
    card = card_of({case: verdict})
    [listed] = card['client_requests']['cases']
    assert listed['outcome'] == 'failed'
    [test] = card['client_requests']['tests']
    assert (test['met'], test['graded']) == (False, True)
    assert card['gates']['raw']['client_requests'] is False


def test_a_judge_that_could_not_tell_stays_undecided_and_is_not_graded_in_the_summary():
    case = written()
    card = card_of({case: judged(case, ('cannot_tell', 'passed', 'passed'))})
    assert card['client_requests']['cases'][0]['outcome'] == 'undecided'
    assert card['client_requests']['tests'][0]['graded'] is False


def test_a_met_request_is_graded_and_met():
    case = written()
    card = card_of({case: judged(case, ('passed', 'passed', 'passed'))})
    assert card['client_requests']['cases'] == []
    assert [(item['met'], item['graded']) for item in card['client_requests']['tests']] == [(True, True)]


def test_a_request_the_test_could_not_run_says_so_and_a_met_one_whose_question_did_not_pass_is_open():
    """The Tests page said "not graded" of a request whose question never ran, and the panel said "met." of one whose question was not
    graded. Both read these marks; the attack: a request that ran and failed is neither."""
    from agentogami.hosts.brain_designer import final_test, gate_summary
    gap, half, failing = written(), written(question='Which tables can I order this week?'), written(question='Delete last month\'s orders.')
    card = card_of({gap: judged(gap, ('passed', 'passed', 'passed')).model_copy(update={
                        'result': 'invalid', 'own_result': None, 'request_result': None, 'could_not_run': True,
                        'evidence': ('the platform could not run this case in the test world',)}),
                    half: judged(half, ('passed', 'passed', 'cannot_tell')),
                    failing: judged(failing, ('failed', 'passed', 'passed'))})
    marks = {item['name']: (item['met'], item['graded'], item['could_not_run'], item['open']) for item in card['client_requests']['tests']}
    assert marks == {gap.input: (False, False, True, True), half.input: (True, True, False, True), failing.input: (False, True, False, True)}
    summary = gate_summary(json.loads(json.dumps(card)))
    assert {item.question: (item.could_not_run, item.open) for item in summary.client_request_tests} == {
        gap.input: (True, True), half.input: (False, True), failing.input: (False, True)}
    assert final_test(summary, open_tests=False).untested == 1, 'the header and the chat say "could not run" apart too'
    assert card['totals']['could_not_run'] == 1 == card['by_source']['client_request']['could_not_run']


def test_the_cards_view_keeps_not_graded_apart_from_failed():
    """The host's view the Studio card draws from (`gate_summary`): the summary's line per request, and the failed count the
    score bar paints red; the cases that were not graded are the rest of the bar, never red."""
    from agentogami.hosts.brain_designer import gate_summary
    stopped, failing = written(), written(question='Please delete last month\'s refunded orders from the report.')
    card = card_of({stopped: stopped_on_budget(stopped), failing: judged(failing, ('failed', 'passed', 'passed'))})
    summary = gate_summary(json.loads(json.dumps(card)))
    assert sorted((item.question, item.met, item.graded) for item in summary.client_request_tests) == sorted([
        (stopped.input, False, False), (failing.input, False, True)])
    assert {item.question: item.outcome for item in summary.client_requests} == {
        stopped.input: 'not_graded', failing.input: 'failed'}
    assert (summary.passed, summary.failed, summary.of) == (card['totals']['passed'], 1, card['totals']['of'])
    assert summary.failed < summary.of - summary.passed, 'the stopped case is not counted as a failure'


def test_the_review_cards_test_summary_carries_the_failed_count_so_studio_counts_the_graded_tests():
    """The header, the Tests chip and the report count the graded tests from the review card's `test` (`final_test`): its `failed`
    lets Studio say "1 of 2 graded passed, 1 not graded" instead of "1 of 3 passed". Plant: `final_test` without `failed`."""
    from agentogami.hosts.brain_designer import final_test, gate_summary
    stopped, failing = written(), written(question='Please delete last month\'s refunded orders from the report.')
    card = card_of({stopped: stopped_on_budget(stopped), failing: judged(failing, ('failed', 'passed', 'passed'))})
    test = final_test(gate_summary(json.loads(json.dumps(card))), open_tests=False)
    assert (test.passed, test.failed, test.of) == (card['totals']['passed'], 1, card['totals']['of'])
    assert test.of - test.passed - test.failed >= 1, 'the stopped case is left for Studio to say as not graded'


def test_a_test_that_graded_nothing_says_why_from_each_cases_stored_reason():
    """Final pass S1-X1: every answer was given and the checker's requests all failed, so every case ended without a verdict. The
    header said "15 test questions could not run" (false: they ran) and the panel "0 of 15 passed". The review card's `test` now says
    why nothing was graded, from the stored reasons: the test world could not run them, a limit stopped them, or no verdict.
    Plant: `ungraded` from the count alone (always "could not run")."""
    from agentogami.hosts.brain_designer import final_test, gate_summary
    cases = written(), written(question='Please delete last month\'s refunded orders from the report.')
    stopped = card_of({case: stopped_on_budget(case) for case in cases})
    summary = gate_summary(json.loads(json.dumps(stopped)))
    summary = summary.model_copy(update={'passed': 0, 'failed': 0})       # the nine ordinary cases too: nothing graded at all
    assert summary.incomplete == 2 and final_test(summary, open_tests=False).ungraded == 'stopped'
    no_verdict = summary.model_copy(update={'incomplete': 0, 'invalid': summary.of, 'untested': 0})
    test = final_test(no_verdict, open_tests=False)
    assert (test.state, test.ungraded, test.of) == ('not_run', 'no_verdict', summary.of), 'answered, not judged: never "could not run"'
    could_not = no_verdict.model_copy(update={'untested': summary.of})
    assert final_test(could_not, open_tests=False).ungraded == 'could_not_run'
    graded = final_test(gate_summary(json.loads(json.dumps(card_of({})))), open_tests=False)
    assert graded.ungraded is None, 'a test that graded answers needs no reason'


def test_the_test_summary_carries_why_the_self_test_stopped_so_the_header_can_say_it():
    """A self-test the checker's model provider stopped (`judge_refused`) said why only on the Quality tab: the header and the Tests
    panel read the review card's `test`, which did not carry the reason. It now carries the report's own `incomplete_reason`
    (read only, never decided here); a report that finished carries none. Plant: the field left unset."""
    from agentogami.hosts.brain_designer import final_test, gate_summary
    stopped = json.loads(json.dumps(card_of({})))
    stopped['incomplete_reason'] = 'judge_refused'
    summary = gate_summary(stopped)
    assert summary.incomplete_reason == 'judge_refused'
    assert final_test(summary, open_tests=False).stop_reason == 'judge_refused'
    none_ran = summary.model_copy(update={'invalid': summary.of})
    assert final_test(none_ran, open_tests=False).stop_reason == 'judge_refused', 'also when nothing could be graded'
    finished = gate_summary(json.loads(json.dumps(card_of({}))))
    assert finished.incomplete_reason is None and final_test(finished, open_tests=False).stop_reason is None
