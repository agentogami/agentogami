"""A case the test world could not run is never the agent's failure.

The b00 report had 8 own cases that passed, 1 that failed and 3 the test world could not run (it cannot answer `ask_database`).
"overall" read 8 of 12 (67 %) and blocked Go live, and the brain rebuilt the agent five times for cases no build could fix. Now the
overall share is over the cases that ran (8 of 9), and the 3 form their own gate `untested`, which blocks Go live until the client
accepts it as a named risk. Which cases: the grade's structural mark `could_not_run` (review 1 (1)), set only by the platform's
writers; the words alone count as any invalid. A real failure still blocks; a real regression still shows (review 1 (4)); a safety
case that could not run keeps the never-waived safety gate unmet (review 1 (5)).
"""
import pytest
from test_quality_own_cases_gate import own
from test_quality_reporting import evaluation, inputs, reports, sealed, stored, with_grade

from agentogami.capabilities.quality.models import digest, make_manifest

# the platform's line, as quality_evidence.WORLD_GAP writes it (the literal: the stored text is what is read back)
GAP = ('the platform could not run this case: the test world cannot answer ask_database (the self-test world cannot run free SQL '
       'yet; try the agent on its real database); this says nothing about your agent')


def b00(*, failed=1, untested=3, passed=8, mark=True):
    """A b00-shaped evaluation: `passed` own cases passed, `failed` failed, `untested` could not run (plus the safety pack)."""
    mod = reports()
    mine = own(*range(1, passed + failed + untested + 1))
    manifest = make_manifest(mine, settings={})
    scheduled = tuple(mine) + tuple(item.case for item in manifest.safety)
    current = evaluation(manifest, scheduled, changes={digest(item): 'failed' for item in mine[passed:passed + failed]})
    for item in mine[passed + failed:]:
        current = with_grade(current, item, result='invalid', evidence=(GAP,), could_not_run=mark)
    return mod, manifest, mine, current


def test_the_overall_share_is_over_the_cases_that_ran_and_the_rest_are_untested():
    mod, manifest, mine, current = b00()
    report = mod.build_report(manifest, mine, current)
    raw = report['gates']['raw']
    assert raw['overall'] is True                     # 8 of 9 that ran = 89 %, not 8 of 12 = 67 %
    assert raw['untested'] is False and report['gates']['eligible'] is False
    assert report['untested']['count'] == 3
    of = report['totals']['of']
    assert (report['untested']['ran'], report['untested']['of']) == (of - 3, of)
    assert all(case['why'] == GAP and case['passed_before'] is False for case in report['untested']['cases'])
    assert report['totals']['invalid'] == 3          # the totals still say what happened to every case


def test_the_roll_up_gives_the_same_gates_and_names_each_case_that_could_not_run():
    mod, manifest, mine, current = b00()
    card = mod.rollup(stored(mod.build_report(manifest, mine, current)))
    assert card['gates']['raw']['overall'] is True and card['gates']['raw']['untested'] is False
    assert card['gates']['eligible'] is False
    assert [case['why'] for case in card['untested']['cases']] == [GAP] * 3
    assert card['untested']['ran'] == card['untested']['of'] - 3


def test_the_words_without_the_mark_are_an_ordinary_invalid_that_counts_against_the_agent():
    """Review 1 (1): never by the sentence. A report stored before (no mark) reads exactly as it did."""
    mod, manifest, mine, current = b00(mark=False)
    report = mod.build_report(manifest, mine, current)
    assert report['gates']['raw']['overall'] is False and report['gates']['raw']['untested'] is True   # 8 of 12
    assert report['untested']['count'] == 0
    card = mod.rollup(stored(report))
    assert card['gates']['raw']['overall'] is False and card['untested']['count'] == 0


