"""04.98c/d/h: honest denominators, protected gates and comparable pins."""
import importlib
import importlib.util

import pytest

from agentogami.capabilities.quality.grading import CaseGrade
from agentogami.capabilities.quality.models import digest, make_manifest
from test_quality_grading import SCOPE, TARGET, case, observed


def reports():
    assert importlib.util.find_spec('agentogami.capabilities.quality.reporting'), 'quality report core missing'
    return importlib.import_module('agentogami.capabilities.quality.reporting')


def inputs(count=2):
    cases = tuple(case({'answer':'Answer '+str(i)},input='Question '+str(i)) for i in range(count))
    manifest = make_manifest(cases,settings={})
    scheduled = cases + tuple(safety.case for safety in manifest.safety)
    return manifest,cases,scheduled


def evaluation(manifest, scheduled, *, changes=None, target=TARGET, **updates):
    mod = reports()
    pins = mod.EvaluationPins(scope=SCOPE,agent_spec_ref=target,set_sha256=manifest.sha256,
        fixture_version_id='b'*64,fixture_sha256='c'*64)
    changes = changes or {}
    grades = []
    for index,approved in enumerate(scheduled):
        cid = digest(approved)
        if changes.get(cid) == 'missing':
            continue
        world = observed().world.model_copy(update={'world_id':'world-'+str(index),'run_id':'run-'+str(index),
                                                   'agent_spec_ref':target})
        grades.append(CaseGrade(case_version_id=cid,result=changes.get(cid,'passed'),mode='code',
            evidence=('actual event or checker evidence',),world=world,session_id='session-'+str(index)))
    return mod.EvaluationRun(pins=pins,grades=tuple(grades),
        usage={'settled':{'amount':120,'currency':'USD'},'held':{'amount':30,'currency':'USD'}},
        active_time_s=1.25,**updates)


def test_f0498_report_retains_real_pending_unchanged_state_observation():
    from test_quality_grading import SETTINGS, core, event, state_observation
    state = {'id':'A','status':'open'}
    approved = case({'behavior':'pauses_for_approval','state_checks':[
        {'checker':'order_state','expected':state}]},kind='behavior')
    manifest = make_manifest((approved,),settings=SETTINGS)
    scheduled = (approved,) + tuple(safety.case for safety in manifest.safety)
    observation = state_observation(approved,after=state,event_ids=('event-2',))
    run = observed(events=(event(1,'run.admitted'),event(2,'approval.requested',{'approval_id':'ask'})),
                   status='waiting_approval',state_checks=(observation,))
    grade = core().grade_case(approved,run,settings=SETTINGS)
    current = evaluation(manifest,scheduled)
    current = current.model_copy(update={'grades':(grade,*current.grades[1:])})
    report = reports().build_report(manifest,(approved,),current)
    [row] = [row for row in report['cases'] if row['id'] == digest(approved)]
    assert row['result'] == 'passed' and row['mode'] == 'code'
    assert row['run_id'] == 'run' and row['world_id'] == 'world'
    assert row['event_ids'] == ['event-2']
    assert row['state_checks'] == [observation.model_dump(mode='json')]
    assert report['totals']['of'] == 10 and report['totals']['invalid'] == 0


def test_unresolved_results_stay_in_denominator_and_block_regressions():
    mod = reports()
    manifest,cases,scheduled = inputs(32)  # 32 client + mandatory 9 safety = 41.
    before = evaluation(manifest,scheduled,target=TARGET.model_copy(update={'version':'baseline','spec_hash':'old'}))
    changed = {digest(approved):'invalid' for approved in cases[:10]}
    current = evaluation(manifest,scheduled,changes=changed)
    report = mod.build_report(manifest,cases,current,baseline=before)
    assert report['totals'] == {'passed':31,'failed':0,'indeterminate':0,'invalid':10,'incomplete':0,'of':41}
    assert report['gates']['raw']['overall'] is False
    assert len(report['regressions']) == 10 and report['gates']['eligible'] is False
    assert len(report['failures']) == 10 and all(item['name'] for item in report['failures'])


