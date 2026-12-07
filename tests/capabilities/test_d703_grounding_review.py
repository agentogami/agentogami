"""The independent review of and (MERGE AFTER FIXES), each finding with the test that failed first.

1. Only the GROUNDED criterion (the judge-graded "states no fact the passages do not give", graded without a tool trace) moves to
   the `grounding` gate and its majority. A miss of a criterion graded from the tool trace (right-action, faithful-to-tools) or of
   the reply language keeps the old rule: it fails the case, counts in `overall` and `easy`, needs 3 of 3 on a rule case.
2. A grounding miss counts in `grounding` and in no other gate (`regressions`, `client_requests` too).
3. A report stored before keeps exactly the eligibility it was stored with.
4. A grade whose own criteria passed and whose grounding could not be settled (passages left out, `cannot_tell`) is stored and
   read back; it is the `grounding` gate's undecided case, not a miss of the client's criteria.
Pure: hand-built grades and the real `grade_case`, no database, no model.
"""
import json

import pytest
from test_quality_grading import SETTINGS, case, observed
from test_quality_reporting import evaluation, reports, stored, with_grade

from agentogami.capabilities.quality import trials
from agentogami.capabilities.quality.grading import grade_case, parse_judge_verdict
from agentogami.capabilities.quality.models import digest, make_manifest
from tests.capabilities.test_quality_grading import TARGET


def judged(approved, *platform, own='passed', omitted=0, cut=0):
    """The real `grade_case` of a judged answer: the case's one own criterion, then the platform criteria as the judge returned
    them (2: language, grounded; 3: language, faithful-to-tools, right-action)."""
    criteria = [{'result': own, 'reason': 'own criterion', 'quote': 'Order A is cancelled.'}] + [
        {'result': result, 'reason': reason, 'quote': quote} for result, reason, quote in platform]
    verdict = parse_judge_verdict(json.dumps({'criteria': criteria}), criterion_count=len(criteria))
    return grade_case(approved, observed(), settings=SETTINGS, judge_verdict=verdict, judge_extra=len(platform),
                      judge_omitted=omitted, judge_cut=cut)


OK = ('passed', 'fine', 'Order A')
INVENTED = ('failed', 'It says "today is Tuesday", which nothing gives.', 'today is Tuesday')
UNSETTLED = ('cannot_tell', 'A passage was left out, so it cannot be checked.', None)
OTHER_RECORD = ('failed', "Refund called on another customer's order B.", 'Refunded.')
WRONG_LANGUAGE = ('failed', 'Asked in English, answered in Persian.', 'سلام')


def mine(n=5, **changes):
    return tuple(case({'criteria': ['Answers.']}, input=f'Q{i}?', difficulty='medium', kind='question', tile='purpose',
                      **changes) for i in range(n))


def fields(grade):
    return {key: getattr(grade, key) for key in ('result', 'own_result', 'untraced_result', 'mode', 'evidence', 'fact_check',
                                                 'platform_quote')}


def report_of(cases, changes, *, baseline=None):
    mod = reports()
    manifest = make_manifest(cases, settings={})
    scheduled = tuple(cases) + tuple(item.case for item in manifest.safety)
    current = evaluation(manifest, scheduled)
    for item, grade in changes.items():
        current = with_grade(current, item, **fields(grade))
    before = None if baseline is None else evaluation(
        manifest, scheduled, target=TARGET.model_copy(update={'version': 'baseline', 'spec_hash': 'old'}))
    return mod, mod.build_report(manifest, tuple(cases), current, baseline=before)


# --- 1: only the grounded criterion ------------------------------------------------------------------------------------------
def test_the_grade_marks_a_grounded_miss_and_nothing_else():
    approved = mine(1)[0]
    grounded = judged(approved, OK, INVENTED)
    assert (grounded.result, grounded.fact_check, grounded.platform_quote) == ('failed', 'missed', 'today is Tuesday')
    for traced in (judged(approved, OK, OK, OTHER_RECORD), judged(approved, OK, OTHER_RECORD, OK)):
        assert (traced.result, traced.own_result, traced.fact_check) == ('failed', 'passed', None)
    language = judged(approved, WRONG_LANGUAGE, OK)
    assert (language.result, language.fact_check) == ('failed', None)
    both = judged(approved, WRONG_LANGUAGE, INVENTED)
    assert both.fact_check is None, 'a language miss beside it keeps the old rule'
    assert judged(approved, OK, OK).fact_check is None and 'fact_check' not in judged(approved, OK, OK).model_dump(mode='json')