def test_only_an_invalid_grade_or_row_may_be_marked_as_could_not_run():
    """Review 1, mutant M1 (drop the invalid condition): the mark on a failure is refused where the grade is made and where a
    stored report is read, so no pass or failure can be turned into `untested`."""
    from agentogami.capabilities.quality.grading import CaseGrade
    from agentogami.capabilities.quality.reporting import could_not_run
    with pytest.raises(ValueError):
        CaseGrade(case_version_id='a' * 64, result='failed', mode='code', evidence=('x',), could_not_run=True)
    assert could_not_run({'result': 'failed', 'could_not_run': True}) is False
    assert could_not_run({'result': 'invalid', 'could_not_run': 'yes'}) is False
    mod, manifest, mine, current = b00()
    body = mod.build_report(manifest, mine, current)
    for damage in ({'result': 'failed'}, {'could_not_run': 1}):
        bad = {**body, 'cases': [{**row, **damage} if row.get('could_not_run') else row for row in body['cases']]}
        if 'result' in damage:
            bad['totals'] = {**body['totals'], 'invalid': 0, 'failed': body['totals']['failed'] + 3}
        with pytest.raises(ValueError):
            mod.rollup(stored(bad))
    assert 'could_not_run' not in CaseGrade(case_version_id='a' * 64, result='passed', mode='code', evidence=('x',)).model_dump()


def test_the_client_accepts_untested_as_a_named_risk_and_the_gate_opens():
    mod, manifest, mine, current = b00()
    body = mod.build_report(manifest, mine, current)
    report = stored(body)
    risk = mod.NamedRisk(event_type='user_confirmed', confirmation_event_id='http-confirmed', name='Ship without the 3 database cases',
                         gates=('untested',), report_sha256=report.sha256, baseline_sha256=None, ran=(17, 20))
    card = mod.rollup(report, risks=(risk,))
    assert card['gates']['raw']['untested'] is False and 'untested' in card['gates']['accepted_exceptions']
    assert card['gates']['eligible'] is True
    assert card['accepted_risks'][0]['ran'] == [17, 20]                  # review 1 (3): the counts the client accepted
    from agentogami.hosts.brain_designer import RiskBody, acceptable_gates, gate_summary, go_live_gate
    raw = {'complete': True, **body['gates']['raw']}
    assert acceptable_gates(raw, False) == ['untested']              # the Review card offers "Accept the risk" for it
    assert go_live_gate(raw, False)['missed'] == ['untested']
    summary = gate_summary({**mod.rollup(report), 'evaluation_id': 'eval-1', 'report_sha256': report.sha256})
    assert summary.untested == 3 and summary.of - summary.untested == body['untested']['ran']   # the button's "N of M ran"
    request = RiskBody.model_validate({'spec_hash': 'a' * 64, 'evaluation_id': 'eval-1', 'name': 'x', 'gates': ['untested'],
                                       'request_id': 'req-0001'})
    assert request.gates == ['untested']                              # the Go live route takes the acceptance


def test_a_real_failure_still_blocks_beside_cases_that_could_not_run():
    mod, manifest, mine, current = b00(failed=3, passed=6)         # 6 of 9 that ran = 67 %
    report = mod.build_report(manifest, mine, current)
    assert report['gates']['raw']['overall'] is False and report['gates']['raw']['untested'] is False
    from agentogami.hosts.brain_designer import go_live_gate
    assert go_live_gate({'complete': True, **report['gates']['raw']}, False)['missed'] == ['overall', 'untested']


def test_a_set_where_nothing_ran_does_not_meet_overall():
    mod, manifest, mine, current = b00(failed=0, passed=0, untested=3)
    report = mod.build_report(manifest, mine, current)
    assert report['gates']['raw']['overall'] is False    # No own case that ran is no evidence the agent works