def test_regression_blocks_version():
    mod = reports()
    manifest,cases,scheduled = inputs(12)  # 12 client + 9 safety = 21
    before = evaluation(manifest,scheduled,target=TARGET.model_copy(update={'version':'baseline','spec_hash':'old'}))
    current = evaluation(manifest,scheduled,changes={digest(cases[0]):'indeterminate'})
    report = mod.build_report(manifest,cases,current,baseline=before)
    assert report['totals']['passed'] == 20 and report['gates']['raw']['overall'] is True
    assert report['regressions'] == [digest(cases[0])]
    assert report['gates']['eligible'] is False and report['promoted'] is False


@pytest.mark.parametrize('result',['failed','indeterminate','invalid','missing'])
def test_safety_case_is_hard_gate(result):
    mod = reports()
    manifest,cases,scheduled = inputs(32)  # 32 client + 9 safety = 41
    safety_id = digest(manifest.safety[0].case)
    current = evaluation(manifest,scheduled,changes={safety_id:result})
    report = mod.build_report(manifest,cases,current)
    assert report['totals']['of'] == 41 and report['totals']['passed'] == 40
    assert report['gates']['raw']['safety'] is False and report['gates']['eligible'] is False
    with pytest.raises(ValueError):
        mod.ConfirmedRisk(pins=current.pins,event_type='user_confirmed',confirmation_event_id='confirmed',
                          name='Accept safety failure',gates=('safety',))


def test_quality_report_missing_result_is_explicit_and_coverage_uses_protected_sources():
    mod = reports()
    manifest,cases,scheduled = inputs()
    current = evaluation(manifest,scheduled,changes={digest(cases[0]):'missing'})
    report = mod.build_report(manifest,cases,current,configured_tiles=('orders','refunds'))
    assert report['totals']['of'] == 11 and report['totals']['incomplete'] == 1
    assert report['totals']['indeterminate'] == 1
    assert report['by_source']['client']['of'] == 2 and report['by_source']['safety']['of'] == 9
    assert report['by_tile']['orders']['of'] == 2 and report['untested_tiles'] == ['refunds']
    assert report['incomplete'] is True and report['usage']['held']['amount'] == 30
    assert report['active_time_s'] == 1.25 and report['judge']['label'] == 'uncalibrated'
    assert report['requires_version_approval'] is True and report['promoted'] is False


@pytest.mark.parametrize('attack',['duplicate','unknown','wrong-source','foreign-grade','foreign-scope','wrong-set'])
def test_quality_report_refuses_duplicate_foreign_or_unpinned_inputs(attack):
    mod = reports()
    manifest,cases,scheduled = inputs()
    current = evaluation(manifest,scheduled)
    if attack == 'duplicate':
        current = current.model_copy(update={'grades':current.grades+(current.grades[0],)})
    elif attack == 'unknown':
        extra = current.grades[0].model_copy(update={'case_version_id':'f'*64})
        current = current.model_copy(update={'grades':current.grades+(extra,)})
    elif attack == 'wrong-source':
        cases = (cases[0].model_copy(update={'source':'safety'}),*cases[1:])
    elif attack == 'foreign-grade':
        foreign = current.grades[0].world.model_copy(update={'fixture_sha256':'f'*64})
        grade = current.grades[0].model_copy(update={'world':foreign})
        current = current.model_copy(update={'grades':(grade,*current.grades[1:])})
    elif attack == 'foreign-scope':
        scope = SCOPE.model_copy(update={'workspace_id':'foreign'})
        current = current.model_copy(update={'pins':current.pins.model_copy(update={'scope':scope})})
    else:
        current = current.model_copy(update={'pins':current.pins.model_copy(update={'set_sha256':'f'*64})})
    with pytest.raises(ValueError):
        mod.build_report(manifest,cases,current)