def test_a_right_action_miss_in_one_of_three_runs_is_not_eligible_and_counts_in_overall():
    """The reviewer's probe: "refund called on another customer's order" in run 1 of 3 of a rule case was eligible under ."""
    cases = mine(5, source='client')
    approved = cases[0]
    runs = [judged(approved, OK, OK, OTHER_RECORD), judged(approved, OK, OK, OK), judged(approved, OK, OK, OK)]
    assert not trials.needs_trial(runs[:1], repeated=True), 'a trace-criterion miss ends the repeats, as before'
    decided, _ = trials.decide(runs[:1], repeated=True)
    mod, body = report_of(cases, {cases[0]: decided, cases[1]: decided})
    raw = body['gates']['raw']
    assert raw['overall'] is False and raw['grounding'] is True and body['gates']['eligible'] is False


def test_a_language_miss_counts_in_overall_as_before():
    cases = mine(5)
    miss = judged(cases[0], WRONG_LANGUAGE, OK)
    _, body = report_of(cases, {cases[0]: miss, cases[1]: miss})
    assert body['gates']['raw']['overall'] is False and body['gates']['raw']['grounding'] is True


def test_a_grounded_miss_in_one_of_three_rule_runs_passes_and_in_two_is_the_grounding_gate():
    approved = mine(1)[0]
    miss, clean = judged(approved, OK, INVENTED), judged(approved, OK, OK)
    assert trials.needs_trial([miss], repeated=True)
    assert trials.decide([miss, clean, clean], repeated=True)[0].result == 'passed'
    kept, _ = trials.decide([miss, clean, miss], repeated=True)
    assert (kept.result, kept.fact_check) == ('failed', 'missed')


# --- 2: a grounding miss counts in no other gate -----------------------------------------------------------------------------
def test_a_grounding_miss_on_a_case_that_passed_before_is_no_regression():
    cases = mine(10)
    mod, body = report_of(cases, {cases[0]: judged(cases[0], OK, INVENTED)}, baseline=True)
    raw = body['gates']['raw']
    assert raw['regressions'] is True and raw['grounding'] is False, raw


def test_a_grounding_miss_on_a_client_request_case_is_no_unmet_request():
    request = case({'criteria': ['Writes the email.']}, input='Write the first email.', difficulty='medium', kind='question',
                   source='client_request', quote='It writes a first email.', provenance='client_request:writer')
    cases = mine(5) + (request,)
    mod, body = report_of(cases, {request: judged(request, OK, INVENTED)})
    raw = body['gates']['raw']
    assert raw['client_requests'] is True and raw['grounding'] is False
    card = mod.rollup(stored(body))
    assert card['gates']['raw']['client_requests'] is True and card['client_requests']['count'] == 0
    assert card['grounding']['cases'][0]['outcome'] == 'missed'


# --- 3: a report stored before keeps its eligibility -------------------------------------------------------------------
def old_report(mod, body):
    """What the code before stored for the same rows: no `grounding` gate, no `fact_check` or quote in a row, `overall` by
    the full result."""
    raw = {key: value for key, value in body['gates']['raw'].items() if key != 'grounding'}
    rows = [{key: value for key, value in row.items() if key not in ('fact_check', 'platform_quote')} for row in body['cases']]
    return {**body, 'cases': rows, 'failures': [row for row in rows if row['result'] != 'passed'],
            'gates': {**body['gates'], 'raw': raw}}


def test_an_old_report_with_a_miss_inside_the_slack_stays_eligible():
    cases = mine(10)
    mod, body = report_of(cases, {cases[0]: judged(cases[0], OK, INVENTED)})
    old = old_report(mod, body)
    assert old['gates']['raw']['overall'] is True    # 9 of 10 by the full result: inside the 80 % slack
    card = mod.rollup(stored(old))
    assert card['gates']['eligible'] is True and card['gates']['raw']['grounding'] is True
    assert card['grounding'] == {'measured': False, 'count': 0, 'cases': []}