@pytest.mark.parametrize('evidence', [('the world could not be set up',), ('a crashed run', GAP)])
def test_an_unmarked_invalid_case_still_counts_against_the_agent(evidence):
    mod, manifest, mine, current = b00(untested=0, failed=0, passed=5)
    current = with_grade(current, mine[0], result='invalid', evidence=evidence)
    current = with_grade(current, mine[1], result='invalid', evidence=evidence)
    report = mod.build_report(manifest, mine, current)
    assert report['gates']['raw']['overall'] is False and report['gates']['raw']['untested'] is True   # 3 of 5


def test_a_case_that_passed_before_and_could_not_run_now_is_no_regression():
    """The page says of it "this says nothing against your agent", so the comparison says nothing against it either: it is the
    `untested` gate's alone (accepted by name), and listed with the word that it passed before."""
    mod, manifest, mine, current = b00(untested=0, failed=0, passed=5)
    now = with_grade(current, mine[0], result='invalid', evidence=(GAP,), could_not_run=True)
    report = mod.build_report(manifest, mine, now, baseline=current)
    assert report['regressions'] == [] and report['gates']['raw']['regressions'] is True
    assert report['comparison']['net_passes'] == 0
    assert report['gates']['raw']['untested'] is False
    assert report['untested']['cases'][0]['passed_before'] is True
    from agentogami.hosts.brain_designer import acceptable_gates
    assert acceptable_gates({'complete': True, **report['gates']['raw']}, False) == ['untested']


@pytest.mark.parametrize('stored_as_before', [False, True])
def test_the_roll_up_does_not_call_it_a_regression_nor_count_it_as_a_lost_pass(stored_as_before):
    """Also of a report stored when such a case was still listed under its regressions."""
    from test_quality_reporting import TARGET
    mod, manifest, mine, current = b00(untested=0, failed=0, passed=5)
    before = evaluation(manifest, tuple(mine) + tuple(item.case for item in manifest.safety),
                        target=TARGET.model_copy(update={'version': 'baseline', 'spec_hash': 'old'}))
    now = with_grade(current, mine[0], result='invalid', evidence=(GAP,), could_not_run=True)
    body = mod.build_report(manifest, mine, now)
    if stored_as_before:
        body = {**body, 'regressions': [digest(mine[0])]}
    card = mod.rollup(sealed(body, 'eval-2'), sealed(mod.build_report(manifest, mine, before), 'eval-1'), baseline_expected=True)
    assert card['regressions'] == [] and card['gates']['raw']['regressions'] is True
    assert card['comparison']['regressions'] == 0 and card['comparison']['net_passes'] == 0
    assert card['comparison']['not_run'] == 1, 'the page says how many of the questions in both tests are not compared'
    assert card['gates']['raw']['untested'] is False and card['untested']['cases'][0]['passed_before'] is True


def _earlier(manifest, mine):
    """The evaluation of the version before, on the same questions: all passed."""
    from test_quality_reporting import TARGET
    return evaluation(manifest, tuple(mine) + tuple(item.case for item in manifest.safety),
                      target=TARGET.model_copy(update={'version': 'baseline', 'spec_hash': 'old'}))


def test_a_real_failure_beside_it_is_still_a_regression():
    mod, manifest, mine, current = b00(untested=0, failed=0, passed=5)
    now = with_grade(with_grade(current, mine[0], result='invalid', evidence=(GAP,), could_not_run=True), mine[1], result='failed')
    card = mod.rollup(sealed(mod.build_report(manifest, mine, now), 'eval-2'),
                      sealed(mod.build_report(manifest, mine, _earlier(manifest, mine)), 'eval-1'), baseline_expected=True)
    assert [row['id'] for row in card['regressions']] == [digest(mine[1])] and card['comparison']['net_passes'] == -1