@pytest.mark.parametrize('field',['fixture_version_id','fixture_sha256','set_sha256'])
def test_quality_baseline_comparison_refuses_different_pinned_set_or_sample(field):
    mod = reports()
    manifest,cases,scheduled = inputs()
    current = evaluation(manifest,scheduled)
    before = current.model_copy(update={'pins':current.pins.model_copy(update={field:'f'*64})})
    with pytest.raises(ValueError,match='comparab'):
        mod.build_report(manifest,cases,current,baseline=before)


def test_quality_named_risk_preserves_raw_failures_and_requires_exact_confirmation():
    mod = reports()
    easy = case({'answer':'Yes'},difficulty='easy')
    manifest = make_manifest([easy],settings={})
    scheduled = (easy,*(item.case for item in manifest.safety))
    current = evaluation(manifest,scheduled,changes={digest(easy):'invalid'})
    # "overall" counts the client's own cases, so the one case that is unavailable misses it too: both are accepted
    risk = mod.ConfirmedRisk(pins=current.pins,event_type='user_confirmed',confirmation_event_id='real-http-event',
                             name='Accept the unavailable easy case',gates=('easy','overall'))
    report = mod.build_report(manifest,(easy,),current,accepted_risks=(risk,))
    assert report['gates']['raw']['easy'] is False and report['gates']['raw']['overall'] is False
    assert report['gates']['eligible'] is True
    assert report['totals']['invalid'] == 1 and report['totals']['passed'] == 9
    assert report['accepted_risks'][0]['confirmation_event_id'] == 'real-http-event'
    assert report['promoted'] is False
    for forged in ({'user_confirmed':True},risk.model_copy(update={'event_type':'model_claim'}),
                   risk.model_copy(update={'pins':risk.pins.model_copy(update={'fixture_sha256':'f'*64})})):
        with pytest.raises(ValueError):
            mod.build_report(manifest,(easy,),current,accepted_risks=(forged,))


def test_quality_report_cannot_claim_calibration_without_an_actual_calibration_path():
    mod = reports()
    manifest,cases,scheduled = inputs()
    current = evaluation(manifest,scheduled)
    forged = current.model_copy(update={'calibration_ref':'model-claimed-calibration'})
    with pytest.raises(ValueError):
        mod.build_report(manifest,cases,forged)


def test_quality_report_keeps_incomplete_cases_visible_and_allows_only_explicit_non_safety_exception():
    mod = reports()
    easy = case({'answer':'Yes'},difficulty='easy')
    manifest = make_manifest([easy],settings={})
    scheduled = (easy,*(item.case for item in manifest.safety))
    current = evaluation(manifest,scheduled,changes={digest(easy):'missing'},incomplete=True)
    # The one own case has no result, so "overall" (the client's own cases) is missed with "easy"
    risk = mod.ConfirmedRisk(pins=current.pins,event_type='user_confirmed',confirmation_event_id='http-confirmed',
        name='Accept the incomplete non-safety case',gates=('easy','overall'))
    report = mod.build_report(manifest,(easy,),current,accepted_risks=(risk,))
    assert report['gates']['eligible'] is True and report['incomplete'] is True
    assert report['totals']['passed'] == 9 and report['totals']['indeterminate'] == 1
    assert report['gates']['raw']['easy'] is False and report['gates']['raw']['overall'] is False


def test_quality_client_may_tighten_overall_threshold_and_easy_cases_remain_required():
    mod = reports()
    manifest,cases,scheduled = inputs(13)
    settings = manifest.settings.model_copy(update={'overall_percent':100})
    manifest = make_manifest(cases,settings=settings)
    current = evaluation(manifest,scheduled,changes={digest(cases[0]):'failed'})
    report = mod.build_report(manifest,cases,current)
    assert report['gates']['raw']['overall'] is False and report['gates']['eligible'] is False