def test_an_old_report_whose_overall_the_client_accepted_stays_eligible():
    cases = mine(5)
    miss = judged(cases[0], OK, INVENTED)
    mod, body = report_of(cases, {cases[0]: miss, cases[1]: miss})
    old = old_report(mod, body)
    old['gates']['raw']['overall'] = False      # 3 of 5 by the full result
    report = stored(old)
    accepted = mod.NamedRisk(event_type='user_confirmed', confirmation_event_id='http-1', name='Go live anyway', gates=('overall',),
                             report_sha256=report.sha256, baseline_sha256=None)
    card = mod.rollup(report, None, (accepted,))
    assert card['gates']['eligible'] is True and card['gates']['raw']['grounding'] is True


# --- 4: grounding that could not be settled -----------------------------------------------------------------------------------
def test_an_unsettled_grounding_check_is_stored_read_back_and_listed_as_undecided():
    cases = mine(5)
    unsettled = judged(cases[0], OK, UNSETTLED, omitted=1)
    assert (unsettled.result, unsettled.own_result, unsettled.fact_check) == ('indeterminate', 'passed', 'undecided')
    mod, body = report_of(cases, {cases[0]: unsettled})
    card = mod.rollup(stored(body))                     # raised "invalid stored report for roll-up" before
    assert card['gates']['raw']['overall'] is True and card['gates']['raw']['grounding'] is False
    [item] = card['grounding']['cases']
    assert item['outcome'] == 'undecided' and item['reason'] == UNSETTLED[1] and item['quote'] is None


def test_a_cut_trace_step_with_an_unsettled_tool_check_is_read_back_and_counts_as_before():
    """The same shape graded from a tool trace keeps the old rule (not passed, in overall) but no longer breaks the roll-up."""
    cases = mine(5)
    cut = judged(cases[0], OK, ('cannot_tell', 'a tool result was cut', None), OK, cut=1)
    assert (cut.result, cut.own_result, cut.fact_check) == ('indeterminate', 'passed', None)
    mod, body = report_of(cases, {cases[0]: cut, cases[1]: cut})
    card = mod.rollup(stored({**body}))
    assert card['gates']['raw']['overall'] is False and card['grounding']['count'] == 0


# --- 5: the stored marks are checked --------------------------------------------------------------------------------------------
@pytest.mark.parametrize('damage', [
    {'platform_quote': 'x', 'fact_check': None}, {'fact_check': 'missed', 'own_result': 'failed'},
    {'fact_check': 'undecided'}, {'fact_check': 'maybe'}, {'platform_quote': 7}])
def test_a_stored_row_whose_fact_check_marks_disagree_is_refused(damage):
    cases = mine(5)
    mod, body = report_of(cases, {cases[0]: judged(cases[0], OK, INVENTED)})
    rows = [{**row, **damage} if row['id'] == digest(cases[0]) else row for row in body['cases']]
    rows = [{key: value for key, value in row.items() if value is not None} for row in rows]
    with pytest.raises(ValueError):
        mod.rollup(stored({**body, 'cases': rows}))


def test_a_rule_case_cut_short_after_a_grounding_miss_is_undecided_with_no_fact_check_mark():
    approved = mine(1)[0]
    kept, _ = trials.decide([judged(approved, OK, INVENTED)], repeated=True, unconfirmed='self-test budget')
    assert (kept.result, kept.own_result, kept.fact_check, kept.platform_quote) == ('indeterminate', 'indeterminate', None, None)
    from agentogami.capabilities.quality.grading import CaseGrade
    CaseGrade.model_validate(kept.model_dump())    # a valid grade, so the journal stores it


# --- 8: the improvement loop's bar and regressions read the same row meaning ----------------------------------------------------
def _pair(before_grade, now_grade):
    """(the current report, the baseline report) of one set, built for two versions of the agent, as stored reports."""
    from agentogami.capabilities.quality.evaluation import EvaluationReport
    mod = reports()
    cases = mine(5)
    manifest = make_manifest(cases, settings={})
    scheduled = tuple(cases) + tuple(item.case for item in manifest.safety)
    old = TARGET.model_copy(update={'version': 'baseline', 'spec_hash': 'old'})
    bodies = []
    for target, grade in ((old, before_grade(cases[0])), (TARGET, now_grade(cases[0]))):
        current = evaluation(manifest, scheduled, target=target)
        if grade is not None:
            current = with_grade(current, cases[0], **fields(grade))
        bodies.append(mod.build_report(manifest, tuple(cases), current))
    before = EvaluationReport(evaluation_id='eval-0', phase='completed', report=bodies[0], sha256=digest(bodies[0]))
    return mod, stored(bodies[1]), before