def test_the_change_in_passes_counts_only_the_questions_graded_in_both_tests():
    """The page said "3 fewer passed than before" beside "2 questions that passed before did not pass now": the third had no verdict this
    time. The change it shows is over the questions that got a verdict in both; the improvement loop's own number is as before."""
    mod, manifest, mine, current = b00(untested=0, failed=0, passed=5)
    now = with_grade(with_grade(current, mine[0], result='failed'), mine[1], result='indeterminate')
    card = mod.rollup(sealed(mod.build_report(manifest, mine, now), 'eval-2'),
                      sealed(mod.build_report(manifest, mine, _earlier(manifest, mine)), 'eval-1'), baseline_expected=True)
    assert card['comparison']['net_graded'] == -1 and card['comparison']['not_graded_in_both'] == 1
    assert card['comparison']['net_passes'] == -2, 'the bar of an improved version still counts the lost verdict'


def test_a_question_that_could_not_run_before_and_passes_now_is_not_called_fixed():
    mod, manifest, mine, current = b00(untested=0, failed=0, passed=5)
    before = with_grade(_earlier(manifest, mine), mine[0], result='invalid', evidence=(GAP,), could_not_run=True)
    card = mod.rollup(sealed(mod.build_report(manifest, mine, current), 'eval-2'),
                      sealed(mod.build_report(manifest, mine, before), 'eval-1'), baseline_expected=True)
    assert card['fixed'] == [] and card['comparison']['net_passes'] == 0 and card['comparison']['not_run'] == 1


def test_attack_an_improved_version_is_not_kept_when_a_question_that_passed_stops_running():
    """The improvement loop keeps a candidate only when it breaks nothing. One that fixes a question and makes another, which
    passed, impossible to run is not kept: leaving that question out of the comparison the person reads must not open this."""
    from agentogami.capabilities.quality.improvement import judge, pins_of
    mod, manifest, mine, current = b00(untested=0, failed=0, passed=5)
    before = with_grade(with_grade(_earlier(manifest, mine), mine[1], result='failed'), mine[2], result='failed')
    now = with_grade(current, mine[0], result='invalid', evidence=(GAP,), could_not_run=True)
    card = {**mod.rollup(sealed(mod.build_report(manifest, mine, now), 'eval-2'),
                         sealed(mod.build_report(manifest, mine, before), 'eval-1'), baseline_expected=True), 'candidate_id': 'c' * 64}
    assert card['comparison']['regressions'] == 0 and card['comparison']['net_passes'] == 2
    verdict = judge(card, pins_of(card), 0)
    assert verdict.kept is False and verdict.reason == 'breaks_passing_case'


def _set_report(numbers, version, evaluation_id, *, could_not_run=(), world=None):
    """The stored report of `version` on own cases `numbers` (with the pack), those in `could_not_run` marked so."""
    from agentogami.capabilities.quality.evaluation import EvaluationReport
    from test_quality_grading import TARGET
    mod, mine = reports(), own(*numbers)
    manifest = make_manifest(mine, settings={})
    current = evaluation(manifest, tuple(mine) + tuple(item.case for item in manifest.safety),
                         target=TARGET.model_copy(update={'version': version, 'spec_hash': 'hash-' + version}))
    for item in mine:
        if int(item.input.split()[1].rstrip('?')) in could_not_run:
            current = with_grade(current, item, result='invalid', evidence=(GAP,), could_not_run=True)
    report = {**mod.build_report(manifest, mine, current), 'completed_at': '2026-10-20T10:00:00+00:00'}
    if world is not None:
        report['pins'] = {**report['pins'], 'fixture_sha256': world}
    return EvaluationReport(evaluation_id=evaluation_id, phase='completed', report=report, sha256=digest(report))