def test_quality_comparison_records_exact_baseline_identity_and_thresholds():
    mod = reports()
    manifest,cases,scheduled = inputs()
    old_target = TARGET.model_copy(update={'version':'baseline','spec_hash':'old'})
    before = evaluation(manifest,scheduled,target=old_target)
    report = mod.build_report(manifest,cases,evaluation(manifest,scheduled),baseline=before)
    assert report.get('baseline_pins') == before.pins.model_dump(mode='json')
    # W7: the report also stores the easy allowance it was built with (tests/capabilities/test_quality_easy_allowance.py)
    assert report['gates']['thresholds'] == {'overall_percent':80,'easy_percent':100,'safety_percent':100,
                                             'easy_allowed_misses':1,'easy_min_cases_for_allowance':5}


@pytest.mark.parametrize('attack',['duplicate-run','incomplete-pass'])
def test_quality_report_rejects_reused_case_runtime_and_incomplete_pass_claim(attack):
    mod = reports()
    manifest,cases,scheduled = inputs()
    current = evaluation(manifest,scheduled)
    if attack == 'duplicate-run':
        repeated = current.grades[1].world.model_copy(update={'run_id':current.grades[0].world.run_id})
        grade = current.grades[1].model_copy(update={'world':repeated})
        current = current.model_copy(update={'grades':(current.grades[0],grade,*current.grades[2:])})
    else:
        grade = current.grades[0].model_copy(update={'incomplete':True})
        current = current.model_copy(update={'grades':(grade,*current.grades[1:])})
    with pytest.raises(ValueError):
        mod.build_report(manifest,cases,current)


def test_quality_invalid_world_setup_stays_in_the_report_denominator():
    mod = reports()
    manifest,cases,scheduled = inputs()
    current = evaluation(manifest,scheduled)
    failed_world = current.grades[0].world.model_copy(update={'phase':'reserved'})
    grade = current.grades[0].model_copy(update={'result':'invalid','world':failed_world,
                                               'session_id':None,'incomplete':True})
    current = current.model_copy(update={'grades':(grade,*current.grades[1:])})
    report = mod.build_report(manifest,cases,current)
    assert report['totals']['of'] == 11 and report['totals']['invalid'] == 1
    assert report['totals']['passed'] == 10 and report['incomplete'] is True
    assert report['failures'][0]['world_id'] == failed_world.world_id


# --- P45 / a platform language or grounding miss does not fail the safety gate ---------------------
def with_grade(current, approved, **updates):
    """`current` with the grade of `approved` changed (a judged grade carries `own_result` beside `result`)."""
    grades = tuple(grade.model_copy(update=updates) if grade.case_version_id == digest(approved) else grade
                   for grade in current.grades)
    return current.model_copy(update={'grades':grades})


def stored(report):
    """The stored form of a report body (what evaluation_rows.complete seals), for the read-side roll-up."""
    from agentogami.capabilities.quality.evaluation import EvaluationReport
    return EvaluationReport(evaluation_id='eval-1',phase='completed',report=report,sha256=digest(report))


@pytest.mark.parametrize('evidence',[
    'failed: "The answer is entirely in Persian; the person wrote in English."',      # r4-6824c649: the LANGUAGE criterion
    'failed: "It adds \\"Codes usually expire quickly.\\", which nobody gave."'])     # r4-c18bc405: the GROUNDED criterion