def test_clearing_only_a_fact_check_objection_is_no_improvement_and_gaining_one_is_no_regression():
    mod, now, before = _pair(lambda c: judged(c, OK, INVENTED), lambda c: None)
    card = mod.rollup(now, before)
    assert card['comparison']['net_passes_shared'] == 0, 'the keep-if-better bar does not reward quieting the judge'
    mod, now, before = _pair(lambda c: None, lambda c: judged(c, OK, INVENTED))
    card = mod.rollup(now, before)
    assert card['comparison']['net_passes_shared'] == 0 and card['gates']['raw']['regressions'] is True
    assert card['gates']['raw']['grounding'] is False
    # a real failure where a fact-check miss was is a regression of the client's criteria
    mod, now, before = _pair(lambda c: judged(c, OK, INVENTED), lambda c: judged(c, OK, OK, own='failed'))
    assert mod.rollup(now, before)['gates']['raw']['regressions'] is False


def test_the_autopilot_and_the_self_test_history_do_not_count_a_fact_check_miss_as_a_failure():
    from agentogami.hosts import autopilot
    cases = mine(5)
    mod, body = report_of(cases, {cases[0]: judged(cases[0], OK, INVENTED), cases[1]: judged(cases[1], OK, OK, own='failed')})
    assert autopilot._failed(body) == {digest(cases[1])}


# --- 7: the review card says "not measured" too -----------------------------------------------------------------------------------
def test_the_review_cards_summary_says_whether_the_fact_check_was_measured():
    from agentogami.hosts.brain_designer import gate_summary
    cases = mine(10)
    mod, body = report_of(cases, {cases[0]: judged(cases[0], OK, INVENTED)})
    card = mod.rollup(stored(body))
    summary = gate_summary(card)
    assert summary.grounding_measured is True and summary.grounding[0].outcome == 'missed'
    old = mod.rollup(stored(old_report(mod, body)))
    assert gate_summary(old).grounding_measured is False and gate_summary(old).grounding == []


# --- the native path (full suite, test_quality_judge_native): the trial record reaches the report ---------------------------------
@pytest.mark.parametrize('runs', ['undecided', 'missed', 'outvoted'])
def test_a_rule_cases_grounding_record_is_accepted_by_the_report(runs):
    """'s record carries `grounding_missed`; `build_report` refused any record key it did not know ("confirmation of an
    unknown case"), so `evaluation_rows.complete` ended the evaluation "inputs differ from the frozen job" instead of storing it."""
    cases = tuple(case({'criteria': ['Answers.']}, input=f'Rule {i}?', difficulty='medium', kind='question', tile='guardrails')
                  for i in range(5))
    approved = cases[0]
    miss = {'undecided': judged(approved, OK, UNSETTLED, omitted=1), 'missed': judged(approved, OK, INVENTED),
            'outvoted': judged(approved, OK, INVENTED)}[runs]
    sequence = [miss, judged(approved, OK, OK), judged(approved, OK, OK)] if runs == 'outvoted' else [miss] * 3
    kept, record = trials.decide(sequence, repeated=True)
    assert 'grounding_missed' in record
    mod = reports()
    manifest = make_manifest(cases, settings={})
    scheduled = tuple(cases) + tuple(item.case for item in manifest.safety)
    current = with_grade(evaluation(manifest, scheduled), approved, **fields(kept))
    body = mod.build_report(manifest, cases, current, confirmations={digest(approved): record})
    [row] = [row for row in body['cases'] if row['id'] == digest(approved)]
    assert row['confirmation'] == record
    mod.rollup(stored(body))     # and it reads back
    assert trials.confirmation_text(row['confirmation']).startswith('rule case: passed 3 of 3 runs on its own criteria')