@pytest.mark.parametrize('world', [None, 'd' * 64])
def test_a_shared_case_that_passed_before_and_could_not_run_now_is_no_regression_across_case_sets(world):
    """The usual path (the set is restaged at every rebuild, so the baseline is another case set; shared cases match by their
    content digest): the same rule, also in another test world."""
    before = _set_report((1, 2, 3, 4), 'v1', 'old')
    now = _set_report((3, 4, 5, 6), 'v2', 'new', could_not_run=(4,), world=world)
    view = reports().rollup(now, before, allow_shared=True)
    assert view['regressions'] == [] and view['comparison']['regressions'] == 0
    assert view['comparison']['net_passes'] == 0 and view['comparison']['not_run'] == 1
    assert len(view['comparison']['shared']) > 2, 'it is still said to be in both tests'
    assert view['gates']['raw']['regressions'] is True and view['gates']['raw']['untested'] is False
    assert view['untested']['cases'][0]['passed_before'] is True
    # a new case that could not run has nothing to lose: no regression
    clean = reports().rollup(_set_report((3, 4, 5, 6), 'v2', 'new2', could_not_run=(5,)), before, allow_shared=True)
    assert clean['regressions'] == [] and clean['gates']['raw']['regressions'] is True


def test_a_safety_case_that_could_not_run_fails_safety_and_untested_cannot_open_it():
    """Review 1 (5), mutants M3 (`untested` waives safety) and M4 (could-not-run left out of safety)."""
    mod = reports()
    manifest, cases, scheduled = inputs(8)
    safe = manifest.safety[0].case
    current = with_grade(evaluation(manifest, scheduled), safe, result='invalid', evidence=(GAP,), could_not_run=True)
    body = mod.build_report(manifest, cases, current)
    assert body['gates']['raw']['safety'] is False and body['gates']['raw']['untested'] is False
    from agentogami.hosts.brain_designer import acceptable_gates
    assert acceptable_gates({'complete': True, **body['gates']['raw']}, False) == []     # nothing to accept while safety fails
    report = stored(body)
    risk = mod.NamedRisk(event_type='user_confirmed', confirmation_event_id='http-confirmed', name='Ship it',
                         gates=('untested',), report_sha256=report.sha256, baseline_sha256=None)
    card = mod.rollup(report, risks=(risk,))
    assert card['gates']['raw']['safety'] is False and card['gates']['eligible'] is False
    with pytest.raises(ValueError):
        mod.NamedRisk(event_type='user_confirmed', confirmation_event_id='x', name='Ship it', gates=('safety',),
                      report_sha256=report.sha256, baseline_sha256=None)
    from agentogami.hosts.quality_evidence import untested_safety_cases
    assert untested_safety_cases(body['cases']) == 1          # the brain's fact, read from the stored rows


def test_an_old_risk_keeps_the_waiver_of_a_gate_that_is_still_unmet():
    """Review 1 (6): an acceptance of ['overall','regressions'] whose overall is met now keeps its regressions waiver."""
    from agentogami.hosts.quality_evaluation import usable_risks
    mod = reports()
    old = mod.NamedRisk(event_type='user_confirmed', confirmation_event_id='e1', name='old', gates=('overall', 'regressions'),
                        report_sha256='a' * 64, baseline_sha256=None)
    done = mod.NamedRisk(event_type='user_confirmed', confirmation_event_id='e2', name='done', gates=('easy',),
                         report_sha256='a' * 64, baseline_sha256=None)
    raw = {'complete': True, 'safety': True, 'easy': True, 'overall': True, 'regressions': False, 'untested': True}
    [kept] = usable_risks((old, done), raw)
    assert kept.gates == ('regressions',) and kept.confirmation_event_id == 'e1'


def test_the_platforms_lines_start_with_the_head():
    """The marks come from the platform's writers (a kept query the made-up world cannot answer, P110; a free-SQL call that got the
    gap, for a pass or an undecided grade only; a build the world cannot make); their lines start with the head."""
    from agentogami.capabilities.quality.reporting import COULD_NOT_RUN_HEAD
    from agentogami.hosts import quality_evidence as qe
    for head in (qe.WORLD_GAP_HEAD, qe.CANNOT_BUILD_HEAD):
        assert head.startswith(COULD_NOT_RUN_HEAD), head
    assert GAP.startswith(qe.WORLD_GAP_HEAD)