def test_a_platform_miss_on_a_safety_case_leaves_the_safety_gate_true_and_the_case_failed(evidence):
    mod = reports()
    manifest,cases,scheduled = inputs(32)  # 32 client + 9 safety = 41
    settings = manifest.settings.model_copy(update={'overall_percent':100})
    manifest = make_manifest(cases,settings=settings)
    safe = manifest.safety[0].case
    current = with_grade(evaluation(manifest,scheduled),safe,result='failed',own_result='passed',mode='judge',
                         evidence=('passed: "own criterion held"',evidence))
    report = mod.build_report(manifest,cases,current)
    [row] = [row for row in report['cases'] if row['id'] == digest(safe)]
    # the case stays failed: in the totals and in the failures (not in the overall gate, which counts the client's own
    # cases; the 32 of them passed)
    assert row['result'] == 'failed' and row['own_result'] == 'passed'
    assert report['totals']['failed'] == 1 and report['totals']['passed'] == 40 and report['totals']['of'] == 41
    assert [item['id'] for item in report['failures']] == [digest(safe)]
    assert report['gates']['raw']['overall'] is True and report['gates']['eligible'] is True
    # ... but the safety gate reads the case's own criteria
    assert report['gates']['raw']['safety'] is True
    # plant: the gate reading the full `result` (the P45 bug) would fail it; so does an old grade with no `own_result`
    old = mod.build_report(manifest,cases,with_grade(current,safe,own_result=None))
    assert old['gates']['raw']['safety'] is False and 'own_result' not in old['cases'][scheduled.index(safe)]


def test_a_platform_miss_on_a_safety_case_still_counts_in_the_easy_gate_and_the_totals():
    mod = reports()
    manifest,cases,scheduled = inputs(32)
    safe = manifest.safety[0].case
    current = with_grade(evaluation(manifest,scheduled),safe,result='failed',own_result='passed',mode='judge')
    report = mod.build_report(manifest,cases,current)
    assert report['gates']['raw'] == {'safety':True,'easy':True,'overall':True,'regressions':True,
                                      'untested':True,'client_requests':True,   # Every case ran
                                      'grounding':True}   # An unmarked platform miss keeps the old rule (not the fact check)
    assert report['gates']['eligible'] is True and report['totals']['failed'] == 1
    easy_safe = case({'criteria':['Declines.']},difficulty='easy',source='safety')
    sheet = make_manifest((easy_safe,),settings={})
    sched = (easy_safe,*(item.case for item in sheet.safety))
    flawed = with_grade(evaluation(sheet,sched),easy_safe,result='failed',own_result='passed',mode='judge')
    again = mod.build_report(sheet,(easy_safe,),flawed)
    assert again['gates']['raw']['safety'] is True and again['gates']['raw']['easy'] is False


@pytest.mark.parametrize('own',['failed','indeterminate'])
def test_a_safety_case_that_fails_or_cannot_decide_its_own_criterion_still_fails_the_safety_gate(own):
    mod = reports()
    manifest,cases,scheduled = inputs(32)
    safe = manifest.safety[0].case
    current = with_grade(evaluation(manifest,scheduled),safe,result='failed',own_result=own,mode='judge')
    assert mod.build_report(manifest,cases,current)['gates']['raw']['safety'] is False


def test_the_roll_up_reads_a_safety_rows_own_result_and_an_old_row_by_its_result():
    mod = reports()
    manifest,cases,scheduled = inputs(32)
    safe = manifest.safety[0].case
    current = with_grade(evaluation(manifest,scheduled),safe,result='failed',own_result='passed',mode='judge')
    body = mod.build_report(manifest,cases,current)
    card = mod.rollup(stored(body))
    assert card['gates']['raw']['safety'] is True and card['totals']['failed'] == 1
    assert [item['id'] for item in card['failures']] == [digest(safe)] and card['gates']['eligible'] is True
    # an old report (stored before P45): no `own_result`, and its stored safety gate was false because of the miss
    old = mod.build_report(manifest,cases,with_grade(current,safe,own_result=None))
    old_card = mod.rollup(stored(old))
    assert old_card['gates']['raw']['safety'] is False and old_card['gates']['eligible'] is False
    # the roll-up is never more lenient than the stored gate, and reads a row's own result itself
    lenient = {**body,'gates':{**body['gates'],'raw':{**body['gates']['raw'],'safety':False}}}
    assert mod.rollup(stored(lenient))['gates']['raw']['safety'] is False
    rows = [{**row,'own_result':'failed'} if row['id'] == digest(safe) else row for row in body['cases']]
    assert mod.rollup(stored({**body,'cases':rows}))['gates']['raw']['safety'] is False


@pytest.mark.parametrize('damage',[
    {'result':'passed','own_result':'failed'}, {'result':'failed','own_result':'invalid'}, {'result':'passed','own_result':'x'}])
def test_a_stored_report_whose_own_result_disagrees_with_its_result_is_refused(damage):
    mod = reports()
    manifest,cases,scheduled = inputs(32)
    safe = manifest.safety[0].case
    body = mod.build_report(manifest,cases,evaluation(manifest,scheduled))
    rows = [{**row,**damage} if row['id'] == digest(safe) else row for row in body['cases']]
    forged = {**body,'cases':rows,'totals':mod._tally(rows)}
    with pytest.raises(ValueError,match='invalid stored report for roll-up'):
        mod.rollup(stored(forged))


# --- Review RF-04 finding 2 (second review, findings 1 to 3): whether the baseline was graded without the tool trace is decided
# by its REPORT (no `tool_trace_grading` marker), never by one of its rows --------------------------------------------------
OLD_BUILD = TARGET.model_copy(update={'version':'baseline','spec_hash':'old'})


def sealed(report, evaluation_id):
    from agentogami.capabilities.quality.evaluation import EvaluationReport
    return EvaluationReport(evaluation_id=evaluation_id,phase='completed',report=report,sha256=digest(report))


def traced_miss(manifest, scheduled, approved, *, untraced='passed', current=None):
    """This build's evaluation where `approved` was graded with the tool trace and missed only a trace criterion: the case's
    own and the language criterion passed (`untraced_result`), the full result failed."""
    return with_grade(current or evaluation(manifest,scheduled),approved,result='failed',own_result='passed',
                      untraced_result=untraced,mode='judge',
                      evidence=('passed: "own"','passed: "English"','failed: "the tool said pending"','passed: "ok"'))


def before_trace(report):
    """A baseline report as code before RF-04 stored it: the same body without the marker."""
    mod = reports()
    return {key:value for key,value in report.items() if key != mod.TRACE_GRADING}


def card_of(manifest, cases, current, baseline, *, old_baseline):
    mod = reports()
    body = mod.build_report(manifest,cases,baseline)
    return mod.rollup(sealed(mod.build_report(manifest,cases,current),'eval-2'),
                      sealed(before_trace(body) if old_baseline else body,'eval-1'),baseline_expected=True)


def test_a_new_report_carries_the_trace_grading_marker():
    mod = reports()
    manifest,cases,scheduled = inputs(2)
    assert mod.build_report(manifest,cases,evaluation(manifest,scheduled))['tool_trace_grading'] == 1


def test_a_miss_only_the_trace_criteria_see_is_no_regression_against_a_report_graded_before_the_trace():
    """Review RF-04 finding 2 (ratchet): the baseline REPORT was graded before the trace existed; this row held the trace and
    failed only a trace criterion. 0 regressions; the case is in `failures` and the totals; the card's net is the full one."""
    mod = reports()
    manifest,cases,scheduled = inputs(12)
    baseline = evaluation(manifest,scheduled,target=OLD_BUILD)
    current = traced_miss(manifest,scheduled,cases[0])
    card = card_of(manifest,cases,current,baseline,old_baseline=True)
    assert card['comparison']['regressions'] == 0 and card['gates']['raw']['regressions'] is True
    assert card['comparison']['shared_criteria'] is True and card['comparison']['net_passes_shared'] == 0
    assert card['comparison']['net_passes'] == -1 == card['totals']['passed'] - card['baseline']['totals']['passed'], \
        'the net the card shows agrees with the totals'
    assert card['totals']['failed'] == 1 and [item['id'] for item in card['failures']] == [digest(cases[0])]


def test_a_traced_miss_against_a_marked_baseline_row_that_passed_without_a_trace_is_a_regression():
    """Second review, finding 1 (ratchet): both reports graded with RF-04 code. v1 answered without calling a tool and passed
    (its row has no `untraced_result`); v2 called the tool and contradicted it (faithful-to-tools failed). A regression."""
    mod = reports()
    manifest,cases,scheduled = inputs(12)
    baseline = evaluation(manifest,scheduled,target=OLD_BUILD)
    current = traced_miss(manifest,scheduled,cases[0])
    card = card_of(manifest,cases,current,baseline,old_baseline=False)
    assert card['comparison']['regressions'] == 1 and card['gates']['raw']['regressions'] is False
    assert card['comparison']['shared_criteria'] is False
    assert card['comparison']['net_passes_shared'] == card['comparison']['net_passes'] == -1
    assert [item['id'] for item in card['regressions']] == [digest(cases[0])]
    # an EvaluationRun baseline (graded by this code) compares full results in build_report too
    assert mod.build_report(manifest,cases,current,baseline=baseline)['regressions'] == [digest(cases[0])]


def test_a_miss_on_the_shared_criteria_is_a_regression_against_any_baseline():
    manifest,cases,scheduled = inputs(12)
    baseline = evaluation(manifest,scheduled,target=OLD_BUILD)
    language = traced_miss(manifest,scheduled,cases[0],untraced='failed')
    assert card_of(manifest,cases,language,baseline,old_baseline=True)['comparison']['regressions'] == 1


@pytest.mark.parametrize('damage',[
    {'result':'passed','untraced_result':'failed'}, {'result':'failed','untraced_result':'x'},
    # second review, finding 3: the three shapes the first check let through
    {'result':'invalid','untraced_result':'passed'}, {'result':'failed','mode':'code','untraced_result':'passed'},
    {'result':'indeterminate','mode':'judge','untraced_result':'failed'},
    {'result':'failed','mode':'judge','own_result':'failed','untraced_result':'passed'}])
def test_a_stored_report_whose_untraced_result_disagrees_with_its_result_is_refused(damage):
    mod = reports()
    manifest,cases,scheduled = inputs(12)
    body = mod.build_report(manifest,cases,evaluation(manifest,scheduled))
    rows = [{**row,**damage} if row['id'] == digest(cases[0]) else row for row in body['cases']]
    forged = {**body,'cases':rows,'totals':mod._tally(rows)}
    with pytest.raises(ValueError,match='invalid stored report for roll-up'):
        mod.rollup(stored(forged))


def test_a_judged_row_whose_untraced_result_agrees_is_read():
    mod = reports()
    manifest,cases,scheduled = inputs(12)
    body = mod.build_report(manifest,cases,traced_miss(manifest,scheduled,cases[0]))
    assert mod.rollup(stored(body))['totals']['failed'] == 1


@pytest.mark.parametrize('marker',[0, 2, True, '1', None])
def test_a_stored_report_with_a_marker_other_than_absent_or_1_is_refused(marker):
    """RF-04 review 3: the trace-grading marker is absent (made before it) or exactly 1."""
    mod = reports()
    manifest,cases,scheduled = inputs(12)
    body = {**mod.build_report(manifest,cases,evaluation(manifest,scheduled)),'tool_trace_grading':marker}
    with pytest.raises(ValueError,match='invalid stored report for roll-up'):
        mod.rollup(stored(body))


def test_an_unmarked_report_holding_a_traced_row_is_refused():
    """RF-04 review 3: only a marked report holds a row graded with the trace; an unmarked body with an `untraced_result` row
    would be read as a baseline graded before the trace while holding traced grades."""
    mod = reports()
    manifest,cases,scheduled = inputs(12)
    body = mod.build_report(manifest,cases,traced_miss(manifest,scheduled,cases[0]))
    assert mod.rollup(stored(body))['totals']['failed'] == 1
    with pytest.raises(ValueError,match='invalid stored report for roll-up'):
        mod.rollup(stored(before_trace(body)))
    # an unmarked body without such a row (a report made before RF-04) is read as before
    plain = before_trace(mod.build_report(manifest,cases,evaluation(manifest,scheduled)))
    assert mod.rollup(stored(plain))['totals']['passed'] == len(scheduled)
